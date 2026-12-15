#!/usr/bin/env python3
"""SQLite-backed provisional reward-slot evaluation."""

import json
import re
import sqlite3
import time
from contextlib import contextmanager, closing
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from math import isfinite
from pathlib import Path

from collect import ROOT
from compare import compare_slots, parse_price, reward_slots
from decision import ASSETS, DecisionEngine, DecisionState
from profitability import (DEFAULT_PRICE_AGE, MODEL, assess_profitability, block_hash)

DEFAULT_DB = ROOT / "data" / "controller.sqlite3"


@contextmanager
def transaction(db_path):
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=10, isolation_level=None)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS controller_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                payload TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS observations (
                timestamp REAL,
                height INTEGER,
                current_asset TEXT,
                preferred_asset TEXT,
                advantage_pct TEXT,
                action TEXT,
                reason TEXT,
                provisional INTEGER CHECK (provisional = 1)
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(observations)")}
        if "provisional" not in columns:
            conn.execute("ALTER TABLE observations ADD COLUMN provisional INTEGER CHECK (provisional = 1)")
        yield conn


def state_row(conn, device):
    if device is None:
        return conn.execute("SELECT payload FROM controller_state WHERE id=1").fetchone()
    return conn.execute("SELECT payload FROM device_profitability_state WHERE device=?", (device,)).fetchone()


def check_device(device):
    if device is not None and (not isinstance(device, str)
                               or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", device)):
        raise ValueError("Invalid profitability device context")


def ensure_device_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS device_profitability_state (
                    device TEXT PRIMARY KEY, payload TEXT NOT NULL)""")


def load_anchor(db_path, device=None, *, network_context=None):
    """Read the latest saved head without initializing or updating the database."""
    check_device(device)
    path = Path(db_path)
    if not path.exists():
        return None
    table = "controller_state" if device is None else "device_profitability_state"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return None
        row = state_row(conn, device)
        saved = json.loads(row[0]) if row else {}
    return (saved.get("last_height")
            if saved.get("last_hash") and (network_context is None or saved.get("network_context") == network_context)
            else None)


def load_state(conn, engine, device=None):
    row = state_row(conn, device)
    saved = json.loads(row[0]) if row else {}
    if row:
        engine.state = DecisionState(**saved["engine"])
        state = engine.state
        times = (state.candidate_since, state.last_observation, state.last_switch,
                 saved.get("last_snapshot_timestamp"))
        height = saved.get("last_height")
        if saved.get("last_hash") is not None:
            block_hash(saved["last_hash"])
            if height is None:
                raise ValueError("Saved canonical hash has no height")
        if (any(n is not None and (type(n) not in (int, float) or not isfinite(n))
                for n in times)
                or type(state.consecutive) is not int or state.consecutive < 0
                or (height is not None and (type(height) is not int or height <= 0))
                or (state.candidate is None and
                    (state.candidate_since is not None or state.consecutive != 0))
                or (state.candidate is not None and
                    (state.candidate not in ASSETS or state.candidate_since is None
                     or state.last_observation is None
                     or state.candidate_since > state.last_observation
                     or state.consecutive == 0))):
            raise ValueError("Invalid persisted decision state")
    return saved


def save_state(conn, saved, engine, device=None):
    saved["engine"] = asdict(engine.state)
    payload = json.dumps(saved, allow_nan=False)
    if device is not None:
        conn.execute("""
            INSERT INTO device_profitability_state (device, payload) VALUES (?, ?)
            ON CONFLICT(device) DO UPDATE SET payload=excluded.payload
        """, (device, payload))
    else:
        conn.execute("""
            INSERT INTO controller_state (id, payload) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET payload=excluded.payload
        """, (payload,))


def check_head(saved, snapshot, report, stamp):
    height, head = report["height"], report["block_hash"]
    last_height, last_hash = saved.get("last_height"), saved.get("last_hash")
    if last_hash is None:
        return
    if height == last_height and head == last_hash:
        raise ValueError("No new block since prior observation")
    if head == last_hash:
        raise ValueError("Canonical head hash is inconsistent with its height")
    reorg = height <= last_height
    if height == last_height + 1:
        reorg = report["parent_hash"] != last_hash
    elif height > last_height:
        proof = snapshot.get("chain_anchor")
        if not isinstance(proof, dict) or proof.get("height") != last_height:
            raise ValueError("Missing canonical proof for the previous evaluated head")
        reorg = block_hash(proof.get("hash")) != last_hash
    if reorg:
        saved.update(last_height=height, last_hash=head, last_snapshot_timestamp=stamp)
        raise ValueError("Canonical reorganization or rollback detected. Restarting the qualifying streak")


def save_protocol_observation(conn, device, now, report):
    conn.execute("""CREATE TABLE IF NOT EXISTS profitability_observations (
                    id INTEGER PRIMARY KEY, device TEXT, timestamp REAL, payload TEXT NOT NULL)""")
    conn.execute("INSERT INTO profitability_observations (device, timestamp, payload) VALUES (?, ?, ?)",
                 (device, now if isfinite(now) else None, json.dumps(report, allow_nan=False)))


def evaluate(db_path, snapshot, quai_price, qi_price, current, now=None, *,
             policy=None, max_age=180, input_error=None, reset_streak=False,
             market=None, algorithm=None, device=None, price_max_age=DEFAULT_PRICE_AGE, details=None,
             monitor_only=False, network_context=None):
    check_device(device)
    if device is not None and market is None:
        raise ValueError("A device evaluation requires protocol market inputs")
    now = time.time() if now is None else float(now)
    settings = {"max_poll_gap": 90}
    settings.update(policy or {})
    engine = DecisionEngine(**settings)
    policy_key = [str(engine.threshold), engine.sustain_seconds, engine.min_polls,
                  engine.cooldown_seconds, engine.max_poll_gap, max_age]

    if market is not None:
        policy_key += [MODEL, algorithm, price_max_age]
    if engine.tolerance:
        policy_key.append({"tolerance": str(engine.tolerance)})
    with transaction(db_path) as conn:
        if device is not None:
            ensure_device_table(conn)
        saved = load_state(conn, engine, device)
        if network_context is not None and saved.get("network_context") != network_context:
            for key in ("last_hash", "last_height", "last_snapshot_timestamp", "market_observed_at"):
                saved.pop(key, None)
            engine._reset()
            saved["network_context"] = network_context
        preferred = advantage = height = None
        report = {"model": MODEL, "provisional": True, "algorithm": algorithm}
        evaluation_valid = False
        try:
            if not isfinite(now):
                raise ValueError("Invalid observation time")
            last_observation = engine.state.last_observation
            if last_observation is not None and now <= last_observation:
                raise ValueError("Non-increasing observation time")
            if input_error:
                raise ValueError(input_error)
            if current not in ASSETS:
                raise ValueError("Current asset must be QUAI or QI")

            automatic = False
            price_stamp = None
            if market is None:
                qp, ip = parse_price(quai_price), parse_price(qi_price)
                height, stamp, quai, qi = reward_slots(snapshot, now, max_age)
                price_identity = None
            else:
                report = assess_profitability(snapshot, market, now, algorithm=algorithm,
                                              max_age=max_age, price_max_age=price_max_age, details=report)
                pair = report["prices"]
                qp, ip = parse_price(pair["quai"]), parse_price(pair["qi"])
                height = report["height"]
                stamp = datetime.fromisoformat(report["snapshot_timestamp"]).timestamp()
                automatic = pair["qi_price_kind"] == "protocol_implied_price"
                price_identity = [pair["source"], pair["quote_currency"]]
                if automatic:
                    price_identity += [pair["qi_price_kind"], pair["conversion"]["source"]]
                    price_stamp = datetime.fromisoformat(pair["observed_at"]).timestamp()

            price_key = [str(qp), str(ip)]
            old_prices = saved.get("price_key")
            same_source = saved.get("price_identity") == price_identity
            if automatic and same_source and saved.get("market_observed_at") is not None:
                old_stamp = saved["market_observed_at"]
                if price_stamp < old_stamp or (price_stamp == old_stamp and parse_price(old_prices[0]) != qp):
                    raise ValueError("Market observation contradicts the previously evaluated source timestamp")
            same_prices = old_prices is not None and [parse_price(n) for n in old_prices] == [qp, ip]
            # A live source may change values while remaining above threshold. Manual
            # edits still reset the streak, as do source changes and any HOLD due to bad data.
            if (reset_streak or (not automatic and not same_prices) or saved.get("current_asset") != current
                    or saved.get("policy_key") != policy_key or not same_source):
                engine._reset()

            last_stamp = saved.get("last_snapshot_timestamp")
            if last_stamp is not None and stamp <= last_stamp:
                raise ValueError("Non-increasing snapshot timestamp")
            if market is None:
                last_height = saved.get("last_height")
                if last_height is not None and height <= last_height:
                    raise ValueError("No new block since prior observation")
                preferred, advantage, _, _ = compare_slots(quai, qi, qp, ip)
                saved.pop("last_hash", None)
            else:
                check_head(saved, snapshot, report, stamp)
                preferred, advantage = report["preferred_asset"], Decimal(report["advantage_pct"])
                saved["last_hash"] = report["block_hash"]

            if monitor_only and automatic:
                engine._reset()
                action, reason = "HOLD", "Profitability comparison is informational only. An independent QI valuation is not available."
            elif preferred is None:
                engine._reset()
                action, reason = "HOLD", "Reward slot values are tied"
            else:
                result = engine.evaluate(current, preferred, advantage, now)
                action, reason = result.action, result.reason
                if (last_observation is not None and now - last_observation > engine.max_poll_gap
                        and engine.state.consecutive == 1):
                    reason = f"Poll gap exceeded {engine.max_poll_gap:g}s. {reason}"
            saved.update(last_height=height, last_snapshot_timestamp=stamp,
                         price_key=price_key, price_identity=price_identity, market_observed_at=price_stamp,
                         current_asset=current, policy_key=policy_key)
            evaluation_valid = True
        except (ValueError, ArithmeticError) as exc:
            engine._reset()
            action, reason = "HOLD", str(exc)

        if isfinite(now) and (engine.state.last_observation is None
                              or now > engine.state.last_observation):
            engine.state.last_observation = now
        save_state(conn, saved, engine, device)
        if market is not None:
            report.update(action=action, reason=reason, current_asset=current, device=device,
                          recommended_asset=preferred if action == "RECOMMEND" else None,
                          consecutive=engine.state.consecutive, evaluation_valid=evaluation_valid,
                          threshold_pct=str(engine.threshold), tolerance_pct=str(engine.tolerance),
                          min_polls=engine.min_polls, network_context=network_context,
                          sustain_remaining=max(0, engine.sustain_seconds - (now - engine.state.candidate_since))
                          if engine.state.candidate_since is not None else None,
                          last_switch=engine.state.last_switch,
                          cooldown_remaining=max(0, engine.cooldown_seconds - (now - engine.state.last_switch))
                          if engine.state.last_switch is not None and isfinite(now) else 0)
            save_protocol_observation(conn, device, now, report)
        if device is None:
            conn.execute("""
                INSERT INTO observations (timestamp, height, current_asset, preferred_asset,
                                          advantage_pct, action, reason, provisional)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            """, (now if isfinite(now) else None, height, current, preferred,
                  str(advantage) if advantage is not None else None, action, reason))
    if market is not None and details is not None:
        details.update(report)
    return action, reason, preferred, advantage, engine.state.consecutive


def record_switch(db_path, asset, *, now=None, device=None):
    """Record an operator-confirmed payout change in local state only."""
    check_device(device)
    now = time.time() if now is None else float(now)
    with transaction(db_path) as conn:
        engine = DecisionEngine()
        if device is not None:
            ensure_device_table(conn)
        saved = load_state(conn, engine, device)
        if engine.state.last_observation is not None and now < engine.state.last_observation:
            raise ValueError("Switch report predates the most recent evaluation")
        engine.confirm_switch(asset, now)
        saved["current_asset"] = asset
        save_state(conn, saved, engine, device)
    return now


def main():
    from shadow import main as run_shadow

    return run_shadow(default_once=True)


if __name__ == "__main__":
    raise SystemExit(main())
