from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from types import SimpleNamespace

import test_quota_worker as worker_fixtures
from app.quota_executor import QuotaExecutor
from app.quota_finance import PaymentOwnershipConflict, QuotaFinance
from app.quota_policy import QuotaPolicyFinalizer
from app.quota_transport import Command, Principal
from app.quota_worker import ExecutorBackend, InboxWorker
from app.telegram_store import QuotaPolicyConflict


class FinanceTests(unittest.TestCase):
    def setUp(self):
        self.worker_fixture = worker_fixtures.WorkerTests()
        self.worker_fixture.setUp()
        self.addCleanup(self.worker_fixture.doCleanups)
        worker = self.worker_fixture
        self.fixture = worker.fixture
        self.bot = self.fixture.fixture.store
        self.finance = QuotaFinance(self.bot)
        self.backend = ExecutorBackend(
            self.fixture.commands, accounts={"alice": ("alice-test", "main")},
            xui=self.fixture.fixture.admin, policy_store=self.bot, clock=worker.clock,
            executor_factory=worker.executor, typed_executor_factory=self.executor,
            finance=self.finance)
        worker.backend = self.backend
        worker.worker = InboxWorker(worker.inbox, worker.authorization, self.backend)

    def executor(self, principal):
        fixture = self.fixture
        return QuotaExecutor(
            fixture.commands, fixture.store, fixture.fixture.admin, gate=fixture.gate,
            runtime_verifier=fixture.runtime, clock=self.worker_fixture.clock,
            expected_roles=("primary", "reserve"), policy_finalizer=QuotaPolicyFinalizer(
                self.bot, fixture.commands, gate=fixture.gate,
                accounts={"alice": "alice-test"}, principal=principal))

    def approval(self, identifier="payment"):
        request_id = self.bot.create_payment_request(
            username="alice", client_email="alice-test", chat_id=10)
        return Command(identifier, "alice", "approve_payment",
                       Principal("telegram_admin", 1), 30, request_id)

    def test_typed_html_financial_receipt_has_no_numeric_actor(self):
        command = Command("html", "alice", "require_payment", Principal("portal_admin", "owner"))
        self.worker_fixture.submit(command)
        self.assertEqual(self.worker_fixture.finish().state, "completed")
        prepared = self.fixture.commands.get("html")["prepared"]
        self.assertEqual(prepared["principal"], command.principal.to_dict())
        self.assertNotIn("actor_id", prepared)
        self.assertTrue(self.bot.get_requires_payment("alice"))
        with self.bot._connect() as conn:
            payload = json.loads(conn.execute(
                "SELECT payload FROM quota_policy_receipts WHERE command_id='html'").fetchone()[0])
        self.assertNotIn("actor_id", payload)
        self.assertEqual(payload["principal"], command.principal.to_dict())
        self.assertEqual(self.bot.finalize_quota_policy(prepared)["paid"], True)

    def test_approval_preserves_free_and_paid_policy_with_command_owned_receipt(self):
        for paid in (False, True):
            self.bot.set_requires_payment("alice", paid)
            command = self.approval("paid" if paid else "free")
            self.worker_fixture.submit(command)
            self.assertEqual(self.worker_fixture.finish().state, "completed")
            self.assertEqual(self.bot.get_requires_payment("alice"), paid)
            request = self.bot.get_payment_request(command.payment_request_id)
            self.assertEqual(request.status, "approved")
            self.assertEqual(request.admin_chat_id, 1)
            prepared = self.fixture.commands.get(command.command_id)["prepared"]
            self.assertEqual(self.bot.finalize_quota_policy(prepared)["paid"], paid)

    def test_claim_identity_rejects_other_command_same_admin_and_other_principal(self):
        command = self.approval()
        self.finance.claim(command, "alice-test")
        for other in (
                Command("other", "alice", "approve_payment", command.principal, 30,
                        command.payment_request_id),
                Command("payment", "alice", "approve_payment", Principal("telegram_admin", 2),
                        30, command.payment_request_id),
                Command("payment", "alice", "approve_payment", command.principal, 31,
                        command.payment_request_id)):
            with self.assertRaises(PaymentOwnershipConflict):
                self.finance.claim(other, "alice-test")
        self.finance.claim(command, "alice-test")
        self.assertEqual(self.bot.get_payment_request(
            command.payment_request_id).status, "processing")

    def test_legacy_processing_claim_is_not_adopted_even_by_same_admin(self):
        command = self.approval()
        self.bot.claim_payment_request(command.payment_request_id, admin_chat_id=1)
        with self.assertRaisesRegex(PaymentOwnershipConflict, "PAYMENT_NOT_AVAILABLE"):
            self.finance.claim(command, "alice-test")
        with self.bot._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM quota_payment_claims").fetchone()[0]
            self.assertEqual(count, 0)

    def test_legacy_release_finalize_resolve_cannot_mutate_command_owned_request(self):
        command = self.approval()
        self.finance.claim(command, "alice-test")
        self.assertFalse(self.bot.release_payment_request(
            command.payment_request_id, admin_chat_id=1))
        self.assertFalse(self.bot.finalize_payment_request(
            command.payment_request_id, from_status="processing", status="approved",
            admin_chat_id=1))
        self.assertFalse(self.bot.resolve_payment_request(
            command.payment_request_id, status="rejected", admin_chat_id=1))
        prepared = dict(command_id="legacy", account="alice", email="alice-test", actor_id=1,
                        action="approve_payment", payment_request_id=command.payment_request_id,
                        source={"paid": False}, target={"paid": False})
        with self.assertRaisesRegex(QuotaPolicyConflict, "PAYMENT_OWNED_BY_COMMAND"):
            self.bot.finalize_quota_policy(prepared)
        self.assertEqual(self.bot.get_payment_request(
            command.payment_request_id).status, "processing")

    def test_real_process_claim_commit_boundary_and_recovery(self):
        command = self.approval()
        stages = (("before_commit", "pending"), ("after_commit", "processing"))
        for stage, expected_status in stages:
            script = (
                "import os\nfrom pathlib import Path\n"
                "from app.telegram_store import TelegramStore\n"
                "from app.quota_finance import QuotaFinance\n"
                "from app.quota_transport import Command\n"
                f"store=TelegramStore(Path({str(self.bot.db_path)!r}))\n"
                f"command=Command.from_dict({command.to_dict()!r})\n"
                "QuotaFinance(store).claim(command,'alice-test',"
                f"fault=lambda stage:os._exit(73) if stage=={stage!r} else None)\n"
            )
            child = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True,
                                   env=dict(os.environ, PYTHONPATH=str(
                                       Path(__file__).resolve().parents[1])), timeout=10)
            self.assertEqual(child.returncode, 73, child.stderr.decode())
            self.assertEqual(self.bot.get_payment_request(command.payment_request_id).status,
                             expected_status)
        self.worker_fixture.submit(command)
        self.assertEqual(self.worker_fixture.finish().state, "completed")
        self.assertEqual(self.bot.get_payment_request(
            command.payment_request_id).status, "approved")

    def test_claim_survives_preparation_failure_and_same_command_resumes(self):
        command = self.approval()
        self.worker_fixture.submit(command)
        self.worker_fixture.worker.tick()
        original = self.backend.xui.capture_target_state
        self.backend.xui.capture_target_state = lambda **kwargs: (_ for _ in ()).throw(OSError())
        with self.assertLogs("app.quota_worker", level="WARNING"):
            self.assertEqual(self.worker_fixture.worker.tick().state, "unavailable")
        self.backend.xui.capture_target_state = original
        self.assertEqual(self.bot.get_payment_request(
            command.payment_request_id).status, "processing")
        self.assertEqual(self.worker_fixture.finish().state, "completed")

    def test_typed_policy_fault_rolls_back_and_lost_commit_replays_receipt(self):
        command = self.approval()
        self.worker_fixture.submit(command)
        self.worker_fixture.worker.tick()
        self.worker_fixture.worker.tick()
        prepared = self.fixture.commands.get(command.command_id)["prepared"]
        def fault():
            raise RuntimeError("before commit")
        with self.assertRaises(RuntimeError):
            self.bot.finalize_quota_policy(prepared, fault=fault)
        self.assertEqual(self.bot.get_payment_request(
            command.payment_request_id).status, "processing")
        proof = self.bot.finalize_quota_policy(prepared)
        self.assertEqual(self.bot.finalize_quota_policy(prepared), proof)
        self.assertEqual(self.worker_fixture.finish().state, "completed")
        with self.bot._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM quota_policy_receipts").fetchone()[0]
            self.assertEqual(count, 1)

    def test_financial_schema_unknown_refused_and_initialization_rolls_back(self):
        command = self.approval()
        with self.bot._connect() as conn:
            conn.execute("UPDATE quota_financial_schema SET version=99")
            conn.commit()
        before = hashlib.sha256(self.bot.db_path.read_bytes()).digest()
        with self.assertRaisesRegex(ValueError, "UNKNOWN_FINANCIAL_SCHEMA"):
            QuotaFinance(self.bot)
        with self.assertRaisesRegex(ValueError, "UNKNOWN_FINANCIAL_SCHEMA"):
            self.finance.claim(command, "alice-test")
        self.assertEqual(hashlib.sha256(self.bot.db_path.read_bytes()).digest(), before)
        with self.bot._connect() as conn:
            conn.execute("DROP TABLE quota_financial_schema")
            conn.execute("DROP TABLE quota_payment_claims")
            conn.commit()
        def fault():
            raise RuntimeError("migration crash")
        with self.assertRaises(RuntimeError):
            QuotaFinance(self.bot, migration_fault=fault)
        with self.bot._connect() as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master "
                                           "WHERE name='quota_payment_claims'").fetchone())

    def test_missing_financial_database_is_not_created(self):
        missing = self.fixture.root / "missing-bot.db"
        with self.assertRaises(sqlite3.Error):
            QuotaFinance(SimpleNamespace(db_path=missing))
        self.assertFalse(missing.exists())

    def test_numeric_receipt_bytes_survive_typed_schema_and_old_replay(self):
        self.fixture.prepare("legacy")
        self.fixture.executor.policy = QuotaPolicyFinalizer(
            self.bot, self.fixture.commands, gate=self.fixture.gate,
            accounts={"alice": "alice-test"}, actor_id=1)
        self.assertEqual(self.fixture.run_command("legacy")["state"], "confirmed")
        prepared = self.fixture.commands.get("legacy")["prepared"]
        with self.bot._connect() as conn:
            before = tuple(conn.execute("SELECT * FROM quota_policy_receipts").fetchone())
        QuotaFinance(self.bot)
        self.bot.finalize_quota_policy(prepared)
        with self.bot._connect() as conn:
            after = tuple(conn.execute("SELECT * FROM quota_policy_receipts").fetchone())
            self.assertEqual(after, before)
        self.assertIn("actor_id", prepared)
        self.assertNotIn("principal", prepared)

    def test_competing_command_claims_commit_one_owner(self):
        command = self.approval()
        other = Command("other", "alice", "approve_payment", command.principal,
                        30, command.payment_request_id)
        def attempt(candidate):
            try:
                self.finance.claim(candidate, "alice-test")
                return candidate.command_id
            except PaymentOwnershipConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (command, other)))
        self.assertEqual(sum(result is not None for result in results), 1)
        with self.bot._connect() as conn:
            row = conn.execute("SELECT command_id FROM quota_payment_claims").fetchone()
        self.assertIn(row[0], results)

    def test_changed_principal_conflicts_and_mixed_actor_format_is_rejected(self):
        command = Command("html", "alice", "set_free", Principal("portal_admin", "owner"))
        self.worker_fixture.submit(command)
        self.worker_fixture.finish()
        prepared = self.fixture.commands.get("html")["prepared"]
        changed = copy.deepcopy(prepared)
        changed["principal"]["subject"] = "another-admin"
        with self.assertRaisesRegex(QuotaPolicyConflict, "POLICY_RECEIPT_CONFLICT"):
            self.bot.finalize_quota_policy(changed)
        changed = dict(prepared, actor_id=1)
        with self.assertRaisesRegex(ValueError, "TRUSTED_PRINCIPAL_REQUIRED"):
            self.bot.finalize_quota_policy(changed)
        with self.assertRaisesRegex(ValueError, "INVALID_PRINCIPAL"):
            self.fixture.commands.prepare(
                "mixed", account="alice", email="alice-test", action="disable",
                actor_id=1, principal=command.principal, current_expiry=0,
                current_enable=False, current_paid=False, native_depleted=False, now_ms=1000)

    def test_real_process_policy_commit_boundary_resumes_worker(self):
        command = self.approval()
        self.worker_fixture.submit(command)
        self.worker_fixture.worker.tick()
        self.worker_fixture.worker.tick()
        prepared = self.fixture.commands.get(command.command_id)["prepared"]
        for before, expected in ((True, "processing"), (False, "approved")):
            script = (
                "import os\nfrom pathlib import Path\n"
                "from app.telegram_store import TelegramStore\n"
                f"store=TelegramStore(Path({str(self.bot.db_path)!r}))\n"
                f"command={prepared!r}\n"
                + ("store.finalize_quota_policy(command,fault=lambda:os._exit(74))\n"
                   if before else "store.finalize_quota_policy(command)\nos._exit(74)\n")
            )
            child = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True,
                                   env=dict(os.environ, PYTHONPATH=str(
                                       Path(__file__).resolve().parents[1])), timeout=10)
            self.assertEqual(child.returncode, 74, child.stderr.decode())
            request = self.bot.get_payment_request(command.payment_request_id)
            self.assertEqual(request.status, expected)
        self.assertEqual(self.worker_fixture.finish().state, "completed")
        with self.bot._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM quota_policy_receipts").fetchone()[0]
            self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
