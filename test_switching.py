import tempfile
import unittest
from pathlib import Path

from switching import (Approval, Controller, Device, HardwareState, Mode,
                       Recommendation, Session)

QUAI = "0x0001" + "11" * 18
QI = "0x0081" + "22" * 18
NOW = 1_800_000_000


class Rig:
    def __init__(self):
        self.now = NOW
        self.username = QUAI + ".rig"
        self.active = self.username
        self.connected = NOW - 10
        self.counts = {self.username: 10}
        self.writes = []
        self.share = True
        self.firmware = "fixture"
        self.fail = None
        self.duplicate = False
        self.identity = "id"
        self.algorithm = "sha256"
        self.endpoint = ("stratum+tcp", "node", 3333)

    def read(self, deadline):
        if self.fail == "auth":
            raise PermissionError("secret")
        if self.fail == "offline" and self.writes:
            raise OSError("secret")
        return HardwareState(self.identity, self.firmware, self.algorithm, self.endpoint,
                             self.username, self.active)

    def replace(self, before, after, deadline):
        assert self.read(deadline) == before
        self.writes.append(after.username)
        self.username = self.active = after.username
        self.now += 1
        self.connected = self.now
        if self.share or len(self.writes) > 1:
            self.counts[self.username] = self.counts.get(self.username, 0) + 1
        if self.fail == "interrupted" and len(self.writes) == 1:
            raise OSError("secret")
        if self.fail == "crash":
            raise KeyboardInterrupt

    def sessions(self, deadline):
        address, worker = self.active.split(".")
        row = Session(self.algorithm, worker, address, self.connected, self.connected,
                      self.counts.get(self.active, 0))
        if self.duplicate:
            return [row, row]
        return [row] + [
            Session(self.algorithm, name, address, NOW - 10, NOW - 10, accepted, False)
            for username, accepted in self.counts.items() if username != self.active
            for address, name in [username.split(".")]
        ]


class SwitchingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "switch.sqlite3"
        self.rig = Rig()
        self.device = Device("unit", "id", "fixture", "sha256",
                             ("stratum+tcp", "node", 3333), "rig", 0, QUAI, QI, 20)
        self.recommendation = Recommendation("unit", "sha256", "QUAI", "QI", NOW)
        self.controller = self.make_controller()

    def make_controller(self, enabled=True):
        return Controller(self.db, self.rig, self.rig.sessions,
                          lambda: self.recommendation, experimental=enabled,
                          simulation=True, timeout=3, clock=lambda: self.rig.now,
                          monotonic=lambda: self.rig.now, sleep=self.advance)

    def advance(self, duration):
        self.rig.now += duration

    def apply(self):
        preview = self.controller.run(self.device, Mode.DRY_RUN)
        return self.controller.run(self.device, Mode.APPLY,
                                   Approval("unit", preview.plan.token))

    def test_both_directions_and_persisted_cooldown(self):
        self.assertEqual(self.apply().status, "complete")
        self.controller = self.make_controller()
        self.recommendation = Recommendation("unit", "sha256", "QI", "QUAI", self.rig.now)
        self.assertEqual(self.controller.run(self.device, Mode.DRY_RUN).status, "cooldown")
        self.advance(20)
        self.recommendation = Recommendation("unit", "sha256", "QI", "QUAI", self.rig.now)
        self.assertEqual(self.apply().status, "complete")
        self.assertEqual(self.rig.writes, [QI + ".rig", QUAI + ".rig"])

    def test_disabled_shadow_dry_run_and_missing_approval_never_write(self):
        self.assertEqual(self.make_controller(False).run(self.device).status, "disabled")
        self.assertEqual(self.controller.run(self.device).status, "shadow")
        self.assertEqual(self.controller.run(self.device, Mode.DRY_RUN).plan.after.username, QI + ".rig")
        self.assertEqual(self.controller.run(self.device, Mode.APPLY).status, "approval_required")
        self.assertEqual(self.rig.writes, [])

    def test_timeout_rolls_back_and_consumes_recommendation(self):
        self.rig.share = False
        self.assertEqual(self.apply().status, "rolled_back")
        self.assertEqual(self.rig.writes, [QI + ".rig", QUAI + ".rig"])
        self.assertEqual(self.controller.run(self.device, Mode.DRY_RUN).status, "duplicate")

    def test_interrupted_write_verified_by_reads(self):
        self.rig.fail = "interrupted"
        self.assertEqual(self.apply().status, "complete")
        self.assertEqual(len(self.rig.writes), 1)

    def test_restart_reconciles_without_replaying_write(self):
        self.rig.fail = "crash"
        with self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.controller = self.make_controller()
        self.assertEqual(self.controller.recover(self.device).status, "complete")
        self.assertEqual(len(self.rig.writes), 1)

    def test_disconnected_after_write_latches_incident(self):
        self.rig.fail = "offline"
        self.assertEqual(self.apply().status, "needs_review")
        self.assertEqual(self.make_controller().run(self.device).status, "needs_review")
        self.assertEqual(len(self.rig.writes), 1)

    def test_already_on_target_is_unchanged(self):
        self.rig.username = self.rig.active = QI + ".rig"
        self.rig.counts[self.rig.username] = 2
        self.assertEqual(self.controller.run(self.device).status, "unchanged")

    def test_invalid_addresses_algorithms_and_firmware(self):
        from dataclasses import replace
        for device, status in (
            (replace(self.device, qi=QUAI), "preflight_failed"),
            (replace(self.device, quai="0x10"), "preflight_failed"),
            (replace(self.device, algorithm="scrypt"), "no_fresh_recommendation"),
            (replace(self.device, firmware="unknown"), "conflicting_evidence"),
        ):
            with self.subTest(status=status):
                self.assertEqual(self.controller.run(device).status, status)
        self.assertEqual(self.rig.writes, [])

    def test_denied_duplicate_and_stale_evidence(self):
        self.rig.fail = "auth"
        self.assertEqual(self.controller.run(self.device).status, "management_denied")
        self.rig.fail = None
        self.rig.duplicate = True
        self.assertEqual(self.controller.run(self.device).status, "conflicting_evidence")
        self.rig.duplicate = False
        self.rig.connected -= 200
        self.assertEqual(self.controller.run(self.device).status, "conflicting_evidence")

    def test_same_device_lock_and_duplicate_device_alias(self):
        from dataclasses import replace
        with self.controller.lock(self.device):
            self.assertEqual(self.make_controller().run(self.device).status, "busy")
        self.assertEqual(self.controller.run(self.device).status, "shadow")
        self.assertEqual(self.make_controller().run(replace(self.device, name="alias")).status,
                         "conflicting_evidence")

    def test_live_apply_disabled_even_with_simulator_adapter(self):
        controller = Controller(self.db, self.rig, self.rig.sessions,
                                lambda: self.recommendation, experimental=True)
        self.assertEqual(controller.run(self.device, Mode.APPLY).status, "apply_disabled")
        self.assertEqual(self.rig.writes, [])


    def test_retained_target_counter_cannot_confirm_reconnection(self):
        self.rig.counts[QI + ".rig"] = 400
        self.rig.share = False
        self.assertEqual(self.apply().status, "rolled_back")

    def test_parallel_distinct_devices_have_independent_state_and_addresses(self):
        from concurrent.futures import ThreadPoolExecutor
        from dataclasses import replace
        from threading import Barrier

        barrier = Barrier(2)
        jobs = []
        for index, (algorithm, port) in enumerate((("scrypt", 3334), ("kawpow", 3335)), 1):
            rig = Rig()
            rig.algorithm, rig.endpoint, rig.identity = algorithm, ("stratum+tcp", "node", port), f"id{index}"
            device = replace(self.device, name=f"unit{index}", hardware_id=rig.identity,
                             algorithm=algorithm, endpoint=rig.endpoint, worker=f"rig{index}",
                             qi=QI[:-1] + str(index))
            rig.username = rig.active = f"{QUAI}.{device.worker}"
            rig.counts = {rig.username: 5}
            rec = Recommendation(device.name, algorithm, "QUAI", "QI", NOW)
            controller = Controller(self.db, rig, rig.sessions, lambda rec=rec: rec,
                                    experimental=True, simulation=True, timeout=3,
                                    clock=lambda rig=rig: rig.now, monotonic=lambda rig=rig: rig.now)
            jobs.append((controller, rig, device))

        def run(job):
            controller, rig, device = job
            plan = controller.run(device, Mode.DRY_RUN).plan
            barrier.wait(timeout=5)
            result = controller.run(device, Mode.APPLY, Approval(device.name, plan.token))
            return result.status, rig.writes

        with ThreadPoolExecutor(2) as executor:
            self.assertEqual(list(executor.map(run, jobs)),
                             [("complete", [job[2].qi + "." + job[2].worker]) for job in jobs])


class WireTests(unittest.TestCase):
    def test_axeos_exact_version_and_username_only_payload(self):
        from switch_preflight import AxeOSControl
        from switching import Unsupported

        payload = dict(version="v2.4.2", boardVersion="401", ASICModel="BM1366",
                       asicCount=1, uptimeSeconds=100, runningPartition="factory",
                       macAddr="02:11:22:33:44:55", stratumURL="node", stratumPort=3333,
                       stratumUser=QUAI + ".rig")
        requests = []

        def transport(method, path, body, deadline):
            requests.append((method, path, body))
            if method == "GET":
                return payload.copy()
            if method == "PATCH":
                payload.update(body)

        from dataclasses import replace
        adapter = AxeOSControl(transport, simulated=True)
        before = adapter.read(100)
        self.assertIsNone(before.active_username)
        adapter.replace(before, replace(before, username=QI + ".rig"), 100)
        self.assertEqual(requests[-3:], [
            ("PATCH", "/api/system", {"stratumUser": QI + ".rig"}),
            ("GET", "/api/system/info", None),
            ("POST", "/api/system/restart", None),
        ])
        payload["version"] += "-dirty"
        with self.assertRaises(Unsupported):
            adapter.read(100)

    def test_http_worker_feed_uses_go_schema(self):
        import json
        from io import BytesIO
        from datetime import datetime, timezone
        from unittest.mock import patch
        from switch_preflight import worker_feed
        from switching import Contradiction

        stamp = datetime.now(timezone.utc).isoformat()
        payload = [dict(algorithm="scrypt", workerName="rig", address=QI,
                        connectedAt=stamp, lastShareAt=stamp, hashrate=0, isConnected=True,
                        sharesValid=3, sharesInvalid=4, sharesStale=5)]

        class SimulatedServer:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def sendall(self, request):
                if not request.startswith(b"GET /api/pool/workers HTTP/1.1\r\n"):
                    raise AssertionError(request)

        class ResponseSocket:
            def __init__(self, sock, deadline):
                pass

            def makefile(self, *args, **kwargs):
                body = json.dumps(payload).encode()
                return BytesIO(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + body)

        with patch("switch_preflight.connect", return_value=SimulatedServer()), patch(
                "switch_preflight.ResponseSocket", ResponseSocket):
            rows = worker_feed(3336)(100)
            self.assertEqual((rows[0].algorithm, rows[0].address, rows[0].accepted),
                             ("scrypt", QI, 3))
            payload.append(payload[0])
            with self.assertRaises(Contradiction):
                worker_feed(3336)(100)

    def test_policy_reader_rejects_new_hold_and_manual_switch_report(self):
        from persistent import evaluate, record_switch
        from profitability import MarketPrices
        from switch_preflight import recommendation_reader
        from test_profitability import snapshot

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "policy.sqlite3"
            read = recommendation_reader(db, "unit", clock=lambda: NOW + 1)
            market = MarketPrices("0.05", "6", "USD", NOW, "test")
            policy = {"min_polls": 1, "sustain_seconds": 0, "threshold": "0"}
            decision = evaluate(db, snapshot(NOW), None, None, "QUAI", NOW, policy=policy,
                                market=market, algorithm="sha256", device="unit")
            self.assertEqual(decision[0], "RECOMMEND")
            self.assertEqual(read().target, "QI")
            record_switch(db, "QI", now=NOW + 1, device="unit")
            self.assertIsNone(read())
            evaluate(db, None, None, None, "QI", NOW + 2, policy=policy,
                     market=market, algorithm="sha256", device="unit", input_error="offline")
            self.assertIsNone(read())

    def test_unrelated_private_database_is_not_used_as_a_switch_journal(self):
        import os
        import sqlite3
        from contextlib import closing

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE production (id INTEGER)")
            os.chmod(path, 0o600)
            original = path.read_bytes()
            controller = Controller(path, None, None, None, experimental=True)
            device = Device("unit", "id", "fixture", "scrypt", ("stratum+tcp", "node", 3334),
                            "rig", 0, QUAI, QI)
            self.assertEqual(controller.run(device).status, "preflight_failed")
            self.assertEqual(path.read_bytes(), original)
