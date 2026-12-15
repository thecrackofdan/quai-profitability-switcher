"""Evaluate dashboard policy through the existing controller in an isolated workspace."""

import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from threading import Event

from collect import collect_snapshot
from market_prices import AutomaticPrices, CoinGecko, NodeConversion
from persistent import ensure_device_table, save_protocol_observation, state_row, transaction
from profitability import DEFAULT_PRICE_AGE, assess_profitability, timestamp, utc_stamp
from shadow import poll

NETWORK_MAX_AGE = 180
REPORT_FIELDS = ("height", "zone_header_difficulty", "workshare_difficulties", "quai_value", "qi_value",
                 "preferred_asset", "advantage_pct", "action", "device", "algorithm", "reason",
                 "snapshot_timestamp", "head_timestamp", "threshold_pct", "tolerance_pct",
                 "min_polls", "consecutive", "sustain_remaining", "last_switch", "cooldown_remaining")


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def prepare_evaluations(path):
    """Reject unrelated SQLite databases and unsafe sidecar paths before writing."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("Invalid dashboard evaluation database")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        identity, = db.execute("PRAGMA application_id").fetchone()
        if identity != 0x51444245:
            if identity or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise ValueError("Expected a dedicated dashboard evaluation database")
            db.execute("PRAGMA application_id=0x51444245")


def legacy_state(path):
    """Read policy settings and cooldown history without opening the source for writes."""
    if path is None or not Path(path).is_file():
        return {}, {}
    with closing(readonly(path)) as db:
        db.execute("BEGIN")
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        global_row = state_row(db, None) if "controller_state" in names else None
        devices = (dict(db.execute("SELECT device,payload FROM device_profitability_state"))
                   if "device_profitability_state" in names else {})
    return (json.loads(global_row[0]) if global_row else {},
            {key: json.loads(payload) for key, payload in devices.items()})


def legacy_policy(state, interval=None):
    if not state.get("policy_key"):
        return None
    threshold, sustain, polls, cooldown, gap, *_ = state["policy_key"]
    # shadow.py normally persists a 1.5 × interval gap. CLI overrides can differ.
    inferred = gap / 1.5
    return dict(threshold=threshold, sustain_seconds=sustain, min_polls=polls,
                cooldown_seconds=cooldown, interval=interval if interval is not None else inferred)


def seed_device(path, device, state):
    """Carry the confirmed switch time into the isolated policy DB on first use."""
    if not state:
        return
    with transaction(path) as db:
        ensure_device_table(db)
        if state_row(db, device) is None:
            engine = state["engine"]
            seed = {"engine": {**engine, "candidate": None, "candidate_since": None, "consecutive": 0}}
            db.execute("INSERT INTO device_profitability_state VALUES (?, ?)", (device, json.dumps(seed)))


def protected_cooldown(path, device, last_switch, requested, previous, now):
    """Keep the longest active cooldown for a known switch through policy edits."""
    if last_switch is None:
        return requested
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS dashboard_cooldowns (
            device TEXT PRIMARY KEY, expires_at REAL NOT NULL
        )""")
        row = db.execute("SELECT expires_at FROM dashboard_cooldowns WHERE device=?", (device,)).fetchone()
        expiry = max(last_switch + requested, last_switch + previous, row[0] if row else last_switch)
        db.execute("""INSERT INTO dashboard_cooldowns VALUES (?, ?)
                      ON CONFLICT(device) DO UPDATE SET expires_at=excluded.expires_at""", (device, expiry))
    return max(requested, expiry - last_switch) if now < expiry else requested


def read_report(path, *, device=None, any_device=False, now=None, network_context=None):
    now = time.time() if now is None else now
    status = {"status": "missing", "last_successful": None}
    if path is None or not Path(path).is_file():
        return status
    with closing(readonly(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='profitability_observations'").fetchone():
            return status
        where = "1=1" if any_device else "device IS ?"
        params = () if any_device else (device,)
        if network_context:
            where += " AND json_extract(payload,'$.network_context')=?"
            params += (network_context,)
        latest = db.execute(f"SELECT timestamp,payload FROM profitability_observations WHERE {where} "
                            "ORDER BY id DESC LIMIT 1", params).fetchone()
        if latest is None:
            return status
        # A healthy observation contains the computed values, including healthy policy HOLDs.
        latest_good = db.execute(f"SELECT timestamp FROM profitability_observations WHERE {where} "
                                 "AND COALESCE(json_extract(payload,'$.evaluation_valid'), "
                                 "json_type(payload,'$.quai_value')='text') ORDER BY id DESC LIMIT 1",
                                 params).fetchone()
    return present_report(json.loads(latest[1]), latest[0], latest_good[0] if latest_good else None, now)


def present_report(raw, at, last_successful, now):
    report = {field: raw[field] for field in REPORT_FIELDS if field in raw}
    if "reason" in report:
        reason = report["reason"]
        reason = re.sub(r"(?i)(?:0x)?[a-f0-9]{40,64}\b|https?://\S+|stratum\+\S+", "[redacted]", reason)
        report["reason"] = reason[:512]
    prices = raw.get("prices", {})
    report["prices"] = {key: prices[key] for key in
                        ("quai", "qi", "source", "quote_currency", "observed_at", "qi_price_kind")
                        if key in prices}
    price_at = timestamp(prices["observed_at"]) if prices.get("observed_at") else None
    if price_at is not None:
        report["prices"]["age_seconds"] = max(0, now - price_at)
    report["price_status"] = ("missing" if price_at is None else
                              "fresh" if 0 <= now - price_at <= DEFAULT_PRICE_AGE else "stale")
    data_times = [timestamp(raw[key]) for key in ("snapshot_timestamp", "head_timestamp") if raw.get(key)]
    stale = (not 0 <= now - at <= NETWORK_MAX_AGE
             or any(not 0 <= now - stamp <= NETWORK_MAX_AGE for stamp in data_times)
             or report["price_status"] == "stale")
    report.update(status="stale" if stale else "available" if "quai_value" in raw else "unavailable",
                  evaluated_at=utc_stamp(at),
                  last_successful=utc_stamp(last_successful) if last_successful else None)
    if report.get("last_switch") is not None:
        report["last_switch"] = utc_stamp(report["last_switch"])
    if report.get("cooldown_remaining") is not None:
        report["cooldown_remaining"] = max(0, report["cooldown_remaining"] - max(0, now - at))
    report.update(actionable=False,
                  confidence="informational" if report["status"] == "available" else "unavailable")
    if report["prices"].get("qi_price_kind") == "protocol_implied_price":
        report["model_preferred_asset"] = report.get("preferred_asset")
        report["action"] = "HOLD"
        report["reason"] = "Profitability comparison is informational only. An independent QI valuation is not available."
    if stale:
        report["action"] = "HOLD"
        report["reason"] = "This observation is stale. Waiting for a fresh evaluation."
    elif raw.get("evaluation_valid") is False:
        report["status"] = "unavailable"
    return report


class Runtime:
    def __init__(self, path, source, store, discovery, *, rpc_port, stats_port,
                 provider=None, clock=time.time, monotonic=time.monotonic, device_history=None,
                 global_history=None, legacy_interval=None, chain_provider=None,
                 read_detection=None, observe_detection=None, get_connection=None):
        self.path, self.source, self.store, self.discovery = path, source, store, discovery
        self.rpc_port, self.stats_port = rpc_port, stats_port
        self.chain_provider = chain_provider
        self.remote = getattr(chain_provider, "kind", "local") in ("remote", "official", "custom")
        self.get_connection = get_connection
        self.network_context = None
        self.read_detection = read_detection
        self.observe_detection = observe_detection
        self.provider = provider if provider is not None else chain_provider or AutomaticPrices(
            CoinGecko("USD", max_age=300, refresh=60, demo_key=os.getenv("COINGECKO_DEMO_API_KEY")),
            NodeConversion(rpc_port))
        self.clock, self.monotonic = clock, monotonic
        self.history = device_history or {}
        self.global_history = global_history or {}
        self.legacy_interval = legacy_interval
        self.contexts = {}
        self.completed = {}
        self.end = Event()
        self.due = {}
        self.error = None
        self.previous_revision = None

    def current_report(self, network_context=None, *, historical=True):
        current = read_report(self.path, now=self.clock(), network_context=network_context)
        return current if current["status"] != "missing" or not historical else read_report(
            self.source, any_device=True, now=self.clock())

    def due_now(self, key, interval, force):
        tick = self.monotonic()
        if not force and tick < self.due.get(key, 0):
            return False
        self.due[key] = tick + interval
        return True

    def supported_profile(self, profile, remote=None):
        remote = self.remote if remote is None else remote
        return profile in self.discovery.profiles and (remote or self.discovery.is_local(profile))

    def context(self, settings, row):
        from dashboard_settings import effective, management

        options = effective(settings, row["device_id"])
        independent = row.get("configured_payout_asset") if (
            row.get("latest_status") == "identified"
            and row.get("verification_at_observation") == "verified"
            and 0 <= self.clock() - row["last_seen_at"] <= NETWORK_MAX_AGE) else None
        flags = management(settings, row["device_id"])
        current = independent or options["current"]
        destination = None
        if flags["managed"] and self.read_detection is not None:
            observed = self.read_detection(settings, row)
            detected = observed["detection"]
            current = detected if detected in {"QUAI", "QI"} else None
            destination = observed["upstream"]["destination"]
        policy = {**options["policy"], "tolerance": flags["tolerance"]}
        return (settings["mode"], settings["profile"] or "local", row.get("algorithm"),
                current, policy, options["payout"], flags["managed"], destination)

    def matches_evaluation(self, settings, row):
        return self.completed.get(row["device_id"]) == self.context(settings, row)

    def step(self):
        revision, settings = self.store.read()
        if self.get_connection is not None:
            context, connection = self.get_connection(settings)
            if context != self.network_context:
                self.due.clear()
                self.contexts.clear()
                self.completed.clear()
                self.network_context = context
                self.chain_provider = self.provider = connection
                self.remote = connection.kind != "local"
            if connection.due_for_check():
                report = connection.check()
                print(json.dumps({"event": "rpc_capability", **report}), flush=True)
        skipped_changes = self.previous_revision is not None and revision > self.previous_revision + 1
        self.previous_revision = revision
        profile = settings["profile"] or "local"
        if settings["mode"] == "disabled" or not self.supported_profile(profile):
            self.due.clear()
            self.contexts.clear()
            self.completed.clear()
            return
        global_context = (settings["mode"], settings["global"]["policy"]["interval"], profile)
        changed = global_context != self.contexts.get(None)
        self.contexts[None] = global_context
        if self.due_now(None, global_context[1], changed):
            self.reference_poll()
            # Never presume a remote data provider has a local Stratum service.
            if not self.remote or profile != "local":
                try:
                    self.discovery.refresh({}, profile)
                except (OSError, ValueError, sqlite3.Error):
                    self.error = "Latest Stratum refresh is unavailable."
        for row in self.discovery.devices(profile):
            device = row["device_id"]
            context = self.context(settings, row)
            _, _, algorithm, current, policy, _, managed, _ = context
            previous = self.contexts.get(device)
            changed = skipped_changes or context != previous
            force = changed
            if managed and previous is not None:
                # Expiring evidence blocks a recommendation but does not shorten the operator's poll interval.
                force = skipped_changes or (context[:3], context[4:7]) != (previous[:3], previous[4:7])
            if (row.get("latest_status") != "identified" or row.get("identity_basis") != "device_identifier"
                    or algorithm not in {"sha256", "scrypt", "kawpow"}):
                self.completed.pop(device, None)
                continue
            if not self.due_now(device, policy["interval"], force):
                continue
            if managed and self.observe_detection is not None:
                self.observe_detection(settings, row)
                updated = self.context(settings, row)
                changed = skipped_changes or updated != previous
                context, current = updated, updated[3]
            self.contexts[device] = context
            self.completed.pop(device, None)
            if not managed and not current:
                continue
            if self.device_poll(device, algorithm, current, policy, changed) and current:
                self.completed[device] = context

    def reference_poll(self):
        try:
            snapshot = (self.chain_provider.snapshot() if self.chain_provider is not None
                        else collect_snapshot(self.rpc_port, self.stats_port))
            market = self.provider.prices(snapshot)
            now = self.clock()
            raw = assess_profitability(snapshot, market, now)
            raw.update(action="HOLD", reason="Network comparison. Select a miner with a current payout baseline for policy evaluation.")
            raw["evaluation_valid"] = True
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
            now = self.clock()
            raw = {"action": "HOLD", "reason": "Network or price inputs unavailable",
                   "evaluation_valid": False}
        raw["network_context"] = self.network_context
        with transaction(self.path) as db:
            save_protocol_observation(db, None, now, raw)

    def device_poll(self, device, algorithm, current, policy, changed):
        imported = self.history.get(device, self.global_history)
        seed_device(self.path, device, imported)
        previous = legacy_policy(imported, self.legacy_interval)
        last_switch = imported.get("engine", {}).get("last_switch")
        duration = protected_cooldown(self.path, device, last_switch, policy["cooldown_seconds"],
                                      previous["cooldown_seconds"] if previous else 0, self.clock())
        engine = {key: value for key, value in policy.items() if key != "interval"}
        gap = (imported["policy_key"][4] if previous and policy["interval"] == previous["interval"]
               else policy["interval"] * 1.5)
        engine.update(cooldown_seconds=duration, max_poll_gap=gap)
        result = poll(self.path, None, None, current, engine, NETWORK_MAX_AGE, None,
                      self.rpc_port, self.stats_port, reset_streak=changed, clock=self.clock,
                      algorithm=algorithm, device=device, price_provider=self.provider,
                      snapshot_provider=self.chain_provider, monitor_only=True,
                      network_context=self.network_context,
                      pricing_error="The managed miner has no exact approved payout match."
                      if current is None else None)
        if not result["persisted"]:
            self.due.pop(device, None)
            self.error = "Latest policy evaluation could not be saved."
        return result["persisted"]

    def run(self):
        while not self.end.is_set():
            try:
                self.error = None
                self.step()
            except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, ArithmeticError, RecursionError):
                self.error = "Dashboard evaluation is unavailable."
            self.end.wait(2)
