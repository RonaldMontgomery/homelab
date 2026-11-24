"""
climate: room temperature & humidity from Govee Bluetooth sensors.

Readings flow:  Govee sensors --Bluetooth--> ESP32 (OpenMQTTGateway) --MQTT--> mosquitto --> here

What it does
- Subscribes to OpenMQTTGateway's Bluetooth topic and keeps every sensor that
  reports temperature + humidity (Govee H5104 and similar).
- Names sensors from /app/sensors.txt ("A4:C1:38:12:34:56 = Hallway").
- Keeps 30 days of 5-minute averages in /data/climate.json (survives restarts).
- Sends Telegram alerts (through the alerts bot) when a named sensor stays out of
  range for ALERT_MINUTES, and again when it's back to normal.

HTTP endpoints (port 8000, inside Docker only):
  GET /climate?hours=24   short text summary (used by log-digest and the AI assistant)
  GET /homepage           small JSON for the Homepage tile
  GET /fresh              200 if every named sensor reported recently, else 503 (for Gatus)
  GET /health             "ok"

Standard library only: no packages to install.
"""

import json
import os
import re
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def env_float(name, default):
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
MQTT_TOPIC = os.environ.get("MQTT_TOPIC", "home/+/BTtoMQTT/#")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_API = os.environ.get("TELEGRAM_API", "https://api.telegram.org").rstrip("/")
HUMIDITY_HIGH = env_float("HUMIDITY_HIGH", 60)
HUMIDITY_LOW = env_float("HUMIDITY_LOW", 25)
TEMP_LOW_F = env_float("TEMP_LOW_F", 55)
TEMP_HIGH_F = env_float("TEMP_HIGH_F", 85)
ALERT_MINUTES = env_float("ALERT_MINUTES", 15)
STALE_MINUTES = env_float("STALE_MINUTES", 30)
HISTORY_DAYS = env_float("HISTORY_DAYS", 30)
BUCKET_SECONDS = 300
PORT = int(os.environ.get("PORT", "8000"))
DATA_FILE = os.environ.get("DATA_FILE", "/data/climate.json")
SENSORS_FILE = os.environ.get("SENSORS_FILE", "/app/sensors.txt")
HUM_MARGIN = 3.0   # % RH a reading must come back inside the limit before "back to normal"
TEMP_MARGIN = 2.0  # deg F

lock = threading.Lock()
state = {
    "latest": {},    # mac -> {t, temp_c, hum, batt, rssi, hint}
    "history": {},   # mac -> [[bucket_start, temp_c_avg, hum_avg], ...]
    "alerts": {},    # "mac|metric" -> {"state": "high"/"low"/"ok", "since": t, "pending": {...}}
}
current_bucket = {}  # mac -> [bucket_start, sum_temp, sum_hum, n]
mqtt_status = {"connected": False, "error": "not connected yet", "messages": 0}


def log(msg):
    print(f"[climate] {msg}", flush=True)


# ------------------------------------------------------------------ sensors
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]?){5}[0-9A-Fa-f]{2}$")


def norm_mac(mac):
    hexes = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    if len(hexes) != 12:
        return None
    return ":".join(hexes[i:i + 2] for i in range(0, 12, 2))


def load_names():
    names = {}
    try:
        with open(SENSORS_FILE, encoding="utf-8") as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if "=" not in line:
                    continue
                mac, name = (x.strip() for x in line.split("=", 1))
                mac = norm_mac(mac)
                if mac and name:
                    names[mac] = name
    except FileNotFoundError:
        pass
    return names


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "sensor"


def c_to_f(c):
    return c * 9 / 5 + 32


# ------------------------------------------------------------ persistence
def load_data():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for k in ("latest", "history", "alerts"):
            if isinstance(data.get(k), dict):
                state[k] = data[k]
        log(f"loaded history for {len(state['history'])} sensor(s)")
    except (FileNotFoundError, json.JSONDecodeError):
        pass


def save_data():
    with lock:
        cutoff = time.time() - HISTORY_DAYS * 86400
        for mac in list(state["history"]):
            state["history"][mac] = [p for p in state["history"][mac] if p[0] >= cutoff]
        blob = json.dumps(state)
    os.makedirs(os.path.dirname(DATA_FILE) or ".", exist_ok=True)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(blob)
    os.replace(tmp, DATA_FILE)


def saver_loop():
    while True:
        time.sleep(60)
        try:
            flush_buckets(force=False)
            save_data()
        except Exception as exc:
            log(f"save failed: {exc}")


def flush_buckets(force):
    now = time.time()
    with lock:
        for mac, (start, st, sh, n) in list(current_bucket.items()):
            if n and (force or now - start >= BUCKET_SECONDS):
                state["history"].setdefault(mac, []).append([start, round(st / n, 2), round(sh / n, 1)])
                del current_bucket[mac]


# ---------------------------------------------------------------- telegram
def send_telegram(text):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        log(f"(no Telegram settings) {text}")
        return
    data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode()
    try:
        urllib.request.urlopen(f"{TELEGRAM_API}/bot{TELEGRAM_BOT_TOKEN}/sendMessage", data=data, timeout=20).read()
        log(f"alert sent: {text}")
    except Exception as exc:
        log(f"Telegram send failed: {exc}")


# ------------------------------------------------------------------ alerts
def check_alerts(mac, name, temp_c, hum, now):
    """Alert only for named sensors, after the condition lasts ALERT_MINUTES."""
    temp_f = c_to_f(temp_c)
    checks = [
        ("humidity", hum, HUMIDITY_HIGH, HUMIDITY_LOW, HUM_MARGIN, "% RH", f"{hum:.0f}%"),
        ("temperature", temp_f, TEMP_HIGH_F, TEMP_LOW_F, TEMP_MARGIN, "°F", f"{temp_f:.1f}°F"),
    ]
    messages = []
    with lock:
        for metric, value, high, low, margin, unit, shown in checks:
            key = f"{mac}|{metric}"
            a = state["alerts"].setdefault(key, {"state": "ok", "since": now, "pending": None})
            if high is not None and value > high:
                want = "high"
            elif low is not None and value < low:
                want = "low"
            elif a["state"] == "high" and value > high - margin:
                want = "high"          # stay in alert until clearly back to normal
            elif a["state"] == "low" and value < low + margin:
                want = "low"
            else:
                want = "ok"

            if want == a["state"]:
                a["pending"] = None
                continue
            p = a.get("pending")
            if not p or p.get("to") != want:
                a["pending"] = {"to": want, "since": now}
                p = a["pending"]
            if now - p["since"] < ALERT_MINUTES * 60:
                continue
            old = a["state"]
            a.update(state=want, since=now, pending=None)
            if want == "high":
                limit = f"{high:g}{unit.replace('% RH', '%')}"
                messages.append(f"🌡 {name}: {metric} is high, {shown} (limit {limit}).")
            elif want == "low":
                limit = f"{low:g}{unit.replace('% RH', '%')}"
                messages.append(f"🌡 {name}: {metric} is low, {shown} (limit {limit}).")
            elif old != "ok":
                messages.append(f"✅ {name}: {metric} back to normal, {shown}.")
    for m in messages:
        send_telegram(m)


# ---------------------------------------------------------------- readings
def handle_reading(topic, payload):
    try:
        msg = json.loads(payload.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return
    if not isinstance(msg, dict):
        return
    temp_c = msg.get("tempc")
    if temp_c is None and msg.get("tempf") is not None:
        temp_c = (float(msg["tempf"]) - 32) * 5 / 9
    hum = msg.get("hum")
    if temp_c is None or hum is None:
        return  # not a temperature/humidity sensor (phones, watches, ...)
    mac = norm_mac(msg.get("id") or topic.rsplit("/", 1)[-1])
    if not mac:
        return
    try:
        temp_c, hum = float(temp_c), float(hum)
    except (TypeError, ValueError):
        return
    if not (-40 <= temp_c <= 85 and 0 <= hum <= 100):
        return
    now = time.time()
    hint = " ".join(str(msg.get(k)) for k in ("name", "model_id") if msg.get(k))
    with lock:
        mqtt_status["messages"] += 1
        state["latest"][mac] = {
            "t": now, "temp_c": round(temp_c, 2), "hum": round(hum, 1),
            "batt": msg.get("batt"), "rssi": msg.get("rssi"), "hint": hint,
        }
        b = current_bucket.get(mac)
        if b and now - b[0] >= BUCKET_SECONDS:
            state["history"].setdefault(mac, []).append([b[0], round(b[1] / b[3], 2), round(b[2] / b[3], 1)])
            b = None
        if not b:
            b = current_bucket[mac] = [now - (now % BUCKET_SECONDS), 0.0, 0.0, 0]
        b[1] += temp_c
        b[2] += hum
        b[3] += 1
    name = load_names().get(mac)
    if name:
        check_alerts(mac, name, temp_c, hum, now)


# -------------------------------------------------------- minimal MQTT 3.1.1
def _enc_str(s):
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


def _enc_len(n):
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n:
            byte |= 0x80
        out.append(byte)
        if not n:
            return bytes(out)


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("broker closed the connection")
        buf += chunk
    return buf


def _read_packet(sock):
    first = _recv_exact(sock, 1)[0]
    mult, length = 1, 0
    for _ in range(4):
        byte = _recv_exact(sock, 1)[0]
        length += (byte & 0x7F) * mult
        if not byte & 0x80:
            break
        mult *= 128
    return first, (_recv_exact(sock, length) if length else b"")


CONNACK_CODES = {1: "unsupported protocol", 2: "client id rejected", 3: "broker unavailable",
                 4: "wrong MQTT user or password", 5: "not authorised"}


def mqtt_session(keepalive=60):
    sock = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=10)
    try:
        flags = 0x02 | (0x80 if MQTT_USER else 0) | (0x40 if MQTT_PASSWORD else 0)
        var = _enc_str("MQTT") + bytes([4, flags]) + struct.pack(">H", keepalive)
        payload = _enc_str(f"climate-{os.getpid()}")
        if MQTT_USER:
            payload += _enc_str(MQTT_USER)
        if MQTT_PASSWORD:
            payload += _enc_str(MQTT_PASSWORD)
        body = var + payload
        sock.sendall(bytes([0x10]) + _enc_len(len(body)) + body)
        ptype, data = _read_packet(sock)
        if ptype >> 4 != 2 or len(data) < 2:
            raise ConnectionError("unexpected reply to connect")
        if data[1] != 0:
            raise ConnectionError(CONNACK_CODES.get(data[1], f"connect refused ({data[1]})"))

        sub = struct.pack(">H", 1) + _enc_str(MQTT_TOPIC) + bytes([0])
        sock.sendall(bytes([0x82]) + _enc_len(len(sub)) + sub)
        with lock:
            mqtt_status.update(connected=True, error="")
        log(f"connected to {MQTT_HOST}:{MQTT_PORT}, subscribed to {MQTT_TOPIC}")

        sock.settimeout(keepalive / 2)
        last_ping = time.time()
        while True:
            try:
                ptype, data = _read_packet(sock)
            except socket.timeout:
                ptype = None
            if time.time() - last_ping >= keepalive / 2:
                sock.sendall(b"\xc0\x00")  # PINGREQ
                last_ping = time.time()
            if ptype is None:
                continue
            kind = ptype >> 4
            if kind == 3:  # PUBLISH
                qos = (ptype >> 1) & 0x03
                tlen = struct.unpack(">H", data[:2])[0]
                topic = data[2:2 + tlen].decode("utf-8", "replace")
                pos = 2 + tlen
                if qos:
                    pid = data[pos:pos + 2]
                    pos += 2
                    sock.sendall((b"\x40\x02" if qos == 1 else b"\x50\x02") + pid)
                try:
                    handle_reading(topic, data[pos:])
                except Exception as exc:
                    log(f"bad reading on {topic}: {exc}")
            elif kind == 6:  # PUBREL (QoS 2 flow) -> PUBCOMP
                sock.sendall(b"\x70\x02" + data[:2])
            # SUBACK (9) and PINGRESP (13) need no action
    finally:
        with lock:
            mqtt_status["connected"] = False
        try:
            sock.close()
        except OSError:
            pass


def mqtt_loop():
    delay = 5
    while True:
        try:
            mqtt_session()
            delay = 5
        except Exception as exc:
            with lock:
                mqtt_status.update(connected=False, error=str(exc))
            log(f"MQTT: {exc}; retrying in {delay}s")
        time.sleep(delay)
        delay = min(delay * 2, 120)


# --------------------------------------------------------------- summaries
def ago(seconds):
    s = int(seconds)
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} days ago"


def window_points(mac, since):
    with lock:
        pts = [p for p in state["history"].get(mac, []) if p[0] >= since]
        b = current_bucket.get(mac)
        if b and b[3]:
            pts.append([b[0], b[1] / b[3], b[2] / b[3]])
    return pts


def climate_summary(hours=24):
    now = time.time()
    names = load_names()
    with lock:
        latest = dict(state["latest"])
        alerts = {k: dict(v) for k, v in state["alerts"].items()}
        status = dict(mqtt_status)
    span = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g} h"
    lines = [f"CLIMATE (last {span}):"]
    if not status["connected"]:
        lines.append(f"- Not receiving: the climate collector can't reach the MQTT broker ({status['error']}).")

    named = [(name, mac) for mac, name in names.items()]
    named.sort()
    for name, mac in named:
        cur = latest.get(mac)
        if not cur:
            lines.append(f"- {name}: no readings yet (check the ESP32 and the sensor's battery).")
            continue
        age = now - cur["t"]
        stale = " (OFFLINE: no reading for a while)" if age > STALE_MINUTES * 60 else ""
        batt = f", battery {cur['batt']}%" if cur.get("batt") is not None else ""
        line = (f"- {name}: {c_to_f(cur['temp_c']):.1f}°F, {cur['hum']:.0f}% RH now "
                f"({ago(age)}){batt}{stale}.")
        pts = window_points(mac, now - hours * 3600)
        if len(pts) >= 2:
            tf = [c_to_f(p[1]) for p in pts]
            hm = [p[2] for p in pts]
            line += (f" {span}: {min(tf):.1f}–{max(tf):.1f}°F (avg {sum(tf) / len(tf):.1f}), "
                     f"{min(hm):.0f}–{max(hm):.0f}% RH (avg {sum(hm) / len(hm):.0f}).")
        lines.append(line)
        for metric in ("humidity", "temperature"):
            a = alerts.get(f"{mac}|{metric}")
            if a and a.get("state") in ("high", "low"):
                lines.append(f"  ALERT: {metric} {a['state']} since {ago(now - a['since'])}.")

    if not named:
        lines.append("- No sensors named yet. Add them to climate\\sensors.txt (see README).")
    unnamed = [(mac, v) for mac, v in latest.items() if mac not in names and now - v["t"] < 86400]
    if unnamed:
        heard = "; ".join(
            f"{mac} {v.get('hint') or ''} {c_to_f(v['temp_c']):.1f}°F {v['hum']:.0f}%".replace("  ", " ")
            for mac, v in sorted(unnamed, key=lambda x: -x[1]["t"])[:6]
        )
        lines.append(f"Unnamed sensors heard (could be a neighbour's): {heard}")
    lines.append(f"Alert limits: humidity {HUMIDITY_LOW:g}–{HUMIDITY_HIGH:g}%, temperature {TEMP_LOW_F:g}–{TEMP_HIGH_F:g}°F.")
    return "\n".join(lines)


def homepage_json():
    now = time.time()
    names = load_names()
    with lock:
        latest = dict(state["latest"])
    out = {}
    for mac, name in names.items():
        cur = latest.get(mac)
        if not cur:
            out[slug(name)] = "no data"
        elif now - cur["t"] > STALE_MINUTES * 60:
            out[slug(name)] = "offline"
        else:
            out[slug(name)] = f"{c_to_f(cur['temp_c']):.0f}°F · {cur['hum']:.0f}%"
    return out


def freshness():
    now = time.time()
    names = load_names()
    with lock:
        latest = dict(state["latest"])
        connected = mqtt_status["connected"]
    stale = [name for mac, name in names.items()
             if mac not in latest or now - latest[mac]["t"] > STALE_MINUTES * 60]
    if names and not connected:
        return False, "not connected to the MQTT broker"
    if stale:
        return False, "no recent readings from: " + ", ".join(sorted(stale))
    return True, "ok" if names else "ok (no sensors named yet)"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/health":
            return self._send(200, "ok")
        if url.path == "/climate":
            try:
                hours = min(max(float(q.get("hours", ["24"])[0]), 0.5), HISTORY_DAYS * 24)
            except ValueError:
                hours = 24
            return self._send(200, climate_summary(hours))
        if url.path == "/homepage":
            return self._send(200, json.dumps(homepage_json()), "application/json")
        if url.path == "/fresh":
            ok, msg = freshness()
            return self._send(200 if ok else 503, msg)
        return self._send(404, "not found")

    def log_message(self, fmt, *args):
        pass


def main():
    # Docker stops containers with SIGTERM; turn it into a normal exit so we save first.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    load_data()
    threading.Thread(target=mqtt_loop, daemon=True).start()
    threading.Thread(target=saver_loop, daemon=True).start()
    log(f"HTTP on :{PORT}; alert limits humidity {HUMIDITY_LOW:g}-{HUMIDITY_HIGH:g}%, "
        f"temperature {TEMP_LOW_F:g}-{TEMP_HIGH_F:g}F after {ALERT_MINUTES:g} min")
    try:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    finally:
        flush_buckets(force=True)
        save_data()


if __name__ == "__main__":
    main()
