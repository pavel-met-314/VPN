from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_quota_deployment as deployment_fixtures
from app.config import _QuotaClientConfig
from app.quota_composition import _WorkerRuntime, _prepare_session_caller_routing, _caller_routing
from app.quota_deployment import _DeploymentSession, _DeploymentUnavailable, _PinnedWorkerGate
from app.quota_gate import WorkerBusy


class DeploymentRuntimeTests(unittest.TestCase):
    def test_failed_session_never_starts_components_and_closes_listener(self):
        endpoint = object()
        server = SimpleNamespace(endpoint=endpoint, listener=Mock(), serve=Mock())
        composition = SimpleNamespace(endpoint=endpoint, scheduler=Mock())
        deployment = Mock()
        deployment.check_worker.side_effect = _DeploymentUnavailable()
        runtime = _WorkerRuntime(composition, server, deployment=deployment)
        with self.assertRaises(_DeploymentUnavailable):
            runtime.run(threading.Event())
        server.serve.assert_not_called()
        composition.scheduler.run.assert_not_called()
        server.listener.close.assert_called_once()

    def test_session_drift_stops_both_running_components(self):
        stopped = []
        def run(stop):
            stop.wait(3)
            stopped.append(True)
        endpoint = object()
        server = SimpleNamespace(endpoint=endpoint, listener=Mock(), serve=run)
        composition = SimpleNamespace(endpoint=endpoint, scheduler=SimpleNamespace(run=run))
        deployment = Mock()
        deployment.check_worker.side_effect = [None, _DeploymentUnavailable()]
        with self.assertRaises(_DeploymentUnavailable):
            _WorkerRuntime(composition, server, deployment=deployment).run(threading.Event())
        self.assertEqual(len(stopped), 2)
        server.listener.close.assert_called_once()


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'geteuid') and os.geteuid() == 0,
                     'disposable Linux root fixture required')
class DeploymentSessionLinuxTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deployment_fixtures.DeploymentLinuxTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.config = self.fixture.root, self.fixture.config
        settings = self.config.quota_clients
        self.config.quota_clients = _QuotaClientConfig(accounts=settings.accounts,
            ledger_path=settings.ledger_path, command_socket=settings.command_socket,
            broker_socket=settings.broker_socket)

    def credentials(self, role='worker'):
        uid = 1300 if role == 'worker' else 1301
        stack = ExitStack()
        stack.enter_context(patch('os.getresuid', return_value=(uid, uid, uid)))
        stack.enter_context(patch('os.getresgid', return_value=(1302, 1302, 1302)))
        stack.enter_context(patch('os.getegid', return_value=1302))
        stack.enter_context(patch('os.getgroups', return_value=[1302]))
        return stack

    def gate(self):
        return _PinnedWorkerGate(self.root / 'ipc/worker.lock',
                                  self.fixture.value['gate_identity'], 1302)

    def test_pinned_gate_reentrant_no_writes_and_close(self):
        gate = self.gate()
        self.addCleanup(gate.close)
        path = gate.path
        before = (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
        with gate.hold(), gate.hold():
            with self.assertRaises(WorkerBusy):
                gate.close()
        self.assertEqual(before, (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()))
        gate.close()
        with self.assertRaises(_DeploymentUnavailable):
            with gate.hold():
                self.fail('closed gate entered')

    def test_separate_gate_instances_serialize_same_inode(self):
        first, second = self.gate(), self.gate()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        with first.hold():
            with self.assertRaises(WorkerBusy):
                with second.hold():
                    self.fail('busy gate entered')
        with second.hold():
            pass

    def test_replaced_gate_refuses_new_inode_and_missing_gate_not_created(self):
        gate = self.gate()
        self.addCleanup(gate.close)
        gate.path.rename(self.root / 'ipc/old.lock')
        gate.path.write_bytes(b'0')
        os.chown(gate.path, 0, 1302)
        gate.path.chmod(0o660)
        with self.assertRaises(_DeploymentUnavailable):
            with gate.hold():
                self.fail('replacement used')
        gate.path.unlink()
        with self.assertRaises(_DeploymentUnavailable):
            gate.check()
        with self.assertRaises(_DeploymentUnavailable):
            self.gate()
        self.assertFalse(gate.path.exists())

    def test_session_requires_actual_nonroot_saved_uid_and_group(self):
        with self.assertRaises(_DeploymentUnavailable):
            _DeploymentSession(self.config, self.fixture.path, role='worker')
        with self.credentials(), patch('os.getresuid', return_value=(1300, 1300, 0)):
            with self.assertRaises(_DeploymentUnavailable):
                _DeploymentSession(self.config, self.fixture.path, role='worker')
        with self.credentials(), patch('os.getgroups', return_value=[0, 1302]):
            with self.assertRaises(_DeploymentUnavailable):
                _DeploymentSession(self.config, self.fixture.path, role='worker')

    def test_session_refuses_changed_ledger_and_closed_gate(self):
        with self.credentials():
            session = _DeploymentSession(self.config, self.fixture.path, role='worker')
            self.addCleanup(session.close)
            session.close()
            with self.assertRaises(_DeploymentUnavailable):
                session.check()
            session = _DeploymentSession(self.config, self.fixture.path, role='worker')
            self.addCleanup(session.close)
            ledger = self.config.quota_clients.ledger_path
            ledger.rename(ledger.with_name('old.db'))
            ledger.write_bytes(b'replacement')
            os.chown(ledger, 1300, 1302)
            ledger.chmod(0o640)
            with self.assertRaises(_DeploymentUnavailable):
                session.check()

    def test_worker_binding_requires_exact_gate_and_ledger(self):
        with self.credentials():
            session = _DeploymentSession(self.config, self.fixture.path, role='worker')
            self.addCleanup(session.close)
            inbox = SimpleNamespace(gate=session.gate, path=self.config.quota_clients.ledger_path)
            composition = SimpleNamespace(endpoint=SimpleNamespace(inbox=inbox),
                scheduler=SimpleNamespace(worker=SimpleNamespace(inbox=inbox),
                    safety=SimpleNamespace(gate=session.gate, path=inbox.path),
                    collector=SimpleNamespace(gate=session.gate)))
            session.check_worker(composition)
            inbox.gate = object()
            with self.assertRaises(_DeploymentUnavailable):
                session.check_worker(composition)

    def test_portal_factory_binds_session_and_rejects_drift_before_caller(self):
        with self.credentials('portal'):
            session = _DeploymentSession(self.config, self.fixture.path, role='portal')
            self.addCleanup(session.close)
            routing = _prepare_session_caller_routing(self.config, session)
            self.config._quota_routing = routing
            self.assertIs(_caller_routing(self.config).gate, session.gate)
            (self.root / 'worker.py').write_bytes(b'changed synthetic code')
            with self.assertRaises(_DeploymentUnavailable):
                _caller_routing(self.config)

    def test_real_uid_sessions_use_existing_gate_for_worker_and_portal(self):
        script = '''
import os, pathlib, sys
from test_quota_deployment import configuration
from app.quota_deployment import _DeploymentSession
root=pathlib.Path(sys.argv[1]); role=sys.argv[2]
os.setgroups([1302]); os.setgid(1302); os.setuid(1300 if role=='worker' else 1301)
session=_DeploymentSession(configuration(root),root/'authority.json',role=role)
try:
    session.check()
    with session.gate.hold(), session.gate.hold(): pass
    assert not session.report.runtime_accepted
finally: session.close()
'''
        for role in ('worker', 'portal'):
            result = subprocess.run([sys.executable, '-B', '-c', script, str(self.root), role],
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr.decode())


if __name__ == '__main__':
    unittest.main()
