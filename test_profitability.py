import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from persistent import evaluate, record_switch
from profitability import MarketPrices, assess_profitability, qi_block_reward_qits, reward_difficulty

NOW = 2_000_000_000
HEAD = "0x" + "12" * 32
PARENT = "0x" + "34" * 32


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


def snapshot(now=NOW, height=10_000_000, head=HEAD, parent=PARENT, *, quai=6 * 10**18, qi=100):
    return {"timestamp": stamp(now), "head_timestamp": now,
            "block_height": height, "header": {"number": hex(height), "hash": head,
                "parentHash": parent, "timestamp": hex(now), "difficulty": "0x200",
                "primeTerminusNumber": hex(2_444_574)},
            "mining": {"blockNumber": hex(height), "blockHash": head,
                       "workshareReward": hex(quai), "qiWorkshareReward": hex(qi),
                       "baseBlockReward": hex(quai * 9 - 20), "avgTxFees": "0xa",
                       "estimatedBlockReward": hex(quai * 9), "shaDifficulty": "0x100",
                       "scryptDifficulty": "0x120", "kawpowDifficulty": "0x140"}}


def prices(now=NOW, quai="0.05", qi="6", quote="USD"):
    return MarketPrices(quai, qi, quote, now, "operator")


class ProfitabilityTests(unittest.TestCase):
    def test_same_slots_and_distinct_share_difficulties(self):
        for algorithm, diff in (("sha256", 256), ("scrypt", 288), ("kawpow", 320)):
            report = assess_profitability(snapshot(), prices(), NOW, algorithm=algorithm)
            self.assertEqual(report["selected_workshare_difficulty"], diff)
            self.assertEqual(Decimal(report["quai_reward"]), 6)
            self.assertEqual(Decimal(report["qi_reward"]), Decimal("0.1"))
            self.assertEqual(Decimal(report["quai_value"]), Decimal("0.3"))
            self.assertEqual(Decimal(report["qi_value"]), Decimal("0.6"))
            self.assertEqual(Decimal(report["break_even_qi_quai"]), 60)
            self.assertEqual(report["preferred_asset"], "QI")
            self.assertEqual(report["zone_header_difficulty"], 512)

    def test_tie_and_quai_preference(self):
        self.assertIsNone(assess_profitability(snapshot(), prices(qi="3"), NOW)["preferred_asset"])
        self.assertEqual(assess_profitability(snapshot(), prices(qi="2"), NOW)["preferred_asset"], "QUAI")

    def test_invalid_or_stale_prices_and_network_fail_closed(self):
        for market in (prices(qi="0"), prices(qi="NaN"), prices(NOW-1801), prices(NOW+1),
                       prices(quote=""), prices(quote="USD/EUR")):
            with self.subTest(market=market), self.assertRaises(ValueError):
                assess_profitability(snapshot(), market, NOW)
        for broken in (snapshot(now=NOW-181), snapshot(qi=0)):
            with self.assertRaises(ValueError):
                assess_profitability(broken, prices(), NOW)
        broken = snapshot()
        broken["header"]["hash"] = PARENT
        with self.assertRaisesRegex(ValueError, "head"):
            assess_profitability(broken, prices(), NOW)

    def test_qi_difficulty_and_share_count_arithmetic(self):
        self.assertEqual(reward_difficulty(167000 * 10**12, 1 << 32, 0),
                         10**12 * 9 // 8)
        a = qi_block_reward_qits(8_000_000_000 * 16, 2_444_574)
        b = qi_block_reward_qits(8_000_000_000 * 32, 2_444_574)
        self.assertIn(b - 2*a, (0, 1))
        self.assertGreater(a, 0)

    def test_per_device_contexts_cooldown_and_reorg(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "prefs.sqlite3"
            policy = {"min_polls": 1, "sustain_seconds": 0}
            record_switch(db, "QUAI", now=NOW-1, device="one")
            for device, result in (("one", "HOLD"), ("two", "RECOMMEND")):
                out = evaluate(db, snapshot(), None, None, "QUAI", now=NOW,
                               policy=policy, market=prices(), device=device, algorithm="sha256")
                self.assertEqual(out[0], result)
            replacement = snapshot(NOW+60, head=PARENT, parent=HEAD)
            out = evaluate(db, replacement, None, None, "QUAI", now=NOW+60,
                           policy=policy, market=prices(), device="two", algorithm="sha256")
            self.assertEqual(out[0], "HOLD")
            self.assertIn("reorganization", out[1])

    def test_go_consensus_vectors_and_v2_qi_cross_check(self):
        # Generated from the local consensus functions with zone height 10M,
        # prime terminus 2444574, SHA count 2^32, scrypt count zero, fee EMA
        # 101 its, exchange rate 221077819000000000, and zone difficulty 8e15.
        vectors = (
            (167000000000000000, 1125000000000, 421571213948742254, 88, 46841245994304717, 9),
            (334000000000000000, 2250000000000, 642649032948742254, 176, 71405448105415828, 19),
            (668000000000000000, 4500000000000, 863726851948742254, 353, 95969650216526939, 39),
        )
        for sha, effective, quai_base, qi_base, quai_slot, qi_slot in vectors:
            with self.subTest(effective=effective):
                packet = snapshot(quai=quai_slot, qi=qi_slot)
                packet["header"].update(difficulty=hex(8*10**15),
                                        shaDiffAndCount={"difficulty": hex(sha), "count": hex(1 << 32)},
                                        scryptDiffAndCount={"difficulty": "0x1", "count": "0x0"})
                packet["mining"].update(shaDifficulty=hex(sha), scryptDifficulty="0x1",
                                        avgTxFees="0x65", baseBlockReward=hex(quai_base),
                                        estimatedBlockReward=hex(quai_base+202))
                report = assess_profitability(packet, prices(), NOW)
                self.assertEqual(report["effective_reward_difficulty"], effective)
                self.assertEqual(qi_block_reward_qits(effective, 10_000_000), qi_base)
                self.assertEqual(report["quai_base_slot_its"], quai_slot)
                self.assertEqual(report["qi_base_slot_qits"], qi_slot)
                packet["mining"]["qiWorkshareReward"] = hex(qi_slot+1)
                with self.assertRaisesRegex(ValueError, "consensus cross-check"):
                    assess_profitability(packet, prices(), NOW)
        self.assertEqual(vectors[1][2]-vectors[0][2], vectors[2][2]-vectors[1][2])

    def test_pre_fork_and_inconsistent_fees_hold(self):
        packet = snapshot()
        packet["header"]["primeTerminusNumber"] = hex(2_236_999)
        with self.assertRaisesRegex(ValueError, "before the conversion-lock fork"):
            assess_profitability(packet, prices(), NOW)
        packet = snapshot()
        packet["mining"]["avgTxFees"] = "0xb"
        with self.assertRaisesRegex(ValueError, "fee pool"):
            assess_profitability(packet, prices(), NOW)

    def test_skipped_height_needs_a_proof_and_rollback_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "prefs.sqlite3"
            def poll(packet, now):
                return evaluate(db, packet, None, None, "QUAI", now=now,
                                market=prices(), algorithm="kawpow", device="gpu")
            self.assertEqual(poll(snapshot(), NOW)[4], 1)
            second = snapshot(NOW+60, height=10_000_002, head=PARENT)
            self.assertIn("canonical proof", poll(second, NOW+60)[1])
            third = snapshot(NOW+120, height=10_000_003, head="0x"+"56"*32)
            third["chain_anchor"] = {"height": 10_000_000, "hash": HEAD}
            self.assertEqual(poll(third, NOW+120)[4], 1)
            fourth = snapshot(NOW+180, height=10_000_005, head="0x"+"78"*32)
            fourth["chain_anchor"] = {"height": 10_000_003, "hash": PARENT}
            self.assertIn("reorganization", poll(fourth, NOW+180)[1])
            fifth = snapshot(NOW+240, height=10_000_006, head="0x"+"90"*32,
                             parent=fourth["header"]["hash"])
            self.assertEqual(poll(fifth, NOW+240)[4], 1)

    def test_protocol_default_sustain_threshold_and_streak_after_process_restart(self):
        import json
        import subprocess
        import sys
        import sqlite3
        from contextlib import closing

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "prefs.sqlite3"
            for i in range(16):
                now = NOW + i * 60
                packet = snapshot(now, height=10_000_000+i, head="0x"+f"{i+2:064x}",
                                  parent="0x"+f"{i+1:064x}")
                if i < 15:
                    result = evaluate(db, packet, None, None, "QUAI", now=now,
                                      market=prices(qi="3.225"), device="rig", algorithm="scrypt")
                    self.assertEqual(result[0], "HOLD")
                else:
                    cmd = """
import json, sys
from persistent import evaluate
from profitability import MarketPrices
details = {}
packet = json.loads(sys.argv[2])
evaluate(sys.argv[1], packet, None, None, "QUAI", now=packet["head_timestamp"],
         market=MarketPrices("0.05", "3.225", "USD", 2000000000, "operator"),
         device="rig", algorithm="scrypt", details=details)
print(json.dumps(details))
"""
                    raw = subprocess.check_output([sys.executable, "-B", "-c", cmd, str(db),
                                                   json.dumps(packet)], text=True)
                    result = json.loads(raw)
                    self.assertEqual(result["action"], "RECOMMEND")
                    self.assertEqual(result["recommended_asset"], "QI")
                    self.assertEqual(Decimal(result["advantage_pct"]), Decimal("7.5"))
            recent = snapshot(NOW+960, height=10_000_016, head="0x"+f"{18:064x}",
                              parent="0x"+f"{17:064x}")
            result = evaluate(db, recent, None, None, "QUAI", now=NOW+960,
                              market=prices(qi="3.22499"), device="rig", algorithm="scrypt")
            self.assertEqual(result[0], "HOLD")
            self.assertIn("below threshold", result[1].lower())
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM profitability_observations WHERE device='rig'").fetchone()[0], 17)
                self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 0)

    def test_canonical_collection_proof_is_bracketed_by_head_checks(self):
        from unittest.mock import patch
        from collect import collect_network

        packet = snapshot()
        anchor = {"woHeader": {"number": hex(9_999_995), "hash": PARENT}}
        head_header = {"woHeader": packet["header"]}
        with patch("collect.rpc", side_effect=[packet["mining"], head_header, anchor, head_header]) as rpc:
            recorded = collect_network(anchor_height=9_999_995)
        self.assertEqual(recorded["chain_anchor"], {"height": 9_999_995, "hash": PARENT})
        self.assertEqual(rpc.call_args.args[-1], [hex(10_000_000)])
        replacement = {"woHeader": {**packet["header"], "hash": PARENT}}
        with patch("collect.rpc", side_effect=[packet["mining"], head_header, anchor, replacement]):
            with self.assertRaisesRegex(ValueError, "head changed"):
                collect_network(anchor_height=9_999_995)

    def test_stale_price_hold_reports_network_and_price_age(self):
        with tempfile.TemporaryDirectory() as tmp:
            details = {}
            verdict = evaluate(Path(tmp)/"state.sqlite3", snapshot(), None, None, "QI",
                               now=NOW, market=prices(NOW-1801), details=details)
        self.assertEqual(verdict[0], "HOLD")
        self.assertEqual(details["prices"]["age_seconds"], 1801)
        self.assertEqual(details["prices"]["quote_currency"], "USD")
        self.assertEqual(details["height"], 10_000_000)
        self.assertIsNone(details["recommended_asset"])

    def test_failed_sqlite_commit_cannot_publish_recommendation(self):
        import sqlite3
        from contextlib import contextmanager
        from unittest.mock import patch
        from persistent import transaction
        from shadow import poll

        @contextmanager
        def fail_on_exit(path):
            with transaction(path) as connection:
                yield connection
                raise sqlite3.OperationalError("simulated commit failure")

        with tempfile.TemporaryDirectory() as tmp:
            packet = snapshot()
            packet["pool"] = {"workersConnected": 1}
            with patch("persistent.transaction", fail_on_exit), \
                 patch("shadow.collect_snapshot", return_value=packet):
                event = poll(Path(tmp)/"db.sqlite3", None, None, "QUAI",
                             {"min_polls": 1, "sustain_seconds": 0}, 180, None,
                             market=prices(), clock=lambda: NOW)
        self.assertEqual(event["action"], "HOLD")
        self.assertIsNone(event["recommended_asset"])
        self.assertFalse(event["persisted"])
