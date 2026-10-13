import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.quota_broker_client import BrokerClient, BrokerClientError
from app.quota_transport import receive_frame, send_frame


class BrokerClientTests(unittest.TestCase):
    def setUp(self):
        self.client = BrokerClient(accounts=frozenset({"alice"}), path=Path.cwd() / "broker.sock")
        self.proof = {"schema_version": 2, "verified": True, "generation": "g",
                      "checked_at": 1000, "new_connections_state_verified": True,
                      "existing_sessions_terminated": False,
                      "roles_checked": {"primary": "absent", "reserve": "inactive"},
                      "policy": {"fingerprint": "a" * 64, "expiry": 2000, "enable": False}}
        self.request = {"action_id": "intent:1", "account": "alice", "period": "p",
                        "intent_ids": [1], "operation": "disable_new",
                        "target_hash": "a" * 64, "old_generation": "g"}

    def test_reservation_protocol_matches_intent_interface(self):
        with patch.object(self.client, "_call", return_value={
                "status": "reserved", "replayed": False}) as call:
            self.assertFalse(self.client.reserve(self.request, deadline=4)["replayed"])
            call.assert_called_once_with("reserve_action", 4, request=self.request)

    def test_invalid_reservation_rejected_before_dispatch(self):
        for changed in (dict(self.request, account="other"),
                        dict(self.request, unit="x-ui"),
                        dict(self.request, intent_ids=[True]),
                        dict(self.request, intent_ids=[2, 1])):
            with patch.object(self.client, "_call") as call:
                with self.assertRaises(BrokerClientError):
                    self.client.reserve(changed, deadline=4)
                call.assert_not_called()

    def test_membership_is_not_termination(self):
        with patch.object(self.client, "_call", return_value={"new_connections": self.proof}):
            result = self.client.get("intent:1", deadline=4)
        self.assertNotIn("termination", result)

    def test_malformed_or_unsafe_proof_rejected(self):
        for key, value in (("verified", 1), ("existing_sessions_terminated", True),
                           ("schema_version", True), ("checked_at", True),
                           ("roles_checked", {"primary": "present", "reserve": "absent"})):
            proof = dict(self.proof, **{key: value})
            with patch.object(self.client, "_call", return_value={"new_connections": proof}):
                with self.assertRaises(BrokerClientError):
                    self.client.get("intent:1", deadline=4)

    def test_valid_termination_identity_and_generation(self):
        term = {"schema_version": 1, "action_id": "intent:1", "target_hash": "a" * 64,
                "intent_ids": [1], "old_generation": "old", "new_generation": "g",
                "old_process_identity_gone": True, "checked_at": 1000,
                "roles_checked": self.proof["roles_checked"],
                "disabled_membership_verified": True, "policy_verified": True,
                "existing_sessions_terminated": True}
        with patch.object(self.client, "_call", return_value={
                "new_connections": self.proof, "termination": term}):
            self.assertTrue(self.client.get("intent:1", deadline=4)[
                "termination"]["existing_sessions_terminated"])
        for changed in (dict(term, action_id="other"), dict(term, old_generation="g")):
            with patch.object(self.client, "_call", return_value={
                    "new_connections": self.proof, "termination": changed}):
                with self.assertRaises(BrokerClientError):
                    self.client.get("intent:1", deadline=4)

    def test_event_operations_and_snapshot_never_claim_allowed(self):
        with patch.object(self.client, "_call", return_value={
                "status": "published", "replayed": True}):
            result = self.client.publish_observation("alice", "obs", deadline=4)
            self.assertTrue(result["replayed"])
        with patch.object(self.client, "_call", return_value={"status": "reconciled"}):
            self.assertEqual(self.client.reconcile_fence("alice", "obs", deadline=4)[
                "status"], "reconciled")
        view = dict(account="alice", fenced=True, reason="stale", lease_verified=False)
        with patch.object(self.client, "_call", return_value=view):
            self.assertNotIn("access_state", self.client.snapshot("alice", deadline=4))

    def test_default_server_identity_is_root(self):
        self.assertEqual(self.client.expected_uid, 0)

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux peer credentials")
    def test_real_unix_transport_and_loss_without_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                listener.listen(1)
                listener.settimeout(1)
                received = []

                def serve():
                    with listener.accept()[0] as connection:
                        received.append(receive_frame(connection, time.monotonic() + 1))
                        send_frame(connection, {"schema_version": 1, "status": "ok",
                                               "result": {"generation": "g"}},
                                   time.monotonic() + 1)

                thread = threading.Thread(target=serve)
                thread.start()
                client = BrokerClient(accounts=frozenset({"alice"}), path=path,
                                      expected_uid=os.getuid())  # Trusted test override.
                self.assertEqual(client.generation(deadline=time.monotonic() + 1), "g")
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(received, [{"schema_version": 1, "operation": "generation"}])

                def lose():
                    with listener.accept()[0] as connection:
                        received.append(receive_frame(connection, time.monotonic() + 1))

                thread = threading.Thread(target=lose)
                thread.start()
                with self.assertRaises(BrokerClientError):
                    client.generation(deadline=time.monotonic() + 1)
                thread.join(timeout=2)
                listener.settimeout(0.05)
                with self.assertRaises(socket.timeout):
                    listener.accept()
                self.assertEqual(len(received), 2)

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux peer credentials")
    def test_wrong_server_uid_prevents_payload_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                listener.listen(1)
                client = BrokerClient(accounts=frozenset({"alice"}), path=path,
                                      expected_uid=os.getuid() + 1)
                with self.assertRaises(BrokerClientError):
                    client.generation(deadline=time.monotonic() + 1)
                with listener.accept()[0] as connection:
                    self.assertEqual(connection.recv(1), b"")


if __name__ == "__main__":
    unittest.main()
