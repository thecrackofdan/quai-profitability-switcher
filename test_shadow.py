import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from persistent import evaluate
import test_persistent


class ShadowRegressionTests(unittest.TestCase):
    def setUp(self):
        fixture = test_persistent.PersistenceTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.db = fixture.db
        self.snapshot = fixture.snapshot
        self.t = fixture.base_time

    def evaluate(self, index, price="6", snapshot=None):
        now = self.t + index * 60
        return evaluate(self.db, snapshot or self.snapshot(1000 + index, now),
                        "0.05", price, "QUAI", now=now)

    def test_invalid_prices_break_streak(self):
        for value in (None, "bad", "NaN", "sNaN", "Infinity", "0", "-1", "1e99999999"):
            with self.subTest(value=value):
                self.assertEqual(self.evaluate(0)[4], 1)
                self.assertEqual(self.evaluate(1, value)[0], "HOLD")
                self.assertEqual(self.evaluate(2)[4], 1)
            self.t += 180
            self.db = self.db.with_suffix(self.db.suffix + "x")

    def test_one_missed_default_poll_breaks_streak(self):
        self.evaluate(0)
        self.assertEqual(self.evaluate(2)[4], 1)

    def test_later_height_with_replayed_timestamp_holds(self):
        self.evaluate(0)
        result = self.evaluate(1, snapshot=self.snapshot(1001, self.t))
        self.assertEqual(result[0], "HOLD")
        self.assertIn("timestamp", result[1])

    def test_rejected_clock_rollback_does_not_consume_height(self):
        self.evaluate(0)
        result = evaluate(self.db, self.snapshot(1001, self.t - 1),
                          "0.05", "6", "QUAI", now=self.t - 1)
        self.assertEqual(result[0], "HOLD")
        self.assertEqual(self.evaluate(1)[4], 1)

    def test_invalid_rewards_and_snapshot_timestamps_hold(self):
        for index, changes in enumerate((
            {"timestamp": "2033-01-01"},
            {"timestamp": "2999-01-01T00:00:00+00:00"},
            {"mining": {"blockNumber": "0x1"}},
            {"mining": {"blockNumber": hex(1003), "workshareReward": "0x0",
                        "qiWorkshareReward": "0x64"}},
        )):
            with self.subTest(changes=changes):
                snap = self.snapshot(1000 + index, self.t + index * 60)
                result = self.evaluate(index, snapshot={**snap, **changes})
                self.assertEqual(result[0], "HOLD")
                self.assertIsNone(result[2])
                self.assertEqual(result[4], 0)

    def test_policy_change_resets_qualifying_history(self):
        self.evaluate(0)
        now = self.t + 60
        result = evaluate(self.db, self.snapshot(1001, now), "0.05", "6", "QUAI",
                          now=now, policy={"threshold": "10"})
        self.assertEqual(result[4], 1)

    def test_tie_has_no_preferred_asset(self):
        self.assertIsNone(self.evaluate(0, "3")[2])

    def run_child(self, code, *args):
        return subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.db), *map(str, args)],
            cwd=Path(__file__).resolve().parent, capture_output=True, text=True, check=True,
        )

    def child_evaluate(self, index, current="QUAI"):
        now = self.t + index * 60
        result = self.run_child("""
import json, sys
from persistent import evaluate
print(json.dumps(evaluate(sys.argv[1], json.loads(sys.argv[2]), '0.05', '6',
                          sys.argv[4], now=float(sys.argv[3])), default=str))
""", json.dumps(self.snapshot(1000 + index, now)), now, current)
        return json.loads(result.stdout)

    def test_streak_survives_actual_process_restarts(self):
        for i in range(15):
            self.evaluate(i)
        self.assertEqual(self.child_evaluate(15)[0], "RECOMMEND")
        self.assertEqual(self.child_evaluate(16)[4], 17)

    def test_recorded_switch_cooldown_survives_process_restart(self):
        self.run_child("""
import sys
from persistent import record_switch
record_switch(sys.argv[1], 'QUAI', now=float(sys.argv[2]))
""", self.t)
        for i in range(1, 30):
            self.assertEqual(self.evaluate(i)[1], "Switch cooldown active")
        self.assertEqual(self.child_evaluate(30)[0], "RECOMMEND")

    def test_failed_collection_is_persisted(self):
        from shadow import poll

        self.evaluate(0)
        with patch("shadow.collect_snapshot", side_effect=TimeoutError("test timeout")):
            event = poll(self.db, "0.05", "6", "QUAI",
                         {"max_poll_gap": 90}, 180, None,
                         clock=lambda: self.t + 60)
        self.assertEqual(event["action"], "HOLD")
        self.assertTrue(event["provisional"])
        self.assertIn("Collection failed", event["reason"])
        self.assertEqual(self.child_evaluate(2)[4], 1)
        with sqlite3.connect(self.db, autocommit=True) as conn:
            self.addCleanup(conn.close)
            row = conn.execute(
                "SELECT action, reason FROM observations ORDER BY rowid LIMIT 1 OFFSET 1"
            ).fetchone()
        self.assertEqual(row, ("HOLD", event["reason"]))

    def test_recent_capture_with_stale_chain_head_holds(self):
        snapshot = self.snapshot(1000, self.t)
        snapshot["head_timestamp"] = int(self.t - 181)
        result = self.evaluate(0, snapshot=snapshot)
        self.assertIn("chain head", result[1])
        self.assertEqual(result[4], 0)

    def test_invalid_persisted_timestamp_fails_closed(self):
        from contextlib import closing
        from shadow import poll

        self.evaluate(0)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            saved = json.loads(conn.execute("SELECT payload FROM controller_state").fetchone()[0])
            saved["engine"]["last_switch"] = 10**500
            conn.execute("UPDATE controller_state SET payload=?", (json.dumps(saved),))
        with patch("shadow.collect_snapshot", side_effect=TimeoutError("test timeout")):
            event = poll(self.db, "0.05", "6", "QUAI", {}, 180, None,
                         clock=lambda: self.t + 60)
        self.assertEqual(event["action"], "HOLD")
        self.assertFalse(event["persisted"])
        self.assertIn("Persistence unavailable", event["reason"])

    def test_failed_transaction_rolls_back_state(self):
        from contextlib import closing
        self.evaluate(0)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_observation BEFORE INSERT ON observations
                BEGIN SELECT RAISE(ABORT, 'test failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.evaluate(1)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TRIGGER fail_observation")
        self.assertEqual(self.evaluate(1)[4], 2)

    def test_legacy_state_keeps_history_and_cooldown(self):
        from contextlib import closing
        self.evaluate(0)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            saved = json.loads(conn.execute("SELECT payload FROM controller_state").fetchone()[0])
            conn.execute("ALTER TABLE observations DROP COLUMN provisional")
            del saved["policy_key"]
            del saved["last_snapshot_timestamp"]
            saved["engine"]["last_switch"] = self.t
            conn.execute("UPDATE controller_state SET payload=?", (json.dumps(saved),))
        result = self.child_evaluate(1)
        self.assertEqual(result[1], "Switch cooldown active")
        self.assertEqual(result[4], 1)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute("SELECT provisional FROM observations ORDER BY rowid").fetchall(),
                [(None,), (1,)],
            )


class SchedulerTests(unittest.TestCase):
    def test_overrun_skips_slots_and_resets_streak(self):
        from shadow import run_periodic

        ticks = iter((0, 121, 181))
        sleep = Mock()
        poll = Mock(return_value={"persisted": True})
        poll.side_effect = [{"persisted": True}, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            run_periodic(poll, 60, monotonic=lambda: next(ticks), sleep=sleep, emit=lambda _: None)
        sleep.assert_called_once_with(59)
        self.assertEqual(poll.call_args_list, [call(False), call(True)])

    def test_storage_failure_requests_reset(self):
        from shadow import run_periodic

        poll = Mock(side_effect=[{"persisted": False}, KeyboardInterrupt])
        with self.assertRaises(KeyboardInterrupt):
            run_periodic(poll, 60, monotonic=lambda: 0, sleep=lambda _: None, emit=lambda _: None)
        self.assertEqual(poll.call_args_list, [call(False), call(True)])


class CliTests(unittest.TestCase):
    def test_invalid_threshold_is_a_configuration_error(self):
        result = subprocess.run(
            [sys.executable, "-B", "shadow.py", "--current", "QUAI", "--threshold", "nope"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Threshold must be finite", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
