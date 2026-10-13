from pathlib import Path
import unittest
from unittest.mock import Mock

import test_connections as fixtures
from app.quota_shadow_worker import bootstrap
from app.quota_store import QuotaStore
from app.quota_gate import WorkerGate


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ConnectionsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        root=Path(self.fixture.directory.name)
        self.store=QuotaStore(root/'shadow.db',gate=WorkerGate(root/'shadow.lock'))
        self.generation=Mock(return_value='g')
        self.stats=Mock(return_value=dict(uplink=10,downlink=20))

    def run_bootstrap(self):
        with self.store.gate.hold():
            bootstrap(store=self.store,account='user02',email='alice-test',node='current-vps',
                xui=self.fixture.xui,generation=self.generation,stats=self.stats,
                clock=lambda:1000,monotonic=lambda:0)

    def test_baseline_preserves_native_without_adding_raw_overlap(self):
        before=self.fixture.path.read_bytes()
        self.run_bootstrap()
        view=self.store.snapshot('user02',1000)
        self.assertEqual(view['used_bytes'],100)
        self.assertIn('legacy_partial',view['gaps'])
        self.assertEqual(before,self.fixture.path.read_bytes())
        view=self.store.observe('next',account='user02',node='current-vps',generation='g',
                               counters=dict(uplink=20,downlink=30),observed_ms=1000)
        self.assertEqual(view['used_bytes'],120)

    def test_restart_does_not_reset_or_repeat_baseline(self):
        self.run_bootstrap()
        self.stats.side_effect=AssertionError('baseline must not be reread')
        self.run_bootstrap()
        self.assertEqual(self.store.snapshot('user02',1000)['used_bytes'],100)

    def test_generation_change_or_rpc_error_does_not_migrate(self):
        self.generation.side_effect=['g','changed']
        with self.assertRaises(ValueError):
            self.run_bootstrap()
        with self.assertRaises(LookupError):
            self.store.snapshot('user02',1000)
        self.generation.side_effect=None
        self.stats.side_effect=RuntimeError('unavailable')
        with self.assertRaises(RuntimeError):
            self.run_bootstrap()
        with self.assertRaises(LookupError):
            self.store.snapshot('user02',1000)
