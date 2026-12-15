import unittest
from dataclasses import replace
from decimal import Decimal

import market_valuation as market


class MarketValuationTests(unittest.TestCase):
    now = 10_000
    pool = market.POOLS[0]
    row = market.Observation(pool, Decimal("120"), Decimal("50000"), Decimal("1000"), 20, 9990, 9995)
    sample = {"quai_reward": "10", "qi_reward": "0.1", "conversion": {"quai_per_qi": "100"}}
    units = market.UnitEvidence(market.WQI, 9, 18, 3, 10**15, "Verified fixture evidence")

    def assess(self, rows, units=units):
        return market.assess(rows, {}, self.sample, self.now, units)

    def test_verified_spot_comparison_keeps_protocol_parity_separate(self):
        result = self.assess([self.row])
        self.assertEqual(result["quality"], "candidate")
        self.assertEqual(Decimal(result["gross"]["qi"]), Decimal("12"))
        self.assertEqual(Decimal(result["protocol"]["qi"]), Decimal("10"))
        self.assertEqual(Decimal(result["gross"]["ratio"]), Decimal("1.2"))
        self.assertNotIn("recommendation", result)

    def test_rejects_stale_missing_illiquid_inactive_and_malformed_observations(self):
        for rows in ([], [replace(self.row, traded_at=0)], [replace(self.row, collected_at=0)],
                     [replace(self.row, liquidity=Decimal("1"))], [replace(self.row, volume=Decimal(0))],
                     [replace(self.row, trades=0)], [replace(self.row, price=Decimal("NaN"))],
                     [replace(self.row, price=Decimal("-1"))]):
            with self.subTest(rows=rows):
                self.assertIsNone(self.assess(rows)["gross"])

    def test_contradictory_eligible_pools_are_not_averaged(self):
        other = replace(self.row, pool=market.POOLS[2], price=Decimal("150"))
        self.assertIn("disagree", self.assess([self.row, other])["reason"])
        self.assertIsNone(self.assess([self.row, other])["gross"])

    def test_missing_or_wrong_unit_evidence_does_not_establish_native_value(self):
        for units in (None, replace(self.units, base_units_per_qit=1), replace(self.units, decimals=3),
                      replace(self.units, chain_id=1), replace(self.units, native_decimals=18)):
            with self.subTest(units=units):
                result = self.assess([self.row], units)
                self.assertIsNone(result["gross"])
                self.assertIn("redemption", result["reason"])

    def test_protocol_derived_price_is_rejected(self):
        result = self.assess([replace(self.row, basis="protocol")])
        self.assertIsNone(result["gross"])
        self.assertIn("Protocol", result["observations"][0]["warning"])

    def test_usdt_path_requires_both_market_legs(self):
        wqi_usdt = replace(self.row, pool=market.POOLS[1], price=Decimal("0.9"))
        usdt_quai = replace(self.row, pool=market.POOLS[3], price=Decimal("140"))
        self.assertIsNone(self.assess([wqi_usdt])["gross"])
        self.assertEqual(Decimal(self.assess([wqi_usdt, usdt_quai])["gross"]["qi"]), Decimal("12.6"))

class GeckoTerminalTests(unittest.TestCase):
    def test_live_schema_links_tokens_and_trade_timestamp(self):
        pool = market.POOLS[0]
        def relationship(identity):
            return {"data": {"id": identity}}
        row = {"type": "pool", "id": f"{market.NETWORK}_{pool.address}",
               "attributes": {"address": pool.address, "base_token_price_quote_token": "120",
                              "transactions": {"h24": {"buys": 9, "sells": 11}},
                              "reserve_in_usd": "50000", "volume_usd": {"h24": "1000"}},
               "relationships": {"base_token": relationship(f"{market.NETWORK}_{pool.base}"),
                                 "quote_token": relationship(f"{market.NETWORK}_{pool.quote}"),
                                 "dex": relationship(pool.dex)}}
        def fetch(url, headers, **options):
            if url.endswith("/trades"):
                return {"data": [{"type": "trade", "attributes": {"from_token_address": pool.base,
                         "to_token_address": pool.quote, "block_timestamp": "1970-01-01T02:46:30Z"}}]}
            return {"data": [row]}
        provider = market.GeckoTerminal(fetch=fetch, clock=lambda: 10_000)
        rows, errors = provider.observations()
        self.assertEqual(rows[0].traded_at, 9990)
        self.assertIn(market.POOLS[1].address, errors)
        row["relationships"]["base_token"]["data"]["id"] = "wrong chain and token"
        provider = market.GeckoTerminal(fetch=fetch, clock=lambda: 10_000)
        rows, errors = provider.observations()
        self.assertFalse(rows)
        self.assertIn("malformed", errors[pool.address])

    def test_rate_limiting_respects_retry_after_and_withholds_observations(self):
        from email.message import Message
        from urllib.error import HTTPError

        now = 1000
        calls = []
        def fetch(url, headers):
            calls.append(url)
            response_headers = Message()
            response_headers["Retry-After"] = "600"
            raise HTTPError(url, 429, "rate limited", response_headers, None)
        provider = market.GeckoTerminal(fetch=fetch, clock=lambda: now)
        rows, errors = provider.observations()
        self.assertFalse(rows)
        self.assertIn("429", errors[market.POOLS[0].address])
        now += 599
        self.assertEqual(provider.observations(), (rows, errors))
        self.assertEqual(len(calls), 1)
        now += 1
        provider.observations()
        self.assertEqual(len(calls), 2)
