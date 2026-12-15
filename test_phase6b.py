import tempfile
import unittest
from pathlib import Path

from dashboard_settings import Store
from rpc_health import OFFICIAL


class NetworkSettingsTests(unittest.TestCase):
    def test_first_run_prefers_official_and_custom_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.sqlite3"
            app = Store(path)
            revision, settings = app.read()
            self.assertEqual(settings["network"], {"kind": "official"})
            self.assertEqual(OFFICIAL["url"], "https://rpc.quai.network/cyprus1")
            self.assertEqual(int(OFFICIAL["chain_id"]), 9)
            custom = {"kind": "custom", "url": "https://zone.example/rpc",
                      "chain_id": "9", "genesis_hash": "0x" + "1a" * 32}
            app.update(revision, {"network": custom}, profiles={}, devices={})
            self.assertEqual(Store(path).read()[1]["network"], custom)

    def test_v2_dashboard_preserves_local_provider_and_policy(self):
        import json
        import sqlite3
        from contextlib import closing
        from dashboard_settings import APPLICATION_ID

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.sqlite3"
            revision, settings = Store(path).read()
            settings.pop("network")
            settings["global"]["policy"]["threshold"] = "7.5"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                db.execute("PRAGMA user_version=2")
                db.execute("UPDATE dashboard_settings SET payload=? WHERE id=1", (json.dumps(settings),))
            saved_revision, saved = Store(path).read()
            self.assertEqual((saved_revision, saved["network"]["kind"], saved["global"]["policy"]["threshold"]),
                             (revision, "local", "7.5"))

    def test_status_and_explicit_check_never_fall_back_to_local(self):
        import contextlib
        import io
        from unittest.mock import patch
        from urllib.error import URLError
        from socket import gaierror
        from dashboard import Application

        with tempfile.TemporaryDirectory() as directory:
            app = Application(directory)
            with (patch("rpc_health.fetch_rpc", side_effect=URLError(gaierror("not found"))) as fetch,
                  patch("dashboard_runtime.collect_snapshot") as local,
                  contextlib.redirect_stdout(io.StringIO())):
                status = app.read("/api/status")
                self.assertEqual(status["provider"]["kind"], "official")
                fetch.assert_not_called()
                app.runtime.step()
                app.mutate("/api/check-rpc", {})
                app.mutate("/api/settings", {"revision": 0, "patch": {"mode": "shadow"}})
                app.runtime.step()
                result = app.read("/api/status")
                self.assertEqual(result["evaluation"]["action"], "HOLD")
                self.assertFalse(result["evaluation"]["actionable"])
                self.assertEqual(result["provider"]["capability"]["connectivity"], "unavailable")
                self.assertEqual(fetch.call_count, 1)
                local.assert_not_called()

    def test_protocol_quote_is_retained_for_display_but_policy_holds(self):
        from decimal import Decimal
        from persistent import evaluate
        from profitability import ConversionQuote, MarketPrices, protocol_implied_price
        from test_profitability import HEAD, NOW, snapshot

        quote = ConversionQuote(1000, 54 * 10**18 * 1000 // 905, HEAD, 10_000_000, NOW)
        market = MarketPrices("0.05", str(protocol_implied_price(Decimal("0.05"), quote)),
                              "USD", NOW, "fixture", quote)
        with tempfile.TemporaryDirectory() as directory:
            details = {}
            result = evaluate(Path(directory) / "policy.sqlite3", snapshot(), None, None, "QI",
                              NOW, market=market, device="rig", algorithm="sha256", monitor_only=True,
                              policy={"threshold": "0.01", "sustain_seconds": 0, "min_polls": 1}, details=details)
            self.assertEqual(result[0], "HOLD")
            self.assertEqual(details["preferred_asset"], "QUAI")
            self.assertIsNone(details["recommended_asset"])

    def test_operator_selected_custom_provider_is_checked_after_official_failure(self):
        import contextlib
        import io
        import time
        from unittest.mock import patch
        from dashboard import Application
        from test_profitability import snapshot

        with tempfile.TemporaryDirectory() as directory:
            app = Application(directory)
            custom = "https://trusted-rpc.example/zone"
            pin = "0x" + "f1" * 32
            packet = snapshot(now=int(time.time()))
            destinations = []

            def reply(endpoint, envelope, deadline):
                destinations.append(endpoint)
                method = envelope["method"]
                if endpoint == OFFICIAL["url"]:
                    raise TimeoutError("public endpoint unreachable")
                if method == "quai_getBlockByNumber":
                    from test_rpc_health import canonical_packet
                    result = canonical_packet(packet["header"], envelope["params"][0], pin)
                else:
                    result = {"quai_chainId": "0x9", "quai_getMiningInfo": packet["mining"],
                              "quai_qiToQuai": hex(60 * 10**18)}[method]
                return {"jsonrpc": "2.0", "id": 1, "result": result}

            with patch("rpc_health.fetch_rpc", side_effect=reply), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.mutate("/api/check-rpc", {})["capability"]["status"], "unavailable")
                app.mutate("/api/settings", {"revision": 0, "patch": {"network": {
                    "kind": "custom", "url": custom, "chain_id": "9", "genesis_hash": pin}}})
                self.assertEqual(destinations, [OFFICIAL["url"]])
                checked = app.mutate("/api/check-rpc", {})
                self.assertEqual((checked["kind"], checked["capability"]["status"]), ("custom", "ready"))
                self.assertNotIn(custom, str(checked))
                self.assertEqual(set(destinations[1:]), {custom})
