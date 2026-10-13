import importlib.util
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    'quota_decision', Path(__file__).resolve().parents[1] / '13k-quota-decision.py')
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


class QuotaDecisionTests(unittest.TestCase):
    def decision(self, **changes):
        values = dict(used_bytes=90, limit_bytes=100,
                      observation_age_ms=1000, max_age_ms=10000)
        values.update(changes)
        return module.decide(**values)

    def test_exact_boundary_blocks_both_and_requires_session_termination(self):
        for used in (100, 101):
            result = self.decision(used_bytes=used)
            self.assertEqual(result.status, 'EXHAUSTED')
            self.assertEqual(result.affected_connections, ('primary', 'reserve'))
            self.assertTrue(result.block_new_connections)
            self.assertTrue(result.terminate_existing_required)

    def test_latch_survives_restart_stale_evidence_and_unlimited_change(self):
        result = self.decision(used_bytes=0, limit_bytes=0,
                               observation_age_ms=20000, generation_stable=False,
                               issues=('api_error',), exhaustion_latched=True)
        self.assertEqual(result.status, 'EXHAUSTED')

    def test_bad_evidence_is_not_a_zero_or_permission(self):
        for changes in (dict(issues=('api_error',)),
                        dict(issues=('previous_generation_tail_unknown',)),
                        dict(generation_stable=False)):
            with self.subTest(changes=changes):
                result = self.decision(**changes)
                self.assertEqual(result.status, 'UNKNOWN')
                self.assertNotEqual(result.status, 'BELOW_LIMIT')

    def test_stale_observation_blocks_new_without_global_restart(self):
        result = self.decision(observation_age_ms=15001, max_age_ms=15000)
        self.assertEqual(result.status, 'ACCOUNTING_STALE')
        self.assertTrue(result.block_new_connections)
        self.assertFalse(result.terminate_existing_required)
        self.assertEqual(result.affected_connections, ('primary', 'reserve'))

    def test_known_exhaustion_is_not_hidden_by_bad_evidence(self):
        self.assertEqual(self.decision(used_bytes=100, issues=('api_error',)).status,
                         'EXHAUSTED')

    def test_disable_expiry_and_unlimited(self):
        for change in (dict(enabled=False), dict(expired=True)):
            result = self.decision(**change)
            self.assertEqual(result.status, 'BLOCKED')
            self.assertEqual(result.affected_connections, ('primary', 'reserve'))
        self.assertEqual(self.decision(limit_bytes=0).reason, 'unlimited')
        self.assertEqual(self.decision(observation_age_ms=10000).status, 'BELOW_LIMIT')

    def test_invalid_values_rejected(self):
        for changes in (dict(used_bytes=-1), dict(used_bytes=True),
                        dict(max_age_ms=0), dict(enabled=1), dict(issues=['api_error'])):
            with self.assertRaises(ValueError):
                self.decision(**changes)


if __name__ == '__main__':
    unittest.main()
