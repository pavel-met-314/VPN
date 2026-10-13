from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import unittest

import test_quota_executor as executor_fixtures
from app.quota_executor import QuotaExecutor
from app.quota_gate import WorkerGate
from app.quota_policy import QuotaPolicyFinalizer
from app.quota_transport import (
    Authorization, Command, CommandEndpoint, Inbox, Principal, TransportError,
    validate_response,
)
from app.quota_worker import ExecutorBackend, InboxWorker


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = executor_fixtures.QuotaExecutorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        fixture = self.fixture
        self.clock = lambda: fixture.now
        self.inbox = Inbox(fixture.path, gate=fixture.gate, clock=self.clock)
        self.authorization = Authorization(
            peer_uids=frozenset({1000}), accounts=frozenset({"alice"}),
            telegram_admin_ids=frozenset({1}), portal_admin_names=frozenset({"owner"}),
        )
        self.endpoint = CommandEndpoint(self.inbox, self.authorization)
        self.backend = ExecutorBackend(
            fixture.commands, accounts={"alice": ("alice-test", "main")},
            xui=fixture.fixture.admin, policy_store=fixture.fixture.store,
            clock=self.clock, executor_factory=self.executor,
        )
        self.worker = InboxWorker(self.inbox, self.authorization, self.backend)
        self.command = Command("work", "alice", "extend",
                               Principal("telegram_admin", 1), 30)

    def executor(self, actor):
        fixture = self.fixture
        return QuotaExecutor(
            fixture.commands, fixture.store, fixture.fixture.admin, gate=fixture.gate,
            runtime_verifier=fixture.runtime, clock=self.clock,
            expected_roles=("primary", "reserve"), policy_finalizer=QuotaPolicyFinalizer(
                fixture.fixture.store, fixture.commands, gate=fixture.gate,
                accounts={"alice": "alice-test"}, actor_id=actor),
        )

    def submit(self, command=None):
        response = self.endpoint.handle((command or self.command).request(), peer_uid=1000)
        self.assertEqual(response["status"], "accepted")

    def finish(self):
        for _ in range(8):
            result = self.worker.tick()
            if result.state in {"completed", "blocked"}:
                return result
            self.assertIsNone(result.code, result)
        self.fail("worker did not reach terminal state")

    def test_real_executor_stages_receipt_and_sanitized_completion(self):
        self.submit()
        before = self.fixture.fixture.initial_expiry
        self.assertEqual(self.worker.tick().state, "preparing")
        self.assertEqual(self.worker.tick().state, "executing")
        self.assertEqual(self.fixture.commands.get("work")["state"], "prepared")
        self.assertEqual(self.worker.tick().state, "executing")
        self.assertEqual(self.fixture.commands.get("work")["state"], "awaiting_runtime")
        self.assertEqual(self.worker.tick().state, "executing")
        self.assertEqual(self.fixture.commands.get("work")["state"], "awaiting_policy")
        self.assertEqual(self.worker.tick().state, "completed")
        self.fixture.fixture.assert_synced(before + 30 * 86400000, True)
        request = dict(schema_version=1, operation="get", command_id="work")
        response = self.endpoint.handle(request, peer_uid=1000)
        validate_response(response, request)
        self.assertEqual(response, dict(schema_version=1, status="completed",
                                       command_id="work", command_state="completed"))
        self.assertFalse(self.inbox.snapshot("alice")["apply_pending"])
        self.assertEqual(self.inbox.snapshot("alice")["access_state"], "unknown")
        self.submit()  # Same id replays terminal receipt without rescheduling.
        self.assertEqual(self.worker.tick().state, "idle")
        with self.fixture.fixture.store._connect() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM quota_policy_receipts").fetchone()[0], 1)

    def test_completed_releases_account_and_active_capacity(self):
        self.inbox.max_pending = 1
        self.submit()
        self.finish()
        self.submit(Command("next", "alice", "disable", self.command.principal))
        self.assertEqual(self.finish().state, "completed")
        self.assertFalse(self.fixture.commands.get("next")["execution"]["target"]["enable"])

    def test_real_actions_use_existing_financial_policy(self):
        for action, paid in (("require_payment", True), ("set_free", False),
                             ("disable", False)):
            self.submit(Command(action, "alice", action, self.command.principal))
            self.assertEqual(self.finish().state, "completed")
            self.assertEqual(self.fixture.fixture.store.get_requires_payment("alice"), paid)

    def test_recovery_after_prepare_commit_reuses_original_absolute_target(self):
        self.submit()
        self.worker.tick()
        def fault(stage):
            if stage == "prepared":
                raise RuntimeError("PRIVATE_MARKER")
        with self.assertLogs("app.quota_worker", level="WARNING") as logs:
            result = self.worker.tick(fault=fault)
        self.assertEqual(result.code, "WORKER_UNAVAILABLE")
        self.assertNotIn("PRIVATE_MARKER", " ".join(logs.output))
        prepared = self.fixture.commands.get("work")["prepared"]
        self.assertEqual(self.inbox.get("work").state, "preparing")
        self.fixture.now = 2000
        self.worker = InboxWorker(self.inbox, self.authorization, self.backend)
        self.assertEqual(self.finish().state, "completed")
        self.assertEqual(self.fixture.commands.get("work")["prepared"], prepared)

    def test_real_process_exit_after_preparation_preserves_target(self):
        self.submit()
        self.worker.tick()
        fixture = self.fixture
        code = (
            "import os\nfrom pathlib import Path\n"
            "from app.quota_gate import WorkerGate\n"
            "from app.quota_commands import QuotaCommands\n"
            "from app.quota_transport import Inbox,Authorization\n"
            "from app.quota_worker import ExecutorBackend,InboxWorker\n"
            "from app.xui_admin import XuiAdmin\n"
            "from app.telegram_store import TelegramStore\n"
            f"gate=WorkerGate(Path({str(fixture.gate.path)!r}))\n"
            f"commands=QuotaCommands(Path({str(fixture.path)!r}),gate=gate)\n"
            f"inbox=Inbox(Path({str(fixture.path)!r}),gate=gate,clock=lambda:1000)\n"
            "auth=Authorization(peer_uids=frozenset({1000}),accounts=frozenset({'alice'}),"
            "telegram_admin_ids=frozenset({1}),portal_admin_names=frozenset())\n"
            "backend=ExecutorBackend(commands,accounts={'alice':('alice-test','main')},"
            f"xui=XuiAdmin(Path({str(fixture.fixture.path)!r})),"
            f"policy_store=TelegramStore(Path({str(fixture.fixture.store.db_path)!r})),"
            "clock=lambda:1000,executor_factory=lambda actor:None)\n"
            "InboxWorker(inbox,auth,backend).tick(fault=lambda stage:os._exit(71))\n"
        )
        child = subprocess.run([sys.executable, "-B", "-c", code],
                               env=dict(os.environ, PYTHONPATH=str(
                                   Path(__file__).resolve().parents[1])),
                               capture_output=True, timeout=10)
        self.assertEqual(child.returncode, 71, child.stderr.decode())
        prepared = fixture.commands.get("work")["prepared"]
        self.assertEqual(self.inbox.get("work").state, "preparing")
        self.assertEqual(self.finish().state, "completed")
        self.assertEqual(fixture.commands.get("work")["prepared"], prepared)

    def test_executor_confirmation_lost_before_inbox_terminal_is_recovered(self):
        self.submit()
        self.worker.tick()
        self.worker.tick()
        self.worker.tick()
        self.worker.tick()
        def fault(stage):
            if stage == "executed":
                raise RuntimeError("lost confirmation")
        with self.assertLogs("app.quota_worker", level="WARNING"):
            self.assertEqual(self.worker.tick(fault=fault).state, "unavailable")
        self.assertEqual(self.fixture.commands.get("work")["state"], "confirmed")
        self.assertEqual(self.inbox.get("work").state, "executing")
        self.assertEqual(self.worker.tick().state, "completed")

    def test_blocked_executor_keeps_account_busy_and_does_not_report_completed(self):
        self.submit()
        self.worker.tick()
        self.worker.tick()
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE accounts SET period='other'")
            conn.commit()
        self.assertEqual(self.worker.tick().state, "blocked")
        request = dict(schema_version=1, operation="get", command_id="work")
        response = self.endpoint.handle(request, peer_uid=1000)
        validate_response(response, request)
        self.assertEqual(response["status"], "blocked")
        self.assertNotIn("execution", response)
        self.assertEqual(self.worker.tick().state, "idle")
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE accounts SET period='p'")
            conn.commit()
        with self.assertRaisesRegex(TransportError, "ACCOUNT_COMMAND_BUSY"):
            self.inbox.submit(Command("next", "alice", "disable", self.command.principal))

    def test_unsupported_typed_actions_do_not_write_commands_or_claim_payment(self):
        for command in (
                Command("html", "alice", "set_free", Principal("portal_admin", "owner")),
                Command("cron", "alice", "expiry_reconcile", Principal("system", "billing_cron")),
                Command("approve", "alice", "approve_payment", self.command.principal, 30, 1)):
            with self.subTest(command=command):
                self.submit(command)
                self.assertEqual(self.worker.tick().code, "ADAPTER_NOT_CONNECTED")
                self.assertEqual(self.inbox.get(command.command_id).state, "accepted")
                with self.assertRaises(LookupError):
                    self.fixture.commands.get(command.command_id)
                # Dispose only synthetic fixture row for next independent case.
                with closing(sqlite3.connect(self.fixture.path)) as conn:
                    conn.execute("DELETE FROM quota_inbox")
                    conn.commit()

    def test_reauthorization_and_busy_gate_fail_closed(self):
        self.submit()
        self.authorization.telegram_ids = frozenset()
        self.assertEqual(self.worker.tick().code, "ACTOR_FORBIDDEN")
        self.assertEqual(self.inbox.get("work").state, "accepted")
        results = []
        with self.fixture.gate.hold():
            thread = threading.Thread(target=lambda: results.append(self.worker.tick()))
            thread.start()
            thread.join(2)
        self.assertEqual(results[0].code, "WORKER_BUSY")

    def test_legacy_command_id_cannot_be_adopted_by_fresh_inbox(self):
        self.fixture.prepare("work")
        response = self.endpoint.handle(self.command.request(), peer_uid=1000)
        self.assertEqual(response["status"], "conflict")
        self.assertEqual(self.inbox.pending(), [])

    def test_v1_migration_preserves_bytes_and_rolls_back_on_crash(self):
        self.submit()
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            row = conn.execute("SELECT * FROM quota_inbox").fetchone()
            conn.executescript("""
                DROP TABLE quota_inbox;
                CREATE TABLE quota_inbox (
                    command_id TEXT PRIMARY KEY, account TEXT NOT NULL,
                    payload TEXT NOT NULL, state TEXT NOT NULL CHECK(state='accepted'),
                    accepted_at_ms INTEGER NOT NULL);
                CREATE UNIQUE INDEX quota_inbox_account ON quota_inbox(account);
                UPDATE quota_inbox_schema SET version=1;
            """)
            conn.execute("INSERT INTO quota_inbox VALUES(?,?,?,?,?)", row)
            conn.commit()
        before = hashlib.sha256(self.fixture.path.read_bytes()).digest()
        def fault():
            raise RuntimeError("crash")
        with self.assertRaises(RuntimeError):
            Inbox(self.fixture.path, gate=self.fixture.gate, initialization_fault=fault)
        self.assertEqual(hashlib.sha256(self.fixture.path.read_bytes()).digest(), before)
        Inbox(self.fixture.path, gate=self.fixture.gate)
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM quota_inbox").fetchone(), row)
            version = conn.execute("SELECT version FROM quota_inbox_schema").fetchone()
            self.assertEqual(version, (2,))

    def test_invalid_transitions_and_wrong_composition_fail_closed(self):
        self.submit()
        with self.assertRaisesRegex(TransportError, "INVALID_INBOX_TRANSITION"):
            self.inbox.transition("work", "accepted", "completed")
        self.backend.gate = WorkerGate(self.fixture.root / "other.lock")
        with self.assertRaisesRegex(ValueError, "SHARED_WORKER_LEDGER_REQUIRED"):
            InboxWorker(self.inbox, self.authorization, self.backend)

    def test_waiting_account_does_not_starve_other_account(self):
        self.fixture.store.migrate(
            "bob", account="bob", node="one", period="p", generation="g",
            legacy_bytes=0, limit_bytes=100, counters={"uplink": 0, "downlink": 0},
            legacy_read_ms=1000, raw_read_ms=1000)
        self.authorization.accounts = frozenset({"alice", "bob"})
        self.submit(Command("unsupported", "alice", "set_free",
                            Principal("portal_admin", "owner")))
        self.submit(Command("supported", "bob", "disable", self.command.principal))
        self.backend.accounts["bob"] = ("bob-test", "main")
        self.assertEqual(self.worker.tick().command_id, "supported")
        self.assertEqual(self.worker.tick().code, "ADAPTER_NOT_CONNECTED")
        self.assertEqual(self.worker.tick().command_id, "supported")
        # bob target is absent: safe preparation failure is retried without
        # keeping the gate across later scheduler calls.
        self.assertEqual(self.inbox.get("supported").state, "preparing")

    def test_worker_releases_gate_between_executor_stages(self):
        self.submit()
        for _ in range(4):
            self.worker.tick()
            with WorkerGate(self.fixture.gate.path).hold():
                pass
        self.assertEqual(self.inbox.get("work").state, "executing")


if __name__ == "__main__":
    unittest.main()
