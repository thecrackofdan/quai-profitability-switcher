"""Offline provisioning and private lifecycle state for quai-kawpow-miner v0.1.3."""

import argparse
import json
from hashlib import sha256
import os
import re
import stat
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from collect import decode_telemetry
from dg1 import pool_target
from gpu_inspection import UUID_PATTERN
from inventory import address_bytes, classify_address

VERSION = "0.1.3"
BINARY = "/opt/quai-owned-kawpow/0.1.3/quai-kawpow-miner"
UNIT = "quai-owned-kawpow.service"
CGROUP = "/system.slice/" + UNIT
MAX_FILE = 131072
STAGES = {"prepared", "stopped", "started"}


@dataclass(frozen=True)
class LaunchSpec:
    gpu_uuid: str
    gpu_index: int
    executable_sha256: str
    endpoint: str
    worker: str
    quai: str = field(repr=False)
    qi: str = field(repr=False)
    pool_password: str = field(repr=False)
    temp_limit: int = 75
    status_secs: int = 30

    def validate(self):
        if (not re.fullmatch(UUID_PATTERN, self.gpu_uuid)
                or type(self.gpu_index) is not int or not 0 <= self.gpu_index <= 1023
                or not re.fullmatch(r"[0-9a-f]{64}", self.executable_sha256)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.worker) or self.worker == "default"):
            raise ValueError("Invalid ownership or device selection")
        if not 0 <= self.temp_limit <= 95 or not 1 <= self.status_secs <= 3600 or any(
                type(value) is not int for value in (self.temp_limit, self.status_secs)):
            raise ValueError("Invalid miner limits")
        if not isinstance(self.pool_password, str) or len(self.pool_password) > 256 or not self.pool_password.isprintable():
            raise ValueError("Invalid pool options")
        pool_target(self.endpoint)
        for asset, value in (("QUAI", self.quai), ("QI", self.qi)):
            if classify_address(value) != asset:
                raise ValueError("Invalid payout ledger")
        if address_bytes(self.quai)[0] != address_bytes(self.qi)[0]:
            raise ValueError("Approved payout addresses must be in the same zone")

    def authorization(self, asset):
        raw = address_bytes({"QUAI": self.quai, "QI": self.qi}[asset])
        return f"0x{raw.hex()}.{self.worker}"

    def render(self, asset):
        self.validate()
        # This is a deliberately restricted subset of the v0.1.3 example TOML.
        text = (f"devices = [{self.gpu_index}]\ntemp_limit = {self.temp_limit}\n"
                f"status_secs = {self.status_secs}\n\n[[pool]]\n"
                f"url = {json.dumps(self.endpoint, ensure_ascii=False)}\n"
                f"user = {json.dumps(self.authorization(asset), ensure_ascii=False)}\n"
                f"pass = {json.dumps(self.pool_password, ensure_ascii=False)}\n")
        parsed = tomllib.loads(text)
        if parsed["pool"] != [{"url": self.endpoint, "user": self.authorization(asset), "pass": self.pool_password}]:
            raise ValueError("Invalid TOML serialization")
        return text

    def argv(self, asset, *, executable=BINARY):
        self.validate()
        return (executable, "mine", "--pool", self.endpoint, "--user", self.authorization(asset),
                "--devices", str(self.gpu_index), "--pass", self.pool_password,
                "--temp-limit", str(self.temp_limit), "--status-secs", str(self.status_secs), "--no-tui")

    def verify_inventory(self, *, version, digest, gpu_uuid, gpu_index):
        self.validate()
        if (version, digest, gpu_uuid, gpu_index) != (
                VERSION, self.executable_sha256, self.gpu_uuid, self.gpu_index):
            raise ValueError("Executable version, digest or GPU binding changed")


@dataclass(frozen=True)
class ProcessProof:
    boot: str
    pid: int
    started: int
    executable_sha256: str
    gpu_uuid: str
    gpu_index: int
    cgroup: str
    launch_sha256: str

    def valid(self):
        return (bool(self.boot) and type(self.pid) is int and self.pid > 0
                and type(self.started) is int and self.started > 0
                and bool(re.fullmatch(r"[a-f0-9]{64}", self.executable_sha256))
                and bool(re.fullmatch(UUID_PATTERN, self.gpu_uuid))
                and type(self.gpu_index) is int and self.gpu_index >= 0 and self.cgroup == CGROUP
                and bool(re.fullmatch(r"[a-f0-9]{64}", self.launch_sha256)))


def launch_digest(argv):
    return sha256(json.dumps(list(argv)).encode()).hexdigest()


def reconcile(record, observed):
    """Read-only classification. Stratum proof and the journal are still required."""
    if (isinstance(record, dict) and record.get("stage") == "started"
            and isinstance(record.get("proposed"), list) and isinstance(observed, ProcessProof)
            and observed.valid() and record.get("process") == asdict(observed)
            and launch_digest(record["proposed"]) == observed.launch_sha256):
        return "verify_stratum"
    return "needs_review"


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.geteuid() or info.st_nlink != 1):
            raise PermissionError("Private regular file required")
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("Private file exceeds limit")
    return decode_telemetry(data)


def private_directory(directory):
    directory = Path(directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
        raise PermissionError("Private state directory required")
    return directory


def atomic_private(path, encoded):
    if len(encoded) > MAX_FILE:
        raise ValueError("Private file exceeds limit")
    fd, name = tempfile.mkstemp(prefix=".stage-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(name).unlink(missing_ok=True)


def stage_draft(directory, specification, asset):
    """Render to a scratch directory. The service template never reads this draft."""
    path = private_directory(directory) / "miner.draft.toml"
    atomic_private(path, specification.render(asset).encode())
    return path


class PrivateLaunchState:
    """Store the complete original and proposed argv together in an atomic private record.

    The caller holds the Phase 5 per-device transaction lock during writes.
    """

    def __init__(self, directory):
        self.path = private_directory(directory) / "lifecycle.json"

    def save(self, stage, original, proposed, process=None):
        if stage not in STAGES or (stage == "started") != (process is not None):
            raise ValueError("Invalid lifecycle stage")
        if process is not None and not process.valid():
            raise ValueError("Invalid process identity")
        state = {"schema": 1, "stage": stage, "original": list(original), "proposed": list(proposed),
                 "process": asdict(process) if process else None}
        if not all(isinstance(arg, str) for key in ("original", "proposed") for arg in state[key]):
            raise ValueError("Invalid launch arguments")
        if process is not None and process.launch_sha256 != launch_digest(state["proposed"]):
            raise ValueError("Process proof does not match staged launch")
        if self.path.exists() or self.path.is_symlink():
            self.read()
        atomic_private(self.path, json.dumps(state, allow_nan=False).encode())

    def read(self):
        state = read_private(self.path)
        if (not isinstance(state, dict) or set(state) != {"schema", "stage", "original", "proposed", "process"}
                or state["schema"] != 1 or state["stage"] not in STAGES
                or any(not isinstance(state[key], list) or not all(isinstance(arg, str) for arg in state[key])
                       for key in ("original", "proposed"))
                or (state["stage"] == "started") != (state["process"] is not None)):
            raise ValueError("Invalid private lifecycle record")
        if state["process"] is not None and not ProcessProof(**state["process"]).valid():
            raise ValueError("Invalid private process proof")
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate", type=Path, required=True, help="Owner-private launch specification JSON")
    args = parser.parse_args()
    try:
        spec = LaunchSpec(**read_private(args.validate))
        spec.render("QUAI")
        spec.render("QI")
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print(json.dumps({"status": "invalid specification"}))
        return 1
    print(json.dumps({"status": "offline specification validated", "miner_version": VERSION,
                      "starts_processes": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
