import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from dashboard_settings import Conflict, Store, effective, public


QUAI = "0x0110" + "01" * 18
QI = "0x0190" + "02" * 18
OTHER_ZONE_QI = "0x0290" + "02" * 18


class DashboardSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "settings.sqlite"

    def update(self, store, revision, patch):
        return store.update(revision, patch, profiles={"local"}, devices={"rig"})

    def test_defaults_and_legacy_policy_survive_restart(self):
        self.assertEqual(Store(self.path).read()[1]["global"]["policy"], {
            "threshold": "0.25", "sustain_seconds": 180, "interval": 60,
            "cooldown_seconds": 300, "min_polls": 3,
        })
        legacy_path = self.path.with_name("legacy.sqlite")
        store = Store(legacy_path, {"threshold": "7.5"},
                      legacy_devices={"rig": {"interval": 45}})
        revision, value = store.read()
        self.assertEqual(effective(value, "rig")["policy"]["interval"], 45)
        self.update(store, revision, {"profile": "local"})
        revision, value = Store(legacy_path, {"threshold": "1"}).read()
        self.assertEqual(value["profile"], "local")
        self.assertEqual(effective(value, "rig")["policy"]["threshold"], "7.5")
        self.assertEqual(legacy_path.stat().st_mode & 0o777, 0o600)

    def test_device_override_can_inherit_again_and_public_data_redacts_addresses(self):
        store = Store(self.path)
        revision, _ = store.read()
        revision, value = self.update(store, revision, {
            "global": {"payout": {"quai": QUAI, "qi": QI}},
            "device": {"id": "rig", "name": "Rig", "policy": {"threshold": "1"},
                       "payout": {"qi": QI}, "current": "QUAI"},
        })
        self.assertEqual(effective(value, "rig")["payout"], {"quai": QUAI, "qi": QI})
        self.assertEqual(public(value)["devices"]["rig"]["payout"], {"qi": True})
        self.assertEqual(public(value)["global"]["payout"], {"quai": True, "qi": True})
        _, value = self.update(store, revision, {
            "device": {"id": "rig", "name": None, "policy": {"threshold": None},
                       "payout": {"qi": None}, "current": None},
        })
        self.assertEqual(effective(value, "rig"), {
            "policy": value["global"]["policy"], "payout": {"quai": QUAI, "qi": QI},
            "current": None, "name": None,
        })

    def test_global_updates_validate_inherited_pairs_atomically(self):
        store = Store(self.path)
        revision, _ = store.read()
        revision, value = self.update(store, revision, {
            "global": {"payout": {"quai": QUAI}}, "device": {"id": "rig", "payout": {"qi": QI}},
        })
        with self.assertRaises(ValueError):
            self.update(store, revision, {
                "mode": "shadow", "global": {"payout": {"quai": QUAI.replace("0x01", "0x02", 1)}},
            })
        self.assertEqual(store.read(), (revision, value))

    def test_malformed_and_unsupported_changes_leave_revision_intact(self):
        store = Store(self.path)
        original = store.read()
        for patch in (
            {"mode": "live"}, {"mode": []}, {"profile": "unknown"}, {"extra": 1},
            {"global": {"policy": {"sustain_seconds": 62}}},
            {"global": {"policy": {"min_polls": True}}},
            {"global": {"payout": {"quai": QI}}},
            {"global": {"payout": {"quai": QUAI, "qi": OTHER_ZONE_QI}}},
            {"device": {"id": None}}, {"device": {"id": "unknown"}},
            {"device": {"id": "rig", "name": "bad\nname"}},
            {"device": {"id": "rig", "current": "qi"}},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.update(store, original[0], patch)
        self.assertEqual(store.read(), original)

    def test_concurrent_updates_have_one_winner(self):
        store = Store(self.path)
        revision, _ = store.read()
        ready = threading.Barrier(2)

        def write(mode):
            ready.wait(timeout=5)
            try:
                return self.update(store, revision, {"mode": mode})[0]
            except Conflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(write, ("shadow", "dry-run")))
        self.assertCountEqual(results, ["conflict", revision + 1])

    def test_refuses_unrelated_database_without_modifying_it(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE observations (timestamp REAL)")
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            Store(self.path).read()
        self.assertEqual(self.path.read_bytes(), original)

    def test_refuses_a_settings_database_from_a_newer_version(self):
        Store(self.path).read()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("PRAGMA user_version = 100")
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            Store(self.path).read()
        self.assertEqual(self.path.read_bytes(), original)

    def test_clearing_a_global_payout_keeps_its_empty_marker(self):
        store = Store(self.path)
        revision, _ = store.read()
        revision, _ = self.update(store, revision, {"global": {"payout": {"quai": QUAI}}})
        _, settings = self.update(store, revision, {"global": {"payout": {"quai": None}}})
        self.assertEqual(effective(settings, "rig")["payout"], {"quai": None, "qi": None})
        self.assertEqual(public(settings)["global"]["payout"], {"quai": None, "qi": None})
