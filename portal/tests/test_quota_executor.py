import copy
import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import test_connections as connection_fixtures
from app.quota_commands import QuotaCommands
from app.quota_executor import QuotaExecutor
from app.quota_gate import WorkerBusy, WorkerGate
from app.quota_store import QuotaStore
from app.quota_service import QuotaService
from app.xui_admin import XuiAdmin, XuiTargetDrift, XuiNativeDepleted


class QuotaExecutorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = connection_fixtures.ConnectionsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = Path(self.fixture.directory.name)
        self.path = self.root / "quota.db"
        self.gate = WorkerGate(self.root / "worker.lock")
        self.store = QuotaStore(self.path, gate=self.gate)
        self.store.migrate("m", account="alice", node="one", period="p", generation="g",
                           legacy_bytes=10, limit_bytes=100,
                           counters={"uplink": 0, "downlink": 0},
                           legacy_read_ms=1000, raw_read_ms=1000)
        self.commands = QuotaCommands(self.path, gate=self.gate)
        self.now = 1000
        self.runtime = Mock(side_effect=self.proof)
        self.policy = Mock(side_effect=lambda p, e: dict(
            verified=True, paid=e["target"]["paid"], command_id=p["command_id"],
            payment_request_id=p["payment_request_id"]))
        self.executor = QuotaExecutor(self.commands, self.store, self.fixture.admin,
                                     gate=self.gate, runtime_verifier=self.runtime,
                                     policy_finalizer=self.policy, clock=lambda: self.now, expected_roles=("primary", "reserve"))

    def proof(self, prepared, execution):
        return dict(schema_version=2, verified=True, generation="synthetic-generation",
                    checked_at=self.now, new_connections_state_verified=True,
                    existing_sessions_terminated=False,
                    roles_checked=dict(primary="present" if execution["applied"]["enable"] else "absent",
                                       reserve="inactive"),
                    policy={k: execution["applied"][k] for k in ("fingerprint", "expiry", "enable")})

    def prepare(self, command="c"):
        native = self.fixture.admin.capture_target_state(inbound_remark="main", client_email="alice-test")
        return self.commands.prepare(command, account="alice", email="alice-test", action="extend",
                                     days=30, current_expiry=native["expiry"], current_enable=native["enable"],
                                     current_paid=False, native_depleted=native["native_depleted"], now_ms=self.now,
                                     source_fingerprint=native["fingerprint"], actor_id=1)

    def run_command(self, command="c", **kwargs):
        return self.executor.run(command, inbound_remark="main", **kwargs)

    def test_confirmed_replay_and_next_command(self):
        prepared = self.prepare()
        with patch.object(self.fixture.admin, "restart_xui") as restart:
            result = self.run_command()
            self.assertEqual(result["state"], "confirmed")
            self.fixture.assert_synced(prepared["target"]["expiry"], True)
            calls = self.policy.call_count
            self.assertEqual(result, self.run_command())
            self.assertEqual(self.policy.call_count, calls)
            restart.assert_not_called()
        self.prepare("next")
        self.assertEqual(self.commands.prepare("c", account="alice", email="alice-test", action="extend",
                         days=30, current_expiry=0, current_enable=False, current_paid=False,
                         native_depleted=False, now_ms=1000, actor_id=1), prepared)

    def test_new_quota_before_execute_downgrades_without_clearing(self):
        self.prepare()
        self.store.observe("full", account="alice", node="one", generation="g",
                           counters={"uplink": 90, "downlink": 0}, observed_ms=1000)
        result = self.run_command()
        self.assertEqual(result["state"], "confirmed")
        self.assertFalse(result["execution"]["target"]["enable"])
        self.assertIn("quota", self.store.snapshot("alice", 1000)["blocked_reasons"])

    def test_manual_added_by_finalizer_is_never_cleared(self):
        self.prepare()
        def policy(prepared, execution):
            self.store.set_reason("manual", account="alice", reason="manual", blocked=True, now_ms=1000)
            return dict(verified=True, paid=True, command_id="c", payment_request_id=None)
        self.policy.side_effect = policy
        result = self.run_command()
        self.assertEqual(result["state"], "confirmed")
        self.assertFalse(result["execution"]["target"]["enable"])
        self.assertIn("manual", self.store.snapshot("alice", 1000)["blocked_reasons"])

    def test_new_revision_is_not_period_drift(self):
        self.prepare()
        self.store.observe("o", account="alice", node="one", generation="g",
                           counters={"uplink": 1, "downlink": 0}, observed_ms=1000)
        self.assertEqual(self.run_command()["state"], "confirmed")

    def test_period_change_blocks_and_keeps_busy(self):
        self.prepare()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("UPDATE periods SET period='new'")
            connection.execute("UPDATE accounts SET period='new'")
            connection.commit()
        self.assertEqual(self.run_command()["state"], "blocked")
        with self.assertRaisesRegex(ValueError, "BUSY"):
            self.prepare("next")

    def test_stale_downgrade(self):
        self.prepare()
        self.now = 16001
        self.assertFalse(self.run_command()["execution"]["target"]["enable"])

    def test_pending_command_blocks_read_view_until_confirmed(self):
        self.prepare()
        service = QuotaService(self.store)
        traffic = self.fixture.xui.get_client_traffic("alice-test")
        self.assertEqual(service.access("alice", traffic=traffic, requires_payment=False,
                                       now_ms=1000).status, "unknown")
        self.run_command()
        self.assertTrue(service.access("alice", traffic=traffic, requires_payment=False,
                                       now_ms=1000).allowed)

    def test_slow_final_runtime_and_native_depletion_force_disabled_target(self):
        self.prepare()
        calls = 0
        def proof(prepared, execution):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.now = 16001
                with self.fixture.connect() as connection:
                    connection.execute("UPDATE client_traffics SET up=1000")
            return self.proof(prepared, execution)
        self.runtime.side_effect = proof
        result = self.run_command()
        self.assertEqual(result["state"], "confirmed")
        self.assertFalse(result["execution"]["target"]["enable"])

    def test_runtime_generation_change_keeps_awaiting_policy(self):
        self.prepare()
        calls = 0
        def proof(prepared, execution):
            nonlocal calls
            calls += 1
            result = self.proof(prepared, execution)
            if calls == 3:
                result["generation"] = "changed-generation"
            return result
        self.runtime.side_effect = proof
        self.assertEqual(self.run_command()["state"], "awaiting_policy")

    def test_adapter_failure_leaves_durable_applying_for_retry(self):
        self.prepare()
        with patch.object(self.fixture.admin, "apply_absolute_target", side_effect=sqlite3.OperationalError("synthetic")):
            with self.assertRaises(sqlite3.Error):
                self.run_command()
        self.assertEqual(self.commands.get("c")["state"], "applying")
        self.assertEqual(self.run_command()["state"], "confirmed")

    def test_unknown_ledger_does_not_write_xui(self):
        self.prepare()
        with patch.object(self.store, "snapshot", side_effect=sqlite3.DatabaseError("synthetic")), \
                patch.object(self.fixture.admin, "apply_absolute_target") as apply:
            self.assertEqual(self.run_command()["state"], "blocked")
            apply.assert_not_called()

    def test_runtime_and_policy_unavailable_never_confirm(self):
        self.prepare()
        self.runtime.side_effect = lambda p, e: {"verified": True}  # is-active equivalent is insufficient
        self.assertEqual(self.run_command()["state"], "awaiting_runtime")
        self.policy.assert_not_called()
        self.runtime.side_effect = self.proof
        self.policy.side_effect = lambda p, e: None
        self.assertEqual(self.run_command()["state"], "awaiting_policy")
        self.policy.side_effect = lambda p, e: dict(verified=True, paid=True, command_id="c", payment_request_id=None)
        self.assertEqual(self.run_command()["state"], "confirmed")

    def test_drift_on_second_binding_blocks(self):
        self.prepare()
        with self.fixture.connect() as connection:
            settings = json.loads(connection.execute("SELECT settings FROM inbounds WHERE id=2").fetchone()[0])
            settings["clients"][0]["enable"] = False
            connection.execute("UPDATE inbounds SET settings=? WHERE id=2", (json.dumps(settings),))
        self.assertEqual(self.run_command()["state"], "blocked")

    def test_drift_before_first_apply_and_legacy_missing_fingerprint_block(self):
        self.prepare()
        with self.fixture.connect() as connection:
            for row in connection.execute("SELECT id,settings FROM inbounds").fetchall():
                settings = json.loads(row[1])
                settings["clients"][0]["id"] = "changed-synthetic"
                connection.execute("UPDATE inbounds SET settings=? WHERE id=?", (json.dumps(settings), row[0]))
            connection.execute("UPDATE clients SET uuid='changed-synthetic'")
        self.assertEqual(self.run_command()["execution"]["issue"], "SOURCE_DRIFT")
        # A migrated old record lacks evidence; don't silently adopt a new fingerprint.
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("UPDATE commands SET state='prepared',execution=NULL")
            record = json.loads(connection.execute("SELECT result FROM commands").fetchone()[0])
            record["source"].pop("fingerprint")
            connection.execute("UPDATE commands SET result=?", (json.dumps(record),))
            connection.commit()
        self.assertEqual(self.run_command()["execution"]["issue"], "SOURCE_FINGERPRINT_REQUIRED")

    def test_fingerprint_detects_uuid_change_after_partial_apply(self):
        self.prepare()
        self.runtime.side_effect = lambda p, e: None
        self.run_command()
        with self.fixture.connect() as connection:
            settings = json.loads(connection.execute("SELECT settings FROM inbounds WHERE id=2").fetchone()[0])
            settings["clients"][0]["id"] = "changed-synthetic"
            connection.execute("UPDATE inbounds SET settings=? WHERE id=2", (json.dumps(settings),))
        self.assertEqual(self.run_command()["state"], "blocked")

    def test_absolute_adapter_compare_and_rollback(self):
        admin = self.fixture.admin
        native = admin.capture_target_state(inbound_remark="main", client_email="alice-test")
        target = dict(expiry=native["expiry"] + 1000, enable=True)
        with self.fixture.connect() as connection:
            connection.executescript("""CREATE TRIGGER reject_second BEFORE UPDATE ON inbounds
                WHEN NEW.id=2 BEGIN SELECT RAISE(ABORT,'synthetic'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            admin.apply_absolute_target(inbound_remark="main", client_email="alice-test", expected=native, target=target)
        self.fixture.assert_synced(native["expiry"], True)
        with self.assertRaises(XuiTargetDrift):
            admin.apply_absolute_target(inbound_remark="main", client_email="alice-test",
                                        expected=dict(native, expiry=0), target=target)

    def test_native_depletion_race_rejects_enable(self):
        native = self.fixture.admin.capture_target_state(inbound_remark="main", client_email="alice-test")
        with self.fixture.connect() as connection:
            connection.execute("UPDATE client_traffics SET up=1000")
        with self.assertRaises(XuiNativeDepleted):
            self.fixture.admin.apply_absolute_target(inbound_remark="main", client_email="alice-test",
                expected=native, target=dict(expiry=native["expiry"], enable=True))

    def test_shared_gate_is_required_and_collector_cannot_overlap(self):
        with self.assertRaises(ValueError):
            QuotaExecutor(QuotaCommands(self.path), self.store, self.fixture.admin, gate=self.gate,
                          runtime_verifier=self.runtime, policy_finalizer=self.policy, clock=lambda: 1000, expected_roles=("primary", "reserve"))
        code = '''
import sys
from pathlib import Path
from app.quota_gate import WorkerGate, WorkerBusy
from app.quota_store import QuotaStore
try:
 QuotaStore(Path(sys.argv[1]), gate=WorkerGate(Path(sys.argv[2]))).tick('child', account='alice', now_ms=1000)
except WorkerBusy:
 sys.exit(23)
'''
        with self.gate.hold():
            result = subprocess.run([sys.executable, "-c", code, str(self.path), str(self.gate.path)], capture_output=True)
            self.assertEqual(result.returncode, 23, result.stderr)
        with self.gate.hold():
            with self.gate.hold():
                self.store.tick("parent", account="alice", now_ms=1000)

    def test_real_process_crash_each_durable_stage_then_resume(self):
        code = '''
import os, sys
from pathlib import Path
from app.quota_gate import WorkerGate
from app.quota_store import QuotaStore
from app.quota_commands import QuotaCommands
from app.quota_executor import QuotaExecutor
from app.xui_admin import XuiAdmin
g=WorkerGate(Path(sys.argv[3]))
s=QuotaStore(Path(sys.argv[1]),gate=g)
c=QuotaCommands(Path(sys.argv[1]),gate=g)
def runtime(p,e):
 return dict(schema_version=2,verified=True,generation='synthetic-generation',checked_at=1000,new_connections_state_verified=True,existing_sessions_terminated=False,roles_checked=dict(primary='present' if e['applied']['enable'] else 'absent',reserve='inactive'),policy={k:e['applied'][k] for k in ('fingerprint','expiry','enable')})
def policy(p,e):
 return dict(verified=True,paid=e['target']['paid'],command_id=p['command_id'],payment_request_id=p['payment_request_id'])
def fault(stage):
 if stage==sys.argv[5]: os._exit(23)
QuotaExecutor(c,s,XuiAdmin(Path(sys.argv[2])),gate=g,runtime_verifier=runtime,
 policy_finalizer=policy,clock=lambda:1000,expected_roles=('primary','reserve')).run(sys.argv[4],inbound_remark='main',fault=fault)
'''
        for stage in ("applying", "xui_committed", "awaiting_runtime", "awaiting_policy", "policy_applied", "confirmed"):
            with self.subTest(stage=stage):
                prepared = self.prepare(stage)
                result = subprocess.run([sys.executable, "-c", code, str(self.path), str(self.fixture.path),
                                         str(self.gate.path), stage, stage], capture_output=True)
                self.assertEqual(result.returncode, 23, result.stderr)
                resumed = self.run_command(stage)
                self.assertEqual(resumed["state"], "confirmed")
                self.fixture.assert_synced(prepared["target"]["expiry"], True)

    def test_legacy_schema_migration_crash_and_replay(self):
        prepared = self.prepare()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("""DROP TABLE command_schema;
                DROP INDEX commands_active; ALTER TABLE commands RENAME TO newer;
                CREATE TABLE commands(id TEXT PRIMARY KEY,account TEXT NOT NULL,payload TEXT NOT NULL,
                    result TEXT NOT NULL,state TEXT NOT NULL CHECK(state='prepared'),UNIQUE(account));
                INSERT INTO commands SELECT id,account,payload,result,state FROM newer;
                DROP TABLE newer;""")
        code = '''
import os,sys
from pathlib import Path
from app.quota_commands import QuotaCommands
QuotaCommands(Path(sys.argv[1]),migration_fault=lambda:os._exit(23))
'''
        result = subprocess.run([sys.executable, "-c", code, str(self.path)], capture_output=True)
        self.assertEqual(result.returncode, 23, result.stderr)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(len(connection.execute("PRAGMA table_info(commands)").fetchall()), 5)
        migrated = QuotaCommands(self.path, gate=self.gate)
        self.assertEqual(migrated.get("c")["prepared"], prepared)
        QuotaCommands(self.path, gate=self.gate)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("UPDATE command_schema SET version=99")
            connection.commit()
        with self.assertRaisesRegex(ValueError, "UNKNOWN_COMMAND_SCHEMA"):
            QuotaCommands(self.path, gate=self.gate)


if __name__ == "__main__":
    unittest.main()
