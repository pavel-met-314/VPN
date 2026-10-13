import importlib.util
import unittest
from pathlib import Path
import os

if os.name != 'posix':
    raise unittest.SkipTest('Root guardian checks run on Linux/WSL')

spec=importlib.util.spec_from_file_location('quota_window',
    Path(__file__).resolve().parents[1]/'13e-quota-window.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


class GuardTests(unittest.TestCase):
    def test_accepts_only_disabled_synthetic_pair(self):
        request=dict(email='family-pilot-reserve',expected_pid=123,expected_ticks='456')
        module.validate_quota_restart(request,(0,0,67108864),[1,3])
        for disabled,bindings in (((1,0,67108864),[1,3]),
                                  ((0,1,67108864),[1,3]),
                                  ((0,0,67108864),[1])):
            with self.assertRaises(ValueError):
                module.validate_quota_restart(request,disabled,bindings)

    def test_refuses_arbitrary_requests(self):
        for changes in (dict(email='family-member'),dict(expected_pid=True),
                        dict(expected_ticks='../other'),dict(extra='command')):
            request=dict(email='family-pilot-reserve',expected_pid=123,expected_ticks='456')
            request.update(changes)
            with self.assertRaises(ValueError):
                module.validate_quota_restart(request,(0,0,67108864),[1,3])
