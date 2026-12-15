import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from dashboard import Handler, LocalServer


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.server = SimpleNamespace(
            origin="http://127.0.0.1:8765", authority="127.0.0.1:8765",
            authorization="Basic abc", csrf="test-token",
            slots=None, application=SimpleNamespace(
                read=lambda path: {"path": path},
                mutate=lambda path, body: self.calls.append((path, body)) or {"ok": True},
            ),
        )

    def request(self, method="GET", path="/api/status", *, auth="Basic abc",
                host="127.0.0.1:8765", origin=None, token=None, body=None):
        headers = {"Host": host, "Connection": "close"}
        if auth:
            headers["Authorization"] = auth
        if origin:
            headers["Origin"] = origin
        if token:
            headers["X-CSRF-Token"] = token
        data = (json.dumps(body).encode() if not isinstance(body, bytes) else body) if body is not None else b""
        if method == "POST":
            headers.update({"Content-Length": str(len(data)), "Content-Type": "application/json"})
        request = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{key}: {value}\r\n" for key, value in headers.items())
        return serve_request(Handler, self.server, request.encode() + b"\r\n" + data)

    def test_authenticated_status_and_origin_headers(self):
        raw = self.request()
        self.assertIn(b"200 OK", raw)
        self.assertIn(b"Content-Security-Policy:", raw)
        self.assertIn(b"Cache-Control: no-store", raw)
        self.assertIn(b"401 Unauthorized", self.request(auth=None))
        self.assertIn(b"403 Forbidden", self.request(host="rebound.example"))
        self.assertNotIn(b"Access-Control-Allow-Origin", raw)

    def test_mutations_require_same_origin_auth_and_csrf(self):
        path = "/api/settings"
        self.assertIn(b"401 Unauthorized", self.request("POST", path, auth=None, body={}))
        self.assertIn(b"403 Forbidden", self.request("POST", path, origin="https://attacker.test",
                                                     token="test-token", body={}))
        self.assertIn(b"403 Forbidden", self.request("POST", path, origin=self.server.origin, body={}))
        self.assertEqual(self.calls, [])
        self.assertIn(b"200 OK", self.request("POST", path, origin=self.server.origin,
                                              token="test-token", body={}))
        self.assertEqual(self.calls, [(path, {})])

    def test_apply_unknown_routes_and_malformed_json_cannot_reach_backend(self):
        options = dict(origin=self.server.origin, token="test-token")
        self.assertIn(b"404 Not Found", self.request("POST", "/api/apply", body={}, **options))
        self.assertIn(b"400 Bad Request", self.request("POST", "/api/settings", body=b'{"x":1,"x":2}', **options))
        self.assertIn(b"400 Bad Request", self.request("POST", "/api/settings", body=[], **options))
        self.assertEqual(self.calls, [])


def serve_request(handler, server, raw):
    class Socket:
        def makefile(self, mode, *args):
            return io.BytesIO(raw)

        def sendall(self, data):
            response.write(data)

    response = io.BytesIO()
    handler(Socket(), ("127.0.0.1", 1234), server)
    return response.getvalue()


class ApplicationTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        from dashboard import Application

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "legacy.sqlite3"
        self.hardware = self.root / "legacy-hardware.sqlite3"
        self.provider = Mock()
        self.application = Application(self.root / "dashboard", controller_db=self.source,
                                       hardware_db=self.hardware, provider=self.provider)

    def test_disabled_scheduler_and_no_browser_apply_mode(self):
        app = self.application
        app.runtime.step()
        self.provider.prices.assert_not_called()
        self.assertEqual(app.read("/api/status")["mode"], "disabled")
        with self.assertRaises(ValueError):
            app.mutate("/api/settings", {"revision": 0, "patch": {"mode": "apply"}})
        self.assertEqual(app.preview({"id": "device"}, {"mode": "disabled"})["status"], "dry_run_required")
        self.assertFalse(self.source.exists())
        self.assertFalse(self.hardware.exists())

    def test_firmware_compatibility_comes_from_observed_build_after_registration(self):
        from unittest.mock import patch

        from hardware_adapters import ADAPTERS, Hardware

        app = self.application
        profiles = app.read("/api/settings")["firmware_profiles"]
        self.assertTrue(any(p["family"] == "Braiins OS" and p["transport"] is None for p in profiles))
        with patch("miner_discovery.probe_address") as probe:
            registered, = app.mutate("/api/register", {
                "address": "192.168.20.4", "manufacturer": "Canaan", "model": "Avalon Q",
                "firmware_family": "Avalon stock", "firmware_version": "25052801_14a19a2",
            })["observations"]
            probe.assert_not_called()
            before, = app.read("/api/status")["devices"]
            self.assertFalse(before["compatibility"]["write_simulated"])
            self.assertIsNone(before["firmware"])
            self.assertEqual(before["operator_hints"]["firmware_version"], "25052801_14a19a2")

            adapter = ADAPTERS["avalon"]
            device = Hardware("Canaan", "Avalon Q", adapter.q_pool_firmware, "sha256", "stable")
            probe.return_value = ("identified", adapter, device)
            app.mutate("/api/identify", {"id": registered["device_id"]})
            after, = app.read("/api/status")["devices"]
            self.assertEqual(after["compatibility"]["firmware_family"], "Avalon stock")
            self.assertTrue(after["compatibility"]["write_simulated"])
            self.assertFalse(after["compatibility"]["automatic_apply_eligible"])
            self.assertEqual(after["switch_state"], "production_apply_locked")

            probe.return_value = ("identified", adapter,
                                  Hardware("Canaan", "Avalon Q", "25052802_14a19a2", "sha256", "stable"))
            app.mutate("/api/identify", {"id": after["id"]})
            changed, = app.read("/api/status")["devices"]
            self.assertEqual(changed["id"], after["id"])
            self.assertEqual(changed["compatibility"]["firmware_status"], "unsupported")
            self.assertFalse(changed["compatibility"]["write_simulated"])

    def test_policy_change_resets_active_streak_and_cooldown_survives_import(self):
        from unittest.mock import patch
        from dashboard import Application
        from persistent import evaluate, record_switch
        from profitability import MarketPrices
        from test_profitability import NOW, snapshot

        original_policy = {"threshold": "2", "sustain_seconds": 0, "min_polls": 5,
                           "cooldown_seconds": 1800, "max_poll_gap": 90}
        market = MarketPrices("0.05", "6", "USD", NOW, "test")
        evaluate(self.source, snapshot(NOW), None, None, "QUAI", NOW, policy=original_policy, market=market,
                 algorithm="sha256", device="unit")
        record_switch(self.source, "QUAI", now=NOW, device="unit")
        before = self.source.read_bytes()
        app = Application(self.root / "migrated", controller_db=self.source, hardware_db=self.hardware,
                          provider=self.provider)
        app.runtime.clock = lambda: NOW + 60
        app.runtime.monotonic = lambda: NOW + 60
        self.assertEqual(app.store.read()[1]["devices"]["unit"]["policy"]["cooldown_seconds"], 1800)
        app.discovery.devices = lambda profile: [
            dict(device_id="unit", status="identified", latest_status="identified",
                 identity_basis="device_identifier", algorithm="sha256")]
        app.discovery.refresh = lambda *args: {"status": "ok"}
        app.runtime.reference_poll = lambda: None
        app.mutate("/api/settings", {"revision": 0, "patch": {
            "mode": "shadow", "device": {"id": "unit", "current": "QUAI"}}})
        with patch("dashboard_runtime.poll", return_value={"persisted": True}) as poll:
            app.runtime.step()
            self.assertTrue(poll.call_args.kwargs["reset_streak"])
            self.assertEqual(poll.call_args.args[4]["cooldown_seconds"], 1800)
            app.mutate("/api/settings", {"revision": 1, "patch": {"device": {
                "id": "unit", "policy": {"cooldown_seconds": 60, "threshold": "1"}}}})
            app.runtime.step()
            self.assertTrue(poll.call_args.kwargs["reset_streak"])
            self.assertEqual(poll.call_args.args[4]["threshold"], "1")
            self.assertEqual(poll.call_args.args[4]["cooldown_seconds"], 1800)
            app.mutate("/api/settings", {"revision": 2, "patch": {"device": {"id": "unit", "name": "Basement"}}})
            app.runtime.step()
            self.assertEqual(poll.call_count, 2)
        self.assertEqual(self.source.read_bytes(), before)

    def test_dry_run_emits_redacted_read_only_operation_plan(self):
        import time
        from unittest.mock import patch
        from switching import Recommendation, Session
        from test_switching import QUAI, QI

        app = self.application
        now = time.time()
        app.discovery.profiles["local"]["stratum_host"] = "node"
        app.discovery.devices = lambda profile: [
            dict(device_id="unit", latest_status="identified", address="192.168.1.4",
                 last_seen_at=now, firmware="v2.4.2", adapter="axeos")]
        app.discovery.matches_identity = lambda profile, identity, raw: raw == "021122334455"
        app.runtime.matches_evaluation = lambda *args: True
        app.policy_db.touch()
        app.mutate("/api/settings", {"revision": 0, "patch": {
            "mode": "dry-run", "global": {"payout": {"quai": QUAI, "qi": QI}}}})
        payload = dict(version="v2.4.2", boardVersion="401", ASICModel="BM1366",
                       asicCount=1, uptimeSeconds=100, runningPartition="factory",
                       macAddr="02:11:22:33:44:55", stratumURL="node", stratumPort=3333,
                       stratumUser=QUAI + ".rig")
        rec = Recommendation("unit", "sha256", "QUAI", "QI", now)
        with (patch("dashboard.http_json", return_value=payload) as http,
              patch("dashboard.recommendation_reader", return_value=lambda: rec),
              patch("dashboard.worker_feed", return_value=lambda deadline: [
                  Session("sha256", "rig", QUAI, now - 2, now - 1, 4)])):
            result = app.mutate("/api/preview", {"id": "unit"})
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["operations"][0], {"method": "PATCH", "path": "/api/system", "fields": ["stratumUser"]})
        self.assertNotIn(QUAI, json.dumps(result))
        self.assertNotIn(QI, json.dumps(result))
        self.assertEqual([call.args[:2] for call in http.call_args_list], [
            ("192.168.1.4", "/api/system/info"), ("192.168.1.4", "/api/system/info")])
        self.assertFalse(self.source.exists())

    def test_real_evaluator_restarts_consecutive_count_after_policy_edit(self):
        import json
        from contextlib import closing
        from unittest.mock import patch
        from dashboard_runtime import readonly
        from test_profitability import HEAD, NOW, prices, snapshot

        app = self.application
        tick = [NOW]
        app.runtime.clock = lambda: tick[0]
        app.runtime.monotonic = lambda: tick[0]
        app.discovery.devices = lambda profile: [
            dict(device_id="unit", status="identified", latest_status="identified",
                 identity_basis="device_identifier", algorithm="scrypt")]
        app.discovery.refresh = lambda *args: {"status": "ok"}
        app.runtime.reference_poll = lambda: None
        self.provider.prices.side_effect = lambda packet: prices(tick[0])
        app.mutate("/api/settings", {"revision": 0, "patch": {
            "mode": "shadow", "device": {"id": "unit", "current": "QUAI"}}})
        second, third = "0x" + "a1" * 32, "0x" + "a2" * 32
        packets = [snapshot(), snapshot(NOW + 60, 10_000_001, second, HEAD),
                   snapshot(NOW + 120, 10_000_002, third, second)]
        for packet in packets:
            packet["pool"] = {"workersConnected": 1}
        with patch("shadow.collect_snapshot", side_effect=packets):
            app.runtime.step()
            tick[0] += 60
            app.runtime.step()
            app.mutate("/api/settings", {"revision": 1, "patch": {"device": {
                "id": "unit", "policy": {"threshold": "1"}}}})
            tick[0] += 60
            app.runtime.step()
        with closing(readonly(app.policy_db)) as db:
            streak = [json.loads(row[0])["consecutive"] for row in db.execute(
                "SELECT payload FROM profitability_observations WHERE device='unit' ORDER BY id")]
        self.assertEqual(streak, [1, 2, 1])

    def test_in_progress_extended_cooldown_survives_reopening_database(self):
        from dashboard_runtime import protected_cooldown
        path = self.application.policy_db
        self.assertEqual(protected_cooldown(path, "unit", 20, 3600, 600, 30), 3600)
        self.assertEqual(protected_cooldown(path, "unit", 20, 60, 600, 800), 3600)
        self.assertEqual(protected_cooldown(path, "unit", 20, 60, 600, 3620), 60)
