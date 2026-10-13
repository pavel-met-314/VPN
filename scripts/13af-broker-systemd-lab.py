"""Local transient systemd sandbox probe; never targets production units or paths."""
import argparse
import configparser
import errno
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid


WRITER = r'''
import json, sqlite3, subprocess, sys
seed = json.loads(sys.argv[2])
child = subprocess.Popen(['/usr/bin/sleep','60'])
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA journal_mode=WAL')
connection.execute('PRAGMA wal_autocheckpoint=0')
connection.executescript(''' + '"""' + '''
CREATE TABLE clients(id INTEGER,email TEXT,uuid TEXT,enable INTEGER,expiry_time INTEGER,total_gb INTEGER);
CREATE TABLE client_inbounds(client_id INTEGER,inbound_id INTEGER);
CREATE TABLE client_traffics(email TEXT,expiry_time INTEGER,enable INTEGER,total INTEGER,up INTEGER,down INTEGER);
CREATE TABLE inbounds(id INTEGER,remark TEXT,enable INTEGER,settings TEXT,port INTEGER,listen TEXT,
 protocol TEXT,stream_settings TEXT,tag TEXT,sniffing TEXT,node_id INTEGER);
INSERT INTO client_inbounds VALUES(1,1),(1,2);
''' + '"""' + ''')
connection.execute('INSERT INTO clients VALUES(1,?,?,0,2000,100)',(seed['email'],seed['uuid']))
connection.execute('INSERT INTO client_traffics VALUES(?,2000,0,100,10,20)',(seed['email'],))
settings = json.dumps({'clients':[dict(email=seed['email'],id=seed['uuid'],enable=False,expiryTime=2000)]})
for i, tag in enumerate(('one','two'),1):
 connection.execute("INSERT INTO inbounds VALUES(?,?,1,?,443,'','vless','{}',?,'{}',0)",(i,tag,settings,tag))
connection.commit()
print('READY',flush=True)
try:sys.stdin.readline()
finally:
 connection.close();child.terminate();child.wait(timeout=2)
'''


def command(argv, timeout=10):
    return subprocess.run(argv, capture_output=True, timeout=timeout)


def probe(config_path):
    module = runpy.run_path(str(config_path.parent / 'broker-code'))
    config = module['secure_root_json'](config_path)
    checks = {}
    result = dict(checks=checks)
    listener = connection = None
    try:
        listener = module['activated_listener'](path=config['socket'], group_id=1000)
        checks['manager_fd3_activation'] = listener.fileno() == 3 and os.environ.get('LISTEN_PID') == str(os.getpid())
        fields = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
        mask = (1 << 2) | (1 << 19)
        checks['exact_effective_capabilities'] = int(fields['CapEff'], 16) == mask
        checks['exact_bounding_capabilities'] = int(fields['CapBnd'], 16) == mask
        checks['no_new_privileges'] = fields['NoNewPrivs'].strip() == '1'
        reader = module['LinuxProcessIdentity'](binary=Path('/usr/bin/sleep'))
        generation = reader.discover(config['writer_pid'])
        checks['cross_uid_proc_identity'] = reader.old_gone(generation) is False
        native = module['NativeSnapshotReader'](accounts=config['accounts'], db_path=Path(config['native_db']))
        snapshot = native('fixture', deadline=time.monotonic() + 4)
        checks['native_wal_snapshot_under_sandbox'] = snapshot['policy']['enable'] is False and len(snapshot['roles']) == 2
        checks['native_live_wal_exists'] = Path(config['native_db'] + '-wal').exists()
        try:
            with sqlite3.connect(Path(config['native_db']).as_uri() + '?mode=ro', uri=True) as db:
                db.execute('UPDATE clients SET enable=1')
        except sqlite3.OperationalError as exc:
            checks['native_connection_read_only'] = exc.sqlite_errorcode == sqlite3.SQLITE_READONLY
        else:
            checks['native_connection_read_only'] = False
        for key, path in [('protected_system_write_denied', config['outside_write']),
                          ('protected_home_read_denied', config['home_file'])]:
            try:
                if key == 'protected_system_write_denied':
                    Path(path).write_bytes(b'fixture')
                else:
                    Path(path).read_bytes()
            except OSError as exc:
                checks[key] = exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM, errno.ENOENT)
            else:
                checks[key] = False
        state = Path(config['state'])
        metadata = state.stat()
        checks['manager_state_directory_0700_root'] = metadata.st_uid == 0 and metadata.st_mode & 0o777 == 0o700
        (state / 'write-probe').write_bytes(b'fixture')
        checks['state_directory_writable'] = (state / 'write-probe').read_bytes() == b'fixture'
        identity = module['bounded_command'](['/usr/bin/systemctl', 'show', config['unit'] + '.service',
                         '--property=MainPID', '--value'], deadline=time.monotonic() + 4, limit=128)
        checks['dbus_systemctl_show_own_unit'] = identity.strip() == str(os.getpid()).encode()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(('127.0.0.1', config['tcp_port']))
            checks['loopback_tcp_allowed'] = client.recv(8) == b'fixture'
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            error = client.connect_ex((config['local_address'], config['tcp_port']))
            result['nonloopback_connect_errno'] = error
            checks['nonloopback_local_tcp_denied'] = error in (errno.EPERM, errno.EACCES)
        listener.settimeout(5)
        connection, _ = listener.accept()
        connection.settimeout(5)
        checks['root_diagnostic_peer'] = module['peer_uid'](connection) == 0
    except Exception as exc:
        result['issue_type'] = type(exc).__name__
        if isinstance(exc, KeyError) and exc.args[0] in ('Service', 'family', 'local', 'addr_info'):
            result['issue_key'] = exc.args[0]
    finally:
        Path(config['state'], 'probe.json').write_text(json.dumps(result), encoding='utf-8')
        if connection is not None:
            connection.sendall(b'OK')
            connection.recv(4)
            connection.close()
        if listener is not None:
            listener.close()
    return 0 if checks and all(checks.values()) and 'issue_type' not in result else 1


def run(report):
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('LOCAL_LINUX_ROOT_REQUIRED')
    if report.exists():
        raise SystemExit('NEW_REPORT_PATH_REQUIRED')
    root = Path(__file__).resolve().parents[1]
    service_file = root / 'scripts/systemd/family-quota-broker.service'
    unit = 'family-quota-lab-' + uuid.uuid4().hex
    state = Path('/var/lib') / unit
    home = Path('/home') / unit
    result = dict(schema_version=1, scope='local_transient_systemd_sandbox_synthetic_native',
                  status='failed', runtime_accepted=False, checks={},
                  source_sha256={name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                    for name in ('scripts/13af-broker-systemd-lab.py', 'scripts/family-quota-broker',
                                 'scripts/systemd/family-quota-broker.service')})
    writer = tcp = thread = client = None
    stopped = threading.Event()
    started = False
    try:
        if state.exists() or home.exists():
            raise RuntimeError('FIXTURE_COLLISION')
        with tempfile.TemporaryDirectory(prefix='family-quota-sandbox-', dir='/var/lib') as name:
            sandbox = Path(name)
            sandbox.chmod(0o755)
            for source, destination in ((root / 'scripts/family-quota-broker', 'broker-code'),
                                         (Path(__file__), 'probe.py')):
                shutil.copyfile(source, sandbox / destination)
                (sandbox / destination).chmod(0o644)
            ledger = sandbox / 'native'
            ledger.mkdir(mode=0o700)
            os.chown(ledger, 1000, 1000)
            seed = dict(email='fixture@example.invalid', uuid=str(uuid.uuid4()))
            writer = subprocess.Popen([sys.executable, '-I', '-B', '-c', WRITER,
                        str(ledger / 'xui.db'), json.dumps(seed)], user=1000, group=1000,
                        extra_groups=[], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True)
            if not select.select([writer.stdout], [], [], 5)[0] or writer.stdout.readline().strip() != 'READY':
                raise RuntimeError('WRITER_NOT_READY')
            addresses = json.loads(command(['/usr/sbin/ip', '-j', '-4', 'addr', 'show', 'scope', 'global']).stdout)
            local_address = next(a['local'] for item in addresses for a in item.get('addr_info', [])
                                 if 'local' in a and isinstance(ipaddress.ip_address(a['local']), ipaddress.IPv4Address)
                                 and not ipaddress.ip_address(a['local']).is_loopback)
            tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            tcp.bind(('0.0.0.0', 0))
            tcp.listen(4)
            tcp.settimeout(0.1)
            nonloopback_accepts = []
            def echo():
                while not stopped.is_set():
                    try:
                        connection, peer = tcp.accept()
                    except socket.timeout:
                        continue
                    with connection:
                        if peer[0] == local_address:
                            nonloopback_accepts.append(True)
                        connection.sendall(b'fixture')
            thread = threading.Thread(target=echo)
            thread.start()
            def control_connect():
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as control:
                    control.settimeout(2)
                    control.connect((local_address, tcp.getsockname()[1]))
                    return control.recv(8) == b'fixture'
            baseline = control_connect()
            home.mkdir(mode=0o755)
            (home / 'fixture').write_bytes(b'fixture')
            socket_path = sandbox / 'broker.sock'
            accounts = {'fixture': {role: dict(inbound_id=i, remark=tag, tag=tag, **seed)
                                   for i, (role, tag) in enumerate((('primary', 'one'), ('reserve', 'two')), 1)}}
            config = dict(socket=str(socket_path), writer_pid=writer.pid, accounts=accounts,
                          native_db=str(ledger / 'xui.db'), outside_write=str(sandbox / 'outside'),
                          home_file=str(home / 'fixture'), state=str(state), unit=unit,
                          local_address=local_address, tcp_port=tcp.getsockname()[1])
            config_path = sandbox / 'probe.json'
            config_path.write_text(json.dumps(config), encoding='utf-8')
            config_path.chmod(0o600)
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            parser.optionxform = str
            parser.read(service_file, encoding='utf-8-sig')
            overrides = {'ExecStart', 'Restart', 'RestartSec', 'StateDirectory', 'ReadWritePaths'}
            argv = ['/usr/bin/systemd-run', '--quiet', '--no-ask-password', '--unit=' + unit,
                    '--socket-property=ListenStream=' + str(socket_path),
                    '--socket-property=SocketUser=root', '--socket-property=SocketGroup=1000',
                    '--socket-property=SocketMode=0660', '--socket-property=RemoveOnStop=yes']
            for key, value in parser['Service'].items():
                if key not in overrides:
                    argv.append('--property=' + key + '=' + value)
            argv += ['--property=Restart=no', '--property=RuntimeMaxSec=30',
                     '--property=StateDirectory=' + unit, '--property=ReadWritePaths=' + str(state),
                     '/usr/bin/python3', '-I', '-B', str(sandbox / 'probe.py'), '--probe', str(config_path)]
            started = True
            launch = command(argv)
            result['launch_exit_code'] = launch.returncode
            if launch.returncode:
                raise RuntimeError('TRANSIENT_LAUNCH_FAILED')
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(8)
            client.connect(str(socket_path))
            try:
                ready = client.recv(2) == b'OK'
            except socket.timeout:
                ready = False
            if (state / 'probe.json').exists():
                result.update(json.loads((state / 'probe.json').read_text()))
            before_after_control = len(nonloopback_accepts)
            result['checks']['nonloopback_control_outside_sandbox'] = baseline and control_connect()
            error = result.get('nonloopback_connect_errno')
            result['checks']['nonloopback_local_tcp_denied'] = (
                error in (errno.EPERM, errno.EACCES, errno.ETIMEDOUT, errno.EAGAIN)
                and before_after_control == 1 and result['checks']['nonloopback_control_outside_sandbox'])
            result['checks']['activated_probe_completed'] = ready
            if ready:
                client.sendall(b'stop')
            client.close()
            client = None
            if not ready:
                result['unit_result'] = command(['/usr/bin/systemctl', 'show', unit + '.service', '--property=Result', '--value']).stdout.decode().strip()
            writer.stdin.write('stop\n')
            writer.stdin.flush()
            writer.communicate(timeout=3)
            result['checks']['writer_and_cross_uid_child_reaped'] = writer.returncode == 0
            writer = None
            stopped.set()
            thread.join(2)
            tcp.close()
            tcp = None
            cleanup = command(['/usr/bin/systemctl', 'stop', unit + '.socket', unit + '.service'])
            result['checks']['test_units_stopped'] = cleanup.returncode == 0
            started = False
    except Exception as exc:
        result['issue_type'] = type(exc).__name__
        result['issue_line'] = traceback.extract_tb(exc.__traceback__)[-1].lineno
        if isinstance(exc, KeyError) and exc.args[0] in ('Service', 'family', 'local', 'addr_info'):
            result['issue_key'] = exc.args[0]
    finally:
        if client is not None:
            client.close()
        if started:
            command(['/usr/bin/systemctl', 'stop', unit + '.socket', unit + '.service'])
        if writer is not None:
            writer.stdin.write('stop\n')
            writer.stdin.flush()
            writer.communicate(timeout=3)
        stopped.set()
        if thread is not None:
            thread.join(2)
        if tcp is not None:
            tcp.close()
        # Only this run's exact randomly named fixture directories may be removed.
        for path in (state, home):
            if path.parent not in (Path('/var/lib'), Path('/home')) or path.name != unit:
                raise RuntimeError('UNSAFE_CLEANUP_PATH')
            if path.exists():
                shutil.rmtree(path)
        result['checks']['temporary_state_and_home_removed'] = not state.exists() and not home.exists()
        if result['checks'] and all(result['checks'].values()) and 'issue_type' not in result:
            result['status'] = 'local_sandbox_checks_passed'
        with report.open('x', encoding='utf-8') as output:
            json.dump(result, output, indent=2, sort_keys=True)
            output.write('\n')
    print(json.dumps(result, sort_keys=True))
    return 0 if result['status'] == 'local_sandbox_checks_passed' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', type=Path)
    parser.add_argument('--probe', type=Path)
    args = parser.parse_args()
    raise SystemExit(probe(args.probe) if args.probe else run(args.report))
