import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from app.quota_service import QuotaService
from app.quota_store import QuotaStore
from app.xui_db import ClientTraffic


class QuotaServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = QuotaStore(Path(self.temp.name) / "quota.db")
        self.service = QuotaService(self.store)
        self.traffic = ClientTraffic(9999, 9999, 1, 0, 0)
        self.migrate()

    def migrate(self, account="alice", limit=100):
        self.store.migrate("m-" + account, account=account, node="one", period="p",
                           generation="g", legacy_bytes=10, limit_bytes=limit,
                           counters={"uplink": 50, "downlink": 50},
                           legacy_read_ms=900, raw_read_ms=1000)

    def access(self, **kwargs):
        args = dict(traffic=self.traffic, requires_payment=False, now_ms=1000)
        args.update(kwargs)
        return self.service.access("alice", **args)

    def test_ledger_is_authoritative_and_degraded_is_visible(self):
        view = self.access()
        self.assertTrue(view.allowed)
        self.assertEqual(view.quota.used_bytes, 10)
        self.assertEqual(view.quota.quality, "degraded")
        self.assertEqual(view.quota.gaps, ("legacy_partial",))

    def test_stale_boundary(self):
        self.assertTrue(self.access(now_ms=16000).allowed)
        self.assertEqual(self.access(now_ms=16001).reasons, ("stale",))

    def test_error_attempt_does_not_refresh_valid_time(self):
        self.store.observe("bad", account="alice", node="one", generation="g",
                           counters=None, observed_ms=15000)
        self.assertEqual(self.access(now_ms=16001).reasons, ("stale",))

    def test_unlimited_stale_remains_allowed(self):
        self.migrate("free", limit=0)
        self.assertTrue(self.service.access("free", traffic=self.traffic,
                                           requires_payment=False, now_ms=90000).allowed)

    def test_payment_and_expiry_rules(self):
        self.assertEqual(self.access(requires_payment=True).reasons, ("billing",))
        self.assertTrue(self.access(requires_payment=True,
                                   traffic=replace(self.traffic, expiry_time=1001)).allowed)
        self.assertEqual(self.access(traffic=replace(self.traffic, expiry_time=1000)).reasons,
                         ("expiry",))
        self.assertEqual(self.access(traffic=replace(self.traffic, enable=False)).reasons,
                         ("disabled",))

    def test_payment_does_not_remove_exhaustion(self):
        self.store.observe("full", account="alice", node="one", generation="g",
                           counters={"uplink": 140, "downlink": 50}, observed_ms=1000)
        view = self.access(traffic=replace(self.traffic, expiry_time=99999))
        self.assertEqual(view.status, "denied")
        self.assertEqual(view.reasons, ("quota",))
        self.assertTrue(view.quota.apply_pending)

    def test_pending_disable_cannot_confirm_access_after_unblock(self):
        self.store.set_reason("off", account="alice", reason="manual", blocked=True, now_ms=1000)
        self.assertEqual(self.access().reasons, ("manual",))
        self.store.set_reason("on", account="alice", reason="manual", blocked=False, now_ms=1000)
        view = self.access()
        self.assertEqual(view.status, "unknown")
        self.assertEqual(view.reasons, ("apply_pending",))
        self.assertFalse(view.allowed)

    def test_missing_account_or_native_state(self):
        self.assertEqual(self.access(traffic=None).status, "unknown")
        self.assertEqual(self.service.access("missing", traffic=self.traffic,
                         requires_payment=False, now_ms=1000).reasons,
                         ("accounting_unavailable",))

    def test_malformed_snapshots_fail_closed(self):
        original = self.store.snapshot("alice", 1000)
        variants = [dict(original, used_bytes=11), dict(original, apply_pending="false"),
                    dict(original, blocked_reasons=["new_reason"]),
                    dict(original, valid_at=2000), dict(original, account="bob"),
                    dict(original, allowed=False), dict(original, quality="complete"),
                    dict(original, revision=True), {}]
        for raw in variants:
            with self.subTest(raw=raw):
                class Reader:
                    def snapshot(self, account, now_ms):
                        return raw
                view = QuotaService(Reader()).access("alice", traffic=self.traffic,
                                                     requires_payment=False, now_ms=1000)
                self.assertEqual(view.status, "unknown")

    def test_read_failure_has_no_side_effects(self):
        class Reader:
            def snapshot(self, account, now_ms):
                raise OSError("unavailable")
        before = self.store.snapshot("alice", 1000)
        view = QuotaService(Reader()).access("alice", traffic=self.traffic,
                                             requires_payment=False, now_ms=1000)
        self.assertFalse(view.allowed)
        self.assertEqual(before, self.store.snapshot("alice", 1000))


if __name__ == "__main__":
    unittest.main()
