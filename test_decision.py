import unittest
from decision import DecisionEngine


class DecisionTests(unittest.TestCase):
    def test_sustained_advantage(self):
        engine = DecisionEngine()
        results = [
            engine.evaluate("QUAI", "QI", 12, t)
            for t in range(0, 901, 60)
        ]
        self.assertTrue(all(r.action == "HOLD" for r in results[:-1]))
        self.assertEqual(results[-1].action, "RECOMMEND")

    def test_low_advantage(self):
        engine = DecisionEngine()
        for t in range(0, 1200, 60):
            result = engine.evaluate("QUAI", "QI", 4, t)
            self.assertEqual(result.action, "HOLD")

    def test_missing_data_resets(self):
        engine = DecisionEngine()
        engine.evaluate("QUAI", "QI", 12, 0)
        engine.evaluate("QUAI", None, None, 60)
        result = engine.evaluate("QUAI", "QI", 12, 120)
        self.assertEqual(result.consecutive, 1)

    def test_cooldown(self):
        engine = DecisionEngine()
        engine.confirm_switch("QI", 0)
        result = engine.evaluate("QI", "QUAI", 15, 60)
        self.assertEqual(result.reason, "Switch cooldown active")

    def test_no_repeated_timestamp(self):
        engine = DecisionEngine()
        engine.evaluate("QUAI", "QI", 12, 100)
        result = engine.evaluate("QUAI", "QI", 12, 100)
        self.assertEqual(result.action, "HOLD")
        self.assertEqual(result.consecutive, 0)

    def test_invalid_advantage(self):
        engine = DecisionEngine()
        for value in ("nan", "-5", "infinity", "bad"):
            result = engine.evaluate("QUAI", "QI", value, 100)
            self.assertEqual(result.action, "HOLD")

    def test_long_poll_gap_resets(self):
        engine = DecisionEngine()
        engine.evaluate("QUAI", "QI", 12, 0)
        result = engine.evaluate("QUAI", "QI", 12, 300)
        self.assertEqual(result.consecutive, 1)


if __name__ == "__main__":
    unittest.main()
