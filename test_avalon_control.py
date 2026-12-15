import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from avalon_control import AvalonBench, AvalonQSimulator, Credentials, Grant, Slot
from switching import Device, Mode, Recommendation

NOW = 2_000_000_000
QUAI = "0x0011" + "12" * 18
QI = "0x0091" + "34" * 18
URL = "stratum+tcp://pool.test:3333"
DNA = "020100009eb2cff1"
FIRMWARE = "25052801_14a19a2"


class AvalonBenchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "avalon.sqlite3"
        self.slots = (Slot(0, URL, QUAI + ".Rig-01", "pool-secret", 0),
                      Slot(1, "stratum+tcp://backup.test:4444", QUAI + ".Backup", "backup-secret", 1),
                      Slot(2, "", "", "", 2))
        self.credentials = Credentials("bench-user", "web-secret")
        self.miner = AvalonQSimulator(DNA, self.slots, self.credentials, clock=lambda: self.now)
        self.now = NOW
        self.device = Device("bench", DNA, FIRMWARE, "sha256", ("stratum+tcp", "pool.test", 3333),
                             "Rig-01", 0, QUAI, QI, 30)
        self.rec = Recommendation("bench", "sha256", "QUAI", "QI", NOW, "operator_supplied")
        self.bench = self.new_bench()

    def new_bench(self, credentials=None):
        return AvalonBench(self.db, self.miner, 0, credentials or self.credentials, lambda: self.rec,
                           clock=lambda: self.now, monotonic=lambda: self.now, sleep=self.advance, timeout=5)

    def advance(self, seconds):
        self.now += seconds

    def approval(self):
        plan = self.bench.run(self.device, Mode.DRY_RUN).plan
        self.assertIsNotNone(plan)
        return Grant(self.device.name, plan.token, self.now, self.now + 60)

    def test_forward_reverse_and_cooldown_preserve_all_other_fields(self):
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, self.approval()).status, "complete")
        self.assertEqual(self.miner.saved[0], replace(self.slots[0], username=QI + ".Rig-01"))
        self.assertEqual(self.miner.saved[1:], self.slots[1:])
        self.bench = self.new_bench()
        self.rec = replace(self.rec, current="QI", target="QUAI", timestamp=self.now)
        self.assertEqual(self.bench.run(self.device, Mode.DRY_RUN).status, "cooldown")
        self.advance(31)
        self.rec = replace(self.rec, timestamp=self.now)
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, self.approval()).status, "complete")
        self.assertEqual(self.miner.saved, self.slots)
        self.assertEqual(self.miner.events, ["setpool", "activate", "setpool", "activate"])

    def test_unverified_shares_restore_old_configuration(self):
        self.miner.fault = "no_shares"
        grant = self.approval()
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, grant).status, "rolled_back")
        self.assertEqual(self.miner.saved, self.slots)

    def test_malformed_ack_never_activates_or_retries(self):
        self.miner.fault = "malformed_ack"
        grant = self.approval()
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, grant).status, "needs_review")
        self.assertEqual(self.miner.events, ["setpool"])
        self.assertEqual(self.new_bench().run(self.device, Mode.DRY_RUN).status, "needs_review")

    def test_simulated_crash_after_restart_reconciles_read_only(self):
        self.miner.fault = "crash_after_activation"
        with self.assertRaises(KeyboardInterrupt):
            self.bench.run(self.device, Mode.APPLY, self.approval())
        self.advance(1)
        self.assertEqual(self.new_bench().recover(self.device).status, "complete")
        self.assertEqual(self.miner.events, ["setpool", "activate"])

    def test_disabled_and_plan_modes_never_send_a_write(self):
        for mode, status in ((Mode.DISABLED, "disabled"), (Mode.SHADOW, "shadow"), (Mode.DRY_RUN, "dry_run")):
            self.assertEqual(self.bench.run(self.device, mode).status, status)
        self.assertEqual(self.bench.run(self.device, Mode.APPLY).status, "approval_required")
        self.assertEqual(self.miner.events, [])


    def test_preflight_blocks_bad_firmware_credentials_and_slot_snapshots(self):
        self.miner.firmware = "25052801_unsupported"
        self.assertEqual(self.bench.run(self.device, Mode.DRY_RUN).status, "unsupported")
        self.miner.firmware = FIRMWARE
        empty = self.new_bench(Credentials("", ""))
        self.assertEqual(empty.run(self.device, Mode.DRY_RUN).status, "management_denied")
        self.assertEqual(self.bench.run(replace(self.device, qi=QUAI), Mode.DRY_RUN).status, "preflight_failed")
        self.miner.saved = self.miner.saved[:2]
        self.assertEqual(self.bench.run(self.device, Mode.DRY_RUN).status, "conflicting_evidence")
        self.assertEqual(self.miner.events, [])

    def test_activation_and_rollback_failures_latch_the_journal(self):
        for fault, commands in (
            ("write_failure", ["setpool"]),
            ("activation_failure", ["setpool", "activate"]),
            ("restart_timeout", ["setpool", "activate"]),
            ("rollback_failure", ["setpool", "activate", "setpool"]),
            ("ambiguous_rollback", ["setpool", "activate"]),
        ):
            with self.subTest(fault=fault):
                self.db = self.db.with_name(f"{fault}.sqlite")
                self.now = NOW
                self.miner = AvalonQSimulator(DNA, self.slots, self.credentials, clock=lambda: self.now)
                self.bench = self.new_bench()
                self.miner.fault = fault
                self.assertEqual(self.bench.run(self.device, Mode.APPLY, self.approval()).status, "needs_review")
                self.assertEqual(self.miner.events, commands)
                self.assertEqual(self.new_bench().recover(self.device).status, "needs_review")

    def test_share_attribution_and_authorization_window_are_required(self):
        grant = self.approval()
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, replace(grant, closes_at=NOW)).status,
                         "approval_required")
        real = self.miner.sessions
        self.miner.sessions = lambda deadline: [replace(row, device_identity="different") for row in real(deadline)]
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, grant).status, "conflicting_evidence")
        self.miner.sessions = lambda deadline: [replace(row, last_share_at=NOW - 400) for row in real(deadline)]
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, grant).status, "conflicting_evidence")
        self.assertEqual(self.miner.events, [])

    def test_unqualified_wires_and_protocol_price_are_blocked(self):
        from avalon_control import setpool_frame
        from switching import Contradiction, Unsupported

        for value in ("with,comma", "with|pipe", "with\\slash", "", "with\nnewline"):
            with self.subTest(value=value), self.assertRaises(Contradiction):
                setpool_frame(self.credentials, replace(self.slots[0], password=value))
        self.rec = replace(self.rec, price_basis="protocol_implied_price")
        self.assertEqual(self.bench.run(self.device, Mode.DRY_RUN).status, "no_fresh_recommendation")
        with self.assertRaises(Unsupported):
            AvalonBench(self.db, object(), 0, self.credentials, lambda: self.rec)
        self.assertEqual(self.miner.events, [])

    def test_journal_binds_pool_fingerprint_and_omits_credentials(self):
        grant = self.approval()
        self.miner.saved = self.miner.runtime = (self.slots[0],
                                                replace(self.slots[1], password="new-secret"), self.slots[2])
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, grant).status, "approval_required")
        payload = self.db.read_bytes()
        for value in (b"pool-secret", b"backup-secret", b"web-secret", b"new-secret"):
            self.assertNotIn(value, payload)
        self.assertEqual(self.miner.events, [])

    def test_documented_frame_and_expiry_before_activation(self):
        from avalon_control import setpool_frame

        self.assertEqual(setpool_frame(self.credentials, self.slots[0]), (
            f"setpool|bench-user,web-secret,0,{URL},{QUAI}.Rig-01,pool-secret".encode("ascii")
        ))
        grant = replace(self.approval(), closes_at=NOW + 1)
        exchange = self.miner.exchange

        def delayed(frame):
            reply = exchange(frame)
            self.advance(1)
            return reply

        self.miner.exchange = delayed
        self.assertEqual(self.bench.run(self.device, Mode.APPLY, grant).status, "needs_review")
        self.assertEqual(self.miner.events, ["setpool"])
        self.assertEqual(self.miner.runtime, self.slots)

    def test_complete_transaction_does_not_persist_passwords(self):
        import sqlite3
        from contextlib import closing

        self.assertEqual(self.bench.run(self.device, Mode.APPLY, self.approval()).status, "complete")
        with closing(sqlite3.connect(self.db)) as db:
            fingerprints = db.execute("SELECT before_key, after_key, original_username FROM phase5_attempts").fetchone()
        self.assertNotEqual(fingerprints[0], fingerprints[1])
        self.assertEqual(fingerprints[2], QUAI + ".Rig-01")
        for secret in (b"web-secret", b"pool-secret", b"backup-secret"):
            self.assertNotIn(secret, self.db.read_bytes())
