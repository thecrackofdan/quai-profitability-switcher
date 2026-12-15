"""Versioned, private operator settings for the local dashboard."""

import json
import os
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
from math import isfinite
from pathlib import Path
from threading import TIMEOUT_MAX

from chain_provider import https_endpoint
from collect import quantity, unique_fields
from decision import DecisionEngine
from inventory import address_bytes, ledger
from persistent import check_device
from profitability import block_hash

CHOICES = {
    "threshold": ("0.05", "0.10", "0.25", "0.50", "1", "2", "5"),
    "sustain_seconds": (60, 180, 300, 600, 900, 1800),
    "interval": (30, 60, 120, 300),
    "cooldown_seconds": (60, 300, 600, 1800, 3600),
    "min_polls": (2, 3, 5, 10),
}
DEFAULTS = {
    "threshold": "0.25", "sustain_seconds": 180, "interval": 60,
    "cooldown_seconds": 300, "min_polls": 3,
}
PRESETS = {
    "balanced": DEFAULTS,
    "aggressive": dict(threshold="0.10", sustain_seconds=60, interval=30,
                       cooldown_seconds=300, min_polls=3),
    "conservative": dict(threshold="1", sustain_seconds=600, interval=120,
                         cooldown_seconds=1800, min_polls=5),
}
DEFAULT_TOLERANCE = "0.01"
MODES = ("disabled", "shadow", "dry-run")
ASSETS = ("quai", "qi")
APPLICATION_ID = 0x51534442
SCHEMA_VERSION = 3


class Conflict(ValueError):
    """The submitted revision was superseded by another write."""


def effective(settings, device):
    override = settings["devices"].get(device, {})
    return {
        "policy": {**settings["global"]["policy"], **override.get("policy", {})},
        "payout": {**settings["global"]["payout"], **override.get("payout", {})},
        "current": override.get("current"),
        "name": override.get("name"),
    }


def management(settings, device):
    global_scope = settings["global"]
    scope = settings["devices"].get(device, {})
    return {"managed": scope.get("managed", False),
            "preset": scope.get("preset") or global_scope["preset"],
            "tolerance": scope.get("tolerance") or global_scope["tolerance"]}


def public(settings):
    result = deepcopy(settings)
    for scope in (result["global"], *result["devices"].values()):
        scope["payout"] = {
            asset: True if value is not None else None
            for asset, value in scope["payout"].items()
        }
    return result


def _fields(value, allowed, label, *, required=()):
    if not isinstance(value, dict) or value.keys() - allowed or set(required) - value.keys():
        raise ValueError(f"Invalid {label} fields")
    return value


def _text(value, label, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or not value.isprintable()):
        raise ValueError(f"Invalid {label}")
    return value.strip()


def _device(value):
    if value is None:
        raise ValueError("Device ID is required")
    check_device(value)
    return value


def _policy(patch, *, legacy=False, inherit=False, custom=False):
    result = {}
    for key, value in _fields(patch, CHOICES.keys(), "policy").items():
        if value is None and inherit:
            result[key] = value
            continue
        if legacy:
            if key == "threshold" and type(value) in (str, int, float):
                result[key] = str(value)
                continue
            if key != "threshold" and type(value) in (int, float):
                result[key] = value
                continue
        if custom:
            if key == "threshold":
                result[key] = _decimal_choice(value, 1000)
                continue
            minimum, maximum = {"sustain_seconds": (1, 86400), "interval": (15, 3600),
                                "cooldown_seconds": (1, 86400), "min_polls": (2, 100)}[key]
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError("Custom policy is outside its allowed range")
            result[key] = value
            continue
        options = CHOICES[key]
        if type(value) is not type(options[0]) or value not in options:
            raise ValueError(f"Unsupported policy choice for {key}")
        result[key] = value
    return result


def _decimal_choice(value, maximum):
    if (not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4})?", value)
            or Decimal(value) > maximum):
        raise ValueError("Invalid decimal policy value")
    return value


def _preset(value, *, inherit=False):
    if value is None and inherit:
        return
    if not isinstance(value, str) or value not in (*PRESETS, "custom"):
        raise ValueError("Invalid policy preset")


def _apply_policy(scope, patch, *, inherit=False):
    if "preset" in patch:
        value = patch["preset"]
        _preset(value, inherit=inherit)
        scope["preset"] = value
        if value is None:
            scope["policy"].clear()
        elif value in PRESETS:
            if patch.get("policy"):
                raise ValueError("Custom fields require the Custom preset")
            scope["policy"] = PRESETS[value].copy()
    if "tolerance" in patch:
        value = patch["tolerance"]
        scope["tolerance"] = None if inherit and value is None else _decimal_choice(value, 5)
    changes = _policy(patch.get("policy", {}), inherit=inherit, custom=patch.get("preset") == "custom")
    if changes:
        for key, value in changes.items():
            if value is None:
                scope["policy"].pop(key, None)
            else:
                scope["policy"][key] = value
        scope["preset"] = "custom" if scope["policy"] or not inherit else None


def _payout(patch):
    result = {}
    for asset, value in _fields(patch, set(ASSETS), "payout").items():
        if value is None:
            result[asset] = None
            continue
        try:
            raw = address_bytes(value)
        except ValueError:
            raise ValueError(f"Invalid {asset.upper()} payout address") from None
        if ledger(raw) != asset.upper():
            raise ValueError(f"Payout address must use the {asset.upper()} ledger")
        result[asset] = "0x" + raw.hex()
    return result


def _validate_effective(policy, payout):
    try:
        interval = policy["interval"]
        if not isfinite(interval) or not 0 < interval < TIMEOUT_MAX:
            raise ValueError
        DecisionEngine(
            threshold=policy["threshold"], sustain_seconds=policy["sustain_seconds"],
            min_polls=policy["min_polls"], cooldown_seconds=policy["cooldown_seconds"],
            max_poll_gap=interval * 1.5,
        )
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Invalid switching policy") from None
    quai, qi = payout["quai"], payout["qi"]
    if quai and qi and address_bytes(quai)[0] != address_bytes(qi)[0]:
        raise ValueError("QUAI and QI payout addresses must use the same zone")


def network_settings(value):
    _fields(value, {"kind", "url", "secondary", "chain_id", "genesis_hash", "rpc_port", "stats_port"},
            "network", required={"kind"})
    kind = value["kind"]
    if kind == "local":
        _fields(value, {"kind", "rpc_port", "stats_port"}, "local network")
        if any(type(value[key]) is not int or not 1 <= value[key] <= 65535
               for key in ("rpc_port", "stats_port") if key in value):
            raise ValueError("Invalid local port")
        return dict(value)
    if kind == "official":
        _fields(value, {"kind", "secondary"}, "official network")
    elif kind == "custom":
        _fields(value, {"kind", "url", "chain_id", "genesis_hash", "secondary"}, "custom network",
                required={"url", "chain_id", "genesis_hash"})
        https_endpoint(value["url"])
        chain_id = value["chain_id"]
        if isinstance(chain_id, str):
            chain_id = int(chain_id) if re.fullmatch(r"[0-9]{1,78}", chain_id) else quantity(chain_id)
        if type(chain_id) is not int or not 0 < chain_id < 2**256:
            raise ValueError("Invalid network chain ID")
        block_hash(value["genesis_hash"])
    else:
        raise ValueError("Select Official, Custom or Local")
    if "secondary" in value:
        https_endpoint(value["secondary"])
        if value["secondary"] == value.get("url", "https://rpc.quai.network/cyprus1"):
            raise ValueError("Corroboration must use a separate RPC endpoint")
    return dict(value)


def _validate_settings(settings):
    keys = {"mode", "profile", "global", "devices", "network"}
    _fields(settings, keys, "saved settings", required=keys)
    network_settings(settings["network"])
    if settings["mode"] not in MODES:
        raise ValueError("Invalid dashboard mode")
    if settings["profile"] is not None:
        _text(settings["profile"], "profile", 128)
    global_keys = {"policy", "payout", "preset", "tolerance"}
    global_scope = _fields(settings["global"], global_keys, "saved global settings",
                           required=global_keys)
    _fields(global_scope["policy"], CHOICES.keys(), "global policy", required=CHOICES)
    _fields(global_scope["payout"], set(ASSETS), "global payout", required=ASSETS)
    _preset(global_scope["preset"])
    _decimal_choice(global_scope["tolerance"], 5)
    _policy(global_scope["policy"], legacy=True)
    _payout(global_scope["payout"])
    _validate_effective(global_scope["policy"], global_scope["payout"])

    if not isinstance(settings["devices"], dict):
        raise ValueError("Invalid saved devices")
    keys = {"name", "policy", "payout", "current", "managed", "preset", "tolerance"}
    for device, override in settings["devices"].items():
        _device(device)
        _fields(override, keys, "saved device settings", required=keys)
        if override["name"] is not None:
            _text(override["name"], "device name", 128)
        if override["current"] not in (None, "QUAI", "QI"):
            raise ValueError("Invalid current ledger")
        _preset(override["preset"], inherit=True)
        if override["tolerance"] is not None:
            _decimal_choice(override["tolerance"], 5)
        if type(override["managed"]) is not bool:
            raise ValueError("Invalid miner selection")
        _policy(override["policy"], legacy=True)
        if any(value is None for value in _payout(override["payout"]).values()):
            raise ValueError("Invalid saved payout override")
        configured = effective(settings, device)
        _validate_effective(configured["policy"], configured["payout"])


def _apply(settings, patch, profiles, devices):
    _fields(patch, {"mode", "profile", "global", "device", "network"}, "settings patch")
    if "network" in patch:
        settings["network"] = network_settings(patch["network"])
    if "mode" in patch:
        if patch["mode"] not in MODES:
            raise ValueError("Invalid dashboard mode")
        settings["mode"] = patch["mode"]
    if "profile" in patch:
        profile = patch["profile"]
        if profile is not None and _text(profile, "profile", 128) not in profiles:
            raise ValueError("Unknown dashboard profile")
        settings["profile"] = profile if profile is None else profile.strip()
    if "global" in patch:
        scope = _fields(patch["global"], {"policy", "payout", "preset", "tolerance"}, "global settings")
        _apply_policy(settings["global"], scope)
        settings["global"]["payout"].update(_payout(scope.get("payout", {})))
    if "device" in patch:
        scope = _fields(patch["device"], {"id", "name", "policy", "payout", "current", "managed", "preset", "tolerance"},
                        "device settings", required={"id"})
        device = _device(scope["id"])
        if device not in devices:
            raise ValueError("Unknown dashboard device")
        override = settings["devices"].setdefault(
            device, {"name": None, "policy": {}, "payout": {}, "current": None,
                     "managed": False, "preset": None, "tolerance": None})
        if "name" in scope:
            name = scope["name"]
            override["name"] = name if name is None else _text(name, "device name", 128)
        if "current" in scope:
            override["current"] = scope["current"]
        if "managed" in scope:
            override["managed"] = scope["managed"]
        _apply_policy(override, scope, inherit=True)
        for asset, value in _payout(scope.get("payout", {})).items():
            if value is None:
                override["payout"].pop(asset, None)
            else:
                override["payout"][asset] = value
        if not any(override.values()):
            del settings["devices"][device]


class Store:
    """Persist all settings and their revision in one SQLite transaction."""

    def __init__(self, path, legacy_policy=None, *, legacy_devices=None):
        self.path = Path(path)
        self.legacy_policy = deepcopy(legacy_policy)
        self.legacy_devices = deepcopy(legacy_devices)

    def _initial(self):
        settings = {
            "mode": "disabled", "profile": None, "devices": {}, "network": {"kind": "official"},
            "global": {"policy": DEFAULTS.copy(), "payout": dict.fromkeys(ASSETS),
                       "preset": "balanced", "tolerance": DEFAULT_TOLERANCE},
        }
        if self.legacy_policy is not None:
            settings["global"]["policy"].update(_policy(self.legacy_policy, legacy=True))
            settings["global"].update(preset="custom", tolerance="0")
        if self.legacy_devices is not None:
            if not isinstance(self.legacy_devices, dict):
                raise ValueError("Invalid legacy device policies")
            for device, policy in self.legacy_devices.items():
                settings["devices"][_device(device)] = {
                    "name": None, "policy": _policy(policy, legacy=True),
                    "payout": {}, "current": None, "managed": False, "preset": "custom", "tolerance": "0",
                }
        _validate_settings(settings)
        return settings

    @contextmanager
    def _transaction(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Settings database must be a dedicated regular file")
                for suffix in ("-journal", "-wal", "-shm"):
                    try:
                        sidecar = self.path.with_name(self.path.name + suffix).lstat()
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(sidecar.st_mode) or sidecar.st_nlink != 1:
                        raise ValueError("Invalid settings database sidecar")
                with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    application, = conn.execute("PRAGMA application_id").fetchone()
                    version, = conn.execute("PRAGMA user_version").fetchone()
                    objects = conn.execute(
                        "SELECT type, name FROM sqlite_schema WHERE substr(name, 1, 7) <> 'sqlite_'"
                    ).fetchall()
                    new = application == version == 0 and not objects
                    if not new and (application != APPLICATION_ID or version not in (1, 2, SCHEMA_VERSION)
                                    or objects != [("table", "dashboard_settings")]):
                        raise ValueError("Unrecognized dashboard settings database or version")
                    os.fchmod(fd, 0o600)
                    if new:
                        initial = self._initial()
                        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                        conn.execute("""
                            CREATE TABLE dashboard_settings (
                                id INTEGER PRIMARY KEY CHECK (id = 1),
                                revision INTEGER NOT NULL CHECK (revision >= 0),
                                payload TEXT NOT NULL
                            )
                        """)
                        conn.execute("INSERT INTO dashboard_settings VALUES (1, 0, ?)",
                                     (json.dumps(initial, allow_nan=False),))
                    elif version in (1, 2):
                        old, = conn.execute("SELECT payload FROM dashboard_settings WHERE id = 1").fetchone()
                        config = json.loads(old, object_pairs_hook=unique_fields)
                        if version == 1:
                            config["global"].update(
                                preset="balanced" if config["global"]["policy"] == DEFAULTS else "custom",
                                tolerance="0")
                            for override in config["devices"].values():
                                override.update(managed=False, preset="custom" if override["policy"] else None,
                                                tolerance=None)
                        config["network"] = {"kind": "local"}
                        _validate_settings(config)
                        conn.execute("UPDATE dashboard_settings SET payload=? WHERE id=1",
                                     (json.dumps(config, allow_nan=False),))
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    yield conn
            finally:
                os.close(fd)
        except (OSError, sqlite3.Error):
            raise ValueError("Dashboard settings database is unavailable") from None

    @staticmethod
    def _read(conn):
        row = conn.execute("SELECT revision, payload FROM dashboard_settings WHERE id = 1").fetchone()
        if row is None or type(row[0]) is not int or row[0] < 0:
            raise ValueError("Invalid dashboard settings revision")
        revision, payload = row
        try:
            settings = json.loads(payload, object_pairs_hook=unique_fields)
            _validate_settings(settings)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Invalid saved dashboard settings") from None
        return revision, settings

    def read(self):
        with self._transaction() as conn:
            return self._read(conn)

    def update(self, revision, patch, *, profiles, devices):
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid dashboard settings revision")
        with self._transaction() as conn:
            saved_revision, settings = self._read(conn)
            if revision != saved_revision:
                raise Conflict("Settings changed. Reload and retry.")
            if saved_revision == 2**63 - 1:
                raise ValueError("Dashboard settings revision limit reached")
            _apply(settings, patch, profiles, devices)
            _validate_settings(settings)
            next_revision = revision + 1
            conn.execute("UPDATE dashboard_settings SET revision = ?, payload = ? WHERE id = 1",
                         (next_revision, json.dumps(settings, allow_nan=False)))
            return next_revision, settings
