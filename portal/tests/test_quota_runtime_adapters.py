import json
from pathlib import Path
import unittest
from unittest.mock import Mock

import test_connections as fixtures
from app.quota_runtime_adapters import RuntimeReadError, RuntimePolicyReader, XrayReadApi
from app.quota_runtime import RuntimeVerifier
import test_quota_policy as policy_fixtures


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.runner = Mock(return_value='{"inbounds":[{"tag":"main"}]}')
        self.api = XrayReadApi(binary=Path('/xray').absolute(), server='127.0.0.1:10085',
                               runner=self.runner, monotonic=lambda: self.now)

    def test_observed_tags_and_typed_account(self):
        self.assertEqual(self.api.tags(deadline=4), ['main'])
        self.runner.return_value = json.dumps(dict(users=[dict(email='synthetic',
            account={'_TypedMessage_': 'xray.proxy.vless.Account', 'id': 'uuid'})]))
        self.assertEqual(self.api.users('main', deadline=4)[0]['account'], dict(id='uuid', type='vless'))
        argv = self.runner.call_args.args[0]
        self.assertEqual(argv[1:3], ['api', 'inbounduser'])
        self.assertFalse(any('email' in a for a in argv))

    def test_empty_unknown_duplicate_and_malformed_responses(self):
        for raw in ('{}', '{"users":null}', '{"users":[],"users":[]}', 'NaN',
                    '{"users":[],"secret":"value"}'):
            self.runner.return_value = raw
            with self.assertRaises(RuntimeReadError):
                self.api.users('main', deadline=4)
        self.runner.return_value = '{"users":[]}'
        self.assertEqual(self.api.users('main', deadline=4), [])
        self.runner.return_value = '{"inbounds":[{"tag":"main"},{"tag":"main"}]}'
        with self.assertRaises(RuntimeReadError):
            self.api.tags(deadline=4)

    def test_unsupported_type_and_secret_exception(self):
        self.runner.return_value = json.dumps(dict(users=[dict(email='synthetic',
            account={'_TypedMessage_':'xray.proxy.vmess.Account', 'id':'uuid'})]))
        with self.assertRaises(RuntimeReadError):
            self.api.users('main', deadline=4)
        self.runner.side_effect = RuntimeError('secret-token')
        with self.assertRaises(RuntimeReadError) as error:
            self.api.tags(deadline=4)
        self.assertNotIn('secret-token', str(error.exception))

    def test_deadline_no_rpc_and_late_response(self):
        self.now = 5
        with self.assertRaises(RuntimeReadError):
            self.api.tags(deadline=4)
        self.runner.assert_not_called()
        self.now = 0
        def slow(*args, **kwargs):
            self.now = 5
            return '{"inbounds":[]}'
        self.runner.side_effect = slow
        with self.assertRaises(RuntimeReadError):
            self.api.tags(deadline=4)

    def test_only_numeric_loopback(self):
        for server in ('0.0.0.0:10085', 'example.com:10085', '127.0.0.1:0'):
            with self.assertRaises(RuntimeReadError):
                XrayReadApi(binary=Path('/xray').absolute(), server=server)


class MappingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ConnectionsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.roles = dict(primary=(1,'main','explicit-main'), reserve=(2,'backup','explicit-backup'))
        self.reader = RuntimePolicyReader(xui=self.fixture.admin,
            accounts=dict(alice='alice-test'), roles=self.roles)
        self.prepared = dict(account='alice', email='alice-test')

    def test_both_mapped_in_one_snapshot_and_verifier(self):
        snapshot = self.reader(self.prepared, {})
        self.assertEqual({r.role for r in snapshot['roles']}, {'primary','reserve'})
        self.assertEqual({r.tag for r in snapshot['roles']}, {'explicit-main','explicit-backup'})
        runner = Mock(side_effect=lambda argv, **kwargs: json.dumps(
            dict(inbounds=[dict(tag='explicit-main'),dict(tag='explicit-backup')]) if argv[2]=='lsi'
            else dict(users=[dict(email='alice-test',account={
                '_TypedMessage_':'xray.proxy.vless.Account','id':'fixture-uuid'})])))
        api = XrayReadApi(binary=Path('/xray').absolute(),server='127.0.0.1:10085',runner=runner)
        verifier = RuntimeVerifier(generation_reader=lambda:'boot:pid:ticks:exe',
            policy_reader=self.reader,api=api,expected_roles=('primary','reserve'),clock=lambda:1000)
        self.assertTrue(verifier(self.prepared, dict(applied=snapshot))['verified'])

    def test_account_extra_binding_and_remote_fail(self):
        with self.assertRaises(RuntimeReadError):
            self.reader(dict(account='other',email='alice-test'), {})
        reader = RuntimePolicyReader(xui=self.fixture.admin,accounts=dict(alice='alice-test'),
                                     roles=dict(primary=self.roles['primary']))
        with self.assertRaises(RuntimeReadError):
            reader(self.prepared, {})
        with self.fixture.connect() as connection:
            connection.execute('UPDATE inbounds SET node_id=5 WHERE id=2')
        with self.assertRaises(RuntimeReadError):
            self.reader(self.prepared, {})

    def test_wrong_remark_and_duplicate_tag_fail(self):
        with self.assertRaises(RuntimeReadError):
            RuntimePolicyReader(xui=self.fixture.admin, accounts={},
                roles=dict(primary=(1,'main','same'),reserve=(2,'backup','same')))
        reader = RuntimePolicyReader(xui=self.fixture.admin,accounts=dict(alice='alice-test'),
            roles=dict(primary=self.roles['primary'], reserve=(2,'wrong','explicit-backup')))
        with self.assertRaises(RuntimeReadError):
            reader(self.prepared, {})

    def test_executor_and_real_financial_receipt_with_adapters(self):
        fixture = policy_fixtures.QuotaPolicyTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.prepare()
        reader = RuntimePolicyReader(xui=fixture.fixture.fixture.admin,
            accounts=dict(alice='alice-test'),roles=self.roles)
        runner = Mock(side_effect=lambda argv, **kwargs: json.dumps(
            dict(inbounds=[dict(tag='explicit-main'),dict(tag='explicit-backup')]) if argv[2]=='lsi'
            else dict(users=[dict(email='alice-test',account={
                '_TypedMessage_':'xray.proxy.vless.Account','id':'fixture-uuid'})])))
        api = XrayReadApi(binary=Path('/xray').absolute(),server='127.0.0.1:10085',runner=runner)
        fixture.fixture.executor.runtime = RuntimeVerifier(
            generation_reader=lambda:'boot:pid:ticks:exe',policy_reader=reader,
            api=api,expected_roles=('primary','reserve'),clock=lambda:1000)
        self.assertEqual(fixture.fixture.run_command()['state'], 'confirmed')
        self.assertEqual(fixture.receipts(),1)
