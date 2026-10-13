import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_quota_deployment as deployment_fixtures
from app.quota_composition import _run_systemd_worker


class SessionActivationTests(unittest.TestCase):
    def test_session_passes_root_owner_and_declared_group_to_fd3_validation(self):
        composition = SimpleNamespace(endpoint=object())
        deployment = SimpleNamespace(report=SimpleNamespace(shared_gid=1302))
        server = SimpleNamespace(listener=Mock())
        runtime = Mock(_started=True)
        with patch('app.quota_composition.SocketServer.from_systemd', return_value=server) as activation, \
                patch('app.quota_composition._WorkerRuntime', return_value=runtime) as factory:
            _run_systemd_worker(composition, Path('/run/test-command.sock'), deployment=deployment)
        activation.assert_called_once_with(Path('/run/test-command.sock'), composition.endpoint,
                                           owner_uid=0, group_gid=1302)
        factory.assert_called_once_with(composition, server, deployment=deployment)


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'geteuid') and os.geteuid() == 0,
                     'disposable Linux root fixture required')
class RootManagedActivationTests(unittest.TestCase):
    def test_actual_nonroot_fd3_accepts_only_explicit_matching_root_owner_group(self):
        fixture = deployment_fixtures.DeploymentLinuxTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        listener = fixture.sockets[0]
        listener.listen(8)
        code = '''
import os,pathlib,sys
from app.quota_transport import SocketServer,TransportError
fd=int(sys.argv[2]);os.dup2(fd,3)
os.setgroups([1302]);os.setgid(1302);os.setuid(1300)
os.environ['LISTEN_PID']=str(os.getpid());os.environ['LISTEN_FDS']='1'
path=pathlib.Path(sys.argv[1])
for options in ({},{'owner_uid':0,'group_gid':0},{'owner_uid':True,'group_gid':1302}):
    try: SocketServer.from_systemd(path,object(),**options)
    except TransportError as error: assert error.code=='LISTENER_UNAVAILABLE'
    else: raise AssertionError('untrusted owner/group accepted')
server=SocketServer.from_systemd(path,object(),owner_uid=0,group_gid=1302)
server.listener.close()
os.fstat(3)  # Original manager descriptor is still open.
print('verified')
'''
        result = subprocess.run([sys.executable, '-B', '-c', code,
            str(fixture.config.quota_clients.command_socket), str(listener.fileno())],
            pass_fds=(listener.fileno(),), capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'verified')


if __name__ == '__main__':
    unittest.main()
