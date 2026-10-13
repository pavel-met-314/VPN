"""Disposable local systemd FD3 recovery lab. Synthetic broker/Xray evidence."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid


def probe(root):
    from test_quota_deployment import configuration
    from app.quota_deployment import _DeploymentSession
    from app.quota_store import QuotaStore
    from app.quota_transport import Authorization
    from app.quota_broker_client import BrokerClient
    from app.quota_composition import _compose_worker, _run_systemd_worker
    from app.quota_worker import WorkerResult
    from app.xui_admin import XuiAdmin
    from app.telegram_store import TelegramStore
    previous = signal.getsignal(signal.SIGTERM)
    with _DeploymentSession(configuration(root), root/'authority.json', role='worker') as session:
        store = QuotaStore(root/'data/quota.db', gate=session.gate)
        connection = sqlite3.connect(store.path)
        assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        connection.execute('SELECT * FROM accounts').fetchall()
        broker = BrokerClient(accounts=frozenset({'alice'}), path=root/'ipc/broker.sock')
        def rpc(operation, deadline, **fields):
            if operation == 'generation':
                return {'generation': 'g'}
            if operation == 'publish_observation':
                return {'status': 'published', 'replayed': False}
            raise RuntimeError('SYNTHETIC_OPERATION_UNAVAILABLE')
        broker._call = rpc
        def proof(prepared, execution):
            return dict(schema_version=2, verified=True, generation='synthetic-generation',
                checked_at=1000, new_connections_state_verified=True,
                existing_sessions_terminated=False, roles_checked={'primary': 'present', 'reserve': 'inactive'},
                policy={key: execution['applied'][key] for key in ('fingerprint', 'expiry', 'enable')})
        composition = _compose_worker(store=store, accounts={'alice': ('alice-test', 'main')},
            authorization=Authorization(peer_uids=frozenset({1301}), accounts=frozenset({'alice'}),
                telegram_admin_ids=frozenset({1}), portal_admin_names=frozenset({'owner'})),
            broker=broker, xui=XuiAdmin(root/'data/xui.db'), policy_store=TelegramStore(root/'data/bot.db'),
            node='one', stats_reader=lambda *a, **k: {'uplink': 0, 'downlink': 0},
            runtime_verifier=proof, expected_roles=('primary', 'reserve'), clock=lambda: 1000)
        composition.scheduler.interval = 0.05
        tick = composition.scheduler.worker.tick
        composition.scheduler.worker.tick = lambda: (WorkerResult(None, 'idle')
            if (root/'data/pause-finance').exists() else tick())
        metadata = dict(pid=os.getpid(), uid=os.getuid(), gid=os.getgid(),
            fd3_metadata=(os.environ.get('LISTEN_PID') == str(os.getpid())
                          and os.environ.get('LISTEN_FDS') == '1'))
        (root/'data/ready.json').write_text(json.dumps(metadata))
        try:
            _run_systemd_worker(composition, root/'ipc/command.sock', deployment=session)
        finally:
            connection.close()
        (root/'data/clean.json').write_text(json.dumps(dict(
            clean=True, signal_restored=signal.getsignal(signal.SIGTERM) == previous)))


def portal(root, mode):
    from test_quota_deployment import configuration
    from app.quota_deployment import _DeploymentSession
    from app.quota_reader import QuotaSnapshotReader
    from app.quota_transport import Command, Principal, SocketClient
    os.setgroups([65534]); os.setgid(65534); os.setuid(1301)
    with _DeploymentSession(configuration(root), root/'authority.json', role='portal'):
        view = QuotaSnapshotReader(root/'data/quota.db').snapshot('alice', 1000)
        if view['period_id'] != 'p':
            raise RuntimeError('LAB_LEDGER_UNAVAILABLE')
        client = SocketClient(root/'ipc/command.sock')
        request = Command('systemd-session-command', 'alice', 'extend', Principal('telegram_admin', 1), 30).request()
        deadline = time.monotonic() + 8
        while True:
            response = client.request(request)
            if response['status'] == 'accepted':
                break
            if response.get('error', {}).get('code') != 'WORKER_BUSY' or time.monotonic() >= deadline:
                raise RuntimeError('LAB_SUBMIT_UNAVAILABLE')
            time.sleep(0.05)
        result = dict(accepted=True, replayed=response['result']['replayed'], state=response['command_state'],
            wal_readable=(root/'data/quota.db-wal').exists() and (root/'data/quota.db-shm').exists())
        if mode == 'complete':
            while time.monotonic() < deadline:
                response = client.request(dict(schema_version=1, operation='get', command_id=request['command_id']))
                if response['status'] == 'completed':
                    break
                time.sleep(0.05)
            result['completed'] = response['status'] == 'completed'
        print(json.dumps(result))


def manager(argv):
    result = subprocess.run(argv, capture_output=True, timeout=20)
    if result.returncode:
        unit = next((arg.split('=', 1)[1] for arg in argv if arg.startswith('--unit=')), None)
        if unit:
            diagnostic = subprocess.run(['/usr/bin/journalctl', '-u', unit+'.socket', '-u', unit+'.service',
                '-n', '12', '--no-pager', '-o', 'cat'], capture_output=True, timeout=5)
            sys.stderr.write(diagnostic.stdout.decode())
        raise RuntimeError('LOCAL_MANAGER_COMMAND_FAILED: ' + result.stderr.decode()[-600:])
    return result.stdout.decode().strip()


def wait_until(check):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.05)
    raise RuntimeError('LOCAL_LAB_WAIT_EXPIRED')


def run(report):
    if os.geteuid() != 0:
        raise RuntimeError('LOCAL_ROOT_REQUIRED')
    repository = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(repository/'portal'), str(repository/'portal/tests')]
    import test_quota_deployment as deployment_fixtures
    import test_quota_composition as composition_fixtures
    fixture, seed = deployment_fixtures.DeploymentLinuxTests(), composition_fixtures.CompositionTests()
    fixture.setUp(); seed.setUp()
    root = fixture.root
    unit = 'family-quota-session-lab-' + uuid.uuid4().hex
    checks = {}
    try:
        for source, target in ((seed.ledger.path, root/'data/quota.db'),
                (seed.ledger.fixture.config.xui_db_path, root/'data/xui.db'),
                (seed.ledger.fixture.store.db_path, root/'data/bot.db')):
            shutil.copyfile(source, target); os.chown(target, 65534, 65534); target.chmod(0o640)
        os.chown(root/'data', 65534, 65534)
        for name in ('worker.lock', 'worker-owner.lock', 'broker.sock'):
            os.chown(root/'ipc'/name, 0, 65534)
        worker = root/'worker.py'
        shutil.copyfile(Path(__file__).resolve(), worker)
        worker.chmod(0o444)
        fixture.value['code_sha256'] = hashlib.sha256(worker.read_bytes()).hexdigest()
        fixture.value.update(worker_uid=65534, portal_uid=1301, shared_gid=65534)
        fixture.save()
        os.chown(root/'authority.json', 0, 65534)
        fixture.sockets[0].close()
        socket_path = root/'ipc/command.sock'
        socket_path.unlink()  # Only the unused disposable fixture socket, before manager owns it.
        (root/'data/pause-finance').write_bytes(b'pause')
        ledger_inode = (root/'data/quota.db').stat().st_ino
        ownership_inode = (root/'ipc/worker-owner.lock').stat().st_ino
        manager(['/usr/bin/systemd-run', '--unit=' + unit,
            '--property=User=nobody', '--property=Group=nogroup', '--property=SupplementaryGroups=nogroup',
            '--property=UMask=0027', '--property=Restart=no', '--property=NoNewPrivileges=yes',
            '--property=KillMode=control-group', '--property=TimeoutStopSec=15s', '--property=RuntimeMaxSec=70s',
            '--socket-property=ListenStream=' + str(socket_path), '--socket-property=SocketUser=0',
            '--socket-property=SocketGroup=nogroup', '--socket-property=SocketMode=0660',
            '--socket-property=RemoveOnStop=yes',
            '--setenv=PYTHONPATH=' + str(repository/'portal') + ':' + str(repository/'portal/tests'),
            '/usr/bin/python3', '-B', str(worker), '--probe', '--root', str(root)])
        socket_inode = socket_path.stat().st_ino
        def portal_call(mode):
            return json.loads(manager(['/usr/bin/python3', '-B', str(Path(__file__).resolve()),
                '--portal', mode, '--root', str(root)]))
        first = portal_call('submit')
        checks['fd3_accepted_durable_command'] = first['accepted'] and first['state'] == 'accepted'
        checks['portal_readonly_wal'] = first['wal_readable']
        ready = json.loads((root/'data/ready.json').read_text())
        checks['actual_worker_credentials'] = ready['uid'] == 65534 and ready['gid'] == 65534
        checks['actual_systemd_fd3_metadata'] = ready['fd3_metadata']
        # A second actual-UID session must fail while the service is alive.
        code = "from pathlib import Path; from test_quota_deployment import configuration; from app.quota_deployment import _DeploymentSession; import os,sys; os.setgroups([65534]); os.setgid(65534); os.setuid(65534); p=Path(sys.argv[1]); _DeploymentSession(configuration(p),p/'authority.json',role='worker')"
        duplicate = subprocess.run(['/usr/bin/python3', '-B', '-c', code, str(root)],
            env=dict(os.environ, PYTHONPATH=str(repository/'portal') + ':' + str(repository/'portal/tests')),
            capture_output=True, timeout=5)
        checks['second_worker_rejected'] = duplicate.returncode != 0 and b'DEPLOYMENT_PREFLIGHT_UNAVAILABLE' in duplicate.stderr
        manager(['/usr/bin/systemctl', 'kill', '--kill-whom=main', '--signal=KILL', unit+'.service'])
        wait_until(lambda: manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', unit+'.service']) == '0')
        checks['crash_keeps_socket_inode'] = socket_path.stat().st_ino == socket_inode
        with sqlite3.connect(root/'data/quota.db') as connection:
            checks['crash_keeps_durable_inbox'] = connection.execute(
                "SELECT state FROM quota_inbox WHERE command_id='systemd-session-command'").fetchone()[0] == 'accepted'
        (root/'data/pause-finance').unlink()
        manager(['/usr/bin/systemctl', 'reset-failed', unit+'.service'])
        manager(['/usr/bin/systemctl', 'start', unit+'.service'])
        recovered = portal_call('complete')
        checks['restart_completes_same_command'] = recovered['completed'] and recovered['replayed']
        restarted = json.loads((root/'data/ready.json').read_text())
        checks['restart_new_pid_same_socket'] = restarted['pid'] != ready['pid'] and socket_path.stat().st_ino == socket_inode
        manager(['/usr/bin/systemctl', 'stop', unit+'.service'])
        clean = json.loads((root/'data/clean.json').read_text())
        checks['sigterm_clean_and_restores_handler'] = clean['clean'] and clean['signal_restored']
        checks['stop_preserves_manager_socket'] = socket_path.stat().st_ino == socket_inode
        manager(['/usr/bin/systemctl', 'start', unit+'.service'])
        replay = portal_call('complete')
        checks['clean_restart_completed_replay'] = replay['completed'] and replay['replayed'] and replay['state'] == 'completed'
        manager(['/usr/bin/systemctl', 'stop', unit+'.service'])
        with sqlite3.connect(root/'data/bot.db') as connection:
            checks['exactly_one_financial_receipt'] = connection.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0] == 1
        from app.xui_db import XuiDatabase
        checks['exactly_one_extension'] = XuiDatabase(root/'data/xui.db').get_client_traffic('alice-test').expiry_time == seed.ledger.fixture.initial_expiry + 30 * 86400000
        checks['ledger_and_ownership_inodes_preserved'] = ((root/'data/quota.db').stat().st_ino == ledger_inode
            and (root/'ipc/worker-owner.lock').stat().st_ino == ownership_inode)
        manager(['/usr/bin/systemctl', 'stop', unit+'.socket'])
        checks['socket_manager_removes_own_socket'] = not socket_path.exists()
    finally:
        subprocess.run(['/usr/bin/systemctl', 'stop', unit+'.service', unit+'.socket'], capture_output=True, timeout=20)
        subprocess.run(['/usr/bin/systemctl', 'reset-failed', unit+'.service', unit+'.socket'], capture_output=True, timeout=10)
        seed.doCleanups(); fixture.doCleanups()
    checks['temporary_tree_removed'] = not root.exists()
    result = dict(stage='13at', checks=checks, synthetic_broker_and_runtime=True,
        permanent_units_changed=False, vps_modified=False, worker_uid=65534, portal_uid=1301,
        manager='local_systemd', runtime_accepted=False)
    report.write_text(json.dumps(result, indent=2) + '\n')
    if not all(checks.values()):
        raise RuntimeError('LOCAL_LAB_CHECK_FAILED')
    print(json.dumps(dict(ok=True, checks=len(checks))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--portal', choices=('submit', 'complete'))
    parser.add_argument('--root', type=Path)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.probe:
        probe(args.root)
    elif args.portal:
        repository = Path(__file__).resolve().parents[1]
        sys.path[:0] = [str(repository/'portal'), str(repository/'portal/tests')]
        portal(args.root, args.portal)
    else:
        run(args.report.resolve())
