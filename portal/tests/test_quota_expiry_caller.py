from contextlib import closing
from dataclasses import replace
import sqlite3
import threading
import unittest
from unittest.mock import patch

import test_quota_composition as fixtures
from test_quota_intents import SyntheticBroker
from app import billing_cron
from app.config import _QuotaClientConfig
from app.quota_composition import _prepare_caller_routing, _expiry_caller_entry
from app.quota_transport import Command, Principal


class ExpiryCallerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CompositionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ledger = self.fixture.ledger
        self.native = self.ledger.fixture
        self.native.store.set_requires_payment('alice', True)
        self.expiry(900)
        config = replace(self.native.config,
            telegram=replace(self.native.config.telegram, bot_token='test-token'),
            quota_clients=_QuotaClientConfig(accounts=frozenset({'alice'}),
                ledger_path=self.ledger.path,
                command_socket=self.ledger.path.parent / 'command.sock',
                broker_socket=self.ledger.path.parent / 'broker.sock'))
        self.routing = _prepare_caller_routing(config, gate=self.ledger.gate)
        self.config = replace(config, _quota_routing=self.routing)
        self.entry = _expiry_caller_entry(self.config, self.native.store, self.native.xui)
        self.entry.clock = self.fixture.fixture.clock
        self.transport = patch.object(self.routing.clients.commands, 'request',
            side_effect=lambda request: self.fixture.composition.endpoint.handle(request, peer_uid=1000))
        self.request = self.transport.start()
        self.addCleanup(self.transport.stop)

    def expiry(self, value):
        self.native.admin.set_client_expiry(inbound_remark='main', client_email='alice-test',
                                            expiry_ms=value, restart=False)

    def command(self):
        request = self.request.call_args.args[0]
        return Command.from_dict({key: value for key, value in request.items()
                                  if key not in ('schema_version', 'operation')})

    def test_default_has_no_entry_and_selected_entry_has_only_system_power(self):
        self.assertIsNone(_expiry_caller_entry(replace(self.config, _quota_routing=None),
                                             self.native.store, self.native.xui))
        self.assertEqual(self.entry.reconcile('alice'), 'accepted')
        command = self.command()
        self.assertEqual(command.principal, Principal('system', 'billing_cron'))
        self.assertEqual(command.action, 'expiry_reconcile')
        self.assertEqual(command.days, 0)
        self.assertIsNone(command.payment_request_id)

    def test_replays_survive_observation_and_lost_response(self):
        endpoint = self.fixture.composition.endpoint
        def lost(request):
            endpoint.handle(request, peer_uid=1000)
            raise OSError('private')
        self.request.side_effect = lost
        self.assertEqual(self.entry.reconcile('alice'), 'unavailable')
        first = self.command()
        self.ledger.store.tick('new-observation-revision', account='alice', now_ms=1000)
        self.request.side_effect = lambda request: endpoint.handle(request, peer_uid=1000)
        self.assertEqual(self.entry.reconcile('alice'), 'accepted')
        self.assertEqual(self.command(), first)
        self.assertEqual(len(self.fixture.composition.scheduler.worker.inbox.pending()), 1)

    def test_policy_receipt_changes_identity_even_with_same_timestamp(self):
        self.entry.reconcile('alice')
        first = self.command()
        # A worker financial receipt distinguishes successive identical policy values.
        with self.native.store._connect() as conn:
            conn.execute('INSERT INTO quota_policy_receipts VALUES(?,?,?,?,?)',
                ('synthetic-policy-revision', None, '{"account":"alice"}', '{}', 'synthetic'))
            conn.commit()
        self.assertEqual(self.entry.reconcile('alice'), 'unavailable')  # account still busy
        self.assertNotEqual(self.command().command_id, first.command_id)

    def test_new_expiry_changes_identity_and_busy_does_not_write(self):
        self.entry.reconcile('alice')
        first = self.command()
        self.expiry(800)
        self.assertEqual(self.entry.reconcile('alice'), 'unavailable')
        self.assertNotEqual(self.command().command_id, first.command_id)
        self.native.assert_synced(800, True)

    def test_free_future_or_unlimited_are_not_due(self):
        for expiry, paid in ((2000, True), (0, True), (900, False)):
            self.expiry(expiry)
            self.native.store.set_requires_payment('alice', paid)
            self.assertEqual(self.entry.reconcile('alice'), 'not_due')
        self.request.assert_not_called()

    def test_missing_policy_or_ledger_does_not_create_or_submit(self):
        self.entry.policy_path = self.ledger.path.parent / 'missing-policy.db'
        self.assertEqual(self.entry.reconcile('alice'), 'unavailable')
        self.assertFalse(self.entry.policy_path.exists())
        self.entry.policy_path = self.native.store.db_path
        self.routing.clients.access.reader.path = self.ledger.path.parent / 'missing-ledger.db'
        self.assertEqual(self.entry.reconcile('alice'), 'unavailable')
        self.assertFalse(self.routing.clients.access.reader.path.exists())
        self.request.assert_not_called()

    def test_invalid_or_wrong_id_response_never_reports_acceptance(self):
        for response in ({}, {'schema_version': 1, 'status': 'accepted',
            'command_id': 'other', 'command_state': 'completed', 'result': {'replayed': True}}):
            self.request.return_value = response
            self.request.side_effect = None
            self.assertEqual(self.entry.reconcile('alice'), 'unavailable')
        self.native.assert_synced(900, True)

    def test_unselected_account_rejected_before_any_io(self):
        with self.assertRaisesRegex(ValueError, 'ACCOUNT_FORBIDDEN'):
            self.entry.reconcile('other')
        self.request.assert_not_called()

    def test_worker_rechecks_renewed_expiry_instead_of_applying_old_hint(self):
        self.assertEqual(self.entry.reconcile('alice'), 'accepted')
        command = self.command()
        self.expiry(2000)
        self.assertEqual(self.fixture.finish().state, 'completed')
        self.native.assert_synced(2000, True)
        self.assertNotIn('expiry', self.ledger.store.snapshot('alice', 1000)['blocked_reasons'])
        with closing(sqlite3.connect(self.ledger.path)) as conn:
            self.assertIsNone(conn.execute('SELECT 1 FROM commands WHERE id=?',
                                          (command.command_id,)).fetchone())

    def test_expired_command_requires_safety_runtime_completion_without_finance(self):
        self.entry.reconcile('alice')
        command = self.command()
        safety = self.fixture.composition.scheduler.safety
        safety.broker = SyntheticBroker(safety)
        worker = self.fixture.composition.scheduler.worker
        for _ in range(12):
            safety.step()
            result = worker.tick()
            if result.state == 'completed':
                break
        self.assertEqual(result.state, 'completed')
        self.native.assert_synced(900, False)
        self.assertEqual(worker.inbox.get(command.command_id).state, 'completed')
        with self.native.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0], 0)
        self.assertEqual(self.entry.reconcile('alice'), 'accepted')
        self.assertEqual(self.command(), command)

    def test_cron_dispatches_even_without_telegram_link_and_never_legacy_writes(self):
        with patch.object(billing_cron, 'TelegramStore', return_value=self.native.store), \
                patch.object(billing_cron, 'XuiDatabase', return_value=self.native.xui), \
                patch.object(billing_cron, 'XuiAdmin', return_value=self.native.admin), \
                patch.object(billing_cron, '_expiry_caller_entry', return_value=self.entry), \
                patch.object(self.native.admin, 'disable_client') as disable, \
                patch.object(self.native.admin, 'restart_xui') as restart, \
                patch.object(billing_cron, 'send_telegram') as send:
            self.assertEqual(billing_cron.run(self.config), 0)
            self.assertEqual(self.request.call_count, 1)
            disable.assert_not_called()
            restart.assert_not_called()
            send.assert_not_called()

    def test_cron_without_bot_token_still_dispatches_selected_system_command(self):
        config = replace(self.config, telegram=replace(self.config.telegram, bot_token=None))
        with patch.object(billing_cron, 'TelegramStore', return_value=self.native.store), \
                patch.object(billing_cron, 'XuiDatabase', return_value=self.native.xui), \
                patch.object(billing_cron, 'XuiAdmin', return_value=self.native.admin), \
                patch.object(billing_cron, '_expiry_caller_entry', return_value=self.entry), \
                patch.object(billing_cron, 'send_telegram') as send:
            self.assertEqual(billing_cron.run(config), 0)
            self.assertEqual(self.request.call_count, 1)
            send.assert_not_called()

    def test_socket_io_does_not_hold_shared_gate(self):
        acquired = []
        def acquire():
            with self.ledger.gate.hold():
                acquired.append(True)
        def request(payload):
            thread = threading.Thread(target=acquire)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(acquired, [True])
            return self.fixture.composition.endpoint.handle(payload, peer_uid=1000)
        self.request.side_effect = request
        self.assertEqual(self.entry.reconcile('alice'), 'accepted')


if __name__ == '__main__':
    unittest.main()
