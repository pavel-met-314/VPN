"""Meaningful controls for fence causes, dual-clock ages and stale proof rejection."""
import copy
import json
from pathlib import Path
import runpy
import tempfile
import unittest


LAB = runpy.run_path(str(Path(__file__).resolve().parents[1] / "13bd-early-fence-diagnosis-lab.py"))


class ClockDiagnosisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = {item["name"]: item for item in LAB["controlled_scenarios"]()}

    def test_all_controls_have_expected_causes_and_membership(self):
        self.assertEqual(len(self.results), 13)
        for name, result in self.results.items():
            with self.subTest(name=name):
                self.assertTrue(all(result["checks"].values()), result)
                self.assertFalse(result["runtime_accepted"])

    def test_guard_boundary_preserves_nine_seconds(self):
        self.assertEqual(self.results["before_guard"]["status"], "fresh")
        for name in ("at_guard", "after_guard"):
            self.assertEqual(self.results[name]["reason"], "lease_expiring")
            self.assertEqual(self.results[name]["admission_code"], "FENCE_GUARD_PENDING")
        self.assertAlmostEqual(self.results["before_guard"]["guard_start"], 9.0)

    def test_wall_forward_explains_early_mono_not_early_wall(self):
        result = self.results["wall_forward_at_mono_5536"]
        self.assertEqual(result["mono_age_ms"], 5536)
        self.assertEqual(result["wall_age_ms"], 9000)
        self.assertAlmostEqual(result["guard_start"], 5.536)
        self.assertEqual(result["reason"], "lease_expiring")

    def test_clock_rollback_is_distinct_defensive_reason(self):
        for name in ("wall_backward", "mono_rollback"):
            self.assertEqual(self.results[name]["reason"], "clock_rollback")

    def test_small_wall_rollback_fences_still_fresh_observation(self):
        result = self.results["wall_backward_720ms_between_cycles"]
        self.assertEqual(result["wall_age_ms"], 1609)
        self.assertEqual(result["mono_age_ms"], 2428)
        self.assertEqual(result["reason"], "clock_rollback")
        self.assertEqual(result["expiry"], 15)
        self.assertTrue(result["checks"]["expected_membership"])

    def test_wall_rollback_does_not_extend_original_monotonic_lease(self):
        self.assertEqual(self.results["wall_backward_after_guard"]["reason"], "lease_expiring")
        self.assertEqual(self.results["monotonic_expired_wall_young"]["reason"], "stale")
        for item in self.results.values():
            self.assertTrue(item["checks"]["no_lease_extension"])

    def test_missing_lease_generation_and_period_have_distinct_cause(self):
        self.assertEqual(self.results["missing_lease"]["reason"], "observation_unverified")
        for name in ("generation_change", "period_change"):
            self.assertEqual(self.results[name]["reason"], "generation_or_period_changed")
            self.assertEqual(self.results[name]["mono_age_ms"], 5536)

    def test_unlimited_is_not_removed_on_clock_fault(self):
        result = self.results["unlimited_wall_backward"]
        self.assertEqual(result["status"], "unlimited")
        self.assertTrue(result["checks"]["expected_membership"])

    def test_measurement_wall_rollback_cannot_hide_late_monotonic_age(self):
        origin = dict(wall_ms=100000, mono_before_ns=0, mono_after_ns=1000)
        moment = dict(wall_ms=105536, mono_before_ns=16000000000, mono_after_ns=16000001000)
        result = LAB["ages"](origin, moment)
        self.assertEqual(result["wall_age_ms"], 5536)
        self.assertGreater(result["mono_age_lower_ms"], 15000)

    def test_measurement_preserves_sampling_uncertainty(self):
        origin = dict(wall_ms=100000, mono_before_ns=1000000, mono_after_ns=2000000)
        moment = dict(wall_ms=109000, mono_before_ns=9001000000, mono_after_ns=9002000000)
        result = LAB["ages"](origin, moment)
        self.assertEqual(result["mono_age_lower_ms"], 8999)
        self.assertEqual(result["mono_age_upper_ms"], 9001)


class ProofBindingTests(unittest.TestCase):
    def setUp(self):
        self.identity = dict(session_hash="session", boot_hash="boot", event_hash="event",
                             revision=1, valid_at=100000, period_hash="period", generation_hash="generation")
        self.proof = dict(kind="cycle_complete", status="fenced", identity=dict(self.identity),
                          cycle=3, mono_before_ns=9200, disable_started_ns=9100,
                          full_disable_proof=True, roles={"primary": "absent", "reserve": "absent"})

    def matches(self, proof):
        return LAB["matching_proof"](proof, self.identity, 1000, 2)

    def test_full_matching_cycle_accepted(self):
        self.assertTrue(self.matches(self.proof))

    def test_old_session_event_revision_valid_at_or_generation_rejected(self):
        for field in self.identity:
            with self.subTest(field=field):
                proof = copy.deepcopy(self.proof)
                proof["identity"][field] = "wrong"
                self.assertFalse(self.matches(proof))

    def test_cold_start_marker_without_observation_rejected(self):
        proof = copy.deepcopy(self.proof)
        proof["identity"].pop("event_hash")
        self.assertFalse(self.matches(proof))
        self.assertFalse(LAB["matching_proof"](proof, proof["identity"], 1000, 2))

    def test_failed_or_incomplete_proof_rejected(self):
        mutations = (dict(status="unavailable"), dict(full_disable_proof=False),
                     dict(roles={"primary": "absent"}),
                     dict(roles={"primary": "absent", "reserve": "present"}),
                     dict(disable_started_ns=None), dict(kind="disable_return"))
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.assertFalse(self.matches(dict(self.proof, **mutation)))

    def test_old_cycle_or_pre_presence_removal_rejected(self):
        for mutation in (dict(cycle=2), dict(cycle=True), dict(mono_before_ns=1000),
                         dict(disable_started_ns=999)):
            self.assertFalse(self.matches(dict(self.proof, **mutation)))

    def test_concurrent_partial_json_line_is_never_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_bytes((json.dumps(self.proof) + "\n" + '{"kind":').encode())
            self.assertEqual(LAB["read_events"](path), [self.proof])

    def test_diagnostic_output_cap_is_enforced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_bytes(b" " * (2 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(RuntimeError, "DIAGNOSTIC_CAP"):
                LAB["read_events"](path)


if __name__ == "__main__":
    unittest.main()
