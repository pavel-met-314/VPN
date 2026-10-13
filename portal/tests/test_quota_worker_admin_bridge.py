from contextlib import closing
import json
import os
import socket
import sqlite3
import threading
import unittest
from unittest.mock import patch

import test_quota_composition as fixtures
from app.admin_service import AdminPrincipal, AdminService, AdminServiceError
from app.config import _QuotaClientConfig
from app.quota_composition import _prepare_quota_clients
from app.quota_entry import _WorkerAdminEntry


class WorkerAdminBridgeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CompositionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ledger = self.fixture.ledger
        native = self.ledger.fixture
        self.clients = _prepare_quota_clients(_QuotaClientConfig(
            accounts=frozenset({'alice'}), ledger_path=self.ledger.path,
            command_socket=self.ledger.path.parent/'command.sock',
            broker_socket=self.ledger.path.parent/'broker.sock'))
        self.transport = patch.object(self.clients.commands, 'request',
            side_effect=lambda request: self.fixture.composition.endpoint.handle(request, peer_uid=1000))
        self.request = self.transport.start()
        self.addCleanup(self.transport.stop)
        self.fence = patch.object(self.clients.access.broker, 'snapshot', return_value=dict(
            account='alice', fenced=False, reason='reconciled', lease_verified=True))
        self.fence.start()
        self.addCleanup(self.fence.stop)
        self.entry = _WorkerAdminEntry(clients=self.clients, users=native.config.users,
            admin_ids=frozenset({1}), policy_store=native.store, xui_ro=native.xui,
            clock=self.fixture.fixture.clock)
        self.service = AdminService(config=native.config, store=native.store, xui_ro=native.xui,
                                   xui_admin=native.admin, quota_entry=self.entry,
                                   quota_service=self.clients.access)
        self.principal = AdminPrincipal(1, None, 'synthetic', 1000)

    def extend(self, key='extend'):
        return self.service.extend_default_period('alice', principal=self.principal, idempotency_key=key)

    def pending(self, call=None):
        with self.assertRaises(AdminServiceError) as error:
            (call or self.extend)()
        self.assertEqual(error.exception.code, 'REQUEST_BUSY')

    def finish(self):
        for _ in range(8):
            result = self.fixture.composition.scheduler.worker.tick()
            if result.state == 'completed':
                return
        self.fail('worker did not finish')

    def test_pending_then_completed_replay_never_calls_legacy_extend(self):
        native = self.ledger.fixture
        before = native.initial_expiry
        with patch.object(native.admin, 'extend_client', side_effect=AssertionError('legacy bypass')):
            self.pending()
            self.pending()
            self.finish()
            first = self.extend()
            replay = self.extend()
        self.assertEqual(first.expiry_ms, before + 30*86400000)
        self.assertEqual(first.vpn_state, 'unknown')
        self.assertTrue(replay.replayed)
        self.assertEqual(self.request.call_count, 3)
        with native.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0], 1)

    def test_lost_submit_response_stays_processing_and_does_not_retry(self):
        endpoint = self.fixture.composition.endpoint

        def lost(request):
            endpoint.handle(request, peer_uid=1000)
            raise OSError('PRIVATE_MARKER')

        self.request.side_effect = lost
        self.pending()
        self.assertEqual(self.request.call_count, 1)
        self.request.side_effect = lambda request: endpoint.handle(request, peer_uid=1000)
        self.finish()
        self.assertEqual(self.extend().vpn_state, 'unknown')

    def test_worker_unavailable_preserves_native_and_payment_policy(self):
        self.request.side_effect = OSError('PRIVATE_MARKER')
        before = self.ledger.fixture.xui.get_client_traffic('alice-test')
        self.pending()
        self.assertEqual(self.ledger.fixture.xui.get_client_traffic('alice-test'), before)
        self.assertFalse(self.ledger.fixture.store.get_requires_payment('alice'))

    def test_payment_is_claimed_only_by_worker_and_preserves_free_policy(self):
        bot = self.ledger.fixture.store
        request_id = bot.create_payment_request(username='alice', client_email='alice-test', chat_id=10)
        call = lambda: self.service.approve_payment_request(request_id, principal=self.principal,
                                                          idempotency_key='payment')
        with patch.object(bot, 'claim_payment_request', side_effect=AssertionError('legacy claim')):
            self.pending(call)
            self.assertEqual(bot.get_payment_request(request_id).status, 'pending')
            self.finish()
            self.assertEqual(call().vpn_state, 'unknown')
        self.assertEqual(bot.get_payment_request(request_id).status, 'approved')
        self.assertFalse(bot.get_requires_payment('alice'))

    def test_lost_admin_completion_response_replays_without_new_command(self):
        self.pending()
        self.finish()
        bot = self.ledger.fixture.store
        original = bot.complete_admin_action

        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError('PRIVATE_MARKER')

        with patch.object(bot, 'complete_admin_action', side_effect=lost):
            with self.assertRaises(AdminServiceError):
                self.extend()
        calls = self.request.call_count
        self.assertTrue(self.extend().replayed)
        self.assertEqual(self.request.call_count, calls)

    def test_completed_socket_status_without_durable_journal_cannot_finish(self):
        self.request.side_effect = None
        self.request.return_value = dict(status='accepted', command_id='admin-action:1', command_state='completed')
        self.pending()
        with self.ledger.fixture.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT status FROM admin_actions').fetchone()[0], 'processing')

    def test_tampered_policy_proof_remains_pending(self):
        self.pending()
        self.finish()
        with closing(sqlite3.connect(self.ledger.path)) as conn:
            row = conn.execute('SELECT id,execution FROM commands').fetchone()
            execution = json.loads(row[1])
            execution['policy_proof']['command_id'] = 'other'
            conn.execute('UPDATE commands SET execution=? WHERE id=?', (json.dumps(execution), row[0]))
            conn.commit()
        self.pending()

    def test_different_admin_key_identity_is_conflict(self):
        self.pending()
        with self.assertRaises(AdminServiceError) as error:
            self.service.set_free('alice', principal=self.principal, idempotency_key='extend')
        self.assertEqual(error.exception.code, 'IDEMPOTENCY_CONFLICT')

    def test_known_broker_denial_is_not_reported_as_active_on_completion(self):
        self.pending()
        self.finish()
        with patch.object(self.clients.access.broker, 'snapshot', return_value=dict(
                account='alice', fenced=True, reason='lease_expiring', lease_verified=True)):
            self.assertEqual(self.extend().vpn_state, 'disabled')

    def test_staged_factory_uses_configured_accounts_and_real_admin_ids(self):
        from dataclasses import replace
        from app.quota_composition import _prepare_worker_admin_entry
        config = self.ledger.fixture.config
        config = replace(config, telegram=replace(config.telegram, admin_chat_ids=frozenset({1})),
                         quota_clients=_QuotaClientConfig(accounts=frozenset({'alice'}),
                             ledger_path=self.ledger.path,
                             command_socket=self.clients.commands.path,
                             broker_socket=self.clients.access.broker.path))
        entry = _prepare_worker_admin_entry(config, policy_store=self.ledger.fixture.store,
                                          xui_ro=self.ledger.fixture.xui)
        self.assertEqual(entry.admin_ids, frozenset({1}))
        self.assertEqual(set(entry.accounts), {'alice'})

    def test_guarded_admin_factory_routes_command_while_worker_keeps_writer(self):
        from dataclasses import replace
        from app.quota_composition import _prepare_guarded_admin_service
        config = self.ledger.fixture.config
        config = replace(config, telegram=replace(config.telegram, admin_chat_ids=frozenset({1})),
            quota_clients=_QuotaClientConfig(accounts=frozenset({'alice'}), ledger_path=self.ledger.path,
                command_socket=self.clients.commands.path, broker_socket=self.clients.access.broker.path))
        service = _prepare_guarded_admin_service(config, store=self.ledger.fixture.store,
            xui_ro=self.ledger.fixture.xui, gate=self.ledger.gate)
        service._quota_entry.clock = self.fixture.fixture.clock
        clients = service._quota_entry.clients
        with patch.object(clients.commands, 'request', side_effect=lambda request:
                self.fixture.composition.endpoint.handle(request, peer_uid=1000)), \
                patch.object(clients.access.broker, 'snapshot', return_value=dict(
                    account='alice', fenced=False, reason='reconciled', lease_verified=True)):
            call = lambda: service.extend_default_period('alice', principal=self.principal,
                                                        idempotency_key='guarded')
            self.pending(call)
            self.finish()
            self.assertEqual(call().vpn_state, 'unknown')

    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Linux command socket required')
    def test_actual_peer_checked_socket_pending_and_completion_bridge(self):
        from app.quota_transport import SocketServer
        self.transport.stop()
        composition = self.fixture.composition
        composition.endpoint.authorization.peer_uids = frozenset({os.getuid()})
        stop = threading.Event()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.clients.commands.path))
            listener.listen(8)
            server = SocketServer(listener, composition.endpoint)
            thread = threading.Thread(target=server.serve, args=(stop,))
            thread.start()
            try:
                self.pending()
                self.finish()
                self.assertEqual(self.extend().vpn_state, 'unknown')
                self.assertTrue(self.extend().replayed)
            finally:
                stop.set()
                thread.join(3)
                self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
