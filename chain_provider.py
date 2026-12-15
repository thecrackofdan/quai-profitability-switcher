"""Collect profitability inputs from a local node or a trusted Quai HTTPS RPC."""

import os
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit

from collect import collect_network, collect_snapshot, quantity, request_rpc
from market_prices import AutomaticPrices, CoinGecko, NodeConversion
from profitability import block_hash


OFFICIAL = {
    "kind": "official",
    "url": "https://rpc.quai.network/cyprus1",
    "chain_id": 9,
    "location": "0x0000",
    # go-quai v0.57.1 params/config.go, ProgpowColosseumGenesisHash.
    "genesis_hash": "0xac81c28f1a72591b87b5f16c9793cdc0e87c45c6d426d1a364c3b8f6386b5b8b",
}

def default_market():
    return CoinGecko("USD", demo_key=os.getenv("COINGECKO_DEMO_API_KEY"))


class LocalProvider:
    kind = "local"

    def __init__(self, rpc_port, stats_port, *, market=None):
        self.rpc_port = rpc_port
        self.stats_port = stats_port
        self.price_provider = AutomaticPrices(
            market if market is not None else default_market(), NodeConversion(rpc_port))

    def snapshot(self, anchor_height=None):
        try:
            return collect_snapshot(self.rpc_port, self.stats_port, anchor_height=anchor_height)
        except (OSError, ValueError):
            # Profitability consumes consensus data. Optional local Stratum statistics
            # can be absent when the chosen mining upstream is a different service.
            network = collect_network(self.rpc_port, anchor_height=anchor_height)
            return {**network, "pool": {"workersConnected": None}}

    def prices(self, snapshot):
        return self.price_provider.prices(snapshot)


def https_endpoint(url):
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f]", url):
        raise ValueError("Remote RPC must be an HTTPS endpoint")
    try:
        endpoint = urlsplit(url)
        port = endpoint.port
    except ValueError:
        raise ValueError("Remote RPC must be an HTTPS endpoint") from None
    if (endpoint.scheme != "https" or not endpoint.hostname or port == 0
            or endpoint.username is not None or "?" in url or "#" in url):
        raise ValueError("Remote RPC must be an HTTPS endpoint without credentials, query or fragment")
    return url


def remote_rpc(method, endpoint, params=()):
    if method not in ("quai_chainId", "quai_getMiningInfo", "quai_getBlockByNumber", "quai_qiToQuai"):
        raise ValueError("Unsupported remote Quai RPC method")
    try:
        return request_rpc(endpoint, method, params)
    except HTTPError as exc:
        exc.close()
        raise ValueError("Remote Quai RPC unavailable") from None
    except OSError:
        raise ValueError("Remote Quai RPC unavailable") from None
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid remote Quai RPC response for {method}") from None


def canonical_block_header(call, endpoint, height):
    if height == "latest":
        tag = height
    elif type(height) is int and 0 <= height < 2**63:
        tag = hex(height)
    else:
        raise ValueError("Invalid canonical block height")

    block = call("quai_getBlockByNumber", endpoint, [tag, False])
    if not isinstance(block, dict) or not isinstance(block.get("header"), dict):
        raise ValueError("Canonical RPC block is missing its nested header")
    canonical_hash = block_hash(block.get("hash"))
    # The public gateway can expose the zone fields directly under header.
    # Stock go-quai includes a separate woHeader and a hierarchical body header.
    work = block.get("woHeader", block["header"])
    if not isinstance(work, dict):
        raise ValueError("Invalid canonical work header")
    if "hash" in work and block_hash(work["hash"]) != canonical_hash:
        raise ValueError("Canonical RPC block and work header hashes disagree")
    number = quantity(work.get("number"))
    if number >= 2**63 or (tag != "latest" and number != height):
        raise ValueError("Canonical RPC block has the wrong height")
    return {**work, "hash": canonical_hash}


class RemoteNetwork:
    kind = "remote"

    def __init__(self, url, chain_id, genesis_hash, *, secondary=None, rpc_call=None, expected_location=None):
        self.url = https_endpoint(url)
        self.secondary = https_endpoint(secondary) if secondary is not None else None
        if self.secondary == self.url:
            raise ValueError("The secondary RPC must be a different endpoint")
        if isinstance(chain_id, str):
            if re.fullmatch(r"[0-9]{1,78}", chain_id):
                chain_id = int(chain_id)
            else:
                chain_id = quantity(chain_id)
        if type(chain_id) is not int or not 0 < chain_id < 2**256:
            raise ValueError("Invalid pinned Quai chain ID")
        self.chain_id = chain_id
        self.expected_location = expected_location
        self.genesis_hash = block_hash(genesis_hash)
        self.endpoints = (self.url,) if self.secondary is None else (self.url, self.secondary)
        self.rpc_call = remote_rpc if rpc_call is None else rpc_call

    def header(self, endpoint, height):
        return canonical_block_header(self.rpc_call, endpoint, height)

    def verify_identity(self, endpoint):
        if quantity(self.rpc_call("quai_chainId", endpoint)) != self.chain_id:
            raise ValueError("Remote Quai chain ID does not match the pinned chain ID")
        if block_hash(self.header(endpoint, 0)["hash"]) != self.genesis_hash:
            raise ValueError("Remote Quai genesis does not match the pinned genesis hash")

    def verify_canonical(self, endpoint, snapshot):
        anchor = snapshot.get("chain_anchor")
        if anchor is not None:
            if block_hash(self.header(endpoint, anchor["height"])["hash"]) != block_hash(anchor["hash"]):
                raise ValueError("Remote RPC disagrees with the sampled canonical anchor")
        head = self.header(endpoint, snapshot["block_height"])
        if self.expected_location and head.get("location") != self.expected_location:
            raise ValueError("Remote Quai header does not match the pinned zone")
        sampled = snapshot["header"]
        if block_hash(head["hash"]) != block_hash(sampled["hash"]):
            raise ValueError("Remote RPC disagrees with the sampled canonical head")
        for key in ("number", "timestamp", "difficulty", "primeTerminusNumber"):
            if key in sampled and quantity(head.get(key)) != quantity(sampled[key]):
                raise ValueError("Remote RPC disagrees with the sampled canonical header fields")
        if "parentHash" in sampled and block_hash(head.get("parentHash")) != block_hash(sampled["parentHash"]):
            raise ValueError("Remote RPC disagrees with the sampled canonical parent")

    def snapshot(self, anchor_height=None):
        for endpoint in self.endpoints:
            self.verify_identity(endpoint)
        snapshot = collect_network(self.url, anchor_height=anchor_height, rpc_call=self.rpc_call,
                                   canonical_reader=self.header)
        if self.expected_location and snapshot["header"].get("location") != self.expected_location:
            raise ValueError("Remote Quai work header does not match the pinned zone")
        for endpoint in self.endpoints:
            self.verify_canonical(endpoint, snapshot)
            self.verify_identity(endpoint)
        return snapshot

    def quote(self, snapshot):
        primary = None
        for endpoint in self.endpoints:
            self.verify_identity(endpoint)
            conversion = NodeConversion(endpoint, rpc_call=self.rpc_call, canonical_header=self.header,
                                        hash_as_string=True)
            quote = conversion.quote(snapshot)
            self.verify_identity(endpoint)
            if primary is None:
                primary = quote
            elif primary != quote:
                raise ValueError("Remote RPC conversion quotes disagree")
        # Price acquisition can take time. Recheck the sampled head and any continuity anchor.
        for endpoint in self.endpoints:
            self.verify_canonical(endpoint, snapshot)
        return primary


class RemoteProvider(RemoteNetwork):
    """Compatibility provider for the original controller."""

    def __init__(self, url, chain_id, genesis_hash, *, market=None, **kwargs):
        super().__init__(url, chain_id, genesis_hash, **kwargs)
        self.price_provider = AutomaticPrices(market if market is not None else default_market(), self)

    def snapshot(self, anchor_height=None):
        return {**super().snapshot(anchor_height), "pool": {"workersConnected": None}}

    def prices(self, snapshot):
        return self.price_provider.prices(snapshot)
