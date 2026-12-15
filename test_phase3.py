import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gpu_inspection import GPU_QUERY, PROCESS_QUERY, InspectionError, inspect, run_fixed, ssh_command
from hardware_adapters import ADAPTERS, ProbeTransport
from miner_discovery import candidate_hosts, list_devices, persist_discovery
from test_inventory import QUAI

UUID1 = "GPU-12345678-abcd-abcd-abcd-123456789abc"
UUID2 = "GPU-22345678-abcd-abcd-abcd-123456789abc"
GPU_ROWS = (
    f"0, {UUID1}, NVIDIA GeForce RTX 3090, 00000000:01:00.0, 0x220410DE, 0x87AF1043, 620.70.06\n"
    f"1, {UUID2}, NVIDIA GeForce RTX 3090, 00000000:02:00.0, 0x220410DE, 0x87AF1043, 620.70.06\n"
).encode()


class Phase3Tests(unittest.TestCase):
    def test_legacy_axeos_fingerprint(self):
        legacy = {"ASICModel": "BM1370", "boardVersion": "601", "version": "v2.4.2",
                  "macAddr": "12:34:56:78:9a:bc", "asicCount": 1, "uptimeSeconds": 15,
                  "runningPartition": "ota_0", "stratumURL": "pool.example", "stratumPort": 7788}
        transport = ProbeTransport(float("inf"), lambda *_: legacy)
        self.assertEqual(ADAPTERS["axeos"].identify("192.0.2.1", transport).firmware, "v2.4.2")

    def test_canaan_documented_version_variants(self):
        a10 = (b"STATUS=S,Code=22| VERSION,PROD=AvalonMiner 10xx,MODEL=10xx,"
               b"VERSION=19090589_789f8e9t_965ebdct,DNA=0000000000000000|")
        transport = ProbeTransport(float("inf"), avalon_probe=lambda *_: a10)
        device = ADAPTERS["avalon"].identify("192.0.2.1", transport)
        self.assertEqual(device.model, "AvalonMiner 10xx")
        self.assertIsNone(device.stable_identifier)
        json_version = (b'{"STATUS":[{"STATUS":"S","Code":22}],"VERSION":[{"PROD":"Avalon Q",'
                        b'"MODEL":"Q","LVERSION":"25052801_14a19a2","DNA":"020100009eb2cff1"}]}')
        transport = ProbeTransport(float("inf"), avalon_probe=lambda *_: json_version)
        self.assertEqual(ADAPTERS["avalon"].identify("192.0.2.1", transport).model, "Avalon Q")

    def test_candidates_only_use_approved_addresses_and_no_service_by_default(self):
        with patch("miner_discovery.neighbor_addresses",
                   return_value={"192.168.1.2", "192.168.2.43"}), \
             patch("miner_discovery.ssh_service") as service:
            result = candidate_hosts(["192.168.1.1", "192.168.1.2"])
        self.assertEqual([item["address"] for item in result], ["192.168.1.2", "192.168.1.1"])
        service.assert_not_called()

    def test_gpu_hardware_only_and_multi_gpu_persistence(self):
        calls = []

        def command(args):
            calls.append(args)
            return GPU_ROWS

        cards = inspect(command)
        self.assertEqual(calls, [GPU_QUERY])
        self.assertEqual([card.metadata["process_association"] for card in cards],
                         ["not_requested", "not_requested"])
        self.assertEqual(cards[0].metadata["pci_device_id"], "10de:2204")
        self.assertEqual(cards[0].metadata["pci_subsystem_id"], "1043:87af")
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "hardware.sqlite3"
            for address in ("192.168.4.1", "192.168.4.2"):
                persist_discovery(db, [address] * 2,
                                  [("identified", ADAPTERS["gpu"], card) for card in cards],
                                  None, 1000)
            rows = list_devices(db, now=1000)
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["address"] for r in rows}, {"192.168.4.2"})
            self.assertEqual({r["latest_status"] for r in rows}, {"identified"})
            self.assertNotIn(UUID1.encode(), db.read_bytes())

    def test_process_association_and_unsupported_software(self):
        args = (f"/usr/bin/quai-kawpow-miner\0mine\0--pool\0stratum+tcp://pool.example:9876"
                f"\0--user={QUAI}.rig\0--pass\0private-token\0").encode()

        def command(argv):
            if argv == GPU_QUERY:
                return GPU_ROWS
            if argv == PROCESS_QUERY:
                return f"{UUID1}, 123, /usr/bin/quai-kawpow-miner\n{UUID2}, 124, other\n".encode()
            if argv[0] == "readlink":
                return b"/usr/bin/quai-kawpow-miner\n"
            if argv[-1].endswith("/stat"):
                return b"123 (quai) S " + b"0 " * 18 + b"125\n"
            return args

        first, second = inspect(command, processes=True, clock=lambda: 1000)
        self.assertEqual(first.algorithm, "kawpow")
        self.assertEqual(first.pool.target, ("stratum+tcp", "pool.example", 9876))
        self.assertEqual(first.pool.worker, "rig")
        self.assertFalse(first.pool.live)
        self.assertEqual(second.metadata["process_association"], "unsupported_software")
        self.assertIsNone(second.algorithm)
        self.assertNotIn("private-token", repr(first))

    def test_ssh_options_and_host_key_failure(self):
        host = {"address": "192.0.2.1", "port": 22, "user": "operator"}
        command = ssh_command(host, GPU_QUERY)
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("PasswordAuthentication=no", command)
        self.assertIn("ClearAllForwardings=yes", command)
        self.assertIn("UpdateHostKeys=no", command)
        for error, expected in ((b"Host key verification failed.", "ssh_host_key_rejected"),
                                (b"Permission denied (publickey).", "ssh_authentication_failed")):
            with patch("gpu_inspection.capture", return_value=(255, b"", error)):
                with self.assertRaisesRegex(InspectionError, expected):
                    run_fixed(command, deadline=float("inf"), remote=True)

    def test_gpu_agreement_requires_socket_and_fresh_stratum(self):
        from gpu_inspection import SOCKET_QUERY
        from inventory import record_inventory
        from test_inventory import NOW, worker

        def command(argv):
            if argv == GPU_QUERY:
                return GPU_ROWS.splitlines()[0] + b"\n"
            if argv == PROCESS_QUERY:
                return f"{UUID1}, 123, /usr/bin/quai-kawpow-miner\n".encode()
            if argv == SOCKET_QUERY:
                return b'0 0 192.168.50.2:43210 192.168.50.3:9876 users:(("quai",pid=123,fd=4))\n'
            if argv[0] == "readlink":
                return b"/usr/bin/quai-kawpow-miner\n"
            if argv[-1].endswith("/stat"):
                return b"123 (quai) S " + b"0 " * 18 + b"125\n"
            return (f"quai-kawpow-miner\0mine\0--pool\0stratum+tcp://192.168.50.3:9876"
                    f"\0--user={QUAI}.rig\0").encode()

        card = inspect(command, processes=True, clock=lambda: NOW)[0]
        self.assertTrue(card.pool.live)
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "hardware.sqlite3"
            stratum = Path(directory) / "stratum.sqlite3"
            profile = {"inventory_db": stratum, "name": "node", "algorithm_ports": {"kawpow": 9876},
                       "stratum_host": "192.168.50.3"}
            found = [("identified", ADAPTERS["gpu"], card)]
            for expected, prepare, now in (
                ("unavailable", None, NOW),
                ("verified", [worker("rig", algorithm="kawpow")], NOW+1),
                ("ambiguous", [worker("rig", algorithm="kawpow")] * 2, NOW+2),
                ("unavailable", None, NOW+181),
            ):
                if prepare is not None:
                    record_inventory(stratum, prepare, now=now)
                row = persist_discovery(db, ["192.168.50.2"], found, profile, now)[0]
                self.assertEqual(row["verification"], expected)
            self.assertNotIn(QUAI.encode(), db.read_bytes())

    def test_service_file_is_opt_in_and_remains_configured_only(self):
        from gpu_inspection import QKM_CONFIG, inspect_process

        calls = []

        def command(argv):
            calls.append(argv)
            if argv[0] == "readlink":
                return b"/usr/bin/quai-kawpow-miner\n"
            if argv[-1].endswith("/stat"):
                return b"123 (quai) S " + b"0 " * 18 + b"125\n"
            if argv[-1] == QKM_CONFIG:
                return (f'[[pool]]\nurl="192.168.50.3:9876"\nuser="{QUAI}.rig"\n'
                        'pass="secret"\n').encode()
            return f"quai-kawpow-miner\0mine\0--config\0{QKM_CONFIG}\0".encode()

        self.assertEqual(inspect_process(command, "123", lambda: 1000, False),
                         ("configuration_unavailable", None, b"125"))
        self.assertNotIn(QKM_CONFIG, [argv[-1] for argv in calls])
        state, evidence, _ = inspect_process(command, "123", lambda: 1000, True)
        self.assertEqual(state, "associated")
        self.assertFalse(evidence.live)
        self.assertNotIn("secret", repr(evidence))

    def test_dg1_keeps_identification_and_surfaces_verification_gate(self):
        from test_dg1 import response
        from test_inventory import NOW

        payload = response(status="Disabled")
        with patch("hardware_adapters.time.time", return_value=NOW):
            device = ADAPTERS["dg1"].identify(
                "192.0.2.1", ProbeTransport(float("inf"), lambda *_: payload))
        self.assertEqual(device.firmware, "DG-Home1_V1.0.5")
        self.assertEqual(device.configuration_reason, "Unrecognized ASIC pool status")
        payload["INFO"]["miner_version"] = "DG-Home1_V1.0.4"
        with patch("hardware_adapters.time.time", return_value=NOW):
            device = ADAPTERS["dg1"].identify(
                "192.0.2.1", ProbeTransport(float("inf"), lambda *_: payload))
        self.assertEqual(device.firmware, "DG-Home1_V1.0.4")
        self.assertIn("firmware", device.configuration_reason)

    def test_ssh_registration_is_offline_and_bad_remote_commands_are_rejected(self):
        from miner_discovery import register_ssh, registered_ssh

        with tempfile.TemporaryDirectory() as directory, patch("gpu_inspection.capture") as capture:
            db = Path(directory) / "hardware.sqlite3"
            register_ssh(db, "rig", "192.0.2.1", "operator", 2222)
            host = registered_ssh(db, "rig")
            capture.assert_not_called()
            for argv in (("sh", "-c", "true"), ("head", "-c", "32769", "/etc/shadow"),
                         ("readlink", "/proc/1;id/exe")):
                with self.assertRaises(ValueError):
                    ssh_command(host, argv)

    def test_optional_service_candidates_receive_no_ssh_auth_data(self):
        from unittest.mock import MagicMock
        from miner_discovery import ssh_service

        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv.return_value = b"SSH-2.0-device\r\n"
        with patch("miner_discovery.connect", return_value=sock):
            self.assertTrue(ssh_service("192.0.2.1", 1))
        sock.send.assert_not_called()
        sock.sendall.assert_not_called()

    def test_empty_ssh_name_cannot_fall_back_to_local_inspection(self):
        import sys
        from contextlib import redirect_stderr
        from io import StringIO
        from miner_discovery import main

        argv = ["miner_discovery", "inspect-gpu", "--ssh", "", "--processes"]
        with patch.object(sys, "argv", argv), patch("miner_discovery.inspect_gpu") as inspect_gpu, \
             patch("miner_discovery.registered_ssh", side_effect=ValueError("Select a registered host")), \
             redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main()
        inspect_gpu.assert_not_called()

    def test_explicit_ssh_files_restrict_identity_and_trust(self):
        host = {"address": "192.0.2.1", "port": 22, "user": "operator"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "explicit"
            with self.assertRaises(ValueError):
                ssh_command(host, GPU_QUERY, identity_file=path)
            path.touch()
            args = ssh_command(host, GPU_QUERY, identity_file=path, known_hosts=path)
        self.assertIn("IdentitiesOnly=yes", args)
        self.assertIn("GlobalKnownHostsFile=/dev/null", args)

    def test_process_pid_reuse_after_refresh_invalidates_evidence(self):
        expected_stat = iter((b"111", b"111", b"222"))

        def command(argv):
            if argv == GPU_QUERY:
                return GPU_ROWS.splitlines()[0] + b"\n"
            if argv == PROCESS_QUERY:
                return f"{UUID1}, 123, /usr/bin/quai-kawpow-miner\n".encode()
            if argv[0] == "readlink":
                return b"/usr/bin/quai-kawpow-miner\n"
            if argv[-1].endswith("/stat"):
                return b"123 (quai) S " + b"0 " * 18 + next(expected_stat) + b"\n"
            return (f"quai-kawpow-miner\0mine\0--pool\0stratum+tcp://pool.example:9876"
                    f"\0--user={QUAI}.rig\0").encode()

        gpu = inspect(command, processes=True)[0]
        self.assertEqual(gpu.metadata["process_association"], "unavailable")
        self.assertIsNone(gpu.pool)

    def test_inspection_deadline_is_shared(self):
        from gpu_inspection import runner

        with patch("gpu_inspection.time.monotonic", side_effect=(10, 11, 12, 13)), \
             patch("gpu_inspection.run_fixed", return_value=b"") as commands:
            run = runner(timeout=3)
            run(GPU_QUERY)
            run(PROCESS_QUERY)
            with self.assertRaisesRegex(InspectionError, "inspection_timeout"):
                run(PROCESS_QUERY)
        self.assertEqual([call.kwargs["deadline"] for call in commands.call_args_list], [13, 13])

    def test_generic_cgminer_and_incomplete_legacy_web_identity_are_rejected(self):
        from hardware_adapters import UnknownDevice
        generic = b"STATUS=S,Code=22|VERSION,CGMiner=4.11.1,API=3.7|"
        with self.assertRaises(UnknownDevice):
            ADAPTERS["avalon"].identify("192.0.2.1", ProbeTransport(
                float("inf"), avalon_probe=lambda *_: generic))
        web = {"ASICModel": "BM1370", "boardVersion": "601", "version": "v2.4.2"}
        with self.assertRaises(UnknownDevice):
            ADAPTERS["axeos"].identify("192.0.2.1", ProbeTransport(float("inf"), lambda *_: web))

    def test_duplicate_gpu_uuids_are_ambiguous(self):
        cards = inspect(lambda _: GPU_ROWS.replace(UUID2.encode(), UUID1.encode()))
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "hardware.sqlite3"
            rows = persist_discovery(db, ["192.168.50.2"] * 2,
                                     [("identified", ADAPTERS["gpu"], card) for card in cards],
                                     None, 1000)
            self.assertEqual([row["status"] for row in rows], ["ambiguous", "ambiguous"])
            self.assertEqual(list_devices(db), [])
