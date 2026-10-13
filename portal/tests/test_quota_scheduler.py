import threading
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import Mock

import test_quota_intents as fixtures
from app.quota_collector import QuotaCollector
from app.quota_scheduler import CombinedBackend, ExpiryBackend, WorkerScheduler
from app.quota_transport import Command, Principal
from app.quota_worker import InboxWorker


class SchedulerTests(fixtures.IntentFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.mono = 0.0
        self.stats = Mock(return_value={"uplink": 0, "downlink": 0})
        self.collector = QuotaCollector(
            store=self.fixture.store, gate=self.fixture.gate, accounts={"alice": "alice-test"},
            node="one", generation_reader=lambda: "g", stats_reader=self.stats,
            clock=self.worker_fixture.clock, monotonic=lambda: self.mono)
        combined = CombinedBackend(self.worker_fixture.backend, ExpiryBackend(self.safety))
        self.worker = InboxWorker(self.worker_fixture.inbox,
                                  self.worker_fixture.authorization, combined)
        self.scheduler = WorkerScheduler(safety=self.safety, worker=self.worker,
                                         collector=self.collector, monotonic=lambda: self.mono)

    def publisher(self):
        broker = Mock()
        broker.publish_observation.return_value = {"status": "published", "replayed": False}
        scheduler = WorkerScheduler(safety=self.safety, worker=self.worker,
                                    collector=self.collector, broker=broker,
                                    monotonic=lambda: self.mono)
        return scheduler, broker

    def test_publication_references_committed_event_after_gate_release(self):
        scheduler, broker = self.publisher()
        released = []

        def publish(account, event_id, *, deadline):
            with closing(sqlite3.connect(self.safety.path)) as conn:
                payload, result = conn.execute(
                    "SELECT payload,result FROM events WHERE id=?", (event_id,)).fetchone()
            self.assertEqual(json.loads(payload)["operation"], "observe")
            self.assertIsNone(json.loads(result)["observation_issue"])
            self.assertEqual(json.loads(result)["account"], account)

            def acquire():
                with self.safety.gate.hold():
                    released.append(True)

            thread = threading.Thread(target=acquire)
            thread.start()
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(released, [True])
            self.assertLessEqual(deadline, 5)
            return {"status": "published", "replayed": False}

        broker.publish_observation.side_effect = publish
        self.assertEqual(scheduler.cycle()["publication"], "published")
        broker.reconcile_fence.assert_not_called()

    def test_incomplete_observation_never_published(self):
        scheduler, broker = self.publisher()
        self.stats.side_effect = OSError("private")
        self.assertEqual(scheduler.cycle()["publication"], "OBSERVATION_NOT_COMPLETE")
        broker.publish_observation.assert_not_called()

    def test_publication_failure_keeps_event_and_does_not_retry_on_heartbeat(self):
        scheduler, broker = self.publisher()
        broker.publish_observation.side_effect = OSError("private")
        with self.assertLogs("app.quota_scheduler", level="WARNING"):
            self.assertEqual(scheduler.cycle()["publication"], "BROKER_UNAVAILABLE")
        self.assertEqual(self.fixture.store.snapshot("alice", 1000)["valid_at"], 1000)
        self.mono = 1
        scheduler.cycle()
        self.assertEqual(broker.publish_observation.call_count, 1)

    def test_publication_uses_cycle_budget_and_overrun_skips_command(self):
        scheduler, broker = self.publisher()

        def publish(*args, **kwargs):
            self.assertEqual(kwargs["deadline"], 4)
            self.mono = 6
            return {"status": "published", "replayed": False}

        broker.publish_observation.side_effect = publish
        result = scheduler.cycle()
        self.assertEqual(result["code"], "CYCLE_BUDGET_EXCEEDED")
        self.assertNotIn("command", result)

    def test_invalid_publication_reply_does_not_claim_published(self):
        scheduler, broker = self.publisher()
        broker.publish_observation.return_value = {"status": "published", "replayed": 1}
        with self.assertLogs("app.quota_scheduler", level="WARNING"):
            self.assertEqual(scheduler.cycle()["publication"], "BROKER_UNAVAILABLE")

    def test_observation_due_interval_and_heartbeat_never_refreshes_valid_at(self):
        self.fixture.now = 2000
        self.scheduler.cycle()
        self.assertEqual(self.stats.call_count, 1)
        self.fixture.now = 3000
        self.mono = 1
        self.scheduler.cycle()
        self.assertEqual(self.stats.call_count, 1)
        self.assertEqual(self.fixture.store.snapshot("alice", 3000)["valid_at"], 2000)
        self.mono = 5
        self.scheduler.cycle()
        self.assertEqual(self.stats.call_count, 2)

    def test_rpc_failure_latches_stale_without_worker_heartbeat_observation(self):
        self.stats.side_effect = OSError("PRIVATE_MARKER")
        self.fixture.now = 16001
        self.scheduler.cycle()
        view = self.fixture.store.snapshot("alice", 16001)
        self.assertIn("stale", view["blocked_reasons"])
        self.assertEqual(view["valid_at"], 1000)
        self.scheduler.cycle()
        self.fixture.fixture.assert_synced(self.fixture.fixture.initial_expiry, False)

    def test_waiting_financial_runtime_does_not_block_safety_disable(self):
        self.worker_fixture.submit()
        self.worker_fixture.worker.tick()
        self.worker_fixture.worker.tick()
        self.worker_fixture.worker.tick()
        self.fixture.runtime.side_effect = lambda *args: {"verified": False}
        self.block()
        self.scheduler.cycle()
        self.scheduler.cycle()
        self.assertFalse(self.safety._native(dict(account="alice"))["enable"])
        self.assertTrue(self.fixture.store.snapshot("alice", 1000)["intent_pending"])
        self.assertNotEqual(self.fixture.commands.get("work")["state"], "confirmed")

    def test_system_expiry_command_completes_only_after_safety_settles(self):
        self.block()
        command = Command("cron", "alice", "expiry_reconcile", Principal("system", "billing_cron"))
        self.worker_fixture.submit(command)
        self.scheduler.cycle()
        self.scheduler.cycle()
        self.assertEqual(self.worker_fixture.inbox.get("cron").state, "executing")
        for _ in range(5):
            self.scheduler.cycle()
        self.assertEqual(self.worker_fixture.inbox.get("cron").state, "completed")
        self.assertIn("manual", self.fixture.store.snapshot("alice", 1000)["blocked_reasons"])
        with self.assertRaises(LookupError):
            self.fixture.commands.get("cron")

    def test_budget_overrun_skips_financial_stage(self):
        self.worker_fixture.submit()
        def slow(email, *, deadline):
            self.mono = deadline + 2
            return {"uplink": 0, "downlink": 0}
        self.collector.stats = slow
        result = self.scheduler.cycle()
        self.assertEqual(result["code"], "CYCLE_BUDGET_EXCEEDED")
        self.assertNotIn("command", result)
        self.assertEqual(self.worker_fixture.inbox.get("work").state, "accepted")
        self.assertEqual(self.fixture.store.snapshot("alice", 1000)["valid_at"], 1000)

    def test_two_accounts_rotated_and_other_account_gets_observation(self):
        self.fixture.store.migrate(
            "bob", account="bob", node="one", period="p", generation="g", legacy_bytes=0,
            limit_bytes=100, counters={"uplink": 0, "downlink": 0},
            legacy_read_ms=1000, raw_read_ms=1000)
        self.safety.accounts["bob"] = ("bob-test", "main")
        self.collector.accounts["bob"] = "bob-test"
        scheduler = WorkerScheduler(safety=self.safety, worker=self.worker,
                                    collector=self.collector, monotonic=lambda: self.mono)
        scheduler.cycle()
        with self.assertLogs("app.quota_scheduler", level="WARNING"):
            scheduler.cycle()  # missing native bob mapping must not stop its stats attempt
        self.assertEqual(self.stats.call_count, 2)
        self.assertEqual(self.stats.call_args.args[0], "bob-test")

    def test_missing_collector_backward_monotonic_and_stop_are_explicit(self):
        scheduler = WorkerScheduler(safety=self.safety, worker=self.worker,
                                    monotonic=lambda: self.mono)
        self.assertEqual(scheduler.cycle()["observation"], "COLLECTOR_NOT_CONNECTED")
        self.mono = -1
        self.assertEqual(scheduler.cycle()["code"], "MONOTONIC_CLOCK_INVALID")
        stop = threading.Event()
        stop.set()
        scheduler.run(stop)
        self.assertEqual(self.stats.call_count, 0)


if __name__ == "__main__":
    unittest.main()
