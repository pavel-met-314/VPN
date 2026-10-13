import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

spec=importlib.util.spec_from_file_location('quota_shadow',
    Path(__file__).resolve().parents[1]/'13g-quota-shadow.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.ledger=module.module.Ledger(Path(self.folder.name)/'ledger.db')

    def tearDown(self):
        self.ledger.close()
        self.folder.cleanup()

    def raw(self):
        return json.dumps({'stat':[
            {'name':'user>>>test>>>traffic>>>uplink','value':'2'},
            {'name':'user>>>test>>>traffic>>>downlink','value':'16'},
            {'name':'user>>>other>>>traffic>>>downlink','value':'900'}]})

    def test_exact_filter_no_reset_and_retry(self):
        def run(*args):
            self.assertIn('-reset=false',args)
            self.assertIn('--server=127.0.0.1:12345',args)
            return self.raw()
        for expected in (18,0):
            result=module.collect(self.ledger,Path('xray'),'node','test',
                                  lambda:('boot:1:1',12345),run)
            self.assertEqual(result['delta'],expected)

    def test_generation_race(self):
        sequence=iter([('boot:1:1',12345),('boot:2:2',12345)])
        result=module.collect(self.ledger,Path('xray'),'node','test',
                              lambda:next(sequence),lambda *_:self.raw())
        self.assertEqual(result['delta'],0)
        self.assertIn('generation_changed_during_rpc',result['issues'])

    def test_rpc_failure(self):
        def fail(*_):
            raise subprocess.TimeoutExpired('xray',4)
        result=module.collect(self.ledger,Path('xray'),'node','test',
                              lambda:('boot:1:1',12345),fail)
        self.assertEqual(result['issues'],['api_error'])

    def test_malformed_and_duplicate_stats(self):
        for value in (True,-1,'-1'):
            with self.assertRaises(ValueError):
                module.parse_stats(json.dumps({'stat':[{'name':'user>>>test>>>traffic>>>uplink',
                                                       'value':value}]}),'test')
        with self.assertRaises(ValueError):
            stats=json.loads(self.raw())['stat']
            module.parse_stats(json.dumps({'stat':stats+[stats[0]]}),'test')


if __name__=='__main__':
    unittest.main()
