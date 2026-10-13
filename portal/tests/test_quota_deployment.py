import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import socket
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from app.quota_deployment import _DeploymentUnavailable, _inspect_deployment, _parse_manifest


def configuration(root):
    return SimpleNamespace(quota_clients=SimpleNamespace(enabled=False,
        accounts=frozenset({'alice'}), ledger_path=root / 'data' / 'quota.db',
        command_socket=root / 'ipc' / 'command.sock', broker_socket=root / 'ipc' / 'broker.sock'),
        users={'alice': SimpleNamespace(client_email='alice-test', inbound_remark='main')},
        inbound_remark='main')


def manifest(root):
    return dict(schema_version=2, mode='preflight', runtime_accepted=False,
        worker_uid=1300, portal_uid=1301, shared_gid=1302,
        accounts={'alice': {'email': 'alice-test', 'inbound_remark': 'main'}},
        ledger_path=str(root / 'data' / 'quota.db'), gate_path=str(root / 'ipc' / 'worker.lock'),
        ownership_path=str(root / 'ipc' / 'worker-owner.lock'), ownership_identity=[1, 3],
        gate_identity=[1, 2], command_socket=str(root / 'ipc' / 'command.sock'),
        broker_socket=str(root / 'ipc' / 'broker.sock'), code_path=str(root / 'worker.py'),
        code_sha256=hashlib.sha256(b'# synthetic worker\n').hexdigest())


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.root = PurePosixPath('/family-quota-preflight')
        self.config = configuration(self.root)
        self.value = manifest(self.root)

    def parse(self):
        return _parse_manifest(json.dumps(self.value).encode(), self.config)

    def test_disabled_preflight_only(self):
        self.assertIs(self.parse()['runtime_accepted'], False)
        for field, value in (('runtime_accepted', True), ('schema_version', True),
                             ('worker_uid', 0), ('worker_uid', 1301), ('mode', 'active')):
            original = self.value[field]
            self.value[field] = value
            with self.assertRaises(_DeploymentUnavailable):
                self.parse()
            self.value[field] = original

    def test_unknown_and_duplicate_fields_rejected(self):
        self.value['unexpected'] = True
        with self.assertRaises(_DeploymentUnavailable):
            self.parse()
        with self.assertRaises(_DeploymentUnavailable):
            _parse_manifest(b'{"schema_version":1,"schema_version":1}', self.config)

    def test_scope_or_path_change_rejected(self):
        self.value['accounts']['alice']['email'] = 'other-test'
        with self.assertRaises(_DeploymentUnavailable):
            self.parse()
        self.value = manifest(self.root)
        for path in ('relative', '/family-quota-preflight/../other',
                     '/family-quota-preflight//gate', '/family-quota-preflight/gate\n'):
            self.value['gate_path'] = path
            with self.assertRaises(_DeploymentUnavailable):
                self.parse()


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'geteuid') and os.geteuid() == 0,
                     'disposable Linux root fixture required')
class DeploymentLinuxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='quota-preflight-test-', dir='/run')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root.chmod(0o755)
        (self.root / 'ipc').mkdir(mode=0o755)
        data = self.root / 'data'
        data.mkdir(mode=0o750)
        os.chown(data, 1300, 1302)
        self.config = configuration(self.root)
        self.value = manifest(self.root)
        (self.root / 'worker.py').write_bytes(b'# synthetic worker\n')
        (self.root / 'worker.py').chmod(0o444)
        ledger = self.config.quota_clients.ledger_path
        ledger.write_bytes(b'synthetic ledger fixture')
        os.chown(ledger, 1300, 1302)
        ledger.chmod(0o640)
        gate = self.root / 'ipc' / 'worker.lock'
        gate.write_bytes(b'0')
        os.chown(gate, 0, 1302)
        gate.chmod(0o660)
        self.value['gate_identity'] = [gate.stat().st_dev, gate.stat().st_ino]
        ownership = self.root / 'ipc' / 'worker-owner.lock'
        ownership.write_bytes(b'0')
        os.chown(ownership, 0, 1302)
        ownership.chmod(0o640)
        self.value['ownership_identity'] = [ownership.stat().st_dev, ownership.stat().st_ino]
        self.sockets = []
        for key in ('command_socket', 'broker_socket'):
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(self.value[key])
            self.sockets.append(listener)
            self.addCleanup(listener.close)
            os.chown(self.value[key], 0, 1302)
            os.chmod(self.value[key], 0o660)
        self.path = self.root / 'authority.json'
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.value), encoding='utf-8')
        os.chown(self.path, 0, 1302)
        self.path.chmod(0o640)

    def rejected(self):
        with self.assertRaises(_DeploymentUnavailable) as error:
            _inspect_deployment(self.config, self.path)
        self.assertEqual(str(error.exception), 'DEPLOYMENT_PREFLIGHT_UNAVAILABLE')

    def test_success_remains_unaccepted_and_does_not_modify_files(self):
        before = {path: (path.lstat().st_ino, path.lstat().st_mtime_ns)
                  for path in self.root.rglob('*')}
        report = _inspect_deployment(self.config, self.path)
        self.assertFalse(report.runtime_accepted)
        self.assertEqual(len(report.identities), 5)
        self.assertEqual(before, {path: (path.lstat().st_ino, path.lstat().st_mtime_ns)
                                 for path in self.root.rglob('*')})

    def test_manifest_worker_owned_or_group_writable_rejected(self):
        os.chown(self.path, 1300, 1302)
        self.rejected()
        os.chown(self.path, 0, 1302)
        self.path.chmod(0o660)
        self.rejected()

    def test_symlink_manifest_and_hardlink_rejected(self):
        other = self.root / 'other.json'
        self.path.rename(other)
        self.path.symlink_to(other)
        self.rejected()
        self.path.unlink()
        os.link(other, self.path)
        self.rejected()

    def test_parent_writable_or_symlink_rejected(self):
        ipc = self.root / 'ipc'
        ipc.chmod(0o775)
        self.rejected()
        ipc.chmod(0o755)
        ipc.rename(self.root / 'real-ipc')
        ipc.symlink_to(self.root / 'real-ipc', target_is_directory=True)
        self.rejected()

    def test_gate_replacement_and_empty_file_rejected(self):
        gate = Path(self.value['gate_path'])
        gate.rename(gate.with_name('old.lock'))
        gate.write_bytes(b'0')
        os.chown(gate, 0, 1302)
        gate.chmod(0o660)
        self.rejected()
        self.value['gate_identity'] = [gate.stat().st_dev, gate.stat().st_ino]
        self.save()
        gate.write_bytes(b'')
        self.rejected()

    def test_portal_writable_ledger_or_directory_rejected(self):
        ledger = self.config.quota_clients.ledger_path
        ledger.chmod(0o660)
        self.rejected()
        ledger.chmod(0o640)
        ledger.parent.chmod(0o770)
        self.rejected()

    def test_missing_ledger_does_not_create_it(self):
        ledger = self.config.quota_clients.ledger_path
        ledger.unlink()
        self.rejected()
        self.assertFalse(ledger.exists())

    def test_socket_owner_type_and_permissions_rejected(self):
        path = Path(self.value['broker_socket'])
        os.chown(path, 1300, 1302)
        self.rejected()
        os.chown(path, 0, 1302)
        path.chmod(0o666)
        self.rejected()
        path.unlink()
        path.write_bytes(b'not a socket')
        path.chmod(0o660)
        self.rejected()

    def test_code_digest_or_writable_code_rejected(self):
        code = self.root / 'worker.py'
        code.write_bytes(b'changed synthetic worker')
        self.rejected()
        code.write_bytes(b'# synthetic worker\n')
        code.chmod(0o664)
        self.rejected()

    def test_insecure_wal_and_shm_rejected(self):
        ledger = self.config.quota_clients.ledger_path
        for suffix in ('-wal', '-shm'):
            sidecar = Path(str(ledger) + suffix)
            sidecar.write_bytes(b'synthetic sidecar')
            os.chown(sidecar, 1300, 1302)
            sidecar.chmod(0o660)
            self.rejected()
            sidecar.chmod(0o640)
        self.assertFalse(_inspect_deployment(self.config, self.path).runtime_accepted)

    def test_extended_acl_rejected_even_when_mode_bits_match(self):
        ledger = self.config.quota_clients.ledger_path
        entries = ((1, 6, 0xffffffff), (2, 4, 1301), (4, 4, 0xffffffff),
                   (16, 4, 0xffffffff), (32, 0, 0xffffffff))
        acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
        os.setxattr(ledger, 'system.posix_acl_access', acl)
        self.assertEqual(ledger.stat().st_mode & 0o777, 0o640)
        self.rejected()

    def test_real_distinct_uids_read_write_boundary_and_protected_gate(self):
        script = '''
import os, pathlib, sys
root = pathlib.Path(sys.argv[1]); uid = int(sys.argv[2])
os.setgroups([1302]); os.setgid(1302); os.setuid(uid)
ledger = root/'data/quota.db'; ledger.read_bytes()
with (root/'ipc/worker.lock').open('r+b'): pass
for path in (root/'ipc/worker.lock', root/'ipc/command.sock'):
    try: path.unlink()
    except PermissionError: pass
    else: raise AssertionError('unprotected IPC entry')
if uid == 1301:
    try: ledger.open('r+b')
    except PermissionError: pass
    else: raise AssertionError('portal wrote ledger')
else:
    with ledger.open('r+b'): pass
    (ledger.parent/'worker-sidecar').write_bytes(b'worker owned')
'''
        for uid in (1300, 1301):
            result = subprocess.run([sys.executable, '-B', '-c', script, str(self.root), str(uid)],
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr.decode())


if __name__ == '__main__':
    unittest.main()
