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
  GET /health            returns "ok"

Standard library only, so it runs on the plain python:alpine image.
"""

import json
import os
import re
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DOCKER_URL = os.environ.get("DOCKER_URL", "http://socket-proxy:2375").rstrip("/")
WINDOW_HOURS = float(os.environ.get("WINDOW_HOURS", "24"))
MAX_CHARS = int(os.environ.get("MAX_CHARS", "6000"))
MAX_GROUPS = int(os.environ.get("MAX_GROUPS", "20"))
MAX_LINE = int(os.environ.get("MAX_LINE", "300"))
PORT = int(os.environ.get("PORT", "8000"))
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
            f"/containers/{c['Id']}/logs?stdout=1&stderr=1&timestamps=0&since={since}", raw=True
        )
        for line in demux(raw, tty).splitlines():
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
                }
            else:
                g["count"] += 1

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

    ordered = sorted(
        groups.values(),
        key=lambda g: (not g["new"], g["level"] != "error", -g["count"]),
    )

    lines = [
        f"Log digest for the last {hours:g} hours (generated {now:%Y-%m-%d %H:%M} UTC).",
        f"Containers checked: {len(checked)}. Distinct error/warning messages: {len(groups)} "
        f"in {len({g['container'] for g in groups.values()})} container(s).",
    ]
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
        if url.path == "/digest":
            try:
                hours = float(q.get("hours", [WINDOW_HOURS])[0])
                hours = min(max(hours, 0.5), 168)
                commit = q.get("commit", ["0"])[0] in ("1", "true", "yes")
                return self._send(200, build_digest(hours=hours, commit=commit))
            except Exception as exc:  # report, don't crash the server
                return self._send(502, f"log-digest could not read Docker logs: {exc}")
        return self._send(404, "not found")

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
