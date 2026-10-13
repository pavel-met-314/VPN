import copy
import json
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import test_quota_executor as executor_fixtures
from app.quota_policy import QuotaPolicyFinalizer
from app.telegram_store import TelegramStore, QuotaPolicyConflict


class QuotaPolicyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = executor_fixtures.QuotaExecutorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.fixture.store
        self.adapter = QuotaPolicyFinalizer(self.store, self.fixture.commands,
                                            gate=self.fixture.gate,
                                            accounts={"alice": "alice-test"}, actor_id=1)
        self.fixture.executor.policy = self.adapter

    def prepare(self, action="extend", *, paid=False, actor=1, request=None, command="c"):
        self.store.set_requires_payment("alice", paid)
        native = self.fixture.fixture.admin.capture_target_state(inbound_remark="main", client_email="alice-test")
        return self.fixture.commands.prepare(command, account="alice", email="alice-test", action=action,
                                             days=30 if action in ("extend", "approve_payment") else 0,
                                             current_expiry=native["expiry"], current_enable=native["enable"],
                                             current_paid=paid, native_depleted=native["native_depleted"],
                                             now_ms=1000, actor_id=actor, payment_request_id=request,
                                             source_fingerprint=native["fingerprint"])

    def request(self, owner=1, status="processing", username="alice", email="alice-test"):
        request = self.store.create_payment_request(username=username, client_email=email, chat_id=10)
        if status != "pending":
            self.store.claim_payment_request(request, admin_chat_id=owner)
        if status == "approved":
            self.store.finalize_payment_request(request, from_status="processing", status="approved", admin_chat_id=owner)
        if status == "rejected":
            with self.store._connect() as connection:
                connection.execute("UPDATE payment_requests SET status='rejected' WHERE id=?", (request,))
                connection.commit()
        return request

    def receipts(self):
        with self.store._connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM quota_policy_receipts").fetchone()[0]

    def test_real_finalizer_confirmed_and_receipt_replay(self):
        prepared = self.prepare()
        result = self.fixture.run_command()
        self.assertEqual(result["state"], "confirmed")
        self.assertTrue(self.store.get_requires_payment("alice"))
        self.assertEqual(self.receipts(), 1)
        proof = self.store.finalize_quota_policy(prepared)
        self.assertEqual(proof, result["execution"]["policy_proof"])
        altered = copy.deepcopy(prepared)
        altered["actor_id"] = 2
        with self.assertRaises(QuotaPolicyConflict):
            self.store.finalize_quota_policy(altered)

    def test_approval_preserves_free_and_paid_modes(self):
        request = self.request()
        prepared = self.prepare("approve_payment", request=request)
        self.assertFalse(prepared["target"]["paid"])
        self.assertEqual(self.fixture.run_command()["state"], "confirmed")
        self.assertFalse(self.store.get_requires_payment("alice"))
        self.assertEqual(self.store.get_payment_request(request).status, "approved")
        second = self.request()
        prepared = self.prepare("approve_payment", paid=True, request=second, command="second")
        self.assertTrue(prepared["target"]["paid"])
        self.assertEqual(self.fixture.run_command("second")["state"], "confirmed")
        self.assertTrue(self.store.get_requires_payment("alice"))

    def test_policy_actions(self):
        for action, source, target in (("require_payment", False, True),
                                       ("set_free", True, False), ("disable", False, False)):
            with self.subTest(action=action):
                prepared = self.prepare(action, paid=source, command=action)
                result = self.fixture.run_command(action)
                self.assertEqual(result["state"], "confirmed")
                self.assertEqual(self.store.get_requires_payment("alice"), target)
                self.assertEqual(prepared["target"]["paid"], target)

    def test_wrong_owner_account_and_closed_requests_are_rejected(self):
        for kind in ("owner", "account", "email", "pending", "approved", "rejected"):
            with self.subTest(kind=kind):
                # Independent store request per iteration, preserving fixture cleanup.
                with self.store._connect() as connection:
                    connection.execute("DELETE FROM payment_requests")
                    connection.commit()
                request = self.request(owner=2 if kind == "owner" else 1,
                                       username="bob" if kind == "account" else "alice",
                                       email="other" if kind == "email" else "alice-test",
                                       status=kind if kind in ("pending", "approved", "rejected") else "processing")
                command = dict(command_id=kind, account="alice", email="alice-test", actor_id=1,
                               action="approve_payment", payment_request_id=request,
                               source={"paid": False}, target={"paid": False})
                with self.assertRaises(QuotaPolicyConflict):
                    self.store.finalize_quota_policy(command)
                self.assertEqual(self.receipts(), 0)

    def test_drift_before_and_after_receipt_is_not_ignored(self):
        prepared = self.prepare()
        self.store.set_requires_payment("alice", True)  # coincides with target, no receipt
        with self.assertRaises(QuotaPolicyConflict):
            self.fixture.run_command()
        self.assertEqual(self.fixture.commands.get("c")["state"], "awaiting_policy")
        self.assertEqual(self.receipts(), 0)
        self.store.set_requires_payment("alice", False)
        self.fixture.run_command()
        self.store.set_requires_payment("alice", False)
        with self.assertRaises(QuotaPolicyConflict):
            self.store.finalize_quota_policy(prepared)

    def test_second_command_cannot_finalize_same_request(self):
        request = self.request()
        prepared = self.prepare("approve_payment", request=request)
        self.fixture.run_command()
        altered = copy.deepcopy(prepared)
        altered["command_id"] = "second"
        with self.assertRaises(QuotaPolicyConflict):
            self.store.finalize_quota_policy(altered)
        self.assertEqual(self.receipts(), 1)

    def test_concurrent_same_command_and_receipt_conflict(self):
        prepared = self.prepare()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.store.finalize_quota_policy(prepared), range(6)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(self.receipts(), 1)
        wrong = copy.deepcopy(prepared)
        wrong["email"] = "other"
        with self.assertRaises(QuotaPolicyConflict):
            self.store.finalize_quota_policy(wrong)

    def test_concurrent_different_commands_for_one_request_allow_one(self):
        request = self.request()
        prepared = self.prepare("approve_payment", request=request)
        def attempt(index):
            command = copy.deepcopy(prepared)
            command["command_id"] = str(index)
            try:
                self.store.finalize_quota_policy(command)
                return "verified"
            except QuotaPolicyConflict:
                return "conflict"
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(attempt, range(5)))
        self.assertEqual(results.count("verified"), 1)
        self.assertEqual(results.count("conflict"), 4)
        self.assertEqual(self.receipts(), 1)

    def test_crash_during_policy_change_rolls_back_mode_and_receipt(self):
        prepared = self.prepare()
        path = self.fixture.root / "command.json"
        path.write_text(json.dumps(prepared), encoding="utf-8")
        code = '''
import json,os,sys
from pathlib import Path
from app.telegram_store import TelegramStore
s=TelegramStore(Path(sys.argv[1]))
s.finalize_quota_policy(json.loads(Path(sys.argv[2]).read_text(encoding='utf-8')),fault=lambda:os._exit(23))
'''
        result = subprocess.run([sys.executable, "-c", code, str(self.store.db_path), str(path)], capture_output=True)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertFalse(self.store.get_requires_payment("alice"))
        self.assertEqual(self.receipts(), 0)

    def test_safety_downgrade_after_receipt_preserves_financial_replay(self):
        self.prepare()
        calls = 0
        def proof(prepared, execution):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.fixture.store.set_reason("manual", account="alice", reason="manual", blocked=True, now_ms=1000)
            return self.fixture.proof(prepared, execution)
        self.fixture.runtime.side_effect = proof
        result = self.fixture.run_command()
        self.assertEqual(result["state"], "confirmed")
        self.assertFalse(result["execution"]["target"]["enable"])
        self.assertEqual(self.receipts(), 1)

    def test_adapter_requires_trusted_mapping_and_journal_stage(self):
        prepared = self.prepare(actor=2)
        with self.assertRaises(QuotaPolicyConflict):
            self.fixture.run_command()
        self.assertEqual(self.receipts(), 0)
        prepared["actor_id"] = 1
        with self.assertRaises(QuotaPolicyConflict):
            self.adapter(prepared, self.fixture.commands.get("c")["execution"])

    def test_quota_and_manual_remain_after_payment(self):
        self.prepare()
        self.fixture.store.set_reason("manual", account="alice", reason="manual", blocked=True, now_ms=1000)
        self.fixture.store.observe("full", account="alice", node="one", generation="g",
                                   counters={"uplink": 90, "downlink": 0}, observed_ms=1000)
        result = self.fixture.run_command()
        self.assertEqual(result["state"], "confirmed")
        self.assertFalse(result["execution"]["target"]["enable"])
        self.assertEqual(self.fixture.store.snapshot("alice", 1000)["blocked_reasons"], ["manual", "quota"])
        self.assertTrue(self.store.get_requires_payment("alice"))

    def test_crash_before_after_policy_commit_and_executor_resume(self):
        request = self.request()
        prepared = self.prepare("approve_payment", paid=True, request=request)
        # Reach awaiting_policy through the real executor with an unavailable policy.
        self.fixture.executor.policy = lambda p, e: None
        self.fixture.run_command()
        self.fixture.executor.policy = self.adapter
        path = self.fixture.root / "command.json"
        path.write_text(json.dumps(prepared), encoding="utf-8")
        code = '''
import json,os,sys
from pathlib import Path
from app.telegram_store import TelegramStore
s=TelegramStore(Path(sys.argv[1]))
c=json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
s.finalize_quota_policy(c,fault=(lambda:os._exit(23)) if sys.argv[3]=='before' else None)
os._exit(24)
'''
        before = subprocess.run([sys.executable, "-c", code, str(self.store.db_path), str(path), "before"], capture_output=True)
        self.assertEqual(before.returncode, 23, before.stderr)
        self.assertEqual(self.receipts(), 0)
        self.assertEqual(self.store.get_payment_request(request).status, "processing")
        after = subprocess.run([sys.executable, "-c", code, str(self.store.db_path), str(path), "after"], capture_output=True)
        self.assertEqual(after.returncode, 24, after.stderr)
        self.assertEqual(self.store.get_payment_request(request).status, "approved")
        self.assertEqual(self.receipts(), 1)
        self.assertEqual(self.fixture.run_command()["state"], "confirmed")
        self.fixture.fixture.assert_synced(prepared["target"]["expiry"], True)

    def test_old_retry_without_actor_remains_readable_but_not_finalizable(self):
        prepared = self.fixture.commands.prepare("old", account="alice", email="alice-test", action="extend",
                    current_expiry=2000, current_enable=True, current_paid=False, native_depleted=False,
                    now_ms=1000, days=30)
        with closing(sqlite3.connect(self.fixture.path)) as connection:
            payload = json.loads(connection.execute("SELECT payload FROM commands WHERE id='old'").fetchone()[0])
            payload.pop("actor_id")
            connection.execute("UPDATE commands SET payload=? WHERE id='old'", (json.dumps(payload),))
            connection.commit()
        replay = self.fixture.commands.prepare("old", account="alice", email="alice-test", action="extend",
                    current_expiry=9000, current_enable=False, current_paid=True, native_depleted=False,
                    now_ms=9000, days=30)
        self.assertEqual(replay, prepared)
        with self.assertRaises(ValueError):
            self.store.finalize_quota_policy(prepared)


if __name__ == "__main__":
    unittest.main()
