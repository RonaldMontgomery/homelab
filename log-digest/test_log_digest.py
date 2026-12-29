"""Automated tests for log-digest, written for the laptop health report task.

Uses only the standard library (the service itself runs on python:3.12-alpine).
A fake local HTTP server plays the part of the Beszel hub, the Docker socket
proxy and Gatus, so no real service or network device is ever contacted.

Run with:  python3 -m unittest test_log_digest -v
"""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import log_digest  # noqa: E402  (the module under test)

FAKE_USER = "test-user@example.com"
FAKE_PASSWORD = "s3cret-password-42"
FAKE_TOKEN = "t" * 40

NOW = 1767186600  # fixed unix time, 2025-12-31


def stats_sample(**kw):
    s = {"cpu": 6.0, "mp": 26.0, "dp": 18.0, "m": 8.0, "mu": 2.1,
         "t": {"temp1": 58.0}, "bat": [82, 3]}
    s.update(kw)
    return s


class FakeHubHandler(BaseHTTPRequestHandler):
    """Fake Beszel hub (and Docker socket proxy / Gatus on the same port)."""

    def log_message(self, *args):
        pass

    def _send(self, code, body):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client already gone (e.g. a timeout the test expects)

    def do_POST(self):
        if self.path.startswith("/api/collections/users/auth-with-password"):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if body.get("identity") == FAKE_USER and body.get("password") == FAKE_PASSWORD:
                return self._send(200, json.dumps({"token": FAKE_TOKEN}))
            return self._send(401, json.dumps({"message": "invalid credentials"}))
        self._send(404, "{}")

    def do_GET(self):
        # like the real hub: conditions are joined with && or ||, never a comma
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if "," in query.get("filter", [""])[0]:
            return self._send(400, json.dumps({"message": "invalid filter"}))
        routes = self.server.routes
        for prefix, respond in routes.items():
            if self.path.startswith(prefix):
                if isinstance(respond, (int, float)):
                    time.sleep(respond)
                    return self._send(200, "{}")
                return self._send(200, respond() if callable(respond) else respond)
        self._send(404, "{}")


def beszel_routes(systems=None, stats=None):
    """Route table for a fake Beszel hub."""
    return {
        "/api/collections/systems/records?filter=": json.dumps({"items": systems or []}),
        "/api/collections/system_stats/records?": json.dumps({"items": stats or []}),
    }


def make_module_from(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeServer:
    def __init__(self, routes):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeHubHandler)
        self.httpd.routes = routes
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        host, port = self.server_address = self.httpd.server_address
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class LaptopTestCase(unittest.TestCase):
    """The /laptop report against a fake Beszel hub."""

    @classmethod
    def setUpClass(cls):
        cls.mod = sys.modules["log_digest"]
        cls.mod._beszel_token.update(value=None, at=0.0)
        cls.mod.BESZEL_USER = FAKE_USER
        cls.mod.BESZEL_PASSWORD = FAKE_PASSWORD
        cls.mod.LAPTOP_NAME = "lab-laptop"

    def beszel(self, systems, stats=None, **kw):
        sid = (systems[0]["id"] if systems else "abc123")
        # the real hub wraps each sample: {"system": <id>, "stats": {...}}
        wrapped = [{"system": sid, "stats": x} for x in (stats or [])]
        self.server = FakeServer(beszel_routes(systems, wrapped, **kw))
        self.mod.BESZEL_URL = self.server.url
        self.addCleanup(self.server.stop)
        return self.mod.laptop_report()

    def system(self, status="up", info=None, sid="abc123"):
        info = info or {"u": 3 * 86400, "ls": NOW - 5, "cpu": 6.0, "mp": 26.0, "dp": 18.0,
                        "bat": [82, 3]}
        return {"id": sid, "name": "lab-laptop", "status": status, "info": info}

    def test_1_online_and_healthy(self):
        text = self.beszel([self.system()], [stats_sample() for _ in range(3)])
        self.assertIn("Lab laptop: OK", text)
        self.assertIn("Online, up 3.0 days", text)
        self.assertIn("CPU 6% average, memory 2.1 of 8.0 GB", text)
        self.assertIn("Disk 18% full", text)
        self.assertIn("Temperature 58 C, peak 58 C", text)
        self.assertIn("Battery 82%, charging", text)

    def test_2_laptop_off(self):
        self.mod.LAB_TZ = "America/Denver"
        text = self.beszel([self.system(status="down", info={"ls": 1767100000})], [])
        from zoneinfo import ZoneInfo
        expected = f"Lab laptop: off (last seen {self.mod._lab_local(1767100000):%Y-%m-%d %H:%M %Z})"
        self.assertEqual(text, expected)
        self.assertNotIn("UTC", text)   # Denver time, not UTC

    def test_2b_last_seen_in_utc_when_tz_is_utc(self):
        self.mod.LAB_TZ = "UTC"
        text = self.beszel([self.system(status="down", info={"ls": 1767100000})], [])
        self.assertEqual(text, "Lab laptop: off (last seen 2025-12-30 13:06 UTC)")

    def test_2c_unknown_timezone_falls_back_to_utc(self):
        self.mod.LAB_TZ = "Not/ARealZone"
        text = self.beszel([self.system(status="down", info={"ls": 1767100000})], [])
        self.assertEqual(text, "Lab laptop: off (last seen 2025-12-30 13:06 UTC)")

    def test_2d_last_seen_without_ls_field(self):
        self.mod.LAB_TZ = "UTC"
        system = self.system(status="down", info={"u": 60})
        system["updated"] = "2025-12-30 13:06:40.123Z"
        self.assertEqual(self.beszel([system], []), "Lab laptop: off (last seen 2025-12-30 13:06 UTC)")

    def test_3_disk_and_temperature_warning(self):
        text = self.beszel([self.system()], [stats_sample(dp=90, t={"temp1": 90.0})])
        self.assertIn("Lab laptop: WARNING", text)
        self.assertNotIn("Lab laptop: OK", text)
        self.assertIn("Disk 90% full", text)

    def test_3b_temperature_only_warning(self):
        text = self.beszel([self.system()], [stats_sample(t={"temp1": 86.0})])
        self.assertIn("Lab laptop: WARNING", text)

    def test_4_temperature_and_battery_missing(self):
        text = self.beszel([self.system(info={"u": 7200, "ls": NOW, "cpu": 5.0, "mp": 30.0, "dp": 10.0})],
                           [stats_sample(t=None, bat=None)])
        self.assertNotIn("Temperature", text)
        self.assertNotIn("Battery", text)
        self.assertIn("Lab laptop: OK", text)

    def test_5a_beszel_unreachable(self):
        self.mod.BESZEL_URL = "http://127.0.0.1:1"  # nothing listens there
        text = self.mod.laptop_report()
        self.assertIn("not reachable", text)
        self.assertIn("Lab laptop:", text)

    def test_5b_beszel_slow(self):
        self.server = FakeServer({"/": 6.0})  # answers after 6 s
        self.mod.BESZEL_URL = self.server.url
        self.addCleanup(self.server.stop)
        started = time.time()
        text = self.mod.laptop_report()
        self.assertLess(time.time() - started, 8)  # 5 s timeout, not the full 6 s sleep
        self.assertIn("Lab laptop:", text)

    def test_5c_login_rejected(self):
        self.mod._beszel_token.update(value=None, at=0.0)  # no cached login
        self.mod.BESZEL_PASSWORD = "wrong-password"
        self.addCleanup(setattr, self.mod, "BESZEL_PASSWORD", FAKE_PASSWORD)
        text = self.beszel([self.system()])
        self.assertNotIn("wrong-password", text)
        self.assertIn("rejected the login", text)
        self.assertIn("BESZEL_USER / BESZEL_PASSWORD", text)

    def test_5d_data_error_is_not_called_a_login_error(self):
        self.beszel([self.system()], [stats_sample()])   # logs in first
        self.server.httpd.routes = {}                    # now every data page answers 404
        text = self.mod.laptop_report()
        self.assertIn("HTTP 404", text)
        self.assertNotIn("rejected the login", text)

    def test_6_laptop_name_not_found(self):
        text = self.beszel([], [])
        self.assertIn("no system named 'lab-laptop' in Beszel", text)

    def test_7_no_secrets_in_output(self):
        self.mod._beszel_token.update(value=None, at=0.0)  # no cached login
        self.mod.BESZEL_USER = "not-the-real-user"
        self.addCleanup(setattr, self.mod, "BESZEL_USER", FAKE_USER)
        text_bad_login = self.beszel([self.system()])
        self.assertIn("rejected the login", text_bad_login)
        self.mod.BESZEL_USER = FAKE_USER
        text_good = self.beszel([self.system()], [stats_sample()])
        for text in (text_bad_login, text_good):
            self.assertNotIn(FAKE_PASSWORD, text)
            self.assertNotIn(FAKE_TOKEN, text)
            self.assertNotIn("s3cret", text)
        # the fake hub's handler never logs requests (log_message is a no-op),
        # so the token only ever lives in memory; nothing in the report mentions it
        self.assertNotIn("token", text_good.lower())

    def test_battery_states(self):
        cases = {3: "82%, charging", 4: "82%, discharging", 2: "82%", 1: "82%"}
        for state, expect in cases.items():
            text = self.beszel([self.system()], [stats_sample(bat=[82, state])])
            self.assertIn(f"Battery {expect}", text)
            if state in (1, 2):
                self.assertNotIn("Battery 82%,", text)


class ExistingPagesTestCase(unittest.TestCase):
    """The other pages must behave exactly as on the master branch."""

    @classmethod
    def setUpClass(cls):
        # materialise the master-branch version of log_digest.py for comparison
        import subprocess
        out = subprocess.run(["git", "show", "master:log-digest/log_digest.py"],
                             cwd=HERE, capture_output=True)
        assert out.returncode == 0, out.stderr.decode()
        tmp = tempfile.mkdtemp()
        cls.master_path = os.path.join(tmp, "log_digest_master.py")
        with open(cls.master_path, "w") as f:
            f.write(out.stdout.decode())

        state = os.path.join(tmp, "state.json")
        ignore = os.path.join(HERE, "ignore.txt")
        os.environ.setdefault("STATE_FILE", state)
        for name in ("main", "master"):
            env = dict(os.environ, STATE_FILE=state)
            # both modules get the same env so their constants match
            os.environ.update(env)

        cls.laptop_mod = sys.modules["log_digest"]
        cls.laptop_mod.STATE_FILE = state
        cls.laptop_mod.IGNORE_FILE = ignore
        cls.master_mod = make_module_from(cls.master_path, "log_digest_master")
        cls.master_mod.STATE_FILE = state
        cls.master_mod.IGNORE_FILE = ignore

        # one fake server doubles as Docker socket proxy, Gatus and the collectors
        routes = {
            "/containers/json": json.dumps([{"Id": "aaa", "Names": ["/web"]},
                                            {"Id": "bbb", "Names": ["/db"]}]),
            "/containers/aaa/json": json.dumps({
                "State": {"Status": "running",
                          "StartedAt": "2025-12-30T10:00:00Z",
                          "FinishedAt": "0001-01-01T00:00:00Z",
                          "ExitCode": 0, "OOMKilled": False, "RestartCount": 0},
                "Config": {"Tty": True}}),
            "/containers/bbb/json": json.dumps({
                "State": {"Status": "exited", "ExitCode": 0, "OOMKilled": False,
                          "RestartCount": 0, "Error": "",
                          "StartedAt": "2025-12-30T10:00:00Z",
                          "FinishedAt": "2025-12-31T09:00:00Z"},
                "Config": {"Tty": True}}),
            "/containers/aaa/logs": "2025-12-31T08:00:00.000000000Z ERROR boom happened\n"
                                    "2025-12-31T08:01:00.000000000Z INFO fine\n",
            "/containers/bbb/logs": "",
            "/api/v1/endpoints/statuses": json.dumps([{"name": "web",
                                                       "results": [{"success": True,
                                                                    "timestamp": "2025-12-31T10:00:00Z",
                                                                    "duration": 100000}],
                                                       "events": []}]),
            "/api/v1/endpoints/web/statuses": json.dumps({"results": [], "events": []}),
            "/climate": json.dumps([]),
            "/plugs": json.dumps([]),
            "/starlink": json.dumps([]),
            "/outages": json.dumps([]),
        }
        cls.server = FakeServer(routes)
        url = cls.server.url
        for mod in (cls.laptop_mod, cls.master_mod):
            mod.DOCKER_URL = url
            mod.GATUS_URL = url
            mod.CLIMATE_URL = url
            mod.PLUGS_URL = url
            mod.STARLINK_URL = url
            mod.STATE_FILE = state
            mod.IGNORE_FILE = ignore
        cls.addCleanup = cls.addClassCleanup

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def get(self, mod, path):
        """Serve one request through the module's own HTTP handler."""
        got = {}

        def run():
            server = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)

            class Capture(mod.Handler):
                def _send(self, code, body):
                    got.update(code=code, body=body)

            self.assertEqual(Capture.__name__, "Capture")
            handler = Capture.__new__(Capture)
            handler.command, handler.path = "GET", path
            handler.do_GET()
            server.server_close()

        run()
        return got

    def test_same_output_as_master(self):
        for path in ("/health", "/status", "/history", "/containers",
                     "/diagnose?service=web", "/logs?service=web", "/digest",
                     "/weekly", "/speed", "/plugs", "/climate", "/starlink"):
            old = self.get(self.master_mod, path)
            new = self.get(self.laptop_mod, path)
            self.assertEqual(old, new, f"page {path} changed")

    def test_laptop_page_added_without_touching_others(self):
        self.assertEqual(self.get(self.master_mod, "/laptop"), {"code": 404, "body": "not found"})
        self.mod_routes = FakeServer(beszel_routes(
            [{"id": "a", "name": "lab-laptop", "status": "up",
              "info": {"u": 86400, "ls": NOW, "cpu": 5.0, "mp": 30.0, "dp": 12.0}}],
            [stats_sample()]))
        self.laptop_mod.BESZEL_URL = self.mod_routes.url
        self.addCleanup(self.mod_routes.stop)
        self.laptop_mod.BESZEL_USER, self.laptop_mod.BESZEL_PASSWORD = FAKE_USER, FAKE_PASSWORD
        self.laptop_mod.LAPTOP_NAME = "lab-laptop"
        got = self.get(self.laptop_mod, "/laptop")
        self.assertEqual(got["code"], 200)
        self.assertIn("Lab laptop: OK", got["body"])


if __name__ == "__main__":
    unittest.main()
