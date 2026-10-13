"""Local quota persistence. Not wired to portal, panel or a production worker."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Callable

MAX_BYTES = 2**63 - 1
STALE_MS = 15000


def _number(value: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_BYTES:
        raise ValueError('NONNEGATIVE_INT64_REQUIRED')
    return value


def _identity(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError('IDENTITY_REQUIRED')
    return value


def _counters(values: dict) -> dict:
    if not isinstance(values, dict) or set(values) != {'uplink', 'downlink'}:
        raise ValueError('TWO_COUNTERS_REQUIRED')
    return {key: _number(value) for key, value in values.items()}


class QuotaStore:
    def __init__(self, path: Path, *, gate=None) -> None:
        self.path = path
        self.gate = gate
        with self.gate.hold() if self.gate is not None else nullcontext():
            self._initialize()

    def _initialize(self) -> None:
        with closing(self._connect()) as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS accounts (
                    account TEXT PRIMARY KEY, node TEXT NOT NULL, period TEXT NOT NULL,
                    generation TEXT NOT NULL, valid_at INTEGER NOT NULL,
                    attempt_at INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS periods (
                    account TEXT, period TEXT, legacy INTEGER NOT NULL,
                    delta INTEGER NOT NULL, limit_bytes INTEGER NOT NULL,
                    PRIMARY KEY(account,period));
                CREATE TABLE IF NOT EXISTS checkpoints (
                    account TEXT, generation TEXT, uplink INTEGER, downlink INTEGER,
                    PRIMARY KEY(account,generation));
                CREATE TABLE IF NOT EXISTS blocks (
                    account TEXT, reason TEXT, PRIMARY KEY(account,reason));
                CREATE TABLE IF NOT EXISTS gaps (
                    account TEXT, event TEXT, reason TEXT,
                    PRIMARY KEY(account,event,reason));
                CREATE TABLE IF NOT EXISTS intents (
                    id INTEGER PRIMARY KEY, account TEXT, period TEXT, revision INTEGER,
                    action TEXT, reason TEXT, state TEXT NOT NULL DEFAULT 'pending');
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT NOT NULL);
            ''')

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _account(self, c: sqlite3.Connection, account: str) -> sqlite3.Row:
        row = c.execute('SELECT * FROM accounts WHERE account=?', (account,)).fetchone()
        if row is None:
            raise LookupError('ACCOUNT_NOT_MIGRATED')
        return row

    def _event(self, event: str, payload: dict, action: Callable,
               fault: Callable | None = None) -> dict:
        with self.gate.hold() if self.gate is not None else nullcontext():
            return self._event_locked(event, payload, action, fault)

    def _event_locked(self, event: str, payload: dict, action: Callable,
                      fault: Callable | None = None) -> dict:
        _identity(event)
        serialized = json.dumps(payload, sort_keys=True)
        with closing(self._connect()) as c:
            c.execute('BEGIN IMMEDIATE')
            try:
                prior = c.execute('SELECT payload,result FROM events WHERE id=?', (event,)).fetchone()
                if prior:
                    if prior['payload'] != serialized:
                        raise ValueError('IDEMPOTENCY_CONFLICT')
                    c.rollback()
                    return json.loads(prior['result'])
                result = action(c)
                c.execute('INSERT INTO events VALUES(?,?,?)',
                          (event, serialized, json.dumps(result)))
                if fault is not None:
                    fault()
                c.commit()
                return result
            except BaseException:
                c.rollback()
                raise

    def _block(self, c, account: str, reason: str) -> None:
        if c.execute('SELECT 1 FROM blocks WHERE account=? AND reason=?',
                     (account, reason)).fetchone():
            return
        c.execute('INSERT INTO blocks VALUES(?,?)', (account, reason))
        row = self._account(c, account)
        c.execute('INSERT INTO intents(account,period,revision,action,reason) VALUES(?,?,?,?,?)',
                  (account, row['period'], row['revision'],
                   'disable_new' if reason == 'stale' else 'disable_and_terminate', reason))

    def _exhaust(self, c, account: str) -> None:
        a = self._account(c, account)
        p = c.execute('SELECT * FROM periods WHERE account=? AND period=?',
                      (account, a['period'])).fetchone()
        if p['limit_bytes'] > 0 and p['legacy'] + p['delta'] >= p['limit_bytes']:
            self._block(c, account, 'quota')

    @staticmethod
    def _view(c: sqlite3.Connection, account: str, now_ms: int) -> dict:
        a = c.execute('SELECT * FROM accounts WHERE account=?', (account,)).fetchone()
        if a is None:
            raise LookupError('ACCOUNT_NOT_MIGRATED')
        if now_ms < a['valid_at']:
            raise ValueError('CLOCK_BEFORE_VALID_OBSERVATION')
        p = c.execute('SELECT * FROM periods WHERE account=? AND period=?',
                      (account, a['period'])).fetchone()
        if p is None:
            raise ValueError('ACCOUNT_PERIOD_UNAVAILABLE')
        reasons = {r[0] for r in c.execute('SELECT reason FROM blocks WHERE account=?', (account,))}
        stale = p['limit_bytes'] > 0 and now_ms - a['valid_at'] > STALE_MS
        if stale:
            reasons.add('stale')
        gaps = sorted({r[0] for r in c.execute('SELECT reason FROM gaps WHERE account=?', (account,))})
        intent_pending = bool(c.execute(
            "SELECT 1 FROM intents WHERE account=? AND state NOT IN ('done','superseded')",
                                        (account,)).fetchone())
        pending_commands = []
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='commands'").fetchone():
            pending_commands = [r[0] for r in c.execute(
                "SELECT id FROM commands WHERE account=? AND state!='confirmed' ORDER BY id", (account,))]
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_inbox'").fetchone():
            pending_commands = sorted(set(pending_commands) | {r[0] for r in c.execute(
                "SELECT command_id FROM quota_inbox WHERE account=? AND state!='completed'",
                (account,))})
        return dict(account=account, period_id=a['period'], used_bytes=p['legacy']+p['delta'],
                    legacy_base=p['legacy'], delta_bytes=p['delta'], limit_bytes=p['limit_bytes'],
                    valid_at=a['valid_at'], attempt_at=a['attempt_at'], revision=a['revision'],
                    quality='degraded' if gaps else 'observed', gaps=gaps,
                    blocked_reasons=sorted(reasons), allowed=not reasons,
                    exhausted_latched='quota' in reasons,
                    intent_pending=intent_pending, pending_commands=pending_commands,
                    apply_pending=intent_pending or bool(pending_commands))

    def snapshot(self, account: str, now_ms: int) -> dict:
        _identity(account); _number(now_ms)
        with closing(self._connect()) as c:
            c.execute('BEGIN')
            return self._view(c, account, now_ms)

    def migrate(self, event: str, *, account: str, node: str, period: str,
                generation: str, legacy_bytes: int, limit_bytes: int, counters: dict,
                legacy_read_ms: int, raw_read_ms: int, stable: bool = True,
                fault: Callable | None = None) -> dict:
        for v in (account, node, period, generation): _identity(v)
        for v in (legacy_bytes, limit_bytes, legacy_read_ms, raw_read_ms): _number(v)
        counters = _counters(counters)
        if stable is not True or legacy_read_ms > raw_read_ms:
            raise ValueError('STABLE_ORDERED_MIGRATION_REQUIRED')
        payload = dict(operation='migrate', account=account, node=node, period=period,
                       generation=generation, legacy_bytes=legacy_bytes, limit_bytes=limit_bytes,
                       counters=counters, legacy_read_ms=legacy_read_ms, raw_read_ms=raw_read_ms)
        def action(c):
            if c.execute('SELECT 1 FROM accounts WHERE account=?', (account,)).fetchone():
                raise ValueError('ALREADY_MIGRATED')
            c.execute('INSERT INTO accounts VALUES(?,?,?,?,?,?,0)',
                      (account, node, period, generation, raw_read_ms, raw_read_ms))
            c.execute('INSERT INTO periods VALUES(?,?,?,0,?)', (account, period, legacy_bytes, limit_bytes))
            c.execute('INSERT INTO checkpoints VALUES(?,?,?,?)',
                      (account, generation, counters['uplink'], counters['downlink']))
            c.execute('INSERT INTO gaps VALUES(?,?,?)', (account, event, 'legacy_partial'))
            self._exhaust(c, account)
            return self._view(c, account, raw_read_ms)
        return self._event(event, payload, action, fault)

    def observe(self, event: str, *, account: str, node: str, generation: str,
                counters: dict | None, observed_ms: int, stable: bool = True,
                fault: Callable | None = None) -> dict:
        for v in (account, node, generation): _identity(v)
        _number(observed_ms)
        if type(stable) is not bool: raise ValueError('BOOLEAN_REQUIRED')
        if counters is not None: counters = _counters(counters)
        payload = dict(operation='observe', account=account, node=node, generation=generation,
                       counters=counters, observed_ms=observed_ms, stable=stable)
        def action(c):
            a = self._account(c, account)
            if a['node'] != node: raise ValueError('SECOND_NODE_NOT_SUPPORTED')
            if observed_ms < a['attempt_at']: raise ValueError('OUT_OF_ORDER_OBSERVATION')
            c.execute('UPDATE accounts SET attempt_at=?,revision=revision+1 WHERE account=?',
                      (observed_ms, account))
            old = c.execute('SELECT * FROM checkpoints WHERE account=? AND generation=?',
                            (account, generation)).fetchone()
            issue = ('generation_unstable' if not stable else 'api_error' if counters is None else
                     'retired_generation' if old and generation != a['generation'] else
                     'counter_regressed' if old and any(counters[k] < old[k] for k in counters) else None)
            if issue:
                c.execute('INSERT INTO gaps VALUES(?,?,?)', (account, event, issue))
            else:
                delta = sum(counters[k] - (old[k] if old else 0) for k in counters)
                p = c.execute('SELECT * FROM periods WHERE account=? AND period=?',
                              (account, a['period'])).fetchone()
                _number(p['legacy'] + p['delta'] + delta)
                if generation != a['generation']:
                    c.execute('INSERT INTO gaps VALUES(?,?,?)',
                              (account, event, 'previous_generation_tail_unknown'))
                c.execute('INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?)',
                          (account, generation, counters['uplink'], counters['downlink']))
                c.execute('UPDATE periods SET delta=delta+? WHERE account=? AND period=?',
                          (delta, account, a['period']))
                c.execute('UPDATE accounts SET generation=?,valid_at=? WHERE account=?',
                          (generation, observed_ms, account))
                self._exhaust(c, account)
            self._stale(c, account, observed_ms)
            result = self._view(c, account, observed_ms)
            result['observation_issue'] = issue
            return result
        return self._event(event, payload, action, fault)

    def _stale(self, c, account: str, now_ms: int) -> None:
        view = self._view(c, account, now_ms)
        if 'stale' in view['blocked_reasons']: self._block(c, account, 'stale')

    def tick(self, event: str, *, account: str, now_ms: int) -> dict:
        _identity(account); _number(now_ms)
        def action(c):
            self._stale(c, account, now_ms)
            return self._view(c, account, now_ms)
        return self._event(event, dict(operation='tick',account=account,now_ms=now_ms), action)

    def set_reason(self, event: str, *, account: str, reason: str,
                   blocked: bool, now_ms: int) -> dict:
        _identity(account); _number(now_ms)
        if reason not in ('manual', 'billing', 'expiry') or type(blocked) is not bool:
            raise ValueError('EXPLICIT_EXTERNAL_REASON_REQUIRED')
        def action(c):
            self._account(c, account)
            c.execute('UPDATE accounts SET revision=revision+1 WHERE account=?', (account,))
            if blocked: self._block(c, account, reason)
            else: c.execute('DELETE FROM blocks WHERE account=? AND reason=?', (account, reason))
            return self._view(c, account, now_ms)
        return self._event(event, dict(operation='reason', account=account,reason=reason,
                                       blocked=blocked,now_ms=now_ms), action)

    def reconcile_stale(self, event: str, *, account: str, now_ms: int) -> dict:
        _identity(account); _number(now_ms)
        def action(c):
            a = self._account(c, account)
            if now_ms < a['valid_at'] or now_ms-a['valid_at'] > STALE_MS:
                raise ValueError('FRESH_OBSERVATION_REQUIRED')
            c.execute('DELETE FROM blocks WHERE account=? AND reason=?', (account,'stale'))
            c.execute('UPDATE accounts SET revision=revision+1 WHERE account=?', (account,))
            # No enable command: future executor must reconcile all reasons/runtime.
            return self._view(c, account, now_ms)
        return self._event(event, dict(operation='reconcile_stale',account=account,now_ms=now_ms), action)
