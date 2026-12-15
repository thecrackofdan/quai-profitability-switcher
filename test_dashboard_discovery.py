import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard_discovery import Discovery
from hardware_adapters import ADAPTERS, Hardware, PoolEvidence
from inventory import record_inventory
from miner_discovery import persist_discovery


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.hardware_db = self.workspace / "existing-hardware.sqlite3"
        self.discovery = Discovery(self.workspace, hardware_db=self.hardware_db)

    def test_approval_private_literals_and_bounded_ranges(self):
        invalid = [
            {"ips": ["192.168.1.2"]},
            {"approved": True, "ips": ["127.0.0.1"]},
            {"approved": True, "ips": ["192.0.2.1"]},
            {"approved": True, "ips": ["::ffff:192.168.1.2"]},
            {"approved": True, "ips": ["miner.local"]},
            {"approved": True, "ranges": ["192.168.1.2"]},
            {"approved": True, "ranges": ["192.168.1.0/24"]},
            {"approved": True, "ips": ["192.168.1.2"], "check_ssh": True},
        ]
        with patch("miner_discovery.discover") as scan:
            for body in invalid:
                with self.subTest(body=body), self.assertRaises(ValueError):
                    self.discovery.discover(body, "local")
            scan.assert_not_called()
        self.assertFalse(self.hardware_db.exists())

    def test_scan_records_asset_without_raw_pool_identity(self):
        hardware = Hardware("Bitaxe-compatible", "AxeOS board 401 (BM1366)", "v2.4.2",
                            "sha256", "abcdef012345",
                            PoolEvidence(("stratum+tcp", "127.0.0.1", 3333), "privateworker",
                                         "0x0080" + "11" * 18, False, time.time()),
                            metadata={"identification_schema": "legacy_v2.4.2",
                                      "primary_pool_tls_mode": "disabled", "raw": "sensitive"})
        with patch("miner_discovery.probe_address") as probe:
            probe.return_value = ("identified", ADAPTERS["axeos"], hardware)
            result = self.discovery.discover(
                {"approved": True, "ips": ["192.168.1.2"], "adapters": ["axeos"]}, "local")
        row, = result["observations"]
        self.assertEqual(row["configured_payout_asset"], "QI")
        self.assertNotIn("privateworker", json.dumps(result))
        self.assertNotIn("abcdef012345", json.dumps(result))
        self.assertEqual(row["hardware_details"], {"identification_schema": "legacy_v2.4.2",
                                                  "primary_pool_tls_mode": "disabled"})
        self.assertTrue(self.discovery.matches_identity("local", row["device_id"], "abcdef012345"))
        self.assertFalse(self.hardware_db.exists())

    def test_reads_existing_hardware_and_preserves_multiple_gpus_per_host(self):
        cards = [Hardware("NVIDIA", model, None, "kawpow", stable_identifier=model)
                 for model in ("900", "1000")]
        persist_discovery(self.hardware_db, ["local", "local"],
                          [("identified", ADAPTERS["gpu"], card) for card in cards],
                          None, time.time())
        original = self.hardware_db.read_bytes()
        self.discovery.register({"address": "10.1.2.3", "adapter": "axeos"}, "local")
        rows = self.discovery.devices("local")
        self.assertEqual({row["model"] for row in rows if row["adapter"] == "gpu"}, {"900", "1000"})
        self.assertEqual(self.hardware_db.read_bytes(), original)

    def test_rejects_concurrent_operations_and_source_path_aliases(self):
        with self.discovery._bounded_operation(), patch("miner_discovery.discover") as scan:
            with self.assertRaises(ValueError):
                self.discovery.discover({"approved": True, "ips": ["10.1.2.3"]}, "local")
            scan.assert_not_called()
        scratch_source = self.discovery.scratch_hardware
        aliased = Discovery(self.workspace, hardware_db=scratch_source)
        with self.assertRaises(ValueError):
            aliased.register({"address": "10.1.2.3", "adapter": "axeos"}, "local")
        self.assertFalse(scratch_source.exists())

    def test_rejects_scratch_symlinks_and_hardlinks_to_existing_sources(self):
        self.hardware_db.write_bytes(b"source data")
        scratch = self.discovery.scratch_hardware
        scratch.parent.mkdir(parents=True)
        for link in (lambda: scratch.symlink_to(self.hardware_db),
                     lambda: os.link(self.hardware_db, scratch)):
            link()
            with self.assertRaises(ValueError):
                self.discovery.register({"address": "10.1.2.3", "adapter": "axeos"}, "local")
            scratch.unlink()
        self.assertEqual(self.hardware_db.read_bytes(), b"source data")

    def test_manual_registration_does_not_probe(self):
        with patch("miner_discovery.discover") as scan:
            result = self.discovery.register({"address": "2001:db8::1", "adapter": "gpu"}, "local")
        scan.assert_not_called()
        self.assertEqual(result["observations"][0]["status"], "manual")
        self.assertEqual(self.discovery.devices("local")[0]["address"], "2001:db8::1")
        self.assertFalse(self.hardware_db.exists())

    def test_hostname_registration_is_offline_and_auto_verify_uses_only_pinned_ip(self):
        body = {"address": "Miner.Local", "adapter": "auto", "management_ip": "192.168.2.3",
                "manufacturer": "Claimed maker", "model": "Claimed model",
                "firmware_family": "Claimed family", "firmware_version": "v9.9",
                "transport": "HTTP Digest"}
        with patch("socket.getaddrinfo") as dns, patch("miner_discovery.probe_address") as probe:
            registered, = self.discovery.register(body, "local")["observations"]
            probe.assert_not_called()
            dns.assert_not_called()
            self.assertEqual(registered["registered_address"], "miner.local")
            self.assertEqual(registered["address"], "192.168.2.3")
            self.assertEqual(registered["operator_hints"]["firmware_version"], "v9.9")
            self.assertNotIn("firmware", registered)
            self.assertNotIn("manufacturer", registered)

            detected = Hardware("Observed maker", "Observed model", "v2.4.2", "sha256",
                                "abcdef012345")
            probe.return_value = ("identified", ADAPTERS["axeos"], detected)
            row, = self.discovery.identify(registered["device_id"], "local")["observations"]
            dns.assert_not_called()
            self.assertEqual(probe.call_args.args[0], "192.168.2.3")
            self.assertEqual([adapter.key for adapter in probe.call_args.args[1]], ["axeos", "dg1", "avalon"])
        self.assertEqual(row["firmware"], "v2.4.2")
        self.assertEqual(row["manufacturer"], "Observed maker")
        self.assertEqual(row["registered_address"], "miner.local")
        self.assertEqual(row["operator_hints"]["firmware_version"], "v9.9")
        saved, = Discovery(self.workspace, hardware_db=self.hardware_db).devices("local")
        self.assertEqual(saved["device_id"], row["device_id"])
        self.assertEqual(saved["operator_hints"], row["operator_hints"])

    def test_hostname_registration_rejects_unpinned_and_non_private_targets(self):
        for body in (
            {"address": "miner.local"},
            {"address": "miner.local", "management_ip": "127.0.0.1"},
            {"address": "miner.local", "management_ip": "192.0.2.2"},
            {"address": "http://miner.local", "management_ip": "192.168.2.3"},
            {"address": "10.0.0.256", "management_ip": "192.168.2.3"},
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.discovery.register({**body, "adapter": "auto"}, "local")
        self.assertFalse(self.discovery.scratch.exists())

    def test_verified_firmware_and_address_update_replace_old_view_for_stable_identity(self):
        adapter = ADAPTERS["dg1"]
        before = Hardware("ElphaPex", "DG Home 1", "DG-Home1_V1.0.4", "scrypt", "stable")
        old, = persist_discovery(self.hardware_db, ["192.168.2.1"],
                                 [("identified", adapter, before)], None, time.time() - 1)
        registered, = self.discovery.register({"address": "192.168.2.2", "adapter": "auto",
                                               "firmware_version": "DG-Home1_V1.0.4"},
                                              "local")["observations"]
        after = Hardware("ElphaPex", "DG Home 1", "DG-Home1_V1.0.5", "scrypt", "stable")
        with patch("miner_discovery.probe_address", return_value=("identified", adapter, after)):
            self.discovery.identify(registered["device_id"], "local")
        row, = self.discovery.devices("local")
        self.assertEqual(row["device_id"], old["device_id"])
        self.assertEqual(row["address"], "192.168.2.2")
        self.assertEqual(row["firmware"], "DG-Home1_V1.0.5")
        self.assertEqual(row["operator_hints"]["firmware_version"], "DG-Home1_V1.0.4")

    def test_contradictory_scratch_read_invalidates_imported_firmware(self):
        address = "192.168.2.3"
        adapter = ADAPTERS["avalon"]
        device = Hardware("Canaan", "Avalon Q", adapter.q_pool_firmware, "sha256", "stable")
        baseline, = persist_discovery(self.hardware_db, [address], [("identified", adapter, device)],
                                      None, time.time() - 1)
        original = self.hardware_db.read_bytes()
        with patch("miner_discovery.probe_address", return_value=("ambiguous", None, None)):
            row, = self.discovery.identify(baseline["device_id"], "local")["observations"]
        self.assertFalse(row["compatibility"]["write_simulated"])
        self.assertEqual(self.discovery.devices("local")[0]["latest_status"], "ambiguous")
        self.assertEqual(self.hardware_db.read_bytes(), original)

    def test_named_refresh_writes_to_scratch_and_does_not_mask_failure(self):
        source = self.workspace / "workers.sqlite3"
        record_inventory(source, [], now=time.time())
        original = source.read_bytes()
        profiles = self.workspace / "nodes.json"
        profiles.write_text(json.dumps({"rig": {
            "workers_url": "http://127.0.0.1:3336/api/pool/workers",
            "inventory_db": source.name, "stratum_host": "192.168.2.2",
            "algorithm_ports": {"sha256": 3335},
        }}))
        discovery = Discovery(self.workspace, profiles_path=profiles)
        self.assertEqual(discovery.stratum("rig")["status"], "ok")
        with patch("miner_discovery.fetch", side_effect=OSError("private")) as fetch:
            with self.assertRaises(ValueError):
                discovery.refresh({"url": "http://bad"}, "rig")
            fetch.assert_not_called()
            status = discovery.refresh({}, "rig")
        fetch.assert_called_once_with("http://127.0.0.1:3336/api/pool/workers")
        self.assertEqual(status["status"], "unavailable")
        self.assertEqual(status["connected"], {})
        self.assertEqual(source.read_bytes(), original)

    def test_local_profile_cannot_redirect_the_local_runtime(self):
        profiles = self.workspace / "nodes.json"
        profiles.write_text(json.dumps({"local": {
            "workers_url": "http://192.168.2.2:3336/api/pool/workers",
            "inventory_db": "workers.sqlite3", "stratum_host": "192.168.2.2",
            "algorithm_ports": {"sha256": 3333},
        }}))
        with self.assertRaises(ValueError):
            Discovery(self.workspace, profiles_path=profiles)

    def test_outdated_source_inventory_has_no_counts(self):
        source = self.workspace / "controller.sqlite3"
        record_inventory(source, [], now=time.time() - 200)
        discovery = Discovery(self.workspace, inventory_db=source)
        self.assertEqual(discovery.stratum("local"), {"status": "stale", "connected": {}})
