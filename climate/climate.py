"""
climate: room temperature & humidity from Govee Bluetooth sensors.

Readings flow:  Govee sensors --Bluetooth--> ESP32 (OpenMQTTGateway) --MQTT--> mosquitto --> here

What it does
- Subscribes to OpenMQTTGateway's Bluetooth topic and keeps every sensor that
  reports temperature + humidity (Govee H5104 and similar).
- Names sensors from /app/sensors.txt ("A4:C1:38:12:34:56 = Hallway").
- Keeps 30 days of 5-minute averages, plus a year of hourly averages (with each hour's
  low and high), in /data/climate.json (survives restarts).
- Sends Telegram alerts (through the alerts bot) when a named sensor stays out of
  range for ALERT_MINUTES, and again when it's back to normal.

HTTP endpoints (port 8000, inside Docker only):
  GET /climate?hours=24   short text summary (used by log-digest and the AI assistant)
  GET /  or /chart        chart page (published on port 8087 for your browser)
  GET /api/series?hours=24  data for the chart page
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
HISTORY_DAYS = env_float("HISTORY_DAYS", 30)          # 5-minute detail
LONG_HISTORY_DAYS = env_float("LONG_HISTORY_DAYS", 365)  # hourly averages after that
BUCKET_SECONDS = 300
PORT = int(os.environ.get("PORT", "8000"))
DATA_FILE = os.environ.get("DATA_FILE", "/data/climate.json")
SENSORS_FILE = os.environ.get("SENSORS_FILE", "/app/sensors.txt")
LIMITS_FILE = os.environ.get("LIMITS_FILE", "/app/limits.txt")   # optional per-room alert limits
CHART_FILE = os.environ.get("CHART_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "chart.html"))
HUM_MARGIN = 3.0   # % RH a reading must come back inside the limit before "back to normal"
TEMP_MARGIN = 2.0  # deg F

lock = threading.Lock()
state = {
    "latest": {},    # mac -> {t, temp_c, hum, batt, rssi, hint}
    "history": {},   # mac -> [[bucket_start, temp_c_avg, hum_avg], ...]
    "alerts": {},    # "mac|metric" -> {"state": "high"/"low"/"ok", "since": t, "pending": {...}}
    "hourly": {},    # mac -> [[hour_start, t_avg, h_avg, t_min, t_max, h_min, h_max, n], ...]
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


LIMIT_KEYS = ("temp_low", "temp_high", "hum_low", "hum_high")
_limits_warned = set()


def default_limits():
    return {"temp_low": TEMP_LOW_F, "temp_high": TEMP_HIGH_F,
            "hum_low": HUMIDITY_LOW, "hum_high": HUMIDITY_HIGH}


def load_limits():
    """Read limits.txt -> ({key: value} for "*", {room slug: {key: value}}). Re-read on every use."""
    everyone, rooms = {}, {}
    try:
        with open(LIMITS_FILE, encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if ":" not in line:
                    continue
                room, rest = (x.strip() for x in line.split(":", 1))
                vals = {}
                for part in re.split(r"[,\s]+", rest):
                    if not part:
                        continue
                    key, _, val = part.partition("=")
                    key = key.strip().lower()
                    try:
                        if key not in LIMIT_KEYS:
                            raise ValueError
                        vals[key] = float(val)
                    except ValueError:
                        if part not in _limits_warned:
                            _limits_warned.add(part)
                            log(f"limits.txt: ignoring '{part}' (use temp_low, temp_high, hum_low or hum_high = a number)")
                if room == "*":
                    everyone.update(vals)
                elif room:
                    rooms.setdefault(room_key(room), {}).update(vals)
    except FileNotFoundError:
        pass
    return everyone, rooms


def room_key(name):
    """'Utility Closet', 'utility_closet' and 'UtilityCloset' all match."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def limits_for(name, loaded=None):
    """The alert limits for one room: compose defaults, then "*", then that room's own line."""
    everyone, rooms = loaded or load_limits()
    lim = default_limits()
    lim.update(everyone)
    if name != "*":
        lim.update(rooms.get(room_key(name), {}))
    return lim


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "sensor"


def c_to_f(c):
    return c * 9 / 5 + 32


# ------------------------------------------------------------ persistence
def load_data():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for k in ("latest", "history", "alerts", "hourly"):
            if isinstance(data.get(k), dict):
                state[k] = data[k]
        log(f"loaded history for {len(state['history'])} sensor(s)")
    except (FileNotFoundError, json.JSONDecodeError):
        pass


def _roll_up(mac, pts):
    """Fold 5-minute points (older than HISTORY_DAYS) into hourly rows. Call with lock held."""
    hours = {}
    for t, tc, h in pts:
        hours.setdefault(int(t // 3600 * 3600), []).append((tc, h))
    rows = state["hourly"].setdefault(mac, [])
    for hr in sorted(hours):
        tcs = [x[0] for x in hours[hr]]
        hs = [x[1] for x in hours[hr]]
        new = [hr, sum(tcs) / len(tcs), sum(hs) / len(hs), min(tcs), max(tcs), min(hs), max(hs), len(tcs)]
        if rows and rows[-1][0] == hr:  # same hour split across two saves: merge
            a, n = rows[-1], rows[-1][7] + new[7]
            a[1] = (a[1] * a[7] + new[1] * new[7]) / n
            a[2] = (a[2] * a[7] + new[2] * new[7]) / n
            a[3], a[4] = min(a[3], new[3]), max(a[4], new[4])
            a[5], a[6] = min(a[5], new[5]), max(a[6], new[6])
            a[7] = n
        else:
            rows.append(new)
        r = rows[-1]
        r[1:7] = [round(r[1], 2), round(r[2], 1), round(r[3], 2), round(r[4], 2), round(r[5], 1), round(r[6], 1)]


def save_data():
    now = time.time()
    with lock:
        cutoff = now - HISTORY_DAYS * 86400
        for mac in list(state["history"]):
            pts = state["history"][mac]
            old = [p for p in pts if p[0] < cutoff]
            if old:
                _roll_up(mac, old)
                state["history"][mac] = [p for p in pts if p[0] >= cutoff]
        long_cut = now - LONG_HISTORY_DAYS * 86400
        for mac in list(state["hourly"]):
            state["hourly"][mac] = [r for r in state["hourly"][mac] if r[0] >= long_cut]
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
    lim = limits_for(name)
    checks = [
        ("humidity", hum, lim["hum_high"], lim["hum_low"], HUM_MARGIN, "% RH", f"{hum:.0f}%"),
        ("temperature", temp_f, lim["temp_high"], lim["temp_low"], TEMP_MARGIN, "°F", f"{temp_f:.1f}°F"),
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


def stat_rows(mac, since):
    """Rows (t, t_min, t_max, t_avg, h_min, h_max, h_avg, weight), oldest first, in deg C,
    from hourly history, 5-minute history and the bucket still being filled."""
    with lock:
        rows = [(r[0], r[3], r[4], r[1], r[5], r[6], r[2], r[7])
                for r in state["hourly"].get(mac, []) if r[0] + 3600 > since]
        detail = [p for p in state["history"].get(mac, []) if p[0] >= since]
        b = current_bucket.get(mac)
        if b and b[3]:
            detail.append([b[0], b[1] / b[3], b[2] / b[3]])
    rows += [(p[0], p[1], p[1], p[1], p[2], p[2], p[2], 1) for p in detail]
    return rows


def extremes(rows):
    """Lowest/highest temperature (deg F) and humidity with when they happened, plus averages."""
    if not rows:
        return None
    w = sum(r[7] for r in rows) or 1
    tlo = min(rows, key=lambda r: r[1])
    thi = max(rows, key=lambda r: r[2])
    hlo = min(rows, key=lambda r: r[4])
    hhi = max(rows, key=lambda r: r[5])
    return {
        "t_low": [round(c_to_f(tlo[1]), 1), tlo[0]], "t_high": [round(c_to_f(thi[2]), 1), thi[0]],
        "t_avg": round(c_to_f(sum(r[3] * r[7] for r in rows) / w), 1),
        "h_low": [round(hlo[4]), hlo[0]], "h_high": [round(hhi[5]), hhi[0]],
        "h_avg": round(sum(r[6] * r[7] for r in rows) / w),
    }


def local_time(t, with_day=True):
    """'Tue 4:10 am' in the container's time zone (TZ from .env)."""
    lt = time.localtime(t)
    hm = f"{lt.tm_hour % 12 or 12}:{lt.tm_min:02d} {'am' if lt.tm_hour < 12 else 'pm'}"
    if not with_day:
        return hm
    day = time.strftime("%a", lt)
    if time.time() - t > 6 * 86400:
        day = time.strftime("%b ", lt) + str(lt.tm_mday)
    return f"{day} {hm}"


def tz_name():
    return time.strftime("%Z") or "UTC"


def climate_summary(hours=24):
    now = time.time()
    names = load_names()
    with lock:
        latest = dict(state["latest"])
        alerts = {k: dict(v) for k, v in state["alerts"].items()}
        status = dict(mqtt_status)
    span = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g} h"
    lines = [f"CLIMATE (last {span}; times are {tz_name()}):"]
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
        rows = stat_rows(mac, now - hours * 3600)
        ex = extremes(rows) if len(rows) >= 2 else None
        if ex:
            line += (f" Last {span}: low {ex['t_low'][0]:.1f}°F ({local_time(ex['t_low'][1])}), "
                     f"high {ex['t_high'][0]:.1f}°F ({local_time(ex['t_high'][1])}), avg {ex['t_avg']:.1f}°F; "
                     f"humidity low {ex['h_low'][0]}% ({local_time(ex['h_low'][1])}), "
                     f"high {ex['h_high'][0]}% ({local_time(ex['h_high'][1])}), avg {ex['h_avg']}%.")
            oldest = rows[0][0]
            if oldest > now - hours * 3600 + 3 * 3600:
                line += f" (History starts {local_time(oldest)}.)"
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
    loaded = load_limits()
    base = limits_for("*", loaded)
    lines.append(f"Alert limits: humidity {base['hum_low']:g}–{base['hum_high']:g}%, "
                 f"temperature {base['temp_low']:g}–{base['temp_high']:g}°F.")
    for name in names.values():
        own = limits_for(name, loaded)
        if own != base:
            lines.append(f"  {name}: humidity {own['hum_low']:g}–{own['hum_high']:g}%, "
                         f"temperature {own['temp_low']:g}–{own['temp_high']:g}°F.")
    return "\n".join(lines)


def series(hours):
    """Chart data: one averaged line per named sensor, about 300-600 points per range."""
    now = time.time()
    since = now - hours * 3600
    step = 300 if hours <= 30 else 1800 if hours <= 200 else 86400  # long ranges: daily, with low-high band
    names = load_names()
    loaded = load_limits()
    with lock:
        latest = dict(state["latest"])
    sensors = []
    # File order, not alphabetical: each sensor keeps its chart color when new ones are added below it
    for mac, name in names.items():
        rows = stat_rows(mac, since)
        buckets = {}
        for r in rows:
            if step >= 86400:  # whole local days, so the band is that calendar day's low and high
                lt = time.localtime(r[0])
                k = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1)))
            else:
                k = int(r[0] // step * step)
            b = buckets.setdefault(k, [0.0, 0.0, 0, 1e9, -1e9, 1e9, -1e9])
            b[0] += r[3] * r[7]
            b[1] += r[6] * r[7]
            b[2] += r[7]
            b[3], b[4] = min(b[3], r[1]), max(b[4], r[2])
            b[5], b[6] = min(b[5], r[4]), max(b[6], r[5])
        # [t, temp_avg_f, hum_avg, temp_min_f, temp_max_f, hum_min, hum_max]
        pts = [[k, round(c_to_f(b[0] / b[2]), 2), round(b[1] / b[2], 1),
                round(c_to_f(b[3]), 2), round(c_to_f(b[4]), 2), round(b[5], 1), round(b[6], 1)]
               for k, b in sorted(buckets.items())]
        cur = latest.get(mac)
        now_info = None
        if cur:
            now_info = {"temp_f": round(c_to_f(cur["temp_c"]), 1), "hum": round(cur["hum"]),
                        "t": cur["t"], "batt": cur.get("batt"),
                        "offline": now - cur["t"] > STALE_MINUTES * 60}
        sensors.append({"name": name, "points": pts, "now": now_info,
                        "stats": extremes(rows) if rows else None,
                        "history_from": rows[0][0] if rows else None,
                        "limits": limits_for(name, loaded)})
    # Top-level "limits" = the shared default (the chart's dashed lines); each sensor has its own.
    return {"hours": hours, "step": step, "now": now, "sensors": sensors,
            "limits": limits_for("*", loaded)}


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
                hours = min(max(float(q.get("hours", ["24"])[0]), 0.5), LONG_HISTORY_DAYS * 24)
            except ValueError:
                hours = 24
            return self._send(200, climate_summary(hours))
        if url.path in ("/", "/chart"):
            try:
                with open(CHART_FILE, encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                return self._send(404, "chart.html is missing from the climate folder")
        if url.path == "/api/series":
            try:
                hours = min(max(float(q.get("hours", ["24"])[0]), 1), LONG_HISTORY_DAYS * 24)
            except ValueError:
                hours = 24
            return self._send(200, json.dumps(series(hours)), "application/json")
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
    log(f"HTTP on :{PORT}; default alert limits humidity {HUMIDITY_LOW:g}-{HUMIDITY_HIGH:g}%, "
        f"temperature {TEMP_LOW_F:g}-{TEMP_HIGH_F:g}F after {ALERT_MINUTES:g} min; per-room limits: {LIMITS_FILE}")
    try:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    finally:
        flush_buckets(force=True)
        save_data()


if __name__ == "__main__":
    main()
