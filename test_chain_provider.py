import unittest
from decimal import Decimal
from unittest.mock import patch

from chain_provider import LocalProvider, RemoteProvider
from market_prices import MarketObservation

URL = "https://quai.example.invalid/rpc"
SECONDARY = "https://check.example.invalid/rpc"
GENESIS = "0x" + "12" * 32
HEAD = "0x" + "34" * 32
ANCHOR = "0x" + "56" * 32


class FixedMarket:
    def quote_price(self):
        return MarketObservation(Decimal("2"), "USD", 123, "test")


class ScriptedNode:
    """Return JSON-RPC responses with go-quai's documented wire shape."""

    def __init__(self):
        self.identities = {URL: "0x9", SECONDARY: "0x9"}
        self.hashes = {
            endpoint: {"0x0": GENESIS, "0x7": ANCHOR, "0x9": HEAD, "latest": HEAD}
            for endpoint in self.identities
        }
        self.conversions = {URL: "0x1bc16d674ec80000", SECONDARY: "0x1bc16d674ec80000"}
        self.quote_calls = []
        self.after_quote = lambda: None

    def __call__(self, endpoint, request):
        params = request["params"]
        match request["method"]:
            case "quai_chainId":
                result = self.identities[endpoint]
            case "quai_getBlockByNumber":
                tag, full = params
                if full is not False:
                    raise AssertionError("Unexpected full transaction flag")
                result = {"hash": self.hashes[endpoint][tag], "header": {
                    "number": "0x9" if tag == "latest" else tag,
                    "timestamp": "0x7b",
                }}
            case "quai_getHeaderByNumber":
                tag, = params
                result = {"woHeader": {
                    "hash": self.hashes[endpoint][tag],
                    "number": "0x9" if tag == "latest" else tag,
                    "timestamp": "0x7b",
                }}
            case "quai_getMiningInfo":
                result = {"blockHash": HEAD, "blockNumber": "0x9"}
            case "quai_qiToQuai":
                self.quote_calls.append(params)
                result = self.conversions[endpoint]
                self.after_quote()
            case _:
                raise AssertionError("Unexpected RPC method")
        return {"jsonrpc": "2.0", "id": request["id"], "result": result}


class ProviderTests(unittest.TestCase):
    def test_remote_snapshot_and_prices_without_pool_stats(self):
        node = ScriptedNode()
        with patch("collect.fetch", side_effect=node):
            provider = RemoteProvider(URL, 9, GENESIS, market=FixedMarket())
            snapshot = provider.snapshot(anchor_height=7)
            market = provider.prices(snapshot)
        self.assertIsNone(snapshot["pool"]["workersConnected"])
        self.assertEqual(snapshot["chain_anchor"], {"height": 7, "hash": ANCHOR})
        self.assertEqual(market.conversion.block_hash, HEAD)
        self.assertEqual(Decimal(market.qi), Decimal("4"))
        self.assertEqual(node.quote_calls, [["0x3e8", HEAD]])

    def test_rejects_insecure_or_ambiguous_rpc_urls(self):
        for url in ("http://quai.example.invalid", "https:///rpc", "https://user@example.invalid",
                    "https://example.invalid:0", "https://example.invalid/#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                RemoteProvider(url, 9, GENESIS)

    def test_fails_closed_when_chain_id_or_genesis_mismatches(self):
        node = ScriptedNode()
        provider = RemoteProvider(URL, 9, GENESIS)
        with patch("collect.fetch", side_effect=node):
            node.identities[URL] = "0x1"
            with self.assertRaisesRegex(ValueError, "chain ID"):
                provider.snapshot()
            node.identities[URL] = "0x9"
            node.hashes[URL]["0x0"] = ANCHOR
            with self.assertRaisesRegex(ValueError, "genesis"):
                provider.snapshot()

    def test_chain_identity_is_rechecked_after_conversion(self):
        node = ScriptedNode()
        provider = RemoteProvider(URL, "0x9", GENESIS, market=FixedMarket())
        node.after_quote = lambda: node.identities.update({URL: "0x1"})
        with patch("collect.fetch", side_effect=node):
            snapshot = provider.snapshot()
            with self.assertRaisesRegex(ValueError, "chain ID"):
                provider.prices(snapshot)

    def test_reorg_during_conversion_invalidates_price(self):
        node = ScriptedNode()
        provider = RemoteProvider(URL, 9, GENESIS, market=FixedMarket())
        node.after_quote = lambda: node.hashes[URL].update({"0x9": ANCHOR})
        with patch("collect.fetch", side_effect=node):
            snapshot = provider.snapshot()
            with self.assertRaisesRegex(ValueError, "canonical"):
                provider.prices(snapshot)

    def test_secondary_head_and_conversion_must_agree(self):
        node = ScriptedNode()
        provider = RemoteProvider(URL, 9, GENESIS, secondary=SECONDARY, market=FixedMarket())
        with patch("collect.fetch", side_effect=node):
            node.hashes[SECONDARY]["0x9"] = ANCHOR
            with self.assertRaisesRegex(ValueError, "head"):
                provider.snapshot()
            node.hashes[SECONDARY]["0x9"] = HEAD
            snapshot = provider.snapshot()
            node.conversions[SECONDARY] = "0x1"
            with self.assertRaisesRegex(ValueError, "conversion"):
                provider.prices(snapshot)

    def test_unavailable_endpoint_fails_without_exposing_url(self):
        provider = RemoteProvider(URL, 9, GENESIS)
        with patch("collect.fetch", side_effect=OSError(URL)):
            with self.assertRaisesRegex(ValueError, "^Remote Quai RPC unavailable$"):
                provider.snapshot()

    def test_local_provider_uses_legacy_stratum_stats(self):
        node = ScriptedNode()

        def fetch(url, payload=None):
            if url == "http://127.0.0.1:3340/api/pool/stats" and payload is None:
                return {"workersConnected": 3}
            self.assertEqual(url, "http://127.0.0.1:9300")
            return node(URL, payload)

        with patch("collect.fetch", side_effect=fetch):
            provider = LocalProvider(9300, 3340, market=FixedMarket())
            snapshot = provider.snapshot()
            market = provider.prices(snapshot)
        self.assertEqual(snapshot["pool"]["workersConnected"], 3)
        self.assertEqual(market.conversion.block_hash, HEAD)
