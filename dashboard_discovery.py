"""Bounded dashboard access to read-only hardware and Stratum discovery."""

import ipaddress
import json
import os
import re
import sqlite3
import stat
import time
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import miner_discovery as hardware
from collect import unique_fields
from firmware_registry import assess_observation
from inventory import ALGORITHMS, read_inventory
from persistent import DEFAULT_DB as CONTROLLER_DB

NETWORK_ADAPTERS = ("axeos", "dg1", "avalon")
AUTO_ADAPTER = SimpleNamespace(key="auto", capabilities=())
OPERATOR_HINTS = {"manufacturer", "model", "firmware_family", "firmware_version", "transport"}
HINT_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()&-]{0,95}")
HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
INVENTORY_ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RecursionError)
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PUBLIC_FIELDS = {
    "address", "device_id", "node", "status", "verification", "reason", "observed_at",
    "adapter", "manufacturer", "model", "firmware", "algorithm", "capabilities",
    "identity_basis", "configuration_state", "active_pool_state", "payout_identity_observed",
    "stratum_agreement", "first_seen_at", "last_seen_at", "latest_status",
    "verification_at_observation", "active_pool_state_at_observation",
    "stratum_agreement_at_observation", "neighbor_seen", "adapter_diagnostics",
}


def public_observation(row):
    result = {key: value for key, value in row.items() if key in PUBLIC_FIELDS}
    result.update(registration_details(row))
    asset = row.get("configured_payout_asset")
    result["configured_payout_asset"] = asset if asset in ("QUAI", "QI") else None
    details = row.get("hardware_details")
    if row.get("adapter") == "axeos" and isinstance(details, dict):
        fields = {
            "identification_schema": ("legacy_v2.4.2", "current", "corroborated_asic"),
            "primary_pool_tls_mode": ("disabled", "enabled", "enabled_with_verification"),
        }
        result["hardware_details"] = {
            key: details[key] for key, allowed in fields.items() if details.get(key) in allowed
        }
    return result


def fresh_observation(row):
    result = public_observation(row)
    result["compatibility"] = assess_observation(result)
    return result


def hostname(value):
    if not isinstance(value, str):
        return None
    name = value.removesuffix(".")
    labels = name.split(".")
    if (len(name) > 253 or not re.search(r"[A-Za-z]", labels[-1])
            or not all(HOST_LABEL.fullmatch(label) for label in labels)):
        return None
    return name.lower()


def registration_details(row):
    details = {}
    registered = hostname(row.get("registered_address"))
    if registered:
        details["registered_address"] = registered
    hints = row.get("operator_hints")
    if isinstance(hints, dict):
        hints = {key: value for key, value in hints.items() if key in OPERATOR_HINTS
                 and isinstance(value, str) and HINT_VALUE.fullmatch(value)}
        if hints:
            details["operator_hints"] = hints
    return details


def request_fields(body, allowed):
    if not isinstance(body, dict) or body.keys() - allowed:
        raise ValueError("Unsupported discovery request fields")


def private_address(value):
    if not isinstance(value, str):
        raise ValueError("Use a literal RFC 1918 IPv4 management address")
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise ValueError("Use a literal RFC 1918 IPv4 management address") from None
    if not any(address in network for network in hardware.PRIVATE_RANGES):
        raise ValueError("Use a literal RFC 1918 IPv4 management address")
    return str(address)


def strings(body, key, default, limit):
    values = body.get(key, default)
    if (not isinstance(values, list) or len(values) > limit
            or any(not isinstance(value, str) or len(value) > 64 for value in values)):
        raise ValueError(f"Supply a bounded list of {key}")
    return values


class Discovery:
    def __init__(self, workspace: Path, *, hardware_db=None, profiles_path=None,
                 stats_port=3336, inventory_db=None):
        workspace = Path(workspace).resolve()
        self.hardware_db = Path(hardware_db or hardware.DEFAULT_DB).resolve()
        self.scratch = workspace / "data" / "phase5b"
        self.scratch_hardware = self.scratch / "hardware.sqlite3"
        self._operation = Lock()
        if type(stats_port) is not int or not 1 <= stats_port <= 65535:
            raise ValueError("Invalid local statistics port")
        self.provisioned_local = False
        self.profiles = {
            "local": {
                "name": "local",
                "workers_url": f"http://127.0.0.1:{stats_port}/api/pool/workers",
                "stratum_host": "127.0.0.1",
                "algorithm_ports": {"sha256": 3333, "scrypt": 3334, "kawpow": 3335},
                "source_inventory_db": Path(inventory_db or workspace / "data" / CONTROLLER_DB.name).resolve(),
                "inventory_db": self.scratch / "stratum-local.sqlite3",
            },
        }
        path = Path(profiles_path) if profiles_path is not None else workspace / "nodes.json"
        if profiles_path is not None or path.is_file():
            self._load_profiles(path)

    def _load_profiles(self, path):
        try:
            with path.open("rb") as handle:
                data = handle.read(65537)
            if len(data) > 65536:
                raise ValueError
            profiles = json.loads(data, object_pairs_hook=unique_fields)
            if (not isinstance(profiles, dict) or len(profiles) > 32
                    or any(not PROFILE_NAME.fullmatch(name) for name in profiles)):
                raise ValueError
            for name in profiles:
                profile = hardware.get_profile(path, name)
                if name == "local":
                    if profile["workers_url"] != self.profiles["local"]["workers_url"]:
                        raise ValueError
                    self.provisioned_local = True
                profile["source_inventory_db"] = profile["inventory_db"]
                profile["inventory_db"] = self.scratch / f"stratum-{name}.sqlite3"
                self.profiles[name] = profile
        except INVENTORY_ERRORS:
            raise ValueError("Invalid dashboard node profile configuration") from None

    def local_stats_port(self, port):
        url = f"http://127.0.0.1:{port}/api/pool/workers"
        previous = self.profiles["local"]
        if self.provisioned_local and previous["workers_url"] != url:
            raise ValueError("Local statistics port conflicts with the provisioned node profile")
        if previous["workers_url"] != url:
            self.profiles["local"] = {**previous, "workers_url": url}

    def is_local(self, name):
        profile = self.profiles.get(name or "local")
        return bool(profile and profile["workers_url"] == self.profiles["local"]["workers_url"])

    def _profile(self, name):
        if not isinstance(name, str) or name not in self.profiles:
            raise ValueError("Select a configured node profile")
        return self.profiles[name]

    def _scratch_file(self, path, *, create=False):
        sources = {self.hardware_db, *(profile["source_inventory_db"] for profile in self.profiles.values())}
        if path in sources:
            raise ValueError("Dashboard scratch database must be separate from source databases")
        for directory in (self.scratch.parent, self.scratch):
            if directory.is_symlink():
                raise ValueError("Dashboard scratch directory must be local")
            if create:
                directory.mkdir(mode=0o700, exist_ok=True)
        if self.scratch.exists():
            directory_info = self.scratch.stat()
            if not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_mode & 0o022:
                raise ValueError("Dashboard scratch directory must have restricted write access")
        if create:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Dashboard scratch database must be separate from source databases")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            try:
                sidecar_info = sidecar.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(sidecar_info.st_mode) or sidecar_info.st_nlink != 1 or sidecar in sources:
                raise ValueError("Dashboard scratch database sidecar is invalid")
        return path

    def _hardware_write_path(self):
        path = self._scratch_file(self.scratch_hardware, create=True)
        if not self.hardware_db.is_file() or path.stat().st_size:
            return path
        # Derive the same pseudonyms when moving an existing inventory to scratch.
        try:
            with closing(sqlite3.connect(self.hardware_db.as_uri() + "?mode=ro", uri=True)) as db:
                salt, = db.execute("SELECT salt FROM hardware_identity_salt WHERE id=1").fetchone()
        except INVENTORY_ERRORS:
            return path
        if not isinstance(salt, bytes) or len(salt) != 32:
            return path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            hardware.init_db(db)
            db.execute("UPDATE hardware_identity_salt SET salt=? WHERE id=1", (salt,))
        return path

    @contextmanager
    def _bounded_operation(self):
        if not self._operation.acquire(blocking=False):
            raise ValueError("Another discovery operation is in progress")
        try:
            yield
        finally:
            self._operation.release()

    def _inventory(self, profile):
        scratch = self._scratch_file(profile["inventory_db"])
        result = read_inventory(scratch)
        if result["status"] == "uninitialized":
            source = profile["source_inventory_db"]
            return source, read_inventory(source)
        return scratch, result

    def _correlation_profile(self, profile):
        try:
            inventory_path, _ = self._inventory(profile)
        except INVENTORY_ERRORS:
            inventory_path = self._scratch_file(profile["inventory_db"])
        return {**profile, "inventory_db": inventory_path}

    def subnets(self):
        try:
            return {"subnets": hardware.suggest_subnets()[:64]}
        except INVENTORY_ERRORS:
            return {"subnets": [], "status": "unavailable"}

    def discover(self, body, profile_name):
        profile = self._profile(profile_name)
        request_fields(body, {"approved", "ranges", "ips", "adapters", "avalon_pools"})
        if body.get("approved") is not True:
            raise ValueError("Explicitly approve each discovery operation")
        ranges = strings(body, "ranges", [], hardware.MAX_TARGETS)
        if any(not re.fullmatch(r"[0-9.]+/[0-9]{1,2}", value) for value in ranges):
            raise ValueError("Enter scan ranges in IPv4 CIDR notation")
        ips = [private_address(value) for value in strings(body, "ips", [], hardware.MAX_TARGETS)]
        selected = strings(body, "adapters", list(NETWORK_ADAPTERS), len(NETWORK_ADAPTERS))
        if not selected or any(key not in NETWORK_ADAPTERS for key in selected):
            raise ValueError("Select at least one supported network adapter")
        pool_reads = body.get("avalon_pools", False)
        if type(pool_reads) is not bool or (pool_reads and (ranges or "avalon" not in selected)):
            raise ValueError("Avalon pool reads require explicit IPs and the Avalon adapter")
        try:
            addresses = hardware.targets(ranges, ips)
        except ValueError:
            raise ValueError("Select at most 64 explicit RFC 1918 IPv4 targets from valid CIDRs or IPs") from None
        with self._bounded_operation():
            rows = hardware.discover(
                self._hardware_write_path(), addresses,
                [hardware.ADAPTERS[key] for key in dict.fromkeys(selected)],
                profile=self._correlation_profile(profile), check_ssh=False,
                avalon_pools_probe=hardware.avalon_pools if pool_reads else None,
            )
        return {"observations": [fresh_observation(row) for row in rows]}

    def register(self, body, profile_name):
        profile = self._profile(profile_name)
        request_fields(body, {"address", "adapter", "management_ip"} | OPERATOR_HINTS)
        supplied = body.get("address")
        try:
            address = str(hardware.manual_address(supplied))
        except ValueError:
            registered = hostname(supplied)
            if registered is None:
                raise ValueError("Use a hostname or a literal unscoped unicast IP address") from None
            address = private_address(body.get("management_ip"))
        else:
            registered = None
            if "management_ip" in body:
                raise ValueError("Enter a private management IP only when registering a hostname")
        adapter = body.get("adapter", "auto")
        if not isinstance(adapter, str) or (adapter != "auto" and adapter not in hardware.ADAPTERS):
            raise ValueError("Select a supported hardware adapter")
        hints = {key: body[key] for key in OPERATOR_HINTS & body.keys()}
        if any(not isinstance(value, str) or not HINT_VALUE.fullmatch(value) for value in hints.values()):
            raise ValueError("Use short plain-text operator hints with no URLs or credentials")
        details = registration_details({"registered_address": registered, "operator_hints": hints})
        adapter = AUTO_ADAPTER if adapter == "auto" else hardware.ADAPTERS[adapter]
        with self._bounded_operation():
            rows = hardware.persist_discovery(
                self._hardware_write_path(), [address],
                [("manual", adapter, None)], self._correlation_profile(profile),
                time.time(), details={address: details},
            )
        return {"observations": [public_observation(row) for row in rows]}

    def device(self, device_id, profile_name):
        if not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{64}", device_id):
            raise ValueError("Select an existing hardware inventory device")
        row = next((row for row in self.devices(profile_name) if row["device_id"] == device_id), None)
        if row is None:
            raise ValueError("Select an existing hardware inventory device")
        return row

    def identify(self, device_id, profile_name):
        profile = self._profile(profile_name)
        with self._bounded_operation():
            row = self.device(device_id, profile_name)
            adapter = row.get("adapter")
            if adapter != "auto" and adapter not in NETWORK_ADAPTERS:
                raise ValueError("This adapter has no dashboard identification probe")
            address = private_address(row.get("address"))
            adapters = NETWORK_ADAPTERS if adapter == "auto" else (adapter,)
            path = self._hardware_write_path()
            details = registration_details(row)
            diagnostics = {}
            match = hardware.probe_address(
                address, [hardware.ADAPTERS[key] for key in adapters], 1.5,
                hardware.http_json, hardware.avalon_version, diagnostics,
            )
            details["adapter_diagnostics"] = diagnostics
            rows = hardware.persist_discovery(
                path, [address], [match], self._correlation_profile(profile), time.time(),
                details={address: details},
            )
        return {"observations": [fresh_observation(row) for row in rows]}

    def refresh(self, body, profile_name):
        profile = self._profile(profile_name)
        request_fields(body, set())
        with self._bounded_operation():
            self._scratch_file(profile["inventory_db"], create=True)
            result = hardware.refresh_profile(profile)
            if result["status"] == "out_of_order":
                return {"status": "out_of_order", "connected": {}}
            return self.stratum(profile_name)

    def stratum(self, profile_name):
        profile = self._profile(profile_name)
        try:
            _, result = self._inventory(profile)
            if result["status"] != "ok" or result["data_stale"]:
                status = result["status"]
                if status not in ("uninitialized", "stale", "unavailable", "malformed", "duplicate"):
                    status = "unavailable"
                return {"status": status, "connected": {}}
            counts = Counter(row["algorithm"] for row in result["workers"]
                             if row["algorithm"] in ALGORITHMS and row["connection_state"] == "connected")
            return {"status": "ok", "connected": {algo: counts[algo] for algo in sorted(ALGORITHMS)}}
        except INVENTORY_ERRORS:
            return {"status": "unavailable", "connected": {}}

    def devices(self, profile_name):
        self._profile(profile_name)
        selected = {}
        registrations = {}
        for path in (self.hardware_db, self.scratch_hardware):
            try:
                if path is self.scratch_hardware:
                    self._scratch_file(path)
                for row in hardware.list_devices(path):
                    if row["node"] not in (None, profile_name):
                        continue
                    if row["status"] == "manual":
                        key = row["address"]
                        destination = registrations
                    else:
                        # GPU inspections can report several cards at one management address.
                        gpu_identity = row["device_id"] if row["adapter"] == "gpu" else ""
                        key = (row["address"], row["adapter"], gpu_identity)
                        destination = selected
                    previous = destination.get(key)
                    if previous is None or row["last_seen_at"] >= previous["last_seen_at"]:
                        destination[key] = row
            except INVENTORY_ERRORS:
                continue
        latest_identity = {}
        for row in selected.values():
            previous = latest_identity.get(row["device_id"])
            if previous is None or row["last_seen_at"] >= previous["last_seen_at"]:
                latest_identity[row["device_id"]] = row
        selected = {key: row for key, row in selected.items()
                    if latest_identity[row["device_id"]] is row}
        self._reconcile_network_observations(selected.values(), profile_name)
        by_address = {}
        for row in selected.values():
            by_address.setdefault(row["address"], []).append(row)
        for address, registration in registrations.items():
            eligible = [row for row in by_address.get(address, ())
                        if row["latest_status"] == "identified"
                        and row["last_seen_at"] >= registration["last_seen_at"]
                        and (row["adapter"] == registration["adapter"]
                             or registration["adapter"] == "auto" and row["adapter"] in NETWORK_ADAPTERS)]
            if len(eligible) == 1:
                eligible[0].update(registration_details(registration))
            else:
                selected[(address, registration["adapter"], registration["device_id"])] = registration
        return [public_observation(selected[key]) for key in sorted(selected)]

    def _reconcile_network_observations(self, rows, profile_name):
        """Check recent scratch observations that supersede an imported identification."""
        try:
            path = self._scratch_file(self.scratch_hardware)
            if not path.is_file():
                return
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                for row in rows:
                    if row["adapter"] == "gpu":
                        continue
                    observed = db.execute("""
                        SELECT device_id, status FROM hardware_observations
                        WHERE address=? AND observed_at>? AND (node IS NULL OR node=?)
                          AND status!='manual' AND json_extract(payload, '$.adapter') IS NOT 'gpu'
                        ORDER BY observed_at DESC, id DESC LIMIT 1
                    """, (row["address"], row["last_seen_at"], profile_name)).fetchone()
                    if observed:
                        device_id, status = observed
                        row["latest_status"] = "superseded" if device_id not in (None, row["device_id"]) else status
        except INVENTORY_ERRORS:
            return

    def matches_identity(self, profile_name, device_id, raw_hardware_identifier):
        rows = self.devices(profile_name)
        row = next((row for row in rows if row["device_id"] == device_id), None)
        if (row is None or row["adapter"] not in NETWORK_ADAPTERS
                or row["identity_basis"] != "device_identifier" or not raw_hardware_identifier):
            return False
        for path in (self.hardware_db, self.scratch_hardware):
            try:
                if path is self.scratch_hardware:
                    self._scratch_file(path)
                if not path.is_file():
                    continue
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                    salt, = conn.execute("SELECT salt FROM hardware_identity_salt WHERE id=1").fetchone()
                if hardware.fingerprint(salt, row["adapter"], raw_hardware_identifier) == device_id:
                    return True
            except INVENTORY_ERRORS:
                continue
        return False
