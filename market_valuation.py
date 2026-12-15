"""Read-only pool research for the advisor. Results are display data only."""

import time
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, localcontext
from http.client import HTTPException
from typing import Protocol
from urllib.error import HTTPError

from compare import parse_price
from market_prices import fetch_market, retry_seconds
from profitability import QITS_PER_QI

NETWORK = "quai-network"
SOURCE = "GeckoTerminal"
BASE_URL = f"https://api.geckoterminal.com/api/v2/networks/{NETWORK}/pools"
WQI = "0x002b2596ecf05c93a31ff916e8b456df6c77c750"
WQUAI = "0x006c3e2aaae5db1bcd11a1a097ce572312eaddbb"
USDT = "0x0049f7cbca3556c2dfae62aafa7015f99de1b8f5"
MAX_FETCH_AGE = 300
MAX_TRADE_AGE = 3600
MIN_LIQUIDITY = 5000
MIN_VOLUME = 100
MIN_TRADES = 5
MAX_DIVERGENCE = Decimal("0.05")


@dataclass(frozen=True)
class Pool:
    address: str
    dex: str
    pair: str
    base: str
    quote: str

    @property
    def url(self):
        return f"{BASE_URL}/{self.address}"


POOLS = (
    Pool("0x00602f12ea0491f02865aa6c418815319e2a645b", "quainance", "WQI/WQUAI", WQI, WQUAI),
    Pool("0x007b1b56ef119cdeac383eacbcccd9dadfa7e322", "quainance", "WQI/USDT", WQI, USDT),
    Pool("0x001f91029df78af6d13cbffa8724f1b2718da3f1", "quaiswap", "WQI/WQUAI", WQI, WQUAI),
    Pool("0x0021f5cc862ebb0252ba209266f2fabbc7592e83", "quainance", "USDT/WQUAI", USDT, WQUAI),
)


@dataclass(frozen=True)
class Observation:
    pool: Pool
    price: Decimal
    liquidity: Decimal
    volume: Decimal
    trades: int
    traded_at: float | None
    collected_at: float
    basis: str = "pool"
    unique_traders: int | None = None


@dataclass(frozen=True)
class UnitEvidence:
    contract: str
    chain_id: int
    decimals: int
    native_decimals: int
    base_units_per_qit: int
    provenance: str

    def wqi_per_qi(self):
        # Require reviewed evidence of a whole-unit 1:1 route for this deployment.
        # Decimal metadata by itself cannot establish a collateral or redemption claim.
        if ((self.contract, self.chain_id, self.decimals, self.native_decimals) != (WQI, 9, 18, 3)
                or type(self.base_units_per_qit) is not int
                or self.base_units_per_qit * QITS_PER_QI != 10**self.decimals
                or not self.provenance.strip()):
            return None
        return Decimal(self.base_units_per_qit * QITS_PER_QI).scaleb(-self.decimals)


class MarketProvider(Protocol):
    def observations(self) -> tuple[tuple[Observation, ...], dict[str, str]]: ...


def unsigned_amount(value):
    if type(value) not in (str, int, Decimal):
        raise ValueError("Malformed trading metric")
    if Decimal(str(value)).is_zero():
        return Decimal(0)
    return parse_price(value)


def parse_pool(pool, row, collected_at):
    attrs = row["attributes"]
    rel = row["relationships"]
    identities = tuple(rel[key]["data"]["id"] for key in ("base_token", "quote_token", "dex"))
    if (row["type"] != "pool" or row["id"] != f"{NETWORK}_{pool.address}"
            or attrs["address"] != pool.address
            or identities != (f"{NETWORK}_{pool.base}", f"{NETWORK}_{pool.quote}", pool.dex)):
        raise ValueError("Pool, venue or token identity mismatch")
    tx = attrs["transactions"]["h24"]
    counts = tx["buys"], tx["sells"]
    if any(type(n) is not int or not 0 <= n <= 10**9 for n in counts):
        raise ValueError("Malformed trade counts")
    traders = tx.get("unique_traders")
    if traders is not None and (type(traders) is not int or not 0 <= traders <= sum(counts)):
        raise ValueError("Malformed unique trader count")
    return Observation(pool, parse_price(attrs["base_token_price_quote_token"]),
                       unsigned_amount(attrs["reserve_in_usd"]), unsigned_amount(attrs["volume_usd"]["h24"]),
                       sum(counts), None, collected_at, unique_traders=traders)


def latest_trade(pool, payload):
    data = payload["data"]
    if not isinstance(data, list):
        raise ValueError("Malformed trade list")
    times = []
    for item in data:
        row = item["attributes"]
        if item["type"] != "trade" or {row["from_token_address"].lower(), row["to_token_address"].lower()} != {pool.base, pool.quote}:
            raise ValueError("Unexpected trade token identity")
        if row.get("is_anomalous") is True:
            continue
        when = datetime.fromisoformat(row["block_timestamp"])
        if when.utcoffset() is None:
            raise ValueError("Trade is missing its time zone")
        times.append(when.timestamp())
    return max(times, default=None)


def activity_warning(row):
    if row.liquidity < MIN_LIQUIDITY:
        return "Pool liquidity is below the research minimum."
    if row.volume < MIN_VOLUME or row.trades < MIN_TRADES:
        return "24-hour trading activity is below the research minimum."
    return None


class GeckoTerminal:
    """Collect a bounded set of public pools and recent trade times with backoff."""

    def __init__(self, *, fetch=fetch_market, clock=time.time):
        self.fetch = fetch
        self.clock = clock
        self.next_attempt = 0
        self.cached = (), {}

    def observations(self):
        now = self.clock()
        if now < self.next_attempt:
            return self.cached
        self.next_attempt = now + 120
        rows, errors = [], {}
        headers = {"Accept": "application/json", "User-Agent": "quai-mining-advisor"}
        url = f"{BASE_URL}/multi/" + ",".join(pool.address for pool in POOLS)
        try:
            data = self.fetch(url, headers)["data"]
            if not isinstance(data, list):
                raise ValueError("Malformed pool list")
            indexed = {}
            for row in data:
                identity = row["id"]
                if identity in indexed:
                    raise ValueError("Duplicate pool identity")
                indexed[identity] = row
        except (HTTPError, OSError, HTTPException, ValueError, TypeError, KeyError,
                ArithmeticError, RecursionError, AttributeError) as exc:
            reason = self.failure(exc)
            self.cached = (), {p.address: reason for p in POOLS}
            return self.cached
        collected_at = self.clock()
        limited = False
        for pool in POOLS:
            try:
                row = parse_pool(pool, indexed[f"{NETWORK}_{pool.address}"], collected_at)
            except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
                errors[pool.address] = "Pool missing or response malformed."
                continue
            if not activity_warning(row):
                if limited:
                    errors[pool.address] = "Trade verification paused due to rate limiting."
                else:
                    try:
                        trades = self.fetch(pool.url + "/trades", headers, max_body=512 * 1024)
                        row = replace(row, traded_at=latest_trade(pool, trades))
                    except (HTTPError, OSError, HTTPException, ValueError, TypeError, KeyError,
                            ArithmeticError, RecursionError, AttributeError) as exc:
                        limited = isinstance(exc, HTTPError) and exc.code == 429
                        errors[pool.address] = self.failure(exc)
            rows.append(row)
        self.cached = tuple(rows), errors
        return self.cached

    def failure(self, exc):
        if isinstance(exc, HTTPError):
            try:
                if exc.code == 429:
                    now = self.clock()
                    self.next_attempt = max(self.next_attempt, now + max(120, retry_seconds(exc, now)))
                    return "GeckoTerminal rate limited the request (HTTP 429)."
                return f"GeckoTerminal request failed (HTTP {exc.code})."
            finally:
                exc.close()
        if isinstance(exc, (OSError, HTTPException)):
            return "GeckoTerminal endpoint unavailable."
        return "GeckoTerminal returned malformed data."


def warning(row, now):
    if row.basis != "pool":
        return "Protocol-derived or unknown price basis."
    if row.pool not in POOLS:
        return "Unverified pool identity."
    try:
        if any(type(value) is not Decimal for value in (row.price, row.liquidity, row.volume)):
            raise ValueError("Malformed observation amount")
        parse_price(row.price)
        unsigned_amount(row.liquidity)
        unsigned_amount(row.volume)
        if type(row.trades) is not int or row.trades < 0:
            raise ValueError("Invalid trade count")
    except (ValueError, ArithmeticError):
        return "Invalid price or trading metrics."
    if type(row.collected_at) not in (int, float) or not 0 <= now - row.collected_at <= MAX_FETCH_AGE:
        return "Pool observation is stale or dated in the future."
    activity = activity_warning(row)
    if activity:
        return activity
    if type(row.traded_at) not in (int, float) or not 0 <= now - row.traded_at <= MAX_TRADE_AGE:
        return "No verified trade in the last hour."
    return None


def assess(rows, errors, sample, now, units=None):
    diagnostics, eligible = [], {}
    for row in rows:
        issue = errors.get(row.pool.address) or warning(row, now)
        diagnostics.append({"pair": row.pool.pair, "dex": row.pool.dex, "pool": row.pool.address,
                            "source": row.pool.url, "base": row.pool.base, "quote": row.pool.quote,
                            "price": str(row.price), "liquidity": str(row.liquidity), "volume": str(row.volume),
                            "trades": row.trades, "unique_traders": row.unique_traders, "collected_at": row.collected_at,
                            "traded_at": row.traded_at, "warning": issue})
        if not issue:
            eligible[row.pool] = row
    for pool in POOLS:
        if pool.address in errors and all(d["pool"] != pool.address for d in diagnostics):
            diagnostics.append({"pair": pool.pair, "dex": pool.dex, "pool": pool.address,
                                "source": pool.url, "base": pool.base, "quote": pool.quote,
                                "warning": errors[pool.address]})
    result = {"quality": "degraded" if rows else "unavailable", "gross": None, "protocol": None,
              "observations": diagnostics, "market": None,
              "reason": "No pool observations available." if not errors else next(iter(errors.values()))}
    with localcontext() as ctx:
        ctx.prec = 90
        if sample is not None:
            quai = parse_price(sample["quai_reward"])
            qi = parse_price(sample["qi_reward"])
            protocol_rate = parse_price(sample["conversion"]["quai_per_qi"])
            result["protocol"] = {"rate": str(protocol_rate), "quai": str(quai),
                                  "qi": str(qi * protocol_rate), "ratio": str(qi * protocol_rate / quai)}
        paths = [(row.price, (row,)) for pool, row in eligible.items() if (pool.base, pool.quote) == (WQI, WQUAI)]
        if POOLS[1] in eligible and POOLS[3] in eligible:
            first, second = eligible[POOLS[1]], eligible[POOLS[3]]
            paths.append((first.price * second.price, (first, second)))
        if not paths:
            if rows:
                result["reason"] = ("WQI/USDT requires an eligible independent USDT/WQUAI leg."
                                    if POOLS[1] in eligible else next(
                                        (d["warning"] for d in diagnostics if d["warning"]),
                                        "No eligible WQI market path."))
            return result
        low, high = min(p[0] for p in paths), max(p[0] for p in paths)
        if high / low - 1 > MAX_DIVERGENCE:
            result["reason"] = "Eligible market paths disagree by more than 5%."
            return result
        # Prefer one swap, then the highest reported liquidity. Each path stays attributable.
        rate, legs = min(paths, key=lambda path: (len(path[1]), -min(r.liquidity for r in path[1])))
        result["market"] = {"rate": str(rate), "source": SOURCE + " · " +
                            " via ".join(f"{r.pool.dex} {r.pool.pair}" for r in legs),
                            "traded_at": min(r.traded_at for r in legs),
                            "collected_at": min(r.collected_at for r in legs),
                            "liquidity": str(min(r.liquidity for r in legs))}
        ratio = units.wqi_per_qi() if units else None
        if ratio is None:
            result["reason"] = "WQI backing and reliable redemption to native QI still need verification."
        elif sample is None:
            result["reason"] = "A fresh official reward observation is required."
        else:
            qi_rate = ratio * rate
            result.update(quality="candidate", reason="Gross spot estimate before wrapping, trading costs and price impact.",
                          gross={"quai": str(quai), "qi": str(qi * qi_rate), "rate": str(qi_rate),
                                 "ratio": str(qi * qi_rate / quai), "unit_evidence": units.provenance})
    return result
