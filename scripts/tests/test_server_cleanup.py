import importlib.util
import tempfile
import unittest
from pathlib import Path

spec=importlib.util.spec_from_file_location('server_cleanup',
    Path(__file__).resolve().parents[1]/'13m-server-cleanup.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


class Tests(unittest.TestCase):
    def test_panel_failure_still_requests_observer_and_splice_rollback(self):
        class Panel:
            def request(self,*_):raise TimeoutError()
        class Adapter:
            def disable(self,*_):raise TimeoutError()
        original=m.restore_routing
        def failed(*_):raise TimeoutError()
        m.restore_routing=failed
        try:
            with tempfile.TemporaryDirectory() as d:
                folder=Path(d)
                self.assertEqual(m.cleanup(Panel(),folder,Adapter(),None),
                                 ['disable','reserve','routing'])
                self.assertTrue((folder/'stop-observer.txt').exists())
                self.assertEqual((folder/'restore-splice.txt').read_text(),'RESTORE_SPLICE')
        finally:m.restore_routing=original

    def test_route_restore_precedes_restart_request(self):
        order=[]
        class Panel:
            def request(self,*_):order.append('reserve')
        class Adapter:
            def disable(self,*_):order.append('disable')
        original=m.restore_routing
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            def route(*_):
                self.assertFalse((folder/'restore-splice.txt').exists())
                order.append('routing')
            m.restore_routing=route
            try:self.assertEqual(m.cleanup(Panel(),folder,Adapter(),None),[])
            finally:m.restore_routing=original
            self.assertEqual(order,['disable','reserve','routing'])
            self.assertTrue((folder/'restore-splice.txt').exists())
