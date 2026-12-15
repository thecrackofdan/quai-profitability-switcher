"""Simulation-only payout adaptation. No subprocesses, signals, sockets or service commands."""

from dataclasses import dataclass, field, replace
from hashlib import sha256
import hmac
import json
import secrets

from avalon_control import Grant
from dg1 import pool_target
from gpu_inspection import process_configuration
from hardware_adapters import payout_identity
from inventory import address_bytes, classify_address
from owned_kawpow import CGROUP, VERSION, ProcessProof, launch_digest, reconcile
from switching import (Approval, Contradiction, Controller, HardwareState, Mode, Result, Session,
                       Unsupported, validate_device_session)

GPU_BINARY = "/sim/quai-kawpow-miner"
GPU_FIRMWARE = "quai-kawpow-miner-v0.1.3"
FIXTURES = {"hypothetical-scrypt-v1": "scrypt", "hypothetical-bitaxe-v1": "sha256"}


@dataclass(frozen=True)
class GPUConfiguration:
    argv: tuple[str, ...] = field(repr=False)

    def inspected(self):
        if (not isinstance(self.argv, tuple) or self.argv[:2] != (GPU_BINARY, "mine")
                or not all(isinstance(arg, str) and arg and arg.isprintable() for arg in self.argv)):
            raise Contradiction
        positions = {}
        config = process_configuration(("\0".join(self.argv) + "\0").encode(), positions=positions)
        if (len(config.get("--pool", [])) != 1 or len(config.get("--user", [])) != 1
                or any(flag in positions for flag in ("--config", "--hook-command", "--hook-url", "--api"))):
            raise Contradiction
        choices = positions.get("--devices", []) + positions.get("--device", [])
        if len(choices) != 1:
            raise Contradiction
        gpu_arg, gpu_equals = choices[0]
        devices = self.argv[gpu_arg].partition("=")[2] if gpu_equals else self.argv[gpu_arg]
        parts = devices.split(",")
        if (not all(part.isascii() and part.isdigit() and len(part) <= 4 for part in parts)
                or len({int(part) for part in parts}) != len(parts)
                or ("--device" in positions and len(parts) != 1)):
            raise Contradiction
        endpoint = pool_target(config["--pool"][0])
        if not config["--user"][0].startswith("0x") or not payout_identity(config["--user"][0]):
            raise Contradiction
        return endpoint, config["--user"][0], positions["--user"][0]

    def authorization(self, username):
        _, _, (position, equals) = self.inspected()
        value = "--user=" + username if equals else username
        edited = replace(self, argv=(*self.argv[:position], value, *self.argv[position + 1:]))
        if not payout_identity(username) and username != "<authorization>":
            raise Contradiction
        return edited

    def settings(self):
        endpoint, username, _ = self.inspected()
        return endpoint, username, self.authorization("<authorization>").argv


@dataclass(frozen=True)
class HypotheticalPools:
    """Fixture fields only. There is deliberately no manufacturer wire format."""

    endpoint: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    fallback: tuple = field(repr=False)

    def authorization(self, username):
        return replace(self, username=username)

    def settings(self):
        if not payout_identity(self.username):
            raise Contradiction
        return pool_target(self.endpoint), self.username, (self.endpoint, self.password, self.fallback)


@dataclass(frozen=True)
class Process:
    generation: int
    owner: str
    config: GPUConfiguration | HypotheticalPools = field(repr=False)


class OfflineMiner:
    def __init__(self, identity, firmware, config, clock, *, private_state=None, launch_spec=None):
        if firmware == GPU_FIRMWARE and type(config) is GPUConfiguration:
            self.algorithm = "kawpow"
        elif firmware in FIXTURES and type(config) is HypotheticalPools:
            self.algorithm = FIXTURES[firmware]
        else:
            raise Unsupported("Unsupported simulation profile")
        self.identity, self.firmware, self.clock = identity, firmware, clock
        self.private_state, self.launch_spec = private_state, launch_spec
        self.boot = secrets.token_hex(16)
        if private_state is not None:
            if self.algorithm != "kawpow" or launch_spec is None or private_state.path.exists():
                raise Contradiction
            self.inventory_proof = dict(version=VERSION, digest=launch_spec.executable_sha256,
                                        gpu_uuid=launch_spec.gpu_uuid, gpu_index=launch_spec.gpu_index)
            self.validate_launch(config)
        self.wall = clock()
        self.saved = config
        self.generation = 1
        self.owner = secrets.token_hex(16)
        self.process = Process(self.generation, self.owner, config)
        self.key = secrets.token_bytes(32)
        self.events = []
        self.records = {}
        self.connected = self.wall - 30
        self.fault = None
        self.produce_share()
        self.ready = self.wall

    def produce_share(self, *, stale_job=False):
        _, username, _ = self.process.config.settings()
        worker, address = payout_identity(username)
        prior = self.records.get(address)
        issued = self.connected - 1 if stale_job else self.connected
        self.records[address] = Session(self.algorithm, worker, address, self.connected,
                                        max(self.connected, self.clock()),
                                        (prior.accepted if prior else 0) + 1, True, self.identity,
                                        address, issued)

    def sessions(self, deadline):
        self.runtime()
        if self.clock() < self.ready:
            raise TimeoutError
        return list(self.records.values())

    def runtime(self):
        if (self.process is None or self.process.owner != self.owner
                or self.process.generation != self.generation):
            raise Contradiction
        return self.process.config

    def validate_launch(self, config):
        spec = self.launch_spec
        spec.verify_inventory(**self.inventory_proof)
        config.inspected()
        if config.argv not in tuple(spec.argv(asset, executable=GPU_BINARY) for asset in ("QUAI", "QI")):
            raise Contradiction

    def proof(self):
        config = self.runtime()
        return ProcessProof(self.boot, 10000 + self.process.generation, int(self.connected),
                            self.launch_spec.executable_sha256, self.launch_spec.gpu_uuid,
                            self.launch_spec.gpu_index, CGROUP,
                            launch_digest(config.argv))

    def persist_stage(self, stage, original, replacement):
        if self.private_state is not None:
            self.private_state.save(stage, original.argv, replacement.argv,
                                    self.proof() if stage == "started" else None)

    def verify_persisted(self):
        if self.private_state is not None and (self.generation > 1 or self.private_state.path.exists()
                                               or self.private_state.path.is_symlink()):
            record = self.private_state.read()
            if reconcile(record, self.proof()) != "verify_stratum" or record["proposed"] != list(self.saved.argv):
                raise Contradiction

    def activate(self, original, replacement, deadline):
        if self.clock() >= deadline or self.runtime() != original:
            raise Contradiction
        if self.launch_spec is not None:
            self.validate_launch(replacement)
        self.persist_stage("prepared", original, replacement)
        self.saved = replacement
        self.events.append("saved")
        if self.fault in {"interrupted_write", "rollback_failure"}:
            if self.fault == "interrupted_write":
                raise KeyboardInterrupt
            raise Contradiction
        if self.clock() >= deadline:
            raise Contradiction
        # All lifecycle operations below mutate fixture state only.
        self.process = None
        self.events.append("stopped")
        self.persist_stage("stopped", original, replacement)
        if self.fault == "activation_failure" or self.clock() + 1 >= deadline:
            raise Contradiction
        self.generation += 1
        self.process = Process(self.generation, self.owner, self.saved)
        self.events.append("started")
        self.connected = self.ready = self.clock() + 1
        self.persist_stage("started", original, replacement)
        self.records = {address: replace(row, connected=False) for address, row in self.records.items()}
        _, username, _ = self.saved.settings()
        worker, address = payout_identity(username)
        if self.fault in {"no_share", "uncertain_rollback"}:
            prior = self.records.get(address)
            self.records[address] = Session(self.algorithm, worker, address, self.connected, None,
                                            prior.accepted if prior else 0, True, self.identity)
        else:
            self.produce_share(stale_job=self.fault == "stale_job")
        if self.fault == "host_restart":
            self.boot = secrets.token_hex(16)
        if self.fault in {"interrupt", "host_restart"}:
            raise KeyboardInterrupt


class OfflineControl:
    validate_session = staticmethod(validate_device_session)

    def __init__(self, miner, clock, permitted):
        if type(miner) is not OfflineMiner:
            raise Unsupported
        self.miner, self.clock, self.permitted = miner, clock, permitted

    def read(self, deadline):
        if self.clock() >= deadline or self.clock() < self.miner.ready:
            raise TimeoutError
        self.miner.verify_persisted()
        if self.miner.launch_spec is not None:
            self.miner.validate_launch(self.miner.saved)
        endpoint, username, other = self.miner.saved.settings()
        active_endpoint, active_username, active_other = self.miner.runtime().settings()
        key = hmac.new(self.miner.key, json.dumps(other).encode(), sha256).hexdigest()
        return HardwareState(self.miner.identity, self.miner.firmware, self.miner.algorithm, endpoint,
                             username, active_username if (endpoint, other) == (active_endpoint, active_other)
                             else None, key)

    def operations(self, after):
        return (("validate staged configuration",), ("save configuration",), ("stop owned fixture",),
                ("start owned fixture",), ("verify device and shares",))

    def replace(self, before, after, deadline):
        if not self.permitted() or self.read(deadline) != before:
            raise Contradiction
        if replace(before, username=after.username, active_username=after.active_username) != after:
            raise Contradiction
        previous, replacement = payout_identity(before.username), payout_identity(after.username)
        if not previous or not replacement:
            raise Contradiction
        old_worker, old = previous
        new_worker, new = replacement
        if (old_worker != new_worker or classify_address(old) == classify_address(new)
                or address_bytes(old)[0] != address_bytes(new)[0]):
            raise Contradiction
        old_config = self.miner.saved
        proposed = old_config.authorization(after.username)
        endpoint, username, other = proposed.settings()
        if (endpoint != before.endpoint or username != after.username or other != old_config.settings()[2]):
            raise Contradiction
        if not self.permitted() or self.clock() >= deadline:
            raise Contradiction
        # Fault injection applies to the first activation only so a coherent rollback can succeed.
        fault = self.miner.fault
        try:
            self.miner.activate(old_config, proposed, deadline)
        finally:
            self.miner.fault = "rollback_failure" if fault == "uncertain_rollback" else None


class OfflineBench:
    def __init__(self, journal, miner, recommend, clock, sleep):
        self.journal, self.miner, self.recommend, self.clock, self.sleep = journal, miner, recommend, clock, sleep

    def controller(self, permitted):
        def recommendation():
            result = self.recommend()
            return result if result and result.price_basis == "operator_supplied" else None

        control = OfflineControl(self.miner, self.clock, permitted)
        return Controller(self.journal, control, self.miner.sessions, recommendation, experimental=True,
                          simulation=True, timeout=5, clock=self.clock, monotonic=self.clock, sleep=self.sleep)

    def run(self, device, mode, grant=None):
        def permitted():
            return isinstance(grant, Grant) and grant.permits(device, self.clock())

        controller = self.controller(permitted)
        if mode == Mode.APPLY:
            if not permitted():
                return Result("approval_required")
            return controller.run(device, mode, Approval(device.name, grant.token), execution_guard=permitted)
        return controller.run(device, mode)

    def recover(self, device):
        return self.controller(lambda: False).recover(device)
