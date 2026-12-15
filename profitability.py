"""Same-head, post-fork consensus base-slot comparison and market inputs."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
from math import isfinite
from typing import Protocol

from collect import quantity
from compare import compare_slots, parse_price, reward_slots

DIFFICULTY_FIELDS = {"sha256": "shaDifficulty", "scrypt": "scryptDifficulty",
                     "kawpow": "kawpowDifficulty"}
CONVERSION_LOCK_FORK = 2_237_000  # Prime terminus height, not zone block height.
REWARD_SLOTS = 9
MODEL = "polaris_gross_base_slot"
DEFAULT_PRICE_AGE = 1800
CONVERSION_SOURCE = "quai_qiToQuai"
ITS_PER_QUAI = 10**18
QITS_PER_QI = 1000


@dataclass(frozen=True)
class ConversionQuote:
    input_qits: int
    output_its: int
    block_hash: str
    height: int
    observed_at: int
    source: str = CONVERSION_SOURCE
    direction: str = "QI_to_QUAI"
    input_unit: str = "qit"
    output_unit: str = "it"


@dataclass(frozen=True)
class MarketPrices:
    """A common-quote market pair, optionally backed by a pinned protocol quote."""

    quai: str
    qi: str
    quote: str | None
    observed_at: float | str | None
    source: str
    conversion: ConversionQuote | None = None


class PriceProvider(Protocol):
    def prices(self, snapshot=None) -> MarketPrices:
        """Return a common-quote pair for the supplied network snapshot."""
        ...


@dataclass(frozen=True)
class OperatorPrices:
    observation: MarketPrices

    def prices(self, snapshot=None):
        return self.observation


def timestamp(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("Price observation time is malformed") from None
        if dt.utcoffset() is None:
            raise ValueError("Price observation time requires a timezone")
        return dt.timestamp()
    if type(value) in (int, float) and 0 < value < 253402300799:
        return value
    raise ValueError("Price observation time is missing or invalid")


def utc_stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def validate_prices(market, now, max_age, *, observation=None):
    if not isinstance(market, MarketPrices):
        raise ValueError("A common-quote market observation is required")
    if not isfinite(max_age) or max_age <= 0:
        raise ValueError("Price max age must be finite and positive")
    if not isinstance(market.quote, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,11}", market.quote):
        raise ValueError("One valid quote currency is required for both prices")
    if (not isinstance(market.source, str) or not 1 <= len(market.source) <= 100
            or not market.source.isprintable() or not market.source.strip()):
        raise ValueError("Invalid price source")
    if observation is None:
        observation = {}
    observation.update(source=market.source, quote_currency=market.quote.upper())
    observed = timestamp(market.observed_at)
    age = now - observed
    observation.update(observed_at=utc_stamp(observed), age_seconds=age)
    if not 0 <= age <= max_age:
        raise ValueError("Stale or future market prices")
    return parse_price(market.quai), parse_price(market.qi)


def reward_difficulty(sha_difficulty, sha_count, scrypt_count):
    # ShaAnchoredEquivalentDifficulty and KawPowEquivalentDifficulty.
    scale = 1 << 32
    weights = REWARD_SLOTS * scale
    normalized = max(sha_difficulty // 167_000, 750_000_000_000)
    occupied = min(sha_count + scrypt_count, weights - scale)
    return normalized * weights // (weights - occupied)


def qi_block_reward_qits(difficulty, zone_height):
    # OneOverKqi uses an integer piecewise-linear schedule, capped after two doublings.
    base = 8_000_000_000 if zone_height > 1_220_000 else 26_000_000
    period = 365 * (86_400 // 5) * 269 // 100
    doublings, remainder = divmod(zone_height, period)
    denominator = (4 * base if doublings >= 2 else
                   (period + remainder) * base * (1 << doublings) // period)
    return max(1, difficulty // denominator)


def block_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise ValueError("Missing or invalid chain head hash")
    return value.lower()


def network_inputs(snapshot, now, max_age, algorithm=None):
    if algorithm is not None and algorithm not in DIFFICULTY_FIELDS:
        raise ValueError("Unsupported mining algorithm")
    height, observed, quai, qi = reward_slots(snapshot, now, max_age)
    try:
        header, mining = snapshot["header"], snapshot["mining"]
        head_hash = block_hash(header["hash"])
        head_time = quantity(header["timestamp"])
        if (head_hash != block_hash(mining["blockHash"]) or quantity(header["number"]) != height
                or snapshot["head_timestamp"] != head_time):
            raise ValueError("Mining RPC and canonical chain head disagree")
        prime = quantity(header["primeTerminusNumber"])
        if prime < CONVERSION_LOCK_FORK:
            raise ValueError("Independent post-fork QUAI/QI slots are unavailable before the conversion-lock fork")
        zone_difficulty = quantity(header["difficulty"])
        selected = DIFFICULTY_FIELDS if algorithm is None else {algorithm: DIFFICULTY_FIELDS[algorithm]}
        workshare = {name: quantity(mining[field]) for name, field in selected.items()}
        if zone_difficulty <= 0 or any(value <= 0 for value in workshare.values()):
            raise ValueError("Missing or nonpositive mining difficulty")
        raw_quai = quantity(mining["workshareReward"])
        raw_qi = quantity(mining["qiWorkshareReward"])
        base_quai = quantity(mining["baseBlockReward"])
        fee_ema = quantity(mining["avgTxFees"])
        if (base_quai <= 0 or base_quai + 2*fee_ema != quantity(mining["estimatedBlockReward"])
                or raw_quai != (base_quai + 2*fee_ema) // REWARD_SLOTS):
            raise ValueError("QUAI reward RPC fields disagree with the post-fork fee pool")

        equivalent = None
        if "shaDiffAndCount" in header or "scryptDiffAndCount" in header:
            sha, scrypt = header["shaDiffAndCount"], header["scryptDiffAndCount"]
            sha_diff = quantity(sha["difficulty"])
            if (sha_diff != quantity(mining["shaDifficulty"])
                    or quantity(scrypt["difficulty"]) != quantity(mining["scryptDifficulty"])):
                raise ValueError("Mining difficulty disagrees with the canonical header")
            equivalent = reward_difficulty(sha_diff, quantity(sha["count"]), quantity(scrypt["count"]))
            if qi_block_reward_qits(equivalent, height) // REWARD_SLOTS != raw_qi:
                raise ValueError("QI reward RPC disagrees with the same-head consensus cross-check")
    except KeyError as exc:
        raise ValueError(f"Missing consensus telemetry field {exc.args[0]}") from None
    except TypeError:
        raise ValueError("Malformed canonical header or mining info") from None
    canonical_method = ("quai_getBlockByNumber" if snapshot.get("canonical_method") == "quai_getBlockByNumber"
                        else "quai_getHeaderByNumber")
    return quai, qi, {
        "source": f"quai_getMiningInfo + {canonical_method}",
        "snapshot_timestamp": utc_stamp(observed), "snapshot_age_seconds": now - observed,
        "head_timestamp": utc_stamp(head_time), "head_age_seconds": now - head_time,
        "height": height, "block_hash": head_hash, "parent_hash": block_hash(header["parentHash"]),
        "prime_terminus_height": prime, "zone_header_difficulty": zone_difficulty,
        "effective_reward_difficulty": equivalent,
        "workshare_difficulties": workshare, "algorithm": algorithm,
        "selected_workshare_difficulty": workshare.get(algorithm),
        "quai_base_slot_its": raw_quai, "qi_base_slot_qits": raw_qi,
        "quai_reward_pool_its": base_quai + 2 * fee_ema,
    }


def protocol_implied_price(quai_price, conversion):
    with localcontext() as context:
        context.prec = 100
        context.rounding = ROUND_HALF_EVEN
        return quai_price * (Decimal(conversion.output_its) / ITS_PER_QUAI)


def validate_conversion(conversion, network, now):
    if (not isinstance(conversion, ConversionQuote) or conversion.source != CONVERSION_SOURCE
            or conversion.direction != "QI_to_QUAI"
            or conversion.input_unit != "qit" or conversion.output_unit != "it"
            or type(conversion.input_qits) is not int or conversion.input_qits != QITS_PER_QI
            or type(conversion.output_its) is not int or not 0 < conversion.output_its < 2**256):
        raise ValueError("Invalid protocol conversion units or direction")
    if (type(conversion.height) is not int or conversion.height != network["height"]
            or block_hash(conversion.block_hash) != network["block_hash"]
            or type(conversion.observed_at) is not int
            or not 0 < conversion.observed_at < 253402300799
            or utc_stamp(conversion.observed_at) != network["head_timestamp"]):
        raise ValueError("Protocol conversion is incompatible with the canonical reward head")

    # Post-fork the gross conversion is total QUAI reward (including fees)
    # divided by the unrounded QI block base. When v2 counters are unavailable,
    # integer division by nine in the RPC slot bounds the true QI block base.
    min_qits = network["qi_base_slot_qits"] * REWARD_SLOTS
    max_qits = min_qits + REWARD_SLOTS - 1
    if network["effective_reward_difficulty"] is not None:
        min_qits = max_qits = qi_block_reward_qits(network["effective_reward_difficulty"], network["height"])
    numerator = network["quai_reward_pool_its"] * conversion.input_qits
    if not numerator // max_qits <= conversion.output_its <= numerator // min_qits:
        raise ValueError("Protocol conversion quote disagrees with same-head consensus rewards")

    with localcontext() as context:
        context.prec = 80
        rate = Decimal(conversion.output_its).scaleb(-18)
        context.prec = 34
        inverse = 1 / rate
    return {
        "source": conversion.source, "direction": conversion.direction,
        "input_unit": conversion.input_unit, "output_unit": conversion.output_unit,
        "input_qits": conversion.input_qits, "output_its": conversion.output_its,
        "quai_per_qi": str(rate), "qi_per_quai": str(inverse),
        "height": conversion.height, "block_hash": conversion.block_hash,
        "observed_at": network["head_timestamp"], "age_seconds": now - conversion.observed_at,
        "basis": "gross_pre_slippage",
    }


def assess_profitability(snapshot, market, now, *, algorithm=None, max_age=180,
                         price_max_age=DEFAULT_PRICE_AGE, details=None):
    report = {} if details is None else details
    report.update(model=MODEL, provisional=True, calculated_at=utc_stamp(now),
                  basis="One equally qualifying included slot at the current head, before payout adjustments",
                  realized_earnings_validated=False)
    quai, qi, network = network_inputs(snapshot, now, max_age, algorithm)
    report.update(network, quai_reward=str(quai), qi_reward=str(qi))
    price_details = report.setdefault("prices", {})
    qp, ip = validate_prices(market, now, price_max_age, observation=price_details)
    price_details.update(quai=str(qp), qi=str(ip), qi_price_kind="operator_supplied")
    if market.conversion is not None:
        price_details.update(qi_price_kind="protocol_implied_price",
                             conversion=validate_conversion(market.conversion, network, now))
        if ip != protocol_implied_price(qp, market.conversion):
            raise ValueError("QI implied price disagrees with the protocol conversion")
    asset, advantage, qv, iv = compare_slots(quai, qi, qp, ip)
    with localcontext() as context:
        context.prec = 34
        ratio = quai / qi
        context.rounding = ROUND_FLOOR
        advantage = +advantage
    report.update(quai_value=str(qv), qi_value=str(iv), break_even_qi_quai=str(ratio),
                  preferred_asset=asset, advantage_pct=str(advantage))
    return report


def add_market_arguments(parser):
    parser.add_argument("--quai-price", help="Quote-currency price per whole QUAI")
    parser.add_argument("--qi-price", help="Quote-currency price per whole QI")
    parser.add_argument("--quote", help="Common quote currency for both prices")
    parser.add_argument("--price-observed-at", help="RFC3339 timestamp of the price observation")
    parser.add_argument("--price-source", default="operator", help="Label for the price source")
    parser.add_argument("--price-max-age", type=float, default=DEFAULT_PRICE_AGE)


def operator_provider(args):
    return OperatorPrices(MarketPrices(args.quai_price, args.qi_price, args.quote,
                                       args.price_observed_at, args.price_source))
