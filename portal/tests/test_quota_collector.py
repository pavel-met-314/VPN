import json
from pathlib import Path
import unittest
from unittest.mock import Mock

import test_quota_executor as fixtures
from app.quota_collector import QuotaCollector, StatsReader
from app.quota_runtime_adapters import XrayReadApi, RuntimeReadError


class StatsTests(unittest.TestCase):
    def setUp(self):
        self.runner = Mock()
        self.api = XrayReadApi(binary=Path('/xray').absolute(),server='127.0.0.1:10085',
                               runner=self.runner,monotonic=lambda:0)
        self.reader = StatsReader(self.api)

    def test_two_counters_zero_and_no_reset(self):
        self.runner.return_value=json.dumps(dict(stat=[
            dict(name='user>>>synthetic>>>traffic>>>uplink'),
            dict(name='user>>>synthetic>>>traffic>>>downlink',value='42')]))
        self.assertEqual(self.reader('synthetic',deadline=4),dict(uplink=0,downlink=42))
        self.assertIn('-reset=false',self.runner.call_args.args[0])

    def test_partial_duplicate_wrong_user_and_negative_rejected(self):
        valid=[dict(name='user>>>synthetic>>>traffic>>>uplink',value='1'),
               dict(name='user>>>synthetic>>>traffic>>>downlink',value=2)]
        for records in ([], valid[:1], valid+valid[:1],
                        [dict(name='user>>>other>>>traffic>>>uplink',value=1),valid[1]],
                        [dict(name=valid[0]['name'],value=-1),valid[1]]):
            self.runner.return_value=json.dumps(dict(stat=records))
            with self.assertRaises(RuntimeReadError):
                self.reader('synthetic',deadline=4)


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.QuotaExecutorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.generation=Mock(return_value='g')
        self.stats=Mock(return_value=dict(uplink=10,downlink=20))
        self.now=2000
        self.collector=QuotaCollector(store=self.fixture.store,gate=self.fixture.gate,
            accounts=dict(alice='alice-test'),node='one',generation_reader=self.generation,
            stats_reader=self.stats,clock=lambda:self.now,monotonic=lambda:0)

    def test_both_roles_share_one_counter_and_repeat_not_double_counted(self):
        self.assertEqual(self.collector.poll('one')['alice']['used_bytes'],40)
        self.assertEqual(self.collector.poll('two')['alice']['used_bytes'],40)
        self.assertEqual(self.stats.call_count,2)

    def test_rpc_failure_does_not_refresh_valid_at_and_stale_latches(self):
        self.stats.side_effect=RuntimeError('secret')
        self.now=16001
        view=self.collector.poll('failure')['alice']
        self.assertEqual(view['valid_at'],1000)
        self.assertIn('stale',view['blocked_reasons'])

    def test_generation_change_rejects_then_new_generation_keeps_gap(self):
        self.generation.side_effect=['g','new']
        view=self.collector.poll('unstable')['alice']
        self.assertEqual(view['used_bytes'],10)
        self.generation.side_effect=None
        self.generation.return_value='new'
        view=self.collector.poll('new')['alice']
        self.assertEqual(view['used_bytes'],40)
        self.assertIn('previous_generation_tail_unknown',view['gaps'])

    def test_quota_latch_and_disable_intent_persist(self):
        self.stats.return_value=dict(uplink=100,downlink=0)
        view=self.collector.poll('exhaust')['alice']
        self.assertTrue(view['exhausted_latched'])
        self.assertTrue(view['intent_pending'])
        self.assertFalse(view['allowed'])
