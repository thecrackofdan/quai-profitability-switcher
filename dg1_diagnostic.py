#!/usr/bin/env python3
"""Print a redacted DG Home 1 HTTP and schema report without writing SQLite."""

import argparse
import errno
import json
import re
import time
from http.client import HTTPException
from pathlib import Path
from urllib import error, request

from collect import unique_fields
from dg1 import (MANAGEMENT_FIELDS, POOLS, STATS, Unavailable, check_devices, check_management,
                 decode_response, prepare_get)

# Only public protocol keys can appear in output. A device can put arbitrary
# strings, including secrets, in JSON keys as well as values.
ROOT_FIELDS = {"INFO", "STATUS", "POOLS", "STATS", "type", "model", "minertype", "miner_version",
               "minerVersion", "firmwareVersion", "firmware_version", "Device Total Rejected",
               "Device Total Work", "Device Rejected%"}
INFO_FIELDS = {"type", "model", "minertype", "miner_version", "minerVersion", "firmwareVersion",
               "firmware_version", "hw_version", "dev_sn", "CompileTime"}
STATUS_FIELDS = {"STATUS", "status", "timestamp", "when", "api_version", "Msg", "Code", "Description"}
POOL_FIELDS = {"index", "status", "url", "user", "password", "priority", "accepted", "rejected",
               "stale", "getworks", "diffs", "diffa", "diffr", "diff1", "diff", "lsdiff", "lstime"}
STATS_FIELDS = {"rate_unit", "rate_5s", "rate_15m", "rate_30m", "rate_avg", "rate_ideal",
                "elapsed", "chain", "chain_num", "fan", "fan_num", "hwp_total"}
MODEL = re.compile(r"DG(?:[ -]?Home[ -]?1|1-Home|1(?:\+|-Lite)?|2(?:-Mini)?|-Hydro1)", re.I)
VERSION_NUMBER = r"V?[0-9]{1,2}(?:\.[0-9]{1,2}){2,3}"
VERSION = re.compile(
    rf"(?:{MODEL.pattern}[_ -])?{VERSION_NUMBER}(?:_[0-9]{{8}}\.[0-9]{{4}}_RELEASE)?", re.I
)
IDENTIFIER_FIELDS = {
    **dict.fromkeys(("type", "model", "minertype"), MODEL),
    **dict.fromkeys(("miner_version", "minerVersion", "firmware_version", "firmwareVersion"), VERSION),
}
# Diagnostic vocabulary only. Verification has its own stricter allowlist.
PUBLIC_POOL_STATUS = ("Alive", "Standby", "Dead", "Disabled", "Inactive", "Unknown", "Unused",
                      "Offline", "Online", "Active", "Rejecting", "Testing", "")


def fields(value, public):
    obj = value if isinstance(value, dict) else {}
    return {"fields": sorted(obj.keys() & public),
            "other_field_count": len(obj.keys() - public),
            "json_type": type(value).__name__}


def summarize_payload(payload, endpoint):
    report = {"root": fields(payload, ROOT_FIELDS), "identifiers": {}}
    if not isinstance(payload, dict):
        return report
    info = payload.get("INFO")
    for section, obj in (("root", payload), ("INFO", info)):
        if isinstance(obj, dict):
            for key, pattern in IDENTIFIER_FIELDS.items():
                if key in obj:
                    value = obj[key]
                    report["identifiers"][f"{section}.{key}"] = (
                        value if isinstance(value, str) and pattern.fullmatch(value) else "[redacted]"
                    )
    report["info"] = fields(info, INFO_FIELDS)
    if isinstance(info, list):
        report["info_rows"] = [fields(row, INFO_FIELDS) for row in info[:16]]
    status = payload.get("STATUS")
    report["status"] = fields(status, STATUS_FIELDS)
    stamp = status.get("timestamp") if isinstance(status, dict) else None
    if type(stamp) is int and 946684800 <= stamp <= 4102444800:
        age = time.time() - stamp
        report["timestamp_state"] = "future" if age < 0 else "fresh" if age <= 180 else "stale"
        if abs(age) <= 86400:
            report["timestamp_age_seconds"] = round(age, 1)
    else:
        report["timestamp_state"] = "missing_or_not_unix_seconds"
    list_key, row_fields = ("POOLS", POOL_FIELDS) if endpoint == POOLS else ("STATS", STATS_FIELDS)
    rows = payload.get(list_key)
    report["rows_type"] = type(rows).__name__
    if isinstance(rows, list):
        report["row_count"] = len(rows)
        summaries = []
        # Three pool slots are expected. Keep output bounded for malformed responses.
        for row in rows[:16]:
            summary = fields(row, row_fields)
            if endpoint == POOLS and isinstance(row, dict):
                value = row.get("status")
                public_label = isinstance(value, str) and value in PUBLIC_POOL_STATUS
                summary.update(status_present="status" in row, status_type=type(value).__name__,
                               status=value if public_label else "[redacted]" if "status" in row else None,
                               empty_url=row.get("url") == "", empty_user=row.get("user") == "")
                if isinstance(value, str) and not public_label:
                    normalized = value.strip().lower()
                    equivalent = next((label for label in PUBLIC_POOL_STATUS
                                       if label.lower() == normalized), None)
                    if equivalent is not None:
                        summary["status_normalized_hint"] = equivalent
            summaries.append(summary)
        report["pool_rows" if endpoint == POOLS else "stats_rows"] = summaries
    return report


def challenge_schemes(headers):
    schemes = set()
    if headers is not None:
        for value in headers.get_all("WWW-Authenticate", []):
            for item in request.parse_http_list(value):
                match = re.match(r"(basic|digest|bearer|negotiate|ntlm)(?:\s+|$)", item.strip(), re.I)
                if match:
                    schemes.add(match[1].lower())
    return sorted(schemes)


def open_get(device, endpoint, authenticate):
    opener, req = prepare_get(device, endpoint, authenticate=authenticate)
    return opener.open(req, timeout=5)


def read_endpoint(device, endpoint, authenticate=False):
    result = {"http_status": None, "authentication_challenges": []}
    try:
        with open_get(device, endpoint, authenticate) as response:
            result.update(http_status=response.status,
                          authentication_challenges=challenge_schemes(getattr(response, "headers", None)))
            try:
                payload = decode_response(response)
            except (ValueError, RecursionError):
                result["error"] = "malformed_json"
            else:
                result["schema"] = summarize_payload(payload, endpoint)
    except error.HTTPError as exc:
        with exc:
            result.update(http_status=exc.code, authentication_challenges=challenge_schemes(exc.headers),
                          error="http_error")
    except Unavailable:
        result["error"] = "authentication_configuration_unavailable"
    except (OSError, HTTPException, ValueError, IndexError, KeyError) as exc:
        result["error"] = "transport_or_authentication_error"
        cause = getattr(exc, "reason", exc)
        if getattr(cause, "errno", None) in (errno.EPERM, errno.EACCES):
            result["error"] = "network_permission_denied"
    return result


def diagnose(devices):
    devices = [check_management(device) for device in devices]
    if len({device["address"] for device in devices}) != len(devices):
        raise ValueError("Duplicate configured device address")
    results = []
    for device in devices:
        endpoints = {}
        for endpoint in (POOLS, STATS):
            result = read_endpoint(device, endpoint)
            auth = device.get("auth", "none")
            if result["http_status"] == 401 and auth in result["authentication_challenges"]:
                authenticated = read_endpoint(device, endpoint, authenticate=True)
                authenticated["initial_http_status"] = result["http_status"]
                authenticated["authentication_retry_attempted"] = auth
                authenticated["authentication_challenges"] = sorted(set(
                    authenticated["authentication_challenges"] + result["authentication_challenges"]
                ))
                result = authenticated
            endpoints[endpoint] = result
        results.append({"device_address": device["address"], "endpoints": endpoints})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--ip", action="append", help="Explicit ASIC IP, repeat once per device")
    target.add_argument("--config", type=Path, help="Existing DG1 configuration including auth references")
    parser.add_argument("--https", action="store_true", help="Use HTTPS for explicit IP targets")
    args = parser.parse_args()
    if args.config and args.https:
        parser.error("--https only applies with --ip")
    try:
        if args.config:
            configured = check_devices(json.loads(args.config.read_text(), object_pairs_hook=unique_fields))
            devices = [{k: v for k, v in row.items() if k in MANAGEMENT_FIELDS} for row in configured]
        else:
            devices = [{"address": value, "scheme": "https" if args.https else "http"} for value in args.ip]
        report = diagnose(devices)
    except (OSError, ValueError, RecursionError):
        parser.error("Could not read or validate explicit device configuration")
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if all("schema" in e for d in report for e in d["endpoints"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
