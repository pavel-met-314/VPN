import unittest
from unittest.mock import patch

import test_quota_policy as fixtures
from app.quota_entry import QuotaEntry


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.QuotaPolicyTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        q=self.fixture.fixture
        self.entry=QuotaEntry(commands=q.commands,store=q.store,telegram=self.fixture.store,
            xui=q.fixture.admin,gate=q.gate,accounts=dict(alice=('alice-test','main')),
            admin_ids={1},runtime_verifier=q.runtime,expected_roles=('primary','reserve'),
            clock=lambda:1000)

    def submit(self, command='entry', **kwargs):
        return self.entry.submit(command,account='alice',actor_id=1,**kwargs)

    def test_unauthorized_actor_cannot_prepare_or_claim(self):
        with self.assertRaises(PermissionError):
            self.entry.submit('bad',account='alice',actor_id=2,action='extend',days=30)
        with self.assertRaises(LookupError):
            self.fixture.fixture.commands.get('bad')

    def test_extend_retry_keeps_same_expiry_and_financial_receipt(self):
        first=self.submit(action='extend',days=30)
        self.assertEqual(first['state'],'confirmed')
        self.assertEqual(first,self.submit(action='extend',days=30))
        self.assertEqual(self.fixture.receipts(),1)
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY_CONFLICT'):
            self.submit(action='extend',days=20)

    def test_payment_claim_before_runtime_and_unknown_keeps_busy(self):
        request=self.fixture.store.create_payment_request(username='alice',client_email='alice-test',chat_id=10)
        self.fixture.fixture.runtime.side_effect=lambda p,e: {'verified':False}
        result=self.submit(action='approve_payment',days=30,payment_request_id=request)
        self.assertEqual(result['state'],'awaiting_runtime')
        self.assertEqual(self.fixture.store.get_payment_request(request).status,'processing')
        self.fixture.fixture.runtime.side_effect=self.fixture.fixture.proof
        self.assertEqual(self.submit(action='approve_payment',days=30,payment_request_id=request)['state'],'confirmed')
        self.assertEqual(self.fixture.store.get_payment_request(request).status,'approved')
        self.assertEqual(self.fixture.receipts(),1)

    def test_wrong_account_or_owner_not_reclaimed(self):
        request=self.fixture.request(owner=2)
        with self.assertRaises(ValueError):
            self.submit(action='approve_payment',days=30,payment_request_id=request)
        self.assertEqual(self.fixture.store.get_payment_request(request).admin_chat_id,2)

    def test_failed_prepare_releases_only_own_new_claim(self):
        request=self.fixture.store.create_payment_request(username='alice',client_email='alice-test',chat_id=10)
        with patch.object(self.fixture.fixture.commands,'prepare',side_effect=ValueError('synthetic')):
            with self.assertRaises(ValueError):
                self.submit(action='approve_payment',days=30,payment_request_id=request)
        self.assertEqual(self.fixture.store.get_payment_request(request).status,'pending')

    def test_lost_prepare_response_preserves_claim_and_retry(self):
        request=self.fixture.store.create_payment_request(username='alice',client_email='alice-test',chat_id=10)
        original=self.fixture.fixture.commands.prepare
        def lost(*args,**kwargs):
            original(*args,**kwargs)
            raise RuntimeError('lost response')
        with patch.object(self.fixture.fixture.commands,'prepare',side_effect=lost):
            with self.assertRaises(RuntimeError):
                self.submit(action='approve_payment',days=30,payment_request_id=request)
        self.assertEqual(self.fixture.store.get_payment_request(request).status,'processing')
        self.assertEqual(self.submit(action='approve_payment',days=30,payment_request_id=request)['state'],'confirmed')
