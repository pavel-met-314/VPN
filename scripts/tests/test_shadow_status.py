import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('shadow_status',
    Path(__file__).resolve().parents[1] / '13w-shadow-status.py')
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)


class ShadowStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'summary.json'
        self.value = dict(mode='shadow', observation_issue=None, used_bytes=100,
                          limit_bytes=0, valid_at=1000, attempt_at=1000, revision=2,
                          blocked_reasons=[], quality='degraded', gaps=['legacy_partial'])

    def read(self, **changes):
        self.path.write_text(json.dumps(dict(self.value, **changes)))
        return status.sample(self.path, now_ms=1000)

    def test_healthy_sample_and_advancement(self):
        first = self.read()
        second = dict(first, revision=3, valid_at=2000, attempt_at=2000)
        self.assertEqual(status.compare(first, second)['status'], 'PASS')

    def test_unknown_stale_finite_or_malformed_are_rejected(self):
        for changes in (dict(observation_issue='api_error'), dict(valid_at=-1),
                        dict(valid_at=1001), dict(limit_bytes=1), dict(revision=True),
                        dict(blocked_reasons=['quota']), dict(gaps=['unexpected']),
                        dict(quality='observed')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.read(**changes)
        self.read()
        with self.assertRaises(ValueError):
            status.sample(self.path, now_ms=11001)

    def test_no_progress_or_decreasing_total_is_rejected(self):
        first = self.read()
        for second in (first, dict(first, revision=3),
                       dict(first, revision=3, valid_at=2000, used_bytes=99)):
            with self.subTest(second=second), self.assertRaises(ValueError):
                status.compare(first, second)
