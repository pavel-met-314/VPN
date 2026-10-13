import os
import shutil
import sqlite3
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest

import test_quota_composition as composition_fixtures
import test_quota_deployment_session as session_fixtures
from app.quota_deployment import _DeploymentSession, _DeploymentUnavailable
from app.quota_composition import _WorkerRuntime
from app.quota_gate import WorkerBusy
from app.quota_transport import TransportError, receive_frame
from app.xui_db import XuiDatabase
from unittest.mock import Mock


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'geteuid') and os.geteuid() == 0,
                     'disposable Linux root fixture required')
class WorkerOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.fixture = session_fixtures.DeploymentSessionLinuxTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.config = self.fixture.root, self.fixture.config
        self.path = self.fixture.fixture.path

    def test_second_worker_denied_portal_allowed_then_clean_reacquire(self):
        with self.fixture.credentials():
            first = _DeploymentSession(self.config, self.path, role='worker')
            self.addCleanup(first.close)
            with self.assertRaises(_DeploymentUnavailable):
                _DeploymentSession(self.config, self.path, role='worker')
            with self.fixture.credentials('portal'):
                with _DeploymentSession(self.config, self.path, role='portal') as portal:
                    with portal.gate.hold():
                        pass
            first.close()
            with _DeploymentSession(self.config, self.path, role='worker'):
                pass

    def test_active_runtime_close_keeps_ownership_until_finished(self):
        with self.fixture.credentials():
            session = _DeploymentSession(self.config, self.path, role='worker')
            self.addCleanup(session.close)
            session.begin_worker()
            try:
                with self.assertRaises(WorkerBusy):
                    session.close()
                with self.assertRaises(_DeploymentUnavailable):
                    _DeploymentSession(self.config, self.path, role='worker')
            finally:
                session.finish_worker()
            session.close()

    def test_replaced_ownership_inode_refused(self):
        with self.fixture.credentials():
            session = _DeploymentSession(self.config, self.path, role='worker')
            self.addCleanup(session.close)
            owner = self.root / 'ipc/worker-owner.lock'
            owner.rename(owner.with_name('old-owner.lock'))
            owner.write_bytes(b'0')
            os.chown(owner, 0, 1302)
            owner.chmod(0o640)
            with self.assertRaises(_DeploymentUnavailable):
                session.check()

    def test_incomplete_shutdown_keeps_lifetime_lock(self):
        entered, release, stop = (threading.Event() for _ in range(3))
        active_threads = []
        def schedule(_):
            active_threads.append(threading.current_thread())
            entered.set()
            release.wait(3)
        def serve(_):
            entered.wait(2)
            stop.set()
        with self.fixture.credentials():
            session = _DeploymentSession(self.config, self.path, role='worker')
            inbox = SimpleNamespace(gate=session.gate, path=self.config.quota_clients.ledger_path)
            endpoint = SimpleNamespace(inbox=inbox)
            composition = SimpleNamespace(endpoint=endpoint, scheduler=SimpleNamespace(
                run=schedule, worker=SimpleNamespace(inbox=inbox),
                safety=SimpleNamespace(gate=session.gate, path=inbox.path),
                collector=SimpleNamespace(gate=session.gate)))
            server = SimpleNamespace(endpoint=endpoint, serve=serve, listener=Mock())
            try:
                with self.assertRaisesRegex(TransportError, 'WORKER_SHUTDOWN_INCOMPLETE'):
                    _WorkerRuntime(composition, server, deployment=session,
                                   shutdown_seconds=0.1).run(stop)
                with self.assertRaises(WorkerBusy):
                    session.close()
                with self.assertRaises(_DeploymentUnavailable):
                    _DeploymentSession(self.config, self.path, role='worker')
            finally:
                release.set()
                for thread in active_threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                session.finish_worker()  # Explicitly after verifying every retained thread stopped.
                session.close()

    def test_version_one_manifest_fails_closed(self):
        self.fixture.fixture.value['schema_version'] = 1
        self.fixture.fixture.save()
        with self.fixture.credentials():
            with self.assertRaises(_DeploymentUnavailable):
                _DeploymentSession(self.config, self.path, role='worker')

    def test_process_death_releases_lock_without_pid_or_ttl_recovery(self):
        code = '''
import os, pathlib, sys
from test_quota_deployment import configuration
from app.quota_deployment import _DeploymentSession
os.setgroups([1302]); os.setgid(1302); os.setuid(1300)
root=pathlib.Path(sys.argv[1])
session=_DeploymentSession(configuration(root),root/'authority.json',role='worker')
print('ready',flush=True)
sys.stdin.read()
session.close()
'''
        child = subprocess.Popen([sys.executable, '-B', '-c', code, str(self.root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            with self.fixture.credentials():
                with self.assertRaises(_DeploymentUnavailable):
                    _DeploymentSession(self.config, self.path, role='worker')
            child.kill()
            child.communicate(timeout=5)
            with self.fixture.credentials():
                with _DeploymentSession(self.config, self.path, role='worker'):
                    pass
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)

    def test_real_socket_worker_wal_portal_receipt_and_replay(self):
        seed = composition_fixtures.CompositionTests()
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        data = self.root / 'data'
        for source, destination in ((seed.ledger.path, data / 'quota.db'),
                (seed.ledger.fixture.config.xui_db_path, data / 'xui.db'),
                (seed.ledger.fixture.store.db_path, data / 'bot.db')):
            shutil.copyfile(source, destination)
            os.chown(destination, 1300, 1302)
            destination.chmod(0o640)
        listener = self.fixture.fixture.sockets[0]
        listener.listen(8)
        inode = (data / 'quota.db').stat().st_ino
        worker_code = '''
import os,pathlib,signal,socket,sqlite3,sys,threading
from unittest.mock import Mock
from test_quota_deployment import configuration
from app.quota_deployment import _DeploymentSession
from app.quota_store import QuotaStore
from app.quota_transport import Authorization,SocketServer
from app.quota_broker_client import BrokerClient
from app.quota_composition import _compose_worker,_WorkerRuntime
from app.xui_admin import XuiAdmin
from app.telegram_store import TelegramStore
root=pathlib.Path(sys.argv[1]); os.setgroups([1302]);os.setgid(1302);os.setuid(1300);os.umask(0o027)
with _DeploymentSession(configuration(root),root/'authority.json',role='worker') as session:
    store=QuotaStore(root/'data/quota.db',gate=session.gate)
    keepalive=sqlite3.connect(store.path)
    assert keepalive.execute('PRAGMA journal_mode=WAL').fetchone()[0]=='wal'
    keepalive.execute('SELECT * FROM accounts').fetchall()
    broker=BrokerClient(accounts=frozenset({'alice'}),path=root/'ipc/broker.sock')
    def rpc(operation,deadline,**fields):
        if operation=='generation': return {'generation':'g'}
        if operation=='publish_observation': return {'status':'published','replayed':False}
        raise AssertionError('unexpected synthetic RPC')
    broker._call=rpc
    def proof(prepared,execution):
        return dict(schema_version=2,verified=True,generation='synthetic-generation',checked_at=1000,
            new_connections_state_verified=True,existing_sessions_terminated=False,
            roles_checked={'primary':'present','reserve':'inactive'},
            policy={k:execution['applied'][k] for k in ('fingerprint','expiry','enable')})
    composition=_compose_worker(store=store,accounts={'alice':('alice-test','main')},
        authorization=Authorization(peer_uids=frozenset({1301}),accounts=frozenset({'alice'}),
            telegram_admin_ids=frozenset({1}),portal_admin_names=frozenset({'owner'})),
        broker=broker,xui=XuiAdmin(root/'data/xui.db'),policy_store=TelegramStore(root/'data/bot.db'),
        node='one',stats_reader=lambda *a,**k:{'uplink':0,'downlink':0},
        runtime_verifier=proof,expected_roles=('primary','reserve'),clock=lambda:1000)
    composition.scheduler.interval=0.05
    server=SocketServer(socket.socket(fileno=int(sys.argv[2])),composition.endpoint)
    stop=threading.Event();signal.signal(signal.SIGTERM,lambda *_:stop.set())
    session.check_worker(composition)
    print('ready',flush=True)
    try: _WorkerRuntime(composition,server,deployment=session).run(stop)
    finally: keepalive.close()
print('clean',flush=True)
'''
        child = subprocess.Popen([sys.executable, '-B', '-c', worker_code, str(self.root),
            str(listener.fileno())], pass_fds=(listener.fileno(),), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as denied:
                denied.connect(str(self.config.quota_clients.command_socket))
                response = receive_frame(denied, time.monotonic() + 2)
                self.assertEqual(response['error']['code'], 'PEER_FORBIDDEN')
            with self.fixture.credentials():
                with self.assertRaises(_DeploymentUnavailable):
                    _DeploymentSession(self.config, self.path, role='worker')
            portal_code = '''
import os,pathlib,sys,time,json
from test_quota_deployment import configuration
from app.quota_deployment import _DeploymentSession
from app.quota_reader import QuotaSnapshotReader
from app.quota_transport import SocketClient,Command,Principal
root=pathlib.Path(sys.argv[1]);os.setgroups([1302]);os.setgid(1302);os.setuid(1301)
with _DeploymentSession(configuration(root),root/'authority.json',role='portal') as session:
    view=QuotaSnapshotReader(root/'data/quota.db').snapshot('alice',1000)
    assert view['period_id']=='p'
    assert (root/'data/quota.db-wal').exists() and (root/'data/quota.db-shm').exists()
    client=SocketClient(root/'ipc/command.sock')
    command=Command('ownership-lab','alice','extend',Principal('telegram_admin',1),30)
    deadline=time.monotonic()+8
    def submit():
        while time.monotonic()<deadline:
            response=client.request(command.request())
            if response['status']=='accepted': return response
            assert response['error']['code']=='WORKER_BUSY'
            time.sleep(0.05)
        raise AssertionError('command remained busy')
    assert submit()['status']=='accepted'
    while time.monotonic()<deadline:
        response=client.request(dict(schema_version=1,operation='get',command_id=command.command_id))
        if response['status']=='completed':break
        time.sleep(0.05)
    assert response['status']=='completed'
    replay=submit()
    assert replay['result']['replayed'] and replay['command_state']=='completed'
    session.check()
print('completed-replayed-readonly-wal',flush=True)
'''
            portal = subprocess.run([sys.executable, '-B', '-c', portal_code, str(self.root)],
                                    capture_output=True, text=True, timeout=12)
            self.assertEqual(portal.returncode, 0, portal.stderr)
            self.assertEqual(portal.stdout.strip(), 'completed-replayed-readonly-wal')
            child.terminate()
            output, errors = child.communicate(timeout=12)
            self.assertEqual(child.returncode, 0, errors)
            self.assertIn('clean', output)
            self.assertEqual((data / 'quota.db').stat().st_ino, inode)
            with sqlite3.connect(data / 'bot.db') as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0], 1)
            self.assertEqual(XuiDatabase(data / 'xui.db').get_client_traffic('alice-test').expiry_time,
                             seed.ledger.fixture.initial_expiry + 30 * 86400000)
            with self.fixture.credentials():
                with _DeploymentSession(self.config, self.path, role='worker'):
                    pass
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


if __name__ == '__main__':
    unittest.main()
