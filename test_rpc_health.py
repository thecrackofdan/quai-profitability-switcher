import json
import time
import unittest
from socket import gaierror
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from rpc_health import OFFICIAL, MonitoredProvider
from test_profitability import snapshot



def canonical_packet(work, tag, genesis_hash):
    if tag == "0x0":
        return {"hash": genesis_hash, "header": {"number": "0x0"}}
    return {"hash": work["hash"], "header": {key: value for key, value in work.items() if key != "hash"}}


class RpcHealthTests(unittest.TestCase):
    def test_ready_requires_pinned_conversion_and_consistent_data(self):
        tick = 1
        calls = []
        packet = snapshot(now=int(time.time()))
        packet["header"]["location"] = OFFICIAL["location"]

        def reply(endpoint, envelope, timeout):
            self.assertGreater(timeout, 0)
            calls.append(envelope)
            method = envelope["method"]
            if method == "quai_getBlockByNumber":
                tag, full = envelope["params"]
                self.assertIs(full, False)
                result = canonical_packet(packet["header"], tag, OFFICIAL["genesis_hash"])
            else:
                result = {"quai_chainId": "0x9", "quai_getMiningInfo": packet["mining"],
                          "quai_qiToQuai": hex(60 * 10**18)}[method]
            return {"jsonrpc": "2.0", "id": 1, "result": result}

        provider = MonitoredProvider(OFFICIAL, monotonic=lambda: tick)
        self.assertTrue(provider.due_for_check())
        with self.assertRaises(ValueError):
            provider.snapshot()
        with patch("rpc_health.fetch_rpc", side_effect=reply):
            status = provider.check()
        self.assertEqual(status["capability"]["status"], "ready")
        self.assertEqual(status["capability"]["connectivity"], "reachable")
        quote = next(call for call in calls if call["method"] == "quai_qiToQuai")
        self.assertEqual(quote["params"], ["0x3e8", packet["header"]["hash"]])
        self.assertFalse(provider.due_for_check())
        tick += 1000
        self.assertTrue(provider.due_for_check())
        self.assertNotIn(OFFICIAL["url"], json.dumps(status))
        self.assertNotIn(OFFICIAL["genesis_hash"], json.dumps(status))

    def test_structured_rpc_error_is_retained_without_response_text(self):
        for code, expected in ((-32601, "missing"), (-32602, "invalid_parameters"),
                               (429, "rate_limited"), (-32000, "temporary")):
            with self.subTest(code=code), patch("rpc_health.fetch_rpc", return_value={
                    "jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": "private origin"}}):
                provider = MonitoredProvider(OFFICIAL)
                status = provider.check()["capability"]
                self.assertEqual(status["status"], "unavailable")
                self.assertEqual(status["methods"]["quai_chainId"], expected)
                self.assertEqual(status["connectivity"], "reachable")
                self.assertNotIn("private origin", json.dumps(status))
                self.assertFalse(provider.due_for_check())

    def test_dns_failure_is_unreachable_and_result_is_redacted(self):
        with patch("rpc_health.fetch_rpc", side_effect=URLError(gaierror(OFFICIAL["url"]))):
            status = MonitoredProvider(OFFICIAL).check()["capability"]
        self.assertEqual(status["connectivity"], "unavailable")
        self.assertEqual(status["methods"]["quai_chainId"], "temporary")
        self.assertIn("resolved", status["reason"])
        self.assertNotIn(OFFICIAL["url"], json.dumps(status))

    def test_http_restriction_is_reachable(self):
        with patch("rpc_health.fetch_rpc", side_effect=HTTPError(OFFICIAL["url"], 403, "private", {}, None)):
            status = MonitoredProvider(OFFICIAL).check()["capability"]
        self.assertEqual(status["connectivity"], "reachable")
        self.assertEqual(status["methods"]["quai_chainId"], "restricted")
        self.assertNotIn("private", json.dumps(status))

    def test_mining_specific_restrictions_are_separate_from_connectivity(self):
        for error, status in ((-32601, "missing"), (-32602, "invalid_parameters"), (403, "restricted"),
                              (429, "rate_limited"), (503, "temporary")):
            clock = [100]

            def reply(endpoint, envelope, timeout):
                method = envelope["method"]
                if method == "quai_getMiningInfo":
                    if error < 0:
                        return {"jsonrpc": "2.0", "id": 1,
                                "error": {"code": error, "message": "withheld"}}
                    raise HTTPError(endpoint, error, "withheld", {"Retry-After": "90"}, None)
                result = "0x9" if method == "quai_chainId" else {
                    "hash": OFFICIAL["genesis_hash"], "header": {"number": "0x0"}}
                return {"jsonrpc": "2.0", "id": 1, "result": result}

            with self.subTest(status=status), patch("rpc_health.fetch_rpc", side_effect=reply) as fetch:
                provider = MonitoredProvider(OFFICIAL, monotonic=lambda: clock[0])
                report = provider.check()["capability"]
                self.assertEqual(report["methods"]["quai_getMiningInfo"], status)
                self.assertEqual(report["methods"]["quai_qiToQuai"], "unchecked")
                self.assertEqual(report["connectivity"], "reachable")
                self.assertEqual(report["status"], "unavailable")
                count = fetch.call_count
                provider.check()
                self.assertEqual(fetch.call_count, count)
                if error in (429, 503):
                    clock[0] += 89
                    self.assertFalse(provider.due_for_check())
                    clock[0] += 1
                    self.assertTrue(provider.due_for_check())

    def test_wrong_zone_or_unrelated_conversion_cannot_be_ready(self):
        for location, quote in (("0x0001", hex(60 * 10**18)), ("0x0000", "0x1234")):
            packet = snapshot(now=int(time.time()))
            packet["header"]["location"] = location

            def reply(endpoint, envelope, timeout):
                method = envelope["method"]
                if method == "quai_getBlockByNumber":
                    result = canonical_packet(packet["header"], envelope["params"][0], OFFICIAL["genesis_hash"])
                else:
                    result = {"quai_chainId": "0x9", "quai_getMiningInfo": packet["mining"],
                              "quai_qiToQuai": quote}[method]
                return {"jsonrpc": "2.0", "id": 1, "result": result}

            with self.subTest(location=location, quote=quote), patch("rpc_health.fetch_rpc", side_effect=reply):
                provider = MonitoredProvider(OFFICIAL)
                self.assertEqual(provider.check()["capability"]["status"], "unavailable")
                with self.assertRaises(ValueError):
                    provider.snapshot()

    def test_retry_after_failure_and_slow_probe_do_not_overlap(self):
        from threading import Event

        release = Event()
        started = Event()

        def slow(*_):
            started.set()
            release.wait(timeout=2)
            raise TimeoutError()

        provider = MonitoredProvider(OFFICIAL)
        with patch("rpc_health.PROBE_TIMEOUT", 0.05), patch("rpc_health.fetch_rpc", side_effect=slow) as fetch:
            try:
                report = provider.check()["capability"]
                self.assertTrue(started.is_set())
                self.assertEqual(report["status"], "unavailable")
                provider.check()
                self.assertEqual(fetch.call_count, 1)
            finally:
                release.set()
