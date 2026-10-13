from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import yaml

from app.admin_service import AdminPrincipal, AdminService, AdminServiceError
from app.config import load_config
from app.connections import ConnectionService
from app.telegram_store import TelegramStore
from app.xui_admin import MS_DAY, XuiAdmin, XuiApplyError
from app.xui_db import XuiDatabase


class ConnectionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.path = root / "x-ui.db"
        self.raw = {
            "server": {}, "public_address": "192.0.2.1",
            "session_secret": "synthetic-fixture-secret",
            "xui_db_path": str(self.path), "inbound_remark": "main",
            "telegram": {"db_path": str(root / "bot.db")},
            "users": [{"username": "alice", "password_hash": "fixture",
                       "client_email": "alice-test", "display_name": "Alice"}],
            "connections": [{"connection_id": "primary"},
                            {"connection_id": "reserve", "inbound_remark": "backup"}],
        }
        self.config_path = root / "config.yaml"
        self.config = self.load_config()
        self.store = TelegramStore(self.config.telegram.db_path)
        self.xui = XuiDatabase(self.path)
        self.admin = XuiAdmin(self.path)
        self.initial_expiry = 9_000_000_000_000
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE inbounds (
                    id INTEGER PRIMARY KEY, remark TEXT, enable INTEGER,
                    settings TEXT, node_id INTEGER
                );
                CREATE TABLE clients (
                    id INTEGER PRIMARY KEY, email TEXT UNIQUE, uuid TEXT,
                    total_gb INTEGER, expiry_time INTEGER, enable INTEGER,
                    updated_at INTEGER
                );
                CREATE TABLE client_inbounds (
                    client_id INTEGER, inbound_id INTEGER, flow_override TEXT,
                    created_at INTEGER, PRIMARY KEY(client_id,inbound_id)
                );
                CREATE TABLE client_traffics (
                    id INTEGER PRIMARY KEY, inbound_id INTEGER, email TEXT UNIQUE,
                    up INTEGER, down INTEGER, total INTEGER, expiry_time INTEGER,
                    enable INTEGER, reset INTEGER, last_online INTEGER
                );
            """)
            for inbound_id, remark in ((1, "main"), (2, "backup")):
                settings = {"untouched": {"keep": True}, "clients": [
                    {"email": "alice-test", "id": "fixture-uuid", "enable": True,
                     "expiryTime": self.initial_expiry, "unknown": "keep"},
                    {"email": "other-test", "enable": False, "expiryTime": 123},
                ]}
                conn.execute("INSERT INTO inbounds VALUES (?,?,1,?,NULL)",
                             (inbound_id, remark, json.dumps(settings)))
                conn.execute("INSERT INTO client_inbounds VALUES (10,?,NULL,0)", (inbound_id,))
            conn.execute("INSERT INTO clients VALUES (10,'alice-test','fixture-uuid',1000,?,1,0)", (self.initial_expiry,))
            conn.execute("INSERT INTO client_traffics VALUES (1,1,'alice-test',40,60,1000,?,1,0,0)", (self.initial_expiry,))

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                yield conn

    def load_config(self):
        self.config_path.write_text(yaml.safe_dump(self.raw), encoding="utf-8")
        return load_config(self.config_path)

    def service(self) -> ConnectionService:
        return ConnectionService(self.config, self.store, self.xui)

    def change(self, method: str, **kwargs):
        return getattr(self.admin, method)(inbound_remark="main", client_email="alice-test",
                                          restart=False, **kwargs)

    def assert_synced(self, expiry: int, enabled: bool) -> None:
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT expiry_time,enable FROM clients").fetchone(), (expiry, int(enabled)))
            self.assertEqual(conn.execute("SELECT expiry_time,enable FROM client_traffics").fetchone(), (expiry, int(enabled)))
            self.assertEqual(conn.execute("SELECT up,down,total,reset,inbound_id FROM client_traffics").fetchone(), (40, 60, 1000, 0, 1))
            self.assertEqual(conn.execute("SELECT uuid FROM clients").fetchone()[0], "fixture-uuid")
            for (raw,) in conn.execute("SELECT settings FROM inbounds"):
                settings = json.loads(raw)
                self.assertEqual(settings["untouched"], {"keep": True})
                client = settings["clients"][0]
                self.assertEqual((client["expiryTime"], client["enable"]), (expiry, enabled))
                self.assertEqual(client["unknown"], "keep")
                self.assertEqual(client["id"], "fixture-uuid")
                self.assertEqual(settings["clients"][1], {"email": "other-test", "enable": False, "expiryTime": 123})

    def test_shared_counter_is_not_multiplied(self) -> None:
        self.assertEqual(self.xui.get_client_traffic("alice-test").used, 100)
        self.assertEqual(len(self.xui.get_client_bindings("alice-test")), 2)

    def test_canonical_quota_has_priority(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE clients SET total_gb=100")
        access = self.service().access(self.config.users["alice"])
        self.assertFalse(access.allowed)
        self.assertEqual(access.reason, "quota_exhausted")

    def test_paid_future_expiry_is_allowed(self) -> None:
        self.store.set_requires_payment("alice", True)
        self.assertTrue(self.service().access(self.config.users["alice"]).allowed)

    def test_paid_without_expiry_is_not_unlimited(self) -> None:
        self.store.set_requires_payment("alice", True)
        self.change("set_client_expiry", expiry_ms=0)
        self.assertEqual(self.service().access(self.config.users["alice"]).reason, "unpaid")

    def test_expired_and_disabled_are_common_denials(self) -> None:
        self.change("set_client_expiry", expiry_ms=1)
        self.assertEqual(self.service().access(self.config.users["alice"]).reason, "expired")
        self.change("disable_client")
        self.assertEqual(self.service().access(self.config.users["alice"]).reason, "disabled")

    def test_disabled_main_inbound_does_not_disable_account(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET enable=0 WHERE id=1")
        self.assertTrue(self.service().access(self.config.users["alice"]).allowed)
        self.assertEqual([s.status for s in self.service().states(self.config.users["alice"])], ["disabled", "available"])

    def test_broken_backup_does_not_hide_main(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET settings='invalid' WHERE id=2")
        self.assertEqual([s.status for s in self.service().states(self.config.users["alice"])], ["available", "unavailable"])

    def test_detached_backup_is_disabled(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM client_inbounds WHERE inbound_id=2")
        self.assertEqual([s.status for s in self.service().states(self.config.users["alice"])], ["available", "disabled"])

    def test_missing_traffic_is_unavailable_not_revocation(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM client_traffics")
        with self.assertRaises(LookupError):
            self.service().access(self.config.users["alice"])

    def test_extend_writes_one_date_without_reset(self) -> None:
        result = self.change("extend_client", days=30)
        self.assertEqual(result.expiry_ms, self.initial_expiry + 30 * MS_DAY)
        self.assert_synced(result.expiry_ms, True)

    def test_concurrent_extends_serialize_read_and_write(self) -> None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.change("extend_client", days=1), range(2)))
        self.assert_synced(self.initial_expiry + 2 * MS_DAY, True)

    def test_disable_and_free_do_not_restore_access(self) -> None:
        self.change("disable_client")
        self.assert_synced(self.initial_expiry, False)
        self.change("clear_client_expiry")
        self.assert_synced(0, False)

    def test_free_does_not_clear_depleted_quota(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE client_traffics SET up=1000,down=0")
        self.assertFalse(self.change("clear_client_expiry").enable)
        self.assertEqual(self.xui.get_client_traffic("alice-test").used, 1000)

    def test_require_payment_expires_both(self) -> None:
        result = self.change("expire_client_now")
        self.assertTrue(self.xui.get_client_traffic("alice-test").is_expired)
        self.assert_synced(result.expiry_ms, True)

    def test_second_write_failure_rolls_back_all(self) -> None:
        with self.connect() as conn:
            conn.executescript("""CREATE TRIGGER reject_backup BEFORE UPDATE ON inbounds
                WHEN NEW.id=2 BEGIN SELECT RAISE(ABORT,'test write failure'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.change("extend_client", days=1)
        self.assert_synced(self.initial_expiry, True)

    def test_malformed_binding_fails_before_any_write(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET settings='invalid' WHERE id=2")
        with self.assertRaises(ValueError):
            self.change("extend_client", days=1)
        self.assertEqual(self.xui.get_client_traffic("alice-test").expiry_time, self.initial_expiry)

    def test_remote_binding_is_not_written_locally(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET node_id=99 WHERE id=2")
        with self.assertRaises(LookupError):
            self.change("disable_client")
        self.assert_synced(self.initial_expiry, True)

    def test_runtime_failure_carries_committed_date(self) -> None:
        with patch.object(self.admin, "restart_xui", side_effect=RuntimeError("synthetic")):
            with self.assertRaises(XuiApplyError) as error:
                self.admin.extend_client(inbound_remark="main", client_email="alice-test", days=1)
        self.assert_synced(error.exception.result.expiry_ms, True)

    def test_runtime_success_is_confirmed_synchronously(self) -> None:
        with patch.object(self.admin, "restart_xui") as restart:
            self.admin.extend_client(inbound_remark="main", client_email="alice-test", days=1)
        restart.assert_called_once_with()

    def test_inactive_service_after_restart_is_partial_failure(self) -> None:
        with patch("app.xui_admin.subprocess.run", side_effect=[
            CompletedProcess([], 0), CompletedProcess([], 1),
        ]) as run:
            with self.assertRaises(XuiApplyError) as error:
                self.admin.extend_client(inbound_remark="main", client_email="alice-test", days=1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ["/bin/systemctl", "is-active", "--quiet", "x-ui"])
        self.assert_synced(error.exception.result.expiry_ms, True)

    def test_missing_shared_counter_prevents_all_writes(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM client_traffics")
        with self.assertRaises(LookupError):
            self.change("extend_client", days=1)
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT expiry_time FROM clients").fetchone()[0], self.initial_expiry)
            for (raw,) in conn.execute("SELECT settings FROM inbounds"):
                self.assertEqual(json.loads(raw)["clients"][0]["expiryTime"], self.initial_expiry)
            self.assertEqual(conn.execute("SELECT count(*) FROM client_traffics").fetchone()[0], 0)

    def admin_service(self) -> AdminService:
        return AdminService(config=self.config, store=self.store, xui_ro=self.xui, xui_admin=self.admin)

    def test_payment_replay_does_not_extend_twice(self) -> None:
        request_id = self.store.create_payment_request(username="alice", client_email="alice-test", chat_id=1)
        service = self.admin_service()
        principal = AdminPrincipal(100, None, "test admin", 1)
        with patch.object(self.admin, "restart_xui"):
            first = service.approve_payment_request(request_id, principal=principal, idempotency_key="synthetic-payment")
            repeated = service.approve_payment_request(request_id, principal=principal, idempotency_key="synthetic-payment")
        self.assertTrue(repeated.replayed)
        self.assertEqual(repeated.expiry_ms, first.expiry_ms)
        self.assert_synced(self.initial_expiry + 30 * MS_DAY, True)

    def test_partial_runtime_payment_keeps_claim_and_snapshot(self) -> None:
        request_id = self.store.create_payment_request(username="alice", client_email="alice-test", chat_id=1)
        principal = AdminPrincipal(100, None, "test admin", 1)
        service = self.admin_service()
        with patch.object(self.admin, "restart_xui", side_effect=RuntimeError("synthetic")):
            for _ in range(2):
                with self.assertRaisesRegex(AdminServiceError, "PARTIAL_FAILURE"):
                    service.approve_payment_request(request_id, principal=principal, idempotency_key="synthetic-partial")
        self.assert_synced(self.initial_expiry + 30 * MS_DAY, True)
        self.assertEqual(self.store.get_payment_request(request_id).status, "processing")
        with closing(sqlite3.connect(self.config.telegram.db_path)) as conn:
            row = conn.execute("SELECT status,error_code,result_json FROM admin_actions").fetchone()
        self.assertEqual(row[:2], ("failed", "PARTIAL_FAILURE"))
        self.assertEqual(json.loads(row[2])["expiry_ms"], self.initial_expiry + 30 * MS_DAY)

    def test_config_legacy_and_override(self) -> None:
        self.raw.pop("connections")
        self.raw["users"][0]["inbound_remark"] = "backup"
        self.config = self.load_config()
        states = self.service().states(self.config.users["alice"])
        self.assertEqual([(s.connection_id, s.inbound_remark) for s in states], [("primary", "backup")])

    def test_config_rejects_duplicate_remote_and_credentials(self) -> None:
        cases = [
            [{"connection_id": "primary"}, {"connection_id": "primary"}],
            [{"connection_id": "reserve", "inbound_remark": "backup"}],
            [{"connection_id": "primary", "node_id": "remote"}],
            [{"connection_id": "primary", "uuid": "synthetic"}],
        ]
        for value in cases:
            with self.subTest(value=value):
                self.raw["connections"] = value
                with self.assertRaises(ValueError):
                    self.load_config()

    def test_config_rejects_legacy_extra_nodes_with_managed_set(self) -> None:
        self.raw["extra_nodes"] = [{"name": "fixture", "vless_link": "vless://synthetic"}]
        with self.assertRaises(ValueError):
            self.load_config()

    def test_config_rejects_same_inbound_after_user_override(self) -> None:
        self.raw["users"][0]["inbound_remark"] = "backup"
        with self.assertRaises(ValueError):
            self.load_config()


if __name__ == "__main__":
    unittest.main()
