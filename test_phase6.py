import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from automatic import AutomaticController, SimulationAuthorization
from dashboard_settings import Store, effective, management
from decision import DecisionEngine
from switching import Mode, Recommendation
import test_switching


class PolicyTests(unittest.TestCase):
    def test_tolerance_never_clears_the_threshold_and_breaks_streak(self):
        engine = DecisionEngine(threshold="0.05", tolerance="0.10", min_polls=2,
                                sustain_seconds=60, max_poll_gap=60)
        self.assertEqual(engine.evaluate("QUAI", "QI", "0.30", 1).consecutive, 1)
        self.assertEqual(engine.evaluate("QUAI", "QI", "0.10", 31).consecutive, 0)
        self.assertEqual(engine.evaluate("QUAI", "QI", "0.30", 61).consecutive, 1)
        self.assertEqual(engine.evaluate("QUAI", "QI", "0.30", 121).action, "RECOMMEND")

    def test_presets_custom_and_management_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            s = Store(Path(directory) / "settings.sqlite")
            kwargs = {"profiles": {"local"}, "devices": {"rig"}}
            revision, config = s.read()
            self.assertEqual(config["global"]["preset"], "balanced")
            revision, config = s.update(revision, {
                "global": {"preset": "aggressive"},
                "device": {"id": "rig", "preset": "conservative", "managed": True},
            }, **kwargs)
            self.assertEqual(config["global"]["policy"]["interval"], 30)
            self.assertEqual(effective(config, "rig")["policy"]["sustain_seconds"], 600)
            self.assertTrue(management(config, "rig")["managed"])
            revision, config = s.update(revision, {"device": {
                "id": "rig", "preset": "custom", "tolerance": "0.0015",
                "policy": {"threshold": "0.17", "sustain_seconds": 241},
            }}, **kwargs)
            self.assertEqual(effective(config, "rig")["policy"]["threshold"], "0.17")
            self.assertEqual(management(config, "rig")["tolerance"], "0.0015")
            with self.assertRaises(ValueError):
                s.update(revision, {"device": {"id": "rig", "tolerance": "NaN"}}, **kwargs)

    def test_phase5b_settings_migrate_without_replacing_saved_policy(self):
        import json
        from dashboard_settings import APPLICATION_ID, DEFAULTS
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.sqlite"
            payload = {"mode": "shadow", "profile": None, "devices": {},
                       "global": {"policy": {**DEFAULTS, "threshold": "7.5"},
                                  "payout": {"quai": None, "qi": None}}}
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                db.execute("PRAGMA user_version=1")
                db.execute("CREATE TABLE dashboard_settings(id INTEGER PRIMARY KEY,revision INTEGER,payload TEXT)")
                db.execute("INSERT INTO dashboard_settings VALUES(1,42,?)", (json.dumps(payload),))
            revision, config = Store(path).read()
            self.assertEqual((revision, config["mode"], config["global"]["policy"]["threshold"]),
                             (42, "shadow", "7.5"))
            self.assertEqual(config["global"]["preset"], "custom")


class AutomaticTests(unittest.TestCase):
    def setUp(self):
        fixture = test_switching.SwitchingTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.rig = fixture.rig
        self.device = fixture.device
        self.controller = fixture.controller

    def arm(self):
        return SimulationAuthorization.for_device(self.device, expires_at=self.rig.now + 1000,
                                                  recovery_verified=True)

    def test_automatic_both_directions_preserve_endpoint_and_worker(self):
        fixture = self.fixture
        fixture.recommendation = replace(fixture.recommendation, price_basis="operator_supplied")
        automatic = AutomaticController(self.controller, lambda: self.arm(), lambda device: True)
        self.assertEqual(automatic.tick(self.device, Mode.APPLY).status, "complete")
        self.rig.now += 40
        fixture.recommendation = Recommendation("unit", "sha256", "QI", "QUAI", self.rig.now,
                                                price_basis="operator_supplied")
        self.assertEqual(automatic.tick(self.device, Mode.APPLY).status, "complete")
        self.assertEqual(self.rig.writes, [self.device.qi + ".rig", self.device.quai + ".rig"])
        self.assertEqual(self.rig.read(100).endpoint, self.device.endpoint)

    def test_unsafe_signal_or_upstream_or_mode_cannot_write(self):
        fixture = self.fixture
        automatic = AutomaticController(self.controller, lambda: self.arm(), lambda device: True)
        fixture.recommendation = replace(fixture.recommendation, price_basis="protocol_implied_price")
        self.assertEqual(automatic.tick(self.device, Mode.APPLY).status, "independent_price_required")
        fixture.recommendation = replace(fixture.recommendation, price_basis="operator_supplied")
        unsupported = AutomaticController(self.controller, lambda: self.arm(), lambda device: False)
        self.assertEqual(unsupported.tick(self.device, Mode.APPLY).status, "upstream_unverified")
        self.assertEqual(automatic.tick(self.device, Mode.DISABLED).status, "disabled")
        self.assertEqual(automatic.tick(self.device, Mode.SHADOW).status, "shadow")
        self.assertEqual(automatic.tick(self.device, Mode.DRY_RUN).status, "dry_run")
        self.assertEqual(self.rig.writes, [])

    def test_committed_profitability_drives_automatic_dispatch_after_duration(self):
        from persistent import evaluate
        from switch_preflight import recommendation_reader
        from test_profitability import prices, snapshot

        db = self.fixture.db.with_name("policy.sqlite3")
        self.controller.recommend = recommendation_reader(db, "unit", clock=lambda: self.rig.now)
        grant = self.arm()
        automatic = AutomaticController(self.controller, lambda: grant, lambda device: True)
        policy = {"threshold": "0.25", "sustain_seconds": 60, "min_polls": 3, "max_poll_gap": 60}
        for index in range(3):
            now = self.rig.now
            head, parent = "0x" + f"{index + 2:02x}" * 32, "0x" + f"{index + 1:02x}" * 32
            evaluate(db, snapshot(now, 10_000_000 + index, head, parent), None, None, "QUAI",
                     now=now, policy=policy, market=prices(now), algorithm="sha256", device="unit")
            self.rig.connected = now - 1
            outcome = automatic.tick(self.device, Mode.APPLY)
            self.assertEqual(outcome.status, "complete" if index == 2 else "no_fresh_recommendation")
            self.rig.now += 30
        with closing(sqlite3.connect(self.fixture.db)) as db:
            row = db.execute("SELECT status, original, target, original_username FROM phase5_attempts").fetchone()
        self.assertEqual(row, ("complete", "QUAI", "QI", self.device.quai + ".rig"))
        self.assertEqual(len(self.rig.writes), 1)

    def test_no_production_apply_or_unapproved_device(self):
        self.fixture.recommendation = replace(self.fixture.recommendation, price_basis="operator_supplied")
        grant = self.arm()
        automatic = AutomaticController(self.controller, lambda: grant, lambda device: True)
        self.assertEqual(automatic.tick(replace(self.device, endpoint=("stratum+tcp", "other", 3333)),
                                        Mode.APPLY).status, "approval_required")
        self.controller.simulation = False
        self.assertEqual(automatic.tick(self.device, Mode.APPLY).status, "apply_disabled")
        self.assertEqual(self.rig.writes, [])

    def test_auto_recovery_confirms_but_does_not_replay(self):
        self.fixture.recommendation = replace(self.fixture.recommendation, price_basis="operator_supplied")
        grant = self.arm()
        self.rig.fail = "crash"
        automatic = AutomaticController(self.controller, lambda: grant, lambda device: True)
        with self.assertRaises(KeyboardInterrupt):
            automatic.tick(self.device, Mode.APPLY)
        resumed = AutomaticController(self.fixture.make_controller(), lambda: None, lambda device: False)
        self.assertEqual(resumed.recover(self.device).status, "complete")
        self.assertEqual(len(self.rig.writes), 1)


class ParityTests(unittest.TestCase):
    def test_quai_market_price_cancels_in_protocol_implied_advantage(self):
        from decimal import Decimal
        from profitability import ConversionQuote, MarketPrices, assess_profitability, protocol_implied_price
        from test_profitability import HEAD, NOW, snapshot

        # A=54 QUAI, B=905 qits, rounded slot bases 6 QUAI and 100 qits.
        quote = ConversionQuote(1000, 54 * 10**18 * 1000 // 905, HEAD, 10_000_000, NOW)
        reports = []
        for price in (Decimal("0.05"), Decimal("4.21")):
            inputs = MarketPrices(str(price), str(protocol_implied_price(price, quote)), "USD", NOW, "fixture", quote)
            reports.append(assess_profitability(snapshot(), inputs, NOW))
        self.assertEqual(reports[0]["advantage_pct"], reports[1]["advantage_pct"])
        self.assertEqual(reports[0]["preferred_asset"], "QUAI")
        self.assertAlmostEqual(float(reports[0]["advantage_pct"]), 5 / 9)


class DashboardPhase6Tests(unittest.TestCase):
    def test_remote_profile_outage_holds_without_local_collector_or_worker_api(self):
        from unittest.mock import Mock, patch
        from dashboard import Application

        with tempfile.TemporaryDirectory() as directory:
            source = Mock(kind="remote")
            source.snapshot.side_effect = OSError("provider down")
            app = Application(directory, chain_provider=source)
            app.mutate("/api/settings", {"revision": 0, "patch": {"mode": "shadow"}})
            with (patch("dashboard_runtime.collect_snapshot") as local,
                  patch.object(app.discovery, "refresh") as stats):
                app.runtime.step()
            local.assert_not_called()
            stats.assert_not_called()
            result = app.read("/api/status")
            self.assertEqual(result["provider"]["kind"], "remote")
            self.assertEqual(result["evaluation"]["action"], "HOLD")
            self.assertEqual(result["evaluation"]["status"], "unavailable")

    def test_changing_approved_pair_invalidates_cached_payout_and_managed_baseline(self):
        from unittest.mock import patch
        from dashboard import Application

        with tempfile.TemporaryDirectory() as directory:
            app = Application(directory)
            device_id = "a" * 64
            row = {"device_id": device_id, "algorithm": "sha256", "address": "192.168.1.2"}
            result = {"detection": "QI", "verification": "unavailable", "basis": "configured",
                      "upstream": {"kind": "other", "destination": None, "compatibility": "unknown"},
                      "observed_at": 1}
            with (patch.object(app.discovery, "devices", return_value=[row]),
                  patch.object(app.discovery, "device", return_value=row),
                  patch.object(app.detection_reader, "detect", return_value=result)):
                app.mutate("/api/settings", {"revision": 0, "patch": {
                    "global": {"payout": {"quai": test_switching.QUAI, "qi": test_switching.QI}},
                    "device": {"id": device_id, "managed": True, "current": "QUAI"}}})
                self.assertEqual(app.mutate("/api/detect", {"id": device_id})["detection"], "QI")
                _, settings = app.store.read()
                self.assertEqual(app.runtime.context(settings, row)[3], "QI")
                app.mutate("/api/settings", {"revision": 1, "patch": {
                    "global": {"payout": {"qi": test_switching.QI[:-1] + "4"}}}})
                _, settings = app.store.read()
                self.assertEqual(app.read_detection(settings, row)["detection"], "unavailable")
                self.assertIsNone(app.runtime.context(settings, row)[3])
