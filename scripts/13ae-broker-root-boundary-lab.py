"""Disposable local Linux root/UID/FD3/WAL acceptance; never installs services."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace


WORKER, PORTAL, GROUP, OUTSIDER = 1000, 1001, 1000, 65534
WRITER = r'''
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA journal_mode=WAL')
connection.execute('PRAGMA wal_autocheckpoint=0')
connection.executescript("""
CREATE TABLE accounts(account TEXT PRIMARY KEY,period TEXT,generation TEXT,
 revision INTEGER,valid_at INTEGER,attempt_at INTEGER);
CREATE TABLE periods(account TEXT,period TEXT,legacy INTEGER,delta INTEGER,limit_bytes INTEGER);
CREATE TABLE blocks(account TEXT,reason TEXT);
CREATE TABLE intents(account TEXT,state TEXT);
INSERT INTO accounts VALUES('fixture','p','g',1,1000,1000);
INSERT INTO periods VALUES('fixture','p',0,0,100);
""")
connection.commit()
print('READY', flush=True)
for command in sys.stdin:
 if command.strip() == 'advance':
  connection.execute('UPDATE accounts SET revision=2,valid_at=2000,attempt_at=2000')
  connection.commit()
  print('DONE', flush=True)
 else:
  break
connection.close()
'''
CLIENT = r'''
import json, socket, struct, sys
try:
 with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
  client.settimeout(3)
  client.connect(sys.argv[1])
  peer = struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]
  raw = sys.argv[2].encode()
  client.sendall(struct.pack('!I',len(raw))+raw)
  def exact(count):
   result = b''
   while len(result) < count:
    part = client.recv(count-len(result))
    if not part: raise EOFError()
    result += part
   return result
  response = json.loads(exact(struct.unpack('!I',exact(4))[0]))
  print(json.dumps(dict(status=response['status'],code=response.get('error',{}).get('code'),
                       root_peer=peer == 0)))
except PermissionError:
 print(json.dumps(dict(permission_denied=True)))
'''


def child(code, *args, uid=0, gid=0, pass_fds=()):
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code, *map(str, args)],
                            user=uid, group=gid, extra_groups=[], pass_fds=pass_fds,
                            capture_output=True, timeout=8)
    if result.returncode or len(result.stdout) > 16384:
        raise RuntimeError('CHILD_FAILED')
    return json.loads(result.stdout)


def run(report):
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('LOCAL_LINUX_ROOT_REQUIRED')
    if report.exists():
        raise SystemExit('NEW_REPORT_PATH_REQUIRED')
    root = Path(__file__).resolve().parents[1]
    source = root / 'scripts/family-quota-broker'
    result = dict(schema_version=1, scope='disposable_local_root_kernel_boundary',
                  runtime_accepted=False, status='failed', checks={},
                  broker_source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                  lab_source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  unit_source_sha256={name: hashlib.sha256((root / 'scripts/systemd' / name).read_bytes()).hexdigest()
                      for name in ('family-quota-broker.service', 'family-quota-broker.socket')})
    writer, listener, service_thread, stop, guard = None, None, None, threading.Event(), None
    sandbox = None
    try:
        # Protected ancestors required by production validators; not /tmp or /mnt/c.
        with tempfile.TemporaryDirectory(prefix='family-quota-acceptance-', dir='/var/lib') as name:
            sandbox = Path(name)
            sandbox.chmod(0o755)
            code_path = sandbox / 'broker-code'
            shutil.copyfile(source, code_path)
            code_path.chmod(0o644)
            module = runpy.run_path(str(code_path))
            checks = result['checks']
            config_dir, state, ledger_dir = (sandbox / n for n in ('config', 'state', 'ledger'))
            for directory in (config_dir, state, ledger_dir):
                directory.mkdir(mode=0o700)
            os.chown(ledger_dir, WORKER, GROUP)
            config = config_dir / 'fixture.json'
            config.write_text('{"schema_version":1}', encoding='utf-8')
            config.chmod(0o600)
            checks['secure_root_config_real_ownership'] = module['secure_root_json'](config) == {'schema_version': 1}

            def rejected(path):
                try:
                    module['secure_root_json'](path)
                except module['Unavailable']:
                    return True
                return False

            config.chmod(0o640)
            checks['config_group_readable_rejected'] = rejected(config)
            config.chmod(0o600)
            alias = config_dir / 'alias'
            alias.symlink_to(config)
            checks['config_symlink_rejected'] = rejected(alias)
            alias.unlink()
            os.link(config, alias)
            checks['config_hardlink_rejected'] = rejected(config)
            alias.unlink()
            os.chown(config, WORKER, GROUP)
            checks['nonroot_config_owner_rejected'] = rejected(config)
            os.chown(config, 0, 0)
            config_dir.chmod(0o770)
            checks['writable_config_ancestor_rejected'] = rejected(config)
            config_dir.chmod(0o700)

            journal = state / 'broker.db'
            guard = module['acquire_journal'](journal)
            lock_probe = """import json,runpy,sys
m=runpy.run_path(sys.argv[1])
try:
 g=m['acquire_journal'](sys.argv[2]);g.close();print(json.dumps({'acquired':True}))
except m['Unavailable']:
 print(json.dumps({'acquired':False}))
"""
            checks['second_root_process_lock_rejected'] = not child(lock_probe, code_path, journal)['acquired']
            guard.close()
            guard = None
            checks['ownership_released_after_close'] = child(lock_probe, code_path, journal)['acquired']
            journal_alias = state / 'alias.db'
            os.link(journal, journal_alias)
            checks['journal_hardlink_rejected'] = not child(lock_probe, code_path, journal)['acquired']
            journal_alias.unlink()
            guard = module['acquire_journal'](journal)

            ledger = ledger_dir / 'quota.db'
            writer = subprocess.Popen([sys.executable, '-I', '-B', '-c', WRITER, str(ledger)],
                                      user=WORKER, group=GROUP, extra_groups=[], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            # Readiness wait is bounded; never wait on an untrusted pipe indefinitely.
            import select
            if not select.select([writer.stdout], [], [], 5)[0] or writer.stdout.readline().strip() != 'READY':
                raise RuntimeError('WRITER_NOT_READY')
            source_reader = module['LedgerSource'](ledger, {'fixture'})
            checks['root_reads_worker_wal'] = source_reader.current('fixture')['revision'] == 1 and Path(str(ledger)+'-wal').exists()
            with closing(source_reader.connect()) as connection:
                try:
                    connection.execute("UPDATE accounts SET revision=99")
                except sqlite3.OperationalError as exc:
                    checks['ledger_connection_read_only'] = exc.sqlite_errorcode == sqlite3.SQLITE_READONLY
                else:
                    checks['ledger_connection_read_only'] = False
            writer.stdin.write('advance\n')
            writer.stdin.flush()
            if not select.select([writer.stdout], [], [], 5)[0] or writer.stdout.readline().strip() != 'DONE':
                raise RuntimeError('WRITER_NOT_READY')
            checks['root_sees_committed_wal_update'] = source_reader.current('fixture')['revision'] == 2

            runtime = SimpleNamespace(generation=lambda **kw: 'g',
                                      disable_new=lambda *a, **kw: dict(primary='absent', reserve='absent'))
            broker = module['Broker'](journal_path=journal, source=source_reader, runtime=runtime,
                accounts={'fixture': ('primary', 'reserve')}, clock=lambda: 2000)
            socket_path = sandbox / 'broker.sock'
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(socket_path))
            listener.listen(8)
            os.chown(socket_path, 0, GROUP)
            socket_path.chmod(0o660)
            module['validate_listener'](listener, path=socket_path, group_id=GROUP)
            activation = """import json,os,runpy,sys
m=runpy.run_path(sys.argv[1]);os.dup2(int(sys.argv[2]),3)
os.environ['LISTEN_PID']=str(os.getpid());os.environ['LISTEN_FDS']=sys.argv[4]
try:
 s=m['activated_listener'](path=sys.argv[3],group_id=1000)
 print(json.dumps({'accepted':True,'noninheritable':not s.get_inheritable()}));s.close()
except m['Unavailable']:
 print(json.dumps({'accepted':False}))
"""
            fd = listener.fileno()
            response = child(activation, code_path, fd, socket_path, 1, pass_fds=(fd,))
            checks['real_root_fd3_activation'] = response.get('accepted') and response.get('noninheritable')
            checks['multiple_activation_fds_rejected'] = not child(activation, code_path, fd, socket_path, 2, pass_fds=(fd,))['accepted']
            checks['nonroot_activation_rejected'] = not child(activation, code_path, fd, socket_path, 1, uid=WORKER, gid=GROUP, pass_fds=(fd,))['accepted']
            socket_path.chmod(0o666)
            checks['world_writable_socket_rejected'] = not child(activation, code_path, fd, socket_path, 1, pass_fds=(fd,))['accepted']
            socket_path.chmod(0o660)
            endpoint = module['Endpoint'](broker, worker_uid=WORKER, portal_uid=PORTAL)
            service_errors, observed_uids = [], []

            def serve():
                listener.settimeout(0.1)
                transport = module['UnixTransport'](endpoint)
                while not stop.is_set():
                    try:
                        connection, _ = listener.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    try:
                        observed_uids.append(module['peer_uid'](connection))
                        transport.serve_connection(connection)
                    except Exception:
                        service_errors.append('TRANSPORT_FAILED')

            service_thread = threading.Thread(target=serve)
            service_thread.start()
            def request(uid, operation, gid=GROUP):
                payload = dict(schema_version=1, operation=operation)
                if operation == 'snapshot':
                    payload['account'] = 'fixture'
                return child(CLIENT, socket_path, json.dumps(payload), uid=uid, gid=gid)

            response = request(WORKER, 'generation')
            checks['worker_kernel_peer_and_operation'] = response.get('status') == 'ok' and response.get('root_peer')
            checks['portal_snapshot_allowed'] = request(PORTAL, 'snapshot').get('status') == 'ok'
            checks['portal_worker_operations_rejected'] = all(
                request(PORTAL, operation).get('code') == 'OPERATION_FORBIDDEN'
                for operation in ('generation', 'reserve_action', 'get_action',
                                  'publish_observation', 'reconcile_fence'))
            checks['outsider_without_group_cannot_connect'] = request(OUTSIDER, 'snapshot', gid=OUTSIDER).get('permission_denied') is True
            checks['outsider_with_group_rejected_by_peer_uid'] = request(OUTSIDER, 'snapshot').get('code') == 'PEER_FORBIDDEN'
            checks['distinct_kernel_client_uids'] = set(observed_uids) == {WORKER, PORTAL, OUTSIDER}
            access = """import json,os,sys
def denied(fn):
 try:fn()
 except PermissionError:return True
 return False
print(json.dumps({'config':denied(lambda:open(sys.argv[1],'rb')),
 'journal':denied(lambda:open(sys.argv[2],'rb')),
 'rename_socket':denied(lambda:os.rename(sys.argv[3],sys.argv[3]+'.moved')),
 'write_code':denied(lambda:open(sys.argv[4],'ab'))}))
"""
            for uid, label in ((WORKER, 'worker'), (PORTAL, 'portal')):
                checks[label+'_cannot_access_config_journal_or_replace_code_socket'] = all(
                    child(access, config, journal, socket_path, code_path, uid=uid, gid=GROUP).values())
            stop.set()
            service_thread.join(2)
            checks['transport_clean_shutdown'] = not service_thread.is_alive() and not service_errors
            listener.close()
            listener = None
            guard.close()
            guard = None
            writer.stdin.write('stop\n')
            writer.stdin.flush()
            writer.communicate(timeout=3)
            checks['worker_writer_reaped'] = writer.returncode == 0
            writer = None
            # Only parse temporary unit copies. No daemon reload/start/install.
            units = sandbox / 'units'
            units.mkdir()
            for unit in ('family-quota-broker.service', 'family-quota-broker.socket'):
                shutil.copyfile(root / 'scripts/systemd' / unit, units / unit)
            (units / 'x-ui.service').write_text('[Service]\nExecStart=/usr/bin/true\n')
            verify = subprocess.run(['/usr/bin/systemd-analyze', 'verify',
                str(units / 'family-quota-broker.service'), str(units / 'family-quota-broker.socket')],
                capture_output=True, timeout=10)
            checks['systemd_unit_static_verify'] = verify.returncode == 0
            result['systemd_verify_exit_code'] = verify.returncode
            result['systemd_verify_output_empty'] = not verify.stdout and not verify.stderr
        result['checks']['temporary_root_tree_removed'] = sandbox is not None and not sandbox.exists()
        result['status'] = 'local_boundary_checks_passed' if all(result['checks'].values()) else 'failed'
    except Exception as exc:
        result['issue_type'] = type(exc).__name__
    finally:
        stop.set()
        if service_thread is not None:
            service_thread.join(2)
        if listener is not None:
            listener.close()
        if guard is not None:
            guard.close()
        if writer is not None:
            writer.kill()
            writer.communicate(timeout=3)
        with report.open('x', encoding='utf-8') as output:
            json.dump(result, output, indent=2, sort_keys=True)
            output.write('\n')
    print(json.dumps(result, sort_keys=True))
    return 0 if result['status'] == 'local_boundary_checks_passed' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', type=Path, required=True)
    raise SystemExit(run(parser.parse_args().report))
