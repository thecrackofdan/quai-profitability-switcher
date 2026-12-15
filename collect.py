#!/usr/bin/env python3
"""Read-only Quai RPC and localhost Stratum snapshot collection."""

import json
import pathlib
import re
import tempfile
import urllib.request
from datetime import datetime, timezone
from functools import partial
from http.client import HTTPException
from math import isfinite

ROOT = pathlib.Path(__file__).resolve().parent
OUT = ROOT / "data" / "latest.json"
MAX_RESPONSE_BYTES = 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def finite_float(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError("Telemetry contains an out-of-range number")
    return number


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object field")
        result[key] = value
    return result


def fetch(url, payload=None):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with OPENER.open(request, timeout=5) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPException as exc:
        raise OSError(f"Invalid HTTP response ({type(exc).__name__})") from exc
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("Telemetry response exceeds size limit")
    return decode_telemetry(body)


def decode_telemetry(body):
    return json.loads(body, parse_constant=reject_constant, parse_float=finite_float,
                      object_pairs_hook=unique_fields)


def quantity(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,64}", value):
        raise ValueError("Invalid hexadecimal RPC quantity")
    return int(value, 16)


def rpc(method, port=9200, params=()):
    if method not in ("quai_getMiningInfo", "quai_getHeaderByNumber", "quai_qiToQuai"):
        raise ValueError("Unsupported collection RPC method")
    return request_rpc(f"http://127.0.0.1:{port}", method, params)


def request_rpc(url, method, params):
    result = fetch(url, {
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
    })
    if (not isinstance(result, dict) or result.get("jsonrpc") != "2.0"
            or type(result.get("id")) is not int or result["id"] != 1
            or "error" in result or "result" not in result):
        raise ValueError(f"{method} did not return a valid RPC result")
    return result["result"]


def collect_network(rpc_port=9200, *, anchor_height=None, rpc_call=None, canonical_reader=None):
    call = rpc if rpc_call is None else rpc_call
    # A new block or reorg can occur between calls. Retry the race once.
    for _ in range(2):
        stamp = datetime.now(timezone.utc).isoformat()
        mining = call("quai_getMiningInfo", rpc_port)
        if not isinstance(mining, dict):
            raise ValueError("Invalid mining info response")
        height = quantity(mining.get("blockNumber"))
        block_hash = mining.get("blockHash")
        if not isinstance(block_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", block_hash):
            raise ValueError("Invalid mining info block hash")
        if canonical_reader is None:
            header = call("quai_getHeaderByNumber", rpc_port, ["latest"])
            work_header = header.get("woHeader") if isinstance(header, dict) else None
        else:
            work_header = canonical_reader(rpc_port, "latest")
        if not isinstance(work_header, dict):
            raise ValueError("Missing RPC work-object header")
        block_hash = block_hash.lower()
        work_hash = work_header.get("hash")
        if isinstance(work_hash, str) and work_hash.lower() == block_hash and quantity(work_header.get("number")) == height:
            head_timestamp = quantity(work_header.get("timestamp"))
            break
    else:
        raise ValueError("Canonical RPC header does not match mining info")

    fields = ("hash", "parentHash", "number", "timestamp", "difficulty", "primeTerminusNumber",
              "shaDiffAndCount", "scryptDiffAndCount", "location")
    snapshot = {"timestamp": stamp, "block_height": height, "head_timestamp": head_timestamp,
                "mining": mining, "header": {key: work_header[key] for key in fields if key in work_header}}
    if canonical_reader is not None:
        snapshot["canonical_method"] = "quai_getBlockByNumber"
    if anchor_height is not None and (type(anchor_height) is not int or not 0 < anchor_height < 2**63):
        raise ValueError("Invalid saved canonical anchor height")
    if anchor_height is not None and height > anchor_height + 1:
        historical = canonical_reader or (header_at if rpc_call is None else partial(header_at, rpc_call=call))
        anchor = historical(rpc_port, anchor_height)
        # Check the sampled head by height, so normal growth beyond it does not invalidate the proof.
        confirmed = historical(rpc_port, height)
        if confirmed["hash"].lower() != block_hash:
            raise ValueError("Canonical head changed while verifying the previous observation")
        snapshot["chain_anchor"] = {"height": anchor_height, "hash": anchor["hash"]}
    return snapshot


def header_at(rpc_port, height, *, rpc_call=None):
    call = rpc if rpc_call is None else rpc_call
    header = call("quai_getHeaderByNumber", rpc_port, [hex(height)])
    work = header.get("woHeader") if isinstance(header, dict) else None
    if (not isinstance(work, dict) or quantity(work.get("number")) != height
            or not isinstance(work.get("hash"), str)
            or not re.fullmatch(r"0x[0-9a-fA-F]{64}", work["hash"])):
        raise ValueError("Historical canonical header unavailable")
    return work


def collect_snapshot(rpc_port=9200, stats_port=3336, *, anchor_height=None):
    snapshot = collect_network(rpc_port, anchor_height=anchor_height)
    pool = fetch(f"http://127.0.0.1:{stats_port}/api/pool/stats")
    workers = pool.get("workersConnected") if isinstance(pool, dict) else None
    if type(workers) is not int or workers < 0:
        raise ValueError("Invalid Stratum workersConnected")
    return {**snapshot, "pool": pool}


def save_snapshot(snapshot, path=OUT):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False)
    temporary = pathlib.Path(stream.name)
    try:
        with stream:
            json.dump(snapshot, stream, indent=2, allow_nan=False)
            stream.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    snapshot = collect_snapshot()
    save_snapshot(snapshot)
    print(json.dumps({"event": "snapshot_saved", "path": str(OUT),
                      "height": snapshot["block_height"],
                      "workers_connected": snapshot["pool"]["workersConnected"]}))


if __name__ == "__main__":
    main()
