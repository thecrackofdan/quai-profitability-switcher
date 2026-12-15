"""Approved Linux GPU inspection using fixed local or OpenSSH commands."""

import csv
import io
import ipaddress
import os
import re
import selectors
import shlex
import subprocess
import time
import tomllib
from collections import defaultdict
from dataclasses import replace
from pathlib import PurePosixPath

from dg1 import Unavailable, pool_target
from hardware_adapters import Hardware, PoolEvidence, payout_identity, token

GPU_QUERY = ("nvidia-smi", "--query-gpu=index,uuid,name,pci.bus_id,pci.device_id,pci.sub_device_id,driver_version",
             "--format=csv,noheader,nounits")
PROCESS_QUERY = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name",
                 "--format=csv,noheader,nounits")
PCI_QUERY = ("lspci", "-Dn")
SOCKET_QUERY = ("ss", "-H", "-n", "-t", "-p", "state", "established")
QKM_UNIT = "quai-kawpow-miner.service"
UNIT_QUERY = ("systemctl", "show", "--no-pager", "-p", "LoadState", "-p", "ActiveState",
              "-p", "MainPID", "-p", "ControlGroup", QKM_UNIT)
QKM_CONFIG = "/etc/quai-kawpow-miner/miner.toml"
MAX_OUTPUT = 128 * 1024
MAX_PROCESS_READS = 8
MAX_CMDLINE = 32768
UUID_PATTERN = r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
MINER = "quai-kawpow-miner"


class InspectionError(OSError):
    pass


def allowed_command(argv):
    if argv in (GPU_QUERY, PROCESS_QUERY, PCI_QUERY, SOCKET_QUERY, UNIT_QUERY):
        return True
    if len(argv) == 2 and argv[0] == "readlink":
        return bool(re.fullmatch(r"/proc/[1-9][0-9]{0,9}/exe", argv[1]))
    if len(argv) == 4 and argv[:3] == ("head", "-c", str(MAX_CMDLINE + 1)):
        return argv[3] == QKM_CONFIG or bool(
            re.fullmatch(r"/proc/[1-9][0-9]{0,9}/(?:cmdline|stat|cgroup)", argv[3])
        )
    return False


def ssh_file(value):
    path = os.path.abspath(value)
    if any(ord(c) < 32 or c in '%"$\\' for c in path):
        raise ValueError("Unsupported character in SSH file path")
    if not os.path.isfile(path) or not os.access(path, os.R_OK):
        raise ValueError("An explicitly selected SSH file is unavailable")
    return path


def ssh_command(host, argv, *, identity_file=None, known_hosts=None):
    if not allowed_command(argv):
        raise ValueError("Unsupported inspection command")
    address = str(ipaddress.ip_address(host["address"]))
    if not token(host["user"], r"[A-Za-z_][A-Za-z0-9_.-]{0,63}"):
        raise ValueError("Use a conventional SSH username")
    port = host["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid SSH port")
    command = ["ssh", "-F", "/dev/null", "-nT", "-p", str(port)]
    for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                   "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
                   "NumberOfPasswordPrompts=0", "ConnectTimeout=4", "ConnectionAttempts=1",
                   "ClearAllForwardings=yes", "ForwardAgent=no", "ForwardX11=no",
                   "ControlMaster=no", "ServerAliveInterval=3", "ServerAliveCountMax=1"):
        command.extend(("-o", option))
    if identity_file is not None:
        command.extend(("-o", "IdentitiesOnly=yes", "-i", ssh_file(identity_file)))
    if known_hosts is not None:
        path = ssh_file(known_hosts)
        command.extend(("-o", f'UserKnownHostsFile="{path}"', "-o", "GlobalKnownHostsFile=/dev/null"))
    command.extend(("--", f"{host['user']}@{address}", shlex.join(argv)))
    return tuple(command)


def capture(argv, deadline):
    """Bound the total wall time and pipe output. Only the inspector is terminated."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError:
        raise InspectionError("command_not_installed") from None
    with proc, selectors.DefaultSelector() as pipes:
        try:
            buffers = {1: bytearray(), 2: bytearray()}
            pipes.register(proc.stdout, selectors.EVENT_READ, 1)
            pipes.register(proc.stderr, selectors.EVENT_READ, 2)
            while pipes.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise InspectionError("inspection_timeout")
                for event, _ in pipes.select(left):
                    chunk = os.read(event.fd, 8192)
                    if not chunk:
                        pipes.unregister(event.fileobj)
                        continue
                    buffer = buffers[event.data]
                    buffer.extend(chunk)
                    if len(buffer) > MAX_OUTPUT:
                        raise InspectionError("inspection_output_limit")
            left = deadline - time.monotonic()
            if left <= 0:
                raise InspectionError("inspection_timeout")
            try:
                status = proc.wait(timeout=left)
            except subprocess.TimeoutExpired:
                raise InspectionError("inspection_timeout") from None
            return status, bytes(buffers[1]), bytes(buffers[2])
        finally:
            if proc.poll() is None:
                proc.kill()


def run_fixed(argv, *, deadline, remote=False):
    status, stdout, stderr = capture(argv, deadline)
    if status == 0:
        return stdout
    if remote and status == 255:
        if b"Host key verification failed" in stderr or b"REMOTE HOST IDENTIFICATION HAS CHANGED" in stderr:
            raise InspectionError("ssh_host_key_rejected")
        if b"Permission denied" in stderr:
            raise InspectionError("ssh_authentication_failed")
        raise InspectionError("ssh_unreachable_or_failed")
    if status == 127:
        raise InspectionError("command_not_installed")
    raise InspectionError("inspection_command_failed")


def runner(*, timeout, host=None, identity_file=None, known_hosts=None):
    if not 1 <= timeout <= 60:
        raise ValueError("GPU inspection timeout must be between 1 and 60 seconds")
    deadline = time.monotonic() + timeout

    def run(argv):
        if not allowed_command(argv):
            raise ValueError("Unsupported inspection command")
        if time.monotonic() >= deadline:
            raise InspectionError("inspection_timeout")
        command = ssh_command(host, argv, identity_file=identity_file,
                              known_hosts=known_hosts) if host is not None else argv
        return run_fixed(command, deadline=deadline, remote=host is not None)

    return run


def csv_rows(data):
    try:
        return list(csv.reader(io.StringIO(data.decode("utf-8")), skipinitialspace=True, strict=True))
    except (UnicodeError, csv.Error):
        raise InspectionError("malformed_nvidia_response") from None


def pci_id(value):
    value = token(value, r"0x[0-9a-fA-F]{8}")
    return f"{value[6:10]}:{value[2:6]}".lower() if value else None


def parse_cards(data):
    cards = []
    indexes = set()
    for row in csv_rows(data):
        if len(row) != 7:
            raise InspectionError("malformed_nvidia_response")
        index, uuid, name, bus, pci, subsystem, driver = (field.strip() for field in row)
        if (not token(index, r"[0-9]{1,3}") or not token(uuid, UUID_PATTERN)
                or not token(name, r"(?:NVIDIA |Tesla |Quadro |GeForce |NVIDIA)[ A-Za-z0-9.+-]{1,76}")
                or not token(bus, r"[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]")
                or not token(driver, r"[0-9]{2,5}(?:\.[0-9]{1,4}){1,3}")
                or not (pci_id(pci) or "").startswith("10de:") or int(index) in indexes):
            raise InspectionError("malformed_nvidia_response")
        indexes.add(int(index))
        sub = pci_id(subsystem)
        tags = {"gpu_index": int(index), "pci_bus": bus.lower(), "pci_device_id": pci_id(pci),
                "pci_subsystem_id": sub, "driver_version": driver,
                "board_vendor": "ASUS" if sub and sub.startswith("1043:") else None}
        cards.append((uuid.lower(), name, tags))
    if not cards:
        raise InspectionError("no_supported_nvidia_gpus")
    return cards


def compute_processes(data):
    result = defaultdict(dict)
    for row in csv_rows(data):
        if len(row) != 3:
            raise InspectionError("malformed_nvidia_process_response")
        uuid, pid, path = (value.strip() for value in row)
        if not token(uuid, UUID_PATTERN) or not token(pid, r"[1-9][0-9]{0,9}"):
            raise InspectionError("malformed_nvidia_process_response")
        name = PurePosixPath(path).name
        if pid in result[uuid.lower()] and result[uuid.lower()][pid] != name:
            raise InspectionError("ambiguous_nvidia_process_response")
        result[uuid.lower()][pid] = name
    return result


def start_time(raw):
    # The command field can contain spaces or parentheses. Field 22 follows it.
    fields = raw.rsplit(b") ", 1)
    tail = fields[1].split() if len(fields) == 2 else []
    if len(tail) <= 19 or not tail[19].isdigit():
        raise InspectionError("process_identity_unavailable")
    return tail[19]


def process_configuration(raw, *, positions=None):
    if len(raw) > MAX_CMDLINE or not raw.endswith(b"\0"):
        return {}
    try:
        argv = raw[:-1].decode("utf-8").split("\0")
    except UnicodeError:
        return {}
    if (len(argv) < 2 or PurePosixPath(argv[0]).name != MINER or argv[1] != "mine"
            or any(arg == "--" for arg in argv[2:])):
        return {}
    values = defaultdict(list)
    # Consume documented value-bearing options as a pair to avoid interpreting
    # a value as an independent pool or username option.
    value_flags = {"--pool", "--user", "--config", "--pass", "--auth-token-file", "--lock",
                   "--tls-fingerprint", "--tls-ca", "--devices", "--device", "--temp-limit",
                   "--temp-resume", "--start-stagger", "--power-limit", "--lock-core-clocks",
                   "--lock-mem-clocks", "--core-offset", "--mem-offset", "--fan", "--log-file",
                   "--status-secs", "--api", "--hook-command", "--hook-url"}
    index = 2
    while index < len(argv):
        flag, equal, value = argv[index].partition("=")
        if flag in ("--check", "-c"):
            return {}
        if flag in value_flags:
            if not equal:
                index += 1
                if index == len(argv):
                    return {}
                value = argv[index]
            if positions is not None:
                positions.setdefault(flag, []).append((index, bool(equal)))
            if flag in ("--pool", "--user", "--config"):
                values[flag].append(value)
        elif flag not in ("--no-tui", "--no-dag-prefetch", "--report-hashrate"):
            return {}
        index += 1
    return values


def pool_evidence(pool, username, now):
    identity = payout_identity(username)
    if not identity or not isinstance(pool, str):
        return None
    if "://" not in pool:
        pool = f"stratum+tcp://{pool}"
    try:
        return PoolEvidence(pool_target(pool), *identity, False, now, username)
    except Unavailable:
        return None


def service_pool(command, read, now):
    raw = command((*read, QKM_CONFIG))
    if len(raw) > MAX_CMDLINE:
        return None
    try:
        pools = tomllib.loads(raw.decode("utf-8")).get("pool")
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(pools, list) or len(pools) != 1 or not isinstance(pools[0], dict):
        return None
    return pool_evidence(pools[0].get("url"), pools[0].get("user"), now)


def socket_pool(command, pid, target):
    # Only literal pool IPs can be bound to the observed peer without guessing DNS mappings.
    try:
        host = ipaddress.ip_address(target[1])
        response = command(SOCKET_QUERY).decode("utf-8")
    except (OSError, ValueError):
        return False
    matches = 0
    for line in response.splitlines():
        endpoints, marker, owners = line.partition("users:(")
        if not marker or not re.search(rf"\bpid={pid}(?:,|\))", owners):
            continue
        # Require sole ownership of the socket so a shared descriptor doesn't prove attribution.
        if set(re.findall(r"\bpid=([0-9]+)", owners)) != {pid}:
            continue
        fields = endpoints.split()
        if len(fields) < 4:
            continue
        peer, _, port = fields[-1].rpartition(":")
        try:
            peer = ipaddress.ip_address(peer.strip("[]"))
        except ValueError:
            continue
        if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped:
            peer = peer.ipv4_mapped
        if peer == host and port == str(target[2]):
            matches += 1
    return matches == 1


def inspect_process(command, pid, clock, read_service_config):
    read = ("head", "-c", str(MAX_CMDLINE + 1))
    before = start_time(command((*read, f"/proc/{pid}/stat")))
    path = command(("readlink", f"/proc/{pid}/exe")).strip()
    if path.rsplit(b"/", 1)[-1] != MINER.encode():
        return "unsupported_software", None, before
    raw = command((*read, f"/proc/{pid}/cmdline"))
    executable = raw.split(b"\0", 1)[0]
    if executable.rsplit(b"/", 1)[-1] != MINER.encode():
        raise InspectionError("process_identity_changed")
    config = process_configuration(raw)
    pool = None
    if not config.get("--config"):
        if len(config.get("--pool", [])) == 1 and len(config.get("--user", [])) == 1:
            pool = pool_evidence(config["--pool"][0], config["--user"][0], clock())
            if pool and socket_pool(command, pid, pool.target):
                pool = replace(pool, live=True)
    elif (read_service_config and config["--config"] == [QKM_CONFIG]
          and not (config.get("--pool") or config.get("--user"))):
        try:
            # The file may have changed after startup, so retain configured-only evidence.
            pool = service_pool(command, read, clock())
        except OSError:
            pass
    if before != start_time(command((*read, f"/proc/{pid}/stat"))):
        raise InspectionError("process_identity_changed")
    return ("associated" if pool else "configuration_unavailable"), pool, before


def lspci_vendors(command):
    """Return public PCI vendor IDs for graphics controllers, with no PCI addresses."""
    try:
        response = command(PCI_QUERY).decode("ascii")
    except (OSError, UnicodeError):
        return []
    return sorted({m[1].lower() for line in response.splitlines()
                   if (m := re.match(r"^[0-9a-fA-F:.]+\s+03[0-9a-fA-F]{2}:\s+([0-9a-fA-F]{4}):", line))})


def known_service(command, pid, initial):
    """Check whether the existing standard service owns the identified process."""
    read = ("head", "-c", str(MAX_CMDLINE + 1))
    try:
        raw = command(UNIT_QUERY).decode("utf-8")
        unit = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
        if unit.get("LoadState") != "loaded" or unit.get("ActiveState") != "active":
            return "standard unit not active"
        if unit.get("MainPID") != pid:
            return "process not attributed to standard unit"
        expected = unit.get("ControlGroup")
        groups = command((*read, f"/proc/{pid}/cgroup")).decode("utf-8").splitlines()
        paths = {line.split(":", 2)[-1] for line in groups if line.count(":") >= 2}
        if (not expected or not expected.startswith("/") or expected not in paths
                or start_time(command((*read, f"/proc/{pid}/stat"))) != initial):
            return "service attribution ambiguous"
        return "existing standard miner unit"
    except (OSError, ValueError):
        return "service ownership unavailable"


def inspect(command, *, processes=False, read_service_config=False, clock=time.time, audit_ownership=False):
    cards = parse_cards(command(GPU_QUERY))
    associates = {}
    refreshed = {}
    inspections = {}
    process_error = False
    owners = {}
    if processes:
        try:
            associates = compute_processes(command(PROCESS_QUERY))
            known_ids = {uuid for uuid, _, _ in cards}
            candidates = {pid for uuid, pids in associates.items() if uuid in known_ids and len(pids) == 1
                          for pid, name in pids.items() if name == MINER}
            if len(candidates) > MAX_PROCESS_READS:
                raise InspectionError("process_inspection_limit")
            for pid in sorted(candidates):
                try:
                    inspections[pid] = inspect_process(command, pid, clock, read_service_config)
                except OSError:
                    inspections[pid] = ("unavailable", None, None)
            if candidates:
                refreshed = compute_processes(command(PROCESS_QUERY))
                read = ("head", "-c", str(MAX_CMDLINE + 1))
                for pid, (_, _, initial) in inspections.items():
                    if initial is not None:
                        try:
                            current = start_time(command((*read, f"/proc/{pid}/stat")))
                        except OSError:
                            current = None
                        if current != initial:
                            inspections[pid] = ("unavailable", None, None)
                        elif audit_ownership:
                            owners[pid] = known_service(command, pid, initial)
        except OSError:
            process_error = True
    result = []
    for uuid, model, metadata in cards:
        state, pool = "not_requested", None
        if processes:
            pids = associates.get(uuid, {})
            if process_error:
                state = "unavailable"
            elif not pids:
                state = "no_compute_process"
            elif len(pids) != 1:
                state = "ambiguous"
            else:
                pid, name = next(iter(pids.items()))
                if name != MINER:
                    state = "unsupported_software"
                elif refreshed.get(uuid) == pids:
                    state, pool, _ = inspections[pid]
                    if audit_ownership:
                        metadata["service_ownership"] = owners.get(pid, "service ownership unavailable")
                else:
                    state = "unavailable"
        recognized = state in ("associated", "configuration_unavailable")
        metadata.update(process_association=state, software=MINER if recognized else None)
        reason = {
            "ambiguous": "Multiple NVIDIA compute processes prevent unique GPU attribution",
            "not_requested": "GPU process inspection was not requested",
            "configuration_unavailable": "Supported miner found. Its pool configuration could not be established",
            "unavailable": "NVIDIA process evidence was inaccessible, changed or exceeded the inspection limit",
            "unsupported_software": "GPU compute application is outside the supported miner adapter",
            "no_compute_process": "NVIDIA reports no compute process for this GPU",
        }.get(state)
        result.append(Hardware("NVIDIA", model, None,
                               "kawpow" if recognized else None, uuid, pool,
                               state == "ambiguous", reason, metadata, configuration_observed=pool is not None,
                               configured_pool=replace(pool, live=False) if pool else None))
    return result
