"""Timestamped market data and gross, block-pinned protocol valuation of QI."""

import argparse
import json
import os
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from math import isfinite
from typing import Protocol
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from collect import OPENER, collect_network, header_at, quantity, reject_constant, rpc, unique_fields
from compare import parse_price
from profitability import (QITS_PER_QI, ConversionQuote, MarketPrices, add_market_arguments,
                           assess_profitability, block_hash, operator_provider, protocol_implied_price)

COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
COIN_ID = "quai-network"
MAX_BODY = 32768


@dataclass(frozen=True)
class MarketObservation:
    price: Decimal
    quote: str
    observed_at: int
    source: str


class QuaiMarketProvider(Protocol):
    def quote_price(self) -> MarketObservation: ...


class ConversionProvider(Protocol):
    def quote(self, snapshot) -> ConversionQuote: ...


def fetch_market(url, headers, *, max_body=MAX_BODY):
    # The shared opener verifies TLS and disables environment proxies and redirects.
    with OPENER.open(Request(url, headers=headers, method="GET"), timeout=5) as response:
        body = response.read(max_body + 1)
    if len(body) > max_body:
        raise ValueError("Market response exceeds size limit")
    return json.loads(body, parse_float=Decimal, parse_constant=reject_constant,
                      object_pairs_hook=unique_fields)


def retry_seconds(response, now):
    value = response.headers.get("Retry-After") if response.headers else None
    if value is None:
        return 0
    if re.fullmatch(r"[0-9]{1,12}", value):
        return int(value)
    try:
        dt = parsedate_to_datetime(value)
        return max(0, dt.timestamp() - now) if dt.utcoffset() is not None else 0
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


class CoinGecko:
    def __init__(self, quote, *, max_age=300, refresh=60, demo_key=None, clock=time.time,
                 fetch=fetch_market):
        if not isinstance(quote, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,11}", quote):
            raise ValueError("Invalid market quote currency")
        if not isfinite(max_age) or max_age <= 0 or not isfinite(refresh) or refresh < 30:
            raise ValueError("Market age must be positive and refresh must be at least 30 seconds")
        if demo_key and not re.fullmatch(r"[A-Za-z0-9_\-]{1,200}", demo_key):
            raise ValueError("CoinGecko Demo key has an invalid format")
        self.currency = quote.lower()
        self.max_age = max_age
        self.refresh = refresh
        self.headers = {"Accept": "application/json", "User-Agent": "quai-profitability-switcher"}
        if demo_key:
            self.headers["x-cg-demo-api-key"] = demo_key
        self.fetch = fetch
        self.clock = clock
        self.cached = None
        self.failure = None
        self.next_attempt = None

    def quote_price(self):
        now = self.clock()
        if self.next_attempt is not None and now < self.next_attempt:
            if self.failure:
                raise ValueError(self.failure)
            return self.fresh(self.cached, now)
        self.next_attempt = now + self.refresh
        query = urlencode({"ids": COIN_ID, "vs_currencies": self.currency,
                           "include_last_updated_at": "true", "precision": "full"})
        try:
            payload = self.fetch(f"{COINGECKO_URL}?{query}", self.headers)
            row = payload.get(COIN_ID) if isinstance(payload, dict) else None
            if not isinstance(row, dict):
                raise ValueError("CoinGecko did not return the quai-network listing")
            observed = row.get("last_updated_at")
            if type(observed) is not int or not 0 < observed < 253402300799:
                raise ValueError("CoinGecko last_updated_at is missing or invalid")
            value = row.get(self.currency)
            if type(value) not in (int, Decimal):
                raise ValueError("CoinGecko quote price is missing or malformed")
            sample = MarketObservation(parse_price(value), self.currency.upper(), observed,
                                       f"coingecko:{COIN_ID}")
            self.fresh(sample, self.clock())
            if (self.cached is not None and (sample.observed_at < self.cached.observed_at or
                    (sample.observed_at == self.cached.observed_at and sample.price != self.cached.price))):
                raise ValueError("CoinGecko observation contradicts the previous quote timestamp")
        except HTTPError as exc:
            try:
                if exc.code == 429:
                    self.next_attempt = max(self.next_attempt, self.clock() + retry_seconds(exc, self.clock()))
                    self.failure = "CoinGecko rate limited the request (HTTP 429)"
                elif exc.code in (401, 403):
                    self.failure = f"CoinGecko access denied (HTTP {exc.code}); a Demo API key may be required"
                else:
                    self.failure = f"CoinGecko HTTP request failed ({exc.code})"
            finally:
                exc.close()
            raise ValueError(self.failure) from None
        except (OSError, HTTPException):
            self.failure = "CoinGecko market endpoint unavailable"
            raise ValueError(self.failure) from None
        except (json.JSONDecodeError, UnicodeError, RecursionError, ArithmeticError):
            self.failure = "CoinGecko returned invalid JSON or price data"
            raise ValueError(self.failure) from None
        except ValueError as exc:
            self.failure = str(exc)
            raise
        self.cached = sample
        self.failure = None
        return sample

    def fresh(self, sample, now):
        if sample is None or not 0 <= now - sample.observed_at <= self.max_age:
            raise ValueError("CoinGecko QUAI observation is stale or in the future")
        return sample


class NodeConversion:
    def __init__(self, rpc_port, *, rpc_call=rpc, canonical_header=header_at, hash_as_string=False):
        self.rpc_port = rpc_port
        self.rpc_call = rpc_call
        self.canonical_header = canonical_header
        self.hash_as_string = hash_as_string

    def quote(self, snapshot):
        try:
            head = block_hash(snapshot["header"]["hash"])
            height = snapshot["block_height"]
            observed = snapshot["head_timestamp"]
            if type(height) is not int or not 0 < height < 2**63 or type(observed) is not int:
                raise ValueError("Malformed quote head")
        except (KeyError, TypeError, ValueError):
            raise ValueError("Canonical snapshot is missing the protocol conversion head") from None
        try:
            selector = head if self.hash_as_string else {"blockHash": head}
            value = self.rpc_call("quai_qiToQuai", self.rpc_port, [hex(QITS_PER_QI), selector])
            its = quantity(value)
            if its <= 0:
                raise ValueError("Zero conversion quote")
            canonical = block_hash(self.canonical_header(self.rpc_port, height)["hash"])
        except (KeyError, OSError, ValueError, TypeError, RecursionError):
            raise ValueError("Node protocol conversion quote or canonical head is unavailable or malformed") from None
        if canonical != head:
            raise ValueError("Protocol conversion head is no longer canonical")
        return ConversionQuote(QITS_PER_QI, its, head, height, observed)


class AutomaticPrices:
    def __init__(self, market: QuaiMarketProvider, conversion: ConversionProvider):
        self.market = market
        self.conversion = conversion

    def prices(self, snapshot=None):
        sample = self.market.quote_price()
        conversion = self.conversion.quote(snapshot)
        return MarketPrices(str(sample.price), str(protocol_implied_price(sample.price, conversion)),
                            sample.quote, sample.observed_at, sample.source, conversion)


def add_provider_arguments(parser):
    add_market_arguments(parser)
    parser.add_argument("--market-provider", choices=("coingecko", "none"), default="coingecko")
    parser.add_argument("--market-max-age", type=float, default=300, help="Maximum CoinGecko source age in seconds")
    parser.add_argument("--market-refresh", type=float, default=60, help="Minimum seconds between market requests")


def select_provider(args, *, live=True):
    manual = (args.quai_price is not None, args.qi_price is not None)
    if any(manual):
        if not all(manual):
            raise ValueError("Supply both manual prices. Mixed automatic and manual prices are disabled")
        return operator_provider(args)
    if not live or args.market_provider == "none":
        raise ValueError("Automatic pricing is disabled for this run. Supply both manual prices")
    if args.price_observed_at is not None or args.price_source != "operator":
        raise ValueError("Manual source and timestamp overrides require both manual prices")
    market = CoinGecko(args.quote if args.quote is not None else "USD", max_age=args.market_max_age,
                       refresh=args.market_refresh, demo_key=os.getenv("COINGECKO_DEMO_API_KEY"))
    return AutomaticPrices(market, NodeConversion(args.rpc_port))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--rpc-port", type=int, default=9200)
    parser.add_argument("--max-age", type=float, default=180)
    add_provider_arguments(parser)
    args = parser.parse_args()
    if not 1 <= args.rpc_port <= 65535:
        parser.error("RPC port must be in 1..65535")
    result = {"action": "HOLD", "provisional": True}
    try:
        provider = select_provider(args)
        snapshot = collect_network(args.rpc_port)
        market = provider.prices(snapshot)
        assess_profitability(snapshot, market, time.time(), max_age=args.max_age,
                             price_max_age=args.price_max_age, details=result)
        result["reason"] = "Price and network inspection only"
    except (ValueError, ArithmeticError, OSError, RecursionError) as exc:
        result["reason"] = str(exc)
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
