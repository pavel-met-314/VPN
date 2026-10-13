"""Explicit worker broker client. No automatic retry after ambiguous dispatch."""
from __future__ import annotations

import math
from pathlib import Path
import re
import socket
import struct
import time

from app.quota_transport import _fields, _integer, _text, receive_frame, send_frame


class BrokerClientError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("BROKER_UNAVAILABLE")


class BrokerClient:
    def __init__(self, *, accounts: frozenset[str],
                 path: Path = Path("/run/family-quota/broker.sock"), expected_uid: int = 0):
        self.path = Path(path)
        if not self.path.is_absolute() or not isinstance(accounts, frozenset) or not accounts:
            raise ValueError("INVALID_BROKER_CONFIGURATION")
        for account in accounts:
            _text(account)
        _integer(expected_uid, 0, 2**32 - 1)
        self.accounts, self.expected_uid = accounts, expected_uid

    def _account(self, account: str) -> None:
        if account not in self.accounts:
            raise BrokerClientError()

    def _call(self, operation: str, deadline: float, **fields) -> dict:
        try:
            if not math.isfinite(deadline):
                raise ValueError()
            # Include connect/write/read in the caller's absolute budget, cap to 4 s.
            deadline = min(deadline, time.monotonic() + 4)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not hasattr(socket, "SO_PEERCRED"):
                    raise ValueError()
                connection.settimeout(remaining)
                connection.connect(str(self.path))
                _, uid, _ = struct.unpack("iII", connection.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != self.expected_uid:
                    raise ValueError()
                send_frame(connection, dict(schema_version=1, operation=operation, **fields),
                           deadline)
                response = receive_frame(connection, deadline)
            _fields(response, {"schema_version", "status", "result"})
            if type(response["schema_version"]) is not int or response["schema_version"] != 1:
                raise ValueError()
            if response["status"] != "ok" or type(response["result"]) is not dict:
                raise ValueError()
            return response["result"]
        except Exception:
            # Never expose server error text, internal identities or raw response.
            raise BrokerClientError() from None

    def generation(self, *, deadline: float) -> str:
        try:
            result = self._call("generation", deadline)
            _fields(result, {"generation"})
            return _text(result["generation"])
        except Exception:
            raise BrokerClientError() from None

    def reserve(self, request: dict, *, deadline: float) -> dict:
        try:
            _fields(request, {"action_id", "account", "period", "intent_ids", "operation",
                              "target_hash", "old_generation"})
            self._account(request["account"])
            for key in ("action_id", "account", "period", "old_generation"):
                _text(request[key])
            self._ids(request["intent_ids"])
            if (request["operation"] not in {"disable_new", "disable_and_terminate"}
                    or type(request["target_hash"]) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", request["target_hash"])):
                raise ValueError()
            result = self._call("reserve_action", deadline, request=request)
            _fields(result, {"status", "replayed"})
            if result["status"] != "reserved" or type(result["replayed"]) is not bool:
                raise ValueError()
            return result
        except Exception:
            raise BrokerClientError() from None

    @staticmethod
    def _ids(values: list[int]) -> None:
        if (type(values) is not list or not 1 <= len(values) <= 32
                or any(type(value) is not int or not 0 < value <= 2**63 - 1 for value in values)
                or values != sorted(set(values))):
            raise ValueError()

    @staticmethod
    def _roles(roles: dict) -> None:
        _fields(roles, {"primary", "reserve"})
        if any(value not in {"absent", "inactive"} for value in roles.values()):
            raise ValueError()

    def get(self, action_id: str, *, deadline: float) -> dict:
        try:
            result = self._call("get_action", deadline, action_id=_text(action_id))
            if set(result) not in ({"new_connections"}, {"new_connections", "termination"}):
                raise ValueError()
            proof = _fields(result["new_connections"], {
                "schema_version", "verified", "generation", "checked_at",
                "new_connections_state_verified", "existing_sessions_terminated",
                "roles_checked", "policy"})
            if (type(proof["schema_version"]) is not int or proof["schema_version"] != 2
                    or proof["verified"] is not True
                    or proof["new_connections_state_verified"] is not True
                    or proof["existing_sessions_terminated"] is not False):
                raise ValueError()
            _text(proof["generation"])
            _integer(proof["checked_at"])
            self._roles(proof["roles_checked"])
            policy = _fields(proof["policy"], {"fingerprint", "expiry", "enable"})
            _integer(policy["expiry"])
            if (policy["enable"] is not False or type(policy["fingerprint"]) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", policy["fingerprint"])):
                raise ValueError()
            if "termination" in result:
                term = _fields(result["termination"], {
                    "schema_version", "action_id", "target_hash", "intent_ids",
                    "old_generation", "new_generation", "old_process_identity_gone",
                    "checked_at", "roles_checked", "disabled_membership_verified",
                    "policy_verified", "existing_sessions_terminated"})
                if (type(term["schema_version"]) is not int or term["schema_version"] != 1
                        or term["action_id"] != action_id
                        or term["new_generation"] != proof["generation"]
                        or term["old_generation"] == term["new_generation"]
                        or any(term[key] is not True for key in (
                            "old_process_identity_gone", "disabled_membership_verified",
                            "policy_verified", "existing_sessions_terminated"))):
                    raise ValueError()
                _text(term["old_generation"])
                _integer(term["checked_at"])
                self._ids(term["intent_ids"])
                self._roles(term["roles_checked"])
                if (type(term["target_hash"]) is not str
                        or not re.fullmatch(r"[0-9a-f]{64}", term["target_hash"])):
                    raise ValueError()
            # Intent layer still checks reservation identity, policy and freshness.
            return result
        except Exception:
            raise BrokerClientError() from None

    def snapshot(self, account: str, *, deadline: float) -> dict:
        try:
            self._account(account)
            result = self._call("snapshot", deadline, account=account)
            _fields(result, {"account", "fenced", "reason", "lease_verified"})
            if (result["account"] != account or type(result["fenced"]) is not bool
                    or type(result["lease_verified"]) is not bool):
                raise ValueError()
            _text(result["reason"])
            return result  # This is a fence view, never an access_state=allowed proof.
        except Exception:
            raise BrokerClientError() from None

    def _event(self, operation: str, account: str, event_id: str, deadline: float) -> dict:
        try:
            self._account(account)
            result = self._call(operation, deadline, account=account, event_id=_text(event_id))
            keys = {"status", "replayed"} if operation == "publish_observation" else {"status"}
            _fields(result, keys)
            expected = "published" if operation == "publish_observation" else "reconciled"
            if (result["status"] != expected
                    or "replayed" in result and type(result["replayed"]) is not bool):
                raise ValueError()
            return result
        except Exception:
            raise BrokerClientError() from None

    def publish_observation(self, account: str, event_id: str, *, deadline: float) -> dict:
        return self._event("publish_observation", account, event_id, deadline)

    def reconcile_fence(self, account: str, event_id: str, *, deadline: float) -> dict:
        return self._event("reconcile_fence", account, event_id, deadline)
