"""Sanitized public RPC shape fixtures. No live calls."""

import time
import unittest
from unittest.mock import patch

from rpc_health import OFFICIAL, MonitoredProvider
from test_profitability import snapshot


class PublicRPC:
    def __init__(self):
        now = int(time.time())
        a = "0x" + "a1" * 32
        b = "0x" + "b2" * 32
        self.height = 10_000_000
        self.blocks = {
            0: {"hash": OFFICIAL["genesis_hash"], "header": {"number": "0x0"}},
            self.height: self.packet(now, self.height, a),
            self.height + 1: self.packet(now, self.height + 1, b, a),
        }
        self.calls = []
        self.conversion = hex(60 * 10**18)
        self.after_conversion = lambda: None
        self.before_latest = lambda: None

    @staticmethod
    def packet(now, height, head, parent="0x" + "11" * 32):
        state = snapshot(now, height, head, parent)
        header = {k: v for k, v in state["header"].items() if k != "hash"}
        header["location"] = "0x0000"
        return {"hash": head, "header": header, "mining": state["mining"]}

    def __call__(self, endpoint, request, timeout):
        method, params = request["method"], request["params"]
        self.calls.append((method, params))
        if method == "quai_chainId":
            value = "0x9"
        elif method == "quai_getMiningInfo":
            value = self.blocks[self.height]["mining"]
        elif method == "quai_getBlockByNumber":
            tag, full = params
            if full is not False:
                raise AssertionError("Must request hash-only transactions")
            if tag == "latest":
                self.before_latest()
            packet = self.blocks[self.height if tag == "latest" else int(tag, 16)]
            value = {key: value for key, value in packet.items() if key != "mining"}
        elif method == "quai_qiToQuai":
            amount, head = params
            if amount != "0x3e8" or not isinstance(head, str):
                raise AssertionError("Expected a one-QI quote against a block hash string")
            self.after_conversion()
            value = self.conversion
        else:
            raise AssertionError(f"Unexpected method: {method}")
        return {"jsonrpc": "2.0", "id": 1, "result": value}


class PublicRPCTests(unittest.TestCase):
    def check(self, node):
        with patch("rpc_health.fetch_rpc", side_effect=node):
            return MonitoredProvider(OFFICIAL).check()["capability"]

    def test_nested_header_and_top_level_hash_pass_integrated_check(self):
        node = PublicRPC()
        report = self.check(node)
        self.assertEqual(report["status"], "ready")
        self.assertIn(("quai_getBlockByNumber", ["latest", False]), node.calls)
        self.assertIn(("quai_qiToQuai", ["0x3e8", node.blocks[node.height]["hash"]]), node.calls)
        self.assertEqual(report["head_height"], node.height)

    def test_one_head_race_retries_and_advancement_after_quote_is_safe(self):
        node = PublicRPC()
        old = node.height
        node.before_latest = lambda: setattr(node, "height", old + 1)
        self.assertEqual(self.check(node)["head_height"], old + 1)

        node = PublicRPC()
        old = node.height
        node.after_conversion = lambda: setattr(node, "height", old + 1)
        self.assertEqual(self.check(node)["head_height"], old)

    def test_reorg_at_sampled_height_rejects_quote(self):
        node = PublicRPC()
        node.after_conversion = lambda: node.blocks[node.height].update(hash="0x" + "cc" * 32)
        self.assertEqual(self.check(node)["status"], "unavailable")

    def test_go_quai_block_with_separate_work_and_body_headers(self):
        node = PublicRPC()
        for packet in node.blocks.values():
            packet["woHeader"] = {**packet["header"], "hash": packet["hash"]}
            packet["header"] = {"number": ["0x10", "0x20"], "parentHash": ["body hash array"]}
        self.assertEqual(self.check(node)["status"], "ready")
        node.blocks[node.height]["woHeader"]["hash"] = "0x" + "dd" * 32
        self.assertEqual(self.check(node)["status"], "unavailable")

    def test_missing_hash_wrong_height_and_wrong_genesis_are_rejected(self):
        for entry, changes in (
            ("head", {"hash": None}),
            ("head", {"header": {"number": "0x1", "timestamp": "0x1", "location": "0x0000"}}),
            ("genesis", {"hash": "0x" + "ab" * 32}),
        ):
            node = PublicRPC()
            node.blocks[node.height if entry == "head" else 0].update(changes)
            with self.subTest(entry=entry, changes=changes):
                self.assertEqual(self.check(node)["status"], "unavailable")
                self.assertFalse(any(method == "quai_qiToQuai" for method, _ in node.calls))


    def test_observed_conversion_quantity_is_parsed_and_consensus_checked(self):
        node = PublicRPC()
        node.conversion = "0x6384b030900717e66"
        total = int(node.conversion, 16)
        mining = node.blocks[node.height]["mining"]
        mining.update(workshareReward=hex(total // 9), qiWorkshareReward=hex(1000 // 9),
                      baseBlockReward=hex(total - 20), estimatedBlockReward=hex(total))
        report = self.check(node)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["conversion_its_per_qi"], str(total))
