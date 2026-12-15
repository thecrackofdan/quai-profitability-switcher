import tempfile
import unittest
from pathlib import Path

from hardware_adapters import ADAPTERS, AuthenticationRequired
from miner_discovery import discover, list_devices, targets

AXE = {
    "ASICModel": "BM1370", "boardVersion": "601", "version": "v2.7.0",
    "axeOSVersion": "v2.7.0", "macAddr": "12:34:56:78:9a:bc",
    "stratumPass": "must-not-persist",
}
AVALON = (b"STATUS=S,Code=22|VERSION,PROD=Avalon Q,MODEL=Q,"
          b"LVERSION=25052801_14a19a2,DNA=020100009eb2cff1|")


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "discovery.sqlite3"

    def scan(self, *ips, key="axeos", probe=None):
        adapter = ADAPTERS[key]
        if key == "avalon":
            read = probe or (lambda *_: AVALON)
        else:
            read = probe or (lambda *_: AXE)
        return discover(self.db, list(ips), [adapter], http_probe=read, avalon_probe=read)

    def test_targets_are_explicit_bounded_and_private_for_ranges(self):
        self.assertEqual(targets(["192.168.4.0/30"], ["192.168.4.2"]),
                         ["192.168.4.1", "192.168.4.2"])
        for ranges, ips in (([], []), (["192.168.4.0/24"], []),
                            (["8.8.8.0/30"], []), ([], ["localhost"])):
            with self.subTest(ranges=ranges, ips=ips), self.assertRaises(ValueError):
                targets(ranges, ips)

    def test_axeos_identity_moves_and_no_raw_identifier_or_password_is_stored(self):
        first = self.scan("192.168.4.1")[0]
        second = self.scan("192.168.4.2")[0]
        self.assertEqual(first["device_id"], second["device_id"])
        rows = list_devices(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["address"], "192.168.4.2")
        self.assertEqual(rows[0]["algorithm"], "sha256")
        self.assertNotIn(b"12:34:56", self.db.read_bytes())
        self.assertNotIn(b"must-not-persist", self.db.read_bytes())

    def test_duplicate_stable_ids_are_ambiguous(self):
        rows = self.scan("192.168.4.1", "192.168.4.2")
        self.assertEqual([row["status"] for row in rows], ["ambiguous", "ambiguous"])
        self.assertEqual(list_devices(self.db), [])

    def test_avalon_direct_identification(self):
        found = self.scan("192.168.4.1", key="avalon")[0]
        self.assertEqual(found["manufacturer"], "Canaan")
        self.assertEqual(found["model"], "Avalon Q")
        self.assertEqual(found["firmware"], "25052801_14a19a2")
        self.assertEqual(found["verification"], "unavailable")

    def test_unknown_auth_and_unreachable(self):
        def auth(*_):
            raise AuthenticationRequired

        def fail(*_):
            raise TimeoutError

        for probe, expected in ((lambda *_: {}, "unknown"), (auth, "authentication_required"),
                                (fail, "unreachable")):
            self.assertEqual(self.scan("192.168.4.1", probe=probe)[0]["status"], expected)

    def test_older_identity_at_reused_ip_is_not_current(self):
        first = self.scan("192.168.4.1")[0]
        new_device = {**AXE, "macAddr": "12:34:56:78:9a:bd"}
        self.scan("192.168.4.1", probe=lambda *_: new_device)
        previous = next(row for row in list_devices(self.db) if row["device_id"] == first["device_id"])
        self.assertEqual(previous["latest_status"], "superseded")

    def test_dg1_verified_only_with_fresh_device_and_selected_node(self):
        from unittest.mock import patch

        from inventory import record_inventory
        from test_inventory import NOW, QUAI, worker
        from test_dg1 import response

        stratum_db = self.db.with_name("stratum.sqlite3")
        record_inventory(stratum_db, [worker()], now=NOW)
        profile = {"inventory_db": stratum_db, "name": "remote-node",
                   "stratum_host": "mining.example", "algorithm_ports": {"scrypt": 7777}}
        payload = response(url="stratum+tcp://mining.example:7777")
        payload["INFO"]["dev_sn"] = "ABC98765XYZ"
        with patch("hardware_adapters.time.time", return_value=NOW):
            rows = discover(self.db, ["192.168.4.2"], [ADAPTERS["dg1"]],
                            profile=profile, http_probe=lambda *_: payload)
        self.assertEqual(rows[0]["verification"], "verified")
        self.assertNotIn(QUAI.encode(), self.db.read_bytes())
        self.assertNotIn(b"ABC98765XYZ", self.db.read_bytes())
        with patch("hardware_adapters.time.time", return_value=NOW + 181):
            rows = discover(self.db, ["192.168.4.2"], [ADAPTERS["dg1"]],
                            profile=profile, http_probe=lambda *_: payload)
        self.assertEqual(rows[0]["status"], "identified")
        self.assertEqual(rows[0]["verification"], "unavailable")
        self.assertEqual(rows[0]["node"], "remote-node")

    def test_unknown_dg1_firmware_identifies_without_verifying(self):
        from test_dg1 import response
        payload = response()
        payload["INFO"]["miner_version"] = "DG-Home1_V1.0.9"
        row = self.scan("192.168.4.1", key="dg1", probe=lambda *_: payload)[0]
        self.assertEqual(row["firmware"], "DG-Home1_V1.0.9")
        self.assertEqual(row["verification"], "unavailable")

    def test_profile_selection_keeps_worker_caches_separate(self):
        import json
        from unittest.mock import patch

        from miner_discovery import get_profile, refresh_profile
        from inventory import read_inventory
        from test_inventory import NOW, worker

        node_config = self.db.with_name("nodes.json")
        profiles = {}
        for name in ("east", "west"):
            profiles[name] = {"workers_url": f"https://{name}.example/api/pool/workers",
                              "inventory_db": f"{name}.sqlite3", "stratum_host": f"{name}.example",
                              "algorithm_ports": {"scrypt": 7777, "sha256": 8888}}
        node_config.write_text(json.dumps(profiles))
        east, west = (get_profile(node_config, name) for name in ("east", "west"))
        with patch("miner_discovery.fetch", return_value=[worker()]) as fetch:
            refresh_profile(east, clock=lambda: NOW)
        fetch.assert_called_once_with("https://east.example/api/pool/workers")
        self.assertEqual(read_inventory(east["inventory_db"], now=NOW)["status"], "ok")
        self.assertEqual(read_inventory(west["inventory_db"], now=NOW)["status"], "uninitialized")

    def test_manual_gpu_registration_does_not_call_network(self):
        import subprocess
        import sys

        proc = subprocess.run(
            [sys.executable, "-B", "-m", "miner_discovery", "--db", str(self.db),
             "add", "--ip", "192.0.2.40", "--adapter", "gpu"],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("network_probe_unsupported", proc.stdout)
        row = list_devices(self.db)[0]
        self.assertEqual(row["identity_basis"], "operator_registered")
        self.assertEqual(row["verification"], "unavailable")

    def test_discovery_transport_uses_only_fixed_read_requests(self):
        import io
        from unittest.mock import MagicMock, patch

        from hardware_adapters import AXEOS_INFO, avalon_version, http_json

        response = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
        source = io.BytesIO(response)
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv_into.side_effect = source.readinto
        with patch("hardware_adapters.connect", return_value=sock) as connect, \
             patch("hardware_adapters.time.monotonic", return_value=0):
            self.assertEqual(http_json("192.168.4.1", AXEOS_INFO, 1), {})
            connect.assert_called_once_with("192.168.4.1", 80, 1)
            http_request = sock.sendall.call_args.args[0]
            self.assertTrue(http_request.startswith(b"GET /api/system/info HTTP/1.1\r\n"))
            self.assertNotIn(b"Authorization", http_request)
            with self.assertRaises(ValueError):
                http_json("192.168.4.1", "/api/system/restart", 1)
            self.assertEqual(connect.call_count, 1)
            sock.recv.return_value = AVALON + b"\0"
            self.assertEqual(avalon_version("192.168.4.1", 1), AVALON)
            sock.sendall.assert_called_with(b"version")

    def test_deadline_is_checked_before_each_socket_read(self):
        from unittest.mock import Mock, patch
        from hardware_adapters import DeadlineStream

        sock = Mock()
        with DeadlineStream(sock, 1) as stream, \
             patch("hardware_adapters.time.monotonic", return_value=1):
            with self.assertRaises(TimeoutError):
                stream.readinto(bytearray(16))
        sock.recv_into.assert_not_called()

    def test_same_address_in_another_profile_does_not_supersede_device(self):
        profiles = [
            {"inventory_db": self.db.with_name(f"{name}.sqlite3"), "name": name}
            for name in ("east", "west")
        ]
        for suffix, profile in enumerate(profiles, 1):
            payload = {**AXE, "macAddr": f"12:34:56:78:9a:b{suffix}"}
            discover(self.db, ["192.168.4.1"], [ADAPTERS["axeos"]], profile=profile,
                     http_probe=lambda *_: payload)
        self.assertEqual([row["latest_status"] for row in list_devices(self.db)],
                         ["identified", "identified"])

    def test_duplicate_claim_without_stable_id_blocks_other_device(self):
        from unittest.mock import patch

        from inventory import record_inventory
        from test_dg1 import response
        from test_inventory import NOW, worker

        stratum_db = self.db.with_name("stratum.sqlite3")
        record_inventory(stratum_db, [worker()], now=NOW)
        profile = {"inventory_db": stratum_db, "name": "node",
                   "stratum_host": "mining.example", "algorithm_ports": {"scrypt": 7777}}

        def read(address, *_):
            payload = response(url="stratum+tcp://mining.example:7777")
            if address == "192.168.4.1":
                payload["INFO"]["dev_sn"] = "ABC98765XYZ"
            return payload

        with patch("hardware_adapters.time.time", return_value=NOW):
            rows = discover(self.db, ["192.168.4.1", "192.168.4.2"], [ADAPTERS["dg1"]],
                            profile=profile, http_probe=read)
        self.assertEqual([row["verification"] for row in rows], ["ambiguous", "ambiguous"])

    def test_subnet_suggestions_use_only_local_interface_metadata(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from miner_discovery import suggest_subnets

        interfaces = [
            {"ifname": "eth-test", "addr_info": [{"local": "192.168.8.13", "prefixlen": 24}]},
            {"ifname": "public", "addr_info": [{"local": "203.0.113.5", "prefixlen": 24}]},
        ]
        with patch("miner_discovery.subprocess.run",
                   return_value=SimpleNamespace(stdout=json.dumps(interfaces))) as run:
            result = suggest_subnets()
        self.assertEqual(result, [{"interface": "eth-test", "subnet": "192.168.8.0/24",
                                  "requires_narrower_range": True}])
        run.assert_called_once_with(["ip", "-j", "-4", "address", "show", "up"],
                                    capture_output=True, check=True, timeout=3)
