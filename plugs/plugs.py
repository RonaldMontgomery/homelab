#!/usr/bin/env python3
"""plugs: reads Tuya smart plugs on the home network (no cloud) and keeps a history.

Plugs are listed in /app/plugs.txt (name = IP address [, control]).
Their device ID and local key come from /data/devices.json, made by `tinytuya wizard`.
Both files are re-read every poll, so edits take effect within a minute.

  GET  /plugs?hours=24   text summary for the AI assistant and the morning summary
  POST /set              {"plug": "Office", "state": "on" | "off"}  (only plugs marked "control")
  GET  /homepage         JSON for the Homepage tile, keyed by name slug
  GET  /fresh            200 if every plug answers, 503 if one hasn't for STALE_MINUTES (Gatus)
  GET  /health           ok
"""
import json
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tinytuya

PORT = int(os.environ.get("PORT", "8000"))
DEVICES_FILE = os.environ.get("DEVICES_FILE", "/data/devices.json")
PLUGS_FILE = os.environ.get("PLUGS_FILE", "/app/plugs.txt")
STATE_FILE = os.environ.get("STATE_FILE", "/data/plugs-state.json")
POLL_SECONDS = max(15, int(os.environ.get("POLL_SECONDS", "60")))
STALE_MINUTES = float(os.environ.get("STALE_MINUTES", "10"))
KEEP_DAYS = 35
VERSIONS = ["3.3", "3.1", "3.4", "3.5"]
NETWORK_ERRORS = {"901", "902", "905"}  # can't connect / timeout / offline: not a version problem

lock = threading.Lock()
config = {"plugs": [], "error": None}
state = {"plugs": {}}  # id -> {name, on, watts, reachable, since_unreachable, last_ok, version, last_error, events}
device_locks = {}


def log(msg):
    print(f"[plugs] {msg}", flush=True)


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def ago(seconds):
    s = int(max(0, seconds))
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} days ago"


def hours_txt(seconds):
    h = seconds / 3600
    if h < 1:
        return f"{int(seconds // 60)} min"
    return f"{h:.1f} h"


# ------------------------------------------------------------------ config
def load_config():
    try:
        with open(DEVICES_FILE, encoding="utf-8") as f:
            devices = json.load(f)
    except FileNotFoundError:
        return [], ("no devices.json yet. Run `py -m tinytuya wizard` and copy its devices.json "
                    "to data\\plugs\\ (see README, Smart plugs).")
    except Exception as exc:
        return [], f"devices.json could not be read ({exc})."
    by_name = {}
    for d in devices if isinstance(devices, list) else []:
        if isinstance(d, dict) and d.get("id") and d.get("key") and d.get("name"):
            by_name[d["name"].strip().lower()] = d

    plugs, problems = [], []
    try:
        with open(PLUGS_FILE, encoding="utf-8-sig") as f:
            lines = f.readlines()
    except FileNotFoundError:
        lines = []
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        name, rest = (x.strip() for x in line.split("=", 1))
        parts = [p.strip() for p in rest.split(",")]
        flags = [p.lower() for p in parts[1:]]
        dev = by_name.get(name.lower())
        if not dev:
            problems.append(f"'{name}' is in plugs.txt but not in devices.json (names must match Smart Life)")
            continue
        version = next((p for p in flags if re.fullmatch(r"3\.\d", p)), None) or str(dev.get("version") or "") or None
        ip = parts[0] or dev.get("ip") or ""
        if not ip:
            problems.append(f"'{name}' has no IP address in plugs.txt")
            continue
        plugs.append({
            "name": name, "id": dev["id"], "key": dev["key"], "ip": ip,
            "version": version, "control": "control" in flags,
        })
    if not plugs and not problems:
        problems.append("no plugs listed in plugs\\plugs.txt yet")
    return plugs, ("; ".join(problems) if problems else None)


# ------------------------------------------------------------------ device I/O
def _device(p, version):
    d = tinytuya.OutletDevice(dev_id=p["id"], address=p["ip"], local_key=p["key"], version=float(version))
    d.set_socketTimeout(5)
    d.set_socketRetryLimit(1)
    d.set_socketPersistent(False)
    return d


def _versions(p, st):
    out = []
    for v in [st.get("version"), p.get("version")] + VERSIONS:
        if v and v not in out:
            out.append(v)
    return out


def query(p, st):
    """Return (dps, error). Tries protocol versions until one works."""
    err = "no answer"
    for v in _versions(p, st):
        try:
            r = _device(p, v).status()
        except Exception as exc:
            r = {"Error": str(exc), "Err": "901"}
        if isinstance(r, dict) and isinstance(r.get("dps"), dict):
            st["version"] = v
            return r["dps"], None
        err = (r or {}).get("Error", "no answer") if isinstance(r, dict) else str(r)
        if isinstance(r, dict) and str(r.get("Err")) in NETWORK_ERRORS:
            break
    return None, err


def switch(p, st, on):
    v = st.get("version") or p.get("version") or VERSIONS[0]
    d = _device(p, v)
    r = d.turn_on() if on else d.turn_off()
    if isinstance(r, dict) and r.get("Error"):
        return False, r["Error"]
    dps, err = query(p, st)
    if dps is None:
        return False, err
    return bool(dps.get("1")) == on, None


# ------------------------------------------------------------------ state
def plug_state(p):
    st = state["plugs"].setdefault(p["id"], {"events": []})
    st["name"] = p["name"]
    return st


def record(st, now, kind):
    ev = st["events"]
    if not ev or ev[-1][1] != kind:
        ev.append([now, kind])
    cutoff = now - KEEP_DAYS * 86400
    while len(ev) > 1 and ev[1][0] < cutoff:
        ev.pop(0)
    if len(ev) > 3000:
        del ev[: len(ev) - 3000]


def apply_reading(st, dps, err, now):
    if dps is not None:
        st["on"] = bool(dps.get("1"))
        st["watts"] = (dps["19"] / 10) if isinstance(dps.get("19"), (int, float)) else None
        st["reachable"], st["last_ok"], st["last_error"] = True, now, None
        st.pop("since_unreachable", None)
        record(st, now, "on" if st["on"] else "off")
    else:
        if st.get("reachable", True):
            st["since_unreachable"] = now
        st["reachable"], st["last_error"] = False, err
        st.setdefault("since_unreachable", now)
        if now - st["since_unreachable"] >= STALE_MINUTES * 60:
            record(st, st["since_unreachable"], "offline")


def poll_once():
    plugs, error = load_config()
    with lock:
        config["plugs"], config["error"] = plugs, error
    for p in plugs:
        dl = device_locks.setdefault(p["id"], threading.Lock())
        with dl:
            with lock:
                st = plug_state(p)
                probe = dict(st)
            dps, err = query(p, probe)
            with lock:
                st["version"] = probe.get("version", st.get("version"))
                apply_reading(st, dps, err, time.time())


def poll_loop():
    while True:
        try:
            poll_once()
            save_state()
        except Exception as exc:
            log(f"poll failed: {exc}")
        time.sleep(POLL_SECONDS)


def load_state():
    global state
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("plugs"), dict):
            state = data
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"state file unreadable, starting fresh ({exc})")


def save_state():
    with lock:
        data = json.dumps(state)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)


# ------------------------------------------------------------------ summaries
def on_time(events, since, now):
    """Seconds 'on' and number of on/off switches between since and now."""
    secs, switches = 0.0, 0
    cur, cur_t = None, since
    for t, kind in events:
        if t <= since:
            cur = kind
            continue
        if cur == "on":
            secs += t - cur_t
        if cur in ("on", "off") and kind in ("on", "off") and kind != cur:
            switches += 1
        cur, cur_t = kind, t
    if cur == "on":
        secs += now - cur_t
    return secs, switches


def last_change(events, kind_now):
    """When the plug last switched into its current state (start of the trailing run)."""
    t_change = None
    for t, kind in reversed(events):
        if kind != kind_now:
            break
        t_change = t
    return t_change


def summary(hours):
    now = time.time()
    since = now - hours * 3600
    span = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g} h"
    with lock:
        plugs, error = list(config["plugs"]), config["error"]
        sts = {p["id"]: json.loads(json.dumps(state["plugs"].get(p["id"], {}))) for p in plugs}
    lines = [f"PLUGS (last {span}):"]
    for p in plugs:
        st = sts[p["id"]]
        ev = st.get("events", [])
        secs, switches = on_time(ev, since, now)
        ctl = "can be switched by the assistant" if p["control"] else "read-only"
        if not st.get("last_ok"):
            lines.append(f"- {p['name']}: no answer yet from {p['ip']} ({st.get('last_error') or 'starting'}); {ctl}.")
            continue
        if not st.get("reachable", True):
            down_for = now - st.get("since_unreachable", now)
            last = "ON" if st.get("on") else "OFF"
            lines.append(
                f"- {p['name']}: OFFLINE, not answering at {p['ip']} since {ago(down_for)} (last known {last}). "
                "It may be unplugged, or its IP changed (Starlink app > Network); "
                f"fix the IP in plugs\\plugs.txt ({ctl}).")
            continue
        cur = "on" if st.get("on") else "off"
        changed = last_change([e for e in ev if e[1] in ("on", "off")], cur)
        first_seen = ev[0][0] if ev else None
        since_txt = (f" since {ago(now - changed)}"
                     if changed and changed != first_seen and now - changed < hours * 3600 else "")
        watts = f", using {st['watts']:g} W now" if st.get("watts") is not None else ""
        lines.append(
            f"- {p['name']}: {cur.upper()} right now{since_txt}{watts}; on for {hours_txt(secs)} "
            f"in the last {span}, switched {switches} time(s); {ctl}.")
    if error:
        lines.append(f"Setup note: {error}")
    return lines


def homepage():
    out = {}
    with lock:
        for p in config["plugs"]:
            st = state["plugs"].get(p["id"], {})
            if not st.get("last_ok"):
                txt = "Waiting"
            elif not st.get("reachable", True):
                txt = "Offline"
            else:
                txt = "On" if st.get("on") else "Off"
                if st.get("watts") is not None:
                    txt += f" · {st['watts']:g} W"
            out[slug(p["name"])] = txt
    return out


def freshness():
    now = time.time()
    with lock:
        if config["error"] and not config["plugs"]:
            return False, config["error"]
        bad = []
        for p in config["plugs"]:
            st = state["plugs"].get(p["id"], {})
            since = st.get("since_unreachable")
            if not st.get("reachable", True) and since and now - since >= STALE_MINUTES * 60:
                bad.append(f"{p['name']} not answering for {int((now - since) // 60)} min")
    return (not bad), ("; ".join(bad) if bad else "all plugs answering")


def set_plug(name, want):
    want = (want or "").strip().lower()
    if want not in ("on", "off"):
        return 400, 'Send {"plug": "<name>", "state": "on"} or "off".'
    with lock:
        plugs = list(config["plugs"])
    p = next((x for x in plugs if x["name"].lower() == (name or "").strip().lower()), None)
    if not p:
        names = ", ".join(x["name"] for x in plugs) or "none"
        return 404, f"No plug called '{name}'. Plugs: {names}."
    if not p["control"]:
        return 403, (f"{p['name']} is read-only. To let the assistant switch it, add ', control' "
                     f"after its line in plugs\\plugs.txt.")
    dl = device_locks.setdefault(p["id"], threading.Lock())
    with dl:
        with lock:
            probe = dict(plug_state(p))
        try:
            ok, err = switch(p, probe, want == "on")
        except Exception as exc:
            ok, err = False, str(exc)
        dps, qerr = query(p, probe)
        with lock:
            st = plug_state(p)
            st["version"] = probe.get("version", st.get("version"))
            apply_reading(st, dps, qerr, time.time())
    save_state()
    if ok:
        log(f"switched {p['name']} {want} on request")
        return 200, f"OK: {p['name']} is now {want.upper()}."
    return 502, f"FAILED to switch {p['name']} {want}: {err or 'it did not change'}."


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/health":
            return self._send(200, "ok")
        if url.path == "/plugs":
            try:
                hours = min(max(float(q.get("hours", ["24"])[0]), 0.5), KEEP_DAYS * 24)
            except ValueError:
                hours = 24
            return self._send(200, "\n".join(summary(hours)))
        if url.path == "/homepage":
            return self._send(200, json.dumps(homepage()), "application/json")
        if url.path == "/fresh":
            ok, msg = freshness()
            return self._send(200 if ok else 503, msg)
        return self._send(404, "not found")

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/set":
            return self._send(404, "not found")
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, 'Send JSON like {"plug": "Office", "state": "on"}.')
        code, text = set_plug(body.get("plug"), body.get("state"))
        return self._send(code, text)

    def log_message(self, fmt, *args):
        pass


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    load_state()
    threading.Thread(target=poll_loop, daemon=True).start()
    log(f"HTTP on :{PORT}; polling every {POLL_SECONDS}s")
    try:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    finally:
        try:
            save_state()
        except Exception:
            pass


if __name__ == "__main__":
    main()
