from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml
from app.config import _QuotaClientConfig, _load_quota_clients, load_config
from app.quota_composition import _prepare_quota_clients
from app.quota_transport import Command, Principal, TransportError


class PortalClientTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.users = {'alice': object(), 'other': object()}
        self.raw = dict(enabled=False, accounts=['alice'], ledger_path=str(self.root/'quota.db'),
                        command_socket=str(self.root/'commands.sock'),
                        broker_socket=str(self.root/'broker.sock'))
        self.settings = _load_quota_clients(self.raw, users=self.users)

    def config(self, quota=None):
        raw = dict(server={}, public_address='fixture.invalid', session_secret='synthetic-tests-only',
                   users=[dict(username='alice', client_email='alice-test', password_hash='synthetic')])
        if quota is not None:
            raw['quota_worker'] = quota
        path = self.root/'config.example.yaml'
        path.write_text(yaml.safe_dump(raw), encoding='utf-8')
        return load_config(path)

    def test_default_config_stays_disabled_without_any_account_selection(self):
        config = self.config()
        self.assertFalse(config.quota_clients.enabled)
        self.assertEqual(config.quota_clients.accounts, frozenset())

    def test_explicit_staging_settings_roundtrip_without_io(self):
        config = self.config(self.raw)
        with (patch('socket.socket', side_effect=AssertionError('network startup')),
              patch('sqlite3.connect', side_effect=AssertionError('database startup'))):
            clients = _prepare_quota_clients(config.quota_clients)
        self.assertEqual(clients.accounts, frozenset({'alice'}))
        self.assertEqual(clients.commands.path, self.settings.command_socket)
        self.assertEqual(clients.access.reader.path, self.settings.ledger_path)
        self.assertEqual(clients.access.broker.expected_uid, 0)
        self.assertEqual(clients.access.broker.accounts, clients.accounts)
        self.assertFalse(self.settings.ledger_path.exists())

    def test_enabled_configuration_is_rejected_before_caller_cutover(self):
        with self.assertRaisesRegex(ValueError, '^QUOTA_CALLER_CUTOVER_NOT_ACCEPTED$'):
            self.config(dict(self.raw, enabled=True))
        with self.assertRaises(ValueError):
            _prepare_quota_clients(replace(self.settings, enabled=True))

    def test_invalid_boolean_accounts_and_unknown_fields_are_rejected(self):
        variants = [None, [], dict(self.raw, enabled='false'), dict(self.raw, enabled=0),
                    dict(self.raw, accounts='alice'), dict(self.raw, accounts=['alice', 'alice']),
                    dict(self.raw, accounts=['missing']), dict(self.raw, accounts=[1]),
                    dict(self.raw, admin_ids=[1]), dict(self.raw, enabled=False, secret='synthetic')]
        for raw in variants:
            with self.subTest(kind=type(raw).__name__), self.assertRaises(ValueError):
                _load_quota_clients(raw, users=self.users)

    def test_path_traversal_alias_and_non_absolute_paths_are_rejected(self):
        for field in ('ledger_path', 'command_socket', 'broker_socket'):
            for value in ('relative', '', str(self.root/'nested'/'..'/'file'), 'bad\npath', 1):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    _load_quota_clients(dict(self.raw, **{field: value}), users=self.users)
        with self.assertRaises(ValueError):
            _load_quota_clients(dict(self.raw, command_socket=self.raw['broker_socket']), users=self.users)

    def test_no_selection_cannot_prepare_clients(self):
        with self.assertRaises(ValueError):
            _prepare_quota_clients(_QuotaClientConfig())

    def test_submit_preserves_typed_principal_and_command_identity(self):
        clients = _prepare_quota_clients(self.settings)
        command = Command('staged', 'alice', 'extend', Principal('portal_admin', 'owner'), 30)
        with patch.object(clients.commands, 'request', return_value={'status': 'accepted'}) as request:
            self.assertEqual(clients.submit(command)['status'], 'accepted')
            request.assert_called_once_with(command.request())
        self.assertNotIn('actor_id', json.dumps(command.request()))

    def test_unselected_command_never_reaches_socket(self):
        clients = _prepare_quota_clients(self.settings)
        with patch.object(clients.commands, 'request') as request:
            with self.assertRaisesRegex(TransportError, 'ACCOUNT_FORBIDDEN'):
                clients.submit(Command('other', 'other', 'disable', Principal('portal_admin', 'owner')))
            request.assert_not_called()

    def test_lost_transport_response_is_not_retried(self):
        clients = _prepare_quota_clients(self.settings)
        with patch.object(clients.commands, 'request', side_effect=TransportError('TRANSPORT_UNAVAILABLE')) as request:
            with self.assertRaises(TransportError):
                clients.submit(Command('lost', 'alice', 'disable', Principal('portal_admin', 'owner')))
            self.assertEqual(request.call_count, 1)

    def test_missing_ledger_and_broker_never_fall_back_or_create_file(self):
        clients = _prepare_quota_clients(self.settings)
        from app.xui_db import ClientTraffic
        with patch.object(clients.access.broker, 'snapshot', side_effect=OSError('private')):
            view = clients.access.access('alice', traffic=ClientTraffic(0, 0, 0, 0, 0),
                                         requires_payment=False, now_ms=1000)
        self.assertEqual(view.status, 'unknown')
        self.assertIsNone(view.quota)
        self.assertFalse(self.settings.ledger_path.exists())


if __name__ == '__main__':
    unittest.main()
