import base64
import json
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

from advisor import Advisor
from advisor_web import Application, LocalServer
from test_advisor import Feed


class DashboardTests(unittest.TestCase):
    def test_preferences_and_notification_opt_in_require_authorized_same_origin(self):
        with tempfile.TemporaryDirectory() as root:
            app = Application(Advisor(Path(root) / "advisor.sqlite3", Feed(lambda: 2_000_000_000)))
            with LocalServer(0, "test-password", app) as server:
                worker = Thread(target=server.serve_forever)
                worker.start()
                try:
                    self.check_routes(server)
                finally:
                    server.shutdown()
                    worker.join()

    def check_routes(self, server):
        auth = "Basic " + base64.b64encode(b"operator:test-password").decode()

        def request(method, route, headers=None, body=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request(method, route, body, headers or {})
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        headers = {"Authorization": auth}
        self.assertEqual(request("GET", "/")[0], 401)
        self.assertEqual(request("GET", "/", {**headers, "Host": "example.test"})[0], 403)
        self.assertIn(b'id="notifications"', request("GET", "/", headers)[1])
        status, body = request("GET", "/api/status", headers)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertFalse(payload["preferences"]["notifications"])
        prefs = {**payload["preferences"], "payout": "QI", "notifications": True}
        body = json.dumps(prefs)
        post = {**headers, "Origin": server.origin, "Content-Type": "application/json"}
        self.assertEqual(request("POST", "/api/preferences", post, body)[0], 403)
        post["X-CSRF-Token"] = payload["csrf"]
        self.assertEqual(request("POST", "/api/preferences", post, body)[0], 200)
        status, body = request("GET", "/api/status", headers)
        self.assertEqual(json.loads(body)["preferences"], prefs)
        self.assertEqual(request("POST", "/api/switch", post, body)[0], 404)
        self.assertEqual(request("GET", "/api/discover", headers)[0], 404)
