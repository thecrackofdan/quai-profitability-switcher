import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from persistent import evaluate


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.sqlite3"
        self.base_time = 2000000000

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self, height, t):
        return {
            "timestamp": datetime.fromtimestamp(
                t, timezone.utc
            ).isoformat(),
            "block_height": height,
            "mining": {
                "blockNumber": hex(height),
                "workshareReward": hex(6 * 10**18),
                "qiWorkshareReward": hex(100),
            },
        }

    def run_eval(self, step, qp="0.05", ip="6"):
        t = self.base_time + step * 60
        return evaluate(
            self.db, self.snapshot(1000 + step, t),
            qp, ip, "QUAI", now=t
        )

    def test_state_survives_repeated_evaluations(self):
        first = self.run_eval(0)
        second = self.run_eval(1)
        self.assertEqual(first[0], "HOLD")
        self.assertEqual(first[4], 1)
        self.assertEqual(second[4], 2)

    def test_recommend_after_fifteen_minutes(self):
        results = [self.run_eval(i) for i in range(16)]
        self.assertTrue(all(r[0] == "HOLD" for r in results[:-1]))
        self.assertEqual(results[-1][0], "RECOMMEND")

    def test_price_change_resets_candidate(self):
        self.run_eval(0)
        result = self.run_eval(1, ip="7")
        self.assertEqual(result[4], 1)

    def test_duplicate_height_rejected(self):
        self.run_eval(0)
        result = evaluate(
            self.db, self.snapshot(1000, self.base_time + 60),
            "0.05", "6", "QUAI",
            now=self.base_time + 60
        )
        self.assertEqual(result[0], "HOLD")
        self.assertIn("No new block", result[1])

    def test_polling_gap_resets_candidate(self):
        self.run_eval(0)
        result = self.run_eval(5)
        self.assertEqual(result[4], 1)

    def test_stale_snapshot_resets_candidate(self):
        self.run_eval(0)
        result = evaluate(
            self.db, self.snapshot(1001, self.base_time),
            "0.05", "6", "QUAI",
            now=self.base_time + 300
        )
        self.assertEqual(result[0], "HOLD")
        self.assertIn("Stale", result[1])


if __name__ == "__main__":
    unittest.main()
