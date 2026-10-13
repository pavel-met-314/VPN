import sqlite3
import unittest

import test_connections as fixtures
from app.xui_admin import XuiAdmin


class RuntimeSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ConnectionsTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_snapshot_has_policy_and_all_bindings_without_writes(self):
        before = self.fixture.path.read_bytes()
        admin = self.fixture.admin
        snapshot = admin.capture_runtime_snapshot(inbound_remark="main", client_email="alice-test")
        self.assertEqual(snapshot["policy"], admin.capture_target_state(
            inbound_remark="main", client_email="alice-test"))
        self.assertEqual(len(snapshot["bindings"]), 2)
        self.assertEqual(before, self.fixture.path.read_bytes())

    def test_missing_db_is_not_created(self):
        path = self.fixture.path.parent / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            XuiAdmin(path).capture_runtime_snapshot(inbound_remark="main", client_email="alice-test")
        self.assertFalse(path.exists())
