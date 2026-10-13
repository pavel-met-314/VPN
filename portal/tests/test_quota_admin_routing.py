import unittest
from unittest.mock import patch

import test_quota_entry as fixtures
from app.admin_service import AdminService, AdminPrincipal, AdminServiceError
from app.quota_service import QuotaService


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.EntryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        q=self.fixture.fixture.fixture
        c=q.fixture
        self.service=AdminService(config=c.config,store=c.store,xui_ro=c.xui,xui_admin=c.admin,
            quota_entry=self.fixture.entry,quota_service=QuotaService(q.store))
        self.principal=AdminPrincipal(1,None,'synthetic',1000)

    def extend(self,key='one'):
        return self.service.extend_default_period('alice',principal=self.principal,idempotency_key=key)

    def test_no_legacy_enable_and_no_double_days(self):
        with patch.object(self.fixture.fixture.fixture.fixture.admin,'extend_client',
                          side_effect=AssertionError('legacy bypass')):
            first=self.extend()
            second=self.extend()
        self.assertEqual(first.expiry_ms,second.expiry_ms)
        self.assertTrue(second.replayed)
        self.assertEqual(self.fixture.fixture.receipts(),1)

    def test_unknown_runtime_busy_then_same_admin_key_resumes(self):
        q=self.fixture.fixture.fixture
        q.runtime.side_effect=lambda p,e:dict(verified=False)
        with self.assertRaises(AdminServiceError) as error:
            self.extend()
        self.assertEqual(error.exception.code,'REQUEST_BUSY')
        q.runtime.side_effect=q.proof
        self.assertEqual(self.extend().vpn_state,'active')
        self.assertEqual(self.fixture.fixture.receipts(),1)

    def test_quota_never_cleared_by_payment(self):
        q=self.fixture.fixture.fixture
        q.store.observe('exhaust',account='alice',node='one',generation='g',
                        counters=dict(uplink=100,downlink=0),observed_ms=1000)
        result=self.extend()
        self.assertEqual(result.vpn_state,'disabled')
        self.assertTrue(q.store.snapshot('alice',1000)['exhausted_latched'])

    def test_view_uses_shared_total_without_mutating_native_directions(self):
        c=self.fixture.fixture.fixture.fixture
        before=c.xui.get_client_traffic('alice-test')
        view=self.service.get_user('alice')
        self.assertEqual(view.traffic_used_bytes,10)
        self.assertEqual(before,c.xui.get_client_traffic('alice-test'))

    def test_lost_admin_completion_response_replays_receipt(self):
        store=self.fixture.fixture.store
        original=store.complete_admin_action
        def lost(*args,**kwargs):
            original(*args,**kwargs)
            raise RuntimeError('lost reply')
        with patch.object(store,'complete_admin_action',side_effect=lost):
            with self.assertRaises(AdminServiceError):
                self.extend()
        self.assertTrue(self.extend().replayed)
        self.assertEqual(self.fixture.fixture.receipts(),1)

    def test_approve_request_uses_entry_claim_and_one_receipt(self):
        store=self.fixture.fixture.store
        request=store.create_payment_request(username='alice',client_email='alice-test',chat_id=10)
        first=self.service.approve_payment_request(request,principal=self.principal,idempotency_key='pay')
        second=self.service.approve_payment_request(request,principal=self.principal,idempotency_key='pay')
        self.assertEqual(first.expiry_ms,second.expiry_ms)
        self.assertEqual(store.get_payment_request(request).status,'approved')
        self.assertEqual(self.fixture.fixture.receipts(),1)
