"""Manufacturer adapters with bounded, read-only identification transports."""

import http.client
import io
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field, replace
from typing import Protocol

from collect import finite_float, reject_constant, unique_fields
from dg1 import (POOLS, STATS, Unavailable, parse_pools, pool_target,
                 sample_timestamp)

RESPONSE_LIMIT = 128 * 1024
AXEOS_INFO = "/api/system/info"
AXEOS_ASIC = "/api/system/asic"
AXEOS_CHIPS = ("BM1366", "BM1368", "BM1370", "BM1373", "BM1397")
AXEOS_BOARD = r"[0-9]{3,5}"
AXEOS_VERSION = (r"v?[0-9]{1,2}(?:\.[0-9]{1,3}){2}(?:-?(?:rc|beta|alpha|b)[0-9]{1,4})?"
                 r"(?P<describe>-(?:0|[1-9][0-9]{0,5})-g[a-f0-9]{7,12})?(?P<dirty>-dirty)?")
AXEOS_DEVICE_MODEL = r"[A-Za-z][A-Za-z0-9 -]{0,31}"


class AuthenticationRequired(OSError):
    pass


class UnknownDevice(ValueError):
    pass


@dataclass(frozen=True)
class PoolEvidence:
    target: tuple[str, str, int]
    worker: str
    address: str
    live: bool
    timestamp: float
    authorization: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Hardware:
    manufacturer: str
    model: str
    firmware: str | None
    algorithm: str | None
    stable_identifier: str | None = None
    pool: PoolEvidence | None = None
    pool_ambiguous: bool = False
    configuration_reason: str | None = None
    metadata: dict = field(default_factory=dict)
    configuration_observed: bool = False
    active_pool_observed: bool = False
    configured_pool: PoolEvidence | None = field(default=None, repr=False, compare=False)


class Adapter(Protocol):
    key: str
    capabilities: tuple[str, ...]

    def identify(self, address, transport) -> Hardware:
        """Return sanitized hardware evidence or raise a probe exception."""
        ...


def seconds_left(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class DeadlineStream(io.RawIOBase):
    """Enforce a wall-time deadline even while receiving dribbled headers or body."""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(seconds_left(self.deadline))
        return self.sock.recv_into(buffer)


class ResponseSocket:
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline

    def makefile(self, *_):
        return io.BufferedReader(DeadlineStream(self.sock, self.deadline))


def connect(address, port, deadline):
    ip = ipaddress.ip_address(address)
    sock = socket.socket(socket.AF_INET if ip.version == 4 else socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock.settimeout(seconds_left(deadline))
        sock.connect((str(ip), port))
        return sock
    except BaseException:
        sock.close()
        raise


def http_json(address, endpoint, deadline, *, report=None):
    # This transport has no HTTP redirect, proxy, or credential support.
    if endpoint not in (AXEOS_INFO, AXEOS_ASIC, POOLS, STATS):
        raise ValueError("Unapproved identification path")
    host = f"[{address}]" if ":" in address else address
    with connect(address, 80, deadline) as sock:
        sock.settimeout(seconds_left(deadline))
        sock.sendall(f"GET {endpoint} HTTP/1.1\r\nHost: {host}\r\n"
                     "Accept: application/json\r\nCache-Control: no-cache\r\n"
                     "Connection: close\r\n\r\n".encode("ascii"))
        with http.client.HTTPResponse(ResponseSocket(sock, deadline)) as response:
            response.begin()
            if report is not None:
                report["http_status"] = response.status
            if response.status in (401, 403):
                raise AuthenticationRequired
            if response.status != 200:
                raise UnknownDevice
            body = response.read(RESPONSE_LIMIT + 1)
    if len(body) > RESPONSE_LIMIT:
        raise UnknownDevice
    return json.loads(body, object_pairs_hook=unique_fields, parse_constant=reject_constant,
                      parse_float=finite_float)


def avalon_version(address, deadline, *, json_wire=False, port=4028):
    return avalon_read(address, deadline, command="version", json_wire=json_wire, port=port)


def avalon_pools(address, deadline, *, json_wire=False, port=4028):
    return avalon_read(address, deadline, command="pools", json_wire=json_wire, port=port)


def avalon_read(address, deadline, *, command, json_wire, port):
    if command not in ("version", "pools"):
        raise ValueError("Unapproved Avalon read command")
    payload = f'{{"command":"{command}"}}' if json_wire else command
    with connect(address, port, deadline) as sock:
        sock.settimeout(seconds_left(deadline))
        sock.sendall(payload.encode("ascii"))
        body = bytearray()
        while len(body) <= RESPONSE_LIMIT:
            sock.settimeout(seconds_left(deadline))
            data = sock.recv(min(4096, RESPONSE_LIMIT + 1 - len(body)))
            if not data:
                return bytes(body)
            body.extend(data)
            if b"\0" in data:
                return bytes(body).split(b"\0", 1)[0]
    raise UnknownDevice


class ProbeTransport:
    def __init__(self, deadline, http_probe=http_json, avalon_probe=avalon_version,
                 avalon_pools_probe=None):
        self.deadline = deadline
        self.http_probe = http_probe
        self.avalon_probe = avalon_probe
        self.avalon_pools_probe = avalon_pools_probe

    def http(self, address, endpoint):
        seconds_left(self.deadline)
        return self.http_probe(address, endpoint, self.deadline)

    def avalon(self, address):
        seconds_left(self.deadline)
        return self.avalon_probe(address, self.deadline)

    def read_avalon_pools(self, address):
        seconds_left(self.deadline)
        return self.avalon_pools_probe(address, self.deadline)


def token(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value, re.ASCII) else None


def payout_identity(username):
    from inventory import address_bytes

    if not isinstance(username, str):
        return None
    parts = username.split(".")
    if len(parts) > 2 or (len(parts) == 2 and not token(parts[1], r"[a-zA-Z0-9_-]{1,128}")):
        return None
    try:
        return (parts[1] if len(parts) == 2 else "default"), "0x" + address_bytes(parts[0]).hex()
    except ValueError:
        return None


class DGHomeAdapter:
    key = "dg1"
    capabilities = ("identify", "live_pool_verification_on_documented_firmware")

    def identify(self, address, transport):
        payload = None
        try:
            payload = transport.http(address, POOLS)
        except (UnknownDevice, json.JSONDecodeError):
            pass
        source = payload
        info = source.get("INFO") if isinstance(source, dict) else None
        if not isinstance(info, dict) or info.get("type") != "DG-Home1":
            source = transport.http(address, STATS)
            info = source.get("INFO") if isinstance(source, dict) else None
        if not isinstance(info, dict) or info.get("type") != "DG-Home1":
            raise UnknownDevice
        firmware = token(info.get("miner_version"),
                         r"DG-Home1_V[0-9]{1,2}(?:\.[0-9]{1,2}){2,3}(?:_[0-9]{8}\.[0-9]{4}_RELEASE)?")
        status = source.get("STATUS")
        if not firmware or not isinstance(status, dict) or status.get("STATUS") != "S":
            raise UnknownDevice
        serial = token(info.get("dev_sn"), r"[A-Z0-9]{10,32}")
        if serial and (len(set(serial)) < 4 or not any(c.isdigit() for c in serial)):
            serial = None
        pool = None
        ambiguous = False
        reason = None
        configured = False
        active_observed = False
        primary = None
        try:
            stamp = sample_timestamp(payload, time.time(), 180)
            rows = parse_pools(payload)
            configured = bool(rows)

            def evidence(row, live):
                return PoolEvidence((row["pool_scheme"], row["pool_host"], row["pool_port"]),
                                    row["worker_name"], row["payout_address"], live, stamp,
                                    row["worker_username"])

            first = next((row for row in rows if row["index"] == 0 and row["payout_address"]), None)
            if first is not None:
                primary = evidence(first, False)
            active = [row for row in rows if row["pool_status"] == "Alive"]
            ambiguous = len(active) > 1
            active_observed = len(active) == 1
            if len(active) == 1 and active[0]["payout_address"]:
                row = active[0]
                pool = evidence(row, True)
            elif not active:
                reason = "DG1 reports no live pool"
            elif len(active) == 1:
                reason = "Live DG1 pool has no supported Quai payout username"
        except Unavailable as exc:
            reason = str(exc) if payload is not None else "DG1 pool endpoint is unavailable"
        return Hardware("ElphaPex", "DG Home 1", firmware, "scrypt", serial, pool, ambiguous, reason,
                        configuration_observed=configured, active_pool_observed=active_observed,
                        configured_pool=primary)


def axeos_version_match(value):
    return re.fullmatch(AXEOS_VERSION, value, re.ASCII) if isinstance(value, str) else None


class AxeOSAdapter:
    key = "axeos"
    capabilities = ("identify", "configured_pool_read", "active_pool_verification_unsupported")

    def identify(self, address, transport):
        payload = transport.http(address, AXEOS_INFO)
        if not isinstance(payload, dict):
            raise UnknownDevice("axeos_info_not_object")
        chip = payload.get("ASICModel")
        board = token(payload.get("boardVersion"), AXEOS_BOARD)
        firmware = axeos_version_match(payload.get("version"))
        ui_version = axeos_version_match(payload.get("axeOSVersion"))
        if chip not in AXEOS_CHIPS:
            raise UnknownDevice("axeos_asic_model_unsupported")
        if not board:
            raise UnknownDevice("axeos_board_version_unrecognized")
        if not firmware:
            raise UnknownDevice("axeos_firmware_identifier_unrecognized")
        mac = token(payload.get("macAddr"), r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}")
        if mac:
            mac = mac.replace(":", "").lower()
            if mac == "0" * 12 or int(mac[:2], 16) & 1:
                mac = None
        if mac is None and any(match and (match["describe"] or match["dirty"])
                               for match in (firmware, ui_version)):
            raise UnknownDevice("axeos_development_stable_mac_unavailable")
        firmware = firmware[0]
        legacy = ("axeOSVersion" not in payload and firmware.lstrip("v") == "2.4.2"
                  and type(payload.get("asicCount")) is int and 1 <= payload["asicCount"] <= 64
                  and type(payload.get("uptimeSeconds")) is int and payload["uptimeSeconds"] >= 0
                  and token(payload.get("runningPartition"), r"(?:factory|ota_[01])"))
        if legacy and mac is None:
            raise UnknownDevice("axeos_legacy_mac_unavailable")
        schema = "legacy_v2.4.2" if legacy else "current"
        if not legacy and not ui_version:
            if not mac:
                raise UnknownDevice("axeos_ui_version_and_stable_mac_unavailable")
            try:
                companion = transport.http(address, AXEOS_ASIC)
            except (OSError, ValueError, http.client.HTTPException, RecursionError):
                raise UnknownDevice("axeos_asic_corroboration_unavailable") from None
            if not self.corroborates(companion, chip):
                raise UnknownDevice("axeos_asic_corroboration_mismatch")
            schema = "corroborated_asic"

        identity = payout_identity(payload.get("stratumUser"))
        metadata = {"identification_schema": schema}
        pool = None
        observed = False
        reason = None
        try:
            target, tls_mode = self.primary_pool_target(payload, legacy=legacy)
        except Unavailable as exc:
            reason = str(exc)
        else:
            observed = True
            metadata["primary_pool_tls_mode"] = tls_mode
            if payload.get("stratumProtocol", "SV1") != "SV1":
                reason = "AxeOS primary pool protocol is outside the supported Stratum v1 comparison"
            elif not identity:
                reason = "AxeOS primary pool has no supported Quai payout username"
            else:
                # These fields describe the configured primary, even during fallback.
                pool = PoolEvidence(target, *identity, False, time.time(), payload["stratumUser"])
        return Hardware("Bitaxe-compatible", f"AxeOS board {board} ({chip})", firmware,
                        "sha256", mac, pool, configuration_reason=reason,
                        metadata=metadata, configuration_observed=observed, configured_pool=pool)

    @staticmethod
    def primary_pool_target(payload, *, legacy):
        host, port = payload.get("stratumURL"), payload.get("stratumPort")
        host_error = "AxeOS primary pool destination must be a bare host"
        if not isinstance(host, str) or not host or len(host) > 253:
            raise Unavailable(host_error)
        if not host.startswith("["):
            try:
                host = str(ipaddress.IPv4Address(host))
            except ValueError:
                label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                if re.fullmatch(r"[0-9.]+", host) or not all(
                        token(part, label) for part in host.split(".")):
                    raise Unavailable(host_error) from None

        if type(port) is not int or not 1 <= port <= 65535:
            raise Unavailable("AxeOS primary pool port is missing or invalid")
        if "stratumTLS" not in payload:
            if not legacy:
                raise Unavailable("AxeOS primary pool TLS flag is missing")
            tls = 0  # The corroborated v2.4.2 schema uses plain Stratum.
        else:
            tls = payload["stratumTLS"]
        if type(tls) not in (int, bool):
            raise Unavailable("AxeOS primary pool TLS flag is malformed")
        if tls not in (0, 1, 2):
            raise Unavailable("AxeOS primary pool TLS flag is unsupported")

        scheme = "stratum+ssl" if tls else "stratum+tcp"
        try:
            target = pool_target(f"{scheme}://{host}:{port}")
        except Unavailable:
            raise Unavailable(host_error) from None
        return target, ("disabled", "enabled", "enabled_with_verification")[int(tls)]

    @staticmethod
    def corroborates(companion, chip):
        return (isinstance(companion, dict) and companion.get("ASICModel") == chip
                and token(companion.get("deviceModel"), AXEOS_DEVICE_MODEL)
                and type(companion.get("asicCount")) is int and 1 <= companion["asicCount"] <= 64
                and type(companion.get("defaultFrequency")) in (int, float)
                and 0 < companion["defaultFrequency"] <= 5000
                and type(companion.get("defaultVoltage")) in (int, float)
                and 0 < companion["defaultVoltage"] <= 5000)


class AvalonAdapter:
    key = "avalon"
    capabilities = ("identify", "avalon_q_documented_pool_read")
    models = {"Avalon Q": "Q", "Avalon Mini3": "Mini3", "Avalon Nano3s": "Nano3s",
              "AvalonMiner 10xx": "10xx"}

    q_pool_firmware = "25052801_14a19a2"

    def identify(self, address, transport):
        device = self.read_version(transport.avalon(address))
        if device.model != "Avalon Q" or device.firmware != self.q_pool_firmware:
            return replace(device, configuration_reason="Avalon pool verification unsupported for this model or firmware",
                           metadata={"pool_capability": "unsupported"})
        device = replace(device, metadata={"pool_capability": "documented_avalon_q"})
        if transport.avalon_pools_probe is None:
            return replace(device, configuration_reason="Avalon Q pool read requires explicit opt-in")
        try:
            raw = transport.read_avalon_pools(address)
            slots = {}
            pool, configured, active, ambiguous, reason = self.pool_sample(raw, time.time(), slots=slots)
        except Unavailable as exc:
            return replace(device, configuration_reason=str(exc))
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            return replace(device, configuration_reason="Avalon Q pool response unavailable or malformed")
        if active:
            try:
                confirmed = self.read_version(transport.avalon(address))
            except (OSError, ValueError, http.client.HTTPException, RecursionError):
                return replace(device, configuration_reason="Avalon Q identity could not be rechecked after the pool read")
            if (not device.stable_identifier
                    or (device.model, device.firmware, device.stable_identifier)
                    != (confirmed.model, confirmed.firmware, confirmed.stable_identifier)):
                return replace(device, configuration_reason="Avalon Q stable identity was missing or changed during the read")
        return replace(device, pool=pool, pool_ambiguous=ambiguous,
                       configuration_reason=reason, configuration_observed=configured, active_pool_observed=active,
                       configured_pool=slots.get(0))

    def read_version(self, raw):
        body = raw.decode("ascii").strip()
        if body.startswith("{"):
            payload = json.loads(body, object_pairs_hook=unique_fields)
            statuses, version_rows = payload.get("STATUS"), payload.get("VERSION")
            if (not isinstance(statuses, list) or len(statuses) != 1
                    or not isinstance(statuses[0], dict) or not isinstance(version_rows, list)):
                raise UnknownDevice
            status = statuses[0]
        else:
            sections = [part.strip() for part in self.split_wire(body, "|")]
            status = self.fields(sections[0])
            version_rows = [self.fields(part[8:]) for part in sections if part.startswith("VERSION,")]
        if (status.get("STATUS") != "S" or status.get("Code") not in ("22", 22)
                or len(version_rows) != 1 or not isinstance(version_rows[0], dict)):
            raise UnknownDevice
        row = version_rows[0]
        model = row.get("PROD")
        if not isinstance(model, str) or model not in self.models or row.get("MODEL") != self.models[model]:
            raise UnknownDevice
        if model == "AvalonMiner 10xx":
            firmware = token(row.get("VERSION"), r"[0-9]{8}_[a-z0-9]{7,12}_[a-z0-9]{7,12}")
        else:
            firmware = token(row.get("LVERSION"), r"[0-9]{8}_[a-f0-9]{7,12}")
        if not firmware:
            raise UnknownDevice
        dna = token(row.get("DNA"), r"[a-fA-F0-9]{16}")
        return Hardware("Canaan", model, firmware, "sha256",
                        dna.lower() if dna and int(dna, 16) else None)

    @staticmethod
    def split_wire(value, delimiter):
        fields = []
        start = 0
        escaped = False
        for index, char in enumerate(value):
            if escaped:
                escaped = False
            elif char == chr(92):
                escaped = True
            elif char == delimiter:
                fields.append(value[start:index])
                start = index + 1
        return [*fields, value[start:]]

    @classmethod
    def fields(cls, section):
        pairs = [part.split("=", 1) for part in cls.split_wire(section, ",") if "=" in part]
        result = dict(pairs)
        if len(result) != len(pairs):
            raise UnknownDevice
        return result

    @classmethod
    def pool_sample(cls, raw, now, *, slots=None):
        body = raw.decode("ascii").strip()
        if body.startswith("{"):
            payload = json.loads(body, object_pairs_hook=unique_fields, parse_constant=reject_constant,
                                 parse_float=finite_float)
            statuses, rows = payload.get("STATUS"), payload.get("POOLS")
            if (not isinstance(statuses, list) or len(statuses) != 1
                    or not isinstance(statuses[0], dict) or not isinstance(rows, list)):
                raise UnknownDevice
            status = statuses[0]
        else:
            framed = cls.split_wire(body, "|")
            if len(framed) < 2 or framed[-1] != "":
                raise Unavailable("Avalon Q plaintext pool response is incomplete")
            sections = [part.strip() for part in framed[:-1]]
            if any(not part.startswith("POOL=") for part in sections[1:]):
                raise UnknownDevice
            status = cls.fields(sections[0])
            rows = [cls.fields(section) for section in sections[1:]]
        if status.get("STATUS") != "S" or cls.wire_int(status.get("Code")) != 7:
            raise Unavailable("Avalon Q did not report a successful pools response")
        message = status.get("Msg")
        count = re.fullmatch(r"([0-9]{1,4}) Pool\(s\)", message) if isinstance(message, str) else None
        if count is None or len(rows) != int(count[1]):
            raise Unavailable("Avalon Q pool count is missing or does not match returned rows")
        stamp = cls.wire_int(status.get("When"))
        if stamp is None or not 0 < stamp <= now or now - stamp > 180:
            raise Unavailable("Avalon Q pool status timestamp is missing, stale or in the future")

        configured = []
        active = []
        indices = set()
        for row in rows:
            if not isinstance(row, dict):
                raise UnknownDevice
            index = cls.wire_int(row.get("POOL"))
            live = cls.wire_bool(row.get("Stratum Active"))
            has_stratum = cls.wire_bool(row.get("Has Stratum"))
            connection = row.get("Status")
            if (index is None or index in indices or live is None or has_stratum is None
                    or connection not in ("Alive", "Dead", "Disabled", "Rejecting")):
                raise Unavailable("Avalon Q pool has an unrecognized index, status or active flag")
            indices.add(index)
            target = pool_target(row.get("URL"))
            identity = payout_identity(row.get("User"))
            pool = PoolEvidence(target, *identity, live, stamp, row["User"]) if identity else None
            if slots is not None:
                slots[index] = replace(pool, live=False) if pool else None
            configured.append(pool)
            if live:
                runtime = row.get("Stratum URL")
                if isinstance(runtime, str) and ":" in runtime and not runtime.startswith("["):
                    runtime = f"[{runtime}]"
                if (connection != "Alive" or not has_stratum or not isinstance(runtime, str)
                        or pool_target(f"{target[0]}://{runtime}:{target[2]}") != target):
                    raise Unavailable("Avalon Q active connection disagrees with its configured pool")
                active.append(pool)
        if len(active) > 1:
            return None, True, False, True, "Avalon Q reports multiple Stratum Active pools"
        if active:
            return active[0], True, True, False, (
                None if active[0] else "Active Avalon Q pool has no supported Quai payout username"
            )
        if len(configured) == 1 and configured[0]:
            return configured[0], True, False, False, "Avalon Q pool is configured but is not active"
        return None, bool(configured), False, False, "Avalon Q has no unique active pool or usable configured payout"

    @staticmethod
    def wire_int(value):
        if type(value) is int and value >= 0:
            return value
        return int(value) if token(value, r"[0-9]{1,15}") else None

    @staticmethod
    def wire_bool(value):
        if type(value) is bool:
            return value
        if value == "true":
            return True
        if value == "false":
            return False
        return None


class GPUAdapter:
    key = "gpu"
    capabilities = ("manual_registration", "network_probe_unsupported", "nvidia_linux_inspection",
                    "authorized_process_inspection", "configured_pool_comparison")

    def identify(self, address, transport):
        raise NotImplementedError("No common GPU miner management protocol")


ADAPTERS = {adapter.key: adapter for adapter in
            (DGHomeAdapter(), AxeOSAdapter(), AvalonAdapter(), GPUAdapter())}
