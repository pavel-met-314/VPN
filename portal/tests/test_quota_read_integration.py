"""Exercise the real shared access entry and both existing delivery paths."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app import client_api, main
from app.connections import AccountStateUnavailable, ConnectionService
from app.quota_service import QuotaService
from app.quota_store import QuotaStore
from app.xui_db import ClientTraffic


class QuotaReadIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger = QuotaStore(Path(self.temp.name) / "quota.db")
        self.ledger.migrate("m", account="alice", node="one", period="p",
                            generation="g", legacy_bytes=10, limit_bytes=100,
                            counters={"uplink": 50, "downlink": 50},
                            legacy_read_ms=1000, raw_read_ms=1000)
        self.config = SimpleNamespace(telegram=SimpleNamespace(db_path="unused"),
                                      xui_db_path="unused", connections=())
        self.user = SimpleNamespace(username="alice", client_email="different-email")
        self.native = Mock()
        self.native.get_client_traffic.return_value = ClientTraffic(1000, 0, 1, 90000, 0)
        self.billing = Mock()
        self.billing.get_requires_payment.return_value = False
        self.service = ConnectionService(self.config, self.billing, self.native,
                                         quota_service=QuotaService(self.ledger))
        self.clock = patch("app.connections.time.time", return_value=1)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_explicit_injection_and_username_identity(self):
        view = self.service.access(self.user)
        self.assertTrue(view.allowed)
        self.assertEqual(view.quota.used_bytes, 10)
        self.assertEqual(view.traffic.used, 1000)
        legacy = ConnectionService(self.config, self.billing, self.native).access(self.user)
        self.assertEqual(legacy.reason, "quota_exhausted")
        self.assertIsNone(legacy.quota)

    def test_pilot_selection_keeps_other_accounts_on_legacy_path(self):
        self.service.quota_accounts = frozenset({"alice"})
        self.assertEqual(self.service.access(self.user).quota.used_bytes, 10)
        self.user.username = "other"
        with patch.object(self.ledger, "snapshot", side_effect=AssertionError("unexpected read")):
            view = self.service.access(self.user)
        self.assertEqual(view.reason, "quota_exhausted")
        self.assertIsNone(view.quota)

    def test_selected_missing_ledger_never_falls_back_to_native(self):
        self.service.quota_accounts = frozenset({"alice"})
        with patch.object(self.ledger, "snapshot", side_effect=OSError("unavailable")):
            self.assert_delivery_error(503)

    def test_selection_requires_explicit_service(self):
        with self.assertRaises(ValueError):
            ConnectionService(self.config, self.billing, self.native,
                              quota_accounts=frozenset({"alice"}))

    def assert_delivery_error(self, status):
        # The existing callers receive the injected real service, not a mocked decision.
        for module, function in ((client_api, client_api._profile_set),
                                 (main, main.load_connection_data)):
            with self.subTest(module=module.__name__), \
                    patch.object(module, "ConnectionService", return_value=self.service), \
                    patch.object(module, "TelegramStore"), patch.object(module, "XuiDatabase"), \
                    patch.object(self.service, "catalog") as catalog:
                with self.assertRaises(HTTPException) as error:
                    function(self.config, self.user)
                self.assertEqual(error.exception.status_code, status)
                catalog.assert_not_called()
                if module is client_api:
                    self.assertEqual(error.exception.detail["code"],
                                     "VPN_ACCESS_DENIED" if status == 403 else "PROFILE_UNAVAILABLE")

    def test_unknown_has_no_legacy_fallback_and_returns_503(self):
        self.user.username = "missing"
        with self.assertRaises(AccountStateUnavailable):
            self.service.access(self.user)
        self.assert_delivery_error(503)

    def test_pending_after_clear_returns_503(self):
        self.ledger.set_reason("off", account="alice", reason="manual", blocked=True, now_ms=1000)
        self.ledger.set_reason("on", account="alice", reason="manual", blocked=False, now_ms=1000)
        self.assert_delivery_error(503)

    def test_all_known_denials_return_403_without_catalog(self):
        for reason, mapped in (("manual", "disabled"), ("billing", "unpaid"), ("expiry", "expired")):
            with self.subTest(reason=reason):
                self.ledger.set_reason("off-" + reason, account="alice", reason=reason,
                                       blocked=True, now_ms=1000)
                self.assertEqual(self.service.access(self.user).reason, mapped)
                self.assert_delivery_error(403)
                self.ledger.set_reason("on-" + reason, account="alice", reason=reason,
                                       blocked=False, now_ms=1000)
        self.ledger.observe("full", account="alice", node="one", generation="g",
                            counters={"uplink": 140, "downlink": 50}, observed_ms=1000)
        self.assertEqual(self.service.access(self.user).reason, "quota_exhausted")
        self.assert_delivery_error(403)

    def test_finite_stale_boundary_delivery(self):
        with patch("app.connections.time.time", return_value=16):
            self.assertTrue(self.service.access(self.user).allowed)
        with patch("app.connections.time.time", return_value=16.001):
            self.assertEqual(self.service.access(self.user).reason, "accounting_stale")
            self.assert_delivery_error(403)

    def test_read_error_and_corrupt_snapshot_return_503(self):
        for effect in (OSError("synthetic"), {"account": "alice"}):
            with self.subTest(effect=effect):
                args = {"side_effect": effect} if isinstance(effect, Exception) else {"return_value": effect}
                with patch.object(self.ledger, "snapshot", **args):
                    self.assert_delivery_error(503)

    def test_unlimited_old_degraded_snapshot_is_allowed_without_mutation(self):
        self.ledger.migrate("free", account="free", node="one", period="p", generation="g",
                            legacy_bytes=10, limit_bytes=0,
                            counters={"uplink": 50, "downlink": 50},
                            legacy_read_ms=1000, raw_read_ms=1000)
        self.user.username = "free"
        before = self.ledger.snapshot("free", 1000)
        with patch("app.connections.time.time", return_value=80):
            self.assertTrue(self.service.access(self.user).allowed)
        self.assertEqual(before, self.ledger.snapshot("free", 1000))


if __name__ == "__main__":
    unittest.main()
