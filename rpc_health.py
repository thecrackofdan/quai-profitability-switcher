"""Read-only capability probes for the configured Quai profitability source."""

import json
import time
from http.client import HTTPException
from socket import gaierror
from ssl import SSLError
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request

from chain_provider import LocalProvider, RemoteProvider
from collect import MAX_RESPONSE_BYTES, OPENER, collect_network, decode_telemetry, header_at
from market_prices import AutomaticPrices, NodeConversion, retry_seconds
from profitability import network_inputs, utc_stamp, validate_conversion

OFFICIAL = {
    "kind": "official",
    "url": "https://rpc.quai.network/cyprus1",
    "chain_id": 9,
    "location": "0x0000",
    # go-quai v0.57.1 params/config.go, ProgpowColosseumGenesisHash.
    "genesis_hash": "0xac81c28f1a72591b87b5f16c9793cdc0e87c45c6d426d1a364c3b8f6386b5b8b",
}
OFFICIAL_IDENTITY_VERSION = "go-quai-v0.57.1-cyprus-1"
METHODS = ("quai_chainId", "quai_getBlockByNumber", "quai_getMiningInfo", "quai_qiToQuai")
LOCAL_METHODS = ("quai_getHeaderByNumber", "quai_getMiningInfo", "quai_qiToQuai")
PROBE_TIMEOUT = 12
CALL_TIMEOUT = 3
READY_REFRESH = 300
CACHE_SECONDS = 3


def fetch_rpc(endpoint, payload, timeout):
    request = Request(endpoint, data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    with OPENER.open(request, timeout=timeout) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("RPC response exceeds the size limit")
    return decode_telemetry(body)


def classify_error(code, message):
    if code in (-32601, -32004):
        return "missing"
    if code == -32602:
        return "invalid_parameters"
    if code in (401, 403):
        return "restricted"
    if code in (429, -32005):
        return "rate_limited"
    if isinstance(message, str):
        message = message[:300].lower()
        if any(word in message for word in ("unauthorized", "forbidden", "not allowed", "access denied")):
            return "restricted"
        if any(word in message for word in ("rate limit", "too many requests")):
            return "rate_limited"
    return "temporary"


class RpcProbe:
    def __init__(self, monotonic, methods, clock=time.time):
        self.monotonic = monotonic
        self.deadline = monotonic() + PROBE_TIMEOUT
        self.methods = dict.fromkeys(methods, "unchecked")
        self.connectivity = "unchecked"
        self.failure = None
        self.retry_after = 0
        self.clock = clock

    def fail(self, method, status, reason=None):
        self.methods[method] = status
        if reason is None and status in {"missing", "restricted"}:
            reason = f"Connected to the RPC, but {method} is unavailable. This method is required for profitability."
        self.failure = reason or f"{method} capability is {status.replace('_', ' ')}"
        raise ValueError(self.failure)

    def call(self, method, endpoint, params=()):
        if method not in self.methods:
            raise ValueError("Unsupported capability probe method")
        timeout = min(self.deadline - self.monotonic(), CALL_TIMEOUT)
        if timeout <= 0:
            self.fail(method, "temporary")
        try:
            body = fetch_rpc(endpoint, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout)
        except HTTPError as exc:
            self.connectivity = "reachable"
            if exc.code in (429, 503):
                self.retry_after = retry_seconds(exc, self.clock())
            exc.close()
            self.fail(method, classify_error(exc.code, None))
        except (OSError, HTTPException) as exc:
            self.connectivity = "unavailable"
            cause = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(cause, gaierror):
                reason = "RPC host name could not be resolved"
            elif isinstance(cause, SSLError):
                reason = "RPC TLS connection could not be verified"
            elif isinstance(cause, TimeoutError):
                reason = "RPC connection timed out"
            else:
                reason = "RPC connection could not be established"
            self.fail(method, "temporary", reason)
        except (ValueError, RecursionError):
            self.connectivity = "reachable"
            self.fail(method, "invalid_response")
        self.connectivity = "reachable"
        if (not isinstance(body, dict) or body.get("jsonrpc") != "2.0"
                or type(body.get("id")) is not int or body["id"] != 1):
            self.fail(method, "invalid_response")
        if "error" in body:
            error = body["error"]
            if not isinstance(error, dict) or "result" in body or type(error.get("code")) is not int:
                self.fail(method, "invalid_response")
            self.fail(method, classify_error(error["code"], error.get("message")))
        if "result" not in body or body["result"] is None:
            self.fail(method, "invalid_response")
        self.methods[method] = "available"
        return body["result"]


class MonitoredProvider:
    def __init__(self, config, *, monotonic=time.monotonic, clock=time.time):
        self.kind = config["kind"]
        self._monotonic = monotonic
        self._clock = clock
        self._next_check = monotonic()
        self._failures = 0
        self._lock = Lock()
        self._active = None
        self._config = dict(config)
        self._snapshot_cache = None
        self._quote_cache = None
        if self.kind == "official":
            self._config.update(OFFICIAL)
        elif self.kind not in ("custom", "local"):
            raise ValueError("Unknown profitability provider kind")
        if self.kind == "local":
            rpc_port = self._config.get("rpc_port", 9200)
            stats_port = self._config.get("stats_port", 3336)
            for port in (rpc_port, stats_port):
                if type(port) is not int or not 1 <= port <= 65535:
                    raise ValueError("Invalid local provider port")
            self._local_url = f"http://127.0.0.1:{rpc_port}"
            self._provider = LocalProvider(rpc_port, stats_port, market=config.get("market"))
            self._methods = LOCAL_METHODS
        else:
            self._provider = self._remote()
            self._methods = METHODS
            self._prices = AutomaticPrices(self._provider.price_provider.market, self)
        self._capability = {
            "status": "unchecked", "connectivity": "unchecked",
            "methods": dict.fromkeys(self._methods, "unchecked"), "reason": None, "checked_at": None,
        }

    def _remote(self, rpc_call=None):
        config = self._config
        return RemoteProvider(config.get("url"), config.get("chain_id"), config.get("genesis_hash"),
                              market=config.get("market"), secondary=config.get("secondary"),
                              rpc_call=rpc_call, expected_location=config.get("location"))

    def status(self):
        capability = self._capability
        return {
            "kind": self.kind, "configured": True,
            "network": "Quai Mainnet" if self.kind == "official" else "Operator-selected network",
            "zone": "Cyprus-1" if self.kind == "official" else None,
            "identity_version": OFFICIAL_IDENTITY_VERSION if self.kind == "official" else None,
            "capability": {**capability, "methods": dict(capability["methods"])},
        }

    def due_for_check(self):
        return ((self._active is None or not self._active.is_alive())
                and self._monotonic() >= self._next_check)

    def _probe(self, probe):
        if self.kind == "local":
            endpoint = self._local_url
            snapshot = collect_network(endpoint, rpc_call=probe.call)
            conversion = NodeConversion(
                endpoint, rpc_call=probe.call,
                canonical_header=lambda url, height: header_at(url, height, rpc_call=probe.call))
        else:
            conversion = self._remote(probe.call)
            snapshot = conversion.snapshot()
        _, _, network = network_inputs(snapshot, self._clock(), 180)
        quote = conversion.quote(snapshot)
        validate_conversion(quote, network, self._clock())
        return snapshot, quote

    def _bounded(self, work, *, failure):
        probe = RpcProbe(self._monotonic, self._methods, self._clock)
        outcome = []

        def run():
            try:
                outcome.append((work(probe), None))
            except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
                outcome.append((None, probe.failure or failure))

        self._active = Thread(target=run, daemon=True)
        self._active.start()
        self._active.join(PROBE_TIMEOUT)
        result, reason = outcome[0] if outcome else (None, "RPC capability check exceeded its time limit")
        if reason is not None:
            self._failures = min(self._failures + 1, 6)
            delay = min(900, 30 * 2**(self._failures - 1))
            self._next_check = self._monotonic() + max(delay, min(86400, probe.retry_after))
            self._snapshot_cache = self._quote_cache = None
            self._capability = {
                "status": "unavailable", "connectivity": probe.connectivity,
                "methods": dict(probe.methods), "reason": reason, "checked_at": utc_stamp(self._clock()),
            }
            raise ValueError(reason)
        return result, probe

    def check(self):
        with self._lock:
            if not self.due_for_check():
                return self.status()
            try:
                (snapshot, quote), probe = self._bounded(
                    self._probe, failure="Pinned network identity, canonical head or same-head mining data could not be verified")
            except ValueError:
                return self.status()
            now = self._monotonic()
            self._failures = 0
            self._next_check = now + READY_REFRESH
            self._capability = {
                "status": "ready", "connectivity": probe.connectivity,
                "methods": dict(probe.methods), "reason": None, "checked_at": utc_stamp(self._clock()),
                "head_height": quote.height, "head_hash": quote.block_hash,
                "head_timestamp": utc_stamp(quote.observed_at), "conversion_its_per_qi": str(quote.output_its),
            }
            if self.kind != "local":
                self._snapshot_cache = (None, now, snapshot)
                self._quote_cache = (quote.block_hash, None, now, quote)
            return self.status()

    def _require_ready(self):
        if self.kind != "local" and self._capability["status"] != "ready":
            raise ValueError("Remote Quai RPC capability has not been verified")

    def snapshot(self, anchor_height=None):
        if self.kind == "local":
            return self._provider.snapshot(anchor_height=anchor_height)
        with self._lock:
            self._require_ready()
            cached = self._snapshot_cache
            if cached and cached[0] == anchor_height and 0 <= self._monotonic() - cached[1] < CACHE_SECONDS:
                return cached[2]

            def sample(probe):
                snapshot = self._remote(probe.call).snapshot(anchor_height=anchor_height)
                network_inputs(snapshot, self._clock(), 180)
                return snapshot

            snapshot, _ = self._bounded(sample, failure="Canonical mining inputs are stale or inconsistent")
            if cached and cached[2]["header"]["hash"] != snapshot["header"]["hash"]:
                self._quote_cache = None
            self._snapshot_cache = (anchor_height, self._monotonic(), snapshot)
            return snapshot

    def quote(self, snapshot):
        with self._lock:
            self._require_ready()
            _, _, network = network_inputs(snapshot, self._clock(), 180)
            head = network["block_hash"]
            anchor = snapshot.get("chain_anchor")
            cached = self._quote_cache
            if cached and (head, anchor) == cached[:2] and 0 <= self._monotonic() - cached[2] < CACHE_SECONDS:
                return cached[3]

            def read_quote(probe):
                quote = self._remote(probe.call).quote(snapshot)
                validate_conversion(quote, network, self._clock())
                return quote

            quote, _ = self._bounded(read_quote, failure="Same-head conversion quote is stale or inconsistent")
            self._quote_cache = (head, anchor, self._monotonic(), quote)
            return quote

    def prices(self, snapshot):
        self._require_ready()
        if self.kind == "local":
            return self._provider.prices(snapshot)
        return self._prices.prices(snapshot)


def main():
    report = MonitoredProvider(OFFICIAL).check()
    print(json.dumps(report, allow_nan=False, indent=2))
    return 0 if report["capability"]["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
