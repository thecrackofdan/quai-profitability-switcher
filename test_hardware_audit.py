import json
import tempfile
import time
import unittest
from pathlib import Path

from hardware_audit import audit_asic, capabilities, write_private
from test_inventory import QUAI, QI
from test_phase3b import AXE, Q_VERSION, pool_rows


class AuditTests(unittest.TestCase):
    def test_dirty_axe_reports_saved_primary_without_claiming_active_pool(self):
        payload = {**AXE, "version": "v2.13.0b1-28-gdee4339-dirty",
                   "stratumUser": f"{QUAI.upper()}.My_Rig-1", "isUsingFallbackStratum": True}
        paths = []

        def get(ip, path, deadline):
            paths.append(path)
            return payload

        report, private = audit_asic("axeos", "192.168.1.30", {"quai": QUAI, "qi": QI}, http=get)
        self.assertEqual(report["configured_match"], "QUAI")
        self.assertEqual(report["active_pool"], "unavailable")
        self.assertEqual(report["compatibility"]["levels"], ["configuration readable"])
        self.assertEqual(private["configured"]["authorization"], payload["stratumUser"])
        self.assertEqual(private["configured"]["worker"], "My_Rig-1")
        self.assertNotIn("My_Rig-1", json.dumps(report))
        self.assertEqual(paths, ["/api/system/info", "/api/system/info"])

    def test_avalon_uses_primary_slot_and_checks_active_failover_separately(self):
        packet = json.loads(pool_rows(False, True, timestamp=int(time.time())))
        packet["POOLS"][1]["User"] = QI + ".fallback"
        report, private = audit_asic("avalon", "192.168.1.31", {"quai": QUAI, "qi": QI},
                                    version=lambda *_: Q_VERSION, pools=lambda *_: json.dumps(packet).encode())
        self.assertEqual((report["configured_match"], report["active_match"]), ("QUAI", "QI"))
        self.assertEqual(private["active"]["worker"], "fallback")
        self.assertTrue(report["compatibility"]["write_documented"])
        self.assertFalse(report["compatibility"]["pilot_ready"])

    def test_disagreed_readback_blocks_private_capture(self):
        changed = iter([AXE, {**AXE, "stratumUser": QI + ".rig"}])
        report, private = audit_asic("axeos", "192.168.1.32", {"quai": QUAI, "qi": QI},
                                    http=lambda *_: next(changed))
        self.assertEqual(report["configured_match"], "ambiguous")
        self.assertEqual(private, {})

    def test_private_capture_is_exclusive_and_redaction_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "capture.json"
            write_private(target, {"authorization": QUAI + ".rig"})
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                write_private(target, {})

    def test_unknown_firmware_never_inherits_write_support(self):
        self.assertFalse(capabilities("avalon", "Avalon Q", "25052801_other")["write_documented"])

    def test_dg_firmware_variants_never_share_write_or_active_qualification(self):
        from test_dg1 import response

        packet = response(address=QUAI, ts=int(time.time()))
        packet["INFO"]["dev_sn"] = "SERIAL123456"
        report, private = audit_asic("dg1", "192.168.1.33", {"quai": QUAI, "qi": QI},
                                    http=lambda *_: packet)
        self.assertEqual(report["configured_match"], "QUAI")
        self.assertEqual(report["active_pool"], "observed")
        self.assertFalse(report["compatibility"]["write_documented"])
        self.assertEqual(private["configured"]["authorization"], QUAI + ".rig1")
        packet["INFO"]["miner_version"] = "DG-Home1_V1.0.4"
        old, private = audit_asic("dg1", "192.168.1.33", {"quai": QUAI, "qi": QI},
                                 http=lambda *_: packet)
        self.assertEqual(old["configured_match"], "unavailable")
        self.assertEqual(old["compatibility"]["levels"], ["identification only"])
        self.assertFalse(private)

    def test_invalid_configuration_is_not_journaled(self):
        for payload, expected in (({"version": AXE["version"]}, "unavailable"),
                                  ({**AXE, "stratumUser": "foreign.account"}, "unknown")):
            with self.subTest(expected=expected):
                report, private = audit_asic("axeos", "192.168.1.34", {"quai": QUAI, "qi": QI},
                                            http=lambda *_: payload)
                self.assertEqual(report["configured_match"], expected)
                self.assertFalse(private)

    def test_gpu_service_attribution_uses_only_fixed_reads(self):
        from gpu_inspection import MAX_CMDLINE, UNIT_QUERY, allowed_command, known_service

        read = ("head", "-c", str(MAX_CMDLINE + 1))
        unit_path = "/system.slice/quai-kawpow-miner.service"
        values = {
            UNIT_QUERY: f"LoadState=loaded\nActiveState=active\nMainPID=123\nControlGroup={unit_path}\n".encode(),
            (*read, "/proc/123/cgroup"): f"0::{unit_path}\n".encode(),
            (*read, "/proc/123/stat"): b"123 (miner) " + b"0 " * 19 + b"42",
        }

        def read_only(command):
            self.assertTrue(allowed_command(command))
            return values[command]

        self.assertEqual(known_service(read_only, "123", b"42"), "existing standard miner unit")
        self.assertEqual(known_service(read_only, "123", b"43"), "service attribution ambiguous")
        for method in ("restart", "stop", "enable", "reload"):
            self.assertFalse(allowed_command(("systemctl", method, "quai-kawpow-miner.service")))
        self.assertFalse(allowed_command(("kill", "-TERM", "123")))
