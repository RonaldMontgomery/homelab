"""
log-digest: turns the last 24 hours of Docker container logs into a short,
de-duplicated list of errors that an AI assistant can summarise.

- Reads logs through a read-only Docker socket proxy (no write access).
- Keeps only lines that look like errors or warnings, minus an ignore list.
- Groups repeated lines and counts them.
- Masks private data (IP addresses, emails, tokens) but keeps names like Quad9.
- Remembers which errors it has seen before, so each one is labelled
  NEW or "recurring for N days" (the AI doesn't have to remember).

HTTP endpoints (port 8000):
  GET /digest?commit=1   build a digest and record it as today's run (the 7 am job)
  GET /digest            build a digest without changing what counts as "new"
  GET /digest?hours=6    look at a different time window
  GET /status            just the compact Gatus service summary (a few lines)
  GET /speed?days=1      internet speed summary from Speedtest Tracker (days=1..31)
  GET /history?days=7    uptime %, outages and response time per service (days=1..90)
  GET /history?service=jellyfin&days=30   the same for one service, listing each outage
  POST /save {"url": "..."}   save (and archive) a link in Shiori; also GET /save?url=...
                              The login happens here, so the AI never handles the
                              Shiori password or session token.
  GET /weekly            services + speed + climate + logs for the last 7 days (Sunday report)
  GET /climate?hours=24  room temperature/humidity summary from the climate collector
  GET /plugs?hours=24    smart plug states and on-time from the plugs collector
  GET /starlink?hours=24 the Starlink dish's own view: outages and why, latency, data used
  POST /plugs/set        {"plug": "Office", "state": "on"|"off"} (only plugs marked control)
  GET /containers        every container's state, uptime, exit code, and what restarted when
  GET /logs?service=homepage&lines=40&hours=24[&errors=1]   recent log lines (masked)
  GET /diagnose?service=homepage   container + Gatus + restarts + errors, with a likely explanation
  GET /health            returns "ok"

The digest starts with a compact summary of Gatus (what's down now, what had
problems in the window), so the AI never has to download Gatus's raw history.

Standard library only, so it runs on the plain python:alpine image.
"""

import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DOCKER_URL = os.environ.get("DOCKER_URL", "http://socket-proxy:2375").rstrip("/")
WINDOW_HOURS = float(os.environ.get("WINDOW_HOURS", "24"))
MAX_CHARS = int(os.environ.get("MAX_CHARS", "6000"))
MAX_GROUPS = int(os.environ.get("MAX_GROUPS", "20"))
MAX_LINE = int(os.environ.get("MAX_LINE", "300"))
PORT = int(os.environ.get("PORT", "8000"))
GATUS_URL = os.environ.get("GATUS_URL", "http://gatus:8080").rstrip("/")
SPEEDTEST_URL = os.environ.get("SPEEDTEST_URL", "http://speedtest-tracker").rstrip("/")
SPEEDTEST_API_TOKEN = os.environ.get("SPEEDTEST_API_TOKEN", "").strip()
SHIORI_URL = os.environ.get("SHIORI_URL", "http://shiori:8080").rstrip("/")
CLIMATE_URL = os.environ.get("CLIMATE_URL", "http://climate:8000").rstrip("/")
PLUGS_URL = os.environ.get("PLUGS_URL", "http://plugs:8000").rstrip("/")
STARLINK_URL = os.environ.get("STARLINK_URL", "http://starlink:8000").rstrip("/")
BESZEL_URL = os.environ.get("BESZEL_URL", "http://beszel:8090").rstrip("/")
BESZEL_USER = os.environ.get("BESZEL_USER", "").strip()
BESZEL_PASSWORD = os.environ.get("BESZEL_PASSWORD", "")
LAPTOP_NAME = os.environ.get("LAPTOP_NAME", "lab-laptop")
LAB_TZ = os.environ.get("TZ", "America/Denver")  # zone for "last seen" times
OUTAGE_MARGIN = 90  # seconds either side of a Starlink outage that still count as "during"
SHIORI_USER = os.environ.get("SHIORI_BOT_USER", "").strip()
SHIORI_PASSWORD = os.environ.get("SHIORI_BOT_PASSWORD", "")
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
IGNORE_FILE = os.environ.get("IGNORE_FILE", "/app/ignore.txt")
EXCLUDE_CONTAINERS = {
    c.strip() for c in os.environ.get("EXCLUDE_CONTAINERS", "").split(",") if c.strip()
}

ERROR_RE = re.compile(
    r"\b(error|errors|err|fail|failed|failure|fatal|panic|denied|refused|"
    r"timeout|timed out|unreachable|exception|critical|crash|crashed|"
    r"unauthorized|forbidden|cannot|could not|unable to)\b",
    re.IGNORECASE,
)
WARN_RE = re.compile(r"\b(warn|warning)\b", re.IGNORECASE)

# Explicit log levels. When a line states its level, that wins over keyword
# guessing: an INFO line that merely mentions "timeout" is not an error.
LEVEL_RES = [
    re.compile(r'"(?:level|lvl|severity)"\s*:\s*"(\w+)"', re.IGNORECASE),
    re.compile(r'\b(?:level|lvl|severity)\s*[=:]\s*"?(\w+)', re.IGNORECASE),
    re.compile(r"^\s*\[?(trace|debug|info|notice|warn|warning|error|err|fatal|crit|critical|panic)\]?(?=[\s:\]])", re.IGNORECASE),
    re.compile(r"^\s*\S{0,40}\s*\[(trace|debug|info|notice|warn|warning|error|err|fatal|crit|critical)\]", re.IGNORECASE),
]
# Short uppercase codes (zerolog style, used by Diun and others), optionally after a timezone like MST
LEVEL_RES.append(re.compile(r"^\s*(?:[A-Z]{2,5}\s+)?(TRC|DBG|INF|WRN|ERR|FTL|PNC)\b"))
QUIET_LEVELS = {"trace", "debug", "info", "notice", "trc", "dbg", "inf"}
WARN_LEVELS = {"warn", "warning", "wrn"}
ERROR_LEVELS = {"error", "err", "fatal", "crit", "critical", "panic", "ftl", "pnc"}
ZERO_COUNTER_RE = re.compile(r"\b\w+=0\b")  # "failed=0" / "errors=0" are good news, not errors


def classify(line):
    """Return "error", "warning" or None for a timestamp-stripped log line."""
    for r in LEVEL_RES:
        m = r.search(line)
        if m:
            level = m.group(1).lower()
            if level in QUIET_LEVELS:
                return None
            if level in WARN_LEVELS:
                return "warning"
            if level in ERROR_LEVELS:
                return "error"
            break  # unknown level word: fall back to keywords
    text = ZERO_COUNTER_RE.sub("", line)
    if ERROR_RE.search(text):
        return "error"
    if WARN_RE.search(text):
        return "warning"
    return None

# Things that are never useful in a signature or are private.
TIMESTAMP_RES = [
    re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"),
    re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"),
    re.compile(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),? \d{1,2} \w{3} \d{4}\b"),
]
UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# Full IPv6 (4+ groups, so times like 21:00:01 are not matched) or compressed (contains ::)
IPV6_RE = re.compile(
    r"\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b"
    r"|(?:\b[0-9a-fA-F]{1,4})?(?::[0-9a-fA-F]{1,4})*::(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4})*)?\b"
)
# DNS queries in AdGuard/dnsproxy logs reveal browsing history: hide the looked-up name
DNS_QUESTION_RE = re.compile(r'(?i)\b(question|qname|query|domain|host)=("[^"]*"|\S+)')
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
BEARER_RE = re.compile(r"(?i)\b(bearer|token|apikey|api_key|password|secret)([\"'=: ]+)[^\s\"',;]+")
LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")
HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{12,}\b")
BIG_NUM_RE = re.compile(r"(?<![\w.])\d{4,}(?![\w.])")
DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?(?:ns|µs|us|ms|s|m|h)\b")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SPACE_RE = re.compile(r"\s+")
EMPTY_BRACKETS_RE = re.compile(r"\[\s*\]|\(\s*\)")


def load_ignore_patterns():
    patterns = []
    try:
        with open(IGNORE_FILE, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    patterns.append(re.compile(line, re.IGNORECASE))
                except re.error as exc:
                    print(f"[log-digest] bad ignore pattern {line!r}: {exc}", file=sys.stderr)
    except FileNotFoundError:
        pass
    return patterns


def strip_timestamps(text):
    for r in TIMESTAMP_RES:
        text = r.sub("", text)
    return text


def privacy_mask(text):
    """Mask private values but keep the line readable. Run after strip_timestamps."""
    text = ANSI_RE.sub("", text)
    text = BEARER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    text = DNS_QUESTION_RE.sub(lambda m: f"{m.group(1)}=<hidden>", text)
    text = EMAIL_RE.sub("<email>", text)
    text = IPV4_RE.sub("<ip>", text)
    text = IPV6_RE.sub("<ip>", text)
    text = LONG_TOKEN_RE.sub("<token>", text)
    return text


def signature(text):
    """Normalise a (privacy-masked) line so repeats of the same error group together."""
    s = UUID_RE.sub("<id>", text)
    s = HEX_RE.sub("<hex>", s)
    s = DURATION_RE.sub("<dur>", s)
    s = BIG_NUM_RE.sub("<n>", s)
    s = SPACE_RE.sub(" ", s).strip(" -|:")
    return s.lower()


def display(text):
    s = privacy_mask(strip_timestamps(text))
    s = EMPTY_BRACKETS_RE.sub("", s)  # "[]" left behind by a stripped "[timestamp]"
    s = SPACE_RE.sub(" ", s).strip(" -|:")
    if len(s) > MAX_LINE:
        s = s[: MAX_LINE - 1] + "…"
    return s


def docker_get(path, raw=False):
    req = urllib.request.Request(DOCKER_URL + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
    return data if raw else json.loads(data)


def demux(data, tty):
    """Docker log streams are multiplexed (8-byte frame headers) unless the container uses a TTY."""
    if tty or not data or data[0] not in (0, 1, 2) or data[1:4] != b"\x00\x00\x00":
        return data.decode("utf-8", "replace")
    out, i = [], 0
    while i + 8 <= len(data):
        size = struct.unpack(">I", data[i + 4 : i + 8])[0]
        out.append(data[i + 8 : i + 8 + size])
        i += 8 + size
    return b"".join(out).decode("utf-8", "replace")


def parse_docker_time(value):
    if not value or value.startswith("0001-"):
        return None
    value = value.rstrip("Z")
    if "." in value:
        head, frac = value.split(".", 1)
        value = f"{head}.{frac[:6]}"
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def ago(dt, now):
    secs = int((now - dt).total_seconds())
    if secs < 90:
        return "just now"
    if secs < 5400:
        return f"{secs // 60} min ago"
    if secs < 172800:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} days ago"


def gatus_summary(hours=WINDOW_HOURS):
    """A few lines: which services are down now and which had problems in the window."""
    now = datetime.now(timezone.utc)
    window_start = now.timestamp() - hours * 3600
    try:
        endpoints = _fetch_gatus()
    except Exception as exc:
        return [f"SERVICES: could not read Gatus ({exc})."]

    down, flapped, up = [], [], 0
    for ep in endpoints:
        name = ep.get("name", "?")
        if ep.get("group"):
            name = f"{ep['group']} / {name}"
        results = [r for r in ep.get("results") or [] if parse_docker_time(r.get("timestamp", ""))]
        results.sort(key=lambda r: parse_docker_time(r["timestamp"]))
        if not results:
            continue
        latest = results[-1]
        events = [e for e in ep.get("events") or [] if parse_docker_time(e.get("timestamp", ""))]
        events.sort(key=lambda e: parse_docker_time(e["timestamp"]))

        if not latest.get("success", False):
            since = None
            for e in reversed(events):
                if e.get("type") == "UNHEALTHY":
                    since = parse_docker_time(e["timestamp"])
                    break
            errors = "; ".join((latest.get("errors") or [])[:1])
            detail = f" ({errors[:120]})" if errors else ""
            down.append(f"- DOWN now: {name}" + (f", failing since {ago(since, now)}" if since else "") + detail)
            continue

        up += 1
        incidents = []
        for i, e in enumerate(events):
            t = parse_docker_time(e["timestamp"])
            if e.get("type") != "UNHEALTHY" or t.timestamp() < window_start:
                continue
            recovered = next((parse_docker_time(x["timestamp"]) for x in events[i + 1 :] if x.get("type") == "HEALTHY"), None)
            if recovered:
                mins = max(1, int((recovered - t).total_seconds() // 60))
                incidents.append(f"down {ago(t, now)} for about {mins} min")
            else:
                incidents.append(f"down {ago(t, now)}")
        if incidents:
            flapped.append(f"- {name}: " + ", ".join(incidents[-3:]) + (f" (+{len(incidents) - 3} more)" if len(incidents) > 3 else ""))

    total = up + len(down)
    head = f"SERVICES (Gatus): {total} checked, {up} up, {len(down)} down."
    lines = [head] + down
    if flapped:
        span = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g} h"
        lines.append(f"Had problems in the last {span} but are up now:")
        lines += flapped
    return lines


def parse_any_time(value):
    """Speedtest Tracker dates may be ISO with Z/offset or 'YYYY-MM-DD HH:MM:SS' (UTC)."""
    if not value:
        return None
    v = value.strip().replace(" ", "T", 1)
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    if "." in v:
        head, rest = v.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())[:6]
        tz = rest[len("".join(ch for ch in rest if ch.isdigit())):]
        v = f"{head}.{frac}{tz}" if frac else head + tz
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _mbps(result, key):
    bits = result.get(f"{key}_bits")
    if isinstance(bits, (int, float)) and bits > 0:
        return bits / 1e6
    raw = result.get(key)
    if isinstance(raw, (int, float)) and raw > 0:
        return raw * 8 / 1e6  # Ookla reports bytes per second
    return None


def _median(values):
    v = sorted(values)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def speed_summary(days=1):
    """A few lines summarising internet speed tests over the last `days` days."""
    if not SPEEDTEST_API_TOKEN:
        return ["SPEED: no Speedtest Tracker API token configured (set HOMEPAGE_SPEEDTEST_KEY in .env)."]
    now = datetime.now(timezone.utc)
    start = now.timestamp() - days * 86400
    start_date = datetime.fromtimestamp(start - 86400, timezone.utc).strftime("%Y-%m-%d")
    url = (f"{SPEEDTEST_URL}/api/v1/results?per.page=500&sort=-created_at"
           f"&filter%5Bstart_at%5D={start_date}")
    try:
        req = urllib.request.Request(url, headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {SPEEDTEST_API_TOKEN}",
        })
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        hint = " (token wrong or missing results:read)" if exc.code in (401, 403) else ""
        return [f"SPEED: Speedtest Tracker returned HTTP {exc.code}{hint}."]
    except Exception as exc:
        return [f"SPEED: could not read Speedtest Tracker ({exc})."]

    rows = []
    for r in payload.get("data") or []:
        t = parse_any_time(r.get("created_at"))
        if not t or t.timestamp() < start:
            continue
        rows.append((t, r))
    rows.sort(key=lambda x: x[0])
    label = "24 h" if days == 1 else f"{days:g} days"
    if not rows:
        return [f"SPEED (last {label}): no tests found."]

    ok = [(t, r) for t, r in rows if str(r.get("status", "completed")).lower() == "completed" and _mbps(r, "download")]
    failed = len(rows) - len(ok)
    lines = [f"SPEED (last {label}): {len(rows)} tests, {len(ok)} completed, {failed} failed."]
    if ok:
        downs = [_mbps(r, "download") for _, r in ok]
        ups = [_mbps(r, "upload") or 0 for _, r in ok]
        pings = [float(r.get("ping") or 0) for _, r in ok if r.get("ping") is not None]
        lines.append(
            f"- Download Mbps: median {_median(downs):.0f}, min {min(downs):.0f}, max {max(downs):.0f}"
        )
        lines.append(
            f"- Upload Mbps: median {_median(ups):.0f}, min {min(ups):.0f}, max {max(ups):.0f}"
        )
        if pings:
            lines.append(f"- Ping ms: median {_median(pings):.0f}, worst {max(pings):.0f}")
        t, r = ok[-1]
        lines.append(
            f"- Latest: {_mbps(r, 'download'):.0f} down / {(_mbps(r, 'upload') or 0):.0f} up Mbps, "
            f"ping {float(r.get('ping') or 0):.0f} ms, {ago(t, now)} ({t:%Y-%m-%d %H:%M} UTC)"
        )
        med = _median(downs)
        slow = sorted([(d, t) for d, (t, _) in zip(downs, ok) if d < 0.6 * med])[:3]
        if slow:
            lines.append("- Slow tests (under 60% of median download): " + "; ".join(
                f"{d:.0f} Mbps at {t:%a %H:%M} UTC" for d, t in slow
            ))
        unhealthy = [t for t, r in ok if r.get("healthy") is False]
        if unhealthy:
            lines.append(f"- {len(unhealthy)} test(s) below your Speedtest Tracker thresholds.")
    return lines


def _gatus_get(path):
    req = urllib.request.Request(GATUS_URL + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _gatus_key(ep):
    if ep.get("key"):
        return ep["key"]
    def clean(x):
        x = (x or "").lower()
        for ch in " /_,.#+&":
            x = x.replace(ch, "-")
        return x
    return clean(ep.get("group")) + "_" + clean(ep.get("name"))


def _fetch_gatus():
    """All endpoints with results AND events.

    The list endpoint (/api/v1/endpoints/statuses) never includes events, so
    each endpoint's own /statuses page is fetched to get its up/down history.
    """
    endpoints = _gatus_get("/api/v1/endpoints/statuses")
    for ep in endpoints:
        try:
            key = urllib.parse.quote(_gatus_key(ep), safe="")
            full = _gatus_get(f"/api/v1/endpoints/{key}/statuses?page=1&pageSize=100")
            ep["events"] = full.get("events") or []
            if full.get("results"):
                ep["results"] = full["results"]
        except Exception as exc:
            print(f"[log-digest] Gatus events for {ep.get('name')}: {exc}", flush=True)
    return endpoints


def _outages(events, now):
    """List of (start, end_or_None) down periods from Gatus events, oldest first."""
    evs = sorted(
        [(parse_docker_time(e.get("timestamp", "")), e.get("type")) for e in events or []],
        key=lambda x: x[0] or now,
    )
    out, start = [], None
    for t, typ in evs:
        if t is None:
            continue
        if typ == "UNHEALTHY" and start is None:
            start = t
        elif typ in ("HEALTHY", "START") and start is not None:
            out.append((start, t))
            start = None
    if start is not None:
        out.append((start, None))
    return out


def _fmt_dur(seconds):
    m = int(seconds // 60)
    if m < 1:
        return "under 1 min"
    if m < 120:
        return f"{m} min"
    h = m / 60
    return f"{h:.1f} h" if h < 48 else f"{h / 24:.1f} days"


def gatus_history(days=7, service=None):
    now = datetime.now(timezone.utc)
    win_start = now.timestamp() - days * 86400
    try:
        endpoints = _fetch_gatus()
    except Exception as exc:
        return [f"HISTORY: could not read Gatus ({exc})."]

    if service:
        needle = service.lower().strip()
        endpoints = [e for e in endpoints
                     if needle in (e.get("name", "") + " " + (e.get("group") or "")).lower()]
        if not endpoints:
            return [f"HISTORY: no service matching '{service}'."]

    span = f"{days:g} day" + ("" if days == 1 else "s")
    lines = [f"HISTORY (last {span}):"]
    oldest_seen = None
    for ep in sorted(endpoints, key=lambda e: ((e.get("group") or ""), e.get("name", ""))):
        name = ep.get("name", "?") + (f" ({ep['group']})" if ep.get("group") else "")
        events = ep.get("events") or []
        times = [parse_docker_time(e.get("timestamp", "")) for e in events]
        times = [t for t in times if t]
        cover_start = max(win_start, min(times).timestamp()) if times else win_start
        if times:
            oldest_seen = min(times) if oldest_seen is None else min(oldest_seen, min(times))
        covered = max(1.0, now.timestamp() - cover_start)

        down_secs, in_window = 0.0, []
        for start, end in _outages(events, now):
            s_ts = start.timestamp()
            e_ts = (end or now).timestamp()
            lo, hi = max(s_ts, cover_start), min(e_ts, now.timestamp())
            if hi > lo:
                down_secs += hi - lo
                in_window.append((start, end))
        uptime = 100.0 * (1 - down_secs / covered)

        results = [r for r in ep.get("results") or [] if parse_docker_time(r.get("timestamp", ""))]
        durs = [r.get("duration", 0) / 1e6 for r in results
                if r.get("success") and isinstance(r.get("duration"), (int, float))]
        avg_ms = f", avg response {sum(durs) / len(durs):.0f} ms" if durs else ""
        latest_ok = None
        if results:
            latest_ok = max(results, key=lambda r: parse_docker_time(r["timestamp"])).get("success")
        state = "DOWN right now" if latest_ok is False else "UP right now"

        uptime_txt = "100%" if down_secs == 0 else f"{uptime:.2f}%"
        summary = f"- {name}: {state}, uptime {uptime_txt}, {len(in_window)} outage(s){avg_ms}"
        if in_window and not service:
            s0, e0 = in_window[-1]
            summary += (f"; last outage started {ago(s0, now)}, lasted {_fmt_dur((e0 - s0).total_seconds())}, recovered"
                        if e0 else f"; outage started {ago(s0, now)}, still down")
        lines.append(summary)
        if service:
            for s0, e0 in in_window[-10:]:
                dur = _fmt_dur(((e0 or now) - s0).total_seconds())
                if e0:
                    lines.append(f"    past outage: {s0:%a %H:%M} to {e0:%H:%M} UTC ({ago(s0, now)}), lasted {dur}, recovered")
                else:
                    lines.append(f"    CURRENT outage: since {s0:%a %H:%M} UTC ({ago(s0, now)}), {dur} so far, still down")
            if len(in_window) > 10:
                lines.append(f"    (+{len(in_window) - 10} earlier outages)")

    if oldest_seen and oldest_seen.timestamp() > win_start + 3600:
        lines.append(f"Note: Gatus history only goes back {ago(oldest_seen, now).replace(' ago', '')}, so figures cover that period, not the full {span}.")
    return lines


_shiori_token = {"value": None, "at": 0.0}
_shiori_lock = threading.Lock()


def _shiori_request(path, body, token=None, timeout=30):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(SHIORI_URL + path, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else {}


def _shiori_login(force=False):
    with _shiori_lock:
        if not force and _shiori_token["value"] and time.time() - _shiori_token["at"] < 3600:
            return _shiori_token["value"]
        data = _shiori_request("/api/v1/auth/login",
                               {"username": SHIORI_USER, "password": SHIORI_PASSWORD, "remember_me": True})
        msg = data.get("message") if isinstance(data.get("message"), dict) else data
        token = msg.get("token")
        if not token:
            raise RuntimeError("login response had no token")
        _shiori_token.update(value=token, at=time.time())
        return token


def _check_url(url):
    """Only real public web pages: Shiori fetches the page itself, so don't let it
    be pointed at services inside the homelab."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return "that doesn't look like a link"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "only http:// and https:// links can be saved"
    host = parts.hostname.lower()
    if host in ("localhost",) or "." not in host or host.endswith((".local", ".internal", ".lan", ".home.arpa")):
        return "links to this PC or the home network can't be saved"
    if IPV4_RE.fullmatch(host):
        a, b = (int(x) for x in host.split(".")[:2])
        if a in (10, 127, 0) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168) or (a == 169 and b == 254) or (a == 100 and 64 <= b <= 127):
            return "links to private network addresses can't be saved"
    if ":" in host:
        return "links to raw IPv6 addresses can't be saved"
    return None


def shiori_save(url):
    if not SHIORI_USER or not SHIORI_PASSWORD:
        return 503, "SAVE FAILED: no Shiori login configured for log-digest (set SHIORI_BOT_USER and SHIORI_BOT_PASSWORD in .env)."
    problem = _check_url(url or "")
    if problem:
        return 400, f"SAVE FAILED: {problem}."
    url = url.strip()
    body = {"url": url, "createArchive": True, "public": 0, "tags": [], "title": "", "excerpt": ""}
    last_error = None
    for attempt in (1, 2):
        stage = "login"
        try:
            token = _shiori_login(force=(attempt == 2))
            stage = "save"
            saved = _shiori_request("/api/bookmarks", body, token=token, timeout=150)
            title = (saved.get("title") or "").strip() if isinstance(saved, dict) else ""
            return 200, f"Saved: {title or url}"
        except urllib.error.HTTPError as exc:
            last_error = f"{stage} step returned HTTP {exc.code}"
            if stage == "login" and 400 <= exc.code < 500:
                return 502, "SAVE FAILED: Shiori rejected the bot's login (check SHIORI_BOT_USER/PASSWORD in .env)."
        except Exception as exc:  # Shiori drops the connection when it panics
            last_error = f"{stage} step failed ({exc.__class__.__name__}: {exc})"
        _shiori_token.update(value=None, at=0.0)  # retry once with a fresh login
    hint = ""
    if last_error and last_error.startswith("save"):
        hint = " If this keeps happening, check that Shiori's 'assistant' account is an owner, and look at: docker logs shiori --tail 30"
    return 502, f"SAVE FAILED: {last_error}.{hint}"


def climate_lines(hours=24):
    """Room sensor summary from the climate collector; quiet if it isn't installed."""
    try:
        with urllib.request.urlopen(f"{CLIMATE_URL}/climate?hours={hours:g}", timeout=10) as resp:
            text = resp.read().decode("utf-8", "replace").strip()
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), socket.gaierror):
            return []  # no climate container: leave the section out
        return [f"CLIMATE: collector not reachable ({exc})."]
    except Exception as exc:
        return [f"CLIMATE: collector not reachable ({exc})."]
    return text.splitlines()


def plugs_lines(hours=24):
    """Smart plug summary from the plugs collector; quiet if it isn't installed."""
    try:
        with urllib.request.urlopen(f"{PLUGS_URL}/plugs?hours={hours:g}", timeout=15) as resp:
            text = resp.read().decode("utf-8", "replace").strip()
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), socket.gaierror):
            return []  # no plugs container: leave the section out
        return [f"PLUGS: collector not reachable ({exc})."]
    except Exception as exc:
        return [f"PLUGS: collector not reachable ({exc})."]
    return text.splitlines()


def starlink_lines(hours=24):
    """Starlink dish summary from the starlink collector; quiet if it isn't installed."""
    try:
        with urllib.request.urlopen(f"{STARLINK_URL}/starlink?hours={hours:g}", timeout=15) as resp:
            text = resp.read().decode("utf-8", "replace").strip()
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), socket.gaierror):
            return []
        return [f"STARLINK: collector not reachable ({exc})."]
    except Exception as exc:
        return [f"STARLINK: collector not reachable ({exc})."]
    return text.splitlines()


def starlink_outages(hours=24):
    """[(start, end), ...] in epoch seconds, or [] if there is no starlink collector."""
    try:
        with urllib.request.urlopen(f"{STARLINK_URL}/outages?hours={hours:g}", timeout=10) as resp:
            evs = json.loads(resp.read())
        return [(e["start"] - OUTAGE_MARGIN, e["end"] + OUTAGE_MARGIN) for e in evs if e.get("kind") == "outage"]
    except Exception:
        return []


def plugs_set(body):
    req = urllib.request.Request(PLUGS_URL + "/set", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return 502, f"FAILED: plugs collector not reachable ({exc})."


# ------------------------------------------------------------------ troubleshooting (read-only)
# Gatus endpoint name -> container name, where they differ.
GATUS_TO_CONTAINER = {
    "adguard dns": "adguard", "zeroclaw assistant": "zeroclaw", "log digest": "log-digest",
    "speedtest tracker": "speedtest-tracker", "climate sensors": "climate",
    "mqtt broker": "mosquitto", "smart plugs": "plugs", "starlink dish": "starlink",
}
# Everyday words people use for a service -> container name.
SERVICE_ALIASES = dict(GATUS_TO_CONTAINER, **{
    "mqtt": "mosquitto", "broker": "mosquitto", "dns": "adguard", "ad blocker": "adguard",
    "assistant": "zeroclaw", "bot": "zeroclaw", "speedtest": "speedtest-tracker",
    "speed test": "speedtest-tracker", "backups": "backrest", "backup": "backrest", "rss": "fusion",
    "bookmarks": "shiori", "dashboard": "homepage", "start page": "homepage", "logs": "dozzle",
    "sensors": "climate", "plugs": "plugs", "monitoring": "beszel",
    "updates": "dockhand", "updater": "dockhand", "auto-update": "dockhand",
    "dish": "starlink", "satellite": "starlink",
})
EXIT_CODES = {
    0: "exited normally (stopped on purpose, or the app finished)",
    1: "the app quit with an error (see its logs)",
    2: "the app quit because of a bad setting or command",
    125: "Docker couldn't start it (bad compose settings)",
    126: "its start command couldn't run",
    127: "its start command wasn't found",
    137: "killed: out of memory, or forced to stop",
    139: "crashed (segmentation fault)",
    143: "stopped normally by Docker (e.g. restart, update or shutdown)",
}
CLUSTER_GAP = 300      # starts within 5 min of each other belong to one event
DIAG_MAX_CHARS = 4000


def _hm(dt):
    return f"{dt:%a %H:%M} UTC"


def container_infos():
    out = []
    for c in docker_get("/containers/json?all=1"):
        name = (c.get("Names") or ["?"])[0].lstrip("/")
        if name in EXCLUDE_CONTAINERS:
            continue
        info = docker_get(f"/containers/{c['Id']}/json")
        st = info.get("State", {})
        out.append({
            "name": name, "id": c["Id"],
            "status": st.get("Status", "?"),
            "health": (st.get("Health") or {}).get("Status"),
            "started": parse_docker_time(st.get("StartedAt")),
            "finished": parse_docker_time(st.get("FinishedAt")),
            "created": parse_docker_time(info.get("Created")),
            "exit": st.get("ExitCode"), "oom": bool(st.get("OOMKilled")),
            "restarts": info.get("RestartCount", 0), "error": st.get("Error") or "",
            "tty": bool(info.get("Config", {}).get("Tty")),
        })
    return sorted(out, key=lambda x: x["name"])


def restart_clusters(infos, now, hours=48):
    """Group recent container start times into events. Returns list of dicts, oldest first."""
    starts = sorted((i["started"], i["name"]) for i in infos
                    if i["status"] in ("running", "restarting") and i["started"]
                    and (now - i["started"]).total_seconds() < hours * 3600)
    clusters = []
    for t, name in starts:
        if clusters and (t - clusters[-1]["last"]).total_seconds() <= CLUSTER_GAP:
            clusters[-1]["names"].append(name)
            clusters[-1]["last"] = t
        else:
            clusters.append({"first": t, "last": t, "names": [name]})
    total = len(infos)
    for c in clusters:
        c["mass"] = len(c["names"]) >= max(3, total // 2)
    return clusters


def _exit_txt(i):
    code = i["exit"]
    meaning = "out of memory" if i["oom"] else EXIT_CODES.get(code, "the app quit unexpectedly")
    return f"exit code {code}: {meaning}"


def _status_line(i, now):
    if i["status"] == "running":
        up = _fmt_dur((now - i["started"]).total_seconds()) if i["started"] else "?"
        s = f"- {i['name']}: running, up {up} (since {_hm(i['started'])})" if i["started"] else f"- {i['name']}: running"
        if i["health"]:
            s += f", health {i['health']}"
        if i["restarts"]:
            s += f", restarted by Docker {i['restarts']} time(s) since it was created"
        return s
    if i["status"] == "restarting":
        return (f"- {i['name']}: CRASH-LOOPING (keeps restarting), {i['restarts']} restarts so far; "
                f"last {_exit_txt(i)}")
    when = f" {ago(i['finished'], now)}" if i["finished"] else ""
    err = f"; Docker says: {i['error'][:150]}" if i["error"] else ""
    return f"- {i['name']}: {i['status'].upper()}{when}, {_exit_txt(i)}{err}"


def _pattern_lines(clusters, infos, now):
    lines = []
    total = len(infos)
    for c in clusters:
        n = len(c["names"])
        if c["mass"]:
            lines.append(f"- {_hm(c['first'])} ({ago(c['first'], now)}): {n} of {total} containers started "
                         "within a few minutes -> the PC or Docker Desktop restarted (e.g. Windows update, "
                         "power cut). Everything that came back up recovered by itself.")
        else:
            for name in c["names"]:
                i = next(x for x in infos if x["name"] == name)
                if i["status"] == "restarting":
                    lines.append(f"- now: {name} is crash-looping ({i['restarts']} restarts so far).")
                    continue
                recreated = i["created"] and abs((i["started"] - i["created"]).total_seconds()) < 120
                why = ("was recreated (an update or a settings change)" if recreated
                       else f"was restarted on its own (by hand, an update script, or Docker after a crash; "
                            f"Docker restart count {i['restarts']})")
                lines.append(f"- {_hm(i['started'])} ({ago(i['started'], now)}): {name} {why}.")
    return lines or ["- No container started in the last 48 h; nothing has restarted."]


def containers_report():
    now = datetime.now(timezone.utc)
    infos = container_infos()
    running = sum(1 for i in infos if i["status"] == "running")
    bad = [i for i in infos if i["status"] != "running" or i["health"] == "unhealthy"]
    lines = [f"CONTAINERS: {len(infos)} total, {running} running, {len(infos) - running} not running"
             + (f", {sum(1 for i in infos if i['health'] == 'unhealthy')} unhealthy" if any(i['health'] == 'unhealthy' for i in infos) else "")
             + ". Times are UTC."]
    if bad:
        lines.append("PROBLEMS:")
        lines += [_status_line(i, now) for i in bad]
    lines.append("ALL:")
    lines += [_status_line(i, now) for i in infos if i not in bad]
    lines.append("RESTARTS (last 48 h):")
    lines += _pattern_lines(restart_clusters(infos, now), infos, now)
    return "\n".join(lines)


def _find_container(infos, service):
    needle = (service or "").strip().lower()
    if not needle:
        return None, []
    exact = [i for i in infos if i["name"].lower() == needle]
    if exact:
        return exact[0], []
    alias = SERVICE_ALIASES.get(needle) or next(
        (v for k, v in SERVICE_ALIASES.items() if needle in k or k in needle), None)
    if alias:
        hit = [i for i in infos if i["name"].lower() == alias]
        if hit:
            return hit[0], []
    loose = [i for i in infos if needle.replace(" ", "-") in i["name"].lower()
             or i["name"].lower() in needle.replace(" ", "-")]
    if len(loose) == 1:
        return loose[0], []
    return None, loose


def _log_lines(i, hours, limit, errors_only):
    since = int(time.time() - hours * 3600)
    raw = docker_get(f"/containers/{i['id']}/logs?stdout=1&stderr=1&timestamps=1&since={since}"
                     f"&tail={limit if not errors_only else 2000}", raw=True)
    out = []
    for line in demux(raw, i["tty"]).splitlines():
        ts, _, msg = line.partition(" ")
        t = parse_docker_time(ts)
        if t is None:
            ts, msg = "", line
        if not msg.strip():
            continue
        if errors_only and classify(strip_timestamps(ANSI_RE.sub("", msg))) is None:
            continue
        text = display(msg)
        stamp = f"{t:%H:%M}" if t else "--:--"
        if out and out[-1][2] == signature(text):
            out[-1][3] += 1
            continue
        out.append([stamp, text, signature(text), 1])
    out = out[-limit:]
    return [f"{s} {txt}" + (f"  (x{n})" if n > 1 else "") for s, txt, _, n in out]


def _cap(lines, header):
    text = "\n".join(lines)
    if len(text) <= DIAG_MAX_CHARS:
        return text
    keep = [header]
    size = len(header)
    for l in reversed(lines[1:]):
        if size + len(l) + 1 > DIAG_MAX_CHARS - 40:
            break
        keep.insert(1, l)
        size += len(l) + 1
    keep.insert(1, "(older lines cut to keep this short)")
    return "\n".join(keep)


def logs_report(service, hours=24, lines=40, errors_only=False):
    infos = container_infos()
    i, candidates = _find_container(infos, service)
    if not i:
        names = ", ".join(x["name"] for x in (candidates or infos))
        return f"LOGS: no single container matches '{service}'. Containers: {names}."
    hours = min(max(hours, 0.25), 168)
    lines = min(max(int(lines), 5), 150)
    body = _log_lines(i, hours, lines, errors_only)
    kind = "warnings/errors" if errors_only else "lines"
    header = (f"LOGS {i['name']} (last {len(body)} {kind} from the past {hours:g} h; times UTC; "
              "private values masked):")
    if not body:
        return header + "\n- (nothing" + (" that looks like a warning or error" if errors_only else "") + ")"
    return _cap([header] + body, header)


def diagnose_report(service):
    now = datetime.now(timezone.utc)
    infos = container_infos()
    i, candidates = _find_container(infos, service)
    clusters = restart_clusters(infos, now)
    lines = [f"DIAGNOSIS for '{service}' (times UTC):"]

    # Gatus view: use Gatus's own name for this container when we know it
    rev = {v: k for k, v in GATUS_TO_CONTAINER.items()}
    gatus_needle = rev.get(i["name"], i["name"].replace("-", " ")) if i else (service or "")
    gatus = gatus_history(2, gatus_needle)
    if gatus and gatus[0].startswith("HISTORY: no service") and gatus_needle != service:
        gatus = gatus_history(2, service)
    outages = []
    try:
        for ep in _fetch_gatus():
            n = (ep.get("name", "") + " " + (ep.get("group") or "")).lower()
            if gatus_needle.lower() in n:
                outages += _outages(ep.get("events"), now)
    except Exception:
        pass

    if not i and not candidates:
        lines.append(f"- Not a Docker container (e.g. Jellyfin runs on Windows itself), so only Gatus's checks are available.")
    elif not i:
        lines.append(f"- Several containers match: {', '.join(x['name'] for x in candidates)}. Ask which one.")
        return "\n".join(lines)
    else:
        lines.append("CONTAINER:")
        lines.append(_status_line(i, now))
    lines.append("GATUS (last 2 days):")
    lines += ["  " + l for l in gatus[1:]] if len(gatus) > 1 else ["  " + gatus[0]]

    # Explanation
    verdict = []
    if i:
        if i["status"] == "restarting":
            verdict.append(f"It is crash-looping: it starts, fails and restarts. The cause is in its error lines below ({_exit_txt(i)}).")
        elif i["status"] != "running":
            verdict.append(f"It is stopped ({_exit_txt(i)}). Start it with: docker compose up -d {i['name']}")
        elif i["health"] == "unhealthy":
            verdict.append("It is running but failing its own health check; see the error lines below.")
    recent = [(s, e) for s, e in outages if (now - s).total_seconds() < 48 * 3600]
    for s, e in recent[-3:]:
        match = next((c for c in clusters if c["mass"]
                      and abs((s - c["first"]).total_seconds()) < 900), None)
        when = f"{_hm(s)} ({ago(s, now)})"
        if i and i["status"] != "running" and not e:
            verdict.append(f"The outage since {when} is caused by the container problem above.")
        elif match:
            verdict.append(f"The outage at {when} matches the PC/Docker Desktop restart at {_hm(match['first'])}: "
                           "everything restarted at once" + (", and it recovered by itself." if e else ", but this one has NOT come back."))
        elif i and i["started"] and abs((s - i["started"]).total_seconds()) < 900:
            verdict.append(f"The outage at {when} matches this container restarting on its own at {_hm(i['started'])}.")
        else:
            verdict.append(f"The outage at {when} doesn't match any container restart"
                           + (", so the container kept running and the app itself stopped answering for a while "
                              "(overloaded, stuck, or a network hiccup)." if i else "."))
    if i and i["status"] == "running" and i["health"] != "unhealthy" and not recent:
        verdict.append("No problems in the last 2 days: running normally and Gatus saw no outages.")
    lines.append("LIKELY EXPLANATION:")
    lines += [f"- {v}" for v in verdict] or ["- Nothing conclusive from status and history alone."]

    if i:
        errs = _log_lines(i, 24, 15, errors_only=True)
        lines.append(f"RECENT WARNINGS/ERRORS in its log (last 24 h, newest last):")
        lines += [f"  {l}" for l in errs] or ["  (none)"]
    return _cap(lines, lines[0])


# ------------------------------------------------------------------ laptop health (read-only)
# Reads the lab laptop's stats from the Beszel hub. Only the login is a POST;
# everything else is read-only GET. Every request has a 5-second timeout.

BESZEL_TIMEOUT = 5  # seconds
BATTERY_STATES = {1: "empty", 2: "full", 3: "charging", 4: "discharging", 5: "idle"}
LAPTOP_DISK_WARN_PCT = 85.0
LAPTOP_TEMP_WARN_C = 85.0
LAPTOP_STATS_SAMPLES = 15  # stats records kept (1-minute samples), for averages and peaks

_beszel_token = {"value": None, "at": 0.0}
_beszel_lock = threading.Lock()


def _beszel_login(force=False):
    """Login to the Beszel hub (the only POST) and cache the token for an hour."""
    with _beszel_lock:
        if not force and _beszel_token["value"] and time.time() - _beszel_token["at"] < 3600:
            return _beszel_token["value"]
        if not BESZEL_USER or not BESZEL_PASSWORD:
            raise RuntimeError("no Beszel login configured (set BESZEL_USER and BESZEL_PASSWORD in .env)")
        req = urllib.request.Request(
            BESZEL_URL + "/api/collections/users/auth-with-password",
            data=json.dumps({"identity": BESZEL_USER, "password": BESZEL_PASSWORD}).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=BESZEL_TIMEOUT) as resp:
            token = (json.loads(resp.read()) or {}).get("token")
        if not token:
            raise RuntimeError("login response had no token")
        _beszel_token.update(value=token, at=time.time())
        return token


def _beszel_get(path, token):
    req = urllib.request.Request(BESZEL_URL + path, headers={"Accept": "application/json", "Authorization": token})
    with urllib.request.urlopen(req, timeout=BESZEL_TIMEOUT) as resp:
        return json.loads(resp.read())


def _lab_local(ts):
    """A datetime in the lab's time zone (TZ env, default America/Denver)."""
    try:
        return datetime.fromtimestamp(ts, ZoneInfo(LAB_TZ))
    except Exception:  # unknown zone name or missing tz data
        return datetime.fromtimestamp(ts, timezone.utc)


def _beszel_time(text):
    """Beszel's '2026-12-28 19:53:40.123Z' as a unix time, or None."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def laptop_report():
    """A short plain-text health summary of the lab laptop, read from Beszel.

    Never raises and never includes the password, token or any address.
    """
    prefix = "Lab laptop"
    try:
        path = "/api/collections/systems/records?filter=" + urllib.parse.quote(f"(name='{LAPTOP_NAME}')", safe="")
        token = _beszel_login()
        try:
            hits = _beszel_get(path, token).get("items") or []
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            hits = []
        if not hits:  # an expired login gives a 401 or an empty list, so log in again once
            token = _beszel_login(force=True)
            hits = _beszel_get(path, token).get("items") or []
        if not hits:
            return (f"{prefix}: no system named '{LAPTOP_NAME}' in Beszel, "
                    "or the Beszel account has no access to it.")
        system = hits[0]
        info = system.get("info") or {}
        if system.get("status") != "up":
            # older hubs have no "ls"; "updated" is when the hub marked the laptop down
            last = info.get("ls") or _beszel_time(system.get("updated"))
            when = f"{_lab_local(last):%Y-%m-%d %H:%M %Z}" if last else "unknown"
            return f"{prefix}: off (last seen {when})"

        stats_records = _beszel_get(
            f"/api/collections/system_stats/records?filter={urllib.parse.quote(f"(system='{system['id']}' && type='1m')", safe='')}"
            f"&sort=-created&perPage={LAPTOP_STATS_SAMPLES}",
            token,
        ).get("items") or []
        samples = [r.get("stats") or {} for r in stats_records]
        latest = samples[0] if samples else {}

        # fallbacks so percent-only agents still produce a report
        cpu_now = latest.get("cpu", info.get("cpu"))
        cpu_avg = _laptop_avg([s.get("cpu") for s in samples if isinstance(s.get("cpu"), (int, float))], cpu_now)
        mem_pct = latest.get("mp", info.get("mp"))
        disk_pct = latest.get("dp", info.get("dp"))
        temps = [max(s["t"].values()) for s in samples if isinstance(s.get("t"), dict) and s["t"]]
        temp = temps[0] if temps else None
        peak_temp = max(temps) if len(temps) > 1 else None
        battery = latest.get("bat") or info.get("bat")

        lines = [f"{prefix}: WARNING" if _laptop_bad(disk_pct, temp) else f"{prefix}: OK"]
        up = info.get("u")
        if up:
            lines.append(f"Online, up {_laptop_uptime(up)}")
        if cpu_avg is not None:
            mem_txt = _laptop_mem(latest)
            lines.append(f"CPU {cpu_avg:.0f}% average" + (f", memory {mem_txt}" if mem_txt else ""))
        elif mem_pct is not None:
            lines.append(f"Memory {mem_pct:.0f}%")
        if disk_pct is not None:
            lines.append(f"Disk {disk_pct:.0f}% full")
        if temp is not None:
            lines.append(f"Temperature {temp:.0f} C" + (f", peak {peak_temp:.0f} C" if peak_temp is not None else ""))
        bat_line = _laptop_battery(battery)
        if bat_line:
            lines.append("Battery " + bat_line)
        return "\n".join(lines)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403) and "auth-with-password" in (exc.url or ""):
            return f"{prefix}: Beszel rejected the login (check BESZEL_USER / BESZEL_PASSWORD in .env)."
        return f"{prefix}: Beszel hub returned HTTP {exc.code}."
    except Exception as exc:
        return f"{prefix}: Beszel hub not reachable ({exc})."


def _laptop_bad(disk_pct, temp):
    return (disk_pct is not None and disk_pct > LAPTOP_DISK_WARN_PCT) or (
        temp is not None and temp > LAPTOP_TEMP_WARN_C
    )


def _laptop_avg(values, fallback):
    return sum(values) / len(values) if values else fallback


def _laptop_uptime(seconds):
    if seconds >= 86400:
        days = seconds / 86400
        return f"{days:.1f} days" if days < 30 else f"{days / 30:.1f} months"
    return f"{seconds / 3600:.1f} h"


def _laptop_mem(stats):
    total = used = None
    mem = stats.get("mem")
    if isinstance(mem, (list, tuple)) and len(mem) >= 2 and mem[0]:
        total, used = mem[0] / 2**30, mem[1] / 2**30
    elif isinstance(stats.get("m"), (int, float)) and stats.get("m", 0) > 0:
        total, used = stats["m"], stats.get("mu", 0)
    if not total:
        return None
    return f"{used:.1f} of {total:.1f} GB"


def _laptop_battery(battery):
    try:
        pct, state = int(battery[0]), int(battery[1])
    except (TypeError, IndexError, ValueError):
        return None
    if not 0 < pct <= 100:
        return None
    out = f"{pct}%"
    label = BATTERY_STATES.get(state)
    if label and label not in ("empty", "full"):
        out += f", {label}"
    return out


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"runs": 0, "seen": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


_lock = threading.Lock()


def build_digest(hours=WINDOW_HOURS, commit=False):
    now = datetime.now(timezone.utc)
    since = int(time.time() - hours * 3600)
    ignore = load_ignore_patterns()

    containers = docker_get("/containers/json?all=1")
    groups = {}  # sig -> dict
    checked, problems = [], []

    for c in containers:
        name = (c.get("Names") or ["?"])[0].lstrip("/")
        if name in EXCLUDE_CONTAINERS:
            continue
        info = docker_get(f"/containers/{c['Id']}/json")
        state = info.get("State", {})
        tty = bool(info.get("Config", {}).get("Tty"))
        checked.append(name)

        status = state.get("Status", "")
        started = parse_docker_time(state.get("StartedAt"))
        finished = parse_docker_time(state.get("FinishedAt"))
        if status != "running":
            when = f", stopped {int((now - finished).total_seconds() // 3600)}h ago" if finished else ""
            problems.append(f"{name}: not running (status {status}, exit code {state.get('ExitCode')}{when})")
        elif started and (now - started).total_seconds() < hours * 3600 and info.get("RestartCount", 0) > 0:
            problems.append(f"{name}: restarted by Docker {info['RestartCount']} time(s), last start {int((now - started).total_seconds() // 60)} min ago")
        elif state.get("Health", {}).get("Status") == "unhealthy":
            problems.append(f"{name}: running but marked unhealthy")

        raw = docker_get(
            f"/containers/{c['Id']}/logs?stdout=1&stderr=1&timestamps=1&since={since}", raw=True
        )
        for line in demux(raw, tty).splitlines():
            stamp, _, rest = line.partition(" ")
            logged_at = parse_docker_time(stamp)
            if logged_at is not None:
                line = rest
            if not line.strip():
                continue
            level = classify(strip_timestamps(ANSI_RE.sub("", line)))
            if level is None:
                continue
            if any(p.search(line) for p in ignore):
                continue
            masked = privacy_mask(strip_timestamps(line))
            key = f"{name}|{signature(masked)}"
            g = groups.get(key)
            if g is None:
                groups[key] = {
                    "container": name,
                    "level": level,
                    "example": display(line),
                    "count": 1,
                    "times": [],
                }
                g = groups[key]
            else:
                g["count"] += 1
            if logged_at is not None and len(g["times"]) < 5000:
                g["times"].append(logged_at.timestamp())

    with _lock:
        state_data = load_state()
        seen = state_data.setdefault("seen", {})
        today = now.strftime("%Y-%m-%d")
        # Record at most one run per day, so retries of the 7 am job don't count twice.
        if commit and state_data.get("last_commit_date") == today:
            commit = False
        run_no = state_data.get("runs", 0) + (1 if commit else 0)
        for key, g in groups.items():
            prev = seen.get(key)
            if prev is None:
                g["new"], g["days"], g["first_seen"] = True, 1, today
            else:
                # first seen today (e.g. an earlier call today) still counts as new
                g["new"] = prev["first_seen"] == today
                g["days"] = prev["runs_seen"] + (1 if commit else 0)
                g["first_seen"] = prev["first_seen"]
        if commit:
            for key, g in groups.items():
                prev = seen.get(key)
                if prev is None:
                    seen[key] = {"first_seen": today, "runs_seen": 1, "last_run": run_no}
                else:
                    prev["runs_seen"] += 1
                    prev["last_run"] = run_no
            # forget errors not seen for 14 runs so the file doesn't grow forever
            for key in [k for k, v in seen.items() if run_no - v.get("last_run", run_no) > 14]:
                del seen[key]
            state_data["runs"] = run_no
            state_data["last_commit_date"] = today
            save_state(state_data)

    # Which errors happened while Starlink itself was down?
    outs = starlink_outages(hours)
    for g in groups.values():
        n = sum(1 for t in g["times"] if any(a <= t <= b for a, b in outs)) if outs else 0
        g["during_outage"] = n
        if n:
            g["example"] += (f"  [{'all' if n == len(g['times']) else n} of these during Starlink outages]")

    ordered = sorted(
        groups.values(),
        key=lambda g: (not g["new"], g["level"] != "error", -g["count"]),
    )

    clim = climate_lines(hours)
    plugs = plugs_lines(hours)
    sky = starlink_lines(hours)
    lines = (gatus_summary(hours) + ([""] + clim if clim else []) + ([""] + plugs if plugs else [])
             + ([""] + sky if sky else []) + [""] + [
        f"Log digest for the last {hours:g} hours (generated {now:%Y-%m-%d %H:%M} UTC).",
        f"Containers checked: {len(checked)}. Distinct error/warning messages: {len(groups)} "
        f"in {len({g['container'] for g in groups.values()})} container(s).",
    ])
    if problems:
        lines.append("")
        lines.append("CONTAINER STATE:")
        lines += [f"- {p}" for p in problems]

    new = [g for g in ordered if g["new"]]
    old = [g for g in ordered if not g["new"]]
    shown = 0
    if new:
        lines.append("")
        lines.append("NEW (not seen on previous days):")
        for g in new[:MAX_GROUPS]:
            lines.append(f"- [{g['container']}] {g['level']} x{g['count']}: {g['example']}")
            shown += 1
    if old and shown < MAX_GROUPS:
        lines.append("")
        lines.append("RECURRING (seen on earlier days too):")
        for g in old[: MAX_GROUPS - shown]:
            lines.append(
                f"- [{g['container']}] {g['level']} x{g['count']}, seen on {g['days']} day(s) "
                f"since {g.get('first_seen', '?')}: {g['example']}"
            )
            shown += 1
    if len(groups) > shown:
        lines.append(f"(+{len(groups) - shown} more distinct messages not shown)")
    if not groups and not problems:
        lines.append("")
        lines.append("No errors or warnings found.")

    text = "\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 40].rsplit("\n", 1)[0] + "\n(digest truncated)"
    return text


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/health":
            return self._send(200, "ok")
        if url.path == "/status":
            try:
                hours = min(max(float(q.get("hours", [WINDOW_HOURS])[0]), 0.5), 168)
                return self._send(200, "\n".join(gatus_summary(hours)))
            except Exception as exc:
                return self._send(502, f"log-digest could not read Gatus: {exc}")
        if url.path == "/speed":
            try:
                days = min(max(float(q.get("days", ["1"])[0]), 0.1), 31)
                return self._send(200, "\n".join(speed_summary(days)))
            except Exception as exc:
                return self._send(502, f"log-digest could not build the speed summary: {exc}")
        if url.path == "/history":
            try:
                days = min(max(float(q.get("days", ["7"])[0]), 0.05), 90)
                service = q.get("service", [None])[0]
                return self._send(200, "\n".join(gatus_history(days, service)))
            except Exception as exc:
                return self._send(502, f"log-digest could not build the history: {exc}")
        if url.path == "/save":
            code, text = shiori_save(q.get("url", [""])[0])
            return self._send(code, text)
        if url.path == "/climate":
            try:
                hours = min(max(float(q.get("hours", ["24"])[0]), 0.5), 8760)
            except ValueError:
                hours = 24
            return self._send(200, "\n".join(climate_lines(hours) or ["CLIMATE: no climate collector installed."]))
        if url.path in ("/containers", "/logs", "/diagnose"):
            service = (q.get("service", [""])[0] or "").strip()[:60]
            try:
                if url.path == "/containers":
                    return self._send(200, containers_report())
                if not service:
                    return self._send(400, "Add ?service=<name>, e.g. ?service=homepage")
                if url.path == "/diagnose":
                    return self._send(200, diagnose_report(service))
                hours = float(q.get("hours", ["24"])[0])
                lines = int(q.get("lines", ["40"])[0])
                errors = q.get("errors", ["0"])[0] in ("1", "true", "yes")
                return self._send(200, logs_report(service, hours, lines, errors))
            except ValueError:
                return self._send(400, "hours and lines must be numbers")
            except Exception as exc:
                return self._send(502, f"Could not read Docker ({exc}).")
        if url.path == "/starlink":
            try:
                hours = min(max(float(q.get("hours", ["24"])[0]), 1), 8760)
            except ValueError:
                hours = 24
            return self._send(200, "\n".join(starlink_lines(hours) or ["STARLINK: no starlink collector installed."]))
        if url.path == "/plugs":
            try:
                hours = min(max(float(q.get("hours", ["24"])[0]), 0.5), 720)
            except ValueError:
                hours = 24
            return self._send(200, "\n".join(plugs_lines(hours) or ["PLUGS: no plugs collector installed."]))
        if url.path == "/laptop":
            try:
                return self._send(200, laptop_report())
            except Exception as exc:  # report, don't crash the server
                return self._send(502, f"Could not build the laptop report ({exc}).")
        if url.path == "/weekly":
            try:
                parts = ["WEEKLY REPORT (last 7 days)", ""]
                parts += speed_summary(7) + [""]
                parts.append(build_digest(hours=168, commit=False))
                return self._send(200, "\n".join(parts))
            except Exception as exc:
                return self._send(502, f"log-digest could not build the weekly report: {exc}")
        if url.path == "/digest":
            try:
                hours = float(q.get("hours", [WINDOW_HOURS])[0])
                hours = min(max(hours, 0.5), 168)
                commit = q.get("commit", ["0"])[0] in ("1", "true", "yes")
                return self._send(200, build_digest(hours=hours, commit=commit))
            except Exception as exc:  # report, don't crash the server
                return self._send(502, f"log-digest could not read Docker logs: {exc}")
        return self._send(404, "not found")

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/plugs/set":
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                body = json.loads(self.rfile.read(length).decode("utf-8", "replace") or "{}")
                if not isinstance(body, dict):
                    raise ValueError
            except Exception:
                return self._send(400, 'Send JSON like {"plug": "Office", "state": "on"}.')
            code, text = plugs_set({"plug": body.get("plug"), "state": body.get("state")})
            return self._send(code, text)
        if url.path != "/save":
            return self._send(404, "not found")
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 65536)
            raw = self.rfile.read(length).decode("utf-8", "replace")
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "json" in ctype or raw.lstrip().startswith("{"):
                link = (json.loads(raw or "{}") or {}).get("url", "")
            else:
                link = urllib.parse.parse_qs(raw).get("url", [raw])[0]
        except Exception:
            return self._send(400, 'SAVE FAILED: send JSON like {"url": "https://example.com"}.')
        code, text = shiori_save(link)
        return self._send(code, text)

    def log_message(self, fmt, *args):
        print("[log-digest] " + fmt % args, flush=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "once":
        print(build_digest(commit=False))
        return
    print(f"[log-digest] listening on :{PORT}, docker at {DOCKER_URL}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
