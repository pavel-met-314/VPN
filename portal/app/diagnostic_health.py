"""Independent, bounded historical evidence. Never probes client-supplied targets."""
from __future__ import annotations

import json
from contextlib import closing
import socket
import sqlite3
import time
import urllib.request
import subprocess
import sys
from pathlib import Path

RETENTION_SECONDS = 14 * 86400


def initialize(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS diagnostic_health_history (time_ms INTEGER PRIMARY KEY, checks TEXT NOT NULL)")


def record(path: Path, checks: list[dict]) -> None:
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        initialize(db)
        now = int(time.time() * 1000)
        db.execute("INSERT OR REPLACE INTO diagnostic_health_history VALUES (?,?)", (now, json.dumps(checks)))
        db.execute("DELETE FROM diagnostic_health_history WHERE time_ms<?", (now - RETENTION_SECONDS * 1000,))


def network_checks() -> list[dict]:
    try:
        result = subprocess.run([sys.executable, "-m", "app.diagnostic_health"], capture_output=True, text=True, timeout=8, check=True)
        return json.loads(result.stdout)
    except Exception:
        return [{"name": kind, "ok": False, "code": "TIMEOUT"} for kind in ("DNS", "HTTPS")]


def _run_network_checks() -> list[dict]:
    values = []
    for kind in ("DNS", "HTTPS"):
        started = time.monotonic()
        try:
            if kind == "DNS":
                socket.getaddrinfo("www.gstatic.com", 443)
            else:
                with urllib.request.urlopen("https://www.gstatic.com/generate_204", timeout=5) as response:
                    if response.status != 204:
                        raise ValueError("HTTP_ERROR")
            code = "OK"
        except socket.gaierror:
            code = "DNS_ERROR"
        except Exception:
            code = "FAILED"
        values.append({"name": kind, "ok": code == "OK", "code": code, "duration_ms": int((time.monotonic() - started) * 1000)})
    return values


def context(db: sqlite3.Connection, report: dict) -> dict:
    initialize(db)
    if report["server_id"] != "primary":
        return {"status": "UNRELATED_SERVER", "snapshots": []}
    end = report.get("diagnostic_finished_at_ms", report["created_at_ms"])
    if end < report["started_at_ms"] or end - report["started_at_ms"] > RETENTION_SECONDS * 1000:
        return {"status": "TIME_UNCERTAIN", "snapshots": []}
    rows = db.execute("SELECT time_ms,checks FROM diagnostic_health_history WHERE time_ms BETWEEN ? AND ? ORDER BY time_ms LIMIT 120",
                      (report["started_at_ms"] - 120000, end + 120000)).fetchall()
    connection_id = report.get("connection_id") or "primary"
    snapshots = []
    has_connection_history = False
    for row in rows:
        checks = []
        for check in json.loads(row[1]):
            role = check.get("connection_id")
            # Старые Reality :443 записи относятся только к основному.
            if role is None and str(check.get("name", "")).startswith("Reality"):
                role = "primary"
            if role is not None:
                if role != connection_id:
                    continue
                has_connection_history = True
            checks.append(check)
        snapshots.append({"time_ms": row[0], "checks": checks})
    return {"status": "AVAILABLE" if rows else "NO_HISTORY", "time_basis": "CLIENT_CLOCK_UNVERIFIED",
            "connection_id": connection_id,
            "connection_history_status": "AVAILABLE" if has_connection_history else "NO_HISTORY",
            "snapshots": snapshots}


if __name__ == "__main__":
    print(json.dumps(_run_network_checks()))
