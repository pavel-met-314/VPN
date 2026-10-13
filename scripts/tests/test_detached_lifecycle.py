import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

if os.name!='posix':raise unittest.SkipTest('Detached lifecycle runs in Linux/WSL')
spec=importlib.util.spec_from_file_location('detached',Path(__file__).resolve().parents[1]/'13m-detached.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


class DetachedTests(unittest.TestCase):
    def test_parent_terminal_loss_and_killed_controller(self):
        for kill_worker in (False,True):
            with self.subTest(kill_worker=kill_worker),tempfile.TemporaryDirectory() as d:
                folder=Path(d);folder.chmod(0o700)
                worker=folder/'worker.py'
                worker.write_text("import time,pathlib,sys\ntime.sleep(1)\nf=pathlib.Path(sys.argv[1]);(f/'worker-done').touch()\n")
                watchdog=folder/'watch.py'
                watchdog.write_text("import time,pathlib,sys\nf=pathlib.Path(sys.argv[1]);time.sleep(2);(f/'cleanup-verified').touch()\n")
                parent=folder/'parent.py'
                parent.write_text("import importlib.util,time,sys,pathlib\ns=importlib.util.spec_from_file_location('d',sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\nf=pathlib.Path(sys.argv[2]);m.launch(f,[sys.executable,str(f/'worker.py'),str(f)],[sys.executable,str(f/'watch.py'),str(f)],seconds=2)\ntime.sleep(30)\n")
                p=subprocess.Popen([sys.executable,str(parent),str(Path(m.__file__)),d],
                                   stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                   start_new_session=True)
                deadline=time.monotonic()+5
                while not (folder/'launch.json').exists() and time.monotonic()<deadline:time.sleep(.05)
                self.assertTrue((folder/'launch.json').exists())
                info=json.loads((folder/'launch.json').read_text())
                # Equivalent to hangup of the SSH terminal/process session.
                os.killpg(p.pid,signal.SIGHUP);p.wait(timeout=3)
                if kill_worker:os.kill(info['controller_pid'],signal.SIGKILL)
                deadline=time.monotonic()+5
                while not (folder/'cleanup-verified').exists() and time.monotonic()<deadline:time.sleep(.05)
                self.assertTrue((folder/'cleanup-verified').exists())
                self.assertEqual((folder/'worker-done').exists(),not kill_worker)
                with self.assertRaises(ValueError):
                    m.launch(folder,[sys.executable,str(worker),d],[sys.executable,str(watchdog),d],seconds=2)

    def test_private_directory_and_deadline_required(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);folder.chmod(0o755)
            with self.assertRaises(ValueError):m.launch(folder,['false'],['false'],seconds=1)
            folder.chmod(0o700)
            with self.assertRaises(ValueError):m.launch(folder,['false'],['false'],seconds=241)
