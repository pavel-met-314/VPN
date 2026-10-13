from __future__ import annotations

import base64
import hashlib
import hmac
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient
from itsdangerous import URLSafeTimedSerializer

from app import main, health_monitor
from app.auth import SESSION_COOKIE, create_session_token, create_subscription_token, get_subscription_serializer
from app.client_sessions import ClientSessionStore
from app.config import ExtraNode
import test_connections as connection_fixtures


class ConnectionDeliveryTests(unittest.TestCase):
    connect = connection_fixtures.ConnectionsTests.connect
    load_config = connection_fixtures.ConnectionsTests.load_config

    def setUp(self) -> None:
        connection_fixtures.ConnectionsTests.setUp(self)
        with self.connect() as conn:
            conn.executescript("""
                ALTER TABLE inbounds ADD COLUMN port INTEGER;
                ALTER TABLE inbounds ADD COLUMN protocol TEXT;
                ALTER TABLE inbounds ADD COLUMN stream_settings TEXT;
            """)
            for inbound_id, port in ((1, 443), (2, 2443)):
                stream = {"network": "tcp", "security": "reality", "realitySettings": {
                    "serverNames": [f"target-{inbound_id}.example"], "shortIds": ["abcd"],
                    "settings": {"publicKey": f"fixture-public-{inbound_id}", "fingerprint": "chrome"}}}
                conn.execute("UPDATE inbounds SET port=?,protocol='vless',stream_settings=? WHERE id=?",
                             (port, json.dumps(stream), inbound_id))
        main.app.dependency_overrides[main.get_config] = lambda: self.config
        self.addCleanup(main.app.dependency_overrides.pop, main.get_config)
        self.client = TestClient(main.app, base_url="https://testserver")
        self.addCleanup(self.client.close)
        # No TestClient lifespan: no polling, monitoring, production config or VPS calls.
        serializer = URLSafeTimedSerializer(self.config.session_secret, salt="family-portal-v1")
        self.client.cookies.set(SESSION_COOKIE, create_session_token(serializer, "alice"))
        access, _ = ClientSessionStore(self.config.telegram.db_path).create("alice", "synthetic")
        self.headers = {"Authorization": f"Bearer {access}"}
        self.api = "/portal/api/client/v1"
        token = create_subscription_token(get_subscription_serializer(self.config.session_secret), "alice")
        self.subscription = f"/portal/sub/{token}"

    def profiles(self):
        return self.client.get(self.api + "/profiles", headers=self.headers)

    def test_profile_set_identity_and_legacy_primary(self) -> None:
        response = self.profiles()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        data = response.json()
        primary, reserve = data["connections"]
        legacy = self.client.get(self.api + "/profile", headers=self.headers).json()
        old_id = hmac.new(self.config.session_secret.encode(), b"profile-v1:alice", hashlib.sha256).hexdigest()[:32]
        self.assertEqual(data["profile_set_id"], old_id)
        self.assertEqual(primary["profile"], legacy)
        self.assertEqual(legacy["profile_id"], old_id)
        self.assertNotEqual(reserve["profile"]["profile_id"], old_id)
        self.assertEqual([c["profile"]["endpoint"]["port"] for c in data["connections"]], [443, 2443])
        self.assertEqual([c["profile"]["server_id"] for c in data["connections"]], ["primary", "primary"])
        self.assertEqual([c["profile"]["vless"]["uuid"] for c in data["connections"]], ["fixture-uuid"] * 2)
        self.assertNotIn("vless://", response.text)

    def test_another_account_gets_only_its_own_binding(self) -> None:
        self.raw["users"].append({"username": "bob", "password_hash": "fixture",
                                  "client_email": "bob-test", "display_name": "Bob"})
        self.config = self.load_config()
        with self.connect() as conn:
            conn.execute("INSERT INTO clients VALUES (11,'bob-test','bob-fixture',0,0,1,0)")
            conn.execute("INSERT INTO client_inbounds VALUES (11,1,NULL,0)")
            conn.execute("INSERT INTO client_traffics VALUES (2,1,'bob-test',0,0,0,0,1,0,0)")
            raw = conn.execute("SELECT settings FROM inbounds WHERE id=1").fetchone()[0]
            settings = json.loads(raw)
            settings["clients"].append({"email": "bob-test", "id": "bob-fixture", "enable": True})
            conn.execute("UPDATE inbounds SET settings=? WHERE id=1", (json.dumps(settings),))
        access, _ = ClientSessionStore(self.config.telegram.db_path).create("bob", "synthetic")
        response = self.client.get(self.api + "/profiles?username=alice&client_email=alice-test",
                                   headers={"Authorization": f"Bearer {access}"})
        self.assertEqual(response.status_code, 200)
        primary, reserve = response.json()["connections"]
        self.assertEqual(primary["profile"]["vless"]["uuid"], "bob-fixture")
        self.assertEqual(reserve["status"], "disabled")
        self.assertIsNone(reserve["profile"])
        self.assertNotIn("fixture-uuid", response.text)

    def test_profiles_require_authentication_and_https(self) -> None:
        self.assertEqual(self.client.get(self.api + "/profiles").status_code, 401)
        insecure = TestClient(main.app, base_url="http://testserver")
        self.addCleanup(insecure.close)
        self.assertEqual(insecure.get(self.api + "/profiles", headers=self.headers).status_code, 403)

    def test_reserve_failure_does_not_hide_primary_or_leak_error(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET stream_settings='{}' WHERE id=2")
        response = self.profiles()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c["status"] for c in response.json()["connections"]], ["available", "unavailable"])
        self.assertEqual(self.client.get(self.api + "/profile", headers=self.headers).status_code, 200)
        page = self.client.get("/portal/")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="vless-primary"', page.text)
        self.assertNotIn('id="vless-reserve"', page.text)
        self.assertEqual(self.client.get("/portal/qr.png?connection_id=reserve").status_code, 503)
        self.assertEqual(len(base64.b64decode(self.client.get(self.subscription + "?format=hiddify").content).decode().splitlines()), 1)

    def test_disabled_primary_never_falls_back_in_legacy_api(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET enable=0 WHERE id=1")
        self.assertEqual(self.profiles().status_code, 200)
        self.assertEqual(self.client.get(self.api + "/profile", headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get("/portal/qr.png").status_code, 403)
        self.assertEqual(self.client.get("/portal/qr.png?connection_id=reserve").status_code, 200)
        page = self.client.get("/portal/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('id="vless-primary"', page.text)
        self.assertIn('id="vless-reserve"', page.text)
        config = yaml.safe_load(self.client.get(self.subscription + ".yaml").text)
        self.assertEqual(config["proxies"][0]["name"], "vpn-alice-test-reserve")

    def test_temporary_failure_of_all_connections_is_503(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET settings='not-json'")
        response = self.profiles()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": {"code": "PROFILE_UNAVAILABLE"}})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get(self.subscription + ".yaml").status_code, 503)

    def test_paid_valid_until_expiry_is_allowed_on_all_outputs(self) -> None:
        self.store.set_requires_payment("alice", True)
        for url in (self.api + "/profile", self.api + "/profiles", "/portal/",
                    "/portal/qr.png", "/portal/qr.png?connection_id=reserve",
                    self.subscription, self.subscription + ".yaml", self.subscription + "?format=hiddify"):
            with self.subTest(url=url.split("/sub/")[0]):
                self.assertEqual(self.client.get(url, headers=self.headers).status_code, 200)

    def test_common_denials_block_both_and_all_exports(self) -> None:
        cases = ("UPDATE clients SET enable=0", "UPDATE clients SET expiry_time=1",
                 "UPDATE clients SET total_gb=100", "UPDATE clients SET expiry_time=0")
        self.store.set_requires_payment("alice", True)
        for sql in cases:
            with self.subTest(sql=sql):
                with self.connect() as conn:
                    conn.execute("UPDATE clients SET enable=1,expiry_time=?,total_gb=1000", (self.initial_expiry,))
                    conn.execute(sql)
                for url in (self.api + "/profile", self.api + "/profiles", "/portal/qr.png",
                            "/portal/qr.png?connection_id=reserve", self.subscription,
                            self.subscription + ".yaml", self.subscription + "?format=hiddify", "/portal/clash.yaml"):
                    response = self.client.get(url, headers=self.headers)
                    self.assertEqual(response.status_code, 403)
                    self.assertNotIn("fixture-uuid", response.text)
                    self.assertNotIn("vless://", response.text)
                page = self.client.get("/portal/")
                self.assertEqual(page.status_code, 402)
                self.assertNotIn("fixture-uuid", page.text)

    def test_qr_unknown_and_detached_reserve(self) -> None:
        self.assertEqual(self.client.get("/portal/qr.png?connection_id=other").status_code, 404)
        with self.connect() as conn:
            conn.execute("DELETE FROM client_inbounds WHERE inbound_id=2")
        self.assertEqual(self.profiles().json()["connections"][1]["status"], "disabled")
        self.assertEqual(self.client.get("/portal/qr.png?connection_id=reserve").status_code, 403)

    def test_all_explicitly_detached_connections_are_disabled(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM client_inbounds")
        response = self.profiles()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c["status"] for c in response.json()["connections"]], ["disabled", "disabled"])
        self.assertTrue(all(c["profile"] is None for c in response.json()["connections"]))
        self.assertEqual(self.client.get(self.api + "/profile", headers=self.headers).status_code, 403)

    def test_shared_state_failure_is_temporary_for_all_outputs(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM client_traffics")
        for url in (self.api + "/profile", self.api + "/profiles", "/portal/",
                    "/portal/qr.png", "/portal/qr.png?connection_id=reserve", self.subscription):
            self.assertEqual(self.client.get(url, headers=self.headers).status_code, 503)

    def test_telegram_link_response_keeps_both_connections(self) -> None:
        self.raw["telegram"].update(enabled=True, bot_token="synthetic", bot_username="fixture_bot")
        self.config = self.load_config()
        with patch.object(main, "_telegram_store", self.store):
            response = self.client.post("/portal/telegram/link")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn('id="vless-primary"', response.text)
        self.assertIn('id="vless-reserve"', response.text)

    def test_both_imports_qr_and_subscription_manual_selection(self) -> None:
        page = self.client.get("/portal/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["cache-control"], "no-store")
        for role in ("primary", "reserve"):
            self.assertIn(f'id="vless-{role}"', page.text)
            qr = self.client.get(f"/portal/qr.png?connection_id={role}")
            self.assertEqual(qr.status_code, 200)
            self.assertTrue(qr.content.startswith(b"\x89PNG"))
            self.assertEqual(qr.headers["cache-control"], "no-store")
        links = base64.b64decode(self.client.get(self.subscription + "?format=hiddify").content).decode().splitlines()
        self.assertEqual(len(links), 2)
        self.assertIn(":443?", links[0])
        self.assertIn(":2443?", links[1])
        clash = self.client.get(self.subscription + ".yaml")
        data = yaml.safe_load(clash.text)
        self.assertEqual([p["name"] for p in data["proxies"]], ["vpn-alice-test", "vpn-alice-test-reserve"])
        self.assertEqual(data["proxy-groups"], [{"name": "VPN", "type": "select",
                                               "proxies": ["vpn-alice-test", "vpn-alice-test-reserve", "DIRECT"]}])
        self.assertIn("GEOIP,ru,DIRECT,no-resolve", data["rules"])
        self.assertNotIn("Subscription-Userinfo", clash.headers)

    def test_legacy_catalog_and_extra_nodes_compatibility(self) -> None:
        self.config = replace(self.config, connections=(), extra_nodes=(ExtraNode(
            "legacy-node", "vless://fixture@192.0.2.2:443?type=tcp&security=reality&pbk=fixture&sni=target.example"),))
        self.assertEqual(len(self.profiles().json()["connections"]), 1)
        data = yaml.safe_load(self.client.get(self.subscription + ".yaml").text)
        self.assertEqual([g["type"] for g in data["proxy-groups"]], ["url-test", "select"])
        self.assertEqual(data["proxies"][0]["name"], "vpn-alice-test")

    def test_monitoring_roles_use_configured_ports_and_skip_disabled_inbound(self) -> None:
        with patch("app.health_monitor.socket.create_connection") as connect:
            checks = health_monitor.connection_checks(self.config)
        self.assertEqual([(c.connection_id, c.port) for c in checks], [("primary", 443), ("reserve", 2443)])
        self.assertEqual([call.args[0][1] for call in connect.call_args_list], [443, 2443])
        with self.connect() as conn:
            conn.execute("UPDATE inbounds SET enable=0 WHERE id=2")
        with patch("app.health_monitor.socket.create_connection") as connect:
            checks = health_monitor.connection_checks(self.config)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(checks[1].code, "DISABLED")

    def test_monitoring_missing_reserve_does_not_skip_primary(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM inbounds WHERE id=2")
        with patch("app.health_monitor.socket.create_connection") as connect:
            checks = health_monitor.connection_checks(self.config)
        self.assertEqual(connect.call_count, 1)
        self.assertTrue(checks[0].ok)
        self.assertEqual(checks[1].code, "UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
