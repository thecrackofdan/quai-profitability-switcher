"""Read-only firmware and payout compatibility audit for one approved target."""

import argparse
import json
import os
import sqlite3
import stat
import time
from dataclasses import replace
from pathlib import Path

from collect import decode_telemetry, fetch
from dashboard_discovery import private_address
from dg1 import check_devices, probe as dg_read
from firmware_registry import assess as capabilities
from gpu_inspection import inspect as inspect_gpu, runner
from hardware_adapters import (ADAPTERS, AXEOS_INFO, AuthenticationRequired, avalon_pools,
                               avalon_version, http_json)
from inventory import address_bytes, classify_address, parse_workers, read_inventory, share_state
from miner_discovery import DEFAULT_DB, get_profile, probe_address, registered_ssh, verification_for
from payout_detection import choose_asset


def pool_key(pool):
    return (pool.target, pool.authorization) if pool else None


def private_pool(pool):
    if pool is None or pool.authorization is None:
        return None
    return {"authorization": pool.authorization, "worker": pool.worker,
            "payout_address": pool.address, "endpoint": pool.target}


def describe(adapter, hardware, payout, profile=None, inventory=None, *, consistent=True,
             active_consistent=True, fallback=None):
    configured = hardware.configured_pool if consistent else None
    active = hardware.pool if hardware.pool and hardware.pool.live and consistent and active_consistent else None
    ambiguous_active = hardware.pool_ambiguous or not active_consistent or not consistent
    report = {
        "status": "identified", "manufacturer": hardware.manufacturer, "model": hardware.model,
        "firmware": hardware.firmware, "algorithm": hardware.algorithm,
        "readback": "consistent" if consistent and configured else "unavailable" if consistent else "inconsistent",
        "configured_match": (choose_asset(configured.authorization, payout.get("quai"), payout.get("qi"))
                             if configured else "ambiguous" if not consistent else
                             "unknown" if hardware.configuration_observed else "unavailable"),
        "configured_ledger": classify_address(configured.address) if configured else None,
        "configuration_basis": {"axeos": "saved primary", "avalon": "reported pool slot 0",
                                "dg1": "reported pool slot 0", "gpu": "mining arguments or standard service file"}.get(adapter)
                               if configured else None,
        "active_pool": "ambiguous" if ambiguous_active else "observed" if active else "unavailable",
        "active_match": (choose_asset(active.authorization, payout.get("quai"), payout.get("qi"))
                         if active else "ambiguous" if ambiguous_active else "unavailable"),
        "stratum_verification": "unavailable",
        "compatibility": capabilities(adapter, hardware.model, hardware.firmware,
                                      manufacturer=hardware.manufacturer, algorithm=hardware.algorithm,
                                      identification_schema=hardware.metadata.get("identification_schema"),
                                      identified=bool(hardware.stable_identifier and consistent),
                                      readable=bool(configured), active=bool(active)),
    }
    if adapter == "axeos":
        report["runtime_pool_hint"] = fallback
    if adapter == "gpu":
        report["service_ownership"] = hardware.metadata.get("service_ownership", "unavailable")
        report["process_association"] = hardware.metadata.get("process_association", "unavailable")
        report["readback"] = "single attributed observation" if configured else "unavailable"
    evidence = active or configured
    if evidence and profile is not None and inventory is not None:
        correlated = replace(hardware, pool=evidence, pool_ambiguous=ambiguous_active)
        status, reason, _ = verification_for(correlated, profile, inventory, time.time())
        report["stratum_verification"] = status
        report["stratum_reason"] = reason
    if adapter == "gpu" and active is not None and report["stratum_verification"] != "verified":
        report["active_pool"] = "process socket observed; authorization unverified"
        report["active_match"] = "unavailable"
        report["compatibility"] = capabilities(
            adapter, hardware.model, hardware.firmware, manufacturer=hardware.manufacturer,
            algorithm=hardware.algorithm, identified=bool(hardware.stable_identifier and consistent),
            readable=bool(configured))
        active = None
    private = ({"configured": private_pool(configured), "active": private_pool(active)}
               if configured or active else {})
    return report, private


def audit_asic(adapter, address, payout, *, profile=None, inventory=None,
               http=http_json, version=avalon_version, pools=avalon_pools):
    if adapter not in ("axeos", "avalon", "dg1"):
        raise ValueError("Unsupported audit adapter")
    address = private_address(address)
    fallback = None

    def capture(ip, path, deadline):
        nonlocal fallback
        payload = http(ip, path, deadline)
        if adapter == "axeos" and path == AXEOS_INFO and isinstance(payload, dict):
            flag = payload.get("isUsingFallbackStratum")
            fallback = ("fallback reported" if flag is True or type(flag) is int and flag == 1 else
                        "primary reported" if flag is False or type(flag) is int and flag == 0 else
                        "unavailable")
        return payload

    details = {}
    readings = []
    for _ in range(2):
        status, _, hardware = probe_address(address, [ADAPTERS[adapter]], 4, capture, version, details,
                                             avalon_pools_probe=pools if adapter == "avalon" else None)
        if hardware is None:
            if not readings:
                return {"status": status, "diagnostic": details.get(adapter),
                        "configured_match": "unavailable", "active_pool": "unavailable",
                        "stratum_verification": "unavailable",
                        "compatibility": capabilities(adapter, None, None, identified=False)}, {}
            return describe(adapter, readings[0], payout, profile, inventory, consistent=False,
                            fallback=fallback)
        readings.append(hardware)
    first, last = readings
    consistent = (bool(first.stable_identifier)
                  and (first.model, first.firmware, first.algorithm, first.stable_identifier,
                       first.configuration_observed, pool_key(first.configured_pool)) ==
                      (last.model, last.firmware, last.algorithm, last.stable_identifier,
                       last.configuration_observed, pool_key(last.configured_pool)))
    first_active = first.pool if first.pool and first.pool.live else None
    last_active = last.pool if last.pool and last.pool.live else None
    active_consistent = (not first.pool_ambiguous and not last.pool_ambiguous
                         and pool_key(first_active) == pool_key(last_active))
    return describe(adapter, last, payout, profile, inventory, consistent=consistent,
                    active_consistent=active_consistent, fallback=fallback)


def write_private(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")


def approved_addresses(path):
    if path is None:
        return {}
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Address pair file must be private")
        data = stream.read(4097)
    if len(data) > 4096:
        raise ValueError("Address pair file is too large")
    values = decode_telemetry(data)
    if not isinstance(values, dict) or set(values) != {"quai", "qi"}:
        raise ValueError("Provide a QUAI and a QI address")
    if (any(classify_address(value) != key.upper() for key, value in values.items())
            or address_bytes(values["quai"])[0] != address_bytes(values["qi"])[0]):
        raise ValueError("The address ledgers and zones must match the supplied pair")
    return values


def stratum_inventory(profile, *, live=False):
    """Use the approved profile without changing the existing Stratum cache."""
    if not live:
        return read_inventory(profile["inventory_db"])
    try:
        payload = fetch(profile["workers_url"])
        now = time.time()
        rows = parse_workers(payload, now).values()
    except (ValueError, OSError, RecursionError):
        return {"status": "unavailable", "data_stale": True, "workers": []}
    return {"status": "ok", "data_stale": False, "workers": [
        {**row, "share_state": share_state(row, now, 300), "identity_flags": []} for row in rows
    ]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--asic", nargs=2, metavar=("ADAPTER", "IP"))
    targets.add_argument("--ssh", help="Previously authorized miner_discovery SSH profile")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, help="Existing named Stratum profile file")
    parser.add_argument("--node")
    parser.add_argument("--live-stratum", action="store_true", help="One direct GET to the approved node profile")
    parser.add_argument("--addresses", type=Path, help="Mode-0600 JSON with quai and qi fields")
    parser.add_argument("--private-out", type=Path, help="New file for original authorization, mode 0600")
    parser.add_argument("--dg-config", type=Path, help="Optional existing DG config with environment references")
    parser.add_argument("--service-config", action="store_true", help="Permit reading the standard miner TOML")
    parser.add_argument("--identity-file", type=Path)
    parser.add_argument("--known-hosts", type=Path)
    args = parser.parse_args()
    try:
        payout = approved_addresses(args.addresses)
        profile = get_profile(args.config, args.node)
        if args.live_stratum and profile is None:
            raise ValueError("Live Stratum evidence requires an approved node profile")
        inventory = stratum_inventory(profile, live=args.live_stratum) if profile else None
        if args.asic:
            adapter, address = args.asic
            if args.service_config or args.identity_file or args.known_hosts:
                raise ValueError("SSH options require an authorized SSH profile")
            http = http_json
            if args.dg_config:
                if adapter != "dg1":
                    raise ValueError("DG authentication config requires the DG adapter")
                with args.dg_config.open("rb") as stream:
                    data = stream.read(65537)
                if len(data) > 65536:
                    raise ValueError("DG configuration is too large")
                device = next(config for config in check_devices(decode_telemetry(data))
                              if config["address"] == address)

                def http(ip, path, deadline):
                    from urllib.error import HTTPError

                    try:
                        return dg_read(device, path)
                    except HTTPError as exc:
                        status = exc.code
                        exc.close()
                        if status in (401, 403):
                            raise AuthenticationRequired from None
                        raise OSError from None

            result, private = audit_asic(adapter, address, payout, profile=profile, inventory=inventory, http=http)
        else:
            if args.dg_config:
                raise ValueError("DG configuration requires a DG target")
            host = registered_ssh(args.db, args.ssh)
            command = runner(timeout=20, host=host, identity_file=args.identity_file, known_hosts=args.known_hosts)
            cards = inspect_gpu(command, processes=True, read_service_config=args.service_config, audit_ownership=True)
            rows = [describe("gpu", card, payout, profile, inventory) for card in cards]
            result = {"status": "inspected", "devices": [row for row, _ in rows]}
            private = [entry for _, entry in rows if entry]
        if args.private_out and private:
            write_private(args.private_out, private)
        print(json.dumps(result, indent=2, allow_nan=False))
        return int(result["status"] not in ("identified", "inspected"))
    except (ValueError, KeyError, OSError, sqlite3.Error, StopIteration, TypeError, RecursionError):
        print(json.dumps({"status": "audit_unavailable"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
