#!/usr/bin/env python3
"""Read-only Stratum observations and SQLite miner inventory."""

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path

from collect import fetch
from persistent import DEFAULT_DB

ALGORITHMS = {"sha256", "scrypt", "kawpow"}
ADDRESS = re.compile(r"(?:0[xX])?([0-9a-fA-F]{40})")
GO_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,9})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)
WORKER_ENDPOINT = "/api/pool/workers"
DEFAULT_SHARE_AGE = 300
DEFAULT_INVENTORY_AGE = 180
IDENTITY_CHANGE_WINDOW = 180


class DuplicateWorker(ValueError):
    pass


def address_bytes(value):
    match = ADDRESS.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("address must contain exactly 20 hexadecimal bytes")
    raw = bytes.fromhex(match[1])
    if not any(raw[1:]):
        raise ValueError("address is a zone zero-address sentinel")
    return raw


def classify_address(value):
    return ledger(address_bytes(value))


def ledger(raw):
    # common/address.go and common/internal_address.go use bit 7 of byte 1.
    return "QI" if raw[1] & 0x80 else "QUAI"


def parse_time(value, field, now, *, nullable=False):
    if nullable and value == "0001-01-01T00:00:00Z":
        return None
    if not isinstance(value, str) or not GO_TIME.fullmatch(value):
        raise ValueError(f"{field} must be a Go RFC3339 timestamp")
    try:
        stamp = datetime.fromisoformat(value)
        timestamp = stamp.timestamp()
        if not 0 < timestamp <= now:
            raise ValueError
        return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        raise ValueError(f"{field} is invalid or in the future") from None


def parse_workers(payload, now):
    if not isinstance(payload, list):
        raise ValueError("expected a JSON array of workers")
    workers = {}
    for index, row in enumerate(payload):
        try:
            if not isinstance(row, dict):
                raise ValueError("expected a worker object")
            name = row.get("workerName")
            if not isinstance(name, str):
                raise ValueError("workerName must be a string")
            try:
                name.encode("utf-8")
            except UnicodeError:
                raise ValueError("invalid workerName encoding") from None
            algorithm = row.get("algorithm")
            if not isinstance(algorithm, str) or algorithm not in ALGORITHMS:
                raise ValueError("unsupported algorithm identifier")
            raw = address_bytes(row.get("address"))
            address = "0x" + raw.hex()
            connected = row.get("isConnected")
            if type(connected) is not bool:
                raise ValueError("isConnected must be boolean")
            hashrate = row.get("hashrate")
            if type(hashrate) not in (int, float) or not 0 <= hashrate <= sys.float_info.max:
                raise ValueError("hashrate must be finite and nonnegative")
            counters = {}
            for field, key in (("sharesValid", "shares_valid"), ("sharesStale", "shares_stale"),
                               ("sharesInvalid", "shares_invalid")):
                count = row.get(field)
                if type(count) is not int or not 0 <= count < 2**64:
                    raise ValueError(f"{field} must be a uint64 counter")
                counters[key] = count
            connected_at = parse_time(row.get("connectedAt"), "connectedAt", now)
            last_share = parse_time(row.get("lastShareAt"), "lastShareAt", now, nullable=True)
        except ValueError as exc:
            raise ValueError(f"Worker row {index}: {exc}") from None

        key = (algorithm, name, address)
        if key in workers:
            raise DuplicateWorker(f"Worker row {index}: duplicate algorithm, name and address")
        workers[key] = {
            "algorithm": algorithm, "worker_name": name,
            "stratum_authorized_address": address, "stratum_authorized_ledger": ledger(raw),
            "connection_state": "connected" if connected else "disconnected",
            "last_reported_is_connected": connected,
            "connected_at": connected_at, "last_share_at": last_share,
            "hashrate_hs": hashrate, **counters,
        }
    return workers


def inventory_rows(conn):
    return {
        (algorithm, name, address): json.loads(payload)
        for algorithm, name, address, payload in conn.execute(
            "SELECT algorithm, worker_name, address, payload FROM worker_inventory"
        )
    }


def update_workers(conn, workers, now):
    prior = inventory_rows(conn)
    departed = prior.keys() - workers.keys()
    old_names = defaultdict(set)
    old_bindings = defaultdict(set)
    for key in departed:
        algorithm, name, address = key
        if now - prior[key]["last_seen_at"] <= IDENTITY_CHANGE_WINDOW:
            if name not in ("", "default"):
                old_names[name].add((algorithm, address))
            old_bindings[algorithm, address].add(name)
    name_counts = Counter(name for _, name, _ in workers if name)

    for key, row in workers.items():
        algorithm, name, address = key
        previous = prior.get(key)
        flags = set(previous["possible_identity_changes"] if previous else ())
        if previous is None or previous["connection_state"] != "connected":
            bindings = old_names.get(name, ())
            if any(old_algorithm == algorithm and old_address != address
                   for old_algorithm, old_address in bindings):
                flags.add("possible_payout_address_change")
            if any(old_algorithm != algorithm and old_address == address
                   for old_algorithm, old_address in bindings):
                flags.add("possible_algorithm_change")
            if any(old_algorithm != algorithm and old_address != address
                   for old_algorithm, old_address in bindings):
                flags.add("possible_algorithm_and_address_change")
            if old_bindings.get((algorithm, address)):
                flags.add("possible_worker_name_change")

        reconnected = (previous is not None and row["connection_state"] == "connected"
                       and (previous["connection_state"] != "connected"
                            or previous["connected_at"] != row["connected_at"]))
        row.update(first_seen_at=previous["first_seen_at"] if previous else now,
                   last_seen_at=now,
                   reconnects_observed=(previous["reconnects_observed"] if previous else 0)
                   + int(reconnected),
                   possible_identity_changes=sorted(flags),
                   ambiguous_worker_name=name_counts[name] > 1)

    for key in departed:
        row = prior[key]
        if row["connection_state"] != "missing":
            workers[key] = {**row, "connection_state": "missing", "ambiguous_worker_name": False}

    conn.executemany("""
        INSERT INTO worker_inventory (algorithm, worker_name, address, payload)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (algorithm, worker_name, address) DO UPDATE SET payload=excluded.payload
    """, ((*key, json.dumps(row, allow_nan=False)) for key, row in workers.items()))


def record_inventory(db_path, payload, *, now, sample_start=None, sample_error=None):
    """Persist a complete sample or record its failure without changing worker rows."""
    started = now if sample_start is None else sample_start
    if not isfinite(now) or not isfinite(started) or not 0 < started <= now:
        raise ValueError("Invalid inventory sample clock")
    status, reason, workers = "ok", None, None
    if sample_error is not None:
        status, reason = sample_error
    else:
        try:
            workers = parse_workers(payload, now)
        except DuplicateWorker as exc:
            status, reason = "duplicate", str(exc)
        except ValueError as exc:
            status, reason = "malformed", str(exc)

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=10, isolation_level=None)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS worker_inventory (
                algorithm TEXT NOT NULL,
                worker_name TEXT NOT NULL,
                address TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (algorithm, worker_name, address)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS worker_inventory_status (
                id INTEGER PRIMARY KEY CHECK (id=1),
                sample_start REAL NOT NULL,
                last_attempt_at REAL NOT NULL,
                last_success_at REAL,
                status TEXT NOT NULL,
                reason TEXT
            )
        """)
        saved = conn.execute("""
            SELECT sample_start, last_attempt_at, last_success_at
            FROM worker_inventory_status WHERE id=1
        """).fetchone()
        last_success = saved[2] if saved else None
        if saved and (started <= saved[0] or now <= saved[1]):
            return {"status": "out_of_order", "reason": "Inventory sample is older or repeated",
                    "last_success_at": last_success}
        connected_ledgers = None
        if workers is not None:
            connected_ledgers = dict(Counter(
                row["stratum_authorized_ledger"] for row in workers.values()
                if row["connection_state"] == "connected"
            ))
            update_workers(conn, workers, now)
            last_success = now
        conn.execute("""
            INSERT INTO worker_inventory_status VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET sample_start=excluded.sample_start,
                last_attempt_at=excluded.last_attempt_at, last_success_at=excluded.last_success_at,
                status=excluded.status, reason=excluded.reason
        """, (started, now, last_success, status, reason))
    return {"status": status, "reason": reason, "last_success_at": last_success,
            "stratum_connected_by_ledger": connected_ledgers}


def poll_inventory(db_path, port=3336, *, clock=time.time):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Worker statistics port must be in 1..65535")
    started = clock()
    payload, error = None, None
    try:
        payload = fetch(f"http://127.0.0.1:{port}{WORKER_ENDPOINT}")
    except OSError as exc:
        error = ("unavailable", f"Worker telemetry request failed ({type(exc).__name__})")
    except (ValueError, RecursionError) as exc:
        # Do not log response bodies or identity strings from malformed input.
        error = ("malformed", f"Invalid worker telemetry JSON ({type(exc).__name__})")
    return record_inventory(db_path, payload, now=clock(), sample_start=started,
                            sample_error=error)


def share_state(row, now, share_age):
    if row["connection_state"] != "connected":
        return "unknown"
    connected = datetime.fromisoformat(row["connected_at"]).timestamp()
    last_share = row["last_share_at"]
    share = datetime.fromisoformat(last_share).timestamp() if last_share else None
    if now < connected or (share is not None and now < share):
        return "unknown"
    if now - max(connected, share if share is not None else connected) > share_age:
        return "stale"
    if share is None or share < connected:
        return "awaiting_first_share"
    return "recent"


def read_inventory(db_path, *, now=None, max_age=DEFAULT_INVENTORY_AGE,
                   share_age=DEFAULT_SHARE_AGE):
    now = time.time() if now is None else now
    result = {"status": "uninitialized", "reason": None, "last_attempt_at": None,
              "last_success_at": None, "data_stale": True, "workers": [],
              "asic_configuration_verification": "unverified"}
    db_path = Path(db_path)
    if not db_path.exists():
        return result
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if not conn.execute("""
            SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_inventory_status'
        """).fetchone():
            return result
        row = conn.execute("""
            SELECT last_attempt_at, last_success_at, status, reason
            FROM worker_inventory_status WHERE id=1
        """).fetchone()
        if row is None:
            return result
        attempt, success, status, reason = row
        data_stale = success is None or not 0 <= now - success <= max_age
        if data_stale and status == "ok":
            status, reason = "stale", "Last successful inventory sample is outside the freshness window"
        workers = inventory_rows(conn)

    for key in sorted(workers):
        worker = workers[key]
        flags = list(worker.pop("possible_identity_changes"))
        if worker.pop("ambiguous_worker_name"):
            flags.append("ambiguous_worker_name")
        worker.update(identity_flags=flags,
                      share_state=share_state(worker, now, share_age),
                      asic_configuration_verification="unverified")
        result["workers"].append(worker)
    result.update(status=status, reason=reason, last_attempt_at=attempt, last_success_at=success,
                  data_stale=data_stale)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["status"])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--max-age", type=float, default=DEFAULT_INVENTORY_AGE)
    parser.add_argument("--share-age", type=float, default=DEFAULT_SHARE_AGE)
    args = parser.parse_args()
    if any(not isfinite(age) or age <= 0 for age in (args.max_age, args.share_age)):
        parser.error("Age limits must be finite and positive")
    try:
        result = read_inventory(args.db, max_age=args.max_age, share_age=args.share_age)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "unavailable", "reason": str(exc),
                          "asic_configuration_verification": "unverified"}))
        return 1
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
