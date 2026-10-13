import copy
import importlib.util
import unittest
from pathlib import Path

spec=importlib.util.spec_from_file_location('routing_exception',
    Path(__file__).resolve().parents[1]/'13j-routing-exception.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.template={'outbounds':[{'tag':'direct','protocol':'freedom'}],
                       'routing':{'rules':[{'ip':['geoip:private'],'outboundTag':'blocked'}]}}

    def test_narrow_rule_and_exact_roundtrip(self):
        original=copy.deepcopy(self.template)
        result,rule=module.prepare(self.template,['main','reserve'],'direct',12345)
        self.assertEqual(self.template,original)
        self.assertEqual(rule['user'],['family-pilot-reserve'])
        self.assertEqual(rule['ip'],['127.0.0.1/32'])
        self.assertEqual(rule['port'],'12345')
        self.assertEqual(rule['network'],'tcp')
        self.assertEqual(module.remove(result,rule),original)

    def test_rollback_preserves_other_edits(self):
        result,rule=module.prepare(self.template,['main','reserve'],'direct',12345)
        result['routing']['rules'].append({'protocol':['bittorrent'],'outboundTag':'blocked'})
        restored=module.remove(result,rule)
        self.assertEqual(len(restored['routing']['rules']),2)
        result['routing']['rules'][0]['port']='12346'
        with self.assertRaises(ValueError):module.remove(result,rule)

    def test_reject_ambiguous_or_existing_exception(self):
        for port in (True,80,65536):
            with self.assertRaises(ValueError):
                module.prepare(self.template,['main','reserve'],'direct',port)
        with self.assertRaises(ValueError):
            module.prepare(self.template,['main','main'],'direct',12345)
        result,_=module.prepare(self.template,['main','reserve'],'direct',12345)
        with self.assertRaises(ValueError):module.prepare(result,['main','reserve'],'direct',12345)
        with self.assertRaises(ValueError):module.prepare(self.template,['main','reserve'],'other',12345)


if __name__=='__main__':
    unittest.main()
