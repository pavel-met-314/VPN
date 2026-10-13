from dataclasses import replace
import unittest
from unittest.mock import Mock

import test_quota_service as fixtures
from app.quota_reader import QuotaSnapshotReader
from app.quota_service import _BrokerAccessService


class BrokerAccessTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.QuotaServiceTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.broker = Mock()
        self.fence = dict(account='alice', fenced=False, reason='reconciled', lease_verified=True)
        self.broker.snapshot.side_effect = lambda *args, **kwargs: dict(self.fence)
        self.mono = 0
        self.service = _BrokerAccessService(QuotaSnapshotReader(self.store.path), self.broker,
                                           monotonic=lambda: self.mono)

    def access(self, **kwargs):
        args = dict(traffic=self.fixture.traffic, requires_payment=False, now_ms=1000)
        args.update(kwargs)
        return self.service.access('alice', **args)

    def test_reconciled_lease_never_implies_runtime_allowed(self):
        view = self.access()
        self.assertEqual(view.status, 'unknown')
        self.assertEqual(view.reasons, ('runtime_access_unverified',))
        self.assertEqual(view.quota.used_bytes, 10)
        self.broker.snapshot.assert_called_once_with('alice', deadline=4)

    def test_guard_denial_is_visible_before_ledger_stale(self):
        self.fence.update(fenced=True, reason='lease_expiring')
        view = self.access(now_ms=10000)
        self.assertEqual(view.status, 'denied')
        self.assertEqual(view.reasons, ('broker_fenced',))
        self.assertEqual(self.store.snapshot('alice', 10000)['blocked_reasons'], [])

    def test_ledger_denial_survives_broker_and_native_failure(self):
        self.store.set_reason('manual', account='alice', reason='manual', blocked=True, now_ms=1000)
        self.broker.snapshot.side_effect = OSError('private-credentials')
        view = self.access(traffic=None)
        self.assertEqual(view.status, 'denied')
        self.assertEqual(view.reasons, ('manual',))

    def test_broker_denial_survives_missing_ledger(self):
        self.service.reader = QuotaSnapshotReader(self.store.path.parent / 'missing.db')
        self.fence.update(fenced=True)
        view = self.access(traffic=None)
        self.assertEqual(view.status, 'denied')
        self.assertEqual(view.reasons, ('broker_fenced',))
        self.assertIsNone(view.quota)
        self.assertFalse(self.service.reader.path.exists())

    def test_native_denial_survives_accounting_and_broker_failure(self):
        self.service.reader = Mock()
        self.service.reader.snapshot.side_effect = OSError('private')
        self.broker.snapshot.side_effect = OSError('private')
        view = self.access(traffic=replace(self.fixture.traffic, enable=False))
        self.assertEqual(view.status, 'denied')
        self.assertEqual(view.reasons, ('disabled',))

    def test_pending_inbox_appears_without_accounting_poll(self):
        from app.quota_gate import WorkerGate
        from app.quota_transport import Command, Inbox, Principal
        gate = WorkerGate(self.store.path.parent / 'lock')
        inbox = Inbox(self.store.path, gate=gate, clock=lambda: 1000)
        inbox.submit(Command('pending', 'alice', 'extend', Principal('portal_admin', 'owner'), 30))
        view = self.access()
        self.assertEqual(view.status, 'unknown')
        self.assertTrue(view.quota.apply_pending)
        self.assertIn('apply_pending', view.reasons)

    def test_missing_lease_and_broker_failure_fail_closed(self):
        self.fence.update(lease_verified=False)
        self.assertIn('lease_unverified', self.access().reasons)
        self.broker.snapshot.side_effect = OSError('private')
        self.assertIn('enforcement_unavailable', self.access().reasons)

    def test_unlimited_does_not_require_finite_lease(self):
        self.fixture.migrate('free', limit=0)
        self.fence.update(account='free', lease_verified=False, reason='unlimited')
        view = self.service.access('free', traffic=self.fixture.traffic,
                                   requires_payment=False, now_ms=90000)
        self.assertEqual(view.reasons, ('runtime_access_unverified',))

    def test_malformed_broker_reply_never_authorizes_or_leaks_reason(self):
        for reply in ({}, dict(self.fence, account='other'),
                      dict(self.fence, fenced=1), dict(self.fence, lease_verified=1),
                      dict(self.fence, secret='private')):
            with self.subTest(keys=list(reply)):
                self.broker.snapshot.side_effect = None
                self.broker.snapshot.return_value = reply
                view = self.access()
                self.assertEqual(view.status, 'unknown')
                self.assertIn('enforcement_unavailable', view.reasons)
        self.broker.snapshot.return_value = dict(self.fence, fenced=True, reason='private')
        self.assertEqual(self.access().reasons, ('broker_fenced',))

    def test_shared_budget_overrun_does_not_restart_timeout_or_call_broker(self):
        reader = self.service.reader

        def slow(account, now):
            self.mono = 4
            return reader.snapshot(account, now)

        self.service.reader = Mock(snapshot=slow)
        self.assertIn('enforcement_unavailable', self.access().reasons)
        self.broker.snapshot.assert_not_called()

    def test_reads_have_no_ledger_or_broker_mutations(self):
        before = self.store.snapshot('alice', 1000)
        self.access()
        self.assertEqual(self.store.snapshot('alice', 1000), before)
        self.broker.publish_observation.assert_not_called()
        self.broker.reconcile_fence.assert_not_called()
        self.broker.reserve.assert_not_called()

    def test_expiry_and_billing_remain_known_denials(self):
        self.assertEqual(self.access(requires_payment=True).reasons, ('billing',))
        self.assertEqual(self.access(traffic=replace(self.fixture.traffic, expiry_time=1000)).reasons,
                         ('expiry',))


if __name__ == '__main__':
    unittest.main()
