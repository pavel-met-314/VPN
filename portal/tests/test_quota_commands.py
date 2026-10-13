import sqlite3
from contextlib import closing
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.quota_commands import DAY_MS, QuotaCommands
from app.quota_store import QuotaStore


class QuotaCommandsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "quota.db"
        self.store = QuotaStore(self.path)
        self.store.migrate("m", account="alice", node="one", period="p", generation="g",
                           legacy_bytes=10, limit_bytes=100,
                           counters={"uplink": 0, "downlink": 0},
                           legacy_read_ms=1000, raw_read_ms=1000)
        self.commands = QuotaCommands(self.path)

    def prepare(self, command="c", **changes):
        args = dict(account="alice", email="alice-test", action="extend", days=30,
                    current_expiry=2000, current_enable=True, current_paid=False,
                    native_depleted=False, now_ms=1000)
        args.update(changes)
        return self.commands.prepare(command, **args)

    def test_target_and_replay_ignore_new_observations_and_clock(self):
        first = self.prepare(action="approve_payment", payment_request_id=5, actor_id=1)
        self.assertEqual(first["target"], dict(expiry=2000 + 30 * DAY_MS, enable=True, paid=False))
        self.commands = QuotaCommands(self.path)
        self.assertEqual(first, self.prepare(action="approve_payment", payment_request_id=5, actor_id=1, now_ms=99999,
                                            current_expiry=999999, current_enable=False))
        for change in ({"days": 31}, {"email": "other"}, {"payment_request_id": 6}, {"actor_id": 2}):
            retry = dict(action="approve_payment", actor_id=1, payment_request_id=5)
            retry.update(change)
            with self.assertRaisesRegex(ValueError, "IDEMPOTENCY_CONFLICT"):
                self.prepare(**retry)
        with self.assertRaisesRegex(ValueError, "BUSY"):
            self.prepare("second")

    def test_concurrent_same_id_commits_one_target(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.prepare(), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 1)

    def test_concurrent_different_ids_allow_one_prepared_command(self):
        def attempt(index):
            try:
                return self.prepare(str(index))["state"]
            except ValueError as error:
                return str(error)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(attempt, range(4)))
        self.assertEqual(results.count("prepared"), 1)
        self.assertEqual(results.count("ACCOUNT_COMMAND_BUSY"), 3)

    def test_extend_keeps_quota_manual_and_pending(self):
        self.store.set_reason("manual", account="alice", reason="manual", blocked=True, now_ms=1000)
        self.store.observe("full", account="alice", node="one", generation="g",
                           counters={"uplink": 90, "downlink": 0}, observed_ms=1000)
        before = self.store.snapshot("alice", 1000)
        result = self.prepare()
        self.assertFalse(result["target"]["enable"])
        self.assertEqual(result["blocked_reasons"], ["manual", "quota"])
        after = self.store.snapshot("alice", 1000)
        self.assertEqual(after.pop("pending_commands"), ["c"])
        before.pop("pending_commands")
        self.assertEqual(before, after)

    def test_stale_finite_and_unlimited(self):
        self.assertFalse(self.prepare(now_ms=16001)["target"]["enable"])
        self.store.migrate("u", account="free", node="one", period="p", generation="g",
                           legacy_bytes=10, limit_bytes=0, counters={"uplink": 0, "downlink": 0},
                           legacy_read_ms=1000, raw_read_ms=1000)
        self.assertTrue(self.prepare("u", account="free", now_ms=90000)["target"]["enable"])

    def test_pending_after_unblock_prevents_enable(self):
        self.store.set_reason("off", account="alice", reason="manual", blocked=True, now_ms=1000)
        self.store.set_reason("on", account="alice", reason="manual", blocked=False, now_ms=1000)
        self.assertFalse(self.prepare()["target"]["enable"])

    def test_native_disabled_or_depleted_prevents_enable(self):
        self.assertFalse(self.prepare(current_enable=False)["target"]["enable"])
        # A different migrated account avoids the deliberate busy rule.
        self.store.migrate("b", account="bob", node="one", period="p", generation="g",
                           legacy_bytes=0, limit_bytes=100, counters={"uplink": 0, "downlink": 0},
                           legacy_read_ms=1000, raw_read_ms=1000)
        self.assertFalse(self.prepare("b", account="bob", native_depleted=True)["target"]["enable"])

    def test_non_extend_actions_preserve_or_disable_access(self):
        for action, target in (
            ("require_payment", dict(expiry=0, paid=True, enable=False)),
            ("set_free", dict(expiry=0, paid=False, enable=False)),
            ("disable", dict(expiry=2000, paid=False, enable=False)),
        ):
            with self.subTest(action=action):
                # Each action gets an independent account.
                self.store.migrate(action, account=action, node="one", period="p", generation="g",
                                   legacy_bytes=0, limit_bytes=100, counters={"uplink": 0, "downlink": 0},
                                   legacy_read_ms=1000, raw_read_ms=1000)
                result = self.prepare(action, account=action, action=action, days=0, current_enable=False)
                self.assertEqual(result["target"], target)

    def test_invalid_inputs_and_missing_account_leave_no_command(self):
        for changes in ({"days": True}, {"days": 0}, {"days": 36501},
                        {"current_expiry": 2**63-1}, {"native_depleted": 1},
                        {"action": "reset"}, {"payment_request_id": 0},
                        {"account": "missing"}, {"now_ms": 999}):
            with self.subTest(changes=changes), self.assertRaises((ValueError, LookupError)):
                self.prepare(**changes)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 0)

    def test_missing_or_corrupt_database_not_replaced(self):
        missing = self.path.with_name("missing.db")
        with self.assertRaises(sqlite3.Error):
            QuotaCommands(missing)
        self.assertFalse(missing.exists())
        corrupt = self.path.with_name("corrupt.db")
        corrupt.write_bytes(b"synthetic corruption")
        with self.assertRaises(sqlite3.Error):
            QuotaCommands(corrupt)
        self.assertEqual(corrupt.read_bytes(), b"synthetic corruption")

    def test_process_crash_before_and_after_commit(self):
        code = '''
import os, sys
from pathlib import Path
from app.quota_commands import QuotaCommands
c = QuotaCommands(Path(sys.argv[1]))
c.prepare('crash', account='alice', email='alice-test', action='extend', days=30,
 current_expiry=2000, current_enable=True, current_paid=False,
 native_depleted=False, now_ms=1000,
 fault=(lambda: os._exit(23)) if sys.argv[2]=='before' else None)
os._exit(24)
'''
        before = self.store.snapshot("alice", 1000)
        result = subprocess.run([sys.executable, "-c", code, str(self.path), "before"], capture_output=True)
        self.assertEqual(result.returncode, 23, result.stderr)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 0)
        result = subprocess.run([sys.executable, "-c", code, str(self.path), "after"], capture_output=True)
        self.assertEqual(result.returncode, 24, result.stderr)
        replay = self.prepare("crash", now_ms=90000, current_expiry=999999)
        self.assertEqual(replay["target"]["expiry"], 2000 + 30 * DAY_MS)
        after = self.store.snapshot("alice", 1000)
        self.assertEqual(after.pop("pending_commands"), ["crash"])
        self.assertTrue(after.pop("apply_pending"))
        before.pop("pending_commands")
        before.pop("apply_pending")
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
