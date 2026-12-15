#!/usr/bin/env python3
"""Provisional comparison of the two RPC reward slots."""

import argparse
import json
import time
from decimal import Decimal, ROUND_FLOOR, localcontext
from datetime import datetime
from math import isfinite

from collect import OUT, quantity


def reward_slots(snapshot, now, max_age):
    if not isfinite(max_age) or max_age <= 0:
        raise ValueError("Maximum age must be finite and positive")
    if not isinstance(snapshot, dict):
        raise ValueError("Missing or invalid snapshot")
    try:
        stamp = datetime.fromisoformat(snapshot["timestamp"])
        if stamp.utcoffset() is None:
            raise ValueError("Snapshot timestamp requires a timezone")
        timestamp = stamp.timestamp()
        if not 0 <= now - timestamp <= max_age:
            raise ValueError("Stale or future snapshot timestamp")
        if "head_timestamp" in snapshot:
            head = snapshot["head_timestamp"]
            if type(head) is not int or head <= 0:
                raise ValueError("Invalid chain head timestamp")
            if not 0 <= now - head <= max_age:
                raise ValueError("Stale or future chain head timestamp")
        height = snapshot["block_height"]
        if type(height) is not int or not 0 < height < 2**63:
            raise ValueError("Invalid block height")
        mining = snapshot["mining"]
        if quantity(mining["blockNumber"]) != height:
            raise ValueError("Snapshot block-height mismatch")
        quai = quantity(mining["workshareReward"])
        qi = quantity(mining["qiWorkshareReward"])
        if min(quai, qi) <= 0:
            raise ValueError("Reward slots must be positive")
    except KeyError as exc:
        raise ValueError(f"Snapshot missing field {exc.args[0]}") from None
    except TypeError:
        raise ValueError("Malformed snapshot timestamp or mining data") from None

    with localcontext() as context:
        context.prec = 80  # Exact conversion of uint256 base-unit quantities.
        return height, timestamp, Decimal(quai).scaleb(-18), Decimal(qi).scaleb(-3)


def parse_price(value):
    if value is None:
        raise ValueError("Both operator prices are required")
    try:
        price = Decimal(str(value))
    except ArithmeticError:
        raise ValueError("Prices must be finite positive decimals") from None
    if not price.is_finite() or price <= 0:
        raise ValueError("Prices must be finite positive decimals")
    if not -100 <= price.adjusted() <= 100 or len(price.as_tuple().digits) > 100:
        raise ValueError("Price magnitude or precision is outside supported bounds")
    return price


def compare_slots(quai, qi, quai_price, qi_price):
    with localcontext() as context:
        context.prec = 180  # Exact slot values before the percentage division.
        quai_value = quai * quai_price
        qi_value = qi * qi_price
        if quai_value == qi_value:
            return None, Decimal(0), quai_value, qi_value
        preferred = "QUAI" if quai_value > qi_value else "QI"
        lower, higher = sorted((quai_value, qi_value))
        # Round the ratio down so decimal rounding cannot clear a decision threshold.
        context.prec = 600
        context.rounding = ROUND_FLOOR
        advantage = (higher - lower) * 100 / lower
        return preferred, advantage, quai_value, qi_value


def main():
    from collect import collect_network, decode_telemetry
    from market_prices import add_provider_arguments, select_provider
    from profitability import DIFFICULTY_FIELDS, MODEL, assess_profitability

    parser = argparse.ArgumentParser(description="Read-only comparison of gross Polaris reward slots")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--snapshot", type=type(OUT), default=OUT)
    sources.add_argument("--live", action="store_true", help="Read the node without writing a snapshot")
    parser.add_argument("--rpc-port", type=int, default=9200)
    parser.add_argument("--algorithm", choices=DIFFICULTY_FIELDS)
    parser.add_argument("--threshold", default="7.5")
    parser.add_argument("--max-age", type=float, default=180)
    add_provider_arguments(parser)
    args = parser.parse_args()
    if not 1 <= args.rpc_port <= 65535:
        parser.error("RPC port must be in 1..65535")
    result = {"mode": "comparison", "model": MODEL, "provisional": True, "action": "HOLD"}
    try:
        try:
            threshold = Decimal(args.threshold)
        except ArithmeticError:
            raise ValueError("Invalid threshold") from None
        if not threshold.is_finite() or threshold < 0:
            raise ValueError("Invalid threshold")
        provider = select_provider(args, live=args.live)
        if args.live:
            try:
                snapshot = collect_network(args.rpc_port)
            except (OSError, ValueError) as exc:
                raise ValueError(f"Local node telemetry unavailable. {exc}") from None
        else:
            snapshot = decode_telemetry(args.snapshot.read_bytes())
        market = provider.prices(snapshot)
        report = assess_profitability(snapshot, market, time.time(),
                                      algorithm=args.algorithm, max_age=args.max_age,
                                      price_max_age=args.price_max_age, details=result)
        if report["preferred_asset"] is None:
            result["reason"] = "Reward slot values are tied"
        elif Decimal(report["advantage_pct"]) < threshold:
            result["reason"] = "Advantage below threshold"
        else:
            result["reason"] = "Snapshot comparison only. Sustained evaluation requires shadow.py"
    except (OSError, ValueError, ArithmeticError, RecursionError) as exc:
        result["reason"] = str(exc)
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
