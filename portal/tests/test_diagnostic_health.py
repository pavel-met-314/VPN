from __future__ import annotations

import json
from contextlib import closing
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import diagnostic_health


class DiagnosticHealthTests(unittest.TestCase):
    def test_evidence_separates_connections_and_keeps_common_checks(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            diagnostic_health.initialize(db)
            checks = [{"name": "x-ui", "ok": True},
                      {"name": "Reality :443 (primary)", "connection_id": "primary", "port": 443, "ok": True},
                      {"name": "Reality :2443 (reserve)", "connection_id": "reserve", "port": 2443, "ok": False}]
            db.execute("INSERT INTO diagnostic_health_history VALUES (?,?)", (100000, json.dumps(checks)))
            report = {"server_id": "primary", "started_at_ms": 90000, "created_at_ms": 100000}
            primary = diagnostic_health.context(db, report)
            reserve = diagnostic_health.context(db, dict(report, connection_id="reserve"))
            self.assertEqual([c.get("port") for c in primary["snapshots"][0]["checks"]], [None, 443])
            self.assertEqual([c.get("port") for c in reserve["snapshots"][0]["checks"]], [None, 2443])
            self.assertEqual(reserve["connection_history_status"], "AVAILABLE")
            self.assertFalse(reserve["snapshots"][0]["checks"][1]["ok"])

    def test_old_primary_history_is_not_evidence_for_reserve(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            diagnostic_health.initialize(db)
            db.execute("INSERT INTO diagnostic_health_history VALUES (?,?)", (100000, json.dumps(
                [{"name": "Reality :443", "ok": True}, {"name": "DNS", "ok": True}]
            )))
            report = {"server_id": "primary", "connection_id": "reserve",
                      "started_at_ms": 90000, "created_at_ms": 100000}
            evidence = diagnostic_health.context(db, report)
            self.assertEqual(evidence["connection_history_status"], "NO_HISTORY")
            self.assertEqual([c["name"] for c in evidence["snapshots"][0]["checks"]], ["DNS"])

    def test_deadline_is_a_killable_subprocess_and_targets_are_fixed(self) -> None:
        with patch("app.diagnostic_health.subprocess.run", side_effect=subprocess.TimeoutExpired("probe", 8)) as run:
            result = diagnostic_health.network_checks()
        self.assertEqual([item["code"] for item in result], ["TIMEOUT", "TIMEOUT"])
        self.assertEqual(run.call_args.kwargs["timeout"], 8)
        self.assertEqual(run.call_args.args[0][-2:], ["-m", "app.diagnostic_health"])

    def test_retention_and_correlation_preserve_independent_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            with patch("app.diagnostic_health.time.time", return_value=100):
                diagnostic_health.record(path, [{"name": "DNS", "ok": False, "code": "DNS_ERROR"}])
            with closing(sqlite3.connect(path)) as db:
                report = {"server_id": "primary", "started_at_ms": 90000, "created_at_ms": 100000}
                evidence = diagnostic_health.context(db, report)
                self.assertFalse(evidence["snapshots"][0]["checks"][0]["ok"])
                self.assertEqual(evidence["time_basis"], "CLIENT_CLOCK_UNVERIFIED")
                self.assertEqual(diagnostic_health.context(db, dict(report, server_id="imported"))["status"], "UNRELATED_SERVER")
            with patch("app.diagnostic_health.time.time", return_value=100 + diagnostic_health.RETENTION_SECONDS + 1):
                diagnostic_health.record(path, [{"name": "DNS", "ok": True, "code": "OK"}])
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM diagnostic_health_history").fetchone()[0], 1)
                self.assertTrue(json.loads(db.execute("SELECT checks FROM diagnostic_health_history").fetchone()[0])[0]["ok"])
