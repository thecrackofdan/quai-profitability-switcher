import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from dg1 import POOLS, STATS, probe, verify
from inventory import record_inventory
from test_inventory import NOW, QI, QUAI, worker

POOL = "stratum+tcp://mining-host.example:3334"


def device(ip="192.0.2.10"):
    return {"address": ip, "algorithm": "scrypt", "pool": POOL}


def response(name="rig1", address=QUAI, url=POOL, status="Alive", ts=NOW):
    return {
        "STATUS": {"STATUS": "S", "timestamp": ts},
        "INFO": {"type": "DG-Home1", "miner_version": "DG-Home1_V1.0.5"},
        "POOLS": [{"index": 0, "url": url, "user": f"{address}.{name}",
                   "status": status, "password": "do-not-save"}],
        "token": "do-not-save",
        "STATS": [{"rate_unit": "MH/s", "rate_5s": 2100}],
    }


class DG1Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.sqlite3"
        record_inventory(self.db, [worker(), worker("rig2")], now=NOW)

    def run_verify(self, payloads, devices=None, now=NOW):
        def request(d, endpoint):
            value = payloads[d["address"]]
            if isinstance(value, Exception):
                raise value
            return value
        return verify(self.db, devices or [device()], clock=lambda: now, request=request)

    def test_shared_wallet_distinct_workers_verify_and_no_raw_credentials_saved(self):
        second = device("192.0.2.11")
        records = self.run_verify({"192.0.2.10": response(),
                                   second["address"]: response("rig2")}, [device(), second])
        self.assertEqual([row["result"] for row in records], ["verified", "verified"])
        self.assertEqual(records[0]["hashrate_hs"], 2.1e9)
        self.assertEqual(records[0]["pools"][0]["pool_host"], "mining-host.example")
        self.assertEqual(records[0]["pools"][0]["pool_port"], 3334)
        self.assertNotIn("do-not-save", json.dumps(records))
        self.assertNotIn(b"do-not-save", self.db.read_bytes())

    def test_duplicate_asic_claims_ambiguous(self):
        second = device("192.0.2.11")
        records = self.run_verify({"192.0.2.10": response(),
                                   second["address"]: response()}, [device(), second])
        self.assertEqual([row["result"] for row in records], ["ambiguous", "ambiguous"])

    def test_wrong_address_and_wrong_pool_mismatch(self):
        for payload in (response(address=QI), response(url="stratum+tcp://other.example:3334")):
            self.assertEqual(self.run_verify({"192.0.2.10": payload})[0]["result"], "mismatch")

    def test_disconnected_or_stale_or_missing_unavailable(self):
        for payload in (response(status="Dead"), response(name="unknown"), response(ts=NOW-181)):
            self.assertEqual(self.run_verify({"192.0.2.10": payload})[0]["result"], "unavailable")
        record_inventory(self.db, [], now=NOW+1)
        self.assertEqual(self.run_verify({"192.0.2.10": response()}, now=NOW+1)[0]["result"],
                         "unavailable")

    def test_malformed_and_credential_url_are_unavailable(self):
        for payload in ({}, response(address="bad"),
                        response(url="stratum+tcp://secret:secret@mining-host.example:3334"),
                        response(url=POOL + "?token=secret")):
            record = self.run_verify({"192.0.2.10": payload})[0]
            self.assertEqual(record["result"], "unavailable")
            self.assertNotIn("secret", json.dumps(record))

    def test_auth_failure_independent_of_other_devices(self):
        second = device("192.0.2.11")
        failure = HTTPError("http://192.0.2.10", 401, "SECRET", {}, None)
        records = self.run_verify({"192.0.2.10": failure,
                                   second["address"]: response("rig2")}, [device(), second])
        self.assertEqual([row["result"] for row in records], ["unavailable", "verified"])
        self.assertEqual(records[0]["reason"], "ASIC authentication denied")
        self.assertNotIn("SECRET", json.dumps(records))

    def test_multiple_live_pools_ambiguous(self):
        payload = response()
        payload["POOLS"].append({**payload["POOLS"][0], "index": 1})
        self.assertEqual(self.run_verify({"192.0.2.10": payload})[0]["result"], "ambiguous")

    def test_duplicate_inventory_snapshot_cannot_verify(self):
        record_inventory(self.db, [worker(), worker()], now=NOW+1)
        record = self.run_verify({"192.0.2.10": response()}, now=NOW+1)[0]
        self.assertEqual(record["result"], "ambiguous")

    def test_only_fixed_get_requests(self):
        with patch("dg1.urlopen_get", return_value=response()) as request:
            output = probe(device(), POOLS)
        self.assertEqual(output["INFO"]["type"], "DG-Home1")
        sent = request.call_args.args[1]
        self.assertEqual(sent.get_method(), "GET")
        self.assertIsNone(sent.data)
        self.assertEqual(sent.full_url, "http://192.0.2.10" + POOLS)
        with self.assertRaises(ValueError):
            probe(device(), "/arbitrary")
        self.assertNotEqual(POOLS, STATS)

    def test_additive_history(self):
        before = self.db.read_bytes()
        self.run_verify({"192.0.2.10": response()})
        self.run_verify({"192.0.2.10": response(status="Dead")})
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT result FROM dg1_observations ORDER BY id").fetchall(),
                             [("verified",), ("unavailable",)])
            self.assertEqual(conn.execute("SELECT count(*) FROM worker_inventory").fetchone(), (2,))
        self.assertNotEqual(self.db.read_bytes(), before)

    def test_unsupported_model_or_firmware_fails_closed(self):
        payload = response()
        payload["INFO"]["miner_version"] = "unknown"
        records = self.run_verify({"192.0.2.10": payload})
        self.assertEqual(records[0]["result"], "unavailable")
        self.assertIn("firmware", records[0]["reason"])

    def test_stale_inventory_and_share_do_not_verify(self):
        self.assertEqual(self.run_verify({"192.0.2.10": response(ts=NOW+181)}, now=NOW+181)[0]["result"],
                         "unavailable")
        record_inventory(self.db, [worker()], now=NOW+400)
        row = self.run_verify({"192.0.2.10": response(ts=NOW+400)}, now=NOW+400)[0]
        self.assertEqual(row["result"], "unavailable")
        self.assertIn("recent", row["reason"])

    def test_optional_stats_failure_preserves_pool_comparison(self):
        def request(_, endpoint):
            if endpoint == STATS:
                raise TimeoutError
            return response()
        row = verify(self.db, [device()], clock=lambda: NOW, request=request)[0]
        self.assertEqual(row["result"], "verified")
        self.assertIsNone(row["hashrate_hs"])

    def test_config_credentials_must_be_environment_references(self):
        with patch("dg1.urlopen_get") as network:
            for supplied in ({**device(), "password": "private"},
                             {**device(), "auth": "basic"}):
                with self.assertRaises(ValueError):
                    probe(supplied, POOLS)
        network.assert_not_called()

    def test_basic_credentials_sent_only_after_matching_challenge(self):
        from email.message import Message
        from io import BytesIO
        from urllib.request import HTTPHandler
        from urllib.response import addinfourl

        headers_seen = []

        def fake_open(_, req):
            headers_seen.append(req.get_header("Authorization"))
            headers = Message()
            challenged = len(headers_seen) == 1
            if challenged:
                headers["WWW-Authenticate"] = 'Basic realm="miner"'
            data = b"{}" if challenged else json.dumps(response()).encode()
            result = addinfourl(BytesIO(data), headers, req.full_url, 401 if challenged else 200)
            result.msg = "Unauthorized" if challenged else "OK"
            return result

        config = {**device(), "auth": "basic", "user_env": "DGTEST_USER", "password_env": "DGTEST_PASS"}
        with patch.dict("os.environ", {"DGTEST_USER": "operator", "DGTEST_PASS": "synthetic-secret"}), \
             patch.object(HTTPHandler, "http_open", fake_open):
            self.assertEqual(probe(config, POOLS)["INFO"]["type"], "DG-Home1")
        self.assertIsNone(headers_seen[0])
        self.assertTrue(headers_seen[1].startswith("Basic "))

    def test_malformed_pool_urls_are_rejected_before_normalization(self):
        from dg1 import pool_target

        for url in ("\x00" + POOL, "stratum+tcp://[v1.example]:3334"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                pool_target(url)
        self.assertEqual(pool_target("stratum+tcp://[2001:db8::1]:3334"),
                         ("stratum+tcp", "2001:db8::1", 3334))

    def test_malformed_digest_challenge_is_sanitized(self):
        config = {**device(), "auth": "digest", "user_env": "DGTEST_USER", "password_env": "DGTEST_PASS"}
        with patch.dict("os.environ", {"DGTEST_USER": "operator", "DGTEST_PASS": "synthetic-secret"}), \
             patch("dg1.urlopen_get", side_effect=IndexError("secret")):
            with self.assertRaisesRegex(ValueError, "^Malformed ASIC HTTP authentication challenge$"):
                probe(config, POOLS)
