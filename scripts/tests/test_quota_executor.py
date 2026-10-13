import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    'quota_executor', Path(__file__).resolve().parents[1] / '13k-quota-executor.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Adapter:
    def __init__(self):
        self.disabled = set()
        self.pid = 1
        self.restarts = 0
        self.restart_error = False
        self.lost_reply = False
        self.partial = False

    def generation(self):
        return 'boot:pid:' + str(self.pid)

    def disable(self, role):
        if role == 'reserve' and self.partial:
            raise TimeoutError()
        self.disabled.add(role)

    def blocked(self, role):
        return role in self.disabled

    def restart(self):
        if self.restart_error:
            raise TimeoutError()
        self.restarts += 1
        self.pid += 1
        if self.lost_reply:
            raise TimeoutError()


class ExecutorTests(unittest.TestCase):
    def test_crash_recovery_each_boundary_without_duplicate_restart(self):
        points = ('before_intent', 'after_intent', 'after_disable_primary',
                  'after_disable_reserve', 'before_restart', 'after_restart',
                  'before_confirmation')
        for point in points:
            with self.subTest(point=point), tempfile.TemporaryDirectory() as d:
                p = Path(d) / 'intent.db'
                adapter = Adapter()
                e = module.Executor(p)
                def fault(where):
                    if where == point:
                        raise RuntimeError('simulated_crash')
                with self.assertRaises(RuntimeError):
                    e.apply('synthetic', 'period', terminate=True, adapter=adapter, fault=fault)
                e.close()
                e = module.Executor(p)
                self.assertEqual(e.apply('synthetic', 'period', terminate=True,
                                         adapter=adapter), 'CONFIRMED')
                e.apply('synthetic', 'period', terminate=True, adapter=adapter)
                self.assertEqual(adapter.restarts, 1)
                self.assertEqual(adapter.disabled, {'primary', 'reserve'})
                e.close()

    def test_partial_disable_and_failed_restart_remain_pending(self):
        with tempfile.TemporaryDirectory() as d:
            e = module.Executor(Path(d) / 'intent.db')
            a = Adapter(); a.partial = True
            with self.assertRaises(TimeoutError):
                e.apply('synthetic', 'p', terminate=True, adapter=a)
            self.assertEqual(a.restarts, 0)
            a.partial = False; a.restart_error = True
            with self.assertRaises(TimeoutError):
                e.apply('synthetic', 'p', terminate=True, adapter=a)
            a.restart_error = False
            e.apply('synthetic', 'p', terminate=True, adapter=a)
            self.assertEqual(a.restarts, 1)
            e.close()

    def test_lost_restart_reply_reconciled_and_drift_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            e = module.Executor(Path(d) / 'intent.db'); a = Adapter(); a.lost_reply = True
            with self.assertRaises(TimeoutError):
                e.apply('synthetic', 'p', terminate=True, adapter=a)
            e.apply('synthetic', 'p', terminate=True, adapter=a)
            self.assertEqual(a.restarts, 1)
            a.disabled.clear()
            with self.assertRaisesRegex(RuntimeError, 'DRIFT'):
                e.apply('synthetic', 'p', terminate=True, adapter=a)
            e.close()

    def test_stale_denial_escalates_without_reopening(self):
        with tempfile.TemporaryDirectory() as d:
            e = module.Executor(Path(d) / 'intent.db'); a = Adapter()
            e.apply('synthetic', 'p', terminate=False, adapter=a)
            self.assertEqual(a.restarts, 0)
            e.apply('synthetic', 'p', terminate=True, adapter=a)
            self.assertEqual(a.restarts, 1)
            e.apply('synthetic', 'p', terminate=False, adapter=a)
            self.assertEqual(a.restarts, 1)
            e.close()
