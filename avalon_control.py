"""Avalon Q 25052801 simulation. This module has no network write transport."""

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import astuple, dataclass, field, replace
from math import isfinite

from dg1 import pool_target
from hardware_adapters import AvalonAdapter, payout_identity
from inventory import address_bytes, classify_address
from switching import (Approval, Contradiction, Controller, HardwareState, Mode, Result, Session,
                       Unsupported, validate_device_session)

FIRMWARE = AvalonAdapter.q_pool_firmware
REBOOT = b"ascset|0,reboot,0"


def wire_field(value):
    # The exact firmware reference provides no setter escaping rules.
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,512}", value) or any(c in value for c in ",|\\"):
        raise Contradiction
    return value


@dataclass(frozen=True)
class Credentials:
    username: str = field(repr=False)
    password: str = field(repr=False)

    def validate(self):
        if not self.username or not self.password:
            raise PermissionError
        wire_field(self.username)
        wire_field(self.password)


@dataclass(frozen=True)
class Slot:
    index: int
    url: str = field(repr=False)
    username: str = field(repr=False)
    password: str = field(repr=False)
    priority: int


@dataclass(frozen=True)
class Grant:
    device: str
    token: str = field(repr=False)
    opens_at: float
    closes_at: float

    def permits(self, device, now):
        return (self.device == device.name and isfinite(self.opens_at) and isfinite(self.closes_at)
                and self.opens_at <= now < self.closes_at and 0 < self.closes_at - self.opens_at <= 600)


def setpool_frame(credentials, slot):
    credentials.validate()
    values = (credentials.username, credentials.password, str(slot.index), slot.url, slot.username, slot.password)
    return ("setpool|" + ",".join(map(wire_field, values))).encode("ascii")


def setpool_message(slot):
    return (f"Pool set info:\npool {slot.index} success set to {slot.url}\n"
            f"worker is  {slot.username}\nworkerpassword is {slot.password}\n"
            "Please reboot miner to make config work.\n")


def require_ack(raw, code, *, message, now):
    if not isinstance(raw, bytes) or len(raw) > 4096:
        raise Contradiction
    sections = AvalonAdapter.split_wire(raw.decode("ascii"), "|")
    if len(sections) != 2 or sections[1] != "":
        raise Contradiction
    fields = AvalonAdapter.fields(sections[0])
    stamp = AvalonAdapter.wire_int(fields.get("When"))
    actual = "\n".join(line.strip() for line in fields.get("Msg", "").splitlines())
    expected = "\n".join(line.strip() for line in message.strip().splitlines())
    if (fields.get("STATUS") != "S" or fields.get("Code") != str(code)
            or stamp is None or not 0 <= now - stamp <= 30 or actual != expected):
        raise Contradiction


class AvalonQSimulator:
    """Separate persisted settings, runtime pool selection, and simulated share evidence."""

    def __init__(self, identity, slots, credentials, *, clock=time.time, active_slot=0, firmware=FIRMWARE):
        self.identity, self.firmware = identity, firmware
        self.saved = self.runtime = tuple(slots)
        self.credentials = credentials
        self.slot = active_slot
        self.clock = clock
        self.events = []
        self.fault = None
        self.ready_at = 0
        self.key = secrets.token_bytes(32)
        self.previous = []
        self.connected = None
        self.accepted = 10

    def verify_credentials(self, credentials):
        credentials.validate()
        if credentials != self.credentials:
            raise PermissionError

    def snapshot(self):
        if self.clock() < self.ready_at:
            raise TimeoutError
        return self.saved, self.runtime

    def reply(self, code, message):
        return (f"STATUS=S,When={int(self.clock())},Code={code},Msg={message},Description=cgminer 4.11.1|"
                .encode("ascii"))

    def exchange(self, frame):
        if frame == REBOOT:
            self.events.append("activate")
            if self.fault == "activation_failure":
                return b"STATUS=E,Code=119|"
            if self.fault == "restart_timeout":
                self.ready_at = float("inf")
                return self.reply(119, "ASC 0 set OK")
            old = self.sessions(None)[0]
            self.previous = [replace(old, connected=False), *self.previous]
            self.runtime = self.saved
            self.ready_at = self.connected = self.clock() + 1
            _, target = payout_identity(self.runtime[self.slot].username)
            prior_count = next((row.accepted for row in self.previous if row.address == target), 0)
            if self.fault in {"no_shares", "rollback_failure", "ambiguous_rollback"} and len(self.events) == 2:
                self.accepted = prior_count
            else:
                self.accepted = prior_count + 1
            if self.fault == "ambiguous_rollback" and len(self.events) == 2:
                self.saved = (self.saved[0], replace(self.saved[1], priority=2),
                              replace(self.saved[2], priority=1))
            if self.fault == "crash_after_activation":
                raise KeyboardInterrupt
            return self.reply(119, "ASC 0 set OK")

        command, separator, payload = frame.decode("ascii").partition("|")
        if command != "setpool" or not separator:
            raise Contradiction
        user, password, index, url, username, pool_password = payload.split(",")
        self.verify_credentials(Credentials(user, password))
        index = int(index)
        self.events.append("setpool")
        if self.fault == "write_failure" or (self.fault == "rollback_failure" and len(self.events) > 2):
            raise OSError
        slot = replace(self.saved[index], url=url, username=username, password=pool_password)
        self.saved = (*self.saved[:index], slot, *self.saved[index + 1:])
        if self.fault == "malformed_ack":
            return b"STATUS=S,Code=133|"
        return self.reply(133, setpool_message(slot))

    def sessions(self, deadline):
        _, runtime = self.snapshot()
        worker, address = payout_identity(runtime[self.slot].username)
        now = self.clock()
        connected = self.connected if self.connected is not None else now - 60
        newest = Session("sha256", worker, address, connected, now if self.accepted else None,
                         self.accepted, True, self.identity, address, connected)
        previous = next((row for row in self.previous if row.address != address), None)
        return [newest, previous] if previous is not None else [newest]


class AvalonQControl:
    def __init__(self, simulator, slot, credentials, *, monotonic, permitted=lambda: False):
        if type(simulator) is not AvalonQSimulator:
            raise Unsupported("Only the in-memory Avalon Q simulator is supported")
        if type(slot) is not int or slot not in (0, 1, 2):
            raise ValueError("Invalid Avalon Q slot")
        self.miner, self.index, self.credentials = simulator, slot, credentials
        self.monotonic, self.permitted = monotonic, permitted

    def capture(self, deadline):
        if self.monotonic() >= deadline:
            raise TimeoutError
        self.miner.verify_credentials(self.credentials)
        if self.miner.firmware != FIRMWARE or not re.fullmatch(r"[0-9a-f]{16}", self.miner.identity):
            raise Unsupported
        saved, runtime = self.miner.snapshot()
        for slots in (saved, runtime):
            if (len(slots) != 3 or any(not isinstance(slot, Slot) for slot in slots)
                    or tuple(slot.index for slot in slots) != (0, 1, 2)
                    or any(not isinstance(value, str) for slot in slots
                           for value in (slot.url, slot.username, slot.password))
                    or sorted(slot.priority for slot in slots) != [0, 1, 2]):
                raise Contradiction
        return saved, runtime

    def state(self, saved, runtime):
        selected = saved[self.index]
        endpoint = pool_target(wire_field(selected.url))
        wire_field(selected.password)
        wire_field(selected.username)
        masked = tuple(astuple(replace(slot, username="")) if slot.index == self.index else astuple(slot)
                       for slot in saved)
        fingerprint = hmac.new(self.miner.key, json.dumps([self.index, masked]).encode(), hashlib.sha256).hexdigest()
        active = runtime[self.index]
        stable_runtime = (self.miner.slot == self.index
                          and replace(active, username=selected.username) == selected
                          and runtime[:self.index] == saved[:self.index]
                          and runtime[self.index + 1:] == saved[self.index + 1:])
        return HardwareState(self.miner.identity, FIRMWARE, "sha256", endpoint, selected.username,
                             active.username if stable_runtime else None, fingerprint)

    def read(self, deadline):
        return self.state(*self.capture(deadline))

    def operations(self, after):
        return (("setpool", self.index, ("endpoint", "authorization", "pool_password")),
                ("read saved slots",), ("simulated activate",), ("read active slots",))

    validate_session = staticmethod(validate_device_session)

    def replace(self, before, after, deadline):
        saved, runtime = self.capture(deadline)
        if self.state(saved, runtime) != before or replace(before, username=after.username,
                                                           active_username=after.active_username) != after:
            raise Contradiction
        old, new = payout_identity(before.username), payout_identity(after.username)
        if (not old or not new or old[0] != new[0] or classify_address(old[1]) == classify_address(new[1])
                or address_bytes(old[1])[0] != address_bytes(new[1])[0] or self.miner.slot != self.index):
            raise Contradiction
        target = replace(saved[self.index], username=after.username)
        expected = (*saved[:self.index], target, *saved[self.index + 1:])
        try:
            if not self.permitted() or self.monotonic() >= deadline:
                raise PermissionError
            response = self.miner.exchange(setpool_frame(self.credentials, target))
            require_ack(response, 133, message=setpool_message(target), now=self.miner.clock())
            observed, running = self.capture(deadline)
            if observed != expected or running != runtime:
                raise Contradiction
            if not self.permitted() or self.monotonic() >= deadline:
                raise PermissionError
            require_ack(self.miner.exchange(REBOOT), 119, message="ASC 0 set OK", now=self.miner.clock())
        except (OSError, ValueError):
            # A failed or malformed setter/activation exchange may already have changed state.
            raise Contradiction from None


class AvalonBench:
    """Device-bound, time-boxed approval over the existing Phase 5 controller."""

    def __init__(self, journal, simulator, slot, credentials, recommend, *,
                 clock=time.time, monotonic=time.monotonic, sleep=time.sleep, timeout=90):
        if type(simulator) is not AvalonQSimulator:
            raise Unsupported("Production Avalon Q control is disabled")
        self.journal, self.miner, self.slot, self.credentials = journal, simulator, slot, credentials
        self.recommend = recommend
        self.clock, self.monotonic, self.sleep, self.timeout = clock, monotonic, sleep, timeout

    def controller(self, permitted=lambda: False):
        hardware = AvalonQControl(self.miner, self.slot, self.credentials, monotonic=self.monotonic,
                                  permitted=permitted)

        def recommendation():
            result = self.recommend()
            return result if result is not None and result.price_basis == "operator_supplied" else None

        return Controller(self.journal, hardware, self.miner.sessions, recommendation, experimental=True,
                          simulation=True, timeout=self.timeout, clock=self.clock,
                          monotonic=self.monotonic, sleep=self.sleep)

    def run(self, device, mode, grant=None):
        mode = Mode(mode)
        if mode is not Mode.APPLY:
            return self.controller().run(device, mode)

        def permitted():
            return isinstance(grant, Grant) and grant.permits(device, self.clock())

        if not permitted():
            return Result("approval_required")
        return self.controller(permitted).run(device, mode, Approval(device.name, grant.token),
                                                execution_guard=permitted)

    def recover(self, device):
        return self.controller().recover(device)
