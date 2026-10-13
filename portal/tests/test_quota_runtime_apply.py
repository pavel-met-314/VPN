import copy
import subprocess
import sys
import unittest
from unittest.mock import Mock

import test_quota_executor as fixtures
from app.quota_runtime_apply import RuntimeApply


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.QuotaExecutorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.prepare()
        self.fixture.runtime.side_effect=lambda p,e:dict(
            schema_version=2,verified=False,reason='RUNTIME_STATE_NOT_APPLIED',
            generation='synthetic-generation',checked_at=1000,
            policy={k:e['applied'][k] for k in ('fingerprint','expiry','enable')})
        self.fixture.run_command()
        self.record=self.fixture.commands.get('c')
        self.proof=self.fixture.runtime(self.record['prepared'],self.record['execution'])
        self.action=Mock()
        self.apply=RuntimeApply(commands=self.fixture.commands,gate=self.fixture.gate,
            action=self.action,generation_reader=lambda:'synthetic-generation',clock=lambda:1000)

    def call(self,proof=None):
        return self.apply(self.record['prepared'],self.record['execution'],proof or self.proof)

    def test_reserved_action_never_repeated_or_mistaken_for_proof(self):
        self.assertTrue(self.call())
        self.assertFalse(self.call())
        self.action.assert_called_once()
        self.assertEqual(self.fixture.commands.get('c')['state'],'awaiting_runtime')

    def test_stale_wrong_generation_and_unknown_do_not_run(self):
        for field,value in (('generation','changed'),('checked_at',2000),
                            ('reason','RUNTIME_UNAVAILABLE_OR_DRIFT'),('verified',True)):
            proof=copy.deepcopy(self.proof)
            proof[field]=value
            with self.assertRaises(ValueError):
                self.call(proof)
        self.action.assert_not_called()

    def test_lost_action_response_keeps_marker_without_retry(self):
        self.action.side_effect=RuntimeError('lost response')
        with self.assertRaises(RuntimeError):
            self.call()
        self.action.side_effect=None
        self.assertFalse(self.call())
        self.action.assert_called_once()

    def test_executor_confirms_only_after_independent_runtime_verification(self):
        applied=False
        def action(p,e):
            nonlocal applied
            applied=True
        self.apply.action=action
        self.fixture.executor.runtime_applier=self.apply
        self.fixture.runtime.side_effect=lambda p,e: self.fixture.proof(p,e) if applied else self.proof
        self.assertEqual(self.fixture.run_command()['state'],'confirmed')
        self.assertTrue(applied)

    def test_real_process_crash_after_reservation_does_not_repeat_action(self):
        code='''
import os,sys
from pathlib import Path
from app.quota_commands import QuotaCommands
from app.quota_gate import WorkerGate
from app.quota_runtime_apply import RuntimeApply
g=WorkerGate(Path(sys.argv[2])); c=QuotaCommands(Path(sys.argv[1]),gate=g)
r=c.get('c'); e=r['execution']
proof=dict(schema_version=2,verified=False,reason='RUNTIME_STATE_NOT_APPLIED',generation='synthetic-generation',checked_at=1000,policy={k:e['applied'][k] for k in ('fingerprint','expiry','enable')})
a=RuntimeApply(commands=c,gate=g,action=lambda p,e:os._exit(23),generation_reader=lambda:'synthetic-generation',clock=lambda:1000)
a(r['prepared'],e,proof)
'''
        result=subprocess.run([sys.executable,'-c',code,str(self.fixture.path),
                               str(self.fixture.gate.path)],capture_output=True)
        self.assertEqual(result.returncode,23,result.stderr)
        self.assertFalse(self.call())
        self.action.assert_not_called()
