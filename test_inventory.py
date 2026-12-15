import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from inventory import classify_address, poll_inventory, read_inventory, record_inventory
from persistent import record_switch

NOW = 1_700_000_000
QUAI = "0x007f" + "ab" * 18
QI = "0x0080" + "ab" * 18


def stamp(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def worker(name="rig1", address=QUAI, algorithm="scrypt", **overrides):
    return {
        "workerName": name, "address": address, "algorithm": algorithm,
        "isConnected": True, "connectedAt": stamp(NOW - 20),
        "lastShareAt": stamp(NOW - 10), "hashrate": 4.2e9,
        "sharesValid": 2**64 - 1, "sharesStale": 1, "sharesInvalid": 2,
        **overrides,
    }


class InventoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.sqlite3"

    def record(self, payload, offset=0):
        return record_inventory(self.db, payload, now=NOW + offset)

    def read(self, offset=0):
        return read_inventory(self.db, now=NOW + offset)

    def test_go_ledger_boundary_and_address_validation(self):
        self.assertEqual(classify_address(QUAI), "QUAI")
        self.assertEqual(classify_address(QI.upper()[2:]), "QI")
        self.assertEqual(classify_address("0xab80" + "01" * 18), "QI")
        for address in (None, "", "0x1", "0x" + "00" * 20, "0x01" + "00" * 19,
                        " " + QI, QI + ".rig", QI + "00", QI[:-1] + "g"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                classify_address(address)

    def test_fields_and_actual_algorithms(self):
        self.record([worker("sha", algorithm="sha256"), worker("scrypt", QI),
                     worker("gpu", algorithm="kawpow")])
        rows = {row["algorithm"]: row for row in self.read()["workers"]}
        self.assertEqual(set(rows), {"sha256", "scrypt", "kawpow"})
        row = rows["scrypt"]
        self.assertEqual(row["stratum_authorized_address"], QI)
        self.assertEqual(row["stratum_authorized_ledger"], "QI")
        self.assertEqual(row["asic_configuration_verification"], "unverified")
        self.assertEqual(row["last_share_at"], stamp(NOW - 10))
        self.assertEqual(row["hashrate_hs"], 4.2e9)
        self.assertEqual([row[k] for k in ("shares_valid", "shares_stale", "shares_invalid")],
                         [2**64 - 1, 1, 2])
        self.assertEqual(row["connection_state"], "connected")

    def test_missing_disconnected_and_reconnect(self):
        self.record([worker()])
        self.record([], 60)
        self.assertEqual(self.read(60)["workers"][0]["connection_state"], "missing")
        self.record([worker(isConnected=False)], 120)
        self.assertEqual(self.read(120)["workers"][0]["connection_state"], "disconnected")
        self.record([worker(connectedAt=stamp(NOW + 170), lastShareAt=stamp(NOW + 175))], 180)
        row = self.read(180)["workers"][0]
        self.assertEqual(row["connection_state"], "connected")
        self.assertEqual(row["reconnects_observed"], 1)
        self.assertEqual(row["first_seen_at"], NOW)
        self.assertEqual(row["last_seen_at"], NOW + 180)

    def test_reconnect_detected_without_an_intermediate_missing_poll(self):
        self.record([worker()])
        self.record([worker(connectedAt=stamp(NOW + 50))], 60)
        self.assertEqual(self.read(60)["workers"][0]["reconnects_observed"], 1)

    def test_stale_share_no_share_and_stale_inventory(self):
        self.record([worker("old"), worker("new", lastShareAt="0001-01-01T00:00:00Z",
                                         sharesValid=0, sharesStale=0, sharesInvalid=0)])
        by_name = {row["worker_name"]: row for row in self.read()["workers"]}
        self.assertEqual(by_name["new"]["share_state"], "awaiting_first_share")
        self.assertIsNone(by_name["new"]["last_share_at"])
        self.record([worker("old"), worker("new", lastShareAt="0001-01-01T00:00:00Z",
                                         sharesValid=0, sharesStale=0, sharesInvalid=0)], 301)
        self.assertTrue(all(row["share_state"] == "stale" for row in self.read(301)["workers"]))
        self.assertEqual(self.read(601)["status"], "stale")

    def test_duplicate_normalized_identity_keeps_previous_inventory(self):
        self.record([worker()])
        result = self.record([worker(), worker(address=QUAI.upper()[2:])], 60)
        self.assertEqual(result["status"], "duplicate")
        row = self.read(60)["workers"][0]
        self.assertEqual(row["last_seen_at"], NOW)
        self.assertEqual(row["connection_state"], "connected")

    def test_reports_address_algorithm_and_name_changes_as_possible(self):
        for new, expected in (
            (worker(address=QI), "possible_payout_address_change"),
            (worker(algorithm="sha256"), "possible_algorithm_change"),
            (worker(name="renamed"), "possible_worker_name_change"),
        ):
            with self.subTest(expected=expected):
                self.db = self.db.with_suffix("." + expected)
                self.record([worker()])
                self.record([new], 60)
                rows = self.read(60)["workers"]
                self.assertEqual(len(rows), 2)
                current = next(row for row in rows if row["connection_state"] == "connected")
                self.assertIn(expected, current["identity_flags"])
                self.record([new], 120)
                current = next(row for row in self.read(120)["workers"]
                               if row["connection_state"] == "connected")
                self.assertIn(expected, current["identity_flags"])

    def test_reused_name_flags_ambiguity_without_merging_workers(self):
        self.record([worker(), worker(address=QI)])
        rows = self.read()["workers"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("ambiguous_worker_name" in row["identity_flags"] for row in rows))

    def test_malformed_payloads_are_not_empty_successful_polls(self):
        self.record([worker()])
        for i, payload in enumerate((None, {}, [None], [worker(algorithm=[])],
                [worker(algorithm="sha-256")], [worker(isConnected=1)],
                [worker(hashrate=True)], [worker(hashrate=float("inf"))],
                [worker(sharesStale=-1)], [worker(sharesValid=2**64)],
                [worker(lastShareAt="yesterday")], [worker(lastShareAt=stamp(NOW + 1000))],
                [worker(address="invalid")], [worker(), {"workerName": "partial"}]), 1):
            with self.subTest(payload=payload):
                self.assertEqual(self.record(payload, i)["status"], "malformed")
        status = self.read(30)
        self.assertEqual(status["last_success_at"], NOW)
        self.assertEqual(status["workers"][0]["last_seen_at"], NOW)

    def test_older_poll_cannot_overwrite_newer_inventory(self):
        self.record([worker()], 60)
        self.assertEqual(self.record([], 0)["status"], "out_of_order")
        self.assertEqual(self.read(60)["status"], "ok")
        self.assertEqual(self.read(60)["workers"][0]["connection_state"], "connected")

    def test_http_failure_keeps_prior_inventory_and_uses_loopback_get(self):
        self.record([worker()])
        with patch("inventory.fetch", side_effect=TimeoutError) as fetch:
            result = poll_inventory(self.db, clock=lambda: NOW + 60)
        fetch.assert_called_once_with("http://127.0.0.1:3336/api/pool/workers")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.read(60)["workers"][0]["connection_state"], "connected")

    def test_preserves_controller_data_and_cli_reads_without_writing(self):
        record_switch(self.db, "QI", now=NOW)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO observations (action, reason) VALUES ('HOLD', 'existing')")
            before = conn.execute("SELECT * FROM controller_state").fetchall()
        self.record([worker()])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM controller_state").fetchall(), before)
            self.assertEqual(conn.execute("SELECT reason FROM observations").fetchall(), [("existing",)])
        contents = self.db.read_bytes()
        result = subprocess.run([sys.executable, "-B", "-m", "inventory", "status", "--db", str(self.db)],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout)["workers"][0]["worker_name"], "rig1")
        self.assertEqual(self.db.read_bytes(), contents)

    def test_empty_cli_does_not_create_database(self):
        self.assertEqual(self.read()["status"], "uninitialized")
        self.assertFalse(self.db.exists())

    def test_shadow_once_records_inventory_even_if_rpc_fails(self):
        from shadow import main

        argv = ["shadow.py", "--once", "--db", str(self.db), "--current", "QUAI"]
        with patch.object(sys, "argv", argv), \
             patch("shadow.collect_snapshot", side_effect=TimeoutError), \
             patch("inventory.fetch", return_value=[worker()]), \
             patch("builtins.print") as output:
            self.assertEqual(main(), 0)
        event = json.loads(output.call_args.args[0])
        self.assertEqual(event["action"], "HOLD")
        self.assertTrue(event["provisional"])
        self.assertEqual(event["worker_inventory"]["status"], "ok")
        self.assertEqual(event["worker_inventory"]["stratum_connected_by_ledger"], {"QUAI": 1})
        self.assertEqual(self.read()["workers"][0]["worker_name"], "rig1")

    def test_json_duplicate_address_field_is_rejected(self):
        from collect import fetch

        with patch("collect.OPENER.open") as open_response:
            response = open_response.return_value.__enter__.return_value
            response.read.return_value = b'[{"address":"a","address":"b"}]'
            with self.assertRaisesRegex(ValueError, "Duplicate JSON"):
                fetch("http://127.0.0.1:3336/api/pool/workers")

    def test_malformed_http_json_is_distinct_from_transport_failure(self):
        self.record([worker()])
        with patch("inventory.fetch", side_effect=ValueError("untrusted payload text")):
            result = poll_inventory(self.db, clock=lambda: NOW + 60)
        self.assertEqual(result["status"], "malformed")
        self.assertNotIn("untrusted payload text", result["reason"])
        self.assertEqual(self.read(60)["last_success_at"], NOW)

    def test_inventory_update_is_atomic_if_status_write_fails(self):
        self.record([worker()])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_inventory_status BEFORE UPDATE ON worker_inventory_status
                BEGIN SELECT RAISE(ABORT, 'test failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.record([], 60)
        status = self.read(60)
        self.assertEqual(status["last_success_at"], NOW)
        self.assertEqual(status["workers"][0]["connection_state"], "connected")

    def test_distinct_workers_can_share_an_address(self):
        self.record([worker("one"), worker("two")])
        self.assertEqual([row["identity_flags"] for row in self.read()["workers"]], [[], []])

    def test_identity_change_after_short_gap_and_reversal(self):
        self.record([worker()])
        self.record([], 60)
        self.record([worker(address=QI)], 120)
        self.record([worker()], 180)
        rows = {row["stratum_authorized_ledger"]: row for row in self.read(180)["workers"]}
        for row in rows.values():
            self.assertIn("possible_payout_address_change", row["identity_flags"])
        self.assertEqual(rows["QUAI"]["connection_state"], "connected")

    def test_unrelated_historical_name_is_not_used_for_change_inference(self):
        self.record([worker()])
        self.record([], 60)
        self.record([worker(address=QI)], 3600)
        current = next(row for row in self.read(3600)["workers"]
                       if row["connection_state"] == "connected")
        self.assertEqual(current["identity_flags"], [])
