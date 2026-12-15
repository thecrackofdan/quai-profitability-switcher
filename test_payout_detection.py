import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard_discovery import Discovery
from hardware_adapters import ADAPTERS, AXEOS_INFO, Hardware, PoolEvidence
from miner_discovery import persist_discovery
from payout_detection import DetectionReader, choose_asset, upstream_for

QUAI = "0x0011" + "22" * 18
QI = "0x0081" + "22" * 18


class PayoutDetectionTests(unittest.TestCase):
    def test_exact_approved_address_or_username(self):
        self.assertEqual(choose_asset(QUAI.upper() + ".rig", QUAI, QI), "QUAI")
        self.assertEqual(choose_asset(QI, QUAI, QI), "QI")
        self.assertEqual(choose_asset("0x0082" + "22" * 18, QUAI, QI), "unknown")
        self.assertEqual(choose_asset("third-party-account", QUAI, QI), "unknown")
        self.assertEqual(choose_asset(None, QUAI, QI), "unavailable")
        self.assertEqual(choose_asset(QI, QI, QI), "ambiguous")

    def test_profile_and_hosted_upstream_compatibility_are_exact(self):
        profile = {"stratum_host": "node.local", "algorithm_ports": {"sha256": 7333}}
        self.assertEqual(upstream_for(("stratum+tcp", "node.local", 7333), "sha256", profile)["kind"],
                         "go-quai")
        self.assertEqual(upstream_for(("stratum+tcp", "mining-us.stratumx.org", 3333), "sha256", profile)
                         ["compatibility"], "documented")
        for host, port in (("mining-us.stratumx.org.example", 3333), ("mining-us.stratumx.org", 5999)):
            self.assertEqual(upstream_for(("stratum+tcp", host, port), "sha256", profile)
                             ["compatibility"], "unknown")

    def make_inventory(self, model, adapter="axeos", address="192.168.0.2"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        source = root / "hardware.sqlite3"
        row, = persist_discovery(source, [address], [("identified", ADAPTERS[adapter], model)],
                                 None, time.time())
        return Discovery(root, hardware_db=source), row

    def test_detects_exact_axeos_primary_without_claiming_active_verification(self):
        live = Hardware("Bitaxe-compatible", "AxeOS board 401 (BM1366)", "v2.4.2", "sha256",
                        "abcdef012345", PoolEvidence(("stratum+tcp", "mining-us.stratumx.org", 3333),
                                                      "secret-worker", QUAI, False, time.time()))
        discovery, row = self.make_inventory(live)
        with patch("miner_discovery.probe_address", return_value=("identified", ADAPTERS["axeos"], live)):
            result = DetectionReader(discovery).detect(row, "local", {"quai": QUAI, "qi": QI})
        self.assertEqual((result["detection"], result["basis"], result["verification"]),
                         ("QUAI", "configured", "unavailable"))
        self.assertEqual(result["upstream"]["kind"], "stratumx")
        self.assertNotIn("secret-worker", repr(result))
        self.assertNotIn(QUAI, repr(result))

        def fallback(ip, adapters, timeout, http, avalon, **kwargs):
            http(ip, AXEOS_INFO, 0)
            return ("identified", adapters[0], live)

        with patch("miner_discovery.probe_address", side_effect=fallback):
            result = DetectionReader(discovery, http_probe=lambda *_: {"isUsingFallbackStratum": 1}
                                     ).detect(row, "local", {"quai": QUAI, "qi": QI})
        self.assertEqual(result["detection"], "ambiguous")

    def test_identity_change_and_non_private_manual_host(self):
        old = Hardware("Bitaxe-compatible", "AxeOS board 401 (BM1366)", "v2.4.2", "sha256",
                       "abcdef012345")
        new = Hardware(old.manufacturer, old.model, old.firmware, old.algorithm, "abcdef012346")
        discovery, row = self.make_inventory(old)
        with patch("miner_discovery.probe_address", return_value=("identified", ADAPTERS["axeos"], new)):
            self.assertEqual(DetectionReader(discovery).detect(row, "local", {})["detection"], "ambiguous")
        registered, = discovery.register({"address": "192.0.2.1", "adapter": "axeos"},
                                         "local")["observations"]
        with patch("miner_discovery.probe_address") as probe:
            with self.assertRaises(ValueError):
                discovery.identify(registered["device_id"], "local")
            probe.assert_not_called()

    def test_active_fallback_and_saved_primary_are_separate_matches(self):
        now = time.time()
        primary = PoolEvidence(("stratum+tcp", "pool.example", 3333), "primary", QUAI, False, now)
        fallback = PoolEvidence(("stratum+tcp", "fallback.example", 3333), "backup", QI, True, now)
        live = Hardware("Canaan", "Avalon Q", "25052801_14a19a2", "sha256", "feed0123456789aa",
                        fallback, configuration_observed=True, active_pool_observed=True, configured_pool=primary)
        discovery, row = self.make_inventory(live, adapter="avalon")
        with patch("miner_discovery.probe_address", return_value=("identified", ADAPTERS["avalon"], live)):
            result = DetectionReader(discovery).detect(row, "local", {"quai": QUAI, "qi": QI})
        self.assertEqual((result["configured_match"], result["active_match"], result["detection"]),
                         ("QUAI", "QI", "ambiguous"))

    def test_firmware_change_during_review_blocks_the_previous_identity(self):
        baseline = Hardware("Canaan", "Avalon Q", "25052801_14a19a2", "sha256", "feed0123456789aa")
        changed = Hardware("Canaan", "Avalon Q", "25052802_14a19a2", "sha256", "feed0123456789aa")
        discovery, row = self.make_inventory(baseline, adapter="avalon")
        with patch("miner_discovery.probe_address", return_value=("identified", ADAPTERS["avalon"], changed)):
            result = DetectionReader(discovery).detect(row, "local", {})
        self.assertTrue(result["identity_changed"])
        self.assertEqual(result["detection"], "ambiguous")
