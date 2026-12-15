"""Read-only payout identity observations and upstream compatibility."""

import time

import miner_discovery as hardware
from dashboard_discovery import INVENTORY_ERRORS, NETWORK_ADAPTERS, private_address
from dg1 import pool_target
from firmware_registry import assess_observation
from hardware_adapters import AXEOS_INFO, payout_identity
from inventory import address_bytes, ledger

# Exact SHA-256 endpoints published at https://www.stratumx.org/mine/connect.
STRATUMX_SHA256 = {
    "mining.stratumx.org",
    "mining-us.stratumx.org",
    "mining-eu.stratumx.org",
    "mining-in.stratumx.org",
    "mining-hk.stratumx.org",
    "mining-bz.stratumx.org",
    "mining-is.stratumx.org",
}


def choose_asset(address_or_username, quai=None, qi=None):
    """Match only an approved address, independently of the username suffix."""
    if address_or_username is None:
        return "unavailable"
    identity = payout_identity(address_or_username)
    if identity is None:
        return "unknown"
    observed = address_bytes(identity[1])
    claims = []
    for expected, candidate in (("QUAI", quai), ("QI", qi)):
        if candidate is None:
            continue
        try:
            approved = address_bytes(candidate)
        except ValueError:
            return "unavailable"
        if approved == observed:
            claims.append(expected)
    if len(claims) > 1:
        return "ambiguous"
    if not claims:
        return "unknown"
    return claims[0] if ledger(observed) == claims[0] else "ambiguous"


def upstream_for(target, algorithm, profile):
    result = {"kind": "unknown", "destination": None, "compatibility": "unknown"}
    if target is None:
        return result
    scheme, host, port = target
    destination = f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"
    try:
        if pool_target(destination) != target:
            return result
    except ValueError:
        return result
    result["destination"] = destination
    if (scheme, port, algorithm) == ("stratum+tcp", 3333, "sha256") and host in STRATUMX_SHA256:
        return {**result, "kind": "stratumx", "compatibility": "documented"}
    profile_port = profile.get("algorithm_ports", {}).get(algorithm)
    if profile_port and scheme == "stratum+tcp":
        expected = pool_target(f"stratum+tcp://{profile['stratum_host']}:{profile_port}")
        if target == expected:
            return {**result, "kind": "go-quai", "compatibility": "documented"}
    return {**result, "kind": "other"}


class DetectionReader:
    def __init__(self, discovery, *, clock=time.time, http_probe=None, avalon_probe=None):
        self.discovery = discovery
        self.clock = clock
        self.http_probe = http_probe or hardware.http_json
        self.avalon_probe = avalon_probe or hardware.avalon_version

    def detect(self, row, profile_name, payout):
        result = {
            "detection": "unavailable", "upstream": upstream_for(None, None, {}),
            "verification": "unavailable", "basis": "unavailable", "observed_at": None,
            "configured_match": "unavailable", "active_match": "unavailable",
        }
        try:
            known = self.discovery.device(row.get("device_id"), profile_name)
            adapter_key = known.get("adapter")
            if (adapter_key not in NETWORK_ADAPTERS or known.get("status") != "identified"
                    or known.get("identity_basis") != "device_identifier"):
                return result
            if not assess_observation(known)["pool_read_profile"]:
                return result
            address = private_address(known.get("address"))
            adapter = hardware.ADAPTERS[adapter_key]
            fallback = False

            def read_http(ip, endpoint, deadline):
                nonlocal fallback
                payload = self.http_probe(ip, endpoint, deadline)
                if adapter_key == "axeos" and endpoint == AXEOS_INFO and isinstance(payload, dict):
                    # A positive or malformed fallback indication cannot support a primary baseline.
                    fallback = any(
                        type(payload[field]) not in (int, bool) or payload[field] != 0
                        for field in ("isUsingFallbackStratum", "useFallbackStratum")
                        if field in payload
                    )
                return payload

            with self.discovery._bounded_operation():
                status, _, live = hardware.probe_address(
                    address, [adapter], 1.5, read_http, self.avalon_probe,
                    avalon_pools_probe=hardware.avalon_pools if adapter_key == "avalon" else None,
                )
            now = self.clock()
            if status == "ambiguous":
                return {**result, "detection": "ambiguous", "identity_changed": True}
            if status != "identified" or live is None:
                return result
            if ((live.manufacturer, live.algorithm, live.firmware, live.model) != (
                    known.get("manufacturer"), known.get("algorithm"), known.get("firmware"), known.get("model"))
                    or not self.discovery.matches_identity(
                        profile_name, known["device_id"], live.stable_identifier)):
                return {**result, "detection": "ambiguous", "identity_changed": True}

            def match(pool):
                if pool is None or not 0 <= now - pool.timestamp <= 180:
                    return "unavailable"
                return choose_asset(pool.authorization or pool.address, payout.get("quai"), payout.get("qi"))

            saved = live.configured_pool or (live.pool if live.pool and not live.pool.live else None)
            configured = match(saved)
            if saved is None and live.configuration_observed and not live.pool_ambiguous:
                configured = "unknown"
            active = "ambiguous" if live.pool_ambiguous else match(live.pool if live.pool and live.pool.live else None)
            result.update(configured_match=configured, active_match=active)
            if live.pool_ambiguous or fallback:
                return {**result, "detection": "ambiguous"}
            if live.pool is None:
                return {**result, "detection": configured, "observed_at": now}
            if not 0 <= now - live.pool.timestamp <= 180:
                return result

            profile = self.discovery.profiles[profile_name]
            upstream = upstream_for(live.pool.target, live.algorithm, profile)
            verification = "unavailable"
            if upstream["kind"] == "go-quai":
                try:
                    _, inventory = self.discovery._inventory(profile)
                    verification, _, _ = hardware.verification_for(live, profile, inventory, now)
                except INVENTORY_ERRORS:
                    pass
            detection = configured
            if live.pool.live and active != configured:
                detection = "ambiguous"
            if verification in ("ambiguous", "mismatch"):
                detection = "ambiguous"
            return {
                **result, "detection": detection,
                "upstream": upstream, "verification": verification, "observed_at": now,
                "basis": "active" if live.pool.live else "configured",
            }
        except INVENTORY_ERRORS:
            return result
