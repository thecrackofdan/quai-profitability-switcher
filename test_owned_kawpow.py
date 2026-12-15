import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from owned_kawpow import LaunchSpec, PrivateLaunchState, ProcessProof, launch_digest, reconcile, stage_draft


class OwnedKawpowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.spec = LaunchSpec("GPU-00000000-1111-2222-3333-444444444444", 2, "a" * 64,
                               "stratum+ssl://pool.test:3335", "Case-Rig",
                               "0x0010" + "ab" * 18, "0x0090" + "cd" * 18, "private-pass")

    def test_validated_launch_commits_only_the_authorization_diff(self):
        base = self.spec.render("QUAI")
        changed = self.spec.render("QI")
        self.assertEqual(changed, base.replace(self.spec.quai, self.spec.qi))
        self.assertIn('devices = [2]', base)
        self.assertIn('stratum+ssl://pool.test:3335', base)
        self.assertNotIn(self.spec.pool_password, repr(self.spec))
        with self.assertRaises(ValueError):
            replace(self.spec, qi=self.spec.quai).render("QI")

    def test_atomic_private_state_and_read_only_restart_reconciliation(self):
        store = PrivateLaunchState(self.root)
        expected = ProcessProof("boot-one", 501, 12345, "a" * 64, self.spec.gpu_uuid, 2,
                                "/system.slice/quai-owned-kawpow.service", launch_digest(("after",)))
        store.save("started", ("before",), ("after",), expected)
        record = PrivateLaunchState(self.root).read()
        self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(reconcile(record, expected), "verify_stratum")
        self.assertEqual(reconcile(record, replace(expected, boot="boot-two")), "needs_review")
        self.assertEqual(reconcile(record, replace(expected, started=12346)), "needs_review")
        self.assertEqual(reconcile(record, None), "needs_review")
        self.assertEqual(reconcile({**record, "stage": "stopped"}, expected), "needs_review")


    def test_draft_is_mode_0600_and_cannot_activate_the_template(self):
        from owned_kawpow import BINARY, VERSION

        draft = stage_draft(self.root, self.spec, "QI")
        self.assertEqual(draft.stat().st_mode & 0o777, 0o600)
        self.assertEqual(draft.read_text(), self.spec.render("QI"))
        self.assertNotIn("private-pass", repr(self.spec))
        self.spec.verify_inventory(version=VERSION, digest="a" * 64, gpu_uuid=self.spec.gpu_uuid, gpu_index=2)
        with self.assertRaises(ValueError):
            self.spec.verify_inventory(version=VERSION, digest="b" * 64, gpu_uuid=self.spec.gpu_uuid, gpu_index=2)
        unit = (Path(__file__).parent / "deployment" / "quai-owned-kawpow.service").read_text()
        self.assertIn("ExecCondition=/usr/bin/false", unit)
        self.assertIn(f"ExecStart={BINARY} mine --config ", unit)
        self.assertNotIn(draft.name, unit)
        self.assertIn("Restart=no", unit)
        self.assertNotIn("[Install]", unit)


    def test_activation_failure_and_uncertain_rollbacks_do_not_affect_peers(self):
        from multi_simulation import simulation

        for fault, activation, recovery in (
            ("activation_failure", "failed before start", None),
            ("interrupted_write", "not attempted", "needs_review"),
            ("uncertain_rollback", "simulated", None),
            ("host_restart", "simulated", "needs_review"),
        ):
            with self.subTest(fault=fault):
                report = simulation(fault)
                for stage in report["rounds"]:
                    peers = [row for row in stage["devices"] if row["algorithm"] != "kawpow"]
                    self.assertTrue(all(row["status"] == "complete" and row["peer_configuration_unchanged"]
                                        for row in peers))
                gpu = report["rounds"][0]["devices"][2]
                self.assertEqual(gpu["status"], "needs_review")
                self.assertEqual(gpu["activation"], activation)
                self.assertEqual(gpu["restart_recovery"], recovery)
                self.assertFalse(gpu["replayed_write"])
                self.assertEqual(report["rounds"][1]["devices"][2]["write"], "not attempted")
