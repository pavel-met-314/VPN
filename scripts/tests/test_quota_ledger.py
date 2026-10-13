import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('quota_ledger',
    Path(__file__).resolve().parents[1] / '13f-quota-ledger.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name)/'shadow.db'
        self.ledger = module.Ledger(self.path)

    def tearDown(self):
        self.ledger.close()
        self.folder.cleanup()

    def observe(self, identifier, down=0, up=0, **options):
        defaults = dict(node='local', email='synthetic', generation='boot:1:1',
                        counters={'uplink':up,'downlink':down})
        defaults.update(options)
        return self.ledger.observe(identifier, **defaults)

    def test_cold_and_independent_directions(self):
        self.assertEqual(self.observe('a',16,2)['delta'],18)
        self.assertEqual(self.observe('b',32,3)['observed_total'],35)

    def test_restart_and_nodes(self):
        self.observe('a',80)
        result = self.observe('b',16,generation='boot:2:2')
        self.assertEqual(result['observed_total'],96)
        self.assertIn('previous_generation_tail_unknown',result['issues'])
        self.assertEqual(self.observe('c',10,node='future')['observed_total'],106)
        self.assertEqual(self.observe('late',100)['delta'],0)
        with self.assertRaises(ValueError):
            self.observe('reset-multiple',16,generation='boot:2:2',reset=True)

    def test_retry_and_collector_restart(self):
        expected = self.observe('a',16)
        self.ledger.close()
        self.ledger = module.Ledger(self.path)
        self.assertEqual(self.observe('a',16),expected)
        self.assertEqual(self.observe('b',16)['delta'],0)
        with self.assertRaises(ValueError):
            self.observe('a',17)

    def test_atomic_rollback(self):
        def fail():
            raise RuntimeError('simulated crash')
        with self.assertRaises(RuntimeError):
            self.observe('a',16,fault=fail)
        self.assertEqual(self.ledger.total('synthetic'),0)
        self.assertEqual(self.observe('a',16)['delta'],16)

    def test_invalid_observations_keep_checkpoint(self):
        self.observe('a',16)
        for index, options in enumerate((dict(down=8),dict(down=-1),
            dict(counters={}),dict(counters=None),dict(stable=False),dict(up=True))):
            result=self.observe(str(index),**options)
            self.assertEqual(result['delta'],0)
            self.assertTrue(result['issues'])
        self.assertEqual(self.observe('b',20)['delta'],4)

    def test_period_boundary_and_idempotent_reset(self):
        self.observe('a',16)
        result=self.observe('reset',20,reset=True)
        self.assertEqual(result['period_used'],0)
        self.assertEqual(self.observe('reset',20,reset=True),result)
        self.assertEqual(self.observe('b',25)['period_used'],5)
        with self.assertRaises(ValueError):
            self.observe('bad-reset',counters=None,reset=True)
        self.assertEqual(self.ledger.used('synthetic'),5)

    def test_working_pilot_replay(self):
        path=Path(__file__).resolve().parents[2]/'android-poc/app/build/qa-quota-pilot/cold-parallel-result.json'
        if not path.exists():
            self.skipTest('Private pilot evidence unavailable')
        evidence=json.loads(path.read_text())
        for index,sample in enumerate(evidence['samples']+[evidence['after']]):
            generation=sample['core_generation']
            self.observe('sample-'+str(index),generation=str(generation['pid'])+':'+generation['start_ticks'],
                         counters=sample.get('raw_stats'),stable=sample['generation_stable'])
        self.assertEqual(self.ledger.total('synthetic'),16814122)

    def test_local_xray_evidence(self):
        path=Path(__file__).resolve().parents[2]/'android-poc/app/build/qa-quota-diagnosis/ledger-lab-results.json'
        if not path.exists():
            self.skipTest('Local Xray evidence unavailable')
        cases=json.loads(path.read_text())
        self.assertEqual(len(cases),2)
        accumulated=0
        for case in cases:
            self.assertFalse(case['splice_logged'])
            for request in case['requests']:
                self.assertEqual((request['exit'],request['http'],request['downloaded']),
                                 (0,'200',8388608))
            accumulated+=case['samples'][-1]['core_bytes']
            self.assertEqual(case['samples'][-1]['ledger']['observed_total'],accumulated)
            self.assertTrue(any(s['ledger']['delta']>0 and s['source_bytes']<16777216
                                for s in case['samples']))
        self.assertTrue(any('previous_generation_tail_unknown' in s['ledger']['issues']
                            for s in cases[1]['samples']))


if __name__=='__main__':
    unittest.main()
