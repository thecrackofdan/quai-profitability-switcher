import unittest

from multi_simulation import simulation


class MultiSimulationTests(unittest.TestCase):
    def test_all_algorithms_switch_in_both_directions_and_retain_isolation(self):
        report = simulation()
        self.assertEqual([row["status"] for row in report["rounds"][0]["devices"]], ["complete"] * 4)
        self.assertEqual([row["status"] for row in report["rounds"][1]["devices"]], ["complete"] * 4)
        self.assertEqual({row["algorithm"] for row in report["rounds"][0]["devices"]},
                         {"sha256", "scrypt", "kawpow"})
        for round_ in report["rounds"]:
            for row in round_["devices"]:
                self.assertEqual(row["target"], row["final_payout"])
                self.assertTrue(row["preserved_configuration"])
                self.assertTrue(row["peer_configuration_unchanged"])
                self.assertGreater(row["target_accepted_after"], row["target_accepted_before"])
                self.assertEqual(row["journal_observed_payout"], row["final_payout"])
                self.assertEqual(row["cooldown_check"], "cooldown")
                self.assertEqual(row["accepted_share"], "verified")
        self.assertEqual([row["status"] for row in report["unsupported"]], ["unsupported"] * 3)

    def test_gpu_no_share_rolls_back_while_other_miners_continue(self):
        report = simulation(fault="no_share")
        gpu = next(row for row in report["rounds"][0]["devices"] if row["algorithm"] == "kawpow")
        self.assertEqual((gpu["status"], gpu["final_payout"]), ("rolled_back", "QUAI"))
        self.assertEqual(gpu["accepted_share"], "not verified")
        self.assertTrue(all(row["status"] == "complete" for row in report["rounds"][0]["devices"] if row != gpu))

    def test_stale_job_blocks_and_restart_never_replays_writes(self):
        report = simulation(fault="stale_job")
        gpu = next(row for row in report["rounds"][0]["devices"] if row["algorithm"] == "kawpow")
        self.assertEqual(gpu["status"], "needs_review")
        self.assertTrue(gpu["blocked"])
        recovered = simulation(fault="interrupt")
        gpu = next(row for row in recovered["rounds"][0]["devices"] if row["algorithm"] == "kawpow")
        self.assertEqual(gpu["status"], "complete")
        self.assertEqual(gpu["restart_recovery"], "complete")
        self.assertFalse(gpu["replayed_write"])


    def test_simulation_never_opens_network_or_child_processes(self):
        from unittest.mock import patch

        with (patch("socket.socket", side_effect=AssertionError("network access")),
              patch("subprocess.Popen", side_effect=AssertionError("child process")),
              patch("os.kill", side_effect=AssertionError("process signal"))):
            report = simulation()
        self.assertTrue(all(row["status"] == "complete" for round_ in report["rounds"] for row in round_["devices"]))

    def test_gpu_command_rewrite_preserves_arguments_and_rejects_ambiguous_config(self):
        from offline_miner import GPU_BINARY, GPUConfiguration
        from switching import Contradiction

        old = "0x0010" + "ab" * 18 + ".WorkerCase"
        new = "0x0090" + "cd" * 18 + ".WorkerCase"
        argv = (GPU_BINARY, "mine", "--pool", "stratum+ssl://Example.test:3335",
                "--pass", "--user", "--user", old, "--devices=0,2", "--temp-limit", "77", "--no-tui")
        config = GPUConfiguration(argv)
        self.assertEqual(config.authorization(new).argv, (*argv[:7], new, *argv[8:]))
        for invalid in (argv + ("--user", old), argv + ("--config", "input.toml"),
                        argv + ("--hook-command", "unapproved"), argv + ("--device", "3")):
            with self.subTest(command=invalid), self.assertRaises(Contradiction):
                GPUConfiguration(invalid).inspected()

    def test_owned_process_mismatch_blocks_before_staging(self):
        from dataclasses import replace
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from multi_simulation import Clock, Context
        from offline_miner import GPU_FIRMWARE

        with TemporaryDirectory() as directory:
            clock = Clock()
            miner = Context(Path(directory) / "switch.sqlite3", "gpu", "kawpow", GPU_FIRMWARE, 2, clock)
            miner.miner.process = replace(miner.miner.process, owner="external")
            result = miner.transition("QI", [miner])
            self.assertEqual(result["status"], "conflicting_evidence")
            self.assertEqual(miner.miner.events, [])
