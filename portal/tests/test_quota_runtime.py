import copy
import unittest
from unittest.mock import Mock

from app.quota_runtime import Role, RuntimeVerifier
import test_quota_policy as policy_fixtures


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.roles = [Role("primary", 1, "main", "synthetic", "uuid", True),
                      Role("reserve", 2, "backup", "synthetic", "uuid", True)]
        self.snapshot = dict(fingerprint="a" * 64, expiry=10000,
                             enable=True, roles=self.roles)
        self.execution = dict(applied={k: self.snapshot[k]
                                      for k in ("fingerprint", "expiry", "enable")})
        self.api = Mock()
        self.api.tags.return_value = ["main", "backup"]
        self.api.users.return_value = [dict(email="synthetic",
                                           account=dict(id="uuid", type="vless"))]
        self.generation = Mock(return_value="boot:pid:ticks:inode")
        self.policy = Mock(side_effect=lambda p, e: copy.deepcopy(self.snapshot))
        self.tick = 0
        self.verifier = RuntimeVerifier(generation_reader=self.generation,
            policy_reader=self.policy, api=self.api, expected_roles=("primary", "reserve"),
            clock=lambda: 1000, monotonic=lambda: self.tick)

    def verify(self):
        return self.verifier({}, self.execution)

    def test_both_present_without_secrets(self):
        proof = self.verify()
        self.assertTrue(proof["verified"])
        self.assertEqual(proof["roles_checked"], dict(primary="present", reserve="present"))
        self.assertFalse(proof["existing_sessions_terminated"])
        self.assertNotIn("synthetic", str(proof))
        self.assertNotIn("uuid", str(proof))

    def test_disabled_reserve_and_disabled_account(self):
        self.roles[1] = Role("reserve", 2, "backup", "synthetic", "uuid", False)
        self.api.tags.return_value = ["main"]
        self.assertEqual(self.verify()["roles_checked"]["reserve"], "inactive")
        self.snapshot["enable"] = self.execution["applied"]["enable"] = False
        self.api.users.return_value = []
        self.assertTrue(self.verify()["verified"])
        self.api.users.return_value = [dict(email="synthetic", account={})]
        self.assertFalse(self.verify()["verified"])

    def test_invalid_membership_schema_and_duplicates(self):
        for users in (None, {}, [dict(email="synthetic", account=dict(id="wrong", type="vless"))],
                      [dict(email="synthetic", account=dict(id="uuid", type="vmess"))],
                      [dict(email="synthetic")], self.api.users.return_value * 2):
            with self.subTest(users=users):
                self.api.users.return_value = users
                self.assertFalse(self.verify()["verified"])

    def test_tags_mapping_and_policy_drift(self):
        for tags in (["main"], ["main", "main", "backup"], None):
            self.api.tags.return_value = tags
            self.assertFalse(self.verify()["verified"])
        self.api.tags.return_value = ["main", "backup"]
        self.snapshot["roles"] = self.roles[:1]
        self.assertFalse(self.verify()["verified"])
        self.snapshot["roles"] = self.roles
        changed = copy.deepcopy(self.snapshot)
        changed["expiry"] += 1
        self.policy.side_effect = [self.snapshot, changed]
        self.assertFalse(self.verify()["verified"])

    def test_generation_timeout_and_sanitized_exception(self):
        self.generation.side_effect = ["boot:pid:ticks:inode", "changed"]
        self.assertFalse(self.verify()["verified"])
        self.generation.side_effect = None
        def slow(**kwargs):
            self.tick = 5
            return ["main", "backup"]
        self.api.tags.side_effect = slow
        self.assertFalse(self.verify()["verified"])
        self.api.tags.side_effect = RuntimeError("secret-password")
        proof = self.verify()
        self.assertFalse(proof["verified"])
        self.assertNotIn("secret-password", str(proof))


class RuntimePolicyIntegrationTests(unittest.TestCase):
    def test_real_policy_and_executor_with_read_api_verifier(self):
        fixture = policy_fixtures.QuotaPolicyTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.prepare()
        roles = [Role("primary", 1, "main", "synthetic", "uuid", True),
                 Role("reserve", 2, "backup", "synthetic", "uuid", False)]
        def reader(p, e):
            state = fixture.fixture.fixture.admin.capture_target_state(
                inbound_remark="main", client_email="alice-test")
            return dict(**{k: state[k] for k in ("fingerprint", "expiry", "enable")}, roles=roles)
        api = Mock()
        api.tags.return_value = ["main"]
        api.users.return_value = [dict(email="synthetic", account=dict(id="uuid", type="vless"))]
        fixture.fixture.executor.runtime = RuntimeVerifier(
            generation_reader=lambda: "boot:pid:ticks:inode", policy_reader=reader,
            api=api, expected_roles=("primary", "reserve"), clock=lambda: 1000)
        self.assertEqual(fixture.fixture.run_command()["state"], "confirmed")
        self.assertEqual(fixture.receipts(), 1)

    def test_executor_rejects_old_partial_and_stale_proofs(self):
        fixture = policy_fixtures.QuotaPolicyTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.prepare()
        for kind in ("old", "partial", "stale", "future"):
            def proof(p, e):
                value = fixture.fixture.proof(p, e)
                if kind == "old":
                    value = dict(verified=True, generation="g", **e["applied"])
                elif kind == "partial":
                    value["roles_checked"].pop("reserve")
                else:
                    value["checked_at"] = -10000 if kind == "stale" else 2000
                return value
            fixture.fixture.runtime.side_effect = proof
            self.assertEqual(fixture.fixture.run_command()["state"], "awaiting_runtime")
            self.assertEqual(fixture.receipts(), 0)
