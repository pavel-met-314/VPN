from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

import test_quota_worker as fixtures
from app.config import _QuotaClientConfig
from app.quota_composition import (
    _LegacyMutationBlocked, _prepare_guarded_admin_service, _prepare_legacy_guards,
)
from app.quota_gate import WorkerBusy
from app.xui_admin import XuiAdmin


class LegacyGuardTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WorkerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        ledger = self.fixture.fixture
        self.native = ledger.fixture
        self.gate = ledger.gate
        self.config = replace(self.native.config,
            quota_clients=_QuotaClientConfig(accounts=frozenset({'alice'}), ledger_path=ledger.path,
                command_socket=ledger.root/'commands.sock', broker_socket=ledger.root/'broker.sock'))
        self.guards = _prepare_legacy_guards(self.config, store=self.native.store, gate=self.gate)

    def test_all_managed_native_mutations_reject_before_database_open(self):
        xui = self.guards.xui
        args = dict(inbound_remark='main', client_email='alice-test', restart=False)
        calls = [lambda: xui.extend_client(**args, days=30),
                 lambda: xui.set_client_expiry(**args, expiry_ms=99999),
                 lambda: xui.expire_client_now(**args),
                 lambda: xui.clear_client_expiry(**args),
                 lambda: xui.disable_client(**args)]
        with patch.object(xui, '_connect', side_effect=AssertionError('must reject before SQLite')):
            for call in calls:
                with self.assertRaisesRegex(_LegacyMutationBlocked, '^MIGRATED_ACCOUNT_REQUIRES_WORKER$'):
                    call()
        self.native.assert_synced(self.native.initial_expiry, True)

    def test_global_restart_for_other_account_is_rejected_before_commit(self):
        with patch.object(self.guards.xui, '_connect', side_effect=AssertionError('late rejection')):
            with self.assertRaises(_LegacyMutationBlocked):
                self.guards.xui.extend_client(inbound_remark='main', client_email='other', days=30)

    def test_direct_and_background_restart_never_launch_process_or_thread(self):
        with patch('app.xui_admin.subprocess.run') as process, patch('app.xui_admin.threading.Thread') as thread:
            for call in (self.guards.xui.restart_xui, self.guards.xui.restart_xui_background):
                with self.assertRaises(_LegacyMutationBlocked):
                    call()
            process.assert_not_called()
            thread.assert_not_called()

    def test_absolute_target_cannot_escape_legacy_guard(self):
        with self.assertRaises(_LegacyMutationBlocked):
            self.guards.xui.apply_absolute_target(inbound_remark='main', client_email='other', expected={}, target={})

    def test_unmanaged_no_restart_write_runs_under_same_gate(self):
        blocked = []

        def original(**kwargs):
            def compete():
                try:
                    with self.gate.hold():
                        blocked.append(False)
                except WorkerBusy:
                    blocked.append(True)
            thread = threading.Thread(target=compete)
            thread.start()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            return 'result'

        with patch.object(XuiAdmin, '_change_client', side_effect=original):
            self.assertEqual(self.guards.xui.disable_client(inbound_remark='main',
                client_email='other', restart=False), 'result')
        self.assertEqual(blocked, [True])

    def test_managed_policy_write_is_rejected(self):
        with self.assertRaises(_LegacyMutationBlocked):
            self.guards.store.set_requires_payment('alice', True)
        self.assertFalse(self.native.store.get_requires_payment('alice'))

    def test_unmanaged_policy_write_and_metadata_reads_still_work(self):
        self.guards.store.set_requires_payment('other', True)
        self.assertTrue(self.native.store.get_requires_payment('other'))
        self.assertEqual(self.guards.store.db_path, self.native.store.db_path)
        self.assertFalse(self.guards.store.get_requires_payment('alice'))

    def test_payment_claim_release_finalize_resolve_cannot_bypass_worker(self):
        request = self.native.store.create_payment_request(username='alice', client_email='alice-test', chat_id=10)
        for method in ('claim_payment_request', 'release_payment_request',
                       'finalize_payment_request', 'resolve_payment_request'):
            with self.subTest(method=method), self.assertRaises(_LegacyMutationBlocked):
                getattr(self.guards.store, method)(request, admin_chat_id=1)
        self.assertEqual(self.native.store.get_payment_request(request).status, 'pending')

    def test_unknown_payment_and_worker_finalizer_fail_closed(self):
        with self.assertRaises(_LegacyMutationBlocked):
            self.guards.store.claim_payment_request(99999, admin_chat_id=1)
        with self.assertRaises(_LegacyMutationBlocked):
            self.guards.store.finalize_quota_policy({})

    def test_factory_requires_explicit_selection_and_shared_gate(self):
        with self.assertRaises(ValueError):
            _prepare_legacy_guards(self.native.config, store=self.native.store, gate=self.gate)
        with self.assertRaises(ValueError):
            _prepare_legacy_guards(self.config, store=self.native.store, gate=None)

    def test_busy_worker_gate_never_reaches_native_mutation(self):
        entered, release = threading.Event(), threading.Event()

        def hold():
            with self.gate.hold():
                entered.set()
                release.wait(2)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            with self.assertRaises(WorkerBusy):
                self.guards.xui.disable_client(inbound_remark='main', client_email='alice-test', restart=False)
        finally:
            release.set()
            thread.join(2)

    def test_staged_admin_factory_pairs_matching_bridge_and_guards_without_io(self):
        with patch('socket.socket', side_effect=AssertionError('network factory')):
            service = _prepare_guarded_admin_service(self.config, store=self.native.store,
                                                     xui_ro=self.native.xui, gate=self.gate)
        self.assertEqual(set(service._quota_entry.accounts), {'alice'})
        self.assertIs(service._xui_admin._gate, self.gate)
        self.assertIs(service._store._gate, self.gate)
        self.assertIs(service._quota_service, service._quota_entry.clients.access)


if __name__ == '__main__':
    unittest.main()
