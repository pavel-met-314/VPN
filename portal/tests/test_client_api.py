from __future__ import annotations

import tempfile
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.client_api import create_client_router
from app.client_sessions import ClientSessionStore, SessionError
from app.config import PortalUser
from app.xui_db import ClientLink, ClientTraffic


class ClientSessionTests(unittest.TestCase):
    def test_safe_replay_restart_expired_access_and_no_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch("app.client_sessions.time.time", return_value=1000):
            path = Path(directory) / "bot.db"
            store = ClientSessionStore(path, "test-secret")
            _, token = store.create("alice", "Test phone")
            result = store.refresh_result(token, "a" * 32)
            restarted = ClientSessionStore(path, "test-secret")
            with patch("app.client_sessions.time.time", return_value=2000):
                repeated = restarted.refresh_result(token, "a" * 32)
                self.assertEqual(repeated[:2], result[:2])
                self.assertEqual(repeated[2], 0)
                self.assertEqual(repeated[3], result[3] - 1000)
                fresh = restarted.refresh_result(repeated[1], "b" * 32)
                self.assertEqual(fresh[2], 900)
            with closing(sqlite3.connect(path)) as conn:
                rows = str(conn.execute("SELECT * FROM client_refresh_replay").fetchall())
                self.assertNotIn(token, rows)
                self.assertNotIn(result[0], rows)
                self.assertNotIn(result[1], rows)
                self.assertNotIn("a" * 32, rows)
            with self.assertRaises(SessionError):
                store.refresh_result(token, "a" * 32)
            with self.assertRaises(SessionError):
                store.username_for_access(fresh[0])

    def test_safe_concurrent_commit_is_one_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.db"
            store = ClientSessionStore(path, "test-secret")
            _, token = store.create("alice", "Test phone")
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: store.refresh_result(token, "a" * 32), range(6)))
            self.assertTrue(all(result[:2] == results[0][:2] for result in results))
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM client_device_refresh_history").fetchone()[0], 1)

    def test_safe_revocation_expiry_and_wrong_id(self) -> None:
        for reason in ("logout", "admin", "expired", "wrong_id", "legacy", "wrong_secret"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                store = ClientSessionStore(Path(directory) / "bot.db", "test-secret")
                with patch("app.client_sessions.time.time", return_value=1000):
                    _, token = store.create("alice", "Test phone")
                    result = store.refresh_result(token, "a" * 32)
                if reason == "logout":
                    store.revoke(result[0])
                elif reason == "admin":
                    store.revoke_session(token.partition(".")[0])
                if reason == "wrong_secret":
                    store = ClientSessionStore(store.db_path, "changed-secret")
                clock = 1000 + 2592000 if reason == "expired" else 1001
                with patch("app.client_sessions.time.time", return_value=clock), self.assertRaises(SessionError):
                    if reason == "legacy":
                        store.refresh(token)
                    else:
                        store.refresh_result(token, "b" * 32 if reason == "wrong_id" else "a" * 32)

    def test_rotation_and_replay_revokes_device(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ClientSessionStore(Path(directory) / "bot.db")
            access, refresh = store.create("alice", "Test phone")
            self.assertEqual(store.username_for_access(access), "alice")
            next_access, next_refresh = store.refresh(refresh)
            self.assertNotEqual(refresh, next_refresh)
            self.assertEqual(store.username_for_access(next_access), "alice")
            with self.assertRaises(SessionError):
                store.refresh(next_refresh.partition(".")[0] + ".invalid")
            self.assertEqual(store.username_for_access(next_access), "alice")
            with self.assertRaises(SessionError):
                store.refresh(refresh)
            with self.assertRaises(SessionError):
                store.username_for_access(next_access)


class ClientApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        users = {
            name: PortalUser(
                username=name,
                password_hash=hash_password("test-password"),
                client_email=f"{name}-client",
                display_name=name.title(),
            )
            for name in ("alice", "bob")
        }
        self.config = SimpleNamespace(
            users=users,
            telegram=SimpleNamespace(db_path=Path(self.directory.name) / "bot.db"),
            xui_db_path=Path(self.directory.name) / "x-ui.db",
            public_address="vpn.example",
            inbound_remark="family",
            session_secret="test-only-secret",
            connections=(),
        )
        app = FastAPI()
        app.include_router(create_client_router(lambda: self.config))
        self.client = TestClient(app, base_url="https://testserver")
        self.patch_xui = patch("app.client_api.XuiDatabase", FakeXuiDatabase)
        self.patch_xui.start()
        self.addCleanup(self.patch_xui.stop)

    def login(self, username: str) -> str:
        response = self.client.post(
            "/portal/api/client/v1/sessions",
            json={
                "username": username,
                "password": "test-password",
                "device_name": "Test phone",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()["access_token"]

    def test_each_account_receives_only_its_own_profile(self) -> None:
        for username in ("alice", "bob"):
            token = self.login(username)
            response = self.client.get(
                "/portal/api/client/v1/profile",
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["vless"]["uuid"], f"{username}-uuid")
            self.assertNotIn("client_email", response.json())
            self.assertNotIn("vless://", response.text)

    def test_logout_and_invalid_login(self) -> None:
        response = self.client.post(
            "/portal/api/client/v1/sessions",
            json={
                "username": "alice",
                "password": "wrong",
                "device_name": "Test phone",
            },
        )
        self.assertEqual(response.status_code, 401)
        token = self.login("alice")
        self.assertEqual(
            self.client.delete(
                "/portal/api/client/v1/sessions/current",
                headers={"Authorization": f"Bearer {token}"},
            ).status_code,
            204,
        )
        response = self.client.get(
            "/portal/api/client/v1/profile",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 401)

    def test_billing_block_prevents_profile_delivery(self) -> None:
        token = self.login("alice")
        with patch("app.client_api.TelegramStore.get_requires_payment", return_value=True):
            response = self.client.get(
                "/portal/api/client/v1/profile",
                headers={"Authorization": f"Bearer {token}"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "VPN_ACCESS_DENIED")

    def test_http_login_is_rejected(self) -> None:
        app = FastAPI()
        app.include_router(create_client_router(lambda: self.config))
        response = TestClient(app).post(
            "/portal/api/client/v1/sessions",
            json={
                "username": "alice",
                "password": "test-password",
                "device_name": "Test phone",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "HTTPS_REQUIRED")

    def test_safe_endpoint_strict_body_and_echo(self) -> None:
        store = ClientSessionStore(self.config.telegram.db_path)
        _, token = store.create("alice", "Test phone")
        url = "/portal/api/client/v1/sessions/refresh-safe"
        body = {"refresh_token": token, "refresh_request_id": "a" * 32}
        for invalid in (None, "A" * 32, "a" * 31, "g" * 32, 123):
            response = self.client.post(url, json={**body, "refresh_request_id": invalid})
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.post(url, json={"refresh_token": token}).status_code, 422)
        self.assertEqual(self.client.post(url, json={**body, "unexpected": "field"}).status_code, 422)
        sensitive = {**body, "unexpected": "synthetic-password-secret"}
        rejected = self.client.post(url, json=sensitive)
        self.assertEqual(rejected.json(), {"detail": {"code": "INVALID_REFRESH_REQUEST"}})
        self.assertNotIn(token, rejected.text)
        self.assertNotIn("a" * 32, rejected.text)
        self.assertNotIn("synthetic-password-secret", rejected.text)
        self.assertEqual(rejected.headers["cache-control"], "no-store")
        first = self.client.post(url, json=body)
        second = self.client.post(url, json=body)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["cache-control"], "no-store")
        self.assertEqual(first.json()["refresh_request_id"], "a" * 32)
        self.assertEqual(first.json()["access_token"], second.json()["access_token"])
        self.assertEqual(first.json()["refresh_token"], second.json()["refresh_token"])
        legacy = self.client.post("/portal/api/client/v1/sessions/refresh", json={"refresh_token": token})
        self.assertEqual(legacy.status_code, 401)


class FakeXuiDatabase:
    def __init__(self, db_path: Path) -> None:
        pass

    def get_client_traffic(self, client_email: str) -> ClientTraffic:
        return ClientTraffic(up=0, down=0, total_limit=0, expiry_time=0, last_online=0)

    def get_client_binding(self, client_email: str, remark: str):
        return [SimpleNamespace(inbound_enabled=True, client={"enable": True})]

    def get_client_link(
        self, *, inbound_remark: str, client_email: str, public_address: str
    ) -> ClientLink:
        name = client_email.removesuffix("-client")
        return ClientLink(
            remark="family",
            email=client_email,
            uuid=f"{name}-uuid",
            port=443,
            vless_link=(
                f"vless://{name}-uuid@vpn.example:443?"
                "type=tcp&security=reality&pbk=public-key&sni=example.com&sid=abcd&fp=chrome"
            ),
        )


if __name__ == "__main__":
    unittest.main()
