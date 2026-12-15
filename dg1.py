#!/usr/bin/env python3
"""Compare DG Home 1 read-only pool telemetry with cached Stratum observations."""

import argparse
import ipaddress
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib import error, parse, request as http

from collect import MAX_RESPONSE_BYTES, NoRedirect, finite_float, reject_constant, unique_fields
from inventory import DEFAULT_INVENTORY_AGE, DEFAULT_SHARE_AGE, address_bytes, ledger, read_inventory
from persistent import DEFAULT_DB

POOLS = "/cgi-bin/pools.cgi"
STATS = "/cgi-bin/stats.cgi"
SUPPORTED_FIRMWARE = "DG-Home1_V1.0.5"
WORKER = re.compile(r"[A-Za-z0-9_-]{1,128}")
HOST = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class Unavailable(ValueError):
    """A fixed diagnostic safe to include in the observation."""


def pool_target(url):
    if not isinstance(url, str) or not url or any(not 33 <= ord(c) <= 126 for c in url):
        raise Unavailable("Invalid Stratum URL")
    try:
        parts = parse.urlsplit(url)
        host, port = parts.hostname, parts.port
        if (parts.scheme not in ("stratum+tcp", "stratum+ssl") or not host or not port
                or parts.path or any(c in url for c in "?#@")):
            raise ValueError
        if parts.netloc.startswith("["):
            if not re.fullmatch(r"\[[0-9a-fA-F:.]+\]:[0-9]+", parts.netloc):
                raise ValueError
            host = str(ipaddress.IPv6Address(host))
        elif not HOST.fullmatch(host) or len(host) > 253:
            raise ValueError
        return parts.scheme, host, port
    except ValueError:
        raise Unavailable("Invalid or unsupported Stratum URL") from None


MANAGEMENT_FIELDS = {"address", "scheme", "auth", "user_env", "password_env"}


def check_management(device):
    address = device.get("address")
    if not isinstance(address, str) or "%" in address:
        raise ValueError("Device address must be a literal IPv4 or IPv6 address")
    try:
        address = str(ipaddress.ip_address(address))
    except ValueError:
        raise ValueError("Device address must be a literal IPv4 or IPv6 address") from None
    if device.get("scheme", "http") not in ("http", "https"):
        raise ValueError("Management scheme must be http or https")
    auth = device.get("auth", "none")
    if auth not in ("none", "basic", "digest"):
        raise ValueError("Authentication must be none, basic or digest")
    env_fields = [device.get("user_env"), device.get("password_env")]
    if auth != "none" and any(not isinstance(n, str) or not ENV_NAME.fullmatch(n)
                              for n in env_fields):
        raise ValueError("Authentication requires username and password environment references")
    if auth == "none" and any(name is not None for name in env_fields):
        raise ValueError("Credential references require explicit authentication")
    return {**device, "address": address}


def check_devices(devices):
    if not isinstance(devices, list) or not devices:
        raise ValueError("Configuration requires a nonempty array of devices")
    canonical_addresses = set()
    validated = []
    for device in devices:
        if not isinstance(device, dict) or device.keys() - (MANAGEMENT_FIELDS | {"algorithm", "pool"}):
            raise ValueError("Unexpected device configuration field")
        device = check_management(device)
        address = device["address"]
        if address in canonical_addresses:
            raise ValueError("Duplicate configured device address")
        canonical_addresses.add(address)
        if device.get("algorithm") != "scrypt":
            raise ValueError("DG Home 1 requires algorithm scrypt")
        pool_target(device.get("pool"))
        validated.append(device)
    return validated


def decode_response(response):
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise Unavailable("ASIC response exceeds size limit")
    return json.loads(body, object_pairs_hook=unique_fields,
                      parse_constant=reject_constant, parse_float=finite_float)


def urlopen_get(opener, req):
    with opener.open(req, timeout=5) as response:
        return decode_response(response)


def prepare_get(device, endpoint, *, authenticate=True):
    if endpoint not in (POOLS, STATS):
        raise ValueError("Unsupported DG Home 1 read endpoint")
    device = check_management(device)
    address = device["address"]
    host = f"[{address}]" if ":" in address else address
    base = f"{device.get('scheme', 'http')}://{host}"
    handlers = [http.ProxyHandler({}), NoRedirect()]
    auth = device.get("auth", "none")
    if authenticate and auth != "none":
        user = os.environ.get(device["user_env"])
        password = os.environ.get(device["password_env"])
        if not user or not password:
            raise Unavailable("ASIC authentication environment is incomplete")
        manager = http.HTTPPasswordMgrWithDefaultRealm()
        manager.add_password(None, base + "/", user, password)
        handler = http.HTTPDigestAuthHandler if auth == "digest" else http.HTTPBasicAuthHandler
        handlers.append(handler(manager))
    req = http.Request(base + endpoint, headers={"Accept": "application/json",
                                                "Cache-Control": "no-cache"}, method="GET")
    return http.build_opener(*handlers), req


def probe(device, endpoint):
    opener, req = prepare_get(check_devices([device])[0], endpoint)
    try:
        return urlopen_get(opener, req)
    except (IndexError, KeyError):
        raise Unavailable("Malformed ASIC HTTP authentication challenge") from None


def sample_timestamp(payload, now, max_age):
    status = payload.get("STATUS") if isinstance(payload, dict) else None
    if not isinstance(status, dict) or status.get("STATUS") != "S":
        raise Unavailable("Malformed or unsuccessful ASIC response")
    info = payload.get("INFO")
    if (isinstance(info, dict) and info.get("type") == "DG-Home1"
            and info.get("miner_version") == "DG-Home1_V1.0.4"):
        raise Unavailable("DG Home 1 V1.0.4 firmware pool verification is unsupported")
    if (not isinstance(info, dict) or info.get("type") != "DG-Home1"
            or info.get("miner_version") != SUPPORTED_FIRMWARE):
        raise Unavailable("ASIC model or firmware differs from the documented interface")
    stamp = status.get("timestamp")
    if type(stamp) is not int or not 0 < stamp <= now or now - stamp > max_age:
        raise Unavailable("ASIC response timestamp is missing, stale or in the future")
    return stamp


def parse_pools(payload):
    configured = payload.get("POOLS")
    if not isinstance(configured, list):
        raise Unavailable("Malformed ASIC pool list")
    pools = []
    seen = set()
    for row in configured:
        if not isinstance(row, dict):
            raise Unavailable("Malformed ASIC pool entry")
        index, status = row.get("index"), row.get("status")
        if type(index) is not int or index < 0 or index in seen:
            raise Unavailable("Invalid or repeated ASIC pool index")
        seen.add(index)
        # A slot with neither a destination nor a login cannot submit shares.
        # Treat an active label or malformed status as inconsistent even in an empty slot.
        if row.get("url") == "" and row.get("user") == "":
            if not isinstance(status, str) or status.strip().casefold() in ("alive", "active"):
                raise Unavailable("Empty ASIC pool slot has malformed or active status")
            continue
        if status not in ("Alive", "Standby", "Dead"):
            raise Unavailable("Unrecognized ASIC pool status")
        scheme, host, port = pool_target(row.get("url"))
        username = row.get("user")
        name = address = ledger_name = None
        if isinstance(username, str):
            parts = username.split(".")
            try:
                if len(parts) > 2 or (len(parts) == 2 and not WORKER.fullmatch(parts[1])):
                    raise ValueError
                raw = address_bytes(parts[0])
                address = "0x" + raw.hex()
                name = parts[1] if len(parts) == 2 else "default"
                ledger_name = ledger(raw)
            except ValueError:
                pass
        pools.append({
            "index": index, "pool_status": status,
            "pool_scheme": scheme, "pool_host": host, "pool_port": port,
            "worker_username": username if address is not None else None,
            "worker_name": name, "payout_address": address, "payout_ledger": ledger_name,
        })
    return pools


def read_hashrate(payload):
    stats = payload.get("STATS")
    first = stats[0] if isinstance(stats, list) and stats else None
    if not isinstance(first, dict) or first.get("rate_unit") != "MH/s":
        return None
    rate = first.get("rate_5s")
    if type(rate) not in (int, float) or not 0 <= rate <= 1e302:
        return None
    return rate * 1e6


def assess_device(device, request, clock, max_age):
    record = {"device_address": device["address"], "algorithm": device["algorithm"],
              "result": "unavailable", "reason": None, "pools": [],
              "miner_status": "unknown", "hashrate_hs": None,
              "asic_sample_timestamp": None, "hashrate_sample_timestamp": None}
    try:
        pools = request(device, POOLS)
        record["asic_sample_timestamp"] = sample_timestamp(pools, clock(), max_age)
        record["pools"] = parse_pools(pools)
    except error.HTTPError as exc:
        record["reason"] = ("ASIC authentication denied" if exc.code in (401, 403)
                            else "ASIC HTTP request failed")
        exc.close()
        return record, None
    except Unavailable as exc:
        record["reason"] = str(exc)
        return record, None
    except (OSError, HTTPException, ValueError, RecursionError):
        record["reason"] = "ASIC response unavailable or malformed"
        return record, None

    try:
        stats = request(device, STATS)
        stamp = sample_timestamp(stats, clock(), max_age)
        record["hashrate_hs"] = read_hashrate(stats)
        if record["hashrate_hs"] is not None:
            record["hashrate_sample_timestamp"] = stamp
    except error.HTTPError as exc:
        exc.close()
    except (OSError, HTTPException, ValueError, RecursionError):
        pass

    alive = [pool for pool in record["pools"] if pool["pool_status"] == "Alive"]
    if not alive:
        record.update(miner_status="no_live_pool", reason="ASIC reports no live pool")
        return record, None
    if len(alive) != 1:
        record.update(miner_status="multiple_live_pools", result="ambiguous",
                      reason="ASIC reports multiple live pools")
        return record, None
    pool = alive[0]
    record["miner_status"] = "live_pool"
    target = (pool["pool_scheme"], pool["pool_host"], pool["pool_port"])
    if target != pool_target(device["pool"]):
        record.update(result="mismatch", reason="Live ASIC pool differs from the configured Stratum target")
        return record, None
    if pool["payout_address"] is None:
        record["reason"] = "Live pool username has no supported Quai payout identity"
        return record, None
    return record, (device["algorithm"], pool["worker_name"], pool["payout_address"])


def match_stratum(key, inventory):
    if inventory["status"] == "duplicate":
        return "ambiguous", "Latest Stratum sample contains duplicate worker identities"
    if inventory["status"] != "ok" or inventory["data_stale"]:
        return "unavailable", "Current Stratum inventory is unavailable or stale"
    algorithm, name, address = key
    workers = [row for row in inventory["workers"] if row["worker_name"] == name
               and row["connection_state"] == "connected" and row["share_state"] == "recent"]
    if len(workers) > 1 or any("ambiguous_worker_name" in row["identity_flags"] for row in workers):
        return "ambiguous", "Worker name has conflicting live Stratum identities"
    if not workers:
        return "unavailable", "No recent connected Stratum worker with that name"
    row = workers[0]
    if row["algorithm"] != algorithm or row["stratum_authorized_address"] != address:
        return "mismatch", "Stratum worker algorithm or authorized address differs"
    return "verified", "ASIC live pool and payout identity agree with recent Stratum observations"


def verify(db_path, devices, *, clock=time.time, request=probe, max_age=DEFAULT_INVENTORY_AGE,
           share_age=DEFAULT_SHARE_AGE):
    if not all(0 < age < float("inf") for age in (max_age, share_age)):
        raise ValueError("Age limits must be finite and positive")
    samples = [assess_device(device, request, clock, max_age) for device in check_devices(devices)]
    now = clock()
    inventory = read_inventory(db_path, now=now, max_age=max_age, share_age=share_age)
    claims = Counter(key for _, key in samples if key is not None)
    records = []
    for record, key in samples:
        rate_stamp = record["hashrate_sample_timestamp"]
        if rate_stamp is not None and not 0 <= now - rate_stamp <= max_age:
            record.update(hashrate_hs=None, hashrate_sample_timestamp=None)
        stamp = record["asic_sample_timestamp"]
        if stamp is not None and not 0 <= now - stamp <= max_age:
            record.update(result="unavailable", reason="ASIC sample expired before comparison")
        elif key is not None:
            if claims[key] > 1:
                result, reason = "ambiguous", "Multiple configured ASICs claim the same Stratum identity"
            else:
                result, reason = match_stratum(key, inventory)
            record.update(result=result, reason=reason)
        record.update(observed_at=now, stratum_sample_at=inventory["last_success_at"])
        records.append(record)

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dg1_observations (
                id INTEGER PRIMARY KEY,
                observed_at REAL NOT NULL,
                device_address TEXT NOT NULL,
                result TEXT NOT NULL,
                payload TEXT NOT NULL
            )
        """)
        conn.executemany("""
            INSERT INTO dg1_observations (observed_at, device_address, result, payload)
            VALUES (?, ?, ?, ?)
        """, ((now, row["device_address"], row["result"], json.dumps(row, allow_nan=False))
              for row in records))
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="JSON array of explicit devices")
    parser.add_argument("--db", default=DEFAULT_DB, type=Path)
    parser.add_argument("--max-age", default=DEFAULT_INVENTORY_AGE, type=float)
    parser.add_argument("--share-age", default=DEFAULT_SHARE_AGE, type=float)
    args = parser.parse_args()
    try:
        devices = json.loads(args.config.read_text(), object_pairs_hook=unique_fields)
        results = verify(args.db, devices, max_age=args.max_age, share_age=args.share_age)
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        print(json.dumps({"error": "Could not read device configuration or inventory, or save observations"}))
        return 1
    print(json.dumps(results, indent=2, allow_nan=False))
    return 0 if all(row["result"] == "verified" for row in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
