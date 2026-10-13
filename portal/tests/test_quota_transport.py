import copy
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.quota_gate import WorkerGate
from app.quota_store import QuotaStore
from app.quota_transport import (
    Authorization, Command, CommandEndpoint, Inbox, MAX_FRAME, Principal,
    SocketClient, SocketServer, TransportError, decode_json, encode_frame,
    parse_request, receive_frame, validate_response,
)

LINUX_SOCKETS = sys.platform == "linux" and hasattr(socket, "SO_PEERCRED")


class TransportFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "quota.db"
        self.gate = WorkerGate(self.root / "worker.lock")
        self.store = QuotaStore(self.path, gate=self.gate)
        for account in ("alice", "bob"):
            self.store.migrate(account, account=account, node="local", period="p",
                               generation="g", legacy_bytes=10, limit_bytes=100,
                               counters={"uplink": 50, "downlink": 50},
                               legacy_read_ms=1000, raw_read_ms=1000)
        self.inbox = Inbox(self.path, gate=self.gate, clock=lambda: 1000)
        self.policy = Authorization(
            peer_uids=frozenset({1000}), accounts=frozenset({"alice", "bob"}),
            telegram_admin_ids=frozenset({7}), portal_admin_names=frozenset({"owner"}),
        )
        self.endpoint = CommandEndpoint(self.inbox, self.policy)
        self.command = Command("cmd-1", "alice", "extend",
                               Principal("telegram_admin", 7), days=30)

    def call(self, request=None, uid=1000):
        return self.endpoint.handle(request or self.command.request(), peer_uid=uid)

    def child(self, script):
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        code = (
            "import os\nfrom pathlib import Path\n"
            "from app.quota_gate import WorkerGate\n"
            "from app.quota_transport import Inbox,Command,Principal\n"
            f"path=Path({str(self.path)!r})\n"
            f"gate=WorkerGate(Path({str(self.gate.path)!r}))\n" + script
        )
        return subprocess.run([sys.executable, "-B", "-c", code], env=environment,
                              capture_output=True, timeout=10)


class InboxTests(TransportFixture, unittest.TestCase):
    def test_typed_principals_do_not_invent_telegram_identity(self):
        for actor in (Principal("telegram_admin", 7), Principal("portal_admin", "owner"),
                      Principal("system", "billing_cron")):
            self.assertEqual(actor, Principal.from_dict(actor.to_dict()))
        invalid = [dict(kind="telegram_admin", subject=True),
                   dict(kind="telegram_admin", subject=0),
                   dict(kind="portal_admin", subject=7),
                   dict(kind="system", subject="other"),
                   dict(kind="unknown", subject="owner")]
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(TransportError):
                Principal.from_dict(raw)

    def test_request_schema_and_action_permissions(self):
        base = self.command.request()
        invalid = []
        for key, value in (("schema_version", True), ("days", True), ("days", 0),
                           ("payment_request_id", 1), ("command_id", "../secret"),
                           ("operation", "run"), ("email", "private")):
            candidate = copy.deepcopy(base)
            candidate[key] = value
            invalid.append(candidate)
        invalid.append(dict(base, principal={"kind": "telegram_admin", "subject": 7, "extra": 1}))
        invalid.append(dict(base, principal={"kind": "system", "subject": "billing_cron"}))
        invalid.append(dict(base, action="approve_payment", payment_request_id=1,
                            principal={"kind": "portal_admin", "subject": "owner"}))
        for candidate in invalid:
            with self.subTest(candidate=candidate), self.assertRaises(TransportError):
                parse_request(candidate)
        cron = Command("expiry-1", "alice", "expiry_reconcile",
                       Principal("system", "billing_cron"))
        self.assertEqual(parse_request(cron.request()), cron)
        approve = Command("payment-1", "alice", "approve_payment",
                          Principal("telegram_admin", 7), 30, 1)
        self.assertEqual(parse_request(approve.request()), approve)

    def test_strict_json_and_length_cap(self):
        for raw in (b'{"a":1,"a":2}', b'{"nested":{"a":1,"a":2}}',
                    b'{"a":NaN}', b'{"a":Infinity}', b'[]', b'\xff',
                    b'x' * (MAX_FRAME + 1), b''):
            with self.subTest(raw=raw[:30]), self.assertRaises(TransportError):
                decode_json(raw)
        with self.assertRaises(TransportError):
            encode_frame({"value": "x" * MAX_FRAME})
        self.assertEqual(decode_json(encode_frame(self.command.request())[4:]),
                         self.command.request())

    def test_response_validation_rejects_false_success_and_private_fields(self):
        response = self.call()
        validate_response(response, self.command.request())
        invalid = [dict(response, command_id="another"), dict(response, schema_version=True),
                   dict(response, status="completed"), dict(response, status=[]),
                   dict(response, result={"replayed": 1}),
                   dict(response, result={"replayed": False, "uuid": "PRIVATE_MARKER"}),
                   dict(schema_version=1, status="unavailable", error={"code": "PRIVATE_MARKER"})]
        for candidate in invalid:
            with self.subTest(candidate=candidate), self.assertRaises(TransportError):
                validate_response(candidate, self.command.request())
        request = dict(schema_version=1, operation="snapshot", account="alice")
        snapshot = self.call(request)
        validate_response(snapshot, request)
        snapshot["result"]["access_state"] = "allowed"
        with self.assertRaises(TransportError):
            validate_response(snapshot, request)

    def test_missing_period_and_gate_busy_cannot_accept(self):
        with self.gate.hold():
            gate = WorkerGate(self.gate.path)
            other = object.__new__(Inbox)
            other.path, other.gate = self.path, gate
            other.clock, other.max_pending = self.inbox.clock, 256
            response = CommandEndpoint(other, self.policy).handle(
                self.command.request(), peer_uid=1000)
        self.assertEqual(response["error"]["code"], "WORKER_BUSY")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("DELETE FROM periods WHERE account='alice'")
            conn.commit()
        with self.assertLogs("app.quota_transport", level="WARNING"):
            self.assertEqual(self.call()["error"]["code"], "STORE_UNAVAILABLE")
        with self.assertRaisesRegex(TransportError, "COMMAND_NOT_FOUND"):
            self.inbox.get("cmd-1")

    def test_peer_actor_account_authorization_precedes_durable_write(self):
        cases = [self.call(uid=999), self.call(dict(self.command.request(), account="other")),
                 self.call(dict(self.command.request(), principal={
                     "kind": "telegram_admin", "subject": 8}))]
        self.assertTrue(all(item["status"] == "blocked" for item in cases))
        with self.assertRaisesRegex(TransportError, "COMMAND_NOT_FOUND"):
            self.inbox.get("cmd-1")
        self.policy.permissions = {self.command.principal: frozenset({"bob"})}
        self.assertEqual(self.call()["error"]["code"], "ACCOUNT_FORBIDDEN")

    def test_accept_commit_replay_and_immutable_identity(self):
        before = self.store.snapshot("alice", 1000)
        response = self.call()
        self.assertEqual(response["status"], "accepted")
        self.assertFalse(response["result"]["replayed"])
        after = self.store.snapshot("alice", 1000)
        self.assertEqual(after["used_bytes"], before["used_bytes"])
        self.assertTrue(after["apply_pending"])
        self.assertEqual(after["pending_commands"], ["cmd-1"])
        reopened = Inbox(self.path, gate=self.gate, clock=lambda: 2000)
        record, created = reopened.submit(self.command)
        self.assertFalse(created)
        self.assertEqual(record.accepted_at_ms, 1000)
        for field, value in (("days", 20), ("account", "bob"), ("action", "approve_payment"),
                             ("principal", {"kind": "portal_admin", "subject": "owner"})):
            candidate = dict(self.command.request(), **{field: value})
            if field == "action":
                candidate["payment_request_id"] = 1
            self.assertEqual(self.call(candidate)["status"], "conflict")
        self.assertEqual(self.inbox.get("cmd-1").command, self.command)

    def test_pending_get_is_sanitized_and_snapshot_never_allows_vpn(self):
        self.call()
        response = self.call(dict(schema_version=1, operation="get", command_id="cmd-1"))
        self.assertEqual(response, dict(schema_version=1, status="pending",
                                       command_id="cmd-1", command_state="accepted"))
        view = self.call(dict(schema_version=1, operation="snapshot", account="alice"))
        self.assertEqual(view["status"], "unavailable")
        self.assertEqual(view["result"]["access_state"], "unknown")
        self.assertTrue(view["result"]["apply_pending"])
        self.assertEqual(view["result"]["used_bytes"], 10)
        self.assertNotIn("principal", json.dumps(view))
        self.assertNotIn("fingerprint", json.dumps(view))
        self.store.set_reason("off", account="alice", reason="manual", blocked=True, now_ms=1000)
        self.assertEqual(self.inbox.snapshot("alice")["access_state"], "denied")

    def test_busy_full_and_existing_executor_command_are_not_overwritten(self):
        limited = Inbox(self.path, gate=self.gate, max_pending=1, clock=lambda: 1000)
        limited.submit(self.command)
        with self.assertRaisesRegex(TransportError, "ACCOUNT_COMMAND_BUSY"):
            limited.submit(Command("other", "alice", "set_free",
                                   Principal("portal_admin", "owner")))
        with self.assertRaisesRegex(TransportError, "INBOX_FULL"):
            limited.submit(Command("second", "bob", "set_free",
                                   Principal("portal_admin", "owner")))
        self.assertFalse(limited.submit(self.command)[1])
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE commands(id TEXT,account TEXT,state TEXT)")
            conn.execute("INSERT INTO commands VALUES('old','bob','prepared')")
            conn.commit()
        with self.assertRaisesRegex(TransportError, "ACCOUNT_COMMAND_BUSY"):
            self.inbox.submit(Command("third", "bob", "set_free",
                                      Principal("portal_admin", "owner")))

    def test_missing_ledger_is_not_created_unknown_schema_is_not_replaced(self):
        missing = self.root / "missing.db"
        with self.assertRaises(sqlite3.Error):
            Inbox(missing, gate=self.gate)
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE quota_inbox_schema SET version=999")
            conn.commit()
        before = hashlib.sha256(self.path.read_bytes()).digest()
        with self.assertRaisesRegex(TransportError, "INBOX_SCHEMA_UNAVAILABLE"):
            Inbox(self.path, gate=self.gate)
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).digest())

    def test_crash_before_and_after_commit_preserves_acceptance_boundary(self):
        for stage, exists in (("before_commit", False), ("after_commit", True)):
            result = self.child(
                "inbox=Inbox(path,gate=gate,clock=lambda:1000)\n"
                "command=Command('crash','alice','extend',Principal('telegram_admin',7),30)\n"
                "inbox.submit(command,fault=lambda stage: "
                f"os._exit(61) if stage=={stage!r} else None)\n"
            )
            self.assertEqual(result.returncode, 61, result.stderr.decode())
            if exists:
                record, created = self.inbox.submit(
                    Command("crash", "alice", "extend", Principal("telegram_admin", 7), 30))
                self.assertFalse(created)
                self.assertEqual(record.accepted_at_ms, 1000)
            else:
                with self.assertRaisesRegex(TransportError, "COMMAND_NOT_FOUND"):
                    self.inbox.get("crash")

    def test_schema_initialization_crash_is_atomic(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("DROP TABLE quota_inbox")
            conn.execute("DROP TABLE quota_inbox_schema")
            conn.commit()
        result = self.child("Inbox(path,gate=gate,initialization_fault=lambda: os._exit(62))\n")
        self.assertEqual(result.returncode, 62, result.stderr.decode())
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'quota_inbox%'").fetchall(), [])
        Inbox(self.path, gate=self.gate)

    def test_real_processes_retry_one_command_without_duplicate_rows(self):
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        script = (
            "from pathlib import Path\nfrom app.quota_gate import WorkerGate,WorkerBusy\n"
            "from app.quota_transport import Inbox,Command,Principal\nimport time\n"
            f"path=Path({str(self.path)!r}); gate=WorkerGate(Path({str(self.gate.path)!r}))\n"
            "for _ in range(100):\n"
            " try:\n"
            "  inbox=Inbox(path,gate=gate)\n"
            "  inbox.submit(Command('race','alice','extend',Principal('telegram_admin',7),30))\n"
            "  break\n"
            " except WorkerBusy: time.sleep(0.01)\n"
            "else: raise RuntimeError('retry exceeded')\n"
        )
        children = [subprocess.Popen([sys.executable, "-B", "-c", script], env=environment,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    for _ in range(3)]
        results = []
        try:
            for child in children:
                _, errors = child.communicate(timeout=10)
                results.append((child.returncode, errors))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=5)
        for returncode, errors in results:
            self.assertEqual(returncode, 0, errors.decode())
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM quota_inbox").fetchone()[0], 1)

    def test_errors_and_corrupted_payload_do_not_leak_exception_or_fields(self):
        with patch.object(self.inbox, "submit",
                          side_effect=RuntimeError("PRIVATE_EXCEPTION_MARKER")):
            with self.assertLogs("app.quota_transport", level="WARNING") as logs:
                response = self.call()
        self.assertNotIn("PRIVATE_EXCEPTION_MARKER", json.dumps(response) + str(logs.output))
        self.call()
        with closing(sqlite3.connect(self.path)) as conn:
            payload = dict(self.command.to_dict(), credentials="PRIVATE_PAYLOAD_MARKER")
            conn.execute("UPDATE quota_inbox SET payload=?", (json.dumps(payload),))
            conn.commit()
        response = self.call(dict(schema_version=1, operation="get", command_id="cmd-1"))
        self.assertEqual(response["status"], "unavailable")
        self.assertNotIn("PRIVATE_PAYLOAD_MARKER", json.dumps(response))


@unittest.skipUnless(LINUX_SOCKETS, "Linux SO_PEERCRED required; run in the isolated WSL fixture")
class LinuxSocketTests(TransportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.policy.peer_uids = frozenset({os.getuid()})
        self.socket_path = self.root / "command.sock"
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.socket_path))
        self.listener.listen(8)
        self.stop = threading.Event()
        self.server = SocketServer(self.listener, self.endpoint,
                                   max_connections=2, frame_seconds=0.4)
        self.thread = threading.Thread(target=self.server.serve, args=(self.stop,))
        self.thread.start()
        self.addCleanup(self.shutdown)
        self.client = SocketClient(self.socket_path)

    def shutdown(self):
        self.stop.set()
        self.thread.join(timeout=3)
        self.listener.close()
        self.assertFalse(self.thread.is_alive())

    def test_real_socket_submit_get_snapshot_and_peer_uid(self):
        first = self.client.request(self.command.request())
        self.assertEqual(first["status"], "accepted")
        self.assertTrue(self.client.request(self.command.request())["result"]["replayed"])
        pending = self.client.request(dict(
            schema_version=1, operation="get", command_id="cmd-1"))
        self.assertEqual(pending["status"], "pending")
        snapshot = self.client.request(dict(
            schema_version=1, operation="snapshot", account="alice"))
        self.assertEqual(snapshot["result"]["access_state"], "unknown")

    def test_kernel_peer_uid_is_not_a_payload_field(self):
        self.policy.peer_uids = frozenset({os.getuid() + 1})
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(self.socket_path))
            response = receive_frame(sock, time.monotonic() + 1)
        self.assertEqual(response["error"]["code"], "PEER_FORBIDDEN")
        with self.assertRaisesRegex(TransportError, "COMMAND_NOT_FOUND"):
            self.inbox.get("cmd-1")

    def test_fragmented_frame_and_invalid_length(self):
        frame = encode_frame(self.command.request())
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(self.socket_path))
            for chunk in (frame[:2], frame[2:7], frame[7:]):
                sock.sendall(chunk)
            self.assertEqual(receive_frame(sock, time.monotonic() + 1)["status"], "accepted")
        for length in (0, MAX_FRAME + 1):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.connect(str(self.socket_path))
                sock.sendall(struct.pack("!I", length))
                response = receive_frame(sock, time.monotonic() + 1)
            self.assertEqual(response["error"]["code"], "INVALID_FRAME")

    def test_lost_socket_response_keeps_committed_command(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(self.socket_path))
            sock.sendall(encode_frame(self.command.request()))
            sock.shutdown(socket.SHUT_RD)
        end = time.monotonic() + 2
        while True:
            try:
                self.inbox.get("cmd-1")
                break
            except TransportError:
                if time.monotonic() >= end:
                    self.fail("accepted request was not persisted")
                time.sleep(0.01)
        self.assertTrue(self.client.request(self.command.request())["result"]["replayed"])

    def test_partial_frame_deadline_releases_connection_slot(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as slow:
            slow.connect(str(self.socket_path))
            slow.sendall(b'\x00')
            slow.settimeout(1)
            self.assertEqual(slow.recv(1), b'')
        self.assertEqual(self.client.request(self.command.request())["status"], "accepted")

    def test_server_closes_connections_beyond_capacity_without_queue(self):
        entered = threading.Event()
        original = self.server._handle
        self.server.max_connections = 1
        # Restart the accept loop with capacity=1; listener inode is preserved.
        self.stop.set()
        self.thread.join(2)
        self.stop.clear()
        def handle(connection, deadline):
            entered.set()
            original(connection, deadline)
        self.server._handle = handle
        self.thread = threading.Thread(target=self.server.serve, args=(self.stop,))
        self.thread.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as slow:
            slow.connect(str(self.socket_path))
            self.assertTrue(entered.wait(1))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as excess:
                excess.connect(str(self.socket_path))
                excess.settimeout(1)
                self.assertEqual(excess.recv(1), b'')

    def test_inherited_listener_metadata_is_required_without_fallback_creation(self):
        missing = self.root / "not-created.sock"
        with patch.dict(os.environ, {"LISTEN_PID": "wrong", "LISTEN_FDS": "1"}):
            with self.assertRaisesRegex(TransportError, "LISTENER_UNAVAILABLE"):
                SocketServer.from_systemd(missing, self.endpoint)
        self.assertFalse(missing.exists())

    def test_socket_client_rejects_bad_echo_and_oversized_response(self):
        with patch.object(self.endpoint, "handle", return_value=dict(
                schema_version=1, status="accepted", command_id="wrong",
                command_state="accepted", result={"replayed": False})):
            with self.assertRaisesRegex(TransportError, "TRANSPORT_UNAVAILABLE"):
                self.client.request(self.command.request())
        with patch.object(self.endpoint, "handle", return_value={"large": "x" * MAX_FRAME}):
            response = self.client.request(self.command.request())
        self.assertEqual(response["error"]["code"], "FRAME_TOO_LARGE")
        with self.assertRaisesRegex(TransportError, "COMMAND_NOT_FOUND"):
            self.inbox.get("cmd-1")


if __name__ == "__main__":
    unittest.main()
