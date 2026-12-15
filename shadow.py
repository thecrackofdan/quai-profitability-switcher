#!/usr/bin/env python3
"""Periodically evaluate provisional QUAI/QI reward values in shadow mode."""

import argparse
import json
import sqlite3
import time
from datetime import datetime, timezone
from math import ceil, isfinite
from pathlib import Path
from threading import TIMEOUT_MAX

from collect import collect_snapshot, save_snapshot
from decision import DecisionEngine
from inventory import poll_inventory
from persistent import DEFAULT_DB, check_device, evaluate, load_anchor, record_switch
from market_prices import add_provider_arguments, select_provider
from profitability import DEFAULT_PRICE_AGE, DIFFICULTY_FIELDS, MODEL, MarketPrices


def log(event):
    print(json.dumps(event, allow_nan=False), flush=True)


def poll(db_path, quai_price, qi_price, current, policy, max_age, snapshot_output,
         rpc_port=9200, stats_port=3336, *, reset_streak=False, clock=time.time,
         market=None, algorithm=None, device=None, price_max_age=DEFAULT_PRICE_AGE,
         price_provider=None, pricing_error=None, snapshot_provider=None,
         monitor_only=False, network_context=None):
    snapshot = None
    error = None
    protocol = market is not None or price_provider is not None or pricing_error is not None
    try:
        if snapshot_provider is not None:
            snapshot = snapshot_provider.snapshot(anchor_height=load_anchor(db_path, device, network_context=network_context))
        elif not protocol:
            snapshot = collect_snapshot(rpc_port, stats_port)
        else:
            snapshot = collect_snapshot(rpc_port, stats_port, anchor_height=load_anchor(db_path, device))
        if snapshot_output is not None:
            save_snapshot(snapshot, snapshot_output)
    except (OSError, sqlite3.Error, ValueError, RecursionError) as exc:
        error = f"Collection failed ({type(exc).__name__}): {exc}"

    if protocol and market is None:
        if error is None:
            if pricing_error is not None:
                error = f"Pricing unavailable. {pricing_error}"
            else:
                try:
                    market = price_provider.prices(snapshot)
                except (OSError, ValueError, ArithmeticError, RecursionError) as exc:
                    error = f"Pricing unavailable. {exc}"
        if market is None:
            # Persist the failed observation in the protocol context and break its streak.
            market = MarketPrices(None, None, None, None, "unavailable")

    now = clock()
    event = {
        "event": "decision",
        "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "mode": "shadow",
        "provisional": True,
        "model": MODEL if market is not None else "reward_slot_value",
        "algorithm": algorithm,
        "device": device,
        "current_asset": current,
        "quai_price": quai_price,
        "qi_price": qi_price,
        "height": snapshot["block_height"] if snapshot else None,
        "snapshot_timestamp": snapshot["timestamp"] if snapshot else None,
        "head_timestamp": snapshot.get("head_timestamp") if snapshot else None,
        "workers_connected": snapshot["pool"]["workersConnected"] if snapshot else None,
        "policy": {**policy, "max_age": max_age},
    }
    details = {}
    try:
        action, reason, preferred, advantage, count = evaluate(
            db_path, snapshot, quai_price, qi_price, current, now,
            policy=policy, max_age=max_age, input_error=error, reset_streak=reset_streak,
            market=market, algorithm=algorithm, device=device, price_max_age=price_max_age, details=details,
            monitor_only=monitor_only, network_context=network_context,
        )
        persisted = True
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, RecursionError) as exc:
        action, reason = "HOLD", f"Persistence unavailable ({type(exc).__name__}): {exc}"
        preferred = advantage = count = None
        persisted = False
    event.update(action=action, reason=reason, preferred_asset=preferred,
                 advantage_pct=str(advantage) if advantage is not None else None,
                 consecutive=count, persisted=persisted,
                 recommended_asset=preferred if action == "RECOMMEND" else None)
    if persisted:
        event.update(details)
    return event


def run_periodic(run_poll, interval, *, once=False, monotonic=time.monotonic,
                 sleep=time.sleep, emit=log):
    next_poll = monotonic()
    reset_streak = False
    while True:
        event = run_poll(reset_streak)
        emit(event)
        reset_streak = not event["persisted"]
        if once:
            return 1 if reset_streak else 0

        next_poll += interval
        now = monotonic()
        if next_poll < now:
            # Skip elapsed slots instead of making several observations back-to-back.
            skipped = ceil((now - next_poll) / interval)
            next_poll += skipped * interval
            reset_streak = True
        sleep(max(0, next_poll - now))


def port_number(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Port must be in 1..65535")
    return port


def main(*, default_once=False):
    parser = argparse.ArgumentParser(description=__doc__)
    add_provider_arguments(parser)
    parser.add_argument("--algorithm", choices=DIFFICULTY_FIELDS)
    parser.add_argument("--device", help="Optional stable device label or inventory pseudonym")
    parser.add_argument("--current", choices=["QUAI", "QI"], required=True,
                        help="Operator-reported current payout asset")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--snapshot-output", type=Path, help="Optionally publish the latest snapshot")
    parser.add_argument("--rpc-port", type=port_number, default=9200)
    parser.add_argument("--stats-port", type=port_number, default=3336)
    parser.add_argument("--interval", type=float, default=60, help="Polling interval in seconds")
    parser.add_argument("--max-age", type=float, default=180, help="Maximum snapshot age in seconds")
    parser.add_argument("--max-poll-gap", type=float,
                        help="Reset after a larger gap in seconds (default 1.5 × interval)")
    parser.add_argument("--threshold", default="7.5",
                        help="Minimum slot-value advantage in percent")
    parser.add_argument("--sustain-seconds", type=float, default=900)
    parser.add_argument("--min-polls", type=int, default=5)
    parser.add_argument("--cooldown-seconds", type=float, default=1800)
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--once", action="store_true", help="Evaluate one poll and exit")
    run_mode.add_argument("--record-switch", action="store_true",
                          help="Record an already completed payout change in SQLite and exit")
    args = parser.parse_args()

    if any(not isfinite(n) or n <= 0 for n in (args.interval, args.max_age, args.price_max_age)):
        parser.error("Interval and age limits must be finite and positive")
    if args.device and args.algorithm is None and not args.record_switch:
        parser.error("--device requires --algorithm for evaluation")
    if args.interval >= TIMEOUT_MAX:
        parser.error("Interval exceeds the system timer range")
    policy = {
        "threshold": args.threshold,
        "sustain_seconds": args.sustain_seconds,
        "min_polls": args.min_polls,
        "cooldown_seconds": args.cooldown_seconds,
        "max_poll_gap": args.interval * 1.5 if args.max_poll_gap is None else args.max_poll_gap,
    }
    try:
        DecisionEngine(**policy)
        check_device(args.device)
        if args.snapshot_output is not None:
            output = args.snapshot_output.resolve()
            db = args.db.resolve()
            if output in (db, *(Path(str(db) + suffix)
                                for suffix in ("-journal", "-wal", "-shm"))):
                raise ValueError("Snapshot output conflicts with SQLite files")
            if output.exists() and db.exists() and output.samefile(db):
                raise ValueError("Snapshot output conflicts with the SQLite database")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    if args.record_switch:
        try:
            stamp = record_switch(args.db, args.current, device=args.device)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, RecursionError) as exc:
            log({"event": "switch_report_failed", "mode": "shadow", "reason": str(exc)})
            return 1
        log({"event": "switch_report_recorded", "mode": "shadow",
             "current_asset": args.current, "device": args.device,
             "timestamp": datetime.fromtimestamp(stamp, timezone.utc).isoformat()})
        return 0

    price_provider = None
    pricing_error = None
    try:
        price_provider = select_provider(args)
    except ValueError as exc:
        pricing_error = str(exc)

    def run_poll(reset_streak):
        event = poll(args.db, args.quai_price, args.qi_price, args.current,
                     policy, args.max_age, args.snapshot_output, args.rpc_port, args.stats_port,
                     reset_streak=reset_streak, price_provider=price_provider, pricing_error=pricing_error,
                     algorithm=args.algorithm, device=args.device, price_max_age=args.price_max_age)
        try:
            workers = poll_inventory(args.db, args.stats_port)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError,
                ArithmeticError, RecursionError) as exc:
            workers = {"status": "unavailable",
                       "reason": f"Could not record inventory ({type(exc).__name__})"}
        event["worker_inventory"] = {**workers, "asic_configuration_verification": "unverified"}
        return event

    try:
        return run_periodic(run_poll, args.interval, once=args.once or default_once)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
