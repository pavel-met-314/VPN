import sqlite3
from contextlib import closing
import tempfile
import unittest
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.quota_store import QuotaStore


class QuotaStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'quota.db'
        self.store = QuotaStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def migrate(self, event='migration', **changes):
        values = dict(account='synthetic', node='vps1', period='period1',
                      generation='boot:pid:ticks1', legacy_bytes=50, limit_bytes=100,
                      counters={'uplink':10, 'downlink':90},
                      legacy_read_ms=900, raw_read_ms=1000)
        values.update(changes)
        return self.store.migrate(event, **values)

    def observe(self, event, **changes):
        values = dict(account='synthetic',node='vps1',generation='boot:pid:ticks1',
                      counters={'uplink':20,'downlink':130},observed_ms=2000)
        values.update(changes)
        return self.store.observe(event,**values)

    def test_migration_preserves_legacy_and_only_adds_delta(self):
        first=self.migrate()
        self.assertEqual(first['used_bytes'],50)
        self.assertEqual(first['quality'],'degraded')
        self.assertEqual(first['gaps'],['legacy_partial'])
        self.assertEqual(self.migrate(),first)
        result=self.observe('o1')
        self.assertEqual(result['used_bytes'],100)
        self.assertEqual(result['delta_bytes'],50)
        self.assertTrue(result['exhausted_latched'])
        self.assertTrue(result['apply_pending'])
        self.assertEqual(self.observe('o1'),result)
        self.assertEqual(self.observe('o2', observed_ms=3000)['used_bytes'],100)
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute('SELECT action,reason FROM intents').fetchall(),
                             [('disable_and_terminate','quota')])

    def test_already_exhausted_migration_never_opens_access(self):
        result=self.migrate(legacy_bytes=100)
        self.assertFalse(result['allowed'])
        self.assertTrue(result['exhausted_latched'])

    def test_conflicting_or_repeated_migration_rejected(self):
        self.migrate()
        with self.assertRaises(ValueError):self.migrate(legacy_bytes=51)
        with self.assertRaises(ValueError):self.migrate('new-migration')
        self.assertEqual(self.store.snapshot('synthetic',1000)['used_bytes'],50)

    def test_restart_store_and_generation_credits_first_counter_and_sticky_gap(self):
        self.migrate(limit_bytes=0)
        self.observe('old')
        self.store=QuotaStore(self.path)
        result=self.observe('new',generation='boot:pid:ticks2',
                            counters={'uplink':5,'downlink':15},observed_ms=3000)
        self.assertEqual(result['used_bytes'],120)
        self.assertIn('previous_generation_tail_unknown',result['gaps'])
        fresh=self.observe('fresh',generation='boot:pid:ticks2',
                           counters={'uplink':5,'downlink':20},observed_ms=4000)
        self.assertEqual(fresh['used_bytes'],125)
        self.assertIn('previous_generation_tail_unknown',fresh['gaps'])
        self.assertTrue(fresh['allowed'])

    def test_rejected_regression_retired_generation_and_failed_rpc_do_not_refresh(self):
        self.migrate(limit_bytes=0)
        result=self.observe('regress',counters={'uplink':9,'downlink':90})
        self.assertEqual(result['observation_issue'],'counter_regressed')
        self.assertEqual(result['valid_at'],1000)
        self.assertEqual(result['used_bytes'],50)
        self.observe('new',generation='g2',counters={'uplink':0,'downlink':10},observed_ms=3000)
        result=self.observe('retired',observed_ms=4000)
        self.assertEqual(result['observation_issue'],'retired_generation')
        result=self.observe('api',generation='g2',counters=None,observed_ms=5000)
        self.assertEqual(result['valid_at'],3000)
        self.assertEqual(result['attempt_at'],5000)
        self.assertEqual(result['used_bytes'],60)
        result=self.observe('unstable',generation='g2',observed_ms=6000,stable=False)
        self.assertEqual(result['valid_at'],3000)
        self.assertEqual(result['observation_issue'],'generation_unstable')

    def test_stale_is_durable_and_recovery_does_not_clear_other_reasons(self):
        self.migrate()
        self.assertTrue(self.store.snapshot('synthetic',16000)['allowed'])
        # Snapshot is read-only, but already denies on freshness loss.
        self.assertFalse(self.store.snapshot('synthetic',16001)['allowed'])
        stale=self.store.tick('tick',account='synthetic',now_ms=16001)
        self.assertEqual(stale['blocked_reasons'],['stale'])
        self.store.set_reason('manual',account='synthetic',reason='manual',blocked=True,now_ms=16002)
        recovered=self.observe('recovered',observed_ms=17000,
                               counters={'uplink':10,'downlink':90})
        self.assertIn('stale',recovered['blocked_reasons'])
        result=self.store.reconcile_stale('reconcile',account='synthetic',now_ms=17001)
        self.assertEqual(result['blocked_reasons'],['manual'])
        self.assertFalse(result['allowed'])
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM intents WHERE action LIKE 'enable%'").fetchone()[0],0)

    def test_unlimited_account_not_disabled_only_for_stale_accounting(self):
        self.migrate(limit_bytes=0)
        result=self.observe('failure',counters=None,observed_ms=50000)
        self.assertTrue(result['allowed'])
        self.assertEqual(self.store.tick('tick',account='synthetic',now_ms=60000)['blocked_reasons'],[])
        manual=self.store.set_reason('manual',account='synthetic',reason='manual',blocked=True,now_ms=60001)
        self.assertFalse(manual['allowed'])

    def test_payment_reason_removal_does_not_clear_quota_latch(self):
        self.migrate(legacy_bytes=100)
        self.store.set_reason('billing',account='synthetic',reason='billing',blocked=True,now_ms=1100)
        paid=self.store.set_reason('paid',account='synthetic',reason='billing',blocked=False,now_ms=1200)
        self.assertEqual(paid['blocked_reasons'],['quota'])
        with self.assertRaises(ValueError):
            self.store.set_reason('unlatch',account='synthetic',reason='quota',blocked=False,now_ms=1200)

    def test_crash_rollback_keeps_counter_latch_intent_and_event_atomic(self):
        self.migrate()
        def crash():raise RuntimeError('simulated crash before commit')
        with self.assertRaises(RuntimeError):self.observe('crash',fault=crash)
        before=self.store.snapshot('synthetic',2000)
        self.assertEqual(before['used_bytes'],50)
        self.assertFalse(before['exhausted_latched'])
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM intents').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM events').fetchone()[0],1)
        self.assertTrue(self.observe('crash')['exhausted_latched'])

    def test_concurrent_duplicate_delivery_only_charges_once(self):
        self.migrate()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:self.observe('same'),range(8)))
        self.assertTrue(all(r==results[0] for r in results))
        self.assertEqual(self.store.snapshot('synthetic',2000)['used_bytes'],100)

    def test_invalid_migration_and_observation_boundaries(self):
        for changes in (dict(stable=False),dict(legacy_read_ms=1001),dict(legacy_bytes=True),
                        dict(counters={'uplink':0}),dict(limit_bytes=-1)):
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.migrate(**changes)
        self.migrate()
        for changes in (dict(node='vps2'),dict(observed_ms=999),
                        dict(counters={'uplink':True,'downlink':90})):
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.observe('bad',**changes)
        with self.assertRaises(ValueError):self.store.reconcile_stale('too-old',account='synthetic',now_ms=16001)

    def test_int64_overflow_rolls_back_observation(self):
        self.migrate(legacy_bytes=2**63-2,limit_bytes=0)
        with self.assertRaises(ValueError):self.observe('overflow')
        self.assertEqual(self.store.snapshot('synthetic',2000)['used_bytes'],2**63-2)

    def test_process_exit_before_commit_recovers_sqlite_without_partial_latch(self):
        self.migrate()
        code = (
            "import os,sys; from pathlib import Path; from app.quota_store import QuotaStore; "
            "s=QuotaStore(Path(sys.argv[1])); "
            "s.observe('process-crash', account='synthetic', node='vps1', "
            "generation='boot:pid:ticks1', counters={'uplink':20,'downlink':130}, "
            "observed_ms=2000, fault=lambda:os._exit(23))"
        )
        result=subprocess.run([sys.executable,'-c',code,str(self.path)],
                              capture_output=True,timeout=10)
        self.assertEqual(result.returncode,23)
        self.store=QuotaStore(self.path)
        view=self.store.snapshot('synthetic',2000)
        self.assertEqual(view['used_bytes'],50)
        self.assertFalse(view['exhausted_latched'])
        self.assertFalse(view['apply_pending'])
        self.assertTrue(self.observe('process-crash')['exhausted_latched'])
