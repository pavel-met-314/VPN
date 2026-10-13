"""Local single-writer intent executor; no production adapter or CLI."""

import sqlite3
from contextlib import closing
from pathlib import Path


class Executor:
    def __init__(self, database: Path):
        self.database = database
        self.connection = sqlite3.connect(database)
        self.connection.execute('CREATE TABLE IF NOT EXISTS intents ('
                                'account TEXT, period TEXT, terminate INTEGER, '
                                'generation TEXT, done INTEGER, '
                                'PRIMARY KEY(account,period))')
        self.connection.commit()

    def close(self):
        self.connection.close()

    def apply(self, account: str, period: str, *, terminate: bool, adapter,
              fault=lambda _: None) -> str:
        """Adapter persists disable per role, verifies new-connection denial,
        and restarts its own core only. Generation includes boot/PID/ticks.
        A restart lost acknowledgement is reconciled from the generation.
        This does not prove service restoration or strict byte enforcement.
        """
        if not account or not period or type(terminate) is not bool:
            raise ValueError('VALID_INTENT_REQUIRED')
        # Independent DB lock survives commits to intents but releases on crash.
        with closing(sqlite3.connect(str(self.database) + '.lock', timeout=0)) as lock:
            lock.execute('BEGIN IMMEDIATE')
            row = self.connection.execute(
                'SELECT terminate,generation,done FROM intents WHERE account=? AND period=?',
                (account, period)).fetchone()
            if row is None:
                generation = adapter.generation()
                if not generation:
                    raise RuntimeError('GENERATION_REQUIRED')
                fault('before_intent')
                with self.connection:
                    self.connection.execute('INSERT INTO intents VALUES(?,?,?,?,0)',
                                            (account, period, int(terminate), generation))
                row = (int(terminate), generation, 0)
                fault('after_intent')
            elif terminate and not row[0]:
                # Escalate stale-accounting denial to quota session termination.
                generation = adapter.generation()
                if not generation:
                    raise RuntimeError('GENERATION_REQUIRED')
                with self.connection:
                    self.connection.execute('UPDATE intents SET terminate=1,generation=?,done=0 '
                                            'WHERE account=? AND period=?',
                                            (generation, account, period))
                row = (1, generation, 0)
            terminate, old_generation, done = row
            if done:
                if not all(adapter.blocked(role) for role in ('primary', 'reserve')):
                    raise RuntimeError('CONFIRMED_DISABLE_DRIFT')
                return 'CONFIRMED'
            for role in ('primary', 'reserve'):
                adapter.disable(role)
                fault('after_disable_' + role)
            if not all(adapter.blocked(role) for role in ('primary', 'reserve')):
                raise RuntimeError('BOTH_CONNECTIONS_NOT_BLOCKED')
            if terminate and adapter.generation() == old_generation:
                fault('before_restart')
                adapter.restart()
                fault('after_restart')
            current = adapter.generation()
            if not current or (terminate and current == old_generation):
                raise RuntimeError('SESSION_TERMINATION_NOT_CONFIRMED')
            if not all(adapter.blocked(role) for role in ('primary', 'reserve')):
                raise RuntimeError('POST_RESTART_DISABLE_NOT_CONFIRMED')
            fault('before_confirmation')
            with self.connection:
                self.connection.execute('UPDATE intents SET done=1 WHERE account=? AND period=?',
                                        (account, period))
            return 'CONFIRMED'
