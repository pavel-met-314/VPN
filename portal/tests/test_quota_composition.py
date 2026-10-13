from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time
import unittest
from unittest.mock import Mock

import test_quota_worker as fixtures
from app.quota_broker_client import BrokerClient
from app.quota_composition import _compose_worker
from app.quota_transport import Authorization, Command, Principal, receive_frame, send_frame
from app.xui_db import ClientTraffic


class CompositionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WorkerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ledger = self.fixture.fixture
        self.broker = BrokerClient(accounts=frozenset({'alice'}),
                                   path=self.ledger.path.parent / 'broker.sock')
        self.broker._call = Mock(side_effect=self.rpc)
        self.stats = Mock(return_value={'uplink': 0, 'downlink': 0})
        self.options = dict(
            store=self.ledger.store, accounts={'alice': ('alice-test', 'main')},
            authorization=self.fixture.authorization, broker=self.broker,
            xui=self.ledger.fixture.admin, policy_store=self.ledger.fixture.store,
            node='one', stats_reader=self.stats, runtime_verifier=self.ledger.runtime,
            expected_roles=('primary', 'reserve'), clock=self.fixture.clock,
            monotonic=lambda: 0)
        self.composition = _compose_worker(**self.options)

    def rpc(self, operation, deadline, **fields):
        if operation == 'generation':
            return {'generation': 'g'}
        if operation == 'snapshot':
            return dict(account=fields['account'], fenced=True,
                        reason='lease_expiring', lease_verified=True)
        self.assertEqual(operation, 'publish_observation')
        # Publication must reference a committed complete ledger event.
        with closing(sqlite3.connect(self.ledger.path)) as conn:
            row = conn.execute('SELECT result FROM events WHERE id=?',
                               (fields['event_id'],)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(json.loads(row[0])['observation_issue'])
        return {'status': 'published', 'replayed': False}

    def submit(self, command):
        return self.composition.endpoint.handle(command.request(), peer_uid=1000)

    def finish(self):
        for _ in range(10):
            result = self.composition.scheduler.worker.tick()
            if result.state in {'completed', 'blocked'}:
                return result
        self.fail('command did not settle')

    def test_assembly_does_not_poll_or_change_native_policy(self):
        self.broker._call.assert_not_called()
        self.stats.assert_not_called()
        self.ledger.fixture.assert_synced(self.ledger.fixture.initial_expiry, True)
        scheduler = self.composition.scheduler
        self.assertIs(scheduler.safety.broker, self.broker)
        self.assertIs(scheduler.broker, self.broker)
        self.assertIs(scheduler.collector.gate, scheduler.worker.inbox.gate)
        self.assertIs(self.composition.access.broker, self.broker)
        self.assertEqual(self.composition.access.reader.path, self.ledger.path.resolve())

    def test_composed_access_reads_broker_denial_without_worker_cycle(self):
        self.broker._call.side_effect = None
        self.broker._call.return_value = dict(account='alice', fenced=True,
                                            reason='lease_expiring', lease_verified=True)
        view = self.composition.access.access('alice', traffic=ClientTraffic(0, 0, 0, 0, 0),
                                              requires_payment=False, now_ms=1000)
        self.assertEqual(view.status, 'denied')
        self.assertIn('broker_fenced', view.reasons)
        self.stats.assert_not_called()

    def test_cycle_publishes_committed_collector_event_through_broker_client(self):
        self.assertEqual(self.composition.scheduler.cycle()['publication'], 'published')
        self.assertEqual([call.args[0] for call in self.broker._call.call_args_list],
                         ['generation', 'generation', 'publish_observation'])

    def test_failed_stats_do_not_publish_or_refresh_lease(self):
        self.stats.side_effect = OSError('private')
        self.assertEqual(self.composition.scheduler.cycle()['publication'],
                         'OBSERVATION_NOT_COMPLETE')
        self.assertNotIn('publish_observation',
                         [call.args[0] for call in self.broker._call.call_args_list])

    def test_typed_portal_command_receipt_and_replay_survive_reassembly(self):
        command = Command('composed', 'alice', 'extend', Principal('portal_admin', 'owner'), 30)
        self.assertEqual(self.submit(command)['status'], 'accepted')
        self.composition.scheduler.worker.tick()
        self.composition.scheduler.worker.tick()
        self.composition = _compose_worker(**self.options)
        self.assertEqual(self.finish().state, 'completed')
        replay = self.submit(command)
        self.assertEqual(replay['command_state'], 'completed')
        self.assertTrue(replay['result']['replayed'])
        self.ledger.fixture.assert_synced(
            self.ledger.fixture.initial_expiry + 30 * 86400000, True)
        with self.ledger.fixture.store._connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0], 1)

    def test_owned_payment_claim_and_approval(self):
        request = self.ledger.fixture.store.create_payment_request(
            username='alice', client_email='alice-test', chat_id=10)
        command = Command('composed-pay', 'alice', 'approve_payment',
                          Principal('telegram_admin', 1), 30, request)
        self.assertEqual(self.submit(command)['status'], 'accepted')
        self.assertEqual(self.finish().state, 'completed')
        self.assertEqual(self.ledger.fixture.store.get_payment_request(request).status, 'approved')

    def test_unauthorized_peer_and_principal_do_not_queue(self):
        command = Command('forbidden', 'alice', 'disable', Principal('portal_admin', 'outsider'))
        self.assertEqual(self.submit(command)['error']['code'], 'ACTOR_FORBIDDEN')
        self.assertEqual(self.composition.endpoint.handle(command.request(), peer_uid=65534)['error']['code'],
                         'PEER_FORBIDDEN')
        self.assertEqual(self.composition.scheduler.worker.tick().state, 'idle')

    def test_runtime_mismatch_keeps_pending_without_enable_action(self):
        command = Command('pending', 'alice', 'extend', Principal('portal_admin', 'owner'), 30)
        self.submit(command)
        self.ledger.runtime.side_effect = lambda *args: {'verified': False}
        for _ in range(8):
            self.composition.scheduler.worker.tick()
        self.assertEqual(self.composition.scheduler.worker.inbox.get('pending').state, 'executing')
        self.assertEqual(self.composition.scheduler.worker.backend.backends[0].commands.get('pending')['state'],
                         'awaiting_runtime')
        self.broker._call.assert_not_called()

    def test_account_allowlist_and_root_peer_must_match(self):
        authorization = Authorization(peer_uids=frozenset({1000}), accounts=frozenset({'other'}),
                                      telegram_admin_ids=frozenset({1}), portal_admin_names=frozenset())
        for overrides in ({'authorization': authorization},
                          {'broker': BrokerClient(accounts=frozenset({'alice'}), expected_uid=1000,
                                                  path=self.broker.path)},
                          {'expected_roles': ('primary', 'primary')},
                          {'accounts': {'alice': ('', 'main')}}):
            with self.subTest(overrides=list(overrides)), self.assertRaises(ValueError):
                _compose_worker(**dict(self.options, **overrides))

    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED') and os.geteuid() == 0
                         if hasattr(os, 'geteuid') else False, 'root Linux socket fixture')
    def test_real_root_peer_transport_publishes_committed_observation(self):
        path = self.ledger.path.parent / 'composition-broker.sock'
        errors, operations = [], []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(5)

            def serve():
                try:
                    for _ in range(4):
                        connection, _ = listener.accept()
                        with connection:
                            request = receive_frame(connection, time.monotonic() + 4)
                            operation = request.pop('operation')
                            self.assertEqual(request.pop('schema_version'), 1)
                            operations.append(operation)
                            result = self.rpc(operation, time.monotonic() + 4, **request)
                            send_frame(connection, dict(schema_version=1, status='ok', result=result),
                                       time.monotonic() + 4)
                except Exception as exc:
                    errors.append(type(exc).__name__)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                composition = _compose_worker(**dict(self.options,
                    broker=BrokerClient(accounts=frozenset({'alice'}), path=Path(path)),
                    monotonic=time.monotonic))
                self.assertEqual(composition.scheduler.cycle()['publication'], 'published')
                view = composition.access.access('alice', traffic=ClientTraffic(0, 0, 0, 0, 0),
                                                 requires_payment=False, now_ms=1000)
                self.assertEqual(view.status, 'denied')
                self.assertIn('broker_fenced', view.reasons)
            finally:
                thread.join(timeout=6)
                path.unlink()
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(operations, ['generation', 'generation', 'publish_observation', 'snapshot'])


if __name__ == '__main__':
    unittest.main()
