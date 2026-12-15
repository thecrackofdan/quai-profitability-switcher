import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from advisor import Advisor
from profitability import ConversionQuote, MarketPrices, protocol_implied_price
from test_profitability import NOW, snapshot


class Feed:
    height = 10_000_000
    error = False
    age = 0
    quai = 6 * 10**18
    qi = 100
    changed_parent = None

    def __init__(self, clock):
        self.clock = clock

    def snapshot(self, anchor_height=None):
        if self.error:
            raise ValueError("Remote Quai RPC unavailable")
        self.height += 1
        head = "0x" + f"{self.height:064x}"
        parent = self.changed_parent or ("0x" + f"{self.height-1:064x}")
        return snapshot(self.clock() - self.age, self.height, head, parent,
                        quai=self.quai, qi=self.qi)

    def quote(self, packet):
        return ConversionQuote(1000, self.quai * 1000 // self.qi, packet["header"]["hash"],
                               packet["block_height"], packet["head_timestamp"])


class AdvisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "advisor.sqlite3"
        self.now = NOW
        self.feed = Feed(lambda: self.now)
        self.advisor = Advisor(self.db, self.feed, clock=lambda: self.now)

    def poll(self):
        self.advisor.poll()
        report = self.advisor.status()
        self.now += 60
        return report

    def test_history_and_default_valuation(self):
        result = self.poll()
        self.assertEqual(result["decision"]["status"], "INSUFFICIENT DATA")
        self.assertEqual(result["valuation"]["label"], "Profitability not determined")
        self.assertEqual(result["sample"]["conversion"]["quai_per_qi"], "60.000000000000000000")
        self.assertEqual(len(self.poll()["history"]), 2)
        restarted = Advisor(self.db, self.feed, clock=lambda: self.now)
        self.assertEqual(len(restarted.status()["history"]), 2)
        self.assertEqual(restarted.status()["network"]["status"], "waiting")

    def test_rpc_failure_and_stale_head(self):
        self.poll()
        self.feed.error = True
        self.assertEqual(self.poll()["network"]["status"], "unavailable")
        self.feed.error = False
        self.feed.age = 181
        self.assertEqual(self.poll()["network"]["status"], "stale")
        self.assertEqual(len(self.advisor.status()["history"]), 1)

    def test_threshold_duration_and_interrupted_streak(self):
        self.advisor.valuation_source = self
        self.advisor.update_preferences({"payout": "QUAI", "threshold": "100",
                                         "duration": 60, "interval": 60, "notifications": True})
        self.qi_price = "5.99"
        self.assertIn("below threshold", self.poll()["decision"]["reason"])
        self.qi_price = "6"
        self.assertEqual(self.poll()["decision"]["status"], "HOLD")
        result = self.poll()
        self.assertEqual(result["decision"]["status"], "CONSIDER SWITCHING")
        self.assertTrue(result["decision"]["notification_id"])
        self.assertEqual(self.poll()["decision"]["notification_id"], result["decision"]["notification_id"])
        self.feed.error = True
        self.assertEqual(self.poll()["decision"]["status"], "INSUFFICIENT DATA")
        self.feed.error = False
        self.assertEqual(self.poll()["decision"]["status"], "HOLD")

    def prices(self, packet):
        return MarketPrices("0.05", self.qi_price, "USD", self.now, "Independent test source")

    def test_protocol_rounding_cannot_trigger_recommendation(self):
        advisor = self.advisor
        advisor.valuation_source = self
        advisor.update_preferences({"payout": "QI", "threshold": "0",
                                    "duration": 0, "interval": 60, "notifications": False})
        # One qit remains after integer division of the block's QI reward into slots.
        # At the protocol quote, the rounded QI slot would appear slightly worse.
        self.feed.quote = lambda packet: ConversionQuote(
            1000, 54 * 10**21 // 901, packet["header"]["hash"],
            packet["block_height"], packet["head_timestamp"])
        self.prices = lambda packet: MarketPrices(
            "0.05", str(protocol_implied_price(Decimal("0.05"), self.feed.quote(packet))),
            "USD", self.now, "Protocol implied", self.feed.quote(packet))
        result = self.poll()
        self.assertEqual(result["network"]["status"], "live")
        self.assertEqual(result["decision"]["status"], "INSUFFICIENT DATA")
        self.assertIn("Protocol-implied", result["decision"]["reason"])

    def test_market_research_cannot_trigger_switching(self):
        from market_valuation import Observation, POOLS

        class Provider:
            def observations(unused):
                return (Observation(POOLS[0], Decimal("900"), Decimal("2"), Decimal("0"), 0,
                                    None, self.now),), {}

        self.advisor = Advisor(self.db, self.feed, market_provider=Provider(), valuation_source=self,
                               clock=lambda: self.now)
        self.qi_price = "60"
        self.advisor.update_preferences({"payout": "QUAI", "threshold": "0", "duration": 0,
                                         "interval": 60, "notifications": True})
        self.advisor.poll()
        self.advisor.poll_market()
        result = self.advisor.status()
        self.assertEqual(result["network"]["status"], "live")
        self.assertEqual(result["market_data"]["quality"], "degraded")
        self.assertIn("liquidity", result["market_data"]["reason"])
        self.assertEqual(result["decision"]["status"], "INSUFFICIENT DATA")
        self.assertNotIn("notification_id", result["decision"])

    def test_reward_growth_and_unverified_chain_discontinuity(self):
        self.poll()
        self.feed.quai *= 2
        self.feed.qi *= 3
        self.assertEqual(self.poll()["growth"],
                         {"quai": "100", "qi": "200", "since": NOW})
        self.feed.changed_parent = "0x" + "cc" * 32
        report = self.poll()
        self.assertEqual(len(report["history"]), 1)
        self.assertIsNone(report["growth"])

    def test_stale_gap_interrupts_otherwise_qualifying_polls(self):
        self.advisor.valuation_source = self
        self.qi_price = "6"
        self.advisor.update_preferences({"payout": "QUAI", "threshold": "5",
                                         "duration": 60, "interval": 60, "notifications": False})
        self.feed.age = 150
        self.assertEqual(self.poll()["decision"]["status"], "HOLD")
        self.assertEqual(self.advisor.status()["network"]["status"], "stale")
        self.feed.age = 0
        self.assertEqual(self.poll()["decision"]["status"], "HOLD")
        self.assertEqual(self.poll()["decision"]["status"], "CONSIDER SWITCHING")

    def test_preferences_persist_and_reject_extra_fields(self):
        prefs = {"payout": "QI", "threshold": "2.5", "duration": 120,
                 "interval": 30, "notifications": True}
        self.advisor.update_preferences(prefs)
        with self.assertRaises(ValueError):
            self.advisor.update_preferences({**prefs, "wallet": "not used"})
        self.assertEqual(Advisor(self.db, self.feed).status()["preferences"], prefs)


if __name__ == "__main__":
    unittest.main()
