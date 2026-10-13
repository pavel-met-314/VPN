from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_quota_worker as fixtures
from app.quota_intents import IntentJournal, SafetyIntents
from app.quota_reader import QuotaSnapshotReader


class SyntheticBroker:
    """Synthetic membership/process evidence; no runtime operation is executed."""
    def __init__(self, safety):
        self.safety = safety
        self.requests = {}
        self.reserve_count = 0
        self.terminated = True
        self.membership = True

    def generation(self, *, deadline):
        return "old-generation"

    def reserve(self, request, *, deadline):
        self.reserve_count += 1
        self.requests[request["action_id"]] = copy.deepcopy(request)

    def get(self, action_id, *, deadline):
        if action_id not in self.requests:
            return {}
        request = self.requests[action_id]
        target = self.safety.journal.get(request["intent_ids"][0])["execution"]["target"]
        now = self.safety.clock()
        membership = dict(
            schema_version=2, verified=self.membership,
            new_connections_state_verified=self.membership, existing_sessions_terminated=False,
            checked_at=now, generation="new-generation", policy=target,
            roles_checked={role: "absent" for role in self.safety.roles})
        termination = dict(
            schema_version=1, **{key: request[key] for key in (
                "action_id", "target_hash", "intent_ids", "old_generation")},
            new_generation="new-generation", checked_at=now,
            old_process_identity_gone=self.terminated, disabled_membership_verified=True,
            policy_verified=True, existing_sessions_terminated=self.terminated,
            roles_checked={role: "absent" for role in self.safety.roles})
        return dict(new_connections=membership, termination=termination)


class IntentFixture:
    def setUp(self):
        self.worker_fixture = fixtures.WorkerTests()
        self.worker_fixture.setUp()
        self.addCleanup(self.worker_fixture.doCleanups)
        self.fixture = self.worker_fixture.fixture
        fixture = self.fixture
        self.journal = IntentJournal(fixture.path, gate=fixture.gate)
        self.safety = SafetyIntents(
            journal=self.journal, store=fixture.store, xui=fixture.fixture.admin,
            policy_store=fixture.fixture.store, accounts={"alice": ("alice-test", "main")},
            clock=self.worker_fixture.clock, expected_roles=("primary", "reserve"),
            monotonic=lambda: 0)
        self.broker = SyntheticBroker(self.safety)
        self.safety.broker = self.broker

    def block(self, reason="manual"):
        self.fixture.store.set_reason("block:" + reason, account="alice", reason=reason,
                                      blocked=True, now_ms=self.fixture.now)

    def finish(self):
        for _ in range(8):
            result = self.safety.step()
            if result["state"] in {"done", "blocked", "superseded"}:
                return result
            self.assertNotEqual(result["state"], "unavailable", result)
        self.fail("intent did not settle")


class IntentTests(IntentFixture, unittest.TestCase):
    def test_disable_preserves_expiry_counters_paid_and_reason(self):
        self.block()
        before = self.fixture.store.snapshot("alice", 1000)
        expiry = self.fixture.fixture.initial_expiry
        self.assertEqual(self.finish()["state"], "done")
        self.fixture.fixture.assert_synced(expiry, False)
        after = self.fixture.store.snapshot("alice", 1000)
        self.assertEqual(after["used_bytes"], before["used_bytes"])
        self.assertEqual(after["valid_at"], before["valid_at"])
        self.assertIn("manual", after["blocked_reasons"])
        self.assertFalse(after["intent_pending"])
        self.assertFalse(self.fixture.fixture.store.get_requires_payment("alice"))
        self.assertEqual(self.broker.reserve_count, 1)

    def test_membership_cannot_settle_termination_intent(self):
        self.block()
        self.broker.terminated = False
        for _ in range(5):
            self.safety.step()
        record = self.journal.active()[0]
        self.assertEqual(record["state"], "awaiting_termination")
        view = QuotaSnapshotReader(self.fixture.path).snapshot("alice", 1000)
        self.assertTrue(view["intent_pending"])
        self.assertTrue(view["apply_pending"])
        self.broker.terminated = True
        self.assertEqual(self.safety.step()["state"], "done")

    def test_stale_only_needs_membership_and_does_not_refresh_observation(self):
        self.fixture.now = 16001
        self.safety.refresh("alice", "late")
        self.broker.terminated = False
        self.assertEqual(self.finish()["state"], "done")
        view = self.fixture.store.snapshot("alice", self.fixture.now)
        self.assertEqual(view["valid_at"], 1000)
        self.assertIn("stale", view["blocked_reasons"])
        record = self.journal.get(1)
        self.assertNotIn("termination_proof", record["execution"])
        proof = record["execution"]["new_connections_proof"]
        self.assertFalse(proof["existing_sessions_terminated"])

    def test_unlimited_does_not_get_stale_intent(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE periods SET limit_bytes=0")
            conn.commit()
        self.fixture.now = 100000
        self.safety.refresh("alice", "unlimited")
        self.assertEqual(self.journal.active(), [])
        self.fixture.fixture.assert_synced(self.fixture.fixture.initial_expiry, True)

    def test_expiry_and_billing_are_latched_idempotently_without_enable(self):
        native = self.safety._native(dict(account="alice"))
        self.fixture.fixture.admin.apply_absolute_target(
            inbound_remark="main", client_email="alice-test", expected=native,
            target=dict(expiry=500, enable=True))
        self.safety.refresh("alice", "expiry-one")
        self.safety.refresh("alice", "expiry-two")
        self.assertEqual(len(self.journal.active()), 1)
        self.assertIn("expiry", self.fixture.store.snapshot("alice", 1000)["blocked_reasons"])
        self.assertEqual(self.finish()["state"], "done")
        self.fixture.fixture.store.set_requires_payment("alice", True)
        native = self.safety._native(dict(account="alice"))
        self.fixture.fixture.admin.apply_absolute_target(
            inbound_remark="main", client_email="alice-test", expected=native,
            target=dict(expiry=0, enable=False))
        self.safety.refresh("alice", "billing")
        self.assertIn("billing", self.fixture.store.snapshot("alice", 1000)["blocked_reasons"])
        self.assertEqual(self.finish()["state"], "done")
        self.assertTrue(self.fixture.fixture.store.get_requires_payment("alice"))

    def test_without_broker_native_disables_but_intent_stays_pending(self):
        self.block()
        self.safety.broker = None
        self.safety.step()
        self.safety.step()
        result = self.safety.step()
        self.assertEqual(result["code"], "BROKER_NOT_CONNECTED")
        self.assertTrue(self.fixture.store.snapshot("alice", 1000)["intent_pending"])
        self.fixture.fixture.assert_synced(self.fixture.fixture.initial_expiry, False)

    def test_cleared_unstarted_reason_supersedes_without_native_mutation(self):
        self.block()
        self.fixture.store.set_reason("clear", account="alice", reason="manual",
                                      blocked=False, now_ms=1000)
        self.assertEqual(self.safety.step()["state"], "superseded")
        self.fixture.fixture.assert_synced(self.fixture.fixture.initial_expiry, True)

    def test_native_drift_and_period_change_block_without_enable(self):
        self.block()
        self.safety.step()
        native = self.safety._native(dict(account="alice"))
        self.fixture.fixture.admin.apply_absolute_target(
            inbound_remark="main", client_email="alice-test", expected=native,
            target=dict(expiry=12345, enable=False))
        self.assertEqual(self.safety.step()["state"], "blocked")
        self.assertTrue(self.fixture.store.snapshot("alice", 1000)["apply_pending"])

    def test_lost_broker_response_never_reserves_second_action(self):
        self.block()
        self.safety.step()
        self.safety.step()
        original = self.broker.reserve
        def lost(request, *, deadline):
            original(request, deadline=deadline)
            raise OSError("PRIVATE_MARKER")
        self.broker.reserve = lost
        with self.assertLogs("app.quota_intents", level="WARNING") as logs:
            self.assertEqual(self.safety.step()["state"], "unavailable")
        self.assertNotIn("PRIVATE_MARKER", " ".join(logs.output))
        self.broker.reserve = original
        self.assertEqual(self.finish()["state"], "done")
        self.assertEqual(self.broker.reserve_count, 1)

    def test_reservation_before_dispatch_crash_only_polls_unknown_outcome(self):
        self.block()
        self.safety.step()
        self.safety.step()
        def crash(stage):
            if stage == "broker_reserved":
                raise RuntimeError("crash")
        with self.assertLogs("app.quota_intents", level="WARNING"):
            self.safety.step(fault=crash)
        for _ in range(3):
            self.assertEqual(self.safety.step()["state"], "awaiting_new_connections")
        self.assertEqual(self.broker.reserve_count, 0)

    def test_new_intent_is_not_covered_by_previous_frozen_proof(self):
        self.block("manual")
        self.finish()
        self.block("expiry")
        self.assertTrue(self.fixture.store.snapshot("alice", 1000)["intent_pending"])
        self.assertEqual(self.finish()["state"], "done")
        self.assertEqual(self.broker.reserve_count, 2)
        self.assertEqual(self.broker.requests["intent:1"]["intent_ids"], [1])
        self.assertEqual(self.broker.requests["intent:2"]["intent_ids"], [2])

    def test_proof_wrong_generation_future_time_roles_or_intents_does_not_settle(self):
        self.block()
        for _ in range(4):
            self.safety.step()
        original = self.broker.get
        for change in (
                {"new_generation": "old-generation"}, {"checked_at": 1001},
                {"intent_ids": [True]}, {"roles_checked": {}}, {"policy_verified": False}):
            def bad(action, *, deadline):
                result = original(action, deadline=deadline)
                result["termination"].update(change)
                return result
            with patch.object(self.broker, "get", side_effect=bad):
                self.assertEqual(self.safety.step()["state"], "awaiting_termination")
        self.assertEqual(self.finish()["state"], "done")

    def test_migration_rollback_preserves_old_pending_and_unknown_version_refused(self):
        self.block()
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("ALTER TABLE intents DROP COLUMN execution")
            conn.execute("DROP TABLE intent_schema")
            conn.commit()
        before = hashlib.sha256(self.fixture.path.read_bytes()).digest()
        def crash():
            raise RuntimeError("migration")
        with self.assertRaises(RuntimeError):
            IntentJournal(self.fixture.path, gate=self.fixture.gate, migration_fault=crash)
        self.assertEqual(hashlib.sha256(self.fixture.path.read_bytes()).digest(), before)
        IntentJournal(self.fixture.path, gate=self.fixture.gate)
        self.assertEqual(self.journal.get(1)["state"], "pending")
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE intent_schema SET version=99")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "UNKNOWN_INTENT_SCHEMA"):
            IntentJournal(self.fixture.path, gate=self.fixture.gate)

    def test_real_process_exit_after_native_commit_replays_disable_only(self):
        self.block()
        self.safety.step()
        fixture = self.fixture
        script = (
            "import os\nfrom pathlib import Path\n"
            "from app.quota_gate import WorkerGate\nfrom app.quota_store import QuotaStore\n"
            "from app.quota_intents import IntentJournal,SafetyIntents\n"
            "from app.xui_admin import XuiAdmin\nfrom app.telegram_store import TelegramStore\n"
            f"gate=WorkerGate(Path({str(fixture.gate.path)!r}))\n"
            f"store=QuotaStore(Path({str(fixture.path)!r}),gate=gate)\n"
            f"journal=IntentJournal(Path({str(fixture.path)!r}),gate=gate)\n"
            "safety=SafetyIntents(journal=journal,store=store,"
            f"xui=XuiAdmin(Path({str(fixture.fixture.path)!r})),"
            f"policy_store=TelegramStore(Path({str(fixture.fixture.store.db_path)!r})),"
            "accounts={'alice':('alice-test','main')},clock=lambda:1000,"
            "expected_roles=('primary','reserve'))\n"
            "safety.step(fault=lambda stage:os._exit(75))\n")
        child = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True,
                               env=dict(os.environ, PYTHONPATH=str(
                                   Path(__file__).resolve().parents[1])), timeout=10)
        self.assertEqual(child.returncode, 75, child.stderr.decode())
        self.assertEqual(self.journal.get(1)["state"], "applying")
        self.fixture.fixture.assert_synced(self.fixture.fixture.initial_expiry, False)
        self.assertEqual(self.finish()["state"], "done")

    def test_corrupted_enable_target_cannot_turn_safety_into_enable(self):
        self.block()
        self.safety.step()
        record = self.journal.get(1)
        record["execution"]["target"]["enable"] = True
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE intents SET execution=? WHERE id=1",
                         (json.dumps(record["execution"]),))
            conn.commit()
        with self.assertLogs("app.quota_intents", level="WARNING"):
            self.assertEqual(self.safety.step()["state"], "unavailable")
        self.assertEqual(self.journal.get(1)["state"], "applying")
        self.assertTrue(self.fixture.store.snapshot("alice", 1000)["apply_pending"])
        self.assertEqual(self.broker.reserve_count, 0)

    def test_period_change_during_broker_proof_cannot_settle_old_intent(self):
        self.block()
        self.safety.step()
        self.safety.step()
        self.safety.step()
        original = self.broker.get
        def changed(action_id, *, deadline):
            result = original(action_id, deadline=deadline)
            with closing(sqlite3.connect(self.fixture.path)) as conn:
                conn.execute("UPDATE accounts SET period='changed'")
                conn.execute("UPDATE periods SET period='changed'")
                conn.commit()
            return result
        with patch.object(self.broker, "get", side_effect=changed):
            self.assertEqual(self.safety.step()["state"], "blocked")
        self.assertTrue(self.fixture.store.snapshot("alice", 1000)["apply_pending"])


if __name__ == "__main__":
    unittest.main()
