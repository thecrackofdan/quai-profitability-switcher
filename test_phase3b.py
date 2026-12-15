import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from axeos_diagnostic import diagnose
from dg1 import parse_pools, sample_timestamp, Unavailable
from hardware_adapters import ADAPTERS, AXEOS_ASIC, AXEOS_INFO, ProbeTransport, UnknownDevice
from miner_discovery import persist_discovery
from test_dg1 import response
from test_inventory import NOW, QI, QUAI, worker
from inventory import record_inventory

Q_VERSION = (b"STATUS=S,Code=22|VERSION,PROD=Avalon Q,MODEL=Q,"
             b"LVERSION=25052801_14a19a2,DNA=020100009eb2cff1|")
DEVICE_IP = "192.0.2.20"


def pool_rows(*active, timestamp=NOW, username=f"{QUAI}.rig", target="mining.example:9876"):
    payload = {
        "STATUS": [{"STATUS": "S", "Code": 7, "When": timestamp, "Msg": f"{len(active)} Pool(s)"}],
        "POOLS": [
            {"POOL": index, "URL": "stratum+tcp://" + target, "User": username,
             "Status": "Alive", "Has Stratum": True, "Stratum Active": enabled,
             "Stratum URL": target.rsplit(":", 1)[0] if enabled else "",
             "Priority": index, "Password": "never-store"}
            for index, enabled in enumerate(active)
        ],
    }
    return json.dumps(payload).encode()


AXE = {
    "ASICModel": "BM1370", "boardVersion": "601", "version": "v2.15.2rc0",
    "axeOSVersion": "v2.15.2rc0", "macAddr": "12:34:56:78:9a:bc",
    "stratumURL": "mining.example", "stratumPort": 9876, "stratumTLS": False,
    "stratumUser": f"{QUAI}.rig", "stratumPass": "never-store",
}


class Phase3BTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "hardware.sqlite3"
        self.inventory = Path(directory.name) / "stratum.sqlite3"
        self.profile = {"name": "quai", "inventory_db": self.inventory,
                        "stratum_host": "mining.example", "algorithm_ports": {"sha256": 9876}}

    def test_dg_only_completely_empty_rows_can_have_unknown_status(self):
        payload = response()
        empty = {"index": 1, "url": "", "user": "", "status": "Unknown"}
        payload["POOLS"].append(empty)
        self.assertEqual(len(parse_pools(payload)), 1)
        for changed in ({"url": "stratum+tcp://mining.example:9876"}, {"user": f"{QUAI}.rig"},
                        {"status": "Alive"}, {"status": "alive"}, {"status": "Active"}, {"status": None}):
            with self.subTest(changed=changed):
                payload["POOLS"][1] = {**empty, **changed}
                with self.assertRaises(Unavailable):
                    parse_pools(payload)

    def test_dg104_still_unsupported_and_105_clock_checked(self):
        payload = response()
        self.assertEqual(sample_timestamp(payload, NOW, 180), NOW)
        with self.assertRaisesRegex(Unavailable, "timestamp"):
            sample_timestamp(payload, NOW+181, 180)
        payload["INFO"]["miner_version"] = "DG-Home1_V1.0.4"
        with self.assertRaisesRegex(Unavailable, "firmware"):
            sample_timestamp(payload, NOW, 180)

    def test_axe_current_prerelease_independently_matches_config_only(self):
        with patch("hardware_adapters.time.time", return_value=NOW):
            hardware = ADAPTERS["axeos"].identify(DEVICE_IP, ProbeTransport(float("inf"), lambda *_: AXE))
        self.assertEqual(hardware.firmware, "v2.15.2rc0")
        self.assertFalse(hardware.pool.live)
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        row = self.persist("axeos", hardware)
        self.assertEqual(row["stratum_agreement"], "configured_identity_matches")
        self.assertEqual(row["verification"], "unavailable")

    def test_axe_missing_ui_version_requires_secondary_matching_hardware(self):
        info = dict(AXE)
        del info["axeOSVersion"]
        asic = {"ASICModel": "BM1370", "deviceModel": "Gamma", "asicCount": 1,
                "defaultFrequency": 525, "defaultVoltage": 1150, "swarmColor": "red"}

        def get(_, endpoint, deadline):
            return info if endpoint == AXEOS_INFO else asic

        transport = ProbeTransport(float("inf"), get)
        hardware = ADAPTERS["axeos"].identify(DEVICE_IP, transport)
        self.assertEqual(hardware.metadata["identification_schema"], "corroborated_asic")
        asic["ASICModel"] = "BM1397"
        with self.assertRaises(UnknownDevice):
            ADAPTERS["axeos"].identify(DEVICE_IP, transport)

    def test_axe_diagnostic_redacts_keys_and_values_and_reports_rejection(self):
        payload = {**AXE, "ASICModel": "private-password", "unexpected-secret-key": "token",
                   "axeOSVersion": "private-token"}

        def request(address, endpoint, deadline, *, report):
            report["http_status"] = 200
            return payload

        result = diagnose(DEVICE_IP, http_probe=request)
        rendered = json.dumps(result)
        for secret in ("private-password", "private-token", "unexpected-secret-key", QUAI,
                       "never-store", AXE["macAddr"]):
            self.assertNotIn(secret, rendered)
        self.assertEqual(result["endpoints"][AXEOS_INFO]["http_status"], 200)
        self.assertIn("asic_model", result["reason"])

    def avalon(self, pools, *, version=Q_VERSION):
        transport = ProbeTransport(float("inf"), avalon_probe=lambda *_: version,
                                   avalon_pools_probe=lambda *_: pools)
        with patch("hardware_adapters.time.time", return_value=NOW):
            return ADAPTERS["avalon"].identify(DEVICE_IP, transport)

    def persist(self, adapter, device, now=NOW):
        return persist_discovery(self.db, [DEVICE_IP], [("identified", ADAPTERS[adapter], device)],
                                 self.profile, now)[0]

    def test_avalon_uses_reported_active_flag_not_pool_order(self):
        hardware = self.avalon(pool_rows(False, True))
        self.assertTrue(hardware.pool.live)
        self.assertEqual(hardware.pool.worker, "rig")
        self.assertEqual(hardware.pool.target, ("stratum+tcp", "mining.example", 9876))
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        row = self.persist("avalon", hardware)
        self.assertEqual((row["configuration_state"], row["verification"]), ("observed_live", "verified"))
        self.assertNotIn(b"never-store", self.db.read_bytes())
        self.assertNotIn(QUAI.encode(), self.db.read_bytes())

    def test_avalon_ambiguity_stale_and_configured_only(self):
        ambiguous = self.avalon(pool_rows(True, True))
        self.assertTrue(ambiguous.pool_ambiguous)
        stale = self.avalon(pool_rows(True, timestamp=NOW-181))
        self.assertIsNone(stale.pool)
        self.assertIn("stale", stale.configuration_reason)
        inactive = self.avalon(pool_rows(False))
        self.assertFalse(inactive.pool.live)
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        row = self.persist("avalon", inactive)
        self.assertEqual(row["verification"], "unavailable")
        self.assertEqual(row["stratum_agreement"], "configured_identity_matches")

    def test_avalon_verification_mismatch_and_missing_evidence(self):
        missing = self.persist("avalon", self.avalon(pool_rows(True)))
        self.assertEqual(missing["verification"], "unavailable")
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        for kwargs, expected in (
            ({"target": "wrong.example:9876"}, "mismatch"),
            ({"username": f"{QI}.rig"}, "mismatch"),
            ({"username": f"{QUAI}.different"}, "unavailable"),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.persist("avalon", self.avalon(pool_rows(True, **kwargs)))
                                 ["verification"], expected)
        with patch("hardware_adapters.time.time", return_value=NOW+181):
            transport = ProbeTransport(float("inf"), avalon_probe=lambda *_: Q_VERSION,
                                       avalon_pools_probe=lambda *_: pool_rows(True, timestamp=NOW+181))
            hardware = ADAPTERS["avalon"].identify(DEVICE_IP, transport)
        self.assertEqual(self.persist("avalon", hardware, NOW+181)["verification"], "unavailable")

    def test_avalon_plaintext_password_delimiters_and_identity_recheck(self):
        wire = (f"STATUS=S,When={NOW},Code=7,Msg=1 Pool(s)|POOL=0,URL=stratum+tcp://mining.example:9876,"
                f"User={QUAI}.rig,Password=redacted\\,options\\|escaped,Status=Alive,"
                "Has Stratum=true,Stratum Active=true,Stratum URL=mining.example|").encode()
        self.assertTrue(self.avalon(wire).pool.live)
        changed = Q_VERSION.replace(b"020100009eb2cff1", b"020100009eb2cff2")
        versions = iter([Q_VERSION, changed])
        transport = ProbeTransport(float("inf"), avalon_probe=lambda *_: next(versions),
                                   avalon_pools_probe=lambda *_: wire)
        with patch("hardware_adapters.time.time", return_value=NOW):
            hardware = ADAPTERS["avalon"].identify(DEVICE_IP, transport)
        self.assertIsNone(hardware.pool)
        self.assertIn("changed", hardware.configuration_reason)

    def test_avalon_other_firmware_does_not_send_pools(self):
        from unittest.mock import Mock
        probe = Mock()
        version = Q_VERSION.replace(b"25052801_14a19a2", b"25052801_14a19a9")
        transport = ProbeTransport(float("inf"), avalon_probe=lambda *_: version,
                                   avalon_pools_probe=probe)
        hardware = ADAPTERS["avalon"].identify(DEVICE_IP, transport)
        probe.assert_not_called()
        self.assertEqual(hardware.metadata["pool_capability"], "unsupported")

    def test_avalon_ambiguous_or_contradictory_runtime_never_verifies(self):
        payload = json.loads(pool_rows(True))
        cases = (
            ({"Stratum URL": "other.example"}, "disagrees"),
            ({"Status": "Dead"}, "disagrees"),
            ({"Status": "Undocumented"}, "unrecognized"),
            ({"Stratum Active": 1}, "unrecognized"),
        )
        for change, reason in cases:
            with self.subTest(change=change):
                sample = {**payload, "POOLS": [{**payload["POOLS"][0], **change}]}
                device = self.avalon(json.dumps(sample).encode())
                self.assertIsNone(device.pool)
                self.assertIn(reason, device.configuration_reason)

    def test_axe_legacy_and_unknown_protocol_boundaries(self):
        legacy = {**AXE, "version": "v2.4.2", "asicCount": 1,
                  "uptimeSeconds": 5, "runningPartition": "ota_0"}
        del legacy["axeOSVersion"]
        del legacy["stratumTLS"]
        hardware = ADAPTERS["axeos"].identify(DEVICE_IP, ProbeTransport(float("inf"), lambda *_: legacy))
        self.assertEqual(hardware.metadata["identification_schema"], "legacy_v2.4.2")
        self.assertIsNotNone(hardware.pool)
        modern = {**AXE, "stratumProtocol": "SV2"}
        hardware = ADAPTERS["axeos"].identify(DEVICE_IP, ProbeTransport(float("inf"), lambda *_: modern))
        self.assertTrue(hardware.configuration_observed)
        self.assertIsNone(hardware.pool)
        self.assertIn("protocol", hardware.configuration_reason)

    def test_dg_populated_pool_verifies_with_two_reported_empty_slots(self):
        payload = response(url="stratum+tcp://mining.example:9876", name="rig")
        payload["INFO"]["dev_sn"] = "ABC98765XYZ"
        payload["POOLS"] += [
            {"index": 1, "status": "Unknown", "url": "", "user": ""},
            {"index": 2, "status": "Unused", "url": "", "user": ""},
        ]
        with patch("hardware_adapters.time.time", return_value=NOW):
            device = ADAPTERS["dg1"].identify(DEVICE_IP, ProbeTransport(float("inf"), lambda *_: payload))
        self.profile["algorithm_ports"] = {"scrypt": 9876}
        record_inventory(self.inventory, [worker("rig", algorithm="scrypt")], now=NOW)
        self.assertEqual(self.persist("dg1", device)["verification"], "verified")
        payload["POOLS"][1] = {**payload["POOLS"][0], "index": 1}
        with patch("hardware_adapters.time.time", return_value=NOW):
            device = ADAPTERS["dg1"].identify(DEVICE_IP, ProbeTransport(float("inf"), lambda *_: payload))
        self.assertEqual(self.persist("dg1", device)["verification"], "ambiguous")

    def test_avalon_transport_refuses_control_command_before_connect(self):
        from hardware_adapters import avalon_read

        with patch("hardware_adapters.connect") as connect:
            with self.assertRaises(ValueError):
                avalon_read(DEVICE_IP, float("inf"), command="not-a-read", json_wire=False, port=4028)
        connect.assert_not_called()

    def test_avalon_rejects_truncated_pool_responses(self):
        payload = json.loads(pool_rows(True, True))
        payload["POOLS"].pop()
        truncated_json = self.avalon(json.dumps(payload).encode())
        self.assertIsNone(truncated_json.pool)
        self.assertIn("pool count", truncated_json.configuration_reason)
        wire = (f"STATUS=S,When={NOW},Code=7,Msg=1 Pool(s)|POOL=0,"
                f"URL=stratum+tcp://mining.example:9876,User={QUAI}.rig,"
                "Status=Alive,Has Stratum=true,Stratum Active=true,Stratum URL=mining.example")
        truncated_text = self.avalon(wire.encode())
        self.assertIsNone(truncated_text.pool)
        self.assertIn("incomplete", truncated_text.configuration_reason)

    def test_reported_axeos_dev_build_preserves_configured_only_evidence(self):
        version = "v2.13.0b1-28-gdee4339-dirty"
        payload = {**AXE, "boardVersion": "801", "version": version, "axeOSVersion": version}

        def request(address, endpoint, deadline, *, report):
            self.assertEqual(endpoint, AXEOS_INFO)
            report["http_status"] = 200
            return payload

        report = diagnose(DEVICE_IP, http_probe=request)
        self.assertEqual(report["status"], "identified")
        self.assertEqual(report["endpoints"][AXEOS_INFO]["identifiers"]["version"], version)
        self.assertNotIn(payload["macAddr"], json.dumps(report))
        self.assertNotIn(QUAI, json.dumps(report))
        with patch("hardware_adapters.time.time", return_value=NOW):
            device = ADAPTERS["axeos"].identify(
                DEVICE_IP, ProbeTransport(float("inf"), lambda *_: payload))
        self.assertEqual(device.model, "AxeOS board 801 (BM1370)")
        self.assertEqual(device.firmware, version)
        self.assertFalse(device.pool.live)
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        result = self.persist("axeos", device)
        self.assertEqual(result["stratum_agreement"], "configured_identity_matches")
        self.assertEqual(result["active_pool_state"], "unavailable")
        self.assertEqual(result["verification"], "unavailable")

    def test_axeos_describe_firmware_bounds(self):
        from hardware_adapters import AXEOS_VERSION, token

        for valid in ("v2.13.0b1-28-gdee4339-dirty", "v2.13.0-0-gdee4339",
                      "v2.13.0-rc2-14-gdee4339a1", "v2.13.0-dirty", "v2.13.0"):
            with self.subTest(valid=valid):
                self.assertEqual(token(valid, AXEOS_VERSION), valid)
        for invalid in (
            "v2.13.0b1-028-gdee4339-dirty", "v2.13.0b1-28-gdee433-dirty",
            "v2.13.0b1-28-gdee433x-dirty", "v2.13.0b1-28-gdee4339-dirty-dirty",
            "v2.13.0b1-gdee4339-dirty", "v2.13.0b1--28-gdee4339-dirty",
            "v2.13.0b1-1000000-gdee4339-dirty", "v2.13.0b1-28-g" + "a" * 1024 + "-dirty",
            "v2.13.0-dirty-28-gdee4339", "v2.13.0b1-28-gdee4339-dirty\n",
            "v2.13.0-custom", "v2.13.0b1-28-gdee4339+metadata",
        ):
            with self.subTest(invalid=invalid[:80]):
                self.assertIsNone(token(invalid, AXEOS_VERSION))

    def test_axeos_development_version_requires_hardware_corroboration(self):
        version = "v2.13.0b1-28-gdee4339-dirty"
        base = {**AXE, "boardVersion": "801", "version": version, "axeOSVersion": version}
        for changes, reason in (
            ({"ASICModel": None}, "asic_model"),
            ({"boardVersion": None}, "board_version"),
            ({"macAddr": None}, "stable_mac"),
            ({"macAddr": "ff:ff:ff:ff:ff:ff"}, "stable_mac"),
            ({"axeOSVersion": None}, "corroboration_mismatch"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(UnknownDevice, reason):
                ADAPTERS["axeos"].identify(DEVICE_IP, ProbeTransport(
                    float("inf"), lambda *_: {**base, **changes}))

    def axeos_primary(self, payload, now=NOW):
        with patch("hardware_adapters.time.time", return_value=now):
            return ADAPTERS["axeos"].identify(
                DEVICE_IP, ProbeTransport(float("inf"), lambda *_: payload))

    def test_axeos_live_numeric_tls_payload_matches_primary_configuration_only(self):
        version = "v2.13.0b1-28-gdee4339-dirty"
        payload = {**AXE, "boardVersion": "801", "version": version, "axeOSVersion": version,
                   "stratumURL": "192.0.2.45", "stratumPort": 3335,
                   "stratumTLS": 0, "isUsingFallbackStratum": 0,
                   "stratumUser": f"{QUAI.upper()}.rig"}
        device = self.axeos_primary(payload)
        self.assertEqual(device.pool.target, ("stratum+tcp", "192.0.2.45", 3335))
        self.assertEqual((device.pool.worker, device.pool.address), ("rig", QUAI))
        self.profile.update(stratum_host="192.0.2.45", algorithm_ports={"sha256": 3335})
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        row = self.persist("axeos", device)
        self.assertEqual(row["stratum_agreement"], "configured_identity_matches")
        self.assertEqual(row["configuration_state"], "observed_configured")
        self.assertEqual(row["active_pool_state"], "unavailable")
        self.assertEqual(row["verification"], "unavailable")

    def test_axeos_documented_tls_modes_and_boolean_variants(self):
        for flag, scheme, mode in (
            (0, "stratum+tcp", "disabled"), (False, "stratum+tcp", "disabled"),
            (1, "stratum+ssl", "enabled"), (True, "stratum+ssl", "enabled"),
            (2, "stratum+ssl", "enabled_with_verification"),
        ):
            with self.subTest(flag=flag):
                device = self.axeos_primary({**AXE, "stratumURL": "Mining.Example", "stratumTLS": flag})
                self.assertEqual(device.pool.target, (scheme, "mining.example", 9876))
                self.assertEqual(device.metadata["primary_pool_tls_mode"], mode)
                self.assertFalse(device.pool.live)

    def test_axeos_missing_malformed_and_unsupported_pool_fields(self):
        for field, reason in (("stratumTLS", "TLS flag is missing"),
                              ("stratumPort", "port"), ("stratumURL", "destination"),
                              ("stratumUser", "username")):
            with self.subTest(missing=field):
                device = self.axeos_primary({k: v for k, v in AXE.items() if k != field})
                self.assertIsNone(device.pool)
                self.assertIn(reason, device.configuration_reason)
        for flag in (None, "0", 0.0, [], {}, -1, 3):
            with self.subTest(flag=flag):
                device = self.axeos_primary({**AXE, "stratumTLS": flag})
                self.assertIsNone(device.pool)
                self.assertIn("TLS flag", device.configuration_reason)
        for port in (None, True, "9876", 0, 65536):
            with self.subTest(port=port):
                device = self.axeos_primary({**AXE, "stratumPort": port})
                self.assertIsNone(device.pool)
                self.assertIn("port", device.configuration_reason)

    def test_axeos_rejects_urls_and_invalid_bare_hosts(self):
        for host in ("stratum+tcp://mining.example", "mining.example:9876",
                     "mining.example/pool", "secret@mining.example", "mining.example?query",
                     " mining.example", "mining..example", "mining-.example", "192.168.1.999"):
            with self.subTest(host=host):
                device = self.axeos_primary({**AXE, "stratumURL": host})
                self.assertIsNone(device.pool)
                self.assertIn("destination", device.configuration_reason)

    def test_axeos_fallback_flag_does_not_replace_or_activate_primary_configuration(self):
        primary = {**AXE, "isUsingFallbackStratum": 1, "fallbackStratumURL": "other.example",
                   "fallbackStratumPort": 9877, "fallbackStratumTLS": 2,
                   "fallbackStratumUser": f"{QI}.fallback"}
        device = self.axeos_primary(primary)
        self.assertEqual(device.pool.target, ("stratum+tcp", "mining.example", 9876))
        self.assertEqual((device.pool.worker, device.pool.address), ("rig", QUAI))
        self.assertFalse(device.pool.live)
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        row = self.persist("axeos", device)
        self.assertEqual(row["stratum_agreement"], "configured_identity_matches")
        self.assertEqual(row["verification"], "unavailable")
        del primary["stratumURL"]
        self.assertIsNone(self.axeos_primary(primary).pool)

    def test_axeos_worker_mismatch_and_stale_stratum_cannot_agree(self):
        record_inventory(self.inventory, [worker("rig", algorithm="sha256")], now=NOW)
        for username, expected in ((f"{QI}.rig", "mismatch"),
                                   (f"{QUAI}.another", "unavailable"),
                                   (f"{QUAI}.rig.extra", "unavailable")):
            with self.subTest(username=username):
                device = self.axeos_primary({**AXE, "stratumUser": username})
                self.assertEqual(self.persist("axeos", device)["stratum_agreement"], expected)
        fresh_device = self.axeos_primary(AXE, now=NOW+181)
        row = self.persist("axeos", fresh_device, now=NOW+181)
        self.assertEqual(row["stratum_agreement"], "unavailable")
        self.assertIn("stale", row["reason"])
