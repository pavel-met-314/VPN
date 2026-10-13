import os
from pathlib import Path
import signal
import socket
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_quota_transport as fixtures
from app.quota_composition import _WorkerRuntime, _run_systemd_worker
from app.quota_transport import SocketClient, SocketServer, TransportError


class LifecycleTests(unittest.TestCase):
    def setup_runtime(self, serve=None, schedule=None, shutdown=1):
        endpoint = object()
        self.server = SimpleNamespace(endpoint=endpoint, listener=Mock(),
                                     serve=serve or (lambda stop: stop.wait()))
        self.composition = SimpleNamespace(endpoint=endpoint,
            scheduler=SimpleNamespace(run=schedule or (lambda stop: stop.wait())))
        return _WorkerRuntime(self.composition, self.server, shutdown_seconds=shutdown)

    def test_pre_stopped_run_never_starts_either_component(self):
        serve, schedule = Mock(), Mock()
        runtime = self.setup_runtime(serve, schedule)
        stop = threading.Event()
        stop.set()
        runtime.run(stop)
        serve.assert_not_called()
        schedule.assert_not_called()
        self.server.listener.close.assert_called_once()
        with self.assertRaisesRegex(TransportError, 'WORKER_ALREADY_STARTED'):
            runtime.run(stop)

    def test_component_exception_stops_sibling_and_hides_exception(self):
        finished = threading.Event()

        def schedule(stop):
            stop.wait(2)
            finished.set()

        def serve(stop):
            raise RuntimeError('PRIVATE_MARKER')

        runtime = self.setup_runtime(serve, schedule)
        with self.assertRaisesRegex(TransportError, '^WORKER_COMPONENT_UNAVAILABLE$'):
            runtime.run(threading.Event())
        self.assertTrue(finished.is_set())
        self.server.listener.close.assert_called_once()

    def test_unexpected_clean_return_is_failure(self):
        runtime = self.setup_runtime(serve=lambda stop: None)
        with self.assertRaisesRegex(TransportError, 'WORKER_COMPONENT_STOPPED'):
            runtime.run(threading.Event())

    def test_stuck_adapter_reports_incomplete_shutdown_and_remains_non_daemon(self):
        entered, release, finished, stop = [threading.Event() for _ in range(4)]
        daemon = []

        def schedule(_):
            daemon.append(threading.current_thread().daemon)
            entered.set()
            release.wait(3)
            finished.set()

        def serve(_):
            entered.wait(2)
            stop.set()

        runtime = self.setup_runtime(serve, schedule, shutdown=0.1)
        try:
            with self.assertRaisesRegex(TransportError, 'WORKER_SHUTDOWN_INCOMPLETE'):
                runtime.run(stop)
            self.assertEqual(daemon, [False])
        finally:
            release.set()
            self.assertTrue(finished.wait(2))

    def test_wrong_endpoint_rejected(self):
        self.setup_runtime()
        self.server.endpoint = object()
        with self.assertRaises(ValueError):
            _WorkerRuntime(self.composition, self.server)

    def test_activation_failure_never_runs_scheduler(self):
        composition = SimpleNamespace(endpoint=object(), scheduler=Mock())
        with patch.dict(os.environ, {'LISTEN_PID': 'wrong', 'LISTEN_FDS': '1'}):
            with self.assertRaisesRegex(TransportError, 'LISTENER_UNAVAILABLE'):
                _run_systemd_worker(composition, Path('/run/absent-fixture.sock'))
        composition.scheduler.run.assert_not_called()

    def test_signal_handler_is_restored(self):
        runtime = self.setup_runtime()
        before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}

        def run(stop):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            self.assertTrue(stop.is_set())

        with patch('app.quota_composition.SocketServer.from_systemd', return_value=self.server), \
                patch('app.quota_composition._WorkerRuntime.run', side_effect=run):
            _run_systemd_worker(self.composition, Path('/run/fixture.sock'))
        self.assertEqual({number: signal.getsignal(number) for number in before}, before)


@unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Linux peer credentials required')
class SocketLifecycleTests(fixtures.TransportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.policy.peer_uids = frozenset({os.getuid()})
        self.path_socket = self.root / 'lifecycle.sock'
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.path_socket))
        self.listener.listen(8)
        self.inode = self.path_socket.stat().st_ino
        self.stop = threading.Event()
        self.errors = []
        self.composition = SimpleNamespace(endpoint=self.endpoint,
            scheduler=SimpleNamespace(run=lambda stop: stop.wait()))
        self.server = SocketServer(self.listener, self.endpoint, frame_seconds=0.3)
        self.runtime = _WorkerRuntime(self.composition, self.server, shutdown_seconds=2)

        def run():
            try:
                self.runtime.run(self.stop)
            except TransportError as exc:
                self.errors.append(exc.code)

        self.thread = threading.Thread(target=run)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.stop.set()
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def test_durable_accept_then_stop_preserves_socket_inode_and_command(self):
        result = SocketClient(self.path_socket).request(self.command.request())
        self.assertEqual(result['status'], 'accepted')
        self.shutdown()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.path_socket.stat().st_ino, self.inode)
        self.assertEqual(self.inbox.get(self.command.command_id).state, 'accepted')
        self.assertEqual(self.listener.fileno(), -1)

    def test_partial_frame_is_drained_before_clean_stop(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(self.path_socket))
            client.sendall(b'\x00')
            time.sleep(0.05)
            self.shutdown()
            self.assertEqual(self.errors, [])


if __name__ == '__main__':
    unittest.main()
