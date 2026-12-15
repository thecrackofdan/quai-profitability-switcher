#!/usr/bin/env python3
"""Read-only Phase 5 entry point for source-reviewed AxeOS firmware."""

import argparse
import http.client
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from collect import MAX_RESPONSE_BYTES, decode_telemetry
from hardware_adapters import (AXEOS_INFO, AuthenticationRequired, AxeOSAdapter,
                               ResponseSocket, connect, http_json, payout_identity)
from inventory import WORKER_ENDPOINT, classify_address, parse_workers
from miner_discovery import manual_address
from persistent import state_row
from profitability import MODEL, timestamp
from switching import (Contradiction, Controller, Device, HardwareState, Mode,
                       Recommendation, Session, Unsupported, config_key)


class AxeOSControl:
    """Stock ESP-Miner v2.4.2 primary username plan and simulated operation sequence."""

    def __init__(self, transport, *, simulated=False, active_username=None):
        self.transport = transport
        self.simulated = simulated is True
        self.active_username = active_username if self.simulated else None

    def read(self, deadline):
        payload = self.transport("GET", AXEOS_INFO, None, deadline)
        if not isinstance(payload, dict) or payload.get("version") not in ("2.4.2", "v2.4.2"):
            raise Unsupported
        # This exact branch corroborates the old status schema and the reported MAC.
        class SnapshotTransport:
            def http(self, address, path):
                if path != AXEOS_INFO:
                    raise Unsupported
                return payload

        device = AxeOSAdapter().identify(None, SnapshotTransport())
        if (device.metadata.get("identification_schema") != "legacy_v2.4.2"
                or not device.stable_identifier or not device.pool
                or device.pool.target[0] != "stratum+tcp"):
            raise Unsupported
        active = self.active_username(deadline) if self.active_username else None
        return HardwareState(device.stable_identifier, device.firmware, device.algorithm,
                             device.pool.target, payload["stratumUser"], active)

    def operations(self, after):
        return (
            ("PATCH", "/api/system", {"stratumUser": after.username}),
            ("GET", AXEOS_INFO, None),
            ("POST", "/api/system/restart", None),
        )

    def replace(self, before, after, deadline):
        if not self.simulated:
            raise Unsupported
        if self.read(deadline) != before or (before.identity, before.firmware, before.algorithm,
                                             before.endpoint) != (after.identity, after.firmware,
                                                                  after.algorithm, after.endpoint):
            raise Contradiction
        old, new = payout_identity(before.username), payout_identity(after.username)
        if (not old or not new or old[0] != new[0] or old[1][:4] != new[1][:4]
                or classify_address(old[1]) == classify_address(new[1])):
            raise Contradiction
        patch, _, restart = self.operations(after)
        self.transport(*patch, deadline)
        if config_key(self.read(deadline)) != config_key(after):
            raise Contradiction
        self.transport(*restart, deadline)


def worker_feed(port, *, clock=time.time):
    """Observe the local trusted go-quai worker endpoint without persisting data."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid worker API port")

    def fetch(deadline):
        with connect("127.0.0.1", port, deadline) as sock:
            sock.sendall(f"GET {WORKER_ENDPOINT} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                         "Cache-Control: no-cache\r\nConnection: close\r\n\r\n".encode("ascii"))
            with http.client.HTTPResponse(ResponseSocket(sock, deadline)) as response:
                response.begin()
                if response.status != 200:
                    raise OSError("worker endpoint failed")
                body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise Contradiction
        try:
            workers = parse_workers(decode_telemetry(body), clock())
        except (ValueError, RecursionError):
            raise Contradiction from None
        return [
            Session(algorithm, name, address, datetime.fromisoformat(row["connected_at"]).timestamp(),
                    datetime.fromisoformat(row["last_share_at"]).timestamp() if row["last_share_at"] else None,
                    row["shares_valid"])
            for (algorithm, name, address), row in workers.items()
            if row["connection_state"] == "connected"
        ]

    return fetch


def recommendation_reader(path, device, *, max_age=120, clock=time.time):
    """Consume the most recent committed protocol observation, including HOLDs."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"

    def latest():
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT timestamp, payload FROM profitability_observations "
                             "WHERE device=? ORDER BY id DESC LIMIT 1", (device,)).fetchone()
            saved = state_row(db, device)
        if row is None or saved is None:
            return None
        stamp, raw = row
        report = json.loads(raw)
        if (report.get("model") != MODEL or report.get("device") != device
                or report.get("action") != "RECOMMEND"):
            return None
        state = json.loads(saved[0])
        engine = state["engine"]
        last_switch = engine["last_switch"]
        if (engine["last_observation"] != stamp or (last_switch is not None and last_switch >= stamp)
                or state["current_asset"] != report["current_asset"]
                or engine["candidate"] != report["recommended_asset"]
                or state["last_hash"] != report["block_hash"]):
            return None
        now = clock()
        stamps = (stamp, timestamp(report["snapshot_timestamp"]), timestamp(report["head_timestamp"]),
                  timestamp(report["prices"]["observed_at"]))
        if not all(0 <= now - value <= max_age for value in stamps):
            return None
        return Recommendation(device, report["algorithm"], report["current_asset"],
                              report["recommended_asset"], stamp, report["prices"].get("qi_price_kind"))

    return latest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experimental-switching", action="store_true")
    parser.add_argument("--mode", choices=(Mode.SHADOW.value, Mode.DRY_RUN.value), default="shadow")
    parser.add_argument("--adapter", choices=("axeos", "dg1", "avalon", "gpu"), required=True)
    parser.add_argument("--ip", required=True)
    parser.add_argument("--device-config", type=Path, required=True)
    parser.add_argument("--policy-db", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--stats-port", type=int, default=3336)
    parser.add_argument("--private-plan", type=Path, help="Create a new mode-0600 file with the exact dry-run plan")
    args = parser.parse_args()
    if not args.experimental_switching:
        print(json.dumps({"status": "disabled"}))
        return 0
    if args.adapter != "axeos":
        print(json.dumps({"status": "unsupported"}))
        return 1

    try:
        if args.private_plan and args.mode != Mode.DRY_RUN.value:
            raise ValueError
        if args.device_config.stat().st_mode & 0o077:
            raise PermissionError
        data = json.loads(args.device_config.read_text())
        data["endpoint"] = tuple(data["endpoint"])
        device = Device(**data)
        policy_db, journal = args.policy_db.resolve(), args.journal.resolve()
        if policy_db == journal or (journal.exists() and policy_db.exists() and journal.samefile(policy_db)):
            raise ValueError
        ip = str(manual_address(args.ip))

        def get_only(method, path, body, deadline):
            if (method, path, body) != ("GET", AXEOS_INFO, None):
                raise Unsupported
            try:
                return http_json(ip, path, deadline)
            except AuthenticationRequired:
                raise PermissionError from None

        controller = Controller(journal, AxeOSControl(get_only), worker_feed(args.stats_port),
                                recommendation_reader(policy_db, device.name), experimental=True)
        result = controller.run(device, args.mode)
        output = {"status": result.status, "observed_asset": result.observed_asset,
                  "intended_asset": result.intended_asset}
        if result.plan:
            if args.private_plan:
                fd = os.open(args.private_plan, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as stream:
                    json.dump({"device": device.name, "token": result.plan.token,
                               "operations": result.plan.operations,
                               "rollback_operations": controller.hardware.operations(result.plan.before)},
                              stream, indent=2)
            output["operations"] = [{"method": method, "path": path, "fields": sorted(body or {})}
                                    for method, path, body in result.plan.operations]
        print(json.dumps(output))
        return int(result.status not in {"shadow", "dry_run", "unchanged"})
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        print(json.dumps({"status": "preflight_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
