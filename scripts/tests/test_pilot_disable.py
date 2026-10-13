import copy
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    'pilot_disable', Path(__file__).resolve().parents[1] / '13l-pilot-disable.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Panel:
    def __init__(self):
        self.value = dict(email=module.EMAIL, uuid='synthetic', limitIp=0,
                          totalGB=module.QUOTA, enable=True, expiryTime=123456, updatedAt=1)
        self.calls = []
        self.bindings = [1, 3]
        self.corrupt = False

    def client(self):
        return dict(client=copy.deepcopy(self.value), inboundIds=self.bindings)

    def reserve(self):
        return dict(id=3)

    def request(self, path, body):
        self.calls.append((path, body))
        self.value['enable'] = body['enable']
        self.value['updatedAt'] += 1
        if self.corrupt:
            self.value['expiryTime'] += 1


class Tests(unittest.TestCase):
    def adapter(self, panel, healthy=True):
        return module.PilotAdapter(panel, generation=lambda:'boot:pid:ticks',
            restart=lambda:None, probe=lambda role:dict(source_healthy=healthy,
                                                       exit=35, downloaded=0, http='000'))

    def test_one_shared_disable_no_limit_ip_write_idempotent(self):
        p = Panel(); a = self.adapter(p)
        a.disable('primary'); a.disable('reserve')
        self.assertEqual(len(p.calls), 1)
        self.assertNotIn('limitIp', p.calls[0][1])
        self.assertEqual(p.value['uuid'], 'synthetic')
        self.assertTrue(a.blocked('primary')); self.assertTrue(a.blocked('reserve'))

    def test_refuses_foreign_identity_and_changed_bindings_before_write(self):
        for field, value in (('email','family-member'), ('totalGB',0), ('limitIp',1)):
            p = Panel(); p.value[field]=value
            with self.assertRaises(RuntimeError): self.adapter(p).disable('primary')
            self.assertFalse(p.calls)
        p = Panel(); p.bindings=[1]
        with self.assertRaises(RuntimeError): self.adapter(p).disable('primary')
        self.assertFalse(p.calls)

    def test_refuses_modified_fields_and_unhealthy_source(self):
        p = Panel(); p.corrupt=True
        with self.assertRaises(RuntimeError): self.adapter(p).disable('primary')
        p = Panel(); a=self.adapter(p, healthy=False); a.disable('primary')
        self.assertFalse(a.blocked('primary'))

    def evidence(self):
        return dict(trigger=dict(used_bytes=2097152, issues=[], generation_stable=True,
                                 age_ms=1000, time_ms=10), before_generation='old',
                    after_generation='new', restart_confirmed_ms=20,
                    requests=[dict(role=r, started_ms=1, time_ms=15, exit=18,
                                   http='200', requested=8388608, downloaded=100000)
                              for r in ('primary','reserve')],
                    new_connections=[dict(role=r, started_ms=21, source_healthy=True,
                                          exit=35, downloaded=0, http='000')
                                     for r in ('primary','reserve')],
                    confirmed=True, family_preserved=True)

    def test_accepts_complete_evidence(self):
        module.verify_result(self.evidence())

    def test_rejects_false_pass_before_trigger_source_failure_or_partial_roles(self):
        for change in ('early', 'source', 'same_generation', 'duplicate', 'quota', 'family'):
            e=self.evidence()
            if change=='early': e['requests'][0]['time_ms']=9
            if change=='source': e['new_connections'][0]['source_healthy']=False
            if change=='same_generation': e['after_generation']='old'
            if change=='duplicate': e['requests'][0]['role']='reserve'
            if change=='quota': e['trigger']['used_bytes']=1
            if change=='family': e['family_preserved']=False
            with self.subTest(change=change), self.assertRaises(ValueError):
                module.verify_result(e)
