"""Full session-bound worker, real broker/Xray, native-commit crash recovery lab."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid


FIXTURE = None


def configuration(root):
    value = json.loads((root/'authority.json').read_text())
    mapping = value['accounts']['fixture']
    return SimpleNamespace(quota_clients=SimpleNamespace(enabled=False,
        accounts=frozenset({'fixture'}), ledger_path=root/'data/quota.db',
        command_socket=root/'ipc/command.sock', broker_socket=root/'ipc/broker.sock'),
        users={'fixture': SimpleNamespace(client_email=mapping['email'], inbound_remark=mapping['inbound_remark'])},
        inbound_remark=mapping['inbound_remark'])


def prepare(config, module, writer, native_dir):
    global FIXTURE
    repository = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(repository/'portal'), str(repository/'portal/tests')]
    from test_quota_deployment import DeploymentLinuxTests
    from app.quota_store import QuotaStore
    from app.quota_gate import WorkerGate
    from app.telegram_store import TelegramStore
    FIXTURE = DeploymentLinuxTests()
    FIXTURE.setUp()
    root = FIXTURE.root
    for listener in FIXTURE.sockets:
        listener.close()
    for name in ('command.sock', 'broker.sock'):
        (root/'ipc'/name).unlink()  # Unused disposable fixture sockets, before manager activation.
    mapping = config['accounts']['fixture']['primary']
    generation = module['LinuxProcessIdentity'](binary=Path(config['binary'])).discover(writer.pid)
    # Backup the disposable native WAL fixture into the worker-owned native store.
    with sqlite3.connect(config['native_db']) as source, sqlite3.connect(root/'data/xui.db') as target:
        source.backup(target)
        target.execute('ALTER TABLE clients ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0')
        target.execute('ALTER TABLE client_traffics ADD COLUMN last_online INTEGER NOT NULL DEFAULT 0')
        target.execute('UPDATE clients SET expiry_time=?', (9_000_000_000_000,))
        target.execute('UPDATE client_traffics SET expiry_time=?', (9_000_000_000_000,))
        for identifier, settings in target.execute('SELECT id,settings FROM inbounds').fetchall():
            data = json.loads(settings)
            data['clients'][0]['expiryTime'] = 9_000_000_000_000
            target.execute('UPDATE inbounds SET settings=? WHERE id=?', (json.dumps(data), identifier))
    ledger = root/'data/quota.db'
    ledger.unlink()  # Synthetic preflight placeholder, never a backup/live ledger.
    store = QuotaStore(ledger, gate=WorkerGate(root/'ipc/worker.lock'))
    now = time.time_ns()//1000000
    store.migrate('bound-migration', account='fixture', node='one', period='p', generation=generation,
        legacy_bytes=0, limit_bytes=2**40, counters={'uplink': 0, 'downlink': 0},
        legacy_read_ms=now, raw_read_ms=now)
    TelegramStore(root/'data/bot.db')
    os.chown(root/'data', 65534, 65534)
    for name in ('quota.db', 'xui.db', 'bot.db'):
        os.chown(root/'data'/name, 65534, 65534)
        (root/'data'/name).chmod(0o640)
    for name in ('worker.lock', 'worker-owner.lock'):
        os.chown(root/'ipc'/name, 0, 65534)
    shutil.copyfile(Path(__file__).resolve(), root/'worker.py')
    (root/'worker.py').chmod(0o444)
    FIXTURE.value.update(worker_uid=65534, portal_uid=1301, shared_gid=65534,
        accounts={'fixture': {'email': mapping['email'], 'inbound_remark': mapping['remark']}},
        code_sha256=hashlib.sha256((root/'worker.py').read_bytes()).hexdigest())
    FIXTURE.save()
    os.chown(root/'authority.json', 0, 65534)
    config.update(socket=str(root/'ipc/broker.sock'), ledger=str(ledger), native_db=str(root/'data/xui.db'),
        worker_uid=65534, portal_uid=1301, session_root=str(root),
        repository=str(repository), broker_code=str(repository/'scripts/family-quota-broker'))
    (root/'bound.json').write_text(json.dumps(config))
    (root/'bound.json').chmod(0o444)
    (root/'data/pause-finance').write_bytes(b'pause')


def worker(root):
    config = json.loads((root/'bound.json').read_text())
    sys.path[:0] = [str(Path(config['repository'])/'portal')]
    from app.quota_deployment import _DeploymentSession
    from app.quota_store import QuotaStore
    from app.quota_transport import Authorization
    from app.quota_broker_client import BrokerClient
    from app.quota_composition import _compose_worker, _run_systemd_worker
    from app.quota_collector import StatsReader
    from app.quota_runtime import RuntimeVerifier
    from app.quota_runtime_adapters import RuntimePolicyReader, XrayReadApi
    from app.quota_worker import WorkerResult
    from app.xui_admin import XuiAdmin
    from app.telegram_store import TelegramStore
    previous = signal.getsignal(signal.SIGTERM)
    module = runpy.run_path(config['broker_code'])
    actual_api = module['XrayApi'](binary=Path(config['binary']), server=config['api'], capability=config['capability'])
    class ReadApi:
        # Pinned broker parser handles this observed binary's omitted empty users.
        def tags(self, *, deadline):
            return actual_api.tags(deadline=deadline)
        def users(self, tag, *, deadline):
            return [dict(email=email, account=dict(id=identity, type='vless'))
                    for email, identity in actual_api.users(tag, deadline=deadline)]
    class CommitPauseAdmin(XuiAdmin):
        def apply_absolute_target(self, **kwargs):
            result = super().apply_absolute_target(**kwargs)
            if not (root/'data/commit-seen').exists():
                (root/'data/pause-finance').write_bytes(b'pause')
                (root/'data/commit-seen').write_bytes(b'committed')
            return result
    now = lambda: time.time_ns()//1000000
    with _DeploymentSession(configuration(root), root/'authority.json', role='worker') as session:
        store = QuotaStore(root/'data/quota.db', gate=session.gate)
        keepalive = sqlite3.connect(store.path)
        assert keepalive.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        keepalive.execute('SELECT * FROM accounts').fetchall()
        broker = BrokerClient(accounts=frozenset({'fixture'}), path=root/'ipc/broker.sock')
        xui = CommitPauseAdmin(root/'data/xui.db')
        email = config['accounts']['fixture']['primary']['email']
        policy = RuntimePolicyReader(xui=xui, accounts={'fixture': email},
            roles={'primary': (1, 'one', 'one'), 'reserve': (2, 'two', 'two')})
        verifier = RuntimeVerifier(generation_reader=lambda: broker.generation(deadline=time.monotonic()+4),
            policy_reader=policy, api=ReadApi(), expected_roles=('primary', 'reserve'), clock=now)
        def observed_verifier(prepared, execution):
            proof = verifier(prepared, execution)
            if config.get('record_runtime_failures') is True and proof.get('verified') is False:
                (root/'data/runtime-unavailable.json').write_text(json.dumps(dict(
                    verified=False, reason=proof.get('reason'))))
            return proof
        composition = _compose_worker(store=store, accounts={'fixture': (email, 'one')},
            authorization=Authorization(peer_uids=frozenset({1301}), accounts=frozenset({'fixture'}),
                telegram_admin_ids=frozenset({1}), portal_admin_names=frozenset({'owner'})),
            broker=broker, xui=xui, policy_store=TelegramStore(root/'data/bot.db'), node='one',
            stats_reader=StatsReader(XrayReadApi(binary=Path(config['binary']), server=config['api'])),
            runtime_verifier=observed_verifier, expected_roles=('primary', 'reserve'), clock=now)
        composition.scheduler.interval = 0.5
        tick = composition.scheduler.worker.tick
        composition.scheduler.worker.tick = lambda: (WorkerResult(None, 'idle')
            if (root/'data/pause-finance').exists() else tick())
        cycle = composition.scheduler.cycle
        def observed_cycle():
            result = cycle()
            if result.get('publication') == 'published':
                (root/'data/publication-seen').write_bytes(b'published')
            return result
        composition.scheduler.cycle = observed_cycle
        (root/'data/ready.json').write_text(json.dumps(dict(pid=os.getpid(), uid=os.getuid(),
            fd3=os.environ.get('LISTEN_PID') == str(os.getpid()) and os.environ.get('LISTEN_FDS') == '1')))
        try:
            _run_systemd_worker(composition, root/'ipc/command.sock', deployment=session)
        finally:
            keepalive.close()
        (root/'data/clean.json').write_text(json.dumps(dict(clean=True,
            signal_restored=signal.getsignal(signal.SIGTERM) == previous)))


def portal(root, mode):
    config = json.loads((root/'bound.json').read_text())
    sys.path.insert(0, str(Path(config['repository'])/'portal'))
    from app.quota_deployment import _DeploymentSession
    from app.quota_transport import Command, Principal, SocketClient
    from app.quota_reader import QuotaSnapshotReader
    os.setgroups([65534]); os.setgid(65534); os.setuid(1301)
    with _DeploymentSession(configuration(root), root/'authority.json', role='portal'):
        view = QuotaSnapshotReader(root/'data/quota.db').snapshot('fixture', time.time_ns()//1000000)
        client = SocketClient(root/'ipc/command.sock')
        request = Command('bound-native-commit-command', 'fixture', 'extend', Principal('telegram_admin', 1), 30).request()
        deadline = time.monotonic()+12
        while time.monotonic() < deadline:
            result = client.request(request)
            if result['status'] == 'accepted':
                break
            if result.get('error', {}).get('code') != 'WORKER_BUSY':
                raise RuntimeError('LAB_SUBMIT_UNAVAILABLE')
            time.sleep(0.05)
        output = dict(accepted=result['status'] == 'accepted', state=result.get('command_state'),
            replayed=result.get('result', {}).get('replayed'), readonly_period=view['period_id'] == 'p',
            wal_readable=(root/'data/quota.db-wal').exists() and (root/'data/quota.db-shm').exists())
        if mode == 'complete':
            while time.monotonic() < deadline:
                result = client.request(dict(schema_version=1, operation='get', command_id=request['command_id']))
                if result['status'] == 'completed':
                    break
                time.sleep(0.05)
            output['completed'] = result['status'] == 'completed'
        print(json.dumps(output))


def exercise(*, before_worker_crash=None, after_worker_recovery=None, require_publication=True, **context):
    config, checks = context['config'], context['checks']
    root, repository = Path(config['session_root']), Path(config['repository'])
    helpers = runpy.run_path(str(repository/'scripts/13at-session-systemd-lab.py'))
    manager, wait = helpers['manager'], helpers['wait_until']
    unit = 'family-quota-bound-lab-'+uuid.uuid4().hex
    socket_path = root/'ipc/command.sock'
    def portal_call(mode):
        return json.loads(manager(['/usr/bin/python3', '-B', str(Path(__file__)), '--portal', mode, '--root', str(root)]))
    def dbrow(path, query):
        with sqlite3.connect(path.as_uri()+'?mode=ro', uri=True) as connection:
            return connection.execute(query).fetchone()
    try:
        manager(['/usr/bin/systemd-run', '--unit='+unit,
            '--property=User=nobody', '--property=Group=nogroup', '--property=SupplementaryGroups=nogroup',
            '--property=UMask=0027', '--property=Restart=no', '--property=NoNewPrivileges=yes',
            '--property=KillMode=control-group', '--property=TimeoutStopSec=15s', '--property=RuntimeMaxSec=70s',
            '--socket-property=ListenStream='+str(socket_path), '--socket-property=SocketUser=root',
            '--socket-property=SocketGroup=nogroup', '--socket-property=SocketMode=0660', '--socket-property=RemoveOnStop=yes',
            '/usr/bin/python3', '-B', str(root/'worker.py'), '--worker', '--root', str(root)])
        first = portal_call('submit')
        checks['bound_session_fd3_durable_accept'] = first['accepted'] and first['state'] == 'accepted'
        checks['portal_session_reads_actual_wal'] = first['readonly_period'] and first['wal_readable']
        ready = json.loads((root/'data/ready.json').read_text())
        checks['actual_worker_credentials_and_fd3'] = ready['uid'] == 65534 and ready['fd3']
        socket_inode, ledger_inode = socket_path.stat().st_ino, (root/'data/quota.db').stat().st_ino
        wait(lambda: bool(dbrow(root/'data/quota.db', "SELECT 1 FROM events WHERE payload LIKE '%observe%' AND result LIKE '%\"observation_issue\": null%'") ))
        checks['composed_collector_commits_real_counters'] = dbrow(root/'data/quota.db', 'SELECT uplink+downlink FROM checkpoints')[0] > 0
        if require_publication:
            wait(lambda: (root/'data/publication-seen').exists())
            checks['composed_scheduler_publishes_to_actual_broker'] = True
        (root/'data/pause-finance').unlink()
        wait(lambda: (root/'data/commit-seen').exists() and dbrow(root/'data/quota.db',
            "SELECT state FROM commands WHERE id='bound-native-commit-command'") == ('awaiting_runtime',))
        checks['native_commit_before_crash'] = dbrow(root/'data/xui.db', 'SELECT expiry_time,enable FROM clients') == (9_000_000_000_000+30*86400000, 0)
        checks['no_receipt_before_runtime_confirmation'] = dbrow(root/'data/bot.db', 'SELECT COUNT(*) FROM quota_policy_receipts') == (0,)
        if before_worker_crash is not None:
            before_worker_crash(**context, root=root, worker_unit=unit, manager=manager, dbrow=dbrow)
        manager(['/usr/bin/systemctl', 'kill', '--kill-whom=main', '--signal=KILL', unit+'.service'])
        wait(lambda: manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', unit+'.service']) == '0')
        checks['crash_keeps_inbox_and_applied_journal'] = dbrow(root/'data/quota.db',
            "SELECT state FROM commands WHERE id='bound-native-commit-command'") == ('awaiting_runtime',)
        (root/'data/pause-finance').unlink()
        manager(['/usr/bin/systemctl', 'reset-failed', unit+'.service'])
        manager(['/usr/bin/systemctl', 'start', unit+'.service'])
        recovered = portal_call('complete')
        checks['recovery_completes_same_command'] = recovered['completed'] and recovered['replayed']
        restarted = json.loads((root/'data/ready.json').read_text())
        checks['new_worker_pid_same_socket_and_ledger'] = ready['pid'] != restarted['pid'] and socket_path.stat().st_ino == socket_inode and (root/'data/quota.db').stat().st_ino == ledger_inode
        if after_worker_recovery is not None:
            after_worker_recovery(**context, root=root, worker_unit=unit, manager=manager, dbrow=dbrow)
        manager(['/usr/bin/systemctl', 'stop', unit+'.service'])
        clean = json.loads((root/'data/clean.json').read_text())
        checks['session_sigterm_closes_and_restores_handler'] = clean['clean'] and clean['signal_restored']
        manager(['/usr/bin/systemctl', 'start', unit+'.service'])
        replay = portal_call('complete')
        checks['completed_replay_after_clean_restart'] = replay['completed'] and replay['replayed'] and replay['state'] == 'completed'
        manager(['/usr/bin/systemctl', 'stop', unit+'.service'])
        checks['one_financial_receipt'] = dbrow(root/'data/bot.db', 'SELECT COUNT(*) FROM quota_policy_receipts') == (1,)
        checks['one_extension_preserves_disabled_policy'] = dbrow(root/'data/xui.db', 'SELECT expiry_time,enable FROM clients') == (9_000_000_000_000+30*86400000, 0)
        record = dbrow(root/'data/quota.db', "SELECT execution FROM commands WHERE id='bound-native-commit-command'")
        execution = json.loads(record[0])
        proof = execution['runtime_proof']
        checks['actual_runtime_membership_policy_proof'] = proof['verified'] and proof['new_connections_state_verified'] and set(proof['roles_checked'].values()) == {'absent'}
        checks['new_vless_connections_denied'] = all(context['lab']['denied'](port, context['echo_port'], context['seed']['uuid']) for port in context['ports'])
        manager(['/usr/bin/systemctl', 'stop', unit+'.socket'])
        checks['manager_removes_worker_socket'] = not socket_path.exists()
        return dict(full_worker_composition=True, deployment_session=True, runtime_proof='actual_pinned_API_and_native_snapshot',
            financial_action='extend_disabled_30_days', crash_stage='native_committed_awaiting_runtime',
            runtime_enable_implemented=False, existing_sessions_terminated=False)
    finally:
        subprocess.run(['/usr/bin/systemctl', 'stop', unit+'.service', unit+'.socket'], capture_output=True, timeout=20)
        subprocess.run(['/usr/bin/systemctl', 'reset-failed', unit+'.service', unit+'.socket'], capture_output=True, timeout=10)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--probe', type=Path)
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--portal', choices=('submit', 'complete'))
    for option in ('root', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args.root)
    elif args.portal:
        portal(args.root, args.portal)
    elif args.probe:
        config = json.loads(args.probe.read_text())
        base = runpy.run_path(str(Path(config['repository'])/'scripts/13au-worker-broker-xray-lab.py'))
        raise SystemExit(base['probe'](args.probe))
    else:
        host = runpy.run_path(str(Path(__file__).with_name('13ag-broker-xray-sandbox-lab.py')))
        base = runpy.run_path(str(Path(__file__).with_name('13au-worker-broker-xray-lab.py')))
        try:
            status = host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
                prepare=prepare, exercise=exercise, writer_transform=lambda code: code,
                xray_transform=base['xray_transform'], socket_group=65534, client_group=65534,
                scope='bound_full_worker_session_actual_broker_xray_native_commit_recovery'))
        finally:
            if FIXTURE is not None:
                root = FIXTURE.root
                FIXTURE.doCleanups()
                result = json.loads(args.report.read_text())
                result['checks']['session_fixture_tree_removed'] = not root.exists()
                args.report.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
                if root.exists():
                    raise RuntimeError('SESSION_FIXTURE_CLEANUP_FAILED')
        raise SystemExit(status)
