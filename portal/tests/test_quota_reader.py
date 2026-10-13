import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from app.quota_reader import QuotaSnapshotReader
from app.quota_service import QuotaService
from app.quota_store import QuotaStore
from app.xui_db import ClientTraffic


class QuotaReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "ledger with spaces.db"
        self.writer = QuotaStore(self.path)
        self.writer.migrate("baseline", account="pilot", node="one", period="p",
                            generation="g", legacy_bytes=10, limit_bytes=100,
                            counters={"uplink": 50, "downlink": 50},
                            legacy_read_ms=1000, raw_read_ms=1000)
        self.reader = QuotaSnapshotReader(self.path)

    def test_reader_matches_writer_without_modifying_database(self):
        before = hashlib.sha256(self.path.read_bytes()).digest()
        self.assertEqual(self.reader.snapshot("pilot", 1000),
                         self.writer.snapshot("pilot", 1000))
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), before)
        self.assertFalse(hasattr(self.reader, "migrate"))

    def test_missing_database_is_unknown_and_is_not_created(self):
        missing = self.path.parent / "missing.db"
        view = QuotaService(QuotaSnapshotReader(missing)).access(
            "pilot", traffic=ClientTraffic(0, 0, 0, 0, 0),
            requires_payment=False, now_ms=1000)
        self.assertEqual(view.status, "unknown")
        self.assertFalse(missing.exists())

    def test_reader_sees_pending_disable_and_stale_without_writing(self):
        self.writer.set_reason("off", account="pilot", reason="manual",
                               blocked=True, now_ms=1000)
        view = self.reader.snapshot("pilot", 16001)
        self.assertTrue(view["intent_pending"])
        self.assertEqual(view["blocked_reasons"], ["manual", "stale"])
        self.assertEqual(self.writer.snapshot("pilot", 1000)["blocked_reasons"], ["manual"])

    def test_incomplete_schema_and_period_fail_closed(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("DELETE FROM periods")
            connection.commit()
        with self.assertRaises(ValueError):
            self.reader.snapshot("pilot", 1000)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("DROP TABLE periods")
            connection.commit()
        with self.assertRaises(sqlite3.Error):
            self.reader.snapshot("pilot", 1000)

    def test_snapshot_pins_all_reads_to_one_transaction(self):
        # Exercise concurrent WAL writes rather than a mocked snapshot.
        with closing(sqlite3.connect(self.path)) as setup:
            setup.execute("PRAGMA journal_mode=WAL")
        from unittest.mock import patch
        original = QuotaStore._view
        interleaved = False
        def read_during_write(connection, account, now):
            nonlocal interleaved
            if interleaved:
                return original(connection, account, now)
            interleaved = True
            connection.execute("SELECT * FROM accounts WHERE account=?", (account,)).fetchone()
            self.writer.observe("new", account="pilot", node="one", generation="g",
                                counters={"uplink": 70, "downlink": 50}, observed_ms=1000)
            return original(connection, account, now)
        with patch.object(QuotaStore, "_view", side_effect=read_during_write):
            observed = self.reader.snapshot("pilot", 1000)
        self.assertEqual(observed["used_bytes"], 10)
        self.assertEqual(observed["revision"], 0)
        self.assertEqual(self.reader.snapshot("pilot", 1000)["used_bytes"], 30)
