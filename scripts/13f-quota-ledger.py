"""Local shadow accounting prototype. Never writes to the panel database."""

import json
import sqlite3
from pathlib import Path


class Ledger:
    def __init__(self, path: Path) -> None:
        self.connection = sqlite3.connect(path)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS checkpoints (
                node TEXT, email TEXT, generation TEXT, direction TEXT, value INTEGER,
                PRIMARY KEY(node,email,generation,direction));
            CREATE TABLE IF NOT EXISTS totals (
                node TEXT, email TEXT, value INTEGER NOT NULL,
                PRIMARY KEY(node,email));
            CREATE TABLE IF NOT EXISTS periods (
                email TEXT PRIMARY KEY, baseline INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS generations (
                node TEXT, email TEXT, generation TEXT,
                PRIMARY KEY(node,email));
        """)

    def close(self) -> None:
        self.connection.close()

    def total(self, email: str) -> int:
        return self.connection.execute(
            'SELECT COALESCE(SUM(value),0) FROM totals WHERE email=?', (email,)
        ).fetchone()[0]

    def used(self, email: str) -> int:
        row = self.connection.execute(
            'SELECT baseline FROM periods WHERE email=?', (email,)
        ).fetchone()
        return self.total(email) - (row[0] if row else 0)

    def observe(self, event_id: str, *, node: str, email: str,
                generation: str, counters: dict | None, stable: bool = True,
                reset: bool = False, fault=None) -> dict:
        """Generation encodes boot_id/PID/start_ticks, verified around the RPC.

        Reset is a period boundary at this exact observation, not wall-clock
        attribution. Historical gaps are never asserted to be recovered.
        """
        if not all(isinstance(v, str) and v for v in (event_id, node, email, generation)):
            raise ValueError('IDENTITY_REQUIRED')
        payload = json.dumps([node, email, generation, counters, stable, reset], sort_keys=True)
        connection = self.connection
        connection.execute('BEGIN IMMEDIATE')
        try:
            previous = connection.execute('SELECT payload,result FROM events WHERE id=?',
                                          (event_id,)).fetchone()
            if previous:
                if previous[0] != payload:
                    raise ValueError('IDEMPOTENCY_CONFLICT')
                connection.rollback()
                return json.loads(previous[1])
            issues, updates, delta = [], [], 0
            if not stable:
                issues.append('generation_changed_during_rpc')
            elif counters is None:
                issues.append('api_error')
            elif set(counters) != {'uplink', 'downlink'}:
                issues.append('counter_missing_or_unexpected')
            elif any(type(v) is not int or v < 0 or v > 2**63-1 for v in counters.values()):
                issues.append('invalid_counter')
            else:
                known = connection.execute(
                    'SELECT DISTINCT generation FROM checkpoints WHERE node=? AND email=?',
                    (node, email)).fetchall()
                active = connection.execute('SELECT generation FROM generations WHERE node=? AND email=?',
                                            (node,email)).fetchone()
                if active and active[0] != generation and generation in {r[0] for r in known}:
                    issues.append('retired_generation')
                if known and generation not in {r[0] for r in known}:
                    issues.append('previous_generation_tail_unknown')
                for direction, value in counters.items():
                    row = connection.execute(
                        'SELECT value FROM checkpoints WHERE node=? AND email=? '
                        'AND generation=? AND direction=?',
                        (node, email, generation, direction)).fetchone()
                    if row and value < row[0]:
                        issues.append('counter_regressed')
                    updates.append((node, email, generation, direction, value))
                    delta += value - (row[0] if row else 0)
            rejected = any(issue != 'previous_generation_tail_unknown' for issue in issues)
            if rejected:
                delta = 0
            else:
                connection.execute('INSERT OR REPLACE INTO generations VALUES(?,?,?)',
                                   (node,email,generation))
                connection.executemany('INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?,?)', updates)
                connection.execute('INSERT INTO totals VALUES(?,?,?) ON CONFLICT(node,email) '
                                   'DO UPDATE SET value=value+excluded.value', (node, email, delta))
            if reset:
                if rejected:
                    raise ValueError('RESET_REQUIRES_VALID_BOUNDARY')
                if connection.execute('SELECT COUNT(*) FROM totals WHERE email=?', (email,)).fetchone()[0] > 1:
                    raise ValueError('MULTINODE_RESET_REQUIRES_COORDINATED_BOUNDARY')
                connection.execute('INSERT OR REPLACE INTO periods VALUES(?,?)',
                                   (email, self.total(email)))
            result = {'delta': delta, 'observed_total': self.total(email),
                      'period_used': self.used(email), 'issues': issues,
                      'completeness': 'not_proven'}
            connection.execute('INSERT INTO events VALUES(?,?,?)',
                               (event_id, payload, json.dumps(result)))
            if fault is not None:
                fault()
            connection.commit()
            return result
        except BaseException:
            connection.rollback()
            raise
