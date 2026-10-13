"""Read-only membership evidence; all readers are explicitly injected.

The API adapter must return complete, bounded, normalized lists. Production
CLI parsing and privileged generation readers are deliberately not installed.
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass(frozen=True)
class Role:
    role: str
    inbound_id: int
    tag: str
    email: str
    uuid: str
    inbound_enabled: bool


class ReadApi(Protocol):
    # Implementations must enforce the supplied monotonic deadline themselves,
    # cap transport output, reject truncation and return FULL inbound user lists.
    # The verifier cannot forcibly interrupt an arbitrary injected Python reader.
    def tags(self, *, deadline: float) -> list[str]: ...

    def users(self, tag: str, *, deadline: float) -> list[dict]: ...


class RuntimeVerifier:
    def __init__(self, *, generation_reader: Callable[[], str], policy_reader,
                 api: ReadApi, expected_roles: tuple[str, ...], clock,
                 monotonic=time.monotonic, timeout: float = 4):
        if (not expected_roles or len(set(expected_roles)) != len(expected_roles)
                or any(not isinstance(r, str) or not r for r in expected_roles)
                or not 0 < timeout <= 15):
            raise ValueError("INVALID_RUNTIME_CONFIGURATION")
        self.generation = generation_reader
        self.policy = policy_reader
        self.api = api
        self.roles = expected_roles
        self.clock, self.monotonic, self.timeout = clock, monotonic, timeout

    def __call__(self, prepared: dict, execution: dict) -> dict:
        try:
            return self._verify(prepared, execution)
        except Exception:
            # Readers may include credentials in their exceptions. Never persist them.
            return dict(schema_version=2, verified=False,
                        reason="RUNTIME_UNAVAILABLE_OR_DRIFT",
                        existing_sessions_terminated=False)

    def _verify(self, prepared: dict, execution: dict) -> dict:
        deadline = self.monotonic() + self.timeout

        def check():
            if self.monotonic() >= deadline:
                raise ValueError("DEADLINE")

        generation = self.generation()
        if not isinstance(generation, str) or not generation:
            raise ValueError("GENERATION")
        before = copy.deepcopy(self.policy(prepared, execution))
        applied = execution["applied"]
        policy = {k: before[k] for k in ("fingerprint", "expiry", "enable")}
        if (type(policy["expiry"]) is not int or type(policy["enable"]) is not bool
                or any(policy[k] != applied[k] for k in policy)):
            raise ValueError("POLICY")
        roles = before["roles"]
        if (not isinstance(roles, (list, tuple)) or not all(isinstance(r, Role) for r in roles)
                or sorted(r.role for r in roles) != sorted(self.roles)
                or len({r.tag for r in roles}) != len(roles)
                or len({r.inbound_id for r in roles}) != len(roles)
                or any(type(r.inbound_id) is not int or r.inbound_id <= 0
                       or type(r.inbound_enabled) is not bool
                       or any(not isinstance(s, str) or not s for s in
                              (r.tag, r.email, r.uuid)) for r in roles)):
            raise ValueError("MAPPING")
        check()
        tags = self.api.tags(deadline=deadline)
        if (type(tags) is not list or len(tags) > 1024
                or any(not isinstance(t, str) or not t for t in tags)
                or len(set(tags)) != len(tags)):
            raise ValueError("TAGS")
        checked = {}
        pending = False
        for role in roles:
            check()
            present = policy["enable"] and role.inbound_enabled
            if role.tag not in tags:
                if role.inbound_enabled:
                    pending = True
                    checked[role.role] = "missing"
                    continue
                checked[role.role] = "inactive"
                continue
            users = self.api.users(role.tag, deadline=deadline)
            if type(users) is not list or len(users) > 10000:
                raise ValueError("USERS")
            emails = []
            for user in users:
                if (type(user) is not dict or not isinstance(user.get("email"), str)
                        or not user["email"] or type(user.get("account")) is not dict):
                    raise ValueError("USER_SCHEMA")
                emails.append(user["email"])
            if len(set(emails)) != len(emails):
                raise ValueError("DUPLICATE_USER")
            matches = [u for u in users if u["email"] == role.email]
            if present:
                if not matches:
                    pending = True
                    checked[role.role] = "absent"
                    continue
                if (len(matches) != 1 or matches[0]["account"].get("id") != role.uuid
                        or matches[0]["account"].get("type") != "vless"):
                    raise ValueError("MEMBERSHIP")
                checked[role.role] = "present"
            else:
                if matches:
                    if (matches[0]["account"].get("id") != role.uuid
                            or matches[0]["account"].get("type") != "vless"):
                        raise ValueError("MEMBERSHIP")
                    pending = True
                    checked[role.role] = "present"
                    continue
                checked[role.role] = "absent" if role.inbound_enabled else "inactive"
        after = self.policy(prepared, execution)
        if before != after or self.generation() != generation:
            raise ValueError("DRIFT")
        check()
        now = self.clock()
        if type(now) is not int or now < 0:
            raise ValueError("CLOCK")
        if pending:
            return dict(schema_version=2, verified=False, reason="RUNTIME_STATE_NOT_APPLIED",
                        generation=generation, policy=policy, checked_at=now,
                        roles_checked=checked, existing_sessions_terminated=False)
        return dict(schema_version=2, verified=True, generation=generation,
                    policy=policy, checked_at=now, roles_checked=checked,
                    new_connections_state_verified=True,
                    existing_sessions_terminated=False)
