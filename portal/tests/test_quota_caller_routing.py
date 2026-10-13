from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import test_quota_composition as fixtures
from test_tg_admin import signed_header
from app import billing_cron, client_api, main, telegram_bot, tg_admin
from app.admin_service import AdminPrincipal, AdminServiceError
from app.config import _QuotaClientConfig
from app.quota_composition import _connection_quota_kwargs, _prepare_caller_routing
from app.xui_db import ClientTraffic


class CallerRoutingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CompositionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ledger = self.fixture.ledger
        self.native = self.ledger.fixture
        config = replace(self.native.config,
            telegram=replace(self.native.config.telegram, bot_token='test-token',
                             admin_chat_ids=frozenset({1})),
            quota_clients=_QuotaClientConfig(accounts=frozenset({'alice'}),
                ledger_path=self.ledger.path,
                command_socket=self.ledger.path.parent / 'command.sock',
                broker_socket=self.ledger.path.parent / 'broker.sock'))
        self.staged_config = config
        self.routing = _prepare_caller_routing(config, gate=self.ledger.gate)
        self.config = replace(config, _quota_routing=self.routing)
        self.user = self.config.users['alice']

    def test_yaml_selection_alone_does_not_activate_callers(self):
        self.assertEqual(_connection_quota_kwargs(self.staged_config), {})
        self.assertIs(_connection_quota_kwargs(self.config)['quota_service'],
                      self.routing.clients.access)

    def test_changed_scope_rejects_routing_without_legacy_fallback(self):
        changed = replace(self.config, quota_clients=replace(
            self.config.quota_clients, accounts=frozenset()))
        with self.assertRaisesRegex(ValueError, 'CALLER_ROUTING_UNAVAILABLE'):
            _connection_quota_kwargs(changed)
        users = dict(self.config.users)
        users['alice'] = replace(self.user, client_email='changed-test')
        with self.assertRaisesRegex(ValueError, 'CALLER_ROUTING_UNAVAILABLE'):
            _connection_quota_kwargs(replace(self.config, users=users))

    def test_profile_and_html_readers_do_not_generate_credentials_when_fenced(self):
        with patch.object(self.routing.clients.access.broker, 'snapshot', return_value=dict(
                account='alice', fenced=True, reason='lease_expiring', lease_verified=True)), \
                patch('app.connections.time.time', return_value=1), \
                patch('app.connections.ConnectionService.catalog') as catalog:
            for module, call in ((client_api, lambda: client_api._profile_set(self.config, self.user)),
                                 (main, lambda: main.load_connection_data(self.config, self.user))):
                with self.subTest(caller=module.__name__), \
                        patch.object(module, 'TelegramStore', return_value=self.native.store), \
                        patch.object(module, 'XuiDatabase', return_value=self.native.xui):
                    with self.assertRaises(HTTPException) as error:
                        call()
                    self.assertEqual(error.exception.status_code, 403)
            catalog.assert_not_called()

    def test_unavailable_worker_admin_stays_pending_without_legacy_write(self):
        with patch.object(telegram_bot, 'XuiDatabase', return_value=self.native.xui), \
                patch.object(telegram_bot, 'XuiAdmin', return_value=self.native.admin):
            context = telegram_bot.TelegramBotContext(self.config, self.native.store)
        with patch.object(self.routing.clients.commands, 'request', side_effect=OSError('private')), \
                patch.object(self.native.admin, 'extend_client') as legacy:
            with self.assertRaises(AdminServiceError) as error:
                context.admin_service().extend_default_period('alice',
                    principal=AdminPrincipal(1, None, 'synthetic', 1000),
                    idempotency_key='caller-unavailable')
            self.assertEqual(error.exception.code, 'REQUEST_BUSY')
            legacy.assert_not_called()

    def test_clear_fence_without_runtime_proof_keeps_profiles_unavailable(self):
        with patch.object(self.routing.clients.access.broker, 'snapshot', return_value=dict(
                account='alice', fenced=False, reason='reconciled', lease_verified=True)), \
                patch('app.connections.time.time', return_value=1), \
                patch('app.connections.ConnectionService.catalog') as catalog:
            for module, call in ((client_api, lambda: client_api._profile_set(self.config, self.user)),
                                 (main, lambda: main.load_connection_data(self.config, self.user))):
                with self.subTest(caller=module.__name__), \
                        patch.object(module, 'TelegramStore', return_value=self.native.store), \
                        patch.object(module, 'XuiDatabase', return_value=self.native.xui):
                    with self.assertRaises(HTTPException) as error:
                        call()
                    self.assertEqual(error.exception.status_code, 503)
            catalog.assert_not_called()

    def test_bot_command_completes_once_and_replays_through_worker(self):
        with patch.object(telegram_bot, 'XuiDatabase', return_value=self.native.xui), \
                patch.object(telegram_bot, 'XuiAdmin', return_value=self.native.admin):
            context = telegram_bot.TelegramBotContext(self.config, self.native.store)
        service = context.admin_service()
        service._quota_entry.clock = self.fixture.fixture.clock
        def extend():
            return service.extend_default_period('alice',
                principal=AdminPrincipal(1, None, 'synthetic', 1000),
                idempotency_key='caller-bot-completed')
        with patch.object(self.routing.clients.commands, 'request', side_effect=lambda request:
                self.fixture.composition.endpoint.handle(request, peer_uid=1000)), \
                patch.object(self.routing.clients.access.broker, 'snapshot', return_value=dict(
                    account='alice', fenced=False, reason='reconciled', lease_verified=True)), \
                patch.object(self.native.admin, 'extend_client') as legacy:
            with self.assertRaises(AdminServiceError) as error:
                extend()
            self.assertEqual(error.exception.code, 'REQUEST_BUSY')
            self.fixture.finish()
            first = extend()
            replay = extend()
            self.assertEqual(first.expiry_ms, self.native.initial_expiry + 30 * 86400000)
            self.assertTrue(replay.replayed)
            legacy.assert_not_called()
        with self.native.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0], 1)

    def test_mini_app_auth_then_worker_command_without_legacy_write(self):
        app = FastAPI()
        app.include_router(tg_admin.create_tg_admin_router(
            get_config=lambda: self.config, get_store=lambda: self.native.store,
            notify_user=Mock()))
        with TestClient(app) as client, \
                patch.object(tg_admin, 'XuiDatabase', return_value=self.native.xui), \
                patch.object(tg_admin, 'XuiAdmin', return_value=self.native.admin), \
                patch.object(self.routing.clients.commands, 'request', side_effect=lambda request:
                    self.fixture.composition.endpoint.handle(request, peer_uid=1000)) as transport, \
                patch.object(self.native.admin, 'extend_client') as legacy:
            path = '/portal/api/tg-admin/users/alice/extend'
            self.assertEqual(client.post(path).status_code, 401)
            transport.assert_not_called()
            response = client.post(path, headers={
                'X-Telegram-Init-Data': signed_header(user_id=1),
                'Idempotency-Key': 'caller-command-0001'})
            self.assertEqual(response.status_code, 409)
            self.assertIn('REQUEST_BUSY', response.text)
            self.assertEqual(transport.call_count, 1)
            legacy.assert_not_called()

    def test_html_billing_blocks_managed_account_before_any_write(self):
        with patch.object(main, 'require_admin', return_value=self.user), \
                patch.object(main, 'get_telegram_store', return_value=self.native.store), \
                patch.object(main, 'XuiAdmin', return_value=self.native.admin), \
                patch.object(self.native.admin, 'expire_client_now') as legacy, \
                patch.object(self.native.store, 'set_requires_payment') as policy:
            with self.assertRaises(HTTPException) as error:
                main.admin_billing_set(Mock(), 'alice', 'require', self.config, Mock())
            self.assertEqual(error.exception.status_code, 503)
            legacy.assert_not_called()
            policy.assert_not_called()

    def test_cron_preserves_default_but_suppresses_legacy_write_with_routing(self):
        store = Mock()
        store.get_requires_payment.return_value = True
        store.get_link_by_username.return_value = None
        reader = Mock()
        reader.get_client_traffic.return_value = ClientTraffic(0, 0, 0, 1, True)
        writer = Mock()
        with patch.object(billing_cron, 'TelegramStore', return_value=store), \
                patch.object(billing_cron, 'XuiDatabase', return_value=reader), \
                patch.object(billing_cron, 'XuiAdmin', return_value=writer), \
                patch.object(billing_cron, 'send_telegram') as send:
            self.assertEqual(billing_cron.run(self.config), 0)
            writer.disable_client.assert_not_called()
            writer.restart_xui.assert_not_called()
            self.assertEqual(billing_cron.run(self.staged_config), 0)
            writer.disable_client.assert_called_once()
            writer.restart_xui.assert_called_once()
            send.assert_not_called()


if __name__ == '__main__':
    unittest.main()
