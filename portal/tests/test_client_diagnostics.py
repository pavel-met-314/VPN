from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.client_diagnostics import DiagnosticStore, RETENTION, create_diagnostics_router, deliver_pending, report_text
from app.client_sessions import ClientSessionStore


def fixture(number: int = 1) -> dict:
    return dict(schema_version=1, incident_id=f"{number:032x}", created_at_ms=100000,
                started_at_ms=1000, app_version="0.1.0.7", core_version="1.14.2",
                android_version="16", server_id="primary", network="WIFI",
                vpn_state="RUNNING", last_ping_ms=92, reason="TIMEOUT",
                events=[dict(time_ms=100000, stage="INCIDENT_CREATED", code="TIMEOUT")])


class DiagnosticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "bot.db"
        self.config = SimpleNamespace(telegram=SimpleNamespace(db_path=self.path, admin_chat_ids=frozenset({11, 22})),
                                      users={name: SimpleNamespace(display_name=name.title()) for name in ("alice", "bob")})
        app = FastAPI()
        app.include_router(create_diagnostics_router(lambda: self.config))
        self.client = TestClient(app, base_url="https://testserver")
        access, _ = ClientSessionStore(self.path).create("alice", "Test")
        self.headers = {"Authorization": f"Bearer {access}"}
        self.route = "/portal/api/client/v1/diagnostics/incidents"
        self.store = DiagnosticStore(self.path)

    def post(self, data: dict):
        return self.client.post(self.route, json=data, headers=self.headers)

    def test_authenticated_without_xui_and_durable_idempotency(self) -> None:
        response = self.post(fixture())
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.post(fixture()).status_code, 202)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM client_diagnostic_incidents").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM client_diagnostic_deliveries").fetchone()[0], 2)
        self.assertIsNotNone(DiagnosticStore(self.path).claim(self.config.telegram.admin_chat_ids))

    def test_v2_evidence_history_and_owner_read(self) -> None:
        import json
        from app import diagnostic_health
        now = int(__import__("time").time() * 1000)
        data = fixture()
        data.update(created_at_ms=now, started_at_ms=now - 60000)
        data.update(schema_version=2, launch="AUTOMATIC", failed_rounds=3,
                    diagnostic_state="COMPLETE", diagnostic_finished_at_ms=now + 10000,
                    assessment="PROFILE_DNS_PATH", core_errors=[], probes=[dict(
                        time_ms=now + 1000, route="PROFILE", target="GOOGLE", phase="DNS",
                        code="DNS_ERROR", duration_ms=5000, cache_possible=True)])
        with self.store.connect() as db:
            diagnostic_health.initialize(db)
            db.execute("INSERT INTO diagnostic_health_history VALUES (?,?)", (now, json.dumps([{"name": "DNS", "ok": False, "code": "TIMEOUT"}])))
        self.assertEqual(self.post(data).status_code, 202)
        route = self.route + "/" + data["incident_id"]
        response = self.client.get(route, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["server_context"]["status"], "AVAILABLE")
        self.assertEqual(len(response.json()["server_context"]["snapshots"]), 1)
        token, _ = ClientSessionStore(self.path).create("bob", "Test")
        self.assertEqual(self.client.get(route, headers={"Authorization": f"Bearer {token}"}).status_code, 404)
        self.assertIn("PROFILE GOOGLE DNS DNS_ERROR", report_text(data, "Alice"))
        bad = dict(data, incident_id=f"{2:032x}", diagnostic_state="RUNNING")
        self.assertEqual(self.post(bad).status_code, 422)
        bad = dict(data, incident_id=f"{2:032x}", probes=[dict(data["probes"][0], target="secret.example")])
        self.assertEqual(self.post(bad).status_code, 422)

    def test_manual_report_and_non_object_rejected(self) -> None:
        data = fixture()
        data.update(schema_version=2, launch="MANUAL", failed_rounds=0,
                    diagnostic_state="PARTIAL", diagnostic_finished_at_ms=110000,
                    assessment="UNDETERMINED", core_errors=[], probes=[])
        self.assertEqual(self.post(data).status_code, 202)
        route = self.route + "/" + data["incident_id"] + "/recovery"
        self.assertEqual(self.client.post(route, json=dict(recovered_at_ms=200000, duration_ms=None, observation_interrupted=True), headers=self.headers).status_code, 422)
        for value in [[], None, 1]:
            self.assertEqual(self.client.post(self.route, content=__import__("json").dumps(value), headers=self.headers).status_code, 422)

    def test_v2_connection_id_and_legacy_replay_are_compatible(self) -> None:
        data = fixture()
        data.update(schema_version=2, launch="MANUAL", failed_rounds=0,
                    diagnostic_state="PARTIAL", diagnostic_finished_at_ms=110000,
                    assessment="UNDETERMINED", core_errors=[], probes=[])
        self.assertEqual(self.post(data).status_code, 202)
        # Старый canonical payload не получает нового null-поля при повторе.
        self.assertEqual(self.post(data).status_code, 202)
        with self.store.connect() as db:
            payload = db.execute("SELECT payload FROM client_diagnostic_incidents").fetchone()[0]
        self.assertNotIn("connection_id", payload)
        reserve = dict(data, incident_id=fixture(2)["incident_id"], connection_id="reserve")
        self.assertEqual(self.post(reserve).status_code, 202)
        self.assertIn("Connection: reserve", report_text(reserve, "Alice"))
        response = self.client.get(self.route + "/" + reserve["incident_id"], headers=self.headers)
        self.assertEqual(response.json()["server_context"]["connection_id"], "reserve")
        self.assertEqual(self.post(dict(reserve, connection_id="primary")).status_code, 409)

    def test_connection_id_validation_does_not_echo_input(self) -> None:
        data = fixture()
        data.update(schema_version=2, launch="MANUAL", failed_rounds=0,
                    diagnostic_state="PARTIAL", diagnostic_finished_at_ms=110000,
                    assessment="UNDETERMINED", core_errors=[], probes=[])
        for value in ("test-secret-only", 1, [], "imported"):
            response = self.post(dict(data, connection_id=value))
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("test-secret-only", response.text)
        self.assertEqual(self.post(dict(data, server_id="imported", connection_id="reserve")).status_code, 422)
        self.assertEqual(self.post(dict(fixture(), connection_id="primary")).status_code, 422)

    def test_history_does_not_correlate_unrelated_import(self) -> None:
        from app import diagnostic_health
        with self.store.connect() as db:
            self.assertEqual(diagnostic_health.context(db, dict(fixture(), server_id="imported"))["status"], "UNRELATED_SERVER")
            self.assertEqual(diagnostic_health.context(db, fixture())["status"], "NO_HISTORY")

    def test_auth_https_and_unknown_account(self) -> None:
        self.assertEqual(self.client.post(self.route, json=fixture()).status_code, 401)
        insecure = TestClient(self.client.app, base_url="http://testserver")
        self.assertEqual(insecure.post(self.route, json=fixture(), headers=self.headers).status_code, 403)
        del self.config.users["alice"]
        self.assertEqual(self.post(fixture()).status_code, 401)

    def test_strict_validation_never_echoes_secret(self) -> None:
        cases = [dict(secret="test-secret-only"), dict(app_version="test-secret-only"),
                 dict(schema_version="1"), dict(events=[]), dict(events=[dict(time_ms=1, stage="test-secret-only", code="OK")]),
                 dict(started_at_ms=100001), dict(events=fixture()["events"] * 81)]
        for change in cases:
            data = fixture(); data.update(change)
            response = self.post(data)
            self.assertEqual(response.status_code, 422, change)
            self.assertNotIn("test-secret-only", response.text)
        self.assertEqual(self.client.post(self.route, content=b"x" * (128 * 1024 + 1), headers=self.headers).status_code, 413)

    def test_conflict_and_rate_limit_with_idempotent_retries(self) -> None:
        for number in range(1, 7):
            self.assertEqual(self.post(fixture(number)).status_code, 202)
        self.assertEqual(self.post(fixture()).status_code, 202)
        conflicting = fixture(); conflicting["reason"] = "TLS_ERROR"
        self.assertEqual(self.post(conflicting).status_code, 409)
        response = self.post(fixture(7))
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "3600")

    def test_recovery_owner_order_and_conflict(self) -> None:
        self.post(fixture())
        recovery = dict(recovered_at_ms=200000, duration_ms=199000, observation_interrupted=False)
        route = self.route + "/" + fixture()["incident_id"] + "/recovery"
        token, _ = ClientSessionStore(self.path).create("bob", "Test")
        self.assertEqual(self.client.post(route, json=recovery, headers={"Authorization": f"Bearer {token}"}).status_code, 404)
        self.assertEqual(self.client.post(route, json=recovery, headers=self.headers).status_code, 202)
        self.assertEqual(self.client.post(route, json=recovery, headers=self.headers).status_code, 202)
        recovery["duration_ms"] = 3
        self.assertEqual(self.client.post(route, json=recovery, headers=self.headers).status_code, 409)
        recovery["observation_interrupted"] = True
        self.assertEqual(self.client.post(route, json=recovery, headers=self.headers).status_code, 422)

    def test_fixed_gmt3_report_and_no_arbitrary_fields(self) -> None:
        text = report_text(fixture(), "Alice\nTest")
        self.assertIn("1970-01-01 03:01:40 GMT+03:00", text)
        self.assertIn("Profile: Alice Test", text)
        self.assertNotIn("Bearer", text)
        self.assertNotIn("https://", text)

    def test_lease_retry_and_retention(self) -> None:
        with patch("app.client_diagnostics.time.time", return_value=10000):
            self.store.accept("alice", fixture(), frozenset({11}))
            row = self.store.claim(frozenset({11}))
            self.assertIsNotNone(row)
            self.assertIsNone(self.store.claim(frozenset({11})))
            self.store.complete(row, None, 300)
        with patch("app.client_diagnostics.time.time", return_value=10299):
            self.assertIsNone(self.store.claim(frozenset({11})))
        with patch("app.client_diagnostics.time.time", return_value=10300):
            self.assertIsNotNone(self.store.claim(frozenset({11})))
        with patch("app.client_diagnostics.time.time", return_value=10000 + RETENTION + 1):
            self.assertIsNone(self.store.claim(frozenset({11})))
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM client_diagnostic_incidents").fetchone()[0], 0)

    def test_partial_telegram_failure_does_not_repeat_success_and_recovery_follows_file(self) -> None:
        self.store.accept("alice", fixture(), self.config.telegram.admin_chat_ids)
        self.store.recover("alice", fixture()["incident_id"], dict(recovered_at_ms=200000, duration_ms=None, observation_interrupted=True))
        calls = []

        class FakeBot:
            async def send_document(self, **kwargs):
                calls.append((kwargs["chat_id"], "file"))
                self_test.assertIn("GMT+03:00", kwargs["caption"])
                self_test.assertIn(b"GMT+03:00", kwargs["document"].getvalue())
                if kwargs["chat_id"] == 22:
                    raise RuntimeError("test-only simulated failure")
                return SimpleNamespace(message_id=100)

            async def send_message(self, **kwargs):
                calls.append((kwargs["chat_id"], "recovery"))
                self_test.assertIn("GMT+03:00", kwargs["text"])
                return SimpleNamespace(message_id=101)

        self_test = self
        asyncio.run(deliver_pending(self.store, FakeBot(), self.config))
        asyncio.run(deliver_pending(DiagnosticStore(self.path), FakeBot(), self.config))
        self.assertEqual(calls.count((11, "file")), 1)
        self.assertEqual(calls.count((11, "recovery")), 1)
        self.assertEqual(calls.count((22, "file")), 1)
        self.assertNotIn((22, "recovery"), calls)
        self.assertLess(calls.index((11, "file")), calls.index((11, "recovery")))

    def test_removed_admin_and_deleted_account_are_not_sent(self) -> None:
        self.store.accept("alice", fixture(), self.config.telegram.admin_chat_ids)
        self.config.telegram.admin_chat_ids = frozenset({11})
        del self.config.users["alice"]
        asyncio.run(deliver_pending(self.store, None, self.config))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM client_diagnostic_deliveries WHERE sent_at IS NULL").fetchone()[0], 0)

    def test_storage_failure_returns_sanitized_retryable_error(self) -> None:
        with patch("app.client_diagnostics.DiagnosticStore.accept", side_effect=sqlite3.OperationalError("test-secret-only")):
            response = self.post(fixture())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("test-secret-only", response.text)

    def test_timestamp_bound_is_safe_in_gmt3(self) -> None:
        data = fixture()
        data["created_at_ms"] = 253402289999000
        self.assertEqual(self.post(data).status_code, 202)
        self.assertIn("9999-12-31 23:59:59 GMT+03:00", report_text(data, "Alice"))
        data["incident_id"] = fixture(2)["incident_id"]
        data["created_at_ms"] += 1000
        self.assertEqual(self.post(data).status_code, 422)


if __name__ == "__main__":
    unittest.main()
