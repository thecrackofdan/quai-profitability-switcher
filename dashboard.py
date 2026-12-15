#!/usr/bin/env python3
"""Local, authenticated QUAI/QI dashboard with read-only mining integration."""

import argparse
import base64
import fcntl
import hmac
import io
import json
import os
import secrets
import sqlite3
import stat
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Lock, Thread

from collect import decode_telemetry
from dashboard_runtime import Runtime, legacy_policy, legacy_state, prepare_evaluations, read_report
from hardware_adapters import AXEOS_INFO, http_json, payout_identity
from firmware_registry import assess_observation, public_profiles
from inventory import address_bytes
from miner_discovery import PRIVATE_RANGES, manual_address
from payout_detection import DetectionReader, upstream_for
from persistent import DEFAULT_DB
from profitability import utc_stamp
from shadow import port_number
from switch_preflight import AxeOSControl, recommendation_reader, worker_feed
from switching import Controller, Device, Mode, digest

ASSETS = Path(__file__).resolve().parent / "web"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
READS = {"/api/status", "/api/settings", "/api/subnets"}
MUTATIONS = {"/api/settings", "/api/discover", "/api/register", "/api/refresh", "/api/preview",
             "/api/detect", "/api/identify", "/api/check-rpc"}
MAX_BODY = 16_384


class RequestBusy(Exception):
    pass


class Application:
    def __init__(self, workspace, *, controller_db=None, hardware_db=None, profiles_path=None,
                 rpc_port=9200, stats_port=3336, legacy_interval=None, provider=None, chain_provider=None,
                 startup_network=None):
        from dashboard_discovery import Discovery
        from dashboard_settings import Store

        self.workspace = Path(workspace).resolve()
        self.policy_db = self.workspace / "evaluations.sqlite3"
        self.source = Path(controller_db).resolve() if controller_db else None
        settings_db = self.workspace / "settings.sqlite3"
        if self.source is not None and (self.source in (self.policy_db, settings_db)
                or any(path.exists() and self.source.exists() and path.samefile(self.source)
                       for path in (self.policy_db, settings_db))):
            raise ValueError("Use a workspace distinct from the controller database")
        self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        prepare_evaluations(self.policy_db)
        self.global_history, self.history = legacy_state(self.source)
        migrations = {key: policy for key, state in self.history.items()
                      if (policy := legacy_policy(state, legacy_interval)) is not None}
        self.store = Store(settings_db, legacy_policy(self.global_history, legacy_interval),
                           legacy_devices=migrations)
        revision, settings = self.store.read()
        if startup_network is not None and startup_network != settings["network"]:
            _, settings = self.store.update(revision, {"network": startup_network}, profiles={}, devices={})
        stats_port = settings["network"].get("stats_port", stats_port)
        self.discovery = Discovery(self.workspace, hardware_db=hardware_db, profiles_path=profiles_path,
                                   stats_port=stats_port, inventory_db=self.source)
        self.connection_lock = Lock()
        self.connection_entry = None
        self.fixed_connection = provider is not None or chain_provider is not None
        self.detection_reader = DetectionReader(self.discovery)
        self.detections = {}
        self.runtime = Runtime(self.policy_db, self.source, self.store, self.discovery,
                               rpc_port=rpc_port, stats_port=stats_port, provider=provider,
                               device_history=self.history, global_history=self.global_history,
                               legacy_interval=legacy_interval, chain_provider=chain_provider,
                               read_detection=self.read_detection, observe_detection=self.observe_detection,
                               get_connection=None if self.fixed_connection else self.connection)
        self.stats_port = stats_port
        self.csrf = secrets.token_urlsafe(32)
        self.operations = Lock()

    def connection(self, settings):
        from rpc_health import MonitoredProvider, OFFICIAL, OFFICIAL_IDENTITY_VERSION

        config = settings["network"]
        key = digest(sorted(config.items()), (OFFICIAL_IDENTITY_VERSION, OFFICIAL)
                     if config["kind"] == "official" else None)
        with self.connection_lock:
            if self.connection_entry is None or self.connection_entry[0] != key:
                self.connection_entry = (key, MonitoredProvider(config))
            return self.connection_entry

    def network_status(self, settings):
        if self.fixed_connection:
            return None, {"kind": "remote" if self.runtime.remote else "local", "configured": True}, self.runtime.remote
        context, connection = self.connection(settings)
        return context, connection.status(), connection.kind != "local"

    def detection_key(self, settings, row):
        from dashboard_settings import effective

        payout = effective(settings, row["device_id"])["payout"]
        return (settings["profile"] or "local", row["device_id"], row.get("address"),
                row.get("adapter"), row.get("manufacturer"), row.get("model"), row.get("algorithm"),
                row.get("firmware"), row.get("latest_status"), row.get("identity_basis"),
                row.get("last_seen_at"), payout["quai"], payout["qi"])

    def read_detection(self, settings, row):
        entry = self.detections.get((settings["profile"] or "local", row["device_id"]))
        if entry and entry[0] == self.detection_key(settings, row) and 0 <= time.time() - entry[1] <= 180:
            return entry[2]
        return {"detection": "unavailable", "upstream": upstream_for(None, None, {}),
                "verification": "unavailable", "basis": "unavailable", "observed_at": None}

    def observe_detection(self, settings, row):
        from dashboard_settings import effective

        profile = settings["profile"] or "local"
        payout = effective(settings, row["device_id"])["payout"]
        result = self.detection_reader.detect(row, profile, payout)
        checked_at = time.time()
        result = {**result, "checked_at": checked_at}
        self.detections[profile, row["device_id"]] = (self.detection_key(settings, row), checked_at, result)
        return result

    def devices(self, settings, *, remote=None):
        from dashboard_settings import effective, management

        result = []
        profile = settings["profile"] or "local"
        if profile not in self.discovery.profiles:
            return result
        for row in self.discovery.devices(profile):
            device = row["device_id"]
            options = effective(settings, device)
            flags = management(settings, device)
            detection = self.read_detection(settings, row)
            exact = detection["detection"] in {"QUAI", "QI"}
            age = time.time() - row.get("last_seen_at", 0)
            identified = row.get("latest_status") == "identified" and row.get("identity_basis") == "device_identifier"
            identity_changed = bool(detection.get("identity_changed"))
            fresh = identified and 0 <= age <= 180 and not identity_changed
            recent = row.get("verification_at_observation", "unavailable")
            match = row.get("stratum_agreement_at_observation")
            verified = fresh and recent == "verified"
            payout = (detection["detection"] if exact else
                      row.get("configured_payout_asset") if fresh and not flags["managed"] else None)
            verification = ("independently verified at observation" if verified else
                            "configured-only at observation" if fresh and match == "configured_identity_matches" else
                            "historical · " + recent if not fresh and recent != "unavailable" else recent if fresh else "unavailable")
            if "checked_at" in detection:
                verification = detection["verification"]
            compatibility = assess_observation(
                {**row, "latest_status": "identity_changed"} if identity_changed else row, fresh=fresh)
            if identity_changed:
                compatibility["blockers"] = ["The live identity or firmware disagrees with the inventory. Identify the device again."]
            compatibility["active_verified"] = bool(fresh and (
                detection["verification"] == "verified" if "checked_at" in detection else verified))
            is_axe = row.get("adapter") == "axeos" and compatibility["write_simulated"]
            switching = ("Dry-run candidate. Active-primary evidence is required for Apply." if is_axe else
                         "Vendor-documented write tested in simulation. Apply remains locked." if compatibility["write_simulated"] else
                         "Unsupported for writes on this model or firmware.")
            supported_algo = row.get("algorithm") in {"sha256", "scrypt", "kawpow"}
            result.append(dict(id=device, name=options["name"] or row.get("model") or "Registered miner",
                               address=row["address"], registered_address=row.get("registered_address"),
                               operator_hints=row.get("operator_hints", {}),
                               manufacturer=row.get("manufacturer"), model=row.get("model"),
                               algorithm=row.get("algorithm"), firmware=row.get("firmware"),
                               identification=("identity changed" if identity_changed else
                                               row.get("latest_status") if fresh else
                                               "historical identification" if identified else
                                               row.get("latest_status", "unavailable")),
                               configuration=row.get("configuration_state") if fresh else "unavailable or stale",
                               verification=verification, payout_asset=payout,
                               capabilities=row.get("capabilities", []), managed=flags["managed"],
                               detection=detection["detection"], detection_basis=detection["basis"],
                               configured_match=detection.get("configured_match", "unavailable"),
                               active_match=detection.get("active_match", "unavailable"),
                               upstream=detection["upstream"], switch_state="production_apply_locked",
                               switching=switching, compatibility=compatibility, shadow_eligible=bool(
                                   identified and not identity_changed
                                   and self.runtime.supported_profile(profile, remote) and supported_algo
                                   and (exact if flags["managed"] else ((verified and payout) or options["current"]))),
                               preview=is_axe and fresh and not remote
                               and settings["mode"] == "dry-run"))
        return result

    def read(self, path):
        from dashboard_settings import CHOICES, PRESETS, public

        revision, settings = self.store.read()
        if path == "/api/settings":
            return {"csrf": self.csrf, "revision": revision, "settings": public(settings), "choices": CHOICES,
                    "presets": PRESETS, "firmware_profiles": public_profiles()}
        if path == "/api/subnets":
            return self.discovery.subnets()
        profile = settings["profile"] or "local"
        context, provider, remote = self.network_status(settings)
        devices = self.devices(settings, remote=remote)
        local = self.runtime.supported_profile(profile, remote)
        evaluations = []
        if local:
            for row in devices:
                report = read_report(self.policy_db, device=row["id"], network_context=context)
                if report["status"] == "missing" and not remote:
                    report = read_report(self.source, device=row["id"])
                evaluations.append({**report, "device": row["id"], "name": row["name"]})
                row["last_switch"] = report.get("last_switch")
                row["cooldown_remaining"] = report.get("cooldown_remaining")
                if row["last_switch"] is None:
                    imported = self.history.get(row["id"], self.global_history)
                    last_switch = imported.get("engine", {}).get("last_switch")
                    if last_switch is not None:
                        row["last_switch"] = utc_stamp(last_switch)
                        old = legacy_policy(imported)
                        if old:
                            row["cooldown_remaining"] = max(0, last_switch + old["cooldown_seconds"] - time.time())
        current = [row for row in evaluations if row["status"] == "available"]
        evaluation = (max(current, key=lambda row: row["evaluated_at"]) if current else
                      self.runtime.current_report(context, historical=not remote)) if local else {"status": "unsupported"}
        notice = (self.runtime.error if local else
                  "This profile supplies Stratum observations. Live profitability uses the local node profile.")
        if profile not in self.discovery.profiles:
            notice = "The saved node profile is unavailable. Select a configured profile in Settings."
        elif settings["mode"] == "disabled":
            notice = "Scheduled evaluation is disabled. Saved observations are shown when available."
        if evaluation.get("prices", {}).get("qi_price_kind") == "protocol_implied_price":
            warning = "The QI quote is derived from the same reward ratio. This is a monitoring signal."
            notice = f"{notice} {warning}" if notice else warning
        capability = provider.get("capability", {})
        if capability.get("status") == "unavailable":
            reason = capability.get("reason") or "The selected RPC cannot provide current mining data."
            hold = {"status": "unavailable", "action": "HOLD", "reason": reason,
                    "confidence": "unavailable", "actionable": False}
            evaluation = {**evaluation, **hold}
            evaluations = [{**row, **hold} for row in evaluations]
        elif evaluation.get("status") in {"missing", "unsupported"}:
            evaluation.update(action="HOLD", reason="Waiting for verified profitability data.",
                              confidence="unavailable", actionable=False)
        return dict(mode=settings["mode"], profile=profile, profiles=sorted(self.discovery.profiles),
                    provider={**provider, "actionable": False},
                    devices=devices, evaluation=evaluation, evaluations=evaluations,
                    stratum=self.discovery.stratum(profile) if profile in self.discovery.profiles else
                    {"status": "unavailable", "connected": {}}, notice=notice)

    def mutate(self, path, body):
        from dashboard_settings import network_settings, public

        if not self.operations.acquire(blocking=False):
            raise RequestBusy
        try:
            _, settings = self.store.read()
            profile = settings["profile"] or "local"
            if path == "/api/settings":
                if set(body) != {"revision", "patch"}:
                    raise ValueError("Send a settings revision and patch.")
                known = ({row["device_id"] for row in self.discovery.devices(profile)}
                         if profile in self.discovery.profiles else set())
                patch = body["patch"]
                if not isinstance(patch, dict):
                    raise ValueError("Invalid settings patch")
                if "network" in patch:
                    network = network_settings(patch["network"])
                    if (network["kind"] == "local" and self.discovery.provisioned_local
                            and network.get("stats_port", 3336) != self.stats_port):
                        raise ValueError("Local statistics port conflicts with the provisioned node profile")
                revision, updated = self.store.update(body["revision"], patch,
                                                      profiles=self.discovery.profiles, devices=known)
                if "network" in patch and updated["network"]["kind"] == "local":
                    self.discovery.local_stats_port(updated["network"].get("stats_port", 3336))
                return {"revision": revision, "settings": public(updated)}
            if path == "/api/check-rpc":
                if body or self.fixed_connection:
                    raise ValueError("RPC check is unavailable")
                _, connection = self.connection(settings)
                previous = connection.status()["capability"]["checked_at"]
                report = connection.check()
                if report["capability"]["checked_at"] != previous:
                    print(json.dumps({"event": "rpc_capability", **report}), flush=True)
                return report
            if path == "/api/discover":
                return self.discovery.discover(body, profile)
            if path == "/api/register":
                return self.discovery.register(body, profile)
            if path == "/api/refresh":
                return self.discovery.refresh(body, profile)
            if path in {"/api/detect", "/api/identify"}:
                if set(body) != {"id"} or not isinstance(body["id"], str):
                    raise ValueError("Select one miner.")
                if path == "/api/identify":
                    return self.discovery.identify(body["id"], profile)
                return self.observe_detection(settings, self.discovery.device(body["id"], profile))
            return self.preview(body, settings)
        finally:
            self.operations.release()

    def preview(self, body, settings):
        from dashboard_settings import effective, management

        if set(body) != {"id"} or not isinstance(body["id"], str):
            raise ValueError("Select one miner for preview.")
        if settings["mode"] != "dry-run":
            return {"status": "dry_run_required"}
        context, _, remote = self.network_status(settings)
        if remote or context != self.runtime.network_context or not self.discovery.is_local(settings["profile"]):
            return {"status": "unsupported_node_profile"}
        profile_name = settings["profile"] or "local"
        profile = self.discovery.profiles.get(profile_name or "local")
        row = next((row for row in self.discovery.devices(profile_name) if row["device_id"] == body["id"]), None)
        if (not row or row.get("adapter") != "axeos" or row.get("firmware") not in {"2.4.2", "v2.4.2"}
                or row.get("latest_status") != "identified" or not 0 <= time.time() - row["last_seen_at"] <= 180):
            return {"status": "unsupported_or_stale_hardware"}
        payout = effective(settings, body["id"])["payout"]
        if not payout.get("quai") or not payout.get("qi"):
            return {"status": "approved_payout_pair_required"}
        if management(settings, body["id"])["managed"]:
            detection = self.observe_detection(settings, row)
            if detection["detection"] not in {"QUAI", "QI"}:
                return {"status": "exact_current_payout_required"}
            if detection["upstream"]["compatibility"] != "documented":
                return {"status": "upstream_unverified"}
        read_recommendation = recommendation_reader(self.policy_db, body["id"])
        if (not self.runtime.matches_evaluation(settings, row) or not self.policy_db.exists()
                or read_recommendation() is None):
            return {"status": "no_fresh_recommendation"}
        address = manual_address(row["address"])
        if not any(address in private for private in PRIVATE_RANGES):
            return {"status": "private_management_address_required"}

        def get_only(method, path, data, deadline):
            if (method, path, data) != ("GET", AXEOS_INFO, None):
                raise PermissionError
            return http_json(str(address), path, deadline)

        adapter = AxeOSControl(get_only)
        state = adapter.read(time.monotonic() + 3)
        if (not self.discovery.matches_identity(profile_name, body["id"], state.identity)
                or state.firmware != row["firmware"]):
            return {"status": "identity_mismatch"}
        worker, _ = payout_identity(state.username)
        if (profile is None or (state.endpoint[1], state.endpoint[2]) != (
                profile["stratum_host"].strip("[]").lower(), profile["algorithm_ports"].get(state.algorithm))):
            return {"status": "stratum_destination_mismatch"}
        device = Device(body["id"], state.identity, state.firmware, state.algorithm, state.endpoint,
                        worker, address_bytes(payout["quai"])[0], payout["quai"], payout["qi"])
        controller = Controller(self.workspace / "previews.sqlite3", adapter, worker_feed(settings["network"].get("stats_port", self.stats_port)),
                                read_recommendation, experimental=True, timeout=5)
        outcome = controller.run(device, Mode.DRY_RUN)
        return {"status": outcome.status, "observed_asset": outcome.observed_asset,
                "intended_asset": outcome.intended_asset,
                "operations": [{"method": method, "path": path, "fields": sorted(data or {})}
                               for method, path, data in outcome.plan.operations] if outcome.plan else []}


class Handler(BaseHTTPRequestHandler):
    server_version = "QuaiDashboard"
    sys_version = ""

    def log_message(self, *_):
        pass

    def reply(self, status, body, content_type="application/json", *, authenticate=False):
        self.close_connection = True
        self.send_response(status)
        headers = {
            "Content-Type": content_type, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; img-src 'self'; form-action 'self'; "
                                       "base-uri 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "Connection": "close",
            "Content-Length": str(len(body)),
        }
        if authenticate:
            headers["WWW-Authenticate"] = 'Basic realm="Quai local dashboard", charset="UTF-8"'
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, payload, **kwargs):
        self.reply(status, json.dumps(payload, allow_nan=False).encode(), **kwargs)

    def send_error(self, code, message=None, explain=None):
        self.json(code, {"error": "Request rejected."})

    def header_is(self, name, expected):
        values = self.headers.get_all(name, [])
        return len(values) == 1 and hmac.compare_digest(values[0].encode("utf-8"), expected.encode("utf-8"))

    def authorized(self):
        if not self.header_is("Host", self.server.authority):
            self.json(403, {"error": "Use the configured loopback address."})
            return False
        if not self.header_is("Authorization", self.server.authorization):
            self.json(401, {"error": "Operator credentials required."}, authenticate=True)
            return False
        return True

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def dispatch(self, modifying):
        from dashboard_settings import Conflict

        if not self.authorized():
            return
        if modifying and (not self.header_is("Origin", self.server.origin)
                          or not self.header_is("X-CSRF-Token", self.server.csrf)):
            self.json(403, {"error": "Same-origin request and CSRF token required."})
            return
        try:
            if not modifying and self.path in STATIC:
                name, content_type = STATIC[self.path]
                self.reply(200, (ASSETS / name).read_bytes(), content_type)
                return
            if modifying and self.path in MUTATIONS:
                if (self.headers.get_all("Transfer-Encoding") or not self.header_is("Content-Type", "application/json")
                        or len(lengths := self.headers.get_all("Content-Length", [])) != 1
                        or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 5
                        or not 0 < (length := int(lengths[0])) <= MAX_BODY):
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                body = decode_telemetry(raw)
                if not isinstance(body, dict):
                    raise ValueError
                payload = self.server.application.mutate(self.path, body)
            elif not modifying and self.path in READS:
                payload = self.server.application.read(self.path)
            else:
                self.json(404, {"error": "Route unavailable."})
                return
            self.json(200, payload)
        except RequestBusy:
            self.json(503, {"error": "Another dashboard operation is running. Try again shortly."})
        except Conflict:
            self.json(409, {"error": "Settings have changed. Reload before saving."})
        except (ValueError, TypeError, KeyError, RecursionError):
            self.json(400, {"error": "Request rejected. Check the submitted settings or discovery targets."})
        except (OSError, sqlite3.Error):
            self.json(503, {"error": "Requested data or service is unavailable."})


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, password, application):
        self.slots = BoundedSemaphore(16)
        self.application = application
        self.authorization = "Basic " + base64.b64encode(f"operator:{password}".encode()).decode()
        self.csrf = application.csrf
        super().__init__(("127.0.0.1", port), Handler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.authority}"

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def process_request(self, request, address):
        if self.slots.acquire(blocking=False):
            try:
                super().process_request(request, address)
            except BaseException:
                self.slots.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, request, address):
        pass


def private_password(path):
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise PermissionError
            password = stream.read(256).strip()
            if len(password) < 32 or not password.isascii() or not password.isprintable():
                raise ValueError
            return password
    password = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as stream:
        stream.write(password + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return password


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=port_number, default=8765)
    parser.add_argument("--rpc-port", type=port_number, help="Select Local RPC with this loopback port")
    parser.add_argument("--stats-port", type=port_number, help="Select the local Stratum statistics port")
    parser.add_argument("--workspace", type=Path, default=Path.home() / ".local/state/quai-switcher/dashboard")
    parser.add_argument("--controller-db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--hardware-db", type=Path)
    parser.add_argument("--profiles", type=Path)
    parser.add_argument("--legacy-interval", type=float)
    parser.add_argument("--remote-rpc", help="Trusted HTTPS Quai zone endpoint")
    parser.add_argument("--secondary-rpc", help="Optional independent HTTPS corroboration endpoint")
    parser.add_argument("--chain-id", help="Expected chain ID for remote RPC")
    parser.add_argument("--genesis-hash", help="Expected zone genesis work-header hash for remote RPC")
    args = parser.parse_args()
    startup_network = None
    if args.remote_rpc:
        if not args.chain_id or not args.genesis_hash or args.rpc_port:
            parser.error("--remote-rpc requires --chain-id and --genesis-hash and excludes --rpc-port")
        startup_network = dict(kind="custom", url=args.remote_rpc,
                               chain_id=args.chain_id, genesis_hash=args.genesis_hash)
    elif args.chain_id or args.genesis_hash:
        parser.error("Custom RPC identity options require --remote-rpc")
    elif args.rpc_port or (args.stats_port and not args.secondary_rpc):
        startup_network = dict(kind="local", rpc_port=args.rpc_port or 9200, stats_port=args.stats_port or 3336)
    if args.secondary_rpc:
        if startup_network and startup_network["kind"] == "local":
            parser.error("Secondary RPC requires an HTTPS provider")
        startup_network = {**(startup_network or {"kind": "official"}), "secondary": args.secondary_rpc}
    workspace = args.workspace.resolve()
    try:
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        if workspace.stat().st_mode & 0o077:
            raise PermissionError
        fd = os.open(workspace / "service.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            app = Application(workspace, controller_db=args.controller_db, hardware_db=args.hardware_db,
                              profiles_path=args.profiles, rpc_port=args.rpc_port or 9200,
                              stats_port=args.stats_port or 3336, legacy_interval=args.legacy_interval,
                              startup_network=startup_network)
            password = private_password(workspace / "operator-password")
            with LocalServer(args.port, password, app) as server:
                print(f"Dashboard {server.origin}/. Sign in as operator.", flush=True)
                print(f"Password file {workspace / 'operator-password'}", flush=True)
                worker = Thread(target=app.runtime.run, daemon=True)
                worker.start()
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    app.runtime.end.set()
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        parser.exit(1, "Dashboard unavailable. Check workspace permissions, database inputs and local port.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
