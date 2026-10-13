"""Durable at-most-once runtime action. No privileged helper is installed here."""
import hashlib
import json
import sqlite3
from contextlib import closing


class RuntimeApply:
    def __init__(self, *, commands, gate, action, generation_reader, clock):
        if gate is None or commands.gate is not gate:
            raise ValueError("SHARED_GATE_REQUIRED")
        self.commands, self.gate, self.action = commands, gate, action
        self.generation, self.clock = generation_reader, clock
        with gate.hold(), closing(self._connect()) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS runtime_actions (
                command_id TEXT, target_hash TEXT, generation TEXT, state TEXT,
                PRIMARY KEY(command_id,target_hash))''')
            conn.commit()

    def _connect(self):
        return sqlite3.connect(self.commands.path.resolve().as_uri()+'?mode=rw',uri=True,timeout=1)

    def __call__(self, prepared, execution, proof):
        with self.gate.hold():
            record=self.commands.get(prepared['command_id'])
            applied=execution['applied']
            if (record['state']!='awaiting_runtime' or record['prepared']!=prepared
                    or record['execution']['applied']!=applied
                    or proof.get('schema_version')!=2 or proof.get('verified') is not False
                    or proof.get('reason')!='RUNTIME_STATE_NOT_APPLIED'
                    or proof.get('policy')!={k:applied[k] for k in ('fingerprint','expiry','enable')}
                    or type(proof.get('checked_at')) is not int
                    or not 0<=self.clock()-proof['checked_at']<=5000
                    or not isinstance(proof.get('generation'),str)
                    or not proof['generation'] or self.generation()!=proof['generation']):
                raise ValueError('RUNTIME_ACTION_CONTEXT_UNAVAILABLE')
            digest=hashlib.sha256(json.dumps(applied,sort_keys=True).encode()).hexdigest()
            with closing(self._connect()) as conn:
                conn.execute('BEGIN IMMEDIATE')
                if conn.execute('SELECT 1 FROM runtime_actions WHERE command_id=? AND target_hash=?',
                                (prepared['command_id'],digest)).fetchone():
                    conn.rollback()
                    return False
                # Commit BEFORE the action. A lost response/crash must never
                # automatically restart all family sessions a second time.
                conn.execute('INSERT INTO runtime_actions VALUES(?,?,?,?)',
                    (prepared['command_id'],digest,proof['generation'],'attempt_reserved'))
                conn.commit()
            self.action(prepared,execution)
            with closing(self._connect()) as conn:
                conn.execute('UPDATE runtime_actions SET state=? WHERE command_id=? AND target_hash=?',
                             ('action_returned',prepared['command_id'],digest))
                conn.commit()
            # This is NOT verification or proof of old-session termination.
            return True
