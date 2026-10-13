import copy
import json
import importlib.util
import tempfile
import unittest
from pathlib import Path


def load(name,file):
    spec=importlib.util.spec_from_file_location(name,Path(__file__).resolve().parents[1]/file)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

comparator=load('comparator','13h-shadow-compare.py')
ledger_module=load('ledger_compare','13f-quota-ledger.py')


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.database=Path(self.folder.name)/'ledger.db'
        self.ledger=ledger_module.Ledger(self.database)
        core={'pid':1,'start_ticks':'2','splice_flags':['XRAY_BUF_SPLICE=disable']}
        self.phase={'before':{'generation_stable':True,'core_generation':core},
                    'after':{'generation_stable':True,'core_generation':copy.deepcopy(core),
                             'raw_stats':{'uplink':2,'downlink':16},'raw_observed_ms':1000},
                    'samples':[{'generation_stable':True,'core_generation':copy.deepcopy(core),
                                'raw_stats':{'uplink':1,'downlink':value},'raw_observed_ms':stamp}
                               for value,stamp in ((4,200),(8,400))],
                    'requests':[{'role':role,'exit':0,'http':'200','downloaded':8,'requested':8,'time_ms':800}
                                for role in ('primary','reserve')]}

    def tearDown(self):
        self.ledger.close()
        self.folder.cleanup()

    def observe(self,time=1001,down=16):
        self.ledger.observe(str(time*1000000)+':event',node='local',email='family-pilot-reserve',
                            generation='boot:1:2',counters={'uplink':2,'downlink':down})

    def test_exact_settled_comparison(self):
        self.observe()
        result=comparator.compare(self.phase,self.database)
        self.assertEqual(result['status'],'PASS')
        self.assertFalse(result['quota_enforcement_verified'])

    def test_missing_first_bytes(self):
        self.observe(down=8)
        self.assertIn('ledger_raw_mismatch',comparator.compare(self.phase,self.database)['reasons'])

    def test_stale_equal_checkpoint(self):
        self.observe(time=999)
        self.assertIn('ledger_not_settled_after_native_sample',
                      comparator.compare(self.phase,self.database)['reasons'])

    def test_generation_and_transfer_failure(self):
        self.observe()
        phase=copy.deepcopy(self.phase)
        phase['after']['core_generation']['pid']=3
        phase['requests'][1]['http']='000'
        reasons=comparator.compare(phase,self.database)['reasons']
        self.assertIn('generation_changed',reasons)
        self.assertIn('transfer_failed',reasons)

    def test_controlled_source_evidence(self):
        path=Path(__file__).resolve().parents[2]/'android-poc/app/build/qa-quota-diagnosis/controlled-lab-results.json'
        if not path.exists():
            self.skipTest('Controlled local Xray evidence unavailable')
        cases=json.loads(path.read_text())
        self.assertEqual({c['case'] for c in cases},
                         {'controlled_parallel','controlled_sequential'})
        for case in cases:
            self.assertEqual(case['comparison']['status'],'PASS')
            self.assertFalse(case['splice_logged'])
            self.assertEqual(case['source_bytes'],16777216)
            for request in case['requests']:
                self.assertEqual((request['exit'],request['http'],request['downloaded']),
                                 (0,'200',8388608))
            first_end=min(r['time_ms'] for r in case['requests'])
            during=[s for s in case['samples'] if s['raw_observed_ms'] < first_end
                    and 0 < s['source_bytes'] < 16777216]
            growing=sum(b['source_bytes']>a['source_bytes'] and b['core_bytes']>a['core_bytes']
                        for a,b in zip(during,during[1:]))
            self.assertGreaterEqual(growing,3)

    def test_previous_vps_live_failure_is_not_relaxed(self):
        root=Path(__file__).resolve().parents[2]/'android-poc/app/build/qa-active-shadow'
        phase=root/'sequential-result.json'
        database=root/'private/sequential-shadow.db'
        if not phase.exists() or not database.exists():
            self.skipTest('Private VPS pilot evidence unavailable')
        result=comparator.compare(json.loads(phase.read_text()),database)
        self.assertEqual(result['status'],'FAIL')
        self.assertEqual(result['reasons'],['live_growth_not_observed'])


if __name__=='__main__':
    unittest.main()
