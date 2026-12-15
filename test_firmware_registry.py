import unittest

from firmware_registry import assess, public_profiles


class RegistryTests(unittest.TestCase):
    def assess(self, firmware="25052801_14a19a2", **overrides):
        values = dict(adapter="avalon", manufacturer="Canaan", model="Avalon Q",
                      algorithm="sha256", firmware=firmware, identified=True)
        return assess(**{**values, **overrides})

    def test_exact_profile_precedes_family_fallback(self):
        self.assertTrue(self.assess()["write_simulated"])
        result = self.assess("25052802_unknown")
        self.assertEqual(result["firmware_family"], "Avalon stock")
        self.assertEqual(result["firmware_status"], "unsupported")
        self.assertFalse(result["write_simulated"])

    def test_unobserved_and_contradictory_claims_never_select_profile(self):
        for overrides in (dict(identified=False), dict(manufacturer="ElphaPex"),
                          dict(algorithm="scrypt"), dict(model="Unrecognized"),
                          dict(adapter="invented")):
            with self.subTest(overrides=overrides):
                result = self.assess(**overrides)
                self.assertFalse(result["write_simulated"])
                self.assertFalse(result["automatic_apply_eligible"])

    def test_readability_and_runtime_evidence_are_separate(self):
        self.assertFalse(self.assess()["configuration_readable"])
        result = self.assess(readable=True)
        self.assertTrue(result["configuration_readable"])
        self.assertFalse(result["active_pool_verifiable"])
        self.assertFalse(result["hardware_switching_qualified"])

    def test_axeos_version_needs_reviewed_schema(self):
        values = dict(adapter="axeos", manufacturer="Bitaxe-compatible", model="AxeOS board 401 (BM1366)",
                      firmware="v2.4.2", algorithm="sha256")
        self.assertTrue(assess(**values, identification_schema="legacy_v2.4.2")["write_simulated"])
        self.assertFalse(assess(**values, identification_schema="current")["write_simulated"])

    def test_documentation_only_profiles_enable_no_transport(self):
        profiles = {p["family"]: p for p in public_profiles()}
        for family in ("Braiins OS", "VNish", "LuxOS", "Bitmain stock", "WhatsMiner stock"):
            self.assertIsNone(profiles[family]["transport"])

    def test_status_requires_observed_stable_identity_and_ignores_hints(self):
        from firmware_registry import assess_observation

        row = dict(adapter="avalon", model="Avalon Q", manufacturer="Canaan", algorithm="sha256",
                   firmware="25052801_14a19a2", status="manual", identity_basis="operator_registered",
                   configuration_state="observed_live", active_pool_state="observed",
                   operator_hints={"firmware_family": "Avalon stock", "firmware_version": "25052801_14a19a2"})
        for status, basis, expected in (("manual", "operator_registered", False),
                                        ("identified", "address_only", False),
                                        ("identified", "device_identifier", True)):
            report = assess_observation({**row, "status": status, "identity_basis": basis})
            self.assertEqual(report["write_simulated"], expected)
            self.assertEqual(report["active_pool_verifiable"], expected)
            self.assertFalse(report["automatic_apply_eligible"])
