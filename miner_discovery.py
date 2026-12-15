#!/usr/bin/env python3
"""Explicit, read-only discovery and inventory for supported mining hardware."""

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from collect import fetch, unique_fields
from dg1 import match_stratum, pool_target
from gpu_inspection import GPU_QUERY, InspectionError, inspect, lspci_vendors, runner, ssh_command
from hardware_adapters import (ADAPTERS, AuthenticationRequired, ProbeTransport,
                               avalon_pools, avalon_version, connect, http_json, seconds_left)
from inventory import ALGORITHMS, classify_address, read_inventory, record_inventory

MAX_TARGETS = 64
MAX_CONCURRENCY = 16
CONFIGURED_AGREEMENT = "Configured identity matches Stratum. Active pool is unverified"
PRIVATE_RANGES = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
DEFAULT_DB = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "quai-switcher/hardware.sqlite3"


def manual_address(value):
    if not isinstance(value, str) or "%" in value:
        raise ValueError("Use a literal unscoped IP address")
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.is_multicast or address.is_unspecified or address == ipaddress.IPv4Address("255.255.255.255"):
        raise ValueError("Discovery requires a unicast IP address")
    return address


def targets(ranges, ips):
    selected = {manual_address(value) for value in ips}
    if len(selected) > MAX_TARGETS:
        raise ValueError(f"At most {MAX_TARGETS} addresses per operation")
    for value in ranges:
        network = ipaddress.IPv4Network(value)
        if not any(network.subnet_of(private) for private in PRIVATE_RANGES):
            raise ValueError("Discovery ranges must be wholly within RFC 1918 private IPv4 space")
        if network.num_addresses > MAX_TARGETS + 2:
            raise ValueError(f"At most {MAX_TARGETS} addresses per operation. Select a smaller subnet")
        selected.update(network.hosts())
        if len(selected) > MAX_TARGETS:
            raise ValueError(f"At most {MAX_TARGETS} addresses per operation")
    if not selected:
        raise ValueError("Select at least one explicit range or IP")
    return [str(ip) for ip in sorted(selected, key=lambda ip: (ip.version, int(ip)))]


def suggest_subnets():
    try:
        result = subprocess.run(["ip", "-j", "-4", "address", "show", "up"],
                                capture_output=True, check=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Cannot read local interfaces through iproute2. Use --ip or --range explicitly") from None
    suggestions = []
    for interface in json.loads(result.stdout):
        for addr in interface.get("addr_info", []):
            network = ipaddress.IPv4Interface(f"{addr['local']}/{addr['prefixlen']}").network
            if any(network.subnet_of(private) for private in PRIVATE_RANGES):
                suggestions.append({"interface": interface["ifname"], "subnet": str(network),
                                    "requires_narrower_range": network.num_addresses > MAX_TARGETS + 2})
    return suggestions


def neighbor_addresses():
    """Read existing Linux neighbor entries. This sends no ARP or ICMP traffic."""
    try:
        result = subprocess.run(["ip", "-j", "neigh", "show"], capture_output=True, check=True, timeout=2)
        rows = json.loads(result.stdout)
        return {str(ipaddress.ip_address(row["dst"])) for row in rows
                if row.get("lladdr") and not {"FAILED", "INCOMPLETE"} & set(row.get("state", []))}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return set()


def ssh_service(address, timeout):
    """Observe an SSH identification banner without sending client or auth data."""
    deadline = time.monotonic() + timeout
    try:
        with connect(address, 22, deadline) as sock:
            sock.settimeout(seconds_left(deadline))
            banner = sock.recv(512)
    except OSError:
        return False
    return any(line.startswith((b"SSH-2.0-", b"SSH-1.99-")) for line in banner.splitlines())


def candidate_hosts(addresses, *, check_ssh=False, concurrency=8, timeout=1.5):
    addresses = targets([], addresses)
    if not 1 <= concurrency <= MAX_CONCURRENCY or not 0.1 <= timeout <= 5:
        raise ValueError("Use 1–16 workers and a timeout in 0.1–5 seconds")
    neighbors = neighbor_addresses()
    # Evidence raises an address's priority. Missing ARP evidence is normal across routers.
    addresses.sort(key=lambda address: address not in neighbors)
    banners = [None] * len(addresses)
    if check_ssh:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            banners = list(executor.map(lambda address: ssh_service(address, timeout), addresses))
    return [{"address": address, "neighbor_seen": address in neighbors, "ssh_banner_seen": banner}
            for address, banner in zip(addresses, banners, strict=True)]


def get_profile(config_path, selected):
    if config_path is None and selected is None:
        return None
    if config_path is None or not selected:
        raise ValueError("Supply both --config and --node for Stratum correlation")
    path = Path(config_path).resolve()
    profiles = json.loads(path.read_text(), object_pairs_hook=unique_fields)
    if not isinstance(profiles, dict) or selected not in profiles:
        raise ValueError("Selected node profile does not exist")
    used_databases = set()
    for name, profile in profiles.items():
        if (not isinstance(profile, dict) or set(profile) !=
                {"workers_url", "inventory_db", "stratum_host", "algorithm_ports"}
                or not all(isinstance(profile[key], str) and profile[key]
                           for key in ("workers_url", "inventory_db", "stratum_host"))):
            raise ValueError("Invalid node profile")
        workers_url = profile["workers_url"]
        url = urlsplit(workers_url)
        if (url.scheme not in ("http", "https") or not url.hostname
                or (url.port is not None and not 1 <= url.port <= 65535)
                or any(c in workers_url for c in "@?#") or url.path != "/api/pool/workers"
                or any(not 33 <= ord(c) <= 126 for c in workers_url)):
            raise ValueError("Use a credential-free HTTP(S) /api/pool/workers URL")
        inventory_db = (path.parent / profile["inventory_db"]).resolve()
        if inventory_db in used_databases:
            raise ValueError("Each node profile requires a separate Stratum inventory database")
        used_databases.add(inventory_db)
        ports = profile["algorithm_ports"]
        if (not isinstance(ports, dict) or not ports or ports.keys() - ALGORITHMS
                or any(type(port) is not int or not 1 <= port <= 65535 for port in ports.values())
                or len(set(ports.values())) != len(ports)):
            raise ValueError("Set distinct explicit Stratum ports keyed by algorithm")
        for port in ports.values():
            pool_target(f"stratum+tcp://{profile['stratum_host']}:{port}")
        if name == selected:
            result = {**profile, "inventory_db": inventory_db, "name": name}
    return result


def refresh_profile(profile, *, clock=time.time):
    started = clock()
    try:
        workers = fetch(profile["workers_url"])
        sample_error = None
    except (OSError, ValueError, HTTPException, RecursionError):
        workers = None
        sample_error = ("unavailable", "Configured Stratum endpoint request failed")
    return record_inventory(profile["inventory_db"], workers, now=clock(),
                            sample_start=started, sample_error=sample_error)


def probe_address(address, adapters, timeout, http_probe, avalon_probe, diagnostics=None, *,
                  avalon_pools_probe=None):
    matches = []
    authenticated = unknown = False
    for adapter in adapters:
        detail = "identified"
        transport = ProbeTransport(time.monotonic() + timeout, http_probe, avalon_probe, avalon_pools_probe)
        try:
            matches.append((adapter, adapter.identify(address, transport)))
        except AuthenticationRequired:
            authenticated = True
            detail = "authentication_required"
        except ConnectionRefusedError:
            detail = "management_connection_refused"
        except TimeoutError:
            detail = "management_timeout"
        except PermissionError:
            detail = "network_permission_denied"
        except (OSError, HTTPException):
            detail = "management_transport_failed"
        except (ValueError, RecursionError):
            unknown = True
            detail = "unrecognized_device_response"
        if diagnostics is not None:
            diagnostics[adapter.key] = detail
    if len(matches) > 1:
        return "ambiguous", None, None
    if matches:
        adapter, hardware = matches[0]
        return "identified", adapter, hardware
    if authenticated:
        return "authentication_required", None, None
    return ("unknown" if unknown else "unreachable"), None, None


def init_db(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hardware_identity_salt (
        id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL)""")
    conn.execute("INSERT OR IGNORE INTO hardware_identity_salt VALUES(1, ?)", (secrets.token_bytes(32),))
    conn.execute("""CREATE TABLE IF NOT EXISTS hardware_devices (
        device_id TEXT PRIMARY KEY, address TEXT NOT NULL, adapter TEXT NOT NULL,
        first_seen_at REAL NOT NULL, last_seen_at REAL NOT NULL, payload TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hardware_observations (
        id INTEGER PRIMARY KEY, observed_at REAL NOT NULL, node TEXT, address TEXT NOT NULL,
        device_id TEXT, status TEXT NOT NULL, verification TEXT NOT NULL, payload TEXT NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS hardware_observation_address
        ON hardware_observations(address, observed_at DESC, id DESC)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS hardware_observation_identity
        ON hardware_observations(device_id, observed_at DESC, id DESC)""")


def fingerprint(salt, *values):
    return hmac.new(salt, json.dumps(values, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()


def verification_for(hardware, profile, inventory, now):
    if hardware.pool_ambiguous:
        return "ambiguous", hardware.configuration_reason or "Device reports multiple live pools", None
    pool = hardware.pool
    if pool is None or profile is None:
        return "unavailable", hardware.configuration_reason or "Independent pool evidence or node profile unavailable", None
    if not 0 <= now - pool.timestamp <= 180:
        return "unavailable", "Device pool evidence is stale", None
    port = profile["algorithm_ports"].get(hardware.algorithm)
    if port is None:
        return "unavailable", "Node has no configured port for this algorithm", None
    expected = pool_target(f"{pool.target[0]}://{profile['stratum_host']}:{port}")
    if pool.target != expected:
        return "mismatch", "Device pool destination differs from the selected node", None
    claim = (hardware.algorithm, pool.worker, pool.address)
    if not hardware.stable_identifier:
        return "unavailable", "Device did not report a stable hardware identifier", claim
    result, reason = match_stratum(claim, inventory)
    if result == "verified" and not pool.live:
        return "unavailable", CONFIGURED_AGREEMENT, claim
    if result == "verified":
        reason = "Current device pool evidence agrees with the recent Stratum worker observation"
    return result, reason, claim


def persist_discovery(db_path, addresses, discoveries, profile, now, *, details=None):
    inventory = read_inventory(profile["inventory_db"], now=now) if profile else None
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db_path, isolation_level=None, timeout=10)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        init_db(conn)
        salt = conn.execute("SELECT salt FROM hardware_identity_salt").fetchone()[0]
        node = profile["name"] if profile else None
        identities = [
            fingerprint(salt, adapter.key, hardware.stable_identifier)
            if hardware and hardware.stable_identifier else None
            for _, adapter, hardware in discoveries
        ]
        duplicates = Counter(identity for identity in identities if identity is not None)
        assessed = [
            verification_for(hardware, profile, inventory, now) if hardware else
            ("unavailable", "No independent device evidence", None)
            for _, _, hardware in discoveries
        ]
        claims = Counter(claim for _, _, claim in assessed if claim is not None)
        results = []
        for address, (status, adapter, hardware), identity, assessed_result in zip(
                addresses, discoveries, identities, assessed, strict=True):
            verification, reason, claim = assessed_result
            if identity is not None and duplicates[identity] > 1:
                status = verification = "ambiguous"
                reason = "The same hardware identifier was reported at multiple addresses"
            elif status == "ambiguous":
                verification, reason = "ambiguous", "More than one adapter identified this address"
            elif claim is not None and claims[claim] > 1:
                verification, reason = "ambiguous", "Multiple devices claim the same Stratum identity"
            row = {"address": address, "device_id": identity, "node": node, "status": status,
                   "verification": verification, "reason": reason, "observed_at": now}
            if details and address in details:
                row.update(details[address])
            if hardware:
                row.update(adapter=adapter.key, manufacturer=hardware.manufacturer,
                           model=hardware.model, firmware=hardware.firmware,
                           algorithm=hardware.algorithm, capabilities=adapter.capabilities,
                           identity_basis="device_identifier" if identity else "address_only",
                           configuration_state="ambiguous" if hardware.pool_ambiguous else
                           "observed_live" if hardware.pool and hardware.pool.live else
                           "observed_configured" if hardware.pool or hardware.configuration_observed else "unavailable",
                           active_pool_state="ambiguous" if hardware.pool_ambiguous else
                           "observed" if hardware.active_pool_observed or (hardware.pool and hardware.pool.live)
                           else "unavailable",
                           payout_identity_observed=hardware.pool is not None,
                           stratum_agreement="verified" if verification == "verified" else
                           "configured_identity_matches" if verification == "unavailable" and
                           reason == CONFIGURED_AGREEMENT
                           else verification)
                if hardware.pool:
                    try:
                        row["configured_payout_asset"] = classify_address(hardware.pool.address)
                    except ValueError:
                        pass
                if hardware.metadata:
                    row["hardware_details"] = hardware.metadata
            elif adapter:
                row.update(adapter=adapter.key, capabilities=adapter.capabilities,
                           identity_basis="operator_registered" if status == "manual" else "unavailable")
            insert_device = status in ("identified", "manual")
            if insert_device:
                identity = identity or fingerprint(salt, "address-only", node, address)
                row["device_id"] = identity
                data = json.dumps(row, allow_nan=False)
                conn.execute("""
                    INSERT INTO hardware_devices VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id) DO UPDATE SET address=excluded.address, adapter=excluded.adapter,
                        last_seen_at=excluded.last_seen_at, payload=excluded.payload
                    WHERE excluded.last_seen_at >= hardware_devices.last_seen_at
                """, (identity, address, adapter.key, now, now, data))
            conn.execute("""
                INSERT INTO hardware_observations
                (observed_at, node, address, device_id, status, verification, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (now, node, address, identity, status, verification, json.dumps(row, allow_nan=False)))
            results.append(row)
    return results


def discover(db_path, addresses, adapters, *, profile=None, concurrency=8, timeout=1.5,
             http_probe=http_json, avalon_probe=avalon_version, check_ssh=False,
             avalon_pools_probe=None):
    candidates = candidate_hosts(addresses, check_ssh=check_ssh, concurrency=concurrency, timeout=timeout)
    addresses = [candidate["address"] for candidate in candidates]
    if not adapters or any(adapter.key == "gpu" for adapter in adapters):
        raise ValueError("Select supported network adapters only")

    def identify(candidate):
        diagnostics = {}
        observation = probe_address(candidate["address"], adapters, timeout, http_probe,
                                    avalon_probe, diagnostics, avalon_pools_probe=avalon_pools_probe)
        return observation, {**candidate, "adapter_diagnostics": diagnostics}

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        observations, details = zip(*executor.map(identify, candidates))
    return persist_discovery(db_path, addresses, observations, profile, time.time(),
                             details={row["address"]: row for row in details})


def list_devices(db_path, *, now=None):
    now = time.time() if now is None else now
    db_path = Path(db_path)
    if not db_path.exists():
        return []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='hardware_devices'").fetchone():
            return []
        rows = []
        for payload, first, last, latest_payload in conn.execute("""
            SELECT d.payload, d.first_seen_at, d.last_seen_at,
                   (SELECT o.payload FROM hardware_observations o
                    WHERE o.device_id=d.device_id
                       OR (o.address=d.address AND o.node IS json_extract(d.payload, '$.node')
                           AND ((d.adapter!='gpu' AND json_extract(o.payload, '$.adapter') IS NOT 'gpu')
                                OR (d.adapter='gpu' AND json_extract(o.payload, '$.adapter')='gpu'
                                    AND o.observed_at>d.last_seen_at)))
                    ORDER BY o.observed_at DESC, o.id DESC LIMIT 1)
            FROM hardware_devices d ORDER BY d.first_seen_at, d.device_id
        """):
            row = json.loads(payload)
            latest = json.loads(latest_payload)
            latest_status = latest["status"]
            if latest["device_id"] not in (None, row["device_id"]):
                latest_status = "superseded"
            row.update(first_seen_at=first, last_seen_at=last, latest_status=latest_status,
                       verification_at_observation=row["verification"])
            row["verification"] = "unavailable"
            for field in ("active_pool_state", "stratum_agreement"):
                if field in row:
                    row[f"{field}_at_observation"] = row.pop(field)
            if latest_status not in ("identified", "manual") or not 0 <= now - last <= 180:
                row["reason"] = "Device observation is stale or has been superseded"
            elif row["verification_at_observation"] != "unavailable":
                row["reason"] = "Cached result only. Run fresh discovery for current verification"
            rows.append(row)
    return rows


def register_ssh(db_path, name, address, user, port):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise ValueError("Use letters, digits, underscores or hyphens for the SSH registration name")
    address = str(manual_address(address))
    host = {"address": address, "user": user, "port": port}
    ssh_command(host, GPU_QUERY)  # Validate without opening a connection.
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS hardware_ssh_hosts (
                        name TEXT PRIMARY KEY, address TEXT NOT NULL, user TEXT NOT NULL,
                        port INTEGER NOT NULL)""")
        conn.execute("""INSERT INTO hardware_ssh_hosts VALUES (?, ?, ?, ?)
                        ON CONFLICT(name) DO UPDATE SET address=excluded.address,
                        user=excluded.user, port=excluded.port""", (name, address, user, port))
    return {"name": name, "address": address, "port": port, "status": "registered"}


def registered_ssh(db_path, name):
    db_path = Path(db_path)
    if db_path.exists():
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='hardware_ssh_hosts'").fetchone():
                row = conn.execute("SELECT address, user, port FROM hardware_ssh_hosts WHERE name=?",
                                   (name,)).fetchone()
                if row:
                    return dict(zip(("address", "user", "port"), row, strict=True))
    raise ValueError("Register the requested SSH host explicitly first")


def inspect_gpu(db_path, *, host=None, processes=False, read_service_config=False, profile=None, timeout=20,
                identity_file=None, known_hosts=None):
    if read_service_config and not processes:
        raise ValueError("Service configuration inspection requires --processes")
    address = host["address"] if host is not None else "local"
    command = runner(timeout=timeout, host=host, identity_file=identity_file, known_hosts=known_hosts)
    adapter = ADAPTERS["gpu"]
    try:
        devices = inspect(command, processes=processes, read_service_config=read_service_config)
    except InspectionError as exc:
        status = str(exc)
        details = {}
        if status in ("command_not_installed", "inspection_command_failed", "no_supported_nvidia_gpus"):
            unsupported = sorted(set(lspci_vendors(command)) - {"10de"})
            if unsupported:
                details["unsupported_pci_gpu_vendors"] = unsupported
        return persist_discovery(db_path, [address], [(status, adapter, None)], profile,
                                 time.time(), details={address: details})
    return persist_discovery(db_path, [address] * len(devices),
                             [("identified", adapter, device) for device in devices],
                             profile, time.time())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, help="JSON file containing named node profiles")
    parser.add_argument("--node", help="Selected node profile")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("subnets", help="Suggest private ranges without sending network probes")
    sweep = commands.add_parser("discover", help="Probe only explicitly approved targets")
    sweep.add_argument("--range", action="append", default=[], help="Explicit RFC 1918 IPv4 CIDR")
    sweep.add_argument("--ip", action="append", default=[], help="Explicit literal IP address")
    sweep.add_argument("--adapter", choices=[key for key in ADAPTERS if key != "gpu"], action="append")
    sweep.add_argument("--concurrency", type=int, default=8)
    sweep.add_argument("--timeout", type=float, default=1.5, help="Seconds per adapter per address")
    sweep.add_argument("--ssh-candidates", action="store_true", help="Observe SSH banners without authentication")
    sweep.add_argument("--avalon-json", action="store_true", help="Use Canaan's JSON framing for read commands")
    sweep.add_argument("--avalon-pools", action="store_true",
                       help="Read Avalon Q pool evidence on explicit IPs after identifying the documented firmware")
    sweep.add_argument("--avalon-port", type=int, default=4028, help="Avalon management API port")
    scan_targets = commands.add_parser("candidates", help="List explicitly approved candidate hosts")
    scan_targets.add_argument("--range", action="append", default=[])
    scan_targets.add_argument("--ip", action="append", default=[])
    scan_targets.add_argument("--ssh-candidates", action="store_true")
    register = commands.add_parser("register-ssh", help="Register one SSH host without connecting")
    register.add_argument("--name", required=True)
    register.add_argument("--ip", required=True)
    register.add_argument("--user", required=True)
    register.add_argument("--port", type=int, default=22)
    gpu = commands.add_parser("inspect-gpu", help="Inspect NVIDIA hardware on one approved Linux host")
    origin = gpu.add_mutually_exclusive_group(required=True)
    origin.add_argument("--local", action="store_true")
    origin.add_argument("--ssh", help="Explicitly authorize inspection of this registered name")
    gpu.add_argument("--processes", action="store_true", help="Also inspect associated compute processes")
    gpu.add_argument("--qkm-service-config", action="store_true",
                     help="Read the standard quai-kawpow-miner service TOML as configured-only evidence")
    gpu.add_argument("--identity-file", type=Path)
    gpu.add_argument("--known-hosts", type=Path)
    gpu.add_argument("--timeout", type=float, default=20, help="Total seconds for inspection commands, excluding SQLite")
    add = commands.add_parser("add", help="Register one IP without making a network request")
    add.add_argument("--ip", required=True)
    add.add_argument("--adapter", choices=ADAPTERS, required=True)
    commands.add_parser("inventory", help="Read hardware inventory from SQLite")
    commands.add_parser("refresh-stratum", help="Read the configured node's worker endpoint once")
    args = parser.parse_args()
    try:
        if args.command == "subnets":
            result = suggest_subnets()
        elif args.command == "inventory":
            result = list_devices(args.db)
        elif args.command == "candidates":
            result = candidate_hosts(targets(args.range, args.ip), check_ssh=args.ssh_candidates)
        elif args.command == "register-ssh":
            result = register_ssh(args.db, args.name, args.ip, args.user, args.port)
        else:
            profile = get_profile(args.config, args.node)
            if args.command == "inspect-gpu":
                if args.local and (args.identity_file or args.known_hosts):
                    raise ValueError("SSH key options require an explicitly selected SSH host")
                if args.qkm_service_config and not args.processes:
                    raise ValueError("Service configuration inspection requires --processes")
                host = registered_ssh(args.db, args.ssh) if args.ssh is not None else None
                result = inspect_gpu(args.db, host=host, processes=args.processes,
                                     read_service_config=args.qkm_service_config, profile=profile,
                                     timeout=args.timeout, identity_file=args.identity_file,
                                     known_hosts=args.known_hosts)
            elif args.command == "discover":
                if not 1 <= args.avalon_port <= 65535:
                    raise ValueError("Invalid Avalon management port")
                selected = args.adapter or ["axeos", "dg1", "avalon"]
                if args.avalon_pools and (args.range or "avalon" not in selected):
                    raise ValueError("Avalon pool reads require explicit --ip targets and the Avalon adapter")
                pool_probe = (partial(avalon_pools, json_wire=args.avalon_json, port=args.avalon_port)
                              if args.avalon_pools else None)
                result = discover(args.db, targets(args.range, args.ip),
                                  [ADAPTERS[key] for key in dict.fromkeys(selected)], profile=profile,
                                  concurrency=args.concurrency, timeout=args.timeout,
                                  check_ssh=args.ssh_candidates, avalon_probe=partial(
                                      avalon_version, json_wire=args.avalon_json, port=args.avalon_port),
                                  avalon_pools_probe=pool_probe)
            elif args.command == "add":
                address = str(manual_address(args.ip))
                result = persist_discovery(args.db, [address],
                                           [("manual", ADAPTERS[args.adapter], None)], profile, time.time())
            else:
                if profile is None:
                    raise ValueError("Select a node to refresh its named inventory")
                result = refresh_profile(profile)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, KeyError) as exc:
        parser.exit(1, f"Operation failed ({type(exc).__name__}). "
                    + (f"{exc}\n" if type(exc) is ValueError else "\n"))
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
