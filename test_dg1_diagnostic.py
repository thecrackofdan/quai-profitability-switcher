import json
import unittest
from email.message import Message
from io import BytesIO
from urllib import error
from unittest.mock import patch

from dg1 import POOLS, STATS
from dg1_diagnostic import diagnose, summarize_payload


class Response(BytesIO):
    status = 200


class DiagnosticTests(unittest.TestCase):
    def test_schema_report_redacts_all_untrusted_fields_and_values(self):
        payload = {
            "INFO": {"type": "DG-Home1", "miner_version": "DG-Home1_V1.0.0.3",
                     "dev_sn": "secret-serial"},
            "STATUS": {"STATUS": "S", "timestamp": 12345, "Msg": "secret-token"},
            "POOLS": [
                {"index": 0, "status": "Alive", "url": "secret-pool", "user": "secret-worker",
                 "password": "secret-password", "secret-dynamic-key": "secret-value"},
                {"index": 1, "status": "Disabled", "url": "", "user": ""},
                {"index": 2, "status": "secret-token"},
                {"index": 3, "status": " alive "},
            ],
        }
        report = summarize_payload(payload, POOLS)
        encoded = json.dumps(report)
        self.assertNotIn("secret-", encoded)
        self.assertEqual(report["identifiers"]["INFO.miner_version"], "DG-Home1_V1.0.0.3")
        self.assertIn("user", report["pool_rows"][0]["fields"])
        self.assertEqual(report["pool_rows"][0]["other_field_count"], 1)
        self.assertEqual(report["pool_rows"][1]["status"], "Disabled")
        self.assertTrue(report["pool_rows"][1]["empty_url"])
        self.assertEqual(report["pool_rows"][2]["status"], "[redacted]")
        self.assertEqual(report["pool_rows"][3]["status_normalized_hint"], "Alive")

    def test_http_failures_report_only_challenge_schemes(self):
        headers = Message()
        headers.add_header("WWW-Authenticate", 'Digest realm="secret", nonce="secret"')
        headers.add_header("WWW-Authenticate", 'Basic realm="secret"')
        def deny(*args):
            raise error.HTTPError("http://192.0.2.1", 401, "secret", headers, BytesIO(b"secret"))

        with patch("dg1_diagnostic.open_get", side_effect=deny) as send:
            report = diagnose([{"address": "192.0.2.1"}])[0]
        self.assertEqual(send.call_count, 2)
        self.assertEqual(list(report["endpoints"]), [POOLS, STATS])
        for result in report["endpoints"].values():
            self.assertEqual(result["http_status"], 401)
            self.assertEqual(result["authentication_challenges"], ["basic", "digest"])
        self.assertNotIn("secret", json.dumps(report))

    def test_malformed_json_keeps_http_status(self):
        with patch("dg1_diagnostic.open_get",
                   side_effect=lambda *args: Response(b'<html>secret</html>')):
            report = diagnose([{"address": "192.0.2.1"}])
        for result in report[0]["endpoints"].values():
            self.assertEqual(result["http_status"], 200)
            self.assertEqual(result["error"], "malformed_json")
        self.assertNotIn("secret", json.dumps(report))

    def test_rejects_address_before_request(self):
        with patch("dg1_diagnostic.open_get") as send, self.assertRaises(ValueError):
            diagnose([{"address": "http://192.0.2.1/path"}])
        send.assert_not_called()

    def test_optional_authentication_retries_only_matching_challenge(self):
        headers = Message()
        headers.add_header("WWW-Authenticate", 'Digest realm="secret"')
        calls = []

        def send(device, endpoint, authenticate):
            calls.append((endpoint, authenticate))
            if not authenticate:
                raise error.HTTPError("http://192.0.2.1", 401, "secret", headers, BytesIO(b"secret"))
            return Response(b'{"INFO":{"type":"DG-Home1","miner_version":"DG-Home1_V1.0.5"}}')

        device = {"address": "192.0.2.1", "auth": "digest",
                  "user_env": "DG_USER", "password_env": "DG_PASSWORD"}
        with patch("dg1_diagnostic.open_get", side_effect=send):
            report = diagnose([device])[0]
        self.assertEqual(calls, [(POOLS, False), (POOLS, True), (STATS, False), (STATS, True)])
        for result in report["endpoints"].values():
            self.assertEqual(result["initial_http_status"], 401)
            self.assertEqual(result["authentication_retry_attempted"], "digest")
            self.assertEqual(result["http_status"], 200)
            self.assertEqual(result["authentication_challenges"], ["digest"])
        self.assertNotIn("secret", json.dumps(report))

    def test_diagnostic_only_status_does_not_change_verification(self):
        from dg1 import parse_pools, sample_timestamp
        from test_dg1 import NOW, response

        with self.assertRaisesRegex(ValueError, "Unrecognized ASIC pool status"):
            parse_pools(response(status="Disabled"))
        payload = response()
        payload["INFO"]["miner_version"] = "DG-Home1_V1.0.0.3"
        with self.assertRaisesRegex(ValueError, "firmware"):
            sample_timestamp(payload, NOW, 180)
