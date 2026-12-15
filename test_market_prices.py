import argparse
import io
import json
import sqlite3
import tempfile
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
import unittest
from decimal import Decimal
from email.message import Message
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from compare import main as compare_main
from market_prices import (AutomaticPrices, CoinGecko, NodeConversion, add_provider_arguments,
                           fetch_market, select_provider)
from shadow import poll
from profitability import assess_profitability
from test_profitability import HEAD, NOW, PARENT, snapshot


def quote_packet():
    packet = snapshot()
    # Full QUAI pool = 54 QUAI, QI base = 900 qits is consistent with a 100-qit slot.
    return packet


class MarketPriceTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=NOW)
        self.request = Mock(return_value={"quai-network": {"usd": Decimal("0.023456789123456789"),
                                                           "last_updated_at": NOW-60}})
        self.market = CoinGecko("usd", fetch=self.request, clock=self.clock)
        self.rpc = Mock(return_value=hex(60 * 10**18))
        self.header = Mock(return_value={"hash": HEAD})
        self.conversion = NodeConversion(9200, rpc_call=self.rpc, canonical_header=self.header)

    def test_same_head_quote_and_exact_price_direction(self):
        packet = quote_packet()
        prices = AutomaticPrices(self.market, self.conversion).prices(packet)
        result = assess_profitability(packet, prices, NOW)
        self.assertEqual(Decimal(result["prices"]["qi"]), Decimal("1.407407347407407340"))
        self.assertEqual(result["prices"]["qi_price_kind"], "protocol_implied_price")
        self.assertEqual(Decimal(result["prices"]["conversion"]["quai_per_qi"]), 60)
        self.assertEqual(result["prices"]["conversion"]["input_qits"], 1000)
        self.assertEqual(result["prices"]["age_seconds"], 60)
        self.assertEqual(result["prices"]["conversion"]["age_seconds"], 0)
        self.rpc.assert_called_once_with("quai_qiToQuai", 9200, [hex(1000), {"blockHash": HEAD}])
        self.assertIsNone(result["preferred_asset"])

    def test_invalid_market_samples_and_absent_observation_time_hold(self):
        for payload in ({}, {"quai-network": {"usd": 1}}, {"quai-network": {"usd": 1, "last_updated_at": True}},
                        {"quai-network": {"usd": 1, "last_updated_at": NOW-301}},
                        {"quai-network": {"usd": 0, "last_updated_at": NOW}},
                        {"quai-network": {"usd": "bad", "last_updated_at": NOW}}):
            with self.subTest(payload=payload):
                provider = CoinGecko("USD", fetch=lambda *_: payload, clock=self.clock)
                with self.assertRaises(ValueError):
                    provider.quote_price()

    def test_cache_never_refreshes_timestamp_and_expiration_holds(self):
        initial = self.market.quote_price()
        self.clock.return_value = NOW+15
        self.assertEqual(self.market.quote_price().observed_at, initial.observed_at)
        self.assertEqual(self.request.call_count, 1)
        self.clock.return_value = NOW+250
        with self.assertRaisesRegex(ValueError, "stale"):
            self.market.quote_price()

    def test_rate_limit_backoff_and_outage(self):
        headers = Message()
        headers["Retry-After"] = "240"
        self.request.side_effect = HTTPError("https://example.invalid/", 429, "Too Many Requests", headers, None)
        for now in (NOW, NOW+120):
            self.clock.return_value = now
            with self.assertRaisesRegex(ValueError, "rate limited"):
                self.market.quote_price()
        self.assertEqual(self.request.call_count, 1)
        self.clock.return_value = NOW+240
        self.request.side_effect = OSError("outage")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.market.quote_price()

    def test_incompatible_conversion_scale_and_reorg_hold(self):
        packet = quote_packet()
        self.rpc.return_value = hex(60 * 10**3)
        prices = AutomaticPrices(self.market, self.conversion).prices(packet)
        with self.assertRaisesRegex(ValueError, "consensus"):
            assess_profitability(packet, prices, NOW)
        self.header.return_value = {"hash": PARENT}
        with self.assertRaisesRegex(ValueError, "canonical"):
            AutomaticPrices(self.market, self.conversion).prices(packet)

    def test_invalid_conversion_metadata_holds(self):
        packet = quote_packet()
        prices = AutomaticPrices(self.market, self.conversion).prices(packet)
        for fields in ({"direction": "QUAI_to_QI"}, {"output_unit": "qit"}, {"height": 1},
                       {"observed_at": NOW - 1}, {"input_qits": 1}):
            invalid = replace(prices, conversion=replace(prices.conversion, **fields))
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                assess_profitability(packet, invalid, NOW)

    def test_http_uses_get_bounded_response_and_exact_decimal(self):
        class Response(io.BytesIO):
            def read(self, size=-1):
                if size != 32769:
                    raise AssertionError("Response read must be bounded")
                return super().read(size)

        with patch("market_prices.OPENER.open") as request:
            request.return_value = Response(b'{"price":0.123456789123456789123456789}')
            data = fetch_market("https://api.coingecko.com/api/v3/simple/price", {})
            self.assertEqual(data["price"], Decimal("0.123456789123456789123456789"))
            self.assertEqual(request.call_args.args[0].get_method(), "GET")
            self.assertEqual(request.call_args.kwargs["timeout"], 5)
            request.return_value = Response(b" " * 32769)
            with self.assertRaisesRegex(ValueError, "size limit"):
                fetch_market("https://api.coingecko.com/api/v3/simple/price", {})
            request.return_value = Response(b'{"price":1,"price":2}')
            with self.assertRaises(ValueError):
                fetch_market("https://api.coingecko.com/api/v3/simple/price", {})

    def test_manual_pair_overrides_and_mixed_or_disabled_hold(self):
        parser = argparse.ArgumentParser()
        parser.add_argument("--rpc-port", default=9200)
        add_provider_arguments(parser)
        complete = ["--quai-price", "0.42", "--qi-price", "10.75", "--quote", "EUR",
                    "--price-observed-at", "2033-05-18T03:33:20+00:00"]
        result = select_provider(parser.parse_args(complete), live=False).prices()
        self.assertEqual((result.quai, result.qi, result.quote), ("0.42", "10.75", "EUR"))
        for opts in (["--quai-price", "1"], ["--qi-price", "2"], ["--market-provider", "none"],
                     ["--price-observed-at", "2033-05-18T03:33:20+00:00"]):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                select_provider(parser.parse_args(opts))

    def test_live_comparison_default_uses_provider_and_preserves_provisional_status(self):
        provider = AutomaticPrices(self.market, self.conversion)
        with (patch("sys.argv", ["compare.py", "--live", "--rpc-port", "9200"]),
              patch("collect.collect_network", return_value=quote_packet()) as collect,
              patch("market_prices.AutomaticPrices", return_value=provider),
              patch("compare.time.time", return_value=NOW), redirect_stdout(io.StringIO()) as stdout):
            compare_main()
        collect.assert_called_once_with(9200)
        report = json.loads(stdout.getvalue())
        self.assertTrue(report["provisional"])
        self.assertEqual(report["action"], "HOLD")
        self.assertEqual(report["prices"]["qi_price_kind"], "protocol_implied_price")

    def test_shadow_refresh_and_outage_break_only_affected_device_streak(self):
        provider = AutomaticPrices(self.market, self.conversion)
        self.rpc.return_value = hex(54 * 10**18 * 1000 // 17)
        first_height = 10_000_000
        heads = [PARENT, HEAD, "0x" + "56" * 32, "0x" + "78" * 32]

        def observe(index, device):
            now = NOW + index * 60
            self.clock.return_value = now
            packet = snapshot(now, first_height + index, heads[index + 1], heads[index], qi=1)
            packet["pool"] = {"workersConnected": 2}
            self.header.return_value = {"hash": heads[index + 1]}
            with patch("shadow.collect_snapshot", return_value=packet):
                return poll(db, None, None, "QI", {}, 180, None, clock=self.clock,
                            price_provider=provider, device=device, algorithm="sha256")

        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "controller.sqlite3"
            self.assertEqual(observe(0, "one")["consecutive"], 1)
            self.assertEqual(observe(0, "two")["consecutive"], 1)
            self.request.return_value = {"quai-network": {"usd": Decimal("0.033"), "last_updated_at": NOW+45}}
            self.assertEqual(observe(1, "one")["consecutive"], 2)
            self.request.side_effect = OSError("unavailable")
            failure = observe(2, "one")
            self.assertTrue(failure["persisted"])
            self.assertEqual((failure["action"], failure["consecutive"]), ("HOLD", 0))
            self.assertIn("CoinGecko market endpoint unavailable", failure["reason"])
            with sqlite3.connect(db) as conn:
                states = dict(conn.execute("SELECT device, payload FROM device_profitability_state"))
            self.assertEqual(json.loads(states["two"])["engine"]["consecutive"], 1)

    def test_v2_quote_must_match_full_consensus_rewards(self):
        quai_pool = 421571213948742254 + 202
        packet = snapshot(quai=quai_pool // 9, qi=9)
        packet["header"].update(
            difficulty=hex(8 * 10**15),
            shaDiffAndCount={"difficulty": hex(167000000000000000), "count": hex(1 << 32)},
            scryptDiffAndCount={"difficulty": "0x1", "count": "0x0"},
        )
        packet["mining"].update(
            shaDifficulty=hex(167000000000000000), scryptDifficulty="0x1",
            avgTxFees="0x65", baseBlockReward=hex(quai_pool - 202),
            estimatedBlockReward=hex(quai_pool),
        )
        exact = quai_pool * 1000 // 88  # 88 qits in the matching go-quai reward vector.
        provider = AutomaticPrices(self.market, self.conversion)
        self.rpc.return_value = hex(exact)
        report = assess_profitability(packet, provider.prices(packet), NOW)
        self.assertEqual(report["prices"]["conversion"]["output_its"], exact)
        self.rpc.return_value = hex(quai_pool * 1000 // 89)
        with self.assertRaisesRegex(ValueError, "same-head consensus"):
            assess_profitability(packet, provider.prices(packet), NOW)

    def test_auth_failure_reports_status_without_credentials(self):
        key = "synthetic-demo-key"
        self.request.side_effect = HTTPError(
            "https://api.coingecko.com/", 401, key, Message(), io.BytesIO(key.encode())
        )
        provider = CoinGecko("USD", demo_key=key, fetch=self.request, clock=self.clock)
        with self.assertRaisesRegex(ValueError, "HTTP 401") as failure:
            provider.quote_price()
        self.assertNotIn(key, str(failure.exception))
        self.assertNotIn(key, self.request.call_args.args[0])
        self.assertEqual(self.request.call_args.args[1]["x-cg-demo-api-key"], key)
