#!/usr/bin/env python3
"""weather: fetches the local forecast from Open-Meteo for the wall panel.

Open-Meteo is free for home use and needs no account or key. The location comes from
.env (WEATHER_LAT, WEATHER_LON), is rounded to about 1 km, and goes to Open-Meteo only.

  GET /weather   current conditions, next hours and next days, as JSON (used by panel)
  GET /fresh     200 while the forecast is recent, 503 if it's too old or not set up (Gatus)
  GET /health    ok
"""
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
API_URL = os.environ.get("API_URL", "https://api.open-meteo.com/v1/forecast")
REFRESH_MINUTES = max(5, int(os.environ.get("REFRESH_MINUTES", "15")))
STALE_MINUTES = int(os.environ.get("STALE_MINUTES", "180"))
RETRY_SECONDS = 120
HOURS_SHOWN = 12

CONDITIONS = {   # WMO weather code: (words, icon in panel.html)
    0: ("Clear", "clear"), 1: ("Mostly clear", "clear"), 2: ("Partly cloudy", "partly"), 3: ("Overcast", "cloud"),
    45: ("Fog", "fog"), 48: ("Freezing fog", "fog"),
    51: ("Light drizzle", "rain"), 53: ("Drizzle", "rain"), 55: ("Heavy drizzle", "rain"),
    56: ("Freezing drizzle", "ice"), 57: ("Freezing drizzle", "ice"),
    61: ("Light rain", "rain"), 63: ("Rain", "rain"), 65: ("Heavy rain", "rain"),
    66: ("Freezing rain", "ice"), 67: ("Freezing rain", "ice"),
    71: ("Light snow", "snow"), 73: ("Snow", "snow"), 75: ("Heavy snow", "snow"), 77: ("Snow grains", "snow"),
    80: ("Light showers", "rain"), 81: ("Showers", "rain"), 82: ("Heavy showers", "rain"),
    85: ("Snow showers", "snow"), 86: ("Heavy snow showers", "snow"),
    95: ("Thunderstorms", "storm"), 96: ("Storms with hail", "storm"),
    97: ("Heavy thunderstorms", "storm"), 99: ("Storms with hail", "storm"),
}

lock = threading.Lock()
state = {"t": 0.0, "raw": None, "problem": "Waiting for the first forecast"}


def log(msg):
    print(f"[weather] {msg}", flush=True)


def location():
    """(lat, lon) rounded to 2 decimals, or None if .env has no usable location."""
    try:
        lat = round(float(os.environ.get("WEATHER_LAT", "")), 2)
        lon = round(float(os.environ.get("WEATHER_LON", "")), 2)
    except ValueError:
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


# ------------------------------------------------------------------ Open-Meteo
def fetch(lat, lon):
    query = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,is_day,weather_code,"
                   "wind_speed_10m,wind_gusts_10m",
        "hourly": "temperature_2m,precipitation_probability,weather_code,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "snowfall_sum,wind_gusts_10m_max,sunrise,sunset",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch",
        "timezone": os.environ.get("TZ") or "auto", "forecast_days": 7,
    }, safe=",")
    req = urllib.request.Request(API_URL + "?" + query, headers={"User-Agent": "homelab-weather"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.loads(r.read())
    shape(raw, time.time())   # an incomplete answer fails here, and the last good one is kept
    return raw


def words(code):
    return CONDITIONS.get(code, ("Unknown", "cloud"))


def icon(code, day):
    name = words(code)[1]
    return name + "-night" if not day and name in ("clear", "partly") else name


def whole(x):
    return None if x is None else int(round(x))


def shape(raw, now):
    """Open-Meteo's answer -> what the panel shows, leaving out hours and days already past."""
    local = time.gmtime(now + raw["utc_offset_seconds"])   # Open-Meteo's times are local, without a zone
    this_hour, today = time.strftime("%Y-%m-%dT%H:00", local), time.strftime("%Y-%m-%d", local)
    c, h, d = raw["current"], raw["hourly"], raw["daily"]
    cm = raw.get("daily_units", {}).get("snowfall_sum") == "cm"

    hours = [{"time": t, "temp": whole(h["temperature_2m"][i]), "precip": whole(h["precipitation_probability"][i]),
              "icon": icon(h["weather_code"][i], h["is_day"][i])}
             for i, t in enumerate(h["time"]) if t >= this_hour and h["temperature_2m"][i] is not None]
    days = []
    for i, t in enumerate(d["time"]):
        if t < today or d["temperature_2m_max"][i] is None:
            continue
        snow = (d["snowfall_sum"][i] or 0) / (2.54 if cm else 1)
        days.append({"date": t, "high": whole(d["temperature_2m_max"][i]), "low": whole(d["temperature_2m_min"][i]),
                     "text": words(d["weather_code"][i])[0], "icon": icon(d["weather_code"][i], True),
                     "precip": whole(d["precipitation_probability_max"][i]), "snow": round(snow, 1),
                     "gusts": whole(d["wind_gusts_10m_max"][i]),
                     "sunrise": d["sunrise"][i], "sunset": d["sunset"][i]})
    return {"now": {"temp": whole(c["temperature_2m"]), "feels": whole(c["apparent_temperature"]),
                    "hum": whole(c["relative_humidity_2m"]), "wind": whole(c["wind_speed_10m"]),
                    "gusts": whole(c["wind_gusts_10m"]), "text": words(c["weather_code"])[0],
                    "icon": icon(c["weather_code"], c["is_day"])},
            "today": today, "hours": hours[:HOURS_SHOWN], "days": days}


def report():
    with lock:
        raw, t, problem = state["raw"], state["t"], state["problem"]
    if raw is None:
        return {"problem": problem}
    out = shape(raw, time.time())
    out["age_minutes"] = int((time.time() - t) / 60)
    out["stale"] = out["age_minutes"] > STALE_MINUTES
    return out


def collector():
    where = location()
    if where is None:
        with lock:
            state["problem"] = "Add WEATHER_LAT and WEATHER_LON to .env"
        log("WEATHER_LAT or WEATHER_LON is missing or not a number in .env; no forecast until they're set")
        return
    failing = False
    while True:
        try:
            raw = fetch(*where)
            with lock:
                state.update(raw=raw, t=time.time(), problem=None)
            if failing or state.get("first", True):
                log("forecast received")   # the location stays out of the log
            state["first"], failing = False, False
            time.sleep(REFRESH_MINUTES * 60)
        except Exception as exc:
            if not failing:
                log(f"no forecast ({type(exc).__name__}: {exc}); retrying every {RETRY_SECONDS} s")
            failing = True
            with lock:
                if state["raw"] is None:
                    state["problem"] = "Can't reach the forecast service"
            time.sleep(RETRY_SECONDS)


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def _send(self, code, body, ctype="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self._send(200, "ok", "text/plain")
        if path == "/weather":
            return self._send(200, report())
        if path == "/fresh":
            r = report()
            if r.get("problem"):
                return self._send(503, r["problem"], "text/plain")
            return self._send(503 if r["stale"] else 200, f"forecast is {r['age_minutes']} min old", "text/plain")
        return self._send(404, {"message": "not found"})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    threading.Thread(target=collector, daemon=True).start()
    log(f"HTTP on :{PORT}; refresh every {REFRESH_MINUTES} min")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
