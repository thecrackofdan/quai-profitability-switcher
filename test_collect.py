import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collect import collect_snapshot, fetch, rpc, save_snapshot

HASH = "0x" + "12" * 32


class CollectorTests(unittest.TestCase):
    def test_rpc_head_race_retries_and_uses_matching_header(self):
        mining = {"blockNumber": "0x9", "blockHash": HASH}
        header = {"woHeader": {"number": "0x9", "hash": HASH, "timestamp": "0x20"}}
        orphan = {**mining, "blockHash": "0x" + "34" * 32}
        with patch("collect.rpc", side_effect=[orphan, header, mining, header]) as call, \
             patch("collect.fetch", return_value={"workersConnected": 2}):
            snapshot = collect_snapshot()
        self.assertEqual(snapshot["block_height"], 9)
        self.assertEqual(snapshot["head_timestamp"], 32)
        self.assertEqual(call.call_args.args, ("quai_getHeaderByNumber", 9200, ["latest"]))

    def test_mismatched_header_fails(self):
        mining = {"blockNumber": "0x9", "blockHash": HASH}
        header = {"woHeader": {"number": "0x8", "hash": HASH, "timestamp": "0x20"}}
        with patch("collect.rpc", side_effect=[mining, header] * 2):
            with self.assertRaisesRegex(ValueError, "header"):
                collect_snapshot()

    def test_rpc_error_and_wrong_id_are_rejected(self):
        for payload in ({"jsonrpc": "2.0", "id": 1, "error": {}},
                        {"jsonrpc": "2.0", "id": True, "result": "0x1"}):
            with self.subTest(payload=payload), patch("collect.fetch", return_value=payload):
                with self.assertRaises(ValueError):
                    rpc("quai_getMiningInfo")

    def test_response_size_and_nonstandard_json_are_rejected(self):
        with patch("collect.OPENER.open") as open_response:
            response = open_response.return_value.__enter__.return_value
            for value in (b"12345", b"NaN"):
                with self.subTest(value=value), patch("collect.MAX_RESPONSE_BYTES", 4):
                    response.read.return_value = value
                    with self.assertRaises(ValueError):
                        fetch("http://127.0.0.1:9200")

    def test_failed_snapshot_replacement_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "latest.json"
            path.write_text(json.dumps({"prior": True}))
            with self.assertRaises(ValueError):
                save_snapshot({"bad": float("nan")}, path)
            self.assertEqual(json.loads(path.read_text()), {"prior": True})
            self.assertEqual(list(path.parent.iterdir()), [path])
