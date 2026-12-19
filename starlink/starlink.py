#!/usr/bin/env python3
"""starlink: logs the Starlink dish's own view of the connection (read-only).

Runs inside the ghcr.io/sparky8512/starlink-grpc-tools image and calls its
read-only text tool, dish_grpc_text.py, on a schedule:
  - every STATUS_SECONDS (30):  "status alert_detail"  -> state, latency, obstruction now
  - every HISTORY_SECONDS (900): "ping_drop ping_latency usage" -> the dish's last 15 minutes:
    seconds of total outage, split into obstructed / no satellite scheduled / other,
    latency spread and data used.
It never calls the image's other scripts (reboot, stow, firmware...).

  GET /starlink?hours=24   text summary for the AI assistant and the morning/weekly reports
  GET /outages?hours=24    JSON list of outages (used by log-digest to explain errors)
  GET /homepage            JSON for the Homepage tile
  GET /fresh               200 while the dish answers, 503 if it stopped (Gatus)
  GET /health              ok
"""
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("PORT", "8000"))
DATA_FILE = os.environ.get("DATA_FILE", "/data/starlink.json")
STATUS_SECONDS = max(15, int(os.environ.get("STATUS_SECONDS", "30")))
HISTORY_SECONDS = max(300, int(os.environ.get("HISTORY_SECONDS", "900")))
WINDOW_DAYS = 90      # 15-minute history windows
EVENT_DAYS = 365      # outages and reboots
TOOL_TIMEOUT = 60

lock = threading.Lock()
state = {"windows": [], "events": [], "status": None, "status_ok": None, "status_error": None,
         "last_counter": None, "last_uptime": None, "open_event": None, "unreachable_since": None}


def log(msg):
    print(f"[starlink] {msg}", flush=True)


# ------------------------------------------------------------------ calling the dish tool
def find_tool():
    names = []
    for d in [os.getcwd(), "/app", "/usr/src/app", "/opt/app", "/home/app"] + os.environ.get("PATH", "").split(":"):
        names.append(os.path.join(d, "dish_grpc_text.py"))
    for p in names:
        if os.path.isfile(p):
            return p
    which = shutil.which("dish_grpc_text.py")
    if which:
        return which
    for pattern in ("/*/dish_grpc_text.py", "/*/*/dish_grpc_text.py", "/*/*/*/dish_grpc_text.py"):
        hits = glob.glob(pattern)
        if hits:
            return hits[0]
    return None


TOOL = find_tool()


def run_tool(modes):
    """Run dish_grpc_text.py -v <modes> and return {label: value} as printed."""
    if not TOOL:
        raise RuntimeError("dish_grpc_text.py not found in this image")
    proc = subprocess.run([sys.executable, TOOL, "-v", *modes], cwd=os.path.dirname(TOOL),
                          capture_output=True, text=True, timeout=TOOL_TIMEOUT)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(err[-1] if err else f"exit code {proc.returncode}")
    out = {}
    for line in proc.stdout.splitlines():
        m = re.match(r"^([^:]+):\s*(.*)$", line)
        if m:
            out[m.group(1).strip()] = m.group(2).strip()
    if not out:
        raise RuntimeError("the dish tool printed nothing it could read")
    return out


def num(d, key, default=None):
    try:
        v = d.get(key, "")
        return float(v) if v not in ("", None) else default
    except ValueError:
        return default


def boolean(d, key):
    return str(d.get(key, "")).strip().lower() == "true"


# ------------------------------------------------------------------ polling
def poll_status():
    now = time.time()
    try:
        d = run_tool(["status", "alert_detail"])
    except Exception as exc:
        with lock:
            state["status_error"] = str(exc)[:200]
            if state["unreachable_since"] is None:
                state["unreachable_since"] = now
                log(f"dish not answering: {exc}")
        return
    st = {
        "t": now,
        "state": d.get("state", "?"),
        "uptime": num(d, "uptime"),
        "latency_ms": num(d, "pop_ping_latency_ms"),
        "drop_rate": num(d, "pop_ping_drop_rate", 0.0),
        "obstructed_now": boolean(d, "currently_obstructed"),
        "fraction_obstructed": num(d, "fraction_obstructed"),
        "down_bps": num(d, "downlink_throughput_bps"),
        "up_bps": num(d, "uplink_throughput_bps"),
        "update_state": d.get("software_update_state", ""),
        "alerts": sorted(k[len("alert_"):].replace("_", " ") for k, v in d.items()
                         if k.startswith("alert_") and str(v).lower() == "true"),
    }
    with lock:
        # back from "not answering"
        if state["unreachable_since"] is not None:
            add_event(state["unreachable_since"], now, "dish not answering the homelab: power, cable or router")
            state["unreachable_since"] = None
        # reboot: uptime went down
        last_up = state["last_uptime"]
        if st["uptime"] is not None and last_up is not None and st["uptime"] + STATUS_SECONDS < last_up:
            state["events"].append({"start": now - st["uptime"], "end": now - st["uptime"],
                                    "cause": "dish restarted", "kind": "reboot"})
        state["last_uptime"] = st["uptime"]
        bad = st["state"] != "CONNECTED" or (st["drop_rate"] or 0) >= 0.5
        ev = state["open_event"]
        if bad:
            if ev is None:
                ev = state["open_event"] = {"start": now - STATUS_SECONDS / 2, "states": [], "obstructed": False}
            if st["state"] != "CONNECTED" and st["state"] not in ev["states"]:
                ev["states"].append(st["state"])
            ev["obstructed"] = ev["obstructed"] or st["obstructed_now"]
        elif ev is not None:
            if ev["obstructed"]:
                cause = "obstructed"
            elif ev["states"]:
                cause = "dish " + "/".join(s.lower().replace("_", " ") for s in ev["states"])
            else:
                cause = "pings lost, no obstruction reported"
            add_event(ev["start"], now - STATUS_SECONDS / 2, cause)
            state["open_event"] = None
        state["status"], state["status_ok"], state["status_error"] = st, now, None


def add_event(start, end, cause):
    state["events"].append({"start": start, "end": max(end, start), "cause": cause, "kind": "outage"})


def poll_history():
    now = time.time()
    try:
        d = run_tool(["ping_drop", "ping_latency", "usage"])
    except Exception as exc:
        log(f"history read failed: {exc}")
        return
    parsed = num(d, "Parsed samples", 0) or 0
    counter = num(d, "Sample counter")
    if not parsed:
        return
    with lock:
        last = state["last_counter"]
        frac = 1.0
        if last is not None and counter is not None and counter >= last:
            frac = min(1.0, (counter - last) / parsed) if parsed else 1.0
        state["last_counter"] = counter
        deciles = [float(x) for x in re.findall(r"[\d.]+", d.get("RTT deciles, drop < 1", ""))]
        full = num(d, "Count of drop == 1", 0) * frac
        obst = num(d, "Obstructed drop == 1", 0) * frac
        unsch = num(d, "Unscheduled drop == 1", 0) * frac
        state["windows"].append({
            "t": now, "seconds": parsed * frac,
            "lost": num(d, "Total ping drop", 0) * frac,      # seconds' worth of lost pings
            "full": full, "obstructed": obst, "unscheduled": unsch,
            "rtt_mean": num(d, "Mean RTT, drop < 1"),
            "rtt_p50": deciles[5] if len(deciles) == 11 else None,
            "rtt_p90": deciles[9] if len(deciles) == 11 else None,
            "down_bytes": num(d, "Bytes downloaded", 0) * frac,
            "up_bytes": num(d, "Bytes uploaded", 0) * frac,
        })


def prune():
    now = time.time()
    with lock:
        state["windows"] = [w for w in state["windows"] if w["t"] > now - WINDOW_DAYS * 86400]
        state["events"] = [e for e in state["events"] if e["end"] > now - EVENT_DAYS * 86400]


def loop():
    next_hist = time.time() + 20
    while True:
        try:
            poll_status()
            if time.time() >= next_hist:
                poll_history()
                next_hist = time.time() + HISTORY_SECONDS
            prune()
            save()
        except Exception as exc:
            log(f"poll failed: {exc}")
        time.sleep(STATUS_SECONDS)


def load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for k in ("windows", "events", "status", "status_ok", "last_counter", "last_uptime"):
            if k in data:
                state[k] = data[k]
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"history file unreadable, starting fresh ({exc})")


def save():
    with lock:
        blob = json.dumps({k: state[k] for k in ("windows", "events", "status", "status_ok",
                                                 "last_counter", "last_uptime")})
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(blob)
    os.replace(tmp, DATA_FILE)


# ------------------------------------------------------------------ summaries
def tz_name():
    return time.strftime("%Z") or "UTC"


def local_time(t):
    lt = time.localtime(t)
    hm = f"{lt.tm_hour % 12 or 12}:{lt.tm_min:02d} {'am' if lt.tm_hour < 12 else 'pm'}"
    day = time.strftime("%a", lt) if time.time() - t < 6 * 86400 else time.strftime("%b ", lt) + str(lt.tm_mday)
    return f"{day} {hm}"


def dur(s):
    s = int(round(s))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min" + (f" {s % 60} s" if s % 60 and s < 600 else "")
    return f"{s / 3600:.1f} h"


def ago(t):
    s = time.time() - t
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{int(s // 60)} min ago"
    if s < 172800:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} days ago"


def median(vals):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    m = len(vals) // 2
    return vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2


def outages(hours):
    since = time.time() - hours * 3600
    with lock:
        evs = [dict(e) for e in state["events"] if e["end"] >= since]
        if state["open_event"]:
            evs.append({"start": state["open_event"]["start"], "end": time.time(),
                        "cause": "ongoing", "kind": "outage"})
        if state["unreachable_since"]:
            evs.append({"start": state["unreachable_since"], "end": time.time(),
                        "cause": "the dish is not answering the homelab", "kind": "outage"})
    return evs


def summary(hours):
    now = time.time()
    since = now - hours * 3600
    span = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g} h"
    with lock:
        st = dict(state["status"]) if state["status"] else None
        ok_at, err, down_since = state["status_ok"], state["status_error"], state["unreachable_since"]
        wins = [w for w in state["windows"] if w["t"] >= since]
    lines = [f"STARLINK (last {span}; times are {tz_name()}):"]

    if down_since:
        lines.append(f"- Now: the dish has NOT answered the homelab since {ago(down_since)} ({err}). "
                     "It may be off, rebooting, or the cable/router is disconnected.")
    elif st:
        bits = [st["state"]]
        if st["latency_ms"] is not None:
            bits.append(f"latency {st['latency_ms']:.0f} ms")
        bits.append(f"{(st['drop_rate'] or 0) * 100:.0f}% pings lost")
        if st["obstructed_now"]:
            bits.append("OBSTRUCTED right now")
        if st["fraction_obstructed"] is not None:
            bits.append(f"{st['fraction_obstructed'] * 100:.2f}% of its sky view blocked")
        if st["uptime"] is not None:
            bits.append(f"dish up {dur(st['uptime'])}")
        if st["update_state"] and st["update_state"] not in ("IDLE", ""):
            bits.append(f"software update {st['update_state'].lower()}")
        lines.append("- Now: " + ", ".join(bits) + ".")
        lines.append("- Dish alerts: " + (", ".join(st["alerts"]) if st["alerts"] else "none") + ".")
    else:
        lines.append("- No reading from the dish yet.")

    if wins:
        secs = sum(w["seconds"] for w in wins) or 1
        full = sum(w["full"] for w in wins)
        obst = sum(w["obstructed"] for w in wins)
        unsch = sum(w["unscheduled"] for w in wins)
        other = max(0.0, full - obst - unsch)
        lost_pct = sum(w["lost"] for w in wins) / secs * 100
        covered = secs / 3600
        cov = "" if covered >= hours * 0.9 else f" (history covers {covered:.1f} h so far)"
        if full >= 1:
            lines.append(f"- Total outage time: {dur(full)}{cov}: obstructed {dur(obst)}, "
                         f"no satellite scheduled {dur(unsch)}, other {dur(other)}. "
                         f"Overall {lost_pct:.2f}% of pings lost.")
        else:
            lines.append(f"- Total outage time: none{cov}. Overall {lost_pct:.2f}% of pings lost.")
        p50 = median([w["rtt_p50"] for w in wins])
        p90 = max((w["rtt_p90"] for w in wins if w["rtt_p90"] is not None), default=None)
        if p50 is not None:
            lines.append(f"- Latency: typically {p50:.0f} ms" + (f", worst 15-minute stretch {p90:.0f} ms (90th percentile)."
                                                                   if p90 is not None else "."))
        down = sum(w["down_bytes"] for w in wins) / 1e9
        up = sum(w["up_bytes"] for w in wins) / 1e9
        lines.append(f"- Data used: {down:.1f} GB down, {up:.1f} GB up.")

    evs = outages(hours)
    outs = [e for e in evs if e["kind"] == "outage"]
    reboots = [e for e in evs if e["kind"] == "reboot"]
    if outs:
        longest = sorted(outs, key=lambda e: e["end"] - e["start"], reverse=True)[:4]
        lines.append(f"- Outages of 30 s or more: {len(outs)}. Longest: " + "; ".join(
            f"{local_time(e['start'])} for {dur(max(30, e['end'] - e['start']))} ({e['cause']})" for e in longest) + ".")
    else:
        lines.append("- Outages of 30 s or more: none. Shorter blips only show in the total above.")
    if reboots:
        lines.append("- Dish restarted: " + ", ".join(local_time(e["start"]) for e in reboots[-3:]) + ".")
    return lines


def homepage():
    with lock:
        st = state["status"]
        down = state["unreachable_since"]
    day = [e for e in outages(24) if e["kind"] == "outage"]
    out = {"state": "Not answering" if down else (st["state"].title() if st else "Waiting"),
           "latency": f"{st['latency_ms']:.0f} ms" if st and st.get("latency_ms") is not None else "-",
           "obstructed": f"{st['fraction_obstructed'] * 100:.2f}%" if st and st.get("fraction_obstructed") is not None else "-",
           "outages": f"{len(day)} ({dur(sum(max(30, e['end'] - e['start']) for e in day))})" if day else "0"}
    return out


def fresh():
    with lock:
        ok, down, err = state["status_ok"], state["unreachable_since"], state["status_error"]
    if down or not ok or time.time() - ok > STATUS_SECONDS * 6:
        return False, f"no answer from the dish ({err or 'starting'})"
    return True, "dish answering"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _hours(self, q, default=24):
        try:
            return min(max(float(q.get("hours", [default])[0]), 1), EVENT_DAYS * 24)
        except ValueError:
            return default

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/health":
            return self._send(200, "ok")
        if url.path == "/starlink":
            return self._send(200, "\n".join(summary(self._hours(q))))
        if url.path == "/outages":
            return self._send(200, json.dumps(outages(self._hours(q))), "application/json")
        if url.path == "/homepage":
            return self._send(200, json.dumps(homepage()), "application/json")
        if url.path == "/fresh":
            ok, msg = fresh()
            return self._send(200 if ok else 503, msg)
        return self._send(404, "not found")

    def log_message(self, *args):
        pass


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    load()
    log(f"using {TOOL or 'NO dish tool found'}; status every {STATUS_SECONDS}s, history every {HISTORY_SECONDS}s")
    threading.Thread(target=loop, daemon=True).start()
    try:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    finally:
        try:
            save()
        except Exception:
            pass


if __name__ == "__main__":
    main()
