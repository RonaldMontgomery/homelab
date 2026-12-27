#!/usr/bin/env python3
"""panel: a wall-tablet page for the homelab. Weather, rooms, plugs, internet and service health.

It keeps no data of its own; it asks weather, climate, plugs, starlink and Gatus.

  GET  /            the page (panel.html)
  GET  /api/state   everything the page shows, as JSON
  POST /api/plug    {"plug": "Office", "state": "on" | "off"}, header X-Panel-Key (any value unless in "key" mode)
  POST /api/key     checks X-Panel-Key without switching anything
  GET  /health      ok

PANEL_SWITCHING (docker-compose.yml) decides who may switch plugs:
  open   anyone who can open the page
  key    only devices where PANEL_KEY (from .env) has been typed in
  off    nobody; the page is display-only (also used if "key" has no usable key)
plugs.py also refuses any plug that isn't marked "control" in plugs/plugs.txt.
"""
import hmac
import ipaddress
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
PANEL_KEY = os.environ.get("PANEL_KEY", "").strip()
SWITCHING = os.environ.get("PANEL_SWITCHING", "off").strip().lower()
CLIMATE_URL = os.environ.get("CLIMATE_URL", "http://climate:8000").rstrip("/")
PLUGS_URL = os.environ.get("PLUGS_URL", "http://plugs:8000").rstrip("/")
STARLINK_URL = os.environ.get("STARLINK_URL", "http://starlink:8000").rstrip("/")
WEATHER_URL = os.environ.get("WEATHER_URL", "http://weather:8000").rstrip("/")
GATUS_URL = os.environ.get("GATUS_URL", "http://gatus:8080").rstrip("/")
PLUGS_FILE = os.environ.get("PLUGS_FILE", "/plugs/plugs.txt")
IGNORE = {x.strip().lower() for x in os.environ.get("PANEL_IGNORE", "").split(",") if x.strip()}
HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel.html")
CACHE_SECONDS = 5
MIN_KEY_LENGTH = 6
MAX_BAD_KEYS = 5       # wrong keys allowed...
BAD_KEY_WINDOW = 300   # ...in this many seconds, from everyone together

pool = ThreadPoolExecutor(max_workers=8)
cache_lock = threading.Lock()
cache = {"t": 0.0, "data": None}
key_lock = threading.Lock()
bad_keys = []


def log(msg):
    print(f"[panel] {msg}", flush=True)


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def pretty(name):
    """LaundryRoom -> Laundry room"""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).replace("_", " ").split()
    return " ".join(w if i == 0 or w.isupper() else w.lower() for i, w in enumerate(words))


def get_json(url, timeout=6):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


# ------------------------------------------------------------------ sources
def rooms():
    data = get_json(CLIMATE_URL + "/api/series?hours=24")
    lim = data["limits"]
    out = []
    for s in data["sensors"]:
        now, stats = s.get("now"), s.get("stats")
        lim = s.get("limits") or data["limits"]   # per-room limits from climate/limits.txt
        room = {"name": pretty(s["name"]), "temp": None, "hum": None, "notes": [], "offline": True}
        if now:
            room.update(temp=now["temp_f"], hum=now["hum"], offline=bool(now.get("offline")))
            if not room["offline"]:
                if now["temp_f"] < lim["temp_low"]:
                    room["notes"].append("Cold")
                if now["temp_f"] > lim["temp_high"]:
                    room["notes"].append("Hot")
                if now["hum"] < lim["hum_low"]:
                    room["notes"].append("Dry")
                if now["hum"] > lim["hum_high"]:
                    room["notes"].append("Humid")
            if now.get("batt") is not None and now["batt"] <= 15:
                room["notes"].append("Low battery")
        if stats:
            room["low"], room["high"] = stats["t_low"][0], stats["t_high"][0]
        out.append(room)
    return out


def listed_plugs():
    """[(name, may be switched)] in plugs.txt order. Same format rules as plugs.py."""
    out = []
    with open(PLUGS_FILE, encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if "=" not in line:
                continue
            name, rest = line.split("=", 1)
            flags = [p.strip().lower() for p in rest.split(",")[1:]]
            out.append((name.strip(), "control" in flags))
    return out


def plugs():
    states = get_json(PLUGS_URL + "/homepage")   # {"office": "On · 12.3 W"}
    out = []
    for name, control in listed_plugs():
        parts = [p.strip() for p in states.get(slug(name), "Waiting").split("·")]
        out.append({"name": name, "state": parts[0].lower(),
                    "watts": parts[1] if len(parts) > 1 else None,
                    "control": control and SWITCHING != "off"})
    return out


def internet():
    return get_json(STARLINK_URL + "/homepage")


def weather():
    return get_json(WEATHER_URL + "/weather")


def services():
    up, down = 0, []
    for ep in get_json(GATUS_URL + "/api/v1/endpoints/statuses"):
        name = ep.get("name", "?")
        results = ep.get("results") or []
        if name.lower() in IGNORE or not results:
            continue
        latest = max(results, key=lambda r: r.get("timestamp", ""))
        if latest.get("success"):
            up += 1
        else:
            down.append(name)
    return {"up": up, "down": down}


def collect():
    jobs = {k: pool.submit(f) for k, f in
            (("rooms", rooms), ("plugs", plugs), ("internet", internet), ("services", services),
             ("weather", weather))}
    out = {"needs_key": SWITCHING == "key"}
    for name, job in jobs.items():
        try:
            out[name] = job.result(timeout=10)
        except Exception as exc:       # one source failing must not blank the others
            log(f"{name}: {type(exc).__name__}: {exc}")
            out[name] = None
    return out


def current(force=False):
    with cache_lock:
        if force or cache["data"] is None or time.time() - cache["t"] > CACHE_SECONDS:
            cache["data"], cache["t"] = collect(), time.time()
        return cache["data"]


# ------------------------------------------------------------------ switching
def own_address(host):
    """True for an IP address, localhost, a bare PC name or a Tailscale name.

    Refuses a website that points its own domain name at this PC to reach the panel."""
    name = (host or "").strip().lower()
    name = name[1:].split("]", 1)[0] if name.startswith("[") else name.rsplit(":", 1)[0]
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return bool(name) and ("." not in name or name.endswith((".ts.net", ".local")))


def check_key(given):
    """None if switching is allowed, otherwise (status, message)."""
    if SWITCHING == "off":
        return 403, "Switching is turned off on this panel."
    if SWITCHING == "open":
        return None if given else (403, "Missing X-Panel-Key header.")
    with key_lock:
        now = time.time()
        bad_keys[:] = [t for t in bad_keys if now - t < BAD_KEY_WINDOW]
        if len(bad_keys) >= MAX_BAD_KEYS:
            return 429, "Too many wrong keys. Try again in 5 minutes."
        if hmac.compare_digest((given or "").encode("utf-8"), PANEL_KEY.encode("utf-8")):
            return None
        bad_keys.append(now)
    log("wrong panel key")
    return 401, "That key isn't right."


def set_plug(name, state):
    req = urllib.request.Request(
        PLUGS_URL + "/set", method="POST", headers={"Content-Type": "application/json"},
        data=json.dumps({"plug": name, "state": state}).encode())
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            log(f"switched {name!r} {state}")
            return r.status, "ok"
    except urllib.error.HTTPError as exc:
        log(f"plugs said {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}")
        return exc.code, "The plug didn't switch."
    except Exception as exc:
        log(f"plugs unreachable: {exc}")
        return 502, "The plug service isn't answering."


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def _send(self, code, body, ctype="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self._send(200, "ok", "text/plain")
        if path == "/":
            with open(HTML_FILE, encoding="utf-8") as f:
                return self._send(200, f.read(), "text/html")
        if path == "/api/state":
            return self._send(200, current())
        return self._send(404, {"message": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            length = max(0, min(int(self.headers.get("Content-Length") or 0), 4096))
        except ValueError:
            length = 0
        raw = self.rfile.read(length)
        if path not in ("/api/plug", "/api/key"):
            return self._send(404, {"message": "not found"})
        if not own_address(self.headers.get("Host")):
            return self._send(403, {"message": "Open the panel by its IP address."})
        # Requiring a custom header stops other websites from posting here through your browser.
        problem = check_key(self.headers.get("X-Panel-Key"))
        if problem:
            return self._send(problem[0], {"message": problem[1]})
        if path == "/api/key":
            return self._send(200, {"message": "ok"})
        try:
            body = json.loads(raw.decode("utf-8"))
            name, state = body["plug"], body["state"]
        except Exception:
            name = state = None
        if not isinstance(name, str) or state not in ("on", "off"):
            return self._send(400, {"message": 'Send {"plug": "<name>", "state": "on"} or "off".'})
        code, message = set_plug(name, state)
        return self._send(code, {"message": message, "state": current(force=True)})

    def log_message(self, fmt, *args):
        pass


def main():
    global SWITCHING
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if SWITCHING not in ("open", "key", "off"):
        log(f"PANEL_SWITCHING should be open, key or off, not {SWITCHING!r}; using off")
        SWITCHING = "off"
    if SWITCHING == "key" and len(PANEL_KEY) < MIN_KEY_LENGTH:
        log(f"PANEL_KEY is missing or shorter than {MIN_KEY_LENGTH} characters, so switching is off")
        SWITCHING = "off"
    log(f"HTTP on :{PORT}; switching: {SWITCHING}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
