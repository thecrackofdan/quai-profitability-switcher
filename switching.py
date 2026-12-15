"""Experimental per-device switching. Production execution is disabled."""

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, field, replace
from enum import Enum
from math import isfinite
from pathlib import Path
from typing import Protocol

import fcntl

from dg1 import pool_target
from hardware_adapters import payout_identity
from inventory import ALGORITHMS, address_bytes, classify_address
from persistent import check_device


class Mode(str, Enum):
    DISABLED = "disabled"
    SHADOW = "shadow"
    DRY_RUN = "dry-run"
    APPLY = "apply"


@dataclass(frozen=True)
class Device:
    name: str
    hardware_id: str = field(repr=False)
    firmware: str
    algorithm: str
    endpoint: tuple[str, str, int] = field(repr=False)
    worker: str = field(repr=False)
    zone: int
    quai: str = field(repr=False)
    qi: str = field(repr=False)
    cooldown: float = 1800

    def address(self, asset):
        return {"QUAI": self.quai, "QI": self.qi}[asset]

    def validate(self):
        check_device(self.name)
        if not self.name or not self.hardware_id or not self.firmware or self.algorithm not in ALGORITHMS:
            raise ValueError("invalid device identity")
        scheme, host, port = self.endpoint
        authority = f"[{host}]" if ":" in host else host
        if type(port) is not int or pool_target(f"{scheme}://{authority}:{port}") != self.endpoint:
            raise ValueError("invalid configured endpoint")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.worker) or self.worker == "default":
            raise ValueError("an explicit device-specific worker is required")
        if type(self.zone) is not int or not 0 <= self.zone <= 255:
            raise ValueError("invalid node zone")
        for asset in ("QUAI", "QI"):
            address = self.address(asset)
            if classify_address(address) != asset or address_bytes(address)[0] != self.zone:
                raise ValueError("invalid payout ledger or zone")
        if not isfinite(self.cooldown) or self.cooldown < 0:
            raise ValueError("invalid cooldown")


@dataclass(frozen=True)
class HardwareState:
    identity: str = field(repr=False)
    firmware: str
    algorithm: str
    endpoint: tuple[str, str, int] = field(repr=False)
    username: str = field(repr=False)
    active_username: str | None = field(repr=False)
    configuration_fingerprint: str | None = field(default=None, repr=False)


class HardwareControl(Protocol):
    def read(self, deadline: float) -> HardwareState:
        """Read the supported configuration and independent active state, if available."""

    def replace(self, before: HardwareState, after: HardwareState, deadline: float) -> None:
        """Conditionally change only the username and activate it. Never retry a write."""


@dataclass(frozen=True)
class Recommendation:
    device: str
    algorithm: str
    current: str
    target: str
    timestamp: float
    price_basis: str | None = None


@dataclass(frozen=True)
class Approval:
    device: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Session:
    algorithm: str
    worker: str = field(repr=False)
    address: str = field(repr=False)
    connected_at: float
    last_share_at: float | None
    accepted: int
    connected: bool = True
    device_identity: str | None = field(default=None, repr=False)
    job_address: str | None = field(default=None, repr=False)
    job_issued_at: float | None = None


def validate_device_session(device, row):
    """Require device attribution and post-authorization job evidence."""
    if row.device_identity != device.hardware_id:
        raise Contradiction
    if (row.accepted and (row.job_address is None or address_bytes(row.job_address) != address_bytes(row.address)
            or row.last_share_at is None or row.job_issued_at is None
            or not row.connected_at <= row.job_issued_at <= row.last_share_at)):
        raise Contradiction


@dataclass(frozen=True)
class Plan:
    before: HardwareState
    after: HardwareState
    token: str = field(repr=False)
    operations: tuple = field(default=(), repr=False)


@dataclass(frozen=True)
class Result:
    status: str
    observed_asset: str | None = None
    intended_asset: str | None = None
    plan: Plan | None = None


class Unsupported(ValueError):
    pass


class Contradiction(ValueError):
    pass


def digest(*values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def config_key(state):
    # Active evidence can change independently of saved configuration.
    values = (state.identity, state.firmware, state.algorithm, state.endpoint, state.username)
    return digest(*values) if state.configuration_fingerprint is None else digest(
        *values, state.configuration_fingerprint)


class Controller:
    def __init__(self, journal, hardware: HardwareControl, sessions, recommend, *,
                 experimental=False, simulation=False, timeout=90, max_age=120,
                 clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
        if any(not isfinite(n) or n <= 0 for n in (timeout, max_age)):
            raise ValueError("invalid switching time limits")
        self.path = Path(journal).resolve()
        self.hardware, self.sessions, self.recommend = hardware, sessions, recommend
        self.experimental, self.simulation = experimental is True, simulation is True
        self.timeout, self.max_age = timeout, max_age
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep

    @contextmanager
    def lock(self, device):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        path = self.path.with_name(f"{self.path.name}.{digest(device.name)}.lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    @contextmanager
    def journal(self):
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        if self.path.stat().st_mode & 0o077:
            raise PermissionError("switch journal must be private")
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            application_id = db.execute("PRAGMA application_id").fetchone()[0]
            if application_id != 0x51505335:
                if application_id or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise ValueError("switch journal must be a dedicated database")
                db.execute("PRAGMA application_id = 0x51505335")
            db.execute("CREATE TABLE IF NOT EXISTS phase5_devices "
                       "(device TEXT PRIMARY KEY, hardware TEXT UNIQUE, worker TEXT UNIQUE)")
            db.execute("""CREATE TABLE IF NOT EXISTS phase5_observed (
                device TEXT PRIMARY KEY, asset TEXT NOT NULL, observed_at REAL NOT NULL,
                active_confirmed INTEGER NOT NULL CHECK (active_confirmed IN (0, 1))
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS phase5_attempts (
                token TEXT PRIMARY KEY, device TEXT NOT NULL, recommendation REAL NOT NULL,
                status TEXT NOT NULL, original TEXT NOT NULL, target TEXT NOT NULL,
                before_key TEXT NOT NULL, after_key TEXT NOT NULL, started REAL NOT NULL,
                baseline INTEGER NOT NULL, finished REAL
            )""")
            if "original_username" not in {row[1] for row in db.execute("PRAGMA table_info(phase5_attempts)")}:
                db.execute("ALTER TABLE phase5_attempts ADD COLUMN original_username TEXT")
            yield db

    def save_observed(self, db, device, asset, active):
        db.execute("""INSERT INTO phase5_observed VALUES (?, ?, ?, ?)
                      ON CONFLICT(device) DO UPDATE SET asset=excluded.asset,
                          observed_at=excluded.observed_at, active_confirmed=excluded.active_confirmed
                      WHERE excluded.observed_at >= phase5_observed.observed_at""",
                   (device, asset, self.clock(), int(active)))

    def recommendation(self, device):
        rec = self.recommend()
        if (rec is not None and rec.device == device.name and rec.algorithm == device.algorithm
                and {rec.current, rec.target} == {"QUAI", "QI"}
                and 0 <= self.clock() - rec.timestamp <= self.max_age):
            return rec
        return None

    def read(self, device, deadline):
        state = self.hardware.read(deadline)
        if (state.identity, state.firmware, state.algorithm, state.endpoint) != (
                device.hardware_id, device.firmware, device.algorithm, device.endpoint):
            raise Contradiction
        return state

    def worker_rows(self, device, deadline):
        rows = [row for row in self.sessions(deadline) if row.worker == device.worker]
        live = [row for row in rows if row.connected]
        if len(live) > 1:
            raise Contradiction
        indexed = {}
        now = self.clock()
        allowed = {address_bytes(device.quai), address_bytes(device.qi)}
        for row in rows:
            address = address_bytes(row.address)
            if not row.connected and address not in allowed:
                continue
            if (address in indexed or address not in allowed or row.algorithm != device.algorithm
                    or type(row.accepted) is not int or row.accepted < 0
                    or not 0 < row.connected_at <= now
                    or (row.last_share_at is not None and not 0 < row.last_share_at <= now)):
                raise Contradiction
            validator = getattr(self.hardware, "validate_session", None)
            if validator is not None:
                validator(device, row)
            indexed[address] = row
        return indexed

    def session(self, device, asset, deadline):
        row = self.worker_rows(device, deadline).get(address_bytes(device.address(asset)))
        return row if row is not None and row.connected else None

    def fresh(self, row, *, after=0, baseline=0):
        return (row is not None and row.connected_at > after and row.accepted > baseline
                and row.last_share_at is not None and row.last_share_at >= row.connected_at
                and 0 <= self.clock() - row.last_share_at <= self.max_age)

    def run(self, device, mode=Mode.SHADOW, approval=None, *, execution_guard=None):
        if not self.experimental:
            return Result("disabled")
        mode = Mode(mode)
        if mode is Mode.DISABLED:
            return Result("disabled")
        if mode is Mode.APPLY and not self.simulation:
            return Result("apply_disabled")
        try:
            device.validate()
            with self.lock(device) as locked:
                return self._run(device, mode, approval, execution_guard) if locked else Result("busy")
        except Unsupported:
            return Result("unsupported")
        except PermissionError:
            return Result("management_denied")
        except (Contradiction, sqlite3.IntegrityError):
            return Result("conflicting_evidence")
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
            return Result("preflight_failed")

    def _run(self, device, mode, approval, execution_guard):
        with self.journal() as db:
            binding = (device.name, digest(device.hardware_id), digest(device.worker))
            db.execute("INSERT INTO phase5_devices VALUES (?, ?, ?) ON CONFLICT(device) DO NOTHING", binding)
            if db.execute("SELECT * FROM phase5_devices WHERE device=?", (device.name,)).fetchone() != binding:
                raise Contradiction
            prior = db.execute("SELECT status, recommendation FROM phase5_attempts "
                               "WHERE device=? ORDER BY rowid DESC LIMIT 1", (device.name,)).fetchone()
            confirmed = db.execute("SELECT MAX(finished) FROM phase5_attempts WHERE device=? "
                                   "AND status IN ('complete', 'rolled_back')", (device.name,)).fetchone()[0]
        if prior and prior[0] in {"writing", "rolling_back", "needs_review"}:
            return Result("needs_review")
        rec = self.recommendation(device)
        if rec is None:
            return Result("no_fresh_recommendation")
        if prior and rec.timestamp <= prior[1]:
            return Result("duplicate")
        if confirmed is not None and self.clock() - confirmed < device.cooldown:
            return Result("cooldown")

        deadline = self.monotonic() + self.timeout
        before = self.read(device, deadline)
        identity = payout_identity(before.username)
        if identity is None or identity[0] != device.worker:
            raise Contradiction
        observed = classify_address(identity[1])
        if address_bytes(identity[1]) != address_bytes(device.address(observed)):
            raise Contradiction
        rows = self.worker_rows(device, deadline)
        row = rows.get(address_bytes(device.address(observed)))
        if row is None or not row.connected or not self.fresh(row) or before.active_username not in (None, before.username):
            raise Contradiction
        if self.monotonic() >= deadline or self.recommendation(device) != rec:
            return Result("no_fresh_recommendation")
        with self.journal() as db:
            self.save_observed(db, device.name, observed, before.active_username == before.username)
        if observed == rec.target:
            return Result("unchanged", observed, rec.target)
        if observed != rec.current:
            raise Contradiction
        after = replace(before, username="0x" + address_bytes(device.address(rec.target)).hex() + "." + device.worker,
                        active_username=None)
        operations = self.hardware.operations(after) if hasattr(self.hardware, "operations") else ()
        token = digest(astuple(rec), config_key(before), config_key(after), operations)
        plan = Plan(before, after, token, operations)
        if mode is Mode.SHADOW:
            return Result("shadow", observed, rec.target)
        if mode is Mode.DRY_RUN:
            return Result("dry_run", observed, rec.target, plan)
        if approval != Approval(device.name, token) or (execution_guard and not execution_guard()):
            return Result("approval_required", observed, rec.target)
        if before.active_username != before.username or self.read(device, deadline) != before:
            raise Contradiction
        if self.recommendation(device) != rec or self.monotonic() >= deadline:
            return Result("no_fresh_recommendation")

        # The simulation source includes retained counters for disconnected identities.
        previous = rows.get(address_bytes(device.address(rec.target)))
        baseline = previous.accepted if previous else 0
        started = self.clock()
        with self.journal() as db:
            db.execute("""INSERT INTO phase5_attempts
                (token, device, recommendation, status, original, target, before_key, after_key,
                 started, baseline, original_username)
                VALUES (?, ?, ?, 'writing', ?, ?, ?, ?, ?, ?, ?)""",
                       (token, device.name, rec.timestamp, rec.current, rec.target,
                        config_key(before), config_key(after), started, baseline, before.username))
        if (self.recommendation(device) != rec or self.monotonic() >= deadline
                or (execution_guard and not execution_guard())):
            return self.finish(plan.token, "preflight_expired")
        return self._execute(device, plan, rec, started, row.accepted, baseline)

    def _execute(self, device, plan, rec, started, original_count, baseline):
        deadline = self.monotonic() + self.timeout
        try:
            self.hardware.replace(plan.before, plan.after, deadline)
        except (PermissionError, Contradiction, Unsupported):
            return self.finish(plan.token, "needs_review")
        except (OSError, ValueError):
            # The request may have succeeded. Inspect both channels before deciding.
            pass
        try:
            if self.wait(device, plan.after, rec.target, started, baseline, deadline):
                return self.finish(plan.token, "complete", rec.target)
            deadline = self.monotonic() + self.timeout
            current = self.read(device, deadline)
            if config_key(current) != config_key(plan.after):
                return self.finish(plan.token, "needs_review")
            if current.active_username not in (plan.before.username, plan.after.username):
                return self.finish(plan.token, "needs_review")
            rollback_started = self.clock()
            self.finish(plan.token, "rolling_back")
            self.hardware.replace(current, plan.before, deadline)
            if self.wait(device, plan.before, rec.current, rollback_started, original_count, deadline):
                return self.finish(plan.token, "rolled_back", rec.current)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
        return self.finish(plan.token, "needs_review")

    def wait(self, device, expected, asset, started, baseline, deadline):
        while self.monotonic() < deadline:
            try:
                state = self.read(device, deadline)
                row = self.session(device, asset, deadline)
                if (self.monotonic() < deadline and config_key(state) == config_key(expected)
                        and state.active_username == expected.username
                        and self.fresh(row, after=started, baseline=baseline)):
                    return True
            except PermissionError:
                raise
            except OSError:
                pass
            self.sleep(max(0, min(1, deadline - self.monotonic())))
        return False

    def finish(self, token, status, observed=None):
        with self.journal() as db:
            db.execute("UPDATE phase5_attempts SET status=?, finished=? WHERE token=?",
                       (status, self.clock(), token))
            if observed:
                device = db.execute("SELECT device FROM phase5_attempts WHERE token=?", (token,)).fetchone()[0]
                self.save_observed(db, device, observed, True)
        return Result(status, observed)

    def recover(self, device):
        """Reconcile a crash using current evidence. Recovery never issues a write."""
        if not self.experimental:
            return Result("disabled")
        try:
            device.validate()
            with self.lock(device) as locked:
                if not locked:
                    return Result("busy")
                with self.journal() as db:
                    row = db.execute("SELECT token, status, target, after_key, started, baseline "
                                     "FROM phase5_attempts WHERE device=? ORDER BY rowid DESC LIMIT 1",
                                     (device.name,)).fetchone()
                if row is None:
                    return Result("idle")
                token, status, target, key, started, baseline = row
                if status != "writing" or not self.simulation:
                    return Result("needs_review" if status == "rolling_back" else status)
                deadline = self.monotonic() + self.timeout
                state = self.read(device, deadline)
                session = self.session(device, target, deadline)
                expected = "0x" + address_bytes(device.address(target)).hex() + "." + device.worker
                if (self.monotonic() < deadline and config_key(state) == key
                        and state.active_username == state.username == expected
                        and self.fresh(session, after=started, baseline=baseline)):
                    return self.finish(token, "complete", target)
                return self.finish(token, "needs_review")
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
            return Result("needs_review")
