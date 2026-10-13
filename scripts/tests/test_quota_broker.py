from contextlib import closing, redirect_stdout
import copy
import hashlib
import importlib.machinery
import importlib.util
import io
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
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[1] / "family-quota-broker"
loader = importlib.machinery.SourceFileLoader("quota_broker", str(path))
spec = importlib.util.spec_from_loader(loader.name, loader)
broker_module = importlib.util.module_from_spec(spec)
loader.exec_module(broker_module)


class SyntheticRuntime:
    """No Xray/systemctl operation; exact proof/provider boundary under test."""
    def __init__(self, target):
        self.target = copy.deepcopy(target)
        self.gen = "g"
        self.present = True
        self.gone = True
        self.restarts = 0
        self.disables = []

    def generation(self, *, deadline):
        return self.gen

    def policy(self, account, *, deadline):
        return copy.deepcopy(self.target)

    def memberships(self, account, *, deadline):
        return {"primary": "present" if self.present else "absent", "reserve": "inactive"}

    def disable_new(self, account, *, deadline):
        self.disables.append(account)
        self.present = False

    def restart(self, *, deadline):
        self.restarts += 1
        self.gen = "new-generation"

    def old_gone(self, old, *, deadline):
        return self.gone


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ledger = self.root / "quota.db"
        self.journal = self.root / "broker.db"
        self.now, self.mono = 1000, 0.0
        self.target = dict(fingerprint="a" * 64, expiry=2000, enable=False)
        self.request = dict(action_id="intent:1", account="alice", period="p",
                            intent_ids=[1], operation="disable_and_terminate",
                            target_hash=broker_module.digest(self.target), old_generation="g")
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.executescript("""
                CREATE TABLE accounts(account TEXT PRIMARY KEY,node TEXT,period TEXT,
                    generation TEXT,valid_at INTEGER,attempt_at INTEGER,revision INTEGER);
                CREATE TABLE periods(account TEXT,period TEXT,legacy INTEGER,delta INTEGER,
                    limit_bytes INTEGER,PRIMARY KEY(account,period));
                CREATE TABLE blocks(account TEXT,reason TEXT);
                CREATE TABLE intents(id INTEGER PRIMARY KEY,account TEXT,period TEXT,
                    revision INTEGER,action TEXT,reason TEXT,state TEXT,execution TEXT);
                CREATE TABLE checkpoints(
                    account TEXT,generation TEXT,uplink INTEGER,downlink INTEGER);
                CREATE TABLE events(id TEXT PRIMARY KEY,payload TEXT,result TEXT);
                INSERT INTO accounts VALUES('alice','one','p','g',1000,1000,1);
                INSERT INTO periods VALUES('alice','p',10,0,100);
                INSERT INTO blocks VALUES('alice','manual');
                INSERT INTO checkpoints VALUES('alice','g',10,20);
            """)
            execution = dict(target=self.target, broker_reserved=True, request=self.request)
            conn.execute("INSERT INTO intents VALUES(1,'alice','p',1,"
                         "'disable_and_terminate','manual','awaiting_new_connections',?)",
                         (json.dumps(execution),))
            payload = dict(operation="observe", account="alice", generation="g",
                           stable=True, observed_ms=1000, counters={"uplink": 10, "downlink": 20})
            result = dict(account="alice", period_id="p", revision=1,
                          observation_issue=None, valid_at=1000)
            conn.execute("INSERT INTO events VALUES('obs',?,?)",
                         (json.dumps(payload), json.dumps(result)))
            conn.commit()
        self.source = broker_module.LedgerSource(self.ledger, {"alice"})
        self.runtime = SyntheticRuntime(self.target)
        self.broker = self.create_broker()

    def create_broker(self, **kwargs):
        return broker_module.Broker(journal_path=self.journal, source=self.source,
            runtime=self.runtime, accounts={"alice": ("primary", "reserve")},
            clock=lambda: self.now, monotonic=lambda: self.mono, boot_id="test-boot", **kwargs)

    def fresh(self):
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.execute("DELETE FROM blocks")
            conn.execute("UPDATE intents SET state='done'")
            conn.commit()
        self.broker.fence_tick()  # startup fence removes new runtime memberships
        self.broker.publish_observation("alice", "obs", deadline=self.mono + 4)
        self.broker.reconcile_fence("alice", "obs", deadline=self.mono + 4)

    def test_action_replay_once_and_separate_termination_proof(self):
        before = hashlib.sha256(self.ledger.read_bytes()).digest()
        self.broker.reserve(self.request, deadline=4)
        self.assertEqual(self.runtime.restarts, 1)
        self.assertTrue(self.broker.reserve(self.request, deadline=4)["replayed"])
        proof = self.broker.get("intent:1", deadline=4)
        self.assertFalse(proof["new_connections"]["existing_sessions_terminated"])
        self.assertTrue(proof["termination"]["old_process_identity_gone"])
        self.assertTrue(proof["termination"]["existing_sessions_terminated"])
        self.assertEqual(self.runtime.restarts, 1)
        self.assertEqual(hashlib.sha256(self.ledger.read_bytes()).digest(), before)

    def test_membership_without_old_identity_gone_is_not_termination(self):
        self.runtime.gone = False
        self.broker.reserve(self.request, deadline=4)
        self.assertNotIn("termination", self.broker.get("intent:1", deadline=4))

    def test_lost_action_response_replay_never_restarts_again(self):
        def crash(stage):
            if stage == "action_returned":
                raise RuntimeError("PRIVATE_MARKER")
        with self.assertRaises(RuntimeError):
            self.broker.reserve(self.request, deadline=4, fault=crash)
        self.broker = self.create_broker()
        self.assertTrue(self.broker.reserve(self.request, deadline=4)["replayed"])
        proof = self.broker.get("intent:1", deadline=4)
        self.assertTrue(proof["termination"]["existing_sessions_terminated"])
        self.assertEqual(self.runtime.restarts, 1)

    def test_after_reservation_before_dispatch_is_never_automatically_retried(self):
        def crash(stage):
            if stage == "after_commit":
                raise RuntimeError("crash")
        with self.assertRaises(RuntimeError):
            self.broker.reserve(self.request, deadline=4, fault=crash)
        self.broker.reserve(self.request, deadline=4)
        self.assertEqual(self.runtime.restarts, 0)
        self.assertEqual(self.runtime.disables, [])
        with self.assertRaises(broker_module.Unavailable):
            self.broker.get("intent:1", deadline=4)  # memberships still present

    def test_different_identity_same_action_id_conflicts(self):
        self.broker.reserve(self.request, deadline=4)
        changed = dict(self.request, target_hash="b" * 64)
        with self.assertRaisesRegex(broker_module.Unavailable, "ACTION_CONFLICT"):
            self.broker.reserve(changed, deadline=4)

    def test_new_action_id_cannot_reuse_frozen_intent_or_restart_generation(self):
        def crash(stage):
            if stage == "after_commit":
                raise RuntimeError("crash")
        with self.assertRaises(RuntimeError):
            self.broker.reserve(self.request, deadline=4, fault=crash)
        changed = dict(self.request, action_id="second", intent_ids=[2])
        with closing(sqlite3.connect(self.ledger)) as conn:
            execution = dict(target=self.target, broker_reserved=True, request=changed)
            conn.execute("INSERT INTO intents VALUES(2,'alice','p',1,"
                         "'disable_and_terminate','manual','awaiting_new_connections',?)",
                         (json.dumps(execution),))
            conn.commit()
        with self.assertRaisesRegex(broker_module.Unavailable, "ACTION_ALREADY_RESERVED"):
            self.broker.reserve(changed, deadline=4)
        self.assertEqual(self.runtime.restarts, 0)

    def test_runtime_call_does_not_hold_sqlite_journal_transaction(self):
        original = self.runtime.policy
        def policy(account, *, deadline):
            with closing(sqlite3.connect(self.journal, timeout=0.01)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
            return original(account, deadline=deadline)
        self.runtime.policy = policy
        self.broker.reserve(self.request, deadline=4)
        self.assertEqual(self.runtime.restarts, 1)

    def test_early_guard_and_no_restart_or_native_policy_change(self):
        self.fresh()
        self.now, self.mono = 9999, 8.999
        self.assertEqual(self.broker.fence_tick()["alice"], "fresh")
        self.runtime.present = True
        self.now, self.mono = 10000, 9.0
        self.assertTrue(self.broker.snapshot("alice")["fenced"])
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.assertEqual(self.broker.snapshot("alice")["reason"], "lease_expiring")
        self.assertFalse(self.runtime.present)
        self.now, self.mono = 16000, 15.0
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.now, self.mono = 16001, 15.001
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.assertTrue(self.broker.snapshot("alice")["fenced"])
        self.assertEqual(self.runtime.restarts, 0)
        self.assertEqual(self.runtime.target, self.target)

    def test_late_command_budget_ends_before_guard_not_caller_deadline(self):
        self.fresh()
        self.now, self.mono = 9000, 8.0
        deadlines = []
        self.runtime.generation = lambda *, deadline: deadlines.append(deadline) or "g"
        self.broker.publish_observation("alice", "obs", deadline=12)
        self.assertEqual(deadlines, [9.0])
        self.assertEqual(self.broker._leases["alice"]["expires"], 15.0)

    def test_publication_generation_verification_does_not_add_time_to_lease(self):
        def generation(*, deadline):
            self.now, self.mono = 4000, 3.0
            return "g"
        self.runtime.generation = generation
        self.broker.publish_observation("alice", "obs", deadline=4)
        self.assertEqual(self.broker._leases["alice"]["expires"], 15.0)

    def test_wall_jump_during_publication_rejects_expired_observation(self):
        def generation(*, deadline):
            self.now, self.mono = 17000, 3.0
            return "g"
        self.runtime.generation = generation
        with self.assertRaisesRegex(broker_module.Unavailable, "OBSERVATION_UNAVAILABLE"):
            self.broker.publish_observation("alice", "obs", deadline=4)
        self.assertEqual(self.broker._leases, {})

    def test_pending_guard_rejects_action_before_durable_reservation(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_GUARD_PENDING"):
            self.broker.reserve(self.request, deadline=13)
        with closing(sqlite3.connect(self.journal)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM actions").fetchone()[0], 0)
        self.assertEqual(self.runtime.restarts, 0)

    def test_another_accounts_earlier_guard_caps_shared_runtime_action(self):
        self.fresh()
        self.broker._leases["other"] = dict(self.broker._leases["alice"],
                                            account="other", expires=12.0)
        deadlines = []
        self.runtime.generation = lambda *, deadline: deadlines.append(deadline) or "g"
        self.broker.publish_observation("alice", "obs", deadline=10)
        self.assertEqual(deadlines, [6.0])

    def test_admitted_command_releases_lock_before_guard_and_poll_defers_safely(self):
        self.fresh()
        self.broker.monotonic = time.monotonic
        guard = time.monotonic() + 0.3
        self.broker._leases["alice"]["expires"] = guard + broker_module.FENCE_GUARD_SECONDS
        entered, errors, deadlines = threading.Event(), [], []

        def generation(*, deadline):
            deadlines.append(deadline)
            entered.set()
            time.sleep(max(0, deadline - time.monotonic() - 0.03))
            return "g"

        self.runtime.generation = generation

        def command():
            try:
                self.broker.publish_observation("alice", "obs",
                                                deadline=time.monotonic() + 4)
            except Exception as exc:
                errors.append(type(exc).__name__)

        worker = threading.Thread(target=command)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.broker.fence_tick()["alice"], "deferred")
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertLessEqual(deadlines[0]-guard, 1e-12)  # Float rounding only.
            time.sleep(max(0, guard - time.monotonic() + 0.01))
            self.runtime.generation = lambda *, deadline: "g"
            self.runtime.present = True
            self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
            self.assertFalse(self.runtime.present)
        finally:
            worker.join(1)

    def test_wall_jump_advances_guard_and_cannot_extend_admission(self):
        self.fresh()
        self.now, self.mono = 10000, 1.0
        with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_GUARD_PENDING"):
            self.broker.publish_observation("alice", "obs", deadline=5)
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")

    def test_guard_recovery_requires_new_observation_and_absent_runtime(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        self.broker.fence_tick()
        with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_RECOVERY_NOT_VERIFIED"):
            self.broker.reconcile_fence("alice", "obs", deadline=13)
        with closing(sqlite3.connect(self.ledger)) as conn:
            payload, result = conn.execute("SELECT payload,result FROM events").fetchone()
            payload, result = json.loads(payload), json.loads(result)
            payload["observed_ms"] = result["valid_at"] = self.now
            result["revision"] = 2
            conn.execute("UPDATE accounts SET valid_at=?,attempt_at=?,revision=2",
                         (self.now, self.now))
            conn.execute("INSERT INTO events VALUES('new',?,?)",
                         (json.dumps(payload), json.dumps(result)))
            conn.commit()
        self.broker.publish_observation("alice", "new", deadline=13)
        self.assertTrue(self.broker.snapshot("alice")["fenced"])
        self.runtime.present = True
        with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_RECOVERY_NOT_VERIFIED"):
            self.broker.reconcile_fence("alice", "new", deadline=13)
        self.runtime.present = False
        self.broker.reconcile_fence("alice", "new", deadline=13)
        self.assertFalse(self.broker.snapshot("alice")["fenced"])
        self.assertEqual(self.runtime.restarts, 0)

    def test_guard_uses_complete_disable_proof_without_duplicate_runtime_reads(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        self.runtime.disable_new = Mock(return_value=dict(primary="absent", reserve="inactive"))
        self.runtime.memberships = Mock(side_effect=AssertionError("duplicate read"))
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.runtime.memberships.assert_not_called()

    def test_incomplete_disable_proof_does_not_release_guard_admission(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        self.runtime.disable_new = Mock(return_value=dict(primary="absent"))
        self.assertEqual(self.broker.fence_tick()["alice"], "unavailable")
        self.assertFalse(self.broker._leases["alice"].get("enforced", False))
        with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_GUARD_PENDING"):
            self.broker.publish_observation("alice", "obs", deadline=13)

    def test_fence_retries_native_commit_drift_without_renewing_slot_or_lease(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        expires = self.broker._leases["alice"]["expires"]
        deadlines = []
        def disable(account, *, deadline):
            deadlines.append(deadline)
            self.mono += 0.1
            if len(deadlines) == 1:
                raise broker_module.Unavailable("RUNTIME_DRIFT")
            self.runtime.present = False
            return dict(primary="absent", reserve="inactive")
        self.runtime.disable_new = disable
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])
        self.assertLessEqual(deadlines[0], 13)
        self.assertEqual(self.broker._leases["alice"]["expires"], expires)
        self.assertTrue(self.broker._leases["alice"]["enforced"])
        self.assertTrue(self.broker.snapshot("alice")["fenced"])
        self.assertEqual(self.runtime.restarts, 0)

    def test_fence_drift_exhausting_slot_has_no_second_runtime_attempt(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        def disable(account, *, deadline):
            self.mono = deadline
            raise broker_module.Unavailable("RUNTIME_DRIFT")
        self.runtime.disable_new = Mock(side_effect=disable)
        self.assertEqual(self.broker.fence_tick()["alice"], "unavailable")
        self.runtime.disable_new.assert_called_once()
        self.assertFalse(self.broker._leases["alice"].get("enforced", False))
        self.assertTrue(self.broker.snapshot("alice")["fenced"])

    def test_fence_repeated_drift_is_bounded_and_never_marks_enforced(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        self.runtime.disable_new = Mock(side_effect=broker_module.Unavailable("RUNTIME_DRIFT"))
        self.assertEqual(self.broker.fence_tick()["alice"], "unavailable")
        # Two proof attempts and the existing best-effort fail-closed fallback.
        self.assertEqual(self.runtime.disable_new.call_count, 3)
        self.assertEqual(len({call.kwargs['deadline'] for call in self.runtime.disable_new.call_args_list}), 1)
        self.assertFalse(self.broker._leases["alice"].get("enforced", False))

    def test_fence_mapping_error_has_no_proof_retry(self):
        self.fresh()
        self.now, self.mono = 10000, 9.0
        self.runtime.disable_new = Mock(side_effect=broker_module.Unavailable("NATIVE_MAPPING_UNAVAILABLE"))
        self.assertEqual(self.broker.fence_tick()["alice"], "unavailable")
        self.assertEqual(self.runtime.disable_new.call_count, 2)
        self.assertFalse(self.broker._leases["alice"].get("enforced", False))

    def test_observation_replay_does_not_extend_monotonic_lease(self):
        self.fresh()
        expires = self.broker._leases["alice"]["expires"]
        self.now, self.mono = 11000, 10.0
        self.broker.fence_tick()
        self.assertTrue(self.broker.publish_observation("alice", "obs", deadline=14)["replayed"])
        self.assertEqual(self.broker._leases["alice"]["expires"], expires)

    def test_new_revision_same_observation_timestamp_does_not_extend_lease(self):
        self.fresh()
        expires = self.broker._leases["alice"]["expires"]
        with closing(sqlite3.connect(self.ledger)) as conn:
            row = conn.execute("SELECT result FROM events WHERE id='obs'").fetchone()
            result = json.loads(row[0])
            result["revision"] = 2
            conn.execute("UPDATE accounts SET revision=2")
            conn.execute("UPDATE events SET result=? WHERE id='obs'", (json.dumps(result),))
            conn.commit()
        self.mono = 10
        self.broker.fence_tick()
        self.broker.publish_observation("alice", "obs", deadline=14)
        self.assertEqual(self.broker._leases["alice"]["expires"], expires)

    def test_publish_fresh_does_not_clear_existing_fence(self):
        self.broker.publish_observation("alice", "obs", deadline=4)
        self.assertTrue(self.broker.snapshot("alice")["fenced"])
        with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_RECOVERY_NOT_VERIFIED"):
            self.broker.reconcile_fence("alice", "obs", deadline=4)

    def test_startup_never_reuses_previous_process_lease(self):
        self.fresh()
        self.assertFalse(self.broker.snapshot("alice")["fenced"])
        self.broker = self.create_broker()
        view = self.broker.snapshot("alice")
        self.assertTrue(view["fenced"])
        self.assertFalse(view["lease_verified"])

    def test_generation_change_external_membership_and_clock_rollback_reapply_fence(self):
        self.fresh()
        self.runtime.gen = "other-generation"
        self.runtime.present = True
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.assertFalse(self.runtime.present)
        self.runtime.present = True
        self.assertEqual(self.broker.fence_tick()["alice"], "fenced")
        self.assertFalse(self.runtime.present)
        self.now = 500
        self.broker.fence_tick()
        self.assertEqual(self.broker.snapshot("alice")["reason"], "clock_rollback")

    def test_unlimited_is_not_disabled_for_stale(self):
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.execute("UPDATE periods SET limit_bytes=0")
            conn.commit()
        self.broker = self.create_broker()
        self.now, self.mono = 100000, 100.0
        self.assertEqual(self.broker.fence_tick()["alice"], "unlimited")
        self.assertEqual(self.runtime.disables, [])
        self.assertFalse(self.broker.snapshot("alice")["fenced"])

    def test_incomplete_or_future_observation_is_rejected_without_lease(self):
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.execute("UPDATE accounts SET attempt_at=2000")
            conn.commit()
        with self.assertRaises(broker_module.Unavailable):
            self.broker.publish_observation("alice", "obs", deadline=4)
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.execute("UPDATE accounts SET attempt_at=1000")
            conn.commit()
        self.now = 999
        with self.assertRaises(broker_module.Unavailable):
            self.broker.publish_observation("alice", "obs", deadline=4)
        self.assertEqual(self.broker._leases, {})

    def test_worker_gate_does_not_participate_in_fence_loop(self):
        self.fresh()
        unrelated_worker_gate = threading.Lock()
        unrelated_worker_gate.acquire()
        self.addCleanup(unrelated_worker_gate.release)
        self.now, self.mono = 16001, 15.001
        result = []
        thread = threading.Thread(target=lambda: result.append(self.broker.fence_tick()))
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0]["alice"], "fenced")

    def test_runtime_lock_wait_respects_request_deadline_without_publishing(self):
        self.broker.monotonic = time.monotonic
        held, release = threading.Event(), threading.Event()

        def hold():
            with self.broker._runtime_lock:
                held.set()
                release.wait(2)

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(held.wait(1))
            started = time.monotonic()
            with self.assertRaisesRegex(broker_module.Unavailable, "DEADLINE"):
                self.broker.publish_observation("alice", "obs", deadline=started + 0.05)
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertEqual(self.broker._leases, {})
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_fence_priority_rejects_runtime_requests_before_side_effects(self):
        self.broker._fencing.set()
        operations = (
            lambda: self.broker.reserve(self.request, deadline=4),
            lambda: self.broker.get("intent:1", deadline=4),
            lambda: self.broker.publish_observation("alice", "obs", deadline=4),
            lambda: self.broker.reconcile_fence("alice", "obs", deadline=4))
        try:
            for operation in operations:
                with self.assertRaisesRegex(broker_module.Unavailable, "FENCE_IN_PROGRESS"):
                    operation()
        finally:
            self.broker._fencing.clear()
        self.assertEqual(self.runtime.disables, [])
        self.assertEqual(self.runtime.restarts, 0)
        self.assertEqual(self.broker._leases, {})
        with closing(sqlite3.connect(self.journal)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM actions").fetchone()[0], 0)

    @unittest.skipUnless(sys.platform == "linux", "Linux runtime/SQLite timing acceptance")
    def test_slow_accounts_do_not_spend_later_account_slots_or_retry_after_timeout(self):
        names = [f"fixture-{i}" for i in range(10)]
        source = SimpleNamespace(current=lambda account: dict(account=account, period="p",
            generation="g", revision=1, valid_at=0, attempt_at=0, limit_bytes=100))
        broker = broker_module.Broker(journal_path=Path(self.temp.name) / "capacity.db",
            source=source, runtime=self.runtime, accounts={a: ("primary", "reserve") for a in names},
            clock=lambda: 1000, monotonic=time.monotonic, boot_id="fixture")
        attempts, deadlines = [], []

        def disable(account, *, deadline):
            attempts.append(account)
            deadlines.append(deadline)
            if account in names[:2]:
                time.sleep(max(0, deadline - time.monotonic()))
                raise broker_module.Unavailable("COMMAND_TIMEOUT")

        self.runtime.disable_new = disable
        self.runtime.memberships = lambda account, deadline: dict(primary="absent", reserve="absent")
        started = time.monotonic()
        with patch.object(broker_module, "FENCE_CYCLE_SECONDS", 0.5):
            statuses = broker.fence_tick()
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertEqual(attempts, names)
        self.assertTrue(all(d <= started + 0.55 for d in deadlines))
        self.assertEqual([statuses[a] for a in names[:2]], ["unavailable"] * 2)
        self.assertTrue(all(statuses[a] == "fenced" for a in names[2:]))
        self.assertFalse(broker._fencing.is_set())

    def test_locked_ledger_consumes_publication_budget_without_lease(self):
        self.broker.monotonic = time.monotonic
        with closing(sqlite3.connect(self.ledger)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                self.broker.publish_observation("alice", "obs", deadline=started + 0.05)
            if sys.platform == "linux":
                self.assertLess(time.monotonic() - started, 0.3)
            conn.rollback()
        self.assertEqual(self.broker._leases, {})

    def test_journal_busy_wait_uses_remaining_slot_after_earlier_work(self):
        self.broker.monotonic = time.monotonic
        with closing(sqlite3.connect(self.journal)) as locker:
            locker.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            with self.broker._locked(started + 0.1):
                with closing(self.broker.connect()) as conn:
                    time.sleep(0.06)
                    with self.assertRaises(sqlite3.OperationalError):
                        conn.execute("SELECT * FROM fences")
                    # Inspect without renewing the expired scope's busy timeout.
                    configured = sqlite3.Connection.execute(
                        conn, "PRAGMA busy_timeout").fetchone()[0]
                    self.assertLessEqual(configured, 40)
            if sys.platform == "linux":
                self.assertLess(time.monotonic() - started, 0.18)
            locker.rollback()
        self.assertEqual(self.runtime.disables, [])

    def test_unavailable_locked_ledger_still_attempts_disable_for_known_finite(self):
        self.fresh()
        self.runtime.present = True
        with closing(sqlite3.connect(self.ledger)) as worker_connection:
            worker_connection.execute("BEGIN EXCLUSIVE")
            result = self.broker.fence_tick()
            worker_connection.rollback()
        self.assertEqual(result["alice"], "unavailable")
        self.assertFalse(self.runtime.present)
        self.assertTrue(self.broker.snapshot("alice")["fenced"])
        self.assertEqual(self.runtime.restarts, 0)

    def test_operation_acl_and_extra_paths_do_not_reach_runtime(self):
        endpoint = broker_module.Endpoint(self.broker, worker_uid=10, portal_uid=20)
        for operation in ("generation", "reserve_action", "get_action", "publish_observation",
                          "reconcile_fence"):
            response = endpoint.handle(dict(schema_version=1, operation=operation), peer_uid=20)
            self.assertEqual(response["error"]["code"], "OPERATION_FORBIDDEN")
        response = endpoint.handle(dict(schema_version=1, operation="snapshot", account="alice"),
                                   peer_uid=20)
        self.assertEqual(response["status"], "ok")
        response = endpoint.handle(dict(schema_version=1, operation="generation", path="PRIVATE"),
                                   peer_uid=10)
        self.assertEqual(response["error"]["code"], "INVALID_REQUEST")
        response = endpoint.handle(dict(schema_version=True, operation="generation"), peer_uid=10)
        self.assertEqual(response["status"], "unavailable")

    def test_unknown_schema_is_not_overwritten_and_init_fault_rolls_back(self):
        with closing(sqlite3.connect(self.journal)) as conn:
            conn.execute("UPDATE broker_schema SET version=99")
            conn.commit()
        before = hashlib.sha256(self.journal.read_bytes()).digest()
        with self.assertRaisesRegex(broker_module.Unavailable, "UNKNOWN_BROKER_SCHEMA"):
            self.create_broker()
        self.assertEqual(hashlib.sha256(self.journal.read_bytes()).digest(), before)
        self.journal = self.root / "fresh.db"
        def crash():
            raise RuntimeError("init crash")
        with self.assertRaises(RuntimeError):
            self.create_broker(initialization_fault=crash)
        with closing(sqlite3.connect(self.journal)) as conn:
            tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            self.assertEqual(tables, [])

    def test_real_process_crash_after_reservation_preserves_replay_boundary(self):
        script = (
            "import os,runpy\nfrom pathlib import Path\n"
            f"module=runpy.run_path({str(path)!r})\n"
            "class Runtime:\n"
            " def generation(self,**kw):return 'g'\n"
            f" def policy(self,*args,**kw):return {self.target!r}\n"
            f"source=module['LedgerSource'](Path({str(self.ledger)!r}),{{'alice'}})\n"
            f"broker=module['Broker'](journal_path=Path({str(self.journal)!r}),source=source,"
            "runtime=Runtime(),accounts={'alice':('primary','reserve')},"
            "clock=lambda:1000,monotonic=lambda:0,boot_id='test-boot')\n"
            f"broker.reserve({self.request!r},deadline=4,"
            "fault=lambda stage:os._exit(76) if stage=='after_commit' else None)\n")
        child = subprocess.run([sys.executable, "-B", "-I", "-c", script],
                               capture_output=True, timeout=10)
        self.assertEqual(child.returncode, 76, child.stderr.decode())
        self.assertTrue(self.broker.reserve(self.request, deadline=4)["replayed"])
        self.assertEqual(self.runtime.restarts, 0)

    @unittest.skipUnless(sys.platform == "linux", "Linux peer credentials")
    def test_real_kernel_peer_credentials(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with left, right:
            self.assertEqual(broker_module.peer_uid(left), os.getuid())


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {"schema_version": 1, "ledger_path": str(Path.cwd() / "quota.db"),
                         "binary_sha256": "a" * 64, "runtime_accepted": True}
        self.config = {"socket_gid": 1003, "capability": {"binary_sha256": "a" * 64}}

    def test_unaccepted_manifest_rejected(self):
        for change in ({"runtime_accepted": False}, {"runtime_accepted": 1},
                       {"ledger_path": "relative.db"}, {"extra": True}):
            with patch.object(broker_module, "secure_root_json",
                              return_value=dict(self.manifest, **change)):
                with self.assertRaises(broker_module.Unavailable):
                    broker_module.deployment_manifest()
        with patch.object(broker_module, "secure_root_json", return_value=self.manifest):
            self.assertEqual(broker_module.deployment_manifest(), self.manifest)

    def test_no_arguments_and_missing_activation_never_compose(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(broker_module, "compose_supervisor") as compose, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(broker_module.main([]), 1)
            self.assertEqual(broker_module.main(["--serve"]), 1)
            self.assertEqual(broker_module.main(["--serve", "--path=/tmp/other"]), 1)
            compose.assert_not_called()

    def test_accepted_activated_entrypoint_and_signal_stop(self):
        handlers = {}
        service, listener = Mock(), Mock()

        def install(name, callback):
            handlers[name] = callback
            return 0

        def run(connection, stop):
            self.assertIs(connection, listener)
            handlers[broker_module.signal.SIGTERM](15, None)
            self.assertTrue(stop.is_set())

        service.run.side_effect = run
        with patch.object(os, "geteuid", return_value=0, create=True), \
                patch.dict(os.environ, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}), \
                patch.object(broker_module, "deployment_manifest", return_value=self.manifest), \
                patch.object(broker_module, "load_broker_configuration",
                             return_value=self.config), \
                patch.object(broker_module, "activated_listener", return_value=listener), \
                patch.object(broker_module, "compose_supervisor",
                             return_value=service) as compose, \
                patch.object(broker_module.signal, "signal", side_effect=install):
            self.assertEqual(broker_module.main(["--serve"]), 0)
            self.assertEqual(compose.call_args.kwargs["accepted_binary_sha256"], "a" * 64)
        self.assertEqual(handlers[broker_module.signal.SIGTERM], 0)
        service.release.assert_not_called()  # run owns supervisor cleanup.

    def test_binary_attestation_mismatch_rejected_before_listener_and_journal(self):
        with patch.object(os, "geteuid", return_value=0, create=True), \
                patch.dict(os.environ, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}), \
                patch.object(broker_module, "deployment_manifest",
                             return_value=dict(self.manifest, binary_sha256="b" * 64)), \
                patch.object(broker_module, "load_broker_configuration",
                             return_value=self.config), \
                patch.object(broker_module, "activated_listener") as listener, \
                patch.object(broker_module, "compose_supervisor") as compose, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(broker_module.main(["--serve"]), 1)
            listener.assert_not_called()
            compose.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["error"]["code"],
                         "BROKER_STARTUP_UNAVAILABLE")


class SupervisorTests(unittest.TestCase):
    def test_composition_closes_native_reader_before_releasing_journal(self):
        reader, guard = Mock(), Mock()
        order = []
        reader.close.side_effect = lambda: order.append('native')
        guard.close.side_effect = lambda: order.append('journal')
        config = dict(accounts={"alice": {"primary": dict(tag="one", email="fixture", uuid="fixture")}},
                      capability=dict(binary_sha256="a"*64), api_server="127.0.0.1:10085",
                      worker_uid=1001, portal_uid=1002, socket_gid=1003)
        with patch.object(os, 'geteuid', return_value=0, create=True), \
                patch.object(broker_module, 'load_broker_configuration', return_value=config), \
                patch.object(broker_module, 'NativeSnapshotReader', return_value=reader), \
                patch.object(broker_module, 'XrayApi'), \
                patch.object(broker_module, 'XrayRuntimeAdapter'), \
                patch.object(broker_module, 'acquire_journal', return_value=guard), \
                patch.object(broker_module, 'LedgerSource'), \
                patch.object(broker_module, 'Broker'), \
                patch.object(broker_module, 'Endpoint', side_effect=lambda broker, **kwargs: SimpleNamespace(broker=broker)):
            service = broker_module.compose_supervisor(ledger_path=Path.cwd()/'quota.db',
                journal_path=Path.cwd()/'broker.db', socket_path=Path.cwd()/'broker.sock')
            service.release()
        self.assertEqual(order, ['native', 'journal'])

    def test_invalid_configuration_precedes_journal_creation(self):
        with patch.object(os, "geteuid", return_value=0, create=True), \
                patch.object(broker_module, "load_broker_configuration",
                             side_effect=ValueError()), \
                patch.object(broker_module, "acquire_journal") as acquire:
            with self.assertRaises(broker_module.Unavailable):
                broker_module.compose_supervisor(ledger_path=Path.cwd() / "quota.db",
                                                  journal_path=Path.cwd() / "broker.db",
                                                  socket_path=Path.cwd() / "broker.sock")
            acquire.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "Linux flock single instance")
    def test_single_instance_lock_preserves_existing_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.db"
            path.write_bytes(b"existing journal marker")
            path.chmod(0o600)
            actual_fstat = os.fstat

            def metadata(fd):
                value = actual_fstat(fd)
                return SimpleNamespace(st_mode=value.st_mode, st_uid=0, st_nlink=value.st_nlink)

            with patch.object(Path, "lstat",
                              return_value=SimpleNamespace(st_mode=0o40700, st_uid=0)), \
                    patch.object(os, "fstat", side_effect=metadata):
                guard = broker_module.acquire_journal(path)
                try:
                    with self.assertRaises(broker_module.Unavailable):
                        broker_module.acquire_journal(path)
                    self.assertEqual(path.read_bytes(), b"existing journal marker")
                finally:
                    guard.close()
                with broker_module.acquire_journal(path):
                    self.assertEqual(path.read_bytes(), b"existing journal marker")

    def make(self, broker):
        endpoint = broker_module.Endpoint(broker, worker_uid=1001, portal_uid=1002)
        release = Mock()
        supervisor = broker_module.BrokerSupervisor(broker=broker, endpoint=endpoint,
                                                   socket_path=Path("/run/quota/broker.sock"),
                                                   group_id=1003, release=release)
        return supervisor, release

    def test_startup_fence_precedes_transport_and_cleanup_releases_ownership(self):
        calls = []
        broker = Mock()
        broker.fence_tick.side_effect = lambda: calls.append("fence") or {"alice": "fenced"}
        service, release = self.make(broker)
        stop, listener = threading.Event(), Mock()

        def serve(*args, **kwargs):
            calls.append("accept")
            stop.set()

        with patch.object(broker_module, "validate_listener"), \
                patch.object(service.transport, "serve", side_effect=serve):
            service.run(listener, stop)
        self.assertEqual(calls[:2], ["fence", "accept"])
        listener.close.assert_called_once()
        release.assert_called_once()
        with self.assertRaises(broker_module.Unavailable):
            service.run(listener, stop)

    def test_invalid_listener_and_failed_startup_never_accept(self):
        for invalid_listener in (True, False):
            broker = Mock()
            broker.fence_tick.return_value = {"alice": "unavailable"}
            service, release = self.make(broker)
            with patch.object(broker_module, "validate_listener",
                              side_effect=ValueError() if invalid_listener else None), \
                    patch.object(service.transport, "serve") as serve:
                with self.assertRaises(broker_module.Unavailable):
                    service.run(Mock(), threading.Event())
                serve.assert_not_called()
                release.assert_called_once()
            if invalid_listener:
                broker.fence_tick.assert_not_called()

    def test_fence_failure_stops_supervisor(self):
        broker = Mock()
        broker.fence_tick.side_effect = [{"alice": "fenced"}, ValueError("private")]
        service, release = self.make(broker)
        stop = threading.Event()
        with patch.object(broker_module, "validate_listener"), \
                patch.object(service.transport, "serve", side_effect=lambda *a, **k: stop.wait(2)):
            with self.assertRaises(broker_module.Unavailable) as caught:
                service.run(Mock(), stop)
        self.assertEqual(str(caught.exception), "SUPERVISOR_UNAVAILABLE")
        release.assert_called_once()

    def test_shutdown_waits_for_compliant_cycle_before_releasing_ownership(self):
        broker = Mock()
        started, completed = threading.Event(), threading.Event()

        def tick():
            if broker.fence_tick.call_count > 1:
                started.set()
                time.sleep(1.2)
                completed.set()
            return {"alice": "fenced"}

        broker.fence_tick.side_effect = tick
        service, release = self.make(broker)
        released_after_completion = []
        release.side_effect = lambda: released_after_completion.append(completed.is_set())
        stop = threading.Event()

        def serve(*args, **kwargs):
            self.assertTrue(started.wait(2))
            stop.set()

        with patch.object(broker_module, "validate_listener"), \
                patch.object(service.transport, "serve", side_effect=serve):
            service.run(Mock(), stop)
        self.assertEqual(released_after_completion, [True])

    def test_shutdown_never_releases_ownership_while_callback_remains_blocked(self):
        broker = Mock()
        started, finish = threading.Event(), threading.Event()
        callback_threads = []

        def tick():
            if broker.fence_tick.call_count > 1:
                callback_threads.append(threading.current_thread())
                started.set()
                finish.wait(4)
            return {"alice": "fenced"}

        broker.fence_tick.side_effect = tick
        service, release = self.make(broker)
        stop = threading.Event()

        def serve(*args, **kwargs):
            self.assertTrue(started.wait(2))
            stop.set()

        try:
            with patch.object(broker_module, "validate_listener"), \
                    patch.object(broker_module, "FENCE_CYCLE_SECONDS", 0.05), \
                    patch.object(service.transport, "serve", side_effect=serve):
                with self.assertRaisesRegex(broker_module.Unavailable,
                                            "SUPERVISOR_SHUTDOWN_UNAVAILABLE"):
                    service.run(Mock(), stop)
            release.assert_not_called()
        finally:
            finish.set()
            for thread in callback_threads:
                thread.join(2)
        self.assertTrue(all(not t.is_alive() for t in callback_threads))

    @unittest.skipUnless(sys.platform == "linux", "Linux slow Unix request")
    def test_slow_request_does_not_suspend_fence_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            broker = Mock()
            broker.fence_tick.return_value = {"alice": "fenced"}
            endpoint = broker_module.Endpoint(broker, worker_uid=os.getuid(),
                                               portal_uid=os.getuid() + 1)
            service = broker_module.BrokerSupervisor(broker=broker, endpoint=endpoint,
                                                     socket_path=path, group_id=os.getgid())
            stop, errors = threading.Event(), []
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            listener.listen(1)

            def run():
                try:
                    service.run(listener, stop)
                except Exception as exc:
                    errors.append(str(exc))

            with patch.object(broker_module, "validate_listener"), \
                    patch.object(broker_module, "IO_SECONDS", 0.5):
                thread = threading.Thread(target=run)
                thread.start()
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.connect(str(path))
                        client.sendall(b'\x00')
                        until = time.monotonic() + 1
                        while broker.fence_tick.call_count < 4 and time.monotonic() < until:
                            time.sleep(0.01)
                        self.assertGreaterEqual(broker.fence_tick.call_count, 4)
                        stop.set()
                finally:
                    stop.set()
                    thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])


class NativeConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "xui.db"
        self.uid = "11111111-1111-1111-1111-111111111111"
        self.accounts = {"alice": {
            "primary": {"inbound_id": 1, "remark": "Primary", "tag": "one",
                        "email": "test@example.invalid", "uuid": self.uid},
            "reserve": {"inbound_id": 2, "remark": "Reserve", "tag": "two",
                        "email": "test@example.invalid", "uuid": self.uid}}}
        self.config = {"schema_version": 1, "worker_uid": 1001, "portal_uid": 1002,
                       "socket_gid": 1003, "api_server": "127.0.0.1:10085",
                       "accounts": self.accounts}
        self.capability = {"binary_sha256": "a" * 64, "rmu_confirmed": True,
                           "empty_users": "explicit"}
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE clients(id INTEGER,email TEXT,uuid TEXT,enable INTEGER,
                    expiry_time INTEGER,total_gb INTEGER);
                CREATE TABLE client_inbounds(client_id INTEGER,inbound_id INTEGER);
                CREATE TABLE client_traffics(email TEXT,expiry_time INTEGER,enable INTEGER,
                    total INTEGER,up INTEGER,down INTEGER);
                CREATE TABLE inbounds(id INTEGER,remark TEXT,enable INTEGER,settings TEXT,
                    port INTEGER,listen TEXT,protocol TEXT,stream_settings TEXT,tag TEXT,
                    sniffing TEXT,node_id INTEGER);
                INSERT INTO client_inbounds VALUES(1,1),(1,2);
            """)
            conn.execute("INSERT INTO clients VALUES(1,?,?,0,2000,100)",
                         ("test@example.invalid", self.uid))
            conn.execute("INSERT INTO client_traffics VALUES(?,2000,0,100,10,20)",
                         ("test@example.invalid",))
            settings = json.dumps({"clients": [{"email": "test@example.invalid",
                                                 "id": self.uid, "enable": False,
                                                 "expiryTime": 2000}]})
            for role in self.accounts["alice"].values():
                conn.execute("INSERT INTO inbounds VALUES(?,?,1,?,443,'','vless','{}',?,'{}',0)",
                             (role["inbound_id"], role["remark"], settings, role["tag"]))
            conn.commit()
        self.reader = broker_module.NativeSnapshotReader(accounts=self.accounts,
                                                         db_path=self.db, monotonic=lambda: 1)
        self.addCleanup(self.reader.close)

    def update(self, sql):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(sql)
            conn.commit()

    def load(self, *, config=None, capability=None):
        with patch.object(broker_module, "secure_root_json", side_effect=[
                self.config if config is None else config,
                self.capability if capability is None else capability]):
            return broker_module.load_broker_configuration()

    def test_snapshot_fingerprint_matches_portal_and_database_is_unchanged(self):
        portal = str(Path(__file__).resolve().parents[2] / "portal")
        with patch.object(sys, "path", [portal, *sys.path]):
            from app.xui_admin import XuiAdmin
        before = self.db.read_bytes()
        expected = XuiAdmin(self.db).capture_runtime_snapshot(
            inbound_remark="Primary", client_email="test@example.invalid")["policy"]
        snapshot = self.reader("alice", deadline=4)
        self.assertEqual(snapshot["policy"], {key: expected[key]
                                             for key in ("fingerprint", "expiry", "enable")})
        self.assertEqual(snapshot["roles"]["primary"]["tag"], "one")
        self.assertEqual(self.db.read_bytes(), before)

    def test_missing_database_never_created(self):
        missing = self.root / "missing.db"
        reader = broker_module.NativeSnapshotReader(accounts=self.accounts, db_path=missing,
                                                    monotonic=lambda: 1)
        with self.assertRaises(broker_module.Unavailable):
            reader("alice", deadline=4)
        self.assertFalse(missing.exists())

    def wal_writer(self):
        connection = sqlite3.connect(self.db)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        connection.execute("SELECT * FROM clients").fetchall()
        return connection

    def test_readonly_connection_retains_wal_after_last_writer_closes(self):
        writer = self.wal_writer()
        before = self.reader("alice", deadline=4)
        connection = self.reader._connection
        self.assertFalse(connection.in_transaction)
        writer.close()
        self.assertTrue(Path(str(self.db)+"-wal").exists())
        self.assertTrue(Path(str(self.db)+"-shm").exists())
        self.assertEqual(self.reader("alice", deadline=4), before)
        self.assertIs(self.reader._connection, connection)
        with self.assertRaises(sqlite3.OperationalError):
            connection.execute("UPDATE clients SET enable=1")

    def test_new_wal_commit_visible_without_persistent_read_transaction(self):
        writer = self.wal_writer()
        before = self.reader("alice", deadline=4)
        expiry = before["policy"]["expiry"]+86400000
        with writer:
            writer.execute("UPDATE clients SET expiry_time=?", (expiry,))
            writer.execute("UPDATE client_traffics SET expiry_time=?", (expiry,))
            for identifier, raw in writer.execute("SELECT id,settings FROM inbounds").fetchall():
                settings = json.loads(raw)
                settings["clients"][0]["expiryTime"] = expiry
                writer.execute("UPDATE inbounds SET settings=? WHERE id=?", (json.dumps(settings), identifier))
        after = self.reader("alice", deadline=4)
        self.assertEqual(after["policy"]["expiry"], expiry)
        self.assertEqual(after["policy"]["fingerprint"], before["policy"]["fingerprint"])
        self.assertFalse(self.reader._connection.in_transaction)

    def test_missing_wal_sidecars_at_startup_are_never_created(self):
        writer = self.wal_writer()
        writer.close()
        self.assertFalse(Path(str(self.db)+"-shm").exists())
        with self.assertRaises(broker_module.Unavailable):
            self.reader("alice", deadline=4)
        self.assertFalse(Path(str(self.db)+"-wal").exists())
        self.assertFalse(Path(str(self.db)+"-shm").exists())
        self.assertIsNone(self.reader._connection)

    @unittest.skipUnless(sys.platform == "linux", "open inode replacement requires Linux")
    def test_native_inode_replacement_never_returns_pinned_old_snapshot(self):
        self.reader("alice", deadline=4)
        replacement = self.root/"replacement.db"
        replacement.write_bytes(self.db.read_bytes())
        replacement.replace(self.db)
        with self.assertRaises(broker_module.Unavailable):
            self.reader("alice", deadline=4)
        self.assertIsNone(self.reader._connection)
        with self.assertRaises(broker_module.Unavailable):
            self.reader("alice", deadline=4)

    @unittest.skipUnless(sys.platform == "linux", "open sidecar unlink requires Linux")
    def test_missing_or_replaced_wal_sidecar_invalidates_reader(self):
        self.wal_writer()
        self.reader("alice", deadline=4)
        Path(str(self.db)+"-shm").unlink()
        with self.assertRaises(broker_module.Unavailable):
            self.reader("alice", deadline=4)
        self.assertIsNone(self.reader._connection)
        self.assertTrue(self.reader._closed)

    @unittest.skipUnless(sys.platform == "linux", "open sidecar replacement requires Linux")
    def test_replaced_wal_sidecar_never_reuses_old_lock_domain(self):
        self.wal_writer()
        self.reader("alice", deadline=4)
        sidecar = Path(str(self.db)+"-shm")
        replacement = self.root/'replacement-shm'
        replacement.write_bytes(sidecar.read_bytes())
        replacement.replace(sidecar)
        with self.assertRaises(broker_module.Unavailable):
            self.reader("alice", deadline=4)
        self.assertIsNone(self.reader._connection)

    def test_shared_connection_serializes_threads_and_close_is_terminal(self):
        self.wal_writer()
        expected = self.reader("alice", deadline=4)
        results = []
        def read():
            results.append(self.reader("alice", deadline=4))
        threads = [threading.Thread(target=read) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results, [expected]*3)
        connection = self.reader._connection
        self.reader.close()
        self.reader.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        with self.assertRaises(broker_module.Unavailable):
            self.reader("alice", deadline=4)

    def test_reader_lock_wait_is_bounded_by_original_deadline(self):
        self.reader.monotonic = time.monotonic
        started = time.monotonic()
        with self.reader._lock:
            with self.assertRaises(broker_module.Unavailable):
                self.reader("alice", deadline=started+0.03)
        self.assertLess(time.monotonic()-started, 0.3)
        self.assertFalse(self.reader._closed)

    def test_reused_connection_replaces_expired_previous_progress_budget(self):
        now = [1]
        self.reader.monotonic = lambda: now[0]
        before = self.reader("alice", deadline=2)
        connection = self.reader._connection
        now[0] = 3
        self.assertEqual(self.reader("alice", deadline=4), before)
        self.assertIs(self.reader._connection, connection)

    def test_inconsistent_policy_mapping_remote_and_extra_bindings_rejected(self):
        for sql in ("UPDATE client_traffics SET enable=1",
                    "UPDATE inbounds SET tag='wrong' WHERE id=2",
                    "UPDATE inbounds SET node_id=1 WHERE id=2",
                    "INSERT INTO client_inbounds VALUES(1,3)"):
            backup = self.db.read_bytes()
            self.update(sql)
            with self.subTest(sql=sql), self.assertRaises(broker_module.Unavailable):
                self.reader("alice", deadline=4)
            self.db.write_bytes(backup)

    def test_unknown_account_expired_budget_and_locked_db_fail_closed(self):
        for account, deadline in (("other", 4), ("alice", 1)):
            with self.assertRaises(broker_module.Unavailable):
                self.reader(account, deadline=deadline)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(broker_module.Unavailable):
                self.reader("alice", deadline=4)

    def test_schema_error_is_sanitized(self):
        self.update("UPDATE inbounds SET settings='private invalid data'")
        with self.assertRaises(broker_module.Unavailable) as caught:
            self.reader("alice", deadline=4)
        self.assertEqual(str(caught.exception), "NATIVE_MAPPING_UNAVAILABLE")

    def test_configuration_validated_and_capability_attached(self):
        result = self.load()
        self.assertEqual(result["capability"], self.capability)
        self.assertEqual(result["worker_uid"], 1001)

    def test_configuration_rejects_unknown_fields_uid_alias_and_remote_endpoint(self):
        for changed in (dict(self.config, path="/tmp/other"),
                        dict(self.config, worker_uid=1002),
                        dict(self.config, portal_uid=0),
                        dict(self.config, schema_version=True),
                        dict(self.config, api_server="192.0.2.1:10085")):
            with self.assertRaises(broker_module.Unavailable):
                self.load(config=changed)

    def test_invalid_capability_and_shared_binding_rejected(self):
        for changed in (dict(self.capability, binary_sha256="wrong"),
                        dict(self.capability, rmu_confirmed=1),
                        dict(self.capability, empty_users="unknown")):
            with self.assertRaises(broker_module.Unavailable):
                self.load(capability=changed)
        config = dict(self.config, accounts=dict(self.accounts, other=self.accounts["alice"]))
        with self.assertRaises(broker_module.Unavailable):
            self.load(config=config)

    def test_strict_config_json_duplicate_keys_and_size(self):
        for raw, limit in ((b'{"a":1,"a":2}', 1024), (b'{"a":NaN}', 1024),
                           (b'{}', 1), (b'[]', 1024)):
            with self.assertRaises(broker_module.Unavailable):
                broker_module.strict_json(raw, limit=limit)

    @unittest.skipUnless(sys.platform == "linux", "Linux nofollow and filesystem ACL")
    def test_secure_loader_actual_file_reads_and_acl_rejections(self):
        path = self.root / "config.json"
        path.write_bytes(b'{"schema_version":1}')
        path.chmod(0o600)
        actual_fstat = os.fstat

        def metadata(fd):
            result = actual_fstat(fd)
            return SimpleNamespace(st_mode=result.st_mode, st_uid=0, st_nlink=result.st_nlink,
                                   st_size=result.st_size, st_ino=result.st_ino,
                                   st_mtime_ns=result.st_mtime_ns, st_ctime_ns=result.st_ctime_ns)

        # Root ownership is emulated; file open/read/nofollow checks are real.
        directory_metadata = SimpleNamespace(st_mode=0o40700, st_uid=0)
        with patch.object(Path, "lstat", return_value=directory_metadata), \
                patch.object(os, "fstat", side_effect=metadata):
            self.assertEqual(broker_module.secure_root_json(path), {"schema_version": 1})
            path.chmod(0o644)
            with self.assertRaises(broker_module.Unavailable):
                broker_module.secure_root_json(path)
            path.chmod(0o600)
            alias = self.root / "alias.json"
            alias.symlink_to(path)
            with self.assertRaises(broker_module.Unavailable):
                broker_module.secure_root_json(alias)
            hardlink = self.root / "hard.json"
            os.link(path, hardlink)
            with self.assertRaises(broker_module.Unavailable):
                broker_module.secure_root_json(path)


class XrayAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.binary = Path(self.temp.name) / "synthetic-xray"
        self.binary.write_bytes(b"synthetic test fixture")
        self.uid = "11111111-1111-1111-1111-111111111111"
        self.bindings = {"alice": {
            "primary": {"tag": "one", "email": "test@example.invalid", "uuid": self.uid},
            "reserve": {"tag": "two", "email": "test@example.invalid", "uuid": self.uid}}}
        self.snapshot = {"policy": {"fingerprint": "a" * 64, "expiry": 2000, "enable": False},
                         "roles": {name: dict(value, inbound_enabled=True)
                                   for name, value in self.bindings["alice"].items()}}
        self.capability = {"binary_sha256": hashlib.sha256(self.binary.read_bytes()).hexdigest(),
                           "rmu_confirmed": True, "empty_users": "explicit"}
        self.users = {tag: [self.user()] for tag in ("one", "two")}
        self.calls = []
        self.remove_effective = True
        self.gen = "generation"
        self.api = self.make_api(self.capability)

        class Process:
            def generation(inner, *, deadline):
                return self.gen

            def old_gone(inner, old, *, deadline):
                return False

            def restart(inner, *, deadline):
                raise AssertionError("disable must never restart")

        self.runtime = broker_module.XrayRuntimeAdapter(
            process=Process(), api=self.api, bindings=self.bindings,
            snapshot_reader=lambda account, deadline: copy.deepcopy(self.snapshot))

    def user(self, *, email="test@example.invalid", uid=None):
        return {"email": email, "account": {"_TypedMessage_": "xray.proxy.vless.Account",
                                            "id": uid or self.uid}}

    def runner(self, argv, *, deadline, limit):
        self.calls.append(argv)
        command = argv[2]
        if command == "lsi":
            return json.dumps({"inbounds": [{"tag": tag} for tag in self.users]}).encode()
        tag = next(value[5:] for value in argv if value.startswith("-tag="))
        if command == "inbounduser":
            return json.dumps({"users": self.users[tag]}).encode()
        if command == "rmu":
            if self.remove_effective:
                self.users[tag] = []
            return b"Removed 0 user(s) in total."
        raise AssertionError("unexpected command")

    def make_api(self, capability=None, runner=None):
        return broker_module.XrayApi(binary=self.binary, server="127.0.0.1:10085",
                                    runner=runner or self.runner, capability=capability,
                                    monotonic=lambda: 1)

    def test_two_roles_disabled_and_replay_has_no_second_remove(self):
        self.assertEqual(self.runtime.disable_new("alice", deadline=4),
                         {"primary": "absent", "reserve": "absent"})
        removals = [call for call in self.calls if call[2] == "rmu"]
        self.assertEqual(len(removals), 2)
        self.assertEqual(removals[0][-2:], ["--", "test@example.invalid"])
        self.runtime.disable_new("alice", deadline=4)
        self.assertEqual(len([call for call in self.calls if call[2] == "rmu"]), 2)
        self.assertEqual(self.snapshot["policy"]["expiry"], 2000)

    def test_exit_zero_is_not_success_and_no_automatic_retry(self):
        self.remove_effective = False
        with self.assertRaises(broker_module.Unavailable) as caught:
            self.runtime.disable_new("alice", deadline=4)
        self.assertEqual(caught.exception.code, "DISABLE_NOT_VERIFIED")
        self.assertEqual(len([call for call in self.calls if call[2] == "rmu"]), 2)

    def test_native_commit_after_removal_is_drift_not_membership_failure(self):
        original = self.api.remove
        def commit(tag, email, *, deadline):
            original(tag, email, deadline=deadline)
            if tag == "two":
                self.snapshot["policy"]["expiry"] += 30 * 86400000
        self.api.remove = commit
        with self.assertRaises(broker_module.Unavailable) as caught:
            self.runtime.disable_new("alice", deadline=4)
        self.assertEqual(caught.exception.code, "RUNTIME_DRIFT")
        self.assertTrue(all(not users for users in self.users.values()))
        # A complete repeat proves current policy and does not remove twice.
        self.assertEqual(self.runtime.disable_new("alice", deadline=4),
                         dict(primary="absent", reserve="absent"))
        self.assertEqual(len([call for call in self.calls if call[2] == "rmu"]), 2)

    def test_conflicting_identity_in_second_role_blocks_all_mutations(self):
        self.users["two"] = [self.user(email="alias@example.invalid")]
        with self.assertRaises(broker_module.Unavailable):
            self.runtime.disable_new("alice", deadline=4)
        self.assertFalse(any(call[2] == "rmu" for call in self.calls))

    def test_unknown_account_and_native_mapping_drift(self):
        with self.assertRaises(broker_module.Unavailable):
            self.runtime.disable_new("other", deadline=4)
        self.snapshot["roles"]["primary"]["tag"] = "changed"
        with self.assertRaises(broker_module.Unavailable):
            self.runtime.disable_new("alice", deadline=4)
        self.assertEqual(self.calls, [])

    def test_enabled_missing_tag_is_unknown_disabled_is_inactive(self):
        del self.users["two"]
        with self.assertRaises(broker_module.Unavailable):
            self.runtime.memberships("alice", deadline=4)
        self.snapshot["roles"]["reserve"]["inbound_enabled"] = False
        self.assertEqual(self.runtime.memberships("alice", deadline=4),
                         {"primary": "present", "reserve": "inactive"})

    def test_missing_capability_and_hash_mismatch(self):
        api = self.make_api()
        with self.assertRaises(broker_module.Unavailable):
            api.remove("one", "test@example.invalid", deadline=4)
        self.assertEqual(self.calls, [])
        wrong = dict(self.capability, binary_sha256="0" * 64)
        with self.assertRaises(broker_module.Unavailable):
            self.make_api(wrong)

    def test_full_adapter_refuses_missing_capability_and_shared_bindings(self):
        with self.assertRaises(broker_module.Unavailable):
            broker_module.XrayRuntimeAdapter(process=self.runtime.process, api=self.make_api(),
                                             snapshot_reader=lambda *args: None,
                                             bindings=self.bindings)
        duplicate = dict(self.bindings, other=self.bindings["alice"])
        with self.assertRaises(broker_module.Unavailable):
            broker_module.XrayRuntimeAdapter(process=self.runtime.process, api=self.api,
                                             snapshot_reader=lambda *args: None,
                                             bindings=duplicate)

    def test_empty_object_requires_exact_binary_evidence(self):
        api = self.make_api(self.capability, runner=lambda *args, **kwargs: b"{}")
        with self.assertRaises(broker_module.Unavailable):
            api.users("one", deadline=4)
        api = self.make_api(dict(self.capability, empty_users="omitted"),
                            runner=lambda *args, **kwargs: b"{}")
        self.assertEqual(api.users("one", deadline=4), [])

    def test_duplicate_unknown_and_malformed_users_rejected(self):
        for raw in (b'{"users":[],"users":[]}', b'{"users":null}', b'{"users":NaN}',
                    json.dumps({"users": [self.user(), self.user()]}).encode(),
                    json.dumps({"users": [dict(self.user(), level=1)]}).encode()):
            api = self.make_api(self.capability, runner=lambda *args, **kwargs: raw)
            with self.assertRaises(broker_module.Unavailable):
                api.users("one", deadline=4)

    def test_loopback_only_and_binary_replacement(self):
        with self.assertRaises(broker_module.Unavailable):
            broker_module.XrayApi(binary=self.binary, server="192.0.2.1:10085")
        self.binary.write_bytes(b"changed")
        with self.assertRaises(broker_module.Unavailable):
            self.api.tags(deadline=4)
        self.assertEqual(self.calls, [])

    def test_generation_drift_before_mutation_blocks_removal(self):
        original = self.api.tags

        def drift(**kwargs):
            self.gen = "changed"
            return original(**kwargs)

        self.api.tags = drift
        with self.assertRaises(broker_module.Unavailable):
            self.runtime.disable_new("alice", deadline=4)
        self.assertFalse(any(call[2] == "rmu" for call in self.calls))

    def test_lost_remove_response_not_retried(self):
        original = self.api.runner

        def lost(argv, **kwargs):
            value = original(argv, **kwargs)
            if argv[2] == "rmu":
                raise broker_module.Unavailable("COMMAND_TIMEOUT")
            return value

        self.api.runner = lost
        with self.assertRaises(broker_module.Unavailable):
            self.runtime.disable_new("alice", deadline=4)
        self.assertEqual(len([call for call in self.calls if call[2] == "rmu"]), 1)
        self.assertEqual(self.runtime.memberships("alice", deadline=4),
                         {"primary": "absent", "reserve": "present"})


class ProcessRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.proc = self.root / "proc"
        self.boot = "11111111-1111-1111-1111-111111111111"
        boot_path = self.proc / "sys/kernel/random/boot_id"
        boot_path.parent.mkdir(parents=True)
        boot_path.write_text(self.boot)
        self.binary = self.root / "approved"
        self.binary.write_text("test")
        self.reader = broker_module.LinuxProcessIdentity(proc=self.proc, binary=self.binary)
        self.stat(10, 100)
        self.stat(11, 200)
        children = self.proc / "10/task/10/children"
        children.parent.mkdir(parents=True)
        children.write_text("11")
        self.generation = self.boot + ":11:200:1:2"

    def stat(self, pid, ticks):
        path = self.proc / str(pid) / "stat"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(pid) + " (name (with) spaces) "
                        + " ".join(["S"] + ["0"] * 18 + [str(ticks)]))

    def test_old_process_alive_binary_identity_not_required(self):
        self.assertFalse(self.reader.old_gone(self.generation))
        self.stat(11, 201)
        self.assertTrue(self.reader.old_gone(self.generation))

    def test_missing_pid_but_incomplete_existing_directory_is_unknown(self):
        (self.proc / "11/stat").unlink()
        with self.assertRaises(broker_module.Unavailable):
            self.reader.old_gone(self.generation)
        (self.proc / "11").rmdir()
        self.assertTrue(self.reader.old_gone(self.generation))

    def test_boot_change_means_old_identity_gone(self):
        (self.proc / "sys/kernel/random/boot_id").write_text(
            "22222222-2222-2222-2222-222222222222")
        self.assertTrue(self.reader.old_gone(self.generation))

    def test_malformed_identity_or_stat_is_unavailable(self):
        for value in ("g", self.boot + ":0:200:1:2", self.boot + ":11:0:1:2"):
            with self.assertRaises(broker_module.Unavailable):
                self.reader.old_gone(value)
        (self.proc / "11/stat").write_text("truncated")
        with self.assertRaises(broker_module.Unavailable):
            self.reader.old_gone(self.generation)

    def test_boot_changes_during_proof_rejected(self):
        with patch.object(self.reader, "boot", side_effect=[self.boot, "other"]):
            with self.assertRaises(broker_module.Unavailable):
                self.reader.old_gone(self.generation)

    def test_discovery_requires_exactly_one_approved_child(self):
        os.link(self.binary, self.proc / "11/exe")
        result = self.reader.discover(10)
        self.assertEqual(result.split(":")[:3], [self.boot, "11", "200"])
        self.stat(12, 300)
        os.link(self.binary, self.proc / "12/exe")
        (self.proc / "10/task/10/children").write_text("11 12")
        with self.assertRaises(broker_module.Unavailable):
            self.reader.discover(10)

    def test_fixed_argv_and_shared_deadline_no_retry(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return b"10\n"

        with patch.object(self.reader, "discover", return_value=self.generation):
            runtime = broker_module.FixedProcessRuntime(reader=self.reader, runner=runner,
                                                       monotonic=lambda: 1)
            self.assertEqual(runtime.generation(deadline=4), self.generation)
            runtime.restart(deadline=4)
        self.assertEqual(calls[0], (["/bin/systemctl", "show", "x-ui",
                                    "--property=MainPID", "--value"],
                                   {"deadline": 4, "limit": 128}))
        self.assertEqual(calls[1][0], ["/bin/systemctl", "restart", "x-ui"])
        with self.assertRaises(broker_module.Unavailable):
            runtime.restart(deadline=1)
        self.assertEqual(len(calls), 2)

    def test_restart_unknown_outcome_not_retried(self):
        with patch.object(broker_module, "bounded_command",
                          side_effect=broker_module.Unavailable("COMMAND_TIMEOUT")) as runner:
            runtime = broker_module.FixedProcessRuntime(runner=runner, monotonic=lambda: 1)
            with self.assertRaises(broker_module.Unavailable):
                runtime.restart(deadline=4)
            self.assertEqual(runner.call_count, 1)

    @unittest.skipUnless(sys.platform == "linux", "Real Linux /proc child identity")
    def test_actual_child_generation_alive_then_reaped(self):
        process = subprocess.Popen([sys.executable, "-I", "-c", "import time;time.sleep(20)"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            reader = broker_module.LinuxProcessIdentity(binary=Path(sys.executable).resolve())
            generation = reader.discover(os.getpid())
            self.assertFalse(reader.old_gone(generation))
            process.terminate()
            process.wait(timeout=3)
            self.assertTrue(reader.old_gone(generation))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)

    @unittest.skipUnless(sys.platform == "linux", "Linux bounded subprocess")
    def test_runner_success_failure_overflow_and_timeout(self):
        def run(code, *, limit=4096, seconds=1):
            return broker_module.bounded_command([sys.executable, "-I", "-c", code],
                                                 deadline=time.monotonic() + seconds, limit=limit)

        self.assertEqual(run("print('ok')"), b"ok\n")
        for code, expected, kwargs in (
                ("raise SystemExit(2)", "COMMAND_FAILED", {}),
                ("print('x'*5000)", "COMMAND_OUTPUT_TOO_LARGE", {}),
                ("import time;time.sleep(20)", "COMMAND_TIMEOUT", {"seconds": 0.1}),
                ("import os,time;os.close(1);os.close(2);time.sleep(20)",
                 "COMMAND_TIMEOUT", {"seconds": 0.1})):
            with self.subTest(code=code), self.assertRaises(broker_module.Unavailable) as caught:
                run(code, **kwargs)
            self.assertEqual(caught.exception.code, expected)


class TransportTests(unittest.TestCase):
    def pair(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        return left, right

    def raw(self, payload):
        left, right = self.pair()
        right.sendall(struct.pack("!I", len(payload)) + payload)
        return broker_module.read_frame(left, deadline=time.monotonic() + 1)

    def test_fragmented_valid_frame(self):
        left, right = self.pair()
        payload = b'{"schema_version":1,"operation":"generation"}'
        frame = struct.pack("!I", len(payload)) + payload
        right.sendall(frame[:2])
        right.sendall(frame[2:7])
        right.sendall(frame[7:])
        self.assertEqual(broker_module.read_frame(left, deadline=time.monotonic() + 1),
                         {"schema_version": 1, "operation": "generation"})

    def test_duplicate_keys_nonfinite_utf8_and_nested_duplicates_rejected(self):
        for payload in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}',
                        b'{"a":"\xff"}', b'[]', b'{"a":{"b":1,"b":2}}'):
            with self.subTest(payload=payload), self.assertRaises(broker_module.Unavailable):
                self.raw(payload)

    def test_oversize_rejected_before_body(self):
        left, right = self.pair()
        right.sendall(struct.pack("!I", broker_module.FRAME_LIMIT + 1))
        with self.assertRaises(broker_module.Unavailable) as caught:
            broker_module.read_frame(left, deadline=time.monotonic() + 1)
        self.assertEqual(caught.exception.code, "FRAME_TOO_LARGE")

    def test_truncated_frame(self):
        left, right = self.pair()
        right.sendall(struct.pack("!I", 20) + b'{')
        right.shutdown(socket.SHUT_WR)
        with self.assertRaises(broker_module.Unavailable) as caught:
            broker_module.read_frame(left, deadline=time.monotonic() + 1)
        self.assertEqual(caught.exception.code, "INCOMPLETE_FRAME")

    def test_incomplete_header_has_absolute_deadline(self):
        left, right = self.pair()
        right.sendall(b'\x00')
        began = time.monotonic()
        with self.assertRaises((TimeoutError, broker_module.Unavailable)):
            broker_module.read_frame(left, deadline=began + 0.05)
        self.assertLess(time.monotonic() - began, 0.5)

    def test_write_roundtrip_and_response_cap(self):
        left, right = self.pair()
        broker_module.write_frame(right, {"status": "unavailable"},
                                  deadline=time.monotonic() + 1)
        self.assertEqual(broker_module.read_frame(left, deadline=time.monotonic() + 1),
                         {"status": "unavailable"})
        with self.assertRaises(broker_module.Unavailable):
            broker_module.write_frame(right, {"data": "x" * broker_module.FRAME_LIMIT},
                                      deadline=time.monotonic() + 1)

    def test_activation_missing_has_no_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(broker_module.Unavailable) as caught:
                broker_module.activated_listener(path="/run/quota/broker.sock", group_id=0)
        self.assertEqual(caught.exception.code, "SOCKET_ACTIVATION_REQUIRED")

    @unittest.skipUnless(sys.platform == "linux", "Linux kernel UID transport")
    def test_authenticated_dispatch_once_and_pipelined_request_ignored(self):
        class RecordingEndpoint:
            worker_uid, portal_uid = os.getuid(), os.getuid() + 1
            calls = []

            def handle(self, request, *, peer_uid):
                self.calls.append((request, peer_uid))
                return {"schema_version": 1, "status": "ok", "result": {}}

        endpoint = RecordingEndpoint()
        left, right = self.pair()
        for _ in range(2):
            broker_module.write_frame(right, {"operation": "generation"},
                                      deadline=time.monotonic() + 1)
        broker_module.UnixTransport(endpoint).serve_connection(left)
        result = broker_module.read_frame(right, deadline=time.monotonic() + 1)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(endpoint.calls, [({"operation": "generation"}, os.getuid())])

    @unittest.skipUnless(sys.platform == "linux", "Linux kernel UID transport")
    def test_forbidden_uid_rejected_before_payload_read(self):
        class ForbiddenEndpoint:
            worker_uid, portal_uid = os.getuid() + 1, os.getuid() + 2

            def handle(self, request, *, peer_uid):
                raise AssertionError("must not dispatch")

        left, right = self.pair()
        broker_module.UnixTransport(ForbiddenEndpoint()).serve_connection(left)
        result = broker_module.read_frame(right, deadline=time.monotonic() + 1)
        self.assertEqual(result["error"]["code"], "PEER_FORBIDDEN")

    @unittest.skipUnless(sys.platform == "linux", "Linux authenticated framing")
    def test_malformed_and_slow_frames_never_dispatch(self):
        class Endpoint:
            worker_uid, portal_uid = os.getuid(), os.getuid() + 1

            def handle(self, request, *, peer_uid):
                raise AssertionError("must not dispatch")

        for raw, code in ((b'\x00', "FRAME_TIMEOUT"),
                          (struct.pack("!I", 13) + b'{"a":1,"a":2}', "INVALID_FRAME")):
            left, right = self.pair()
            right.sendall(raw)
            with patch.object(broker_module, "IO_SECONDS", 0.05):
                broker_module.UnixTransport(Endpoint()).serve_connection(left)
            result = broker_module.read_frame(right, deadline=time.monotonic() + 1)
            self.assertEqual(result["error"]["code"], code)

    @unittest.skipUnless(sys.platform == "linux", "Linux authenticated response loss")
    def test_lost_response_never_retries_dispatch(self):
        class Endpoint:
            worker_uid, portal_uid = os.getuid(), os.getuid() + 1
            calls = 0

            def handle(self, request, *, peer_uid):
                self.calls += 1
                return {"status": "ok"}

        endpoint = Endpoint()
        left, right = self.pair()
        broker_module.write_frame(right, {"operation": "generation"},
                                  deadline=time.monotonic() + 1)
        right.close()
        broker_module.UnixTransport(endpoint).serve_connection(left)
        self.assertEqual(endpoint.calls, 1)

    @unittest.skipUnless(sys.platform == "linux", "Linux socket ACL")
    def test_world_accessible_listener_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                listener.listen(1)
                path.chmod(0o666)
                with self.assertRaises(broker_module.Unavailable) as caught:
                    broker_module.validate_listener(listener, path=path, group_id=os.getgid())
                self.assertEqual(caught.exception.code, "SOCKET_ACL_UNAVAILABLE")

    @unittest.skipUnless(sys.platform == "linux", "Linux listener identity")
    def test_socketpair_and_wrong_path_rejected(self):
        left, _ = self.pair()
        with self.assertRaises(broker_module.Unavailable):
            broker_module.validate_listener(left, path="/run/quota/broker.sock", group_id=0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                listener.listen(1)
                with self.assertRaises(broker_module.Unavailable):
                    broker_module.validate_listener(listener, path=path.with_name("other"),
                                                    group_id=os.getgid())


if __name__ == "__main__":
    unittest.main()
