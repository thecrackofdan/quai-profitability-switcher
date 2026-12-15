#!/usr/bin/env python3
"""Report allowlisted AxeOS identification evidence without writing files."""

import argparse
import errno
import http.client
import json
import time

from hardware_adapters import (ADAPTERS, AXEOS_ASIC, AXEOS_BOARD, AXEOS_CHIPS, AXEOS_INFO,
                               AXEOS_VERSION, AuthenticationRequired, ProbeTransport,
                               UnknownDevice, http_json, token)
from miner_discovery import manual_address

PUBLIC_FIELDS = frozenset({
    "ASICModel", "boardVersion", "version", "axeOSVersion", "macAddr", "asicCount",
    "uptimeSeconds", "runningPartition", "deviceModel", "defaultFrequency", "defaultVoltage",
    "frequencyOptions", "voltageOptions", "swarmColor", "stratumURL", "stratumPort", "stratumUser",
    "stratumTLS", "stratumProtocol", "isUsingFallbackStratum", "poolConnectionInfo",
})
PUBLIC_TOKENS = {"ASICModel": AXEOS_CHIPS}
PUBLIC_PATTERNS = {"version": AXEOS_VERSION, "axeOSVersion": AXEOS_VERSION, "boardVersion": AXEOS_BOARD}


def shape(payload):
    result = {"json_type": type(payload).__name__}
    if isinstance(payload, dict):
        result["fields"] = {key: type(payload[key]).__name__ for key in sorted(payload.keys() & PUBLIC_FIELDS)}
        result["other_field_count"] = len(payload.keys() - PUBLIC_FIELDS)
        result["identifiers"] = {}
        for key, values in PUBLIC_TOKENS.items():
            if key in payload:
                value = payload[key]
                result["identifiers"][key] = value if value in values else "[redacted]"
        for key, pattern in PUBLIC_PATTERNS.items():
            if key in payload:
                result["identifiers"][key] = token(payload[key], pattern) or "[redacted]"
    return result


def diagnose(address, *, timeout=3, http_probe=http_json):
    address = str(manual_address(address))
    if not 0.1 <= timeout <= 5:
        raise ValueError("Use a timeout in 0.1–5 seconds")
    endpoints = {}

    def request(ip, endpoint, deadline):
        report = {"http_status": None}
        endpoints[endpoint] = report
        try:
            payload = http_probe(ip, endpoint, deadline, report=report)
        except AuthenticationRequired:
            report["reason"] = "http_access_denied"
            raise
        except TimeoutError:
            report["reason"] = "management_timeout"
            raise
        except OSError as exc:
            report["reason"] = ("network_permission_denied" if exc.errno in (errno.EACCES, errno.EPERM)
                                else "management_transport_failed")
            raise
        except (ValueError, http.client.HTTPException, RecursionError):
            report["reason"] = ("unrecognized_or_malformed_response" if report["http_status"] in (None, 200)
                                else "http_request_unsuccessful")
            raise
        report.update(shape(payload))
        return payload

    result = {"address": address, "endpoints": endpoints}
    try:
        evidence = ADAPTERS["axeos"].identify(address, ProbeTransport(time.monotonic() + timeout, request))
    except UnknownDevice as exc:
        code = str(exc)
        result.update(status="unavailable",
                      reason=code if code.startswith("axeos_") and code.replace("_", "").isalnum()
                      else endpoints.get(AXEOS_INFO, {}).get("reason", "unrecognized_axeos_response"))
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        result.update(status="unavailable",
                      reason=endpoints.get(AXEOS_INFO, {}).get("reason", "management_unavailable"))
    else:
        result.update(status="identified", schema=evidence.metadata["identification_schema"],
                      configuration_observed=evidence.configuration_observed,
                      primary_pool_reason=evidence.configuration_reason)
        if "primary_pool_tls_mode" in evidence.metadata:
            result["primary_pool_tls_mode"] = evidence.metadata["primary_pool_tls_mode"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", required=True, help="One explicitly approved literal IP address")
    parser.add_argument("--timeout", type=float, default=3)
    args = parser.parse_args()
    try:
        result = diagnose(args.ip, timeout=args.timeout)
    except ValueError:
        parser.error("Supply a literal unicast IP address and a timeout from 0.1 to 5 seconds")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result["status"] == "identified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
