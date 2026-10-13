"""Disposable real collector/root broker/Xray outage integration; no activation."""
import argparse
import json
import os
from pathlib import Path
import runpy
import select
import signal
import subprocess
import sys
import threading
import time


def xray_transform(config):
    config['api']['services'].append('StatsService')
    config['stats'] = {}
    config['policy'] = {'levels': {'0': {'statsUserUplink': True, 'statsUserDownlink': True}}}


def prepare(config, module, writer, native_dir):
    config['ledger'] = str(native_dir / 'quota.db')
    config['gate'] = str(native_dir / 'worker.lock')
    config['initial_generation'] = module['LinuxProcessIdentity'](
        binary=Path(config['binary'])).discover(writer.pid)
    config['portal_path'] = str(Path(__file__).resolve().parents[1] / 'portal')
    seed_path = native_dir / 'collector-seed.json'
    seed_path.write_text(json.dumps(config))
    os.chown(seed_path, 1000, 1000)
    seed_path.chmod(0o600)
    seeded = subprocess.run([sys.executable, '-I', '-B', str(Path(__file__)), '--initialize', str(seed_path)],
        user=1000, group=1000, extra_groups=[], capture_output=True, timeout=8)
    if seeded.returncode:
        raise RuntimeError('REAL_LEDGER_INITIALIZATION_FAILED')


def worker(path, *, initialize=False):
    config = json.loads(path.read_text())
    sys.path.insert(0, config['portal_path'])
    from app.quota_broker_client import BrokerClient
    from app.quota_collector import QuotaCollector, StatsReader
    from app.quota_gate import WorkerGate
    from app.quota_runtime_adapters import XrayReadApi
    from app.quota_store import QuotaStore

    gate = WorkerGate(Path(config['gate']))
    store = QuotaStore(Path(config['ledger']), gate=gate)
    now = lambda: time.time_ns() // 1000000
    if initialize:
        store.migrate('migration', account='fixture', node='one', period='p',
            generation=config['initial_generation'], legacy_bytes=0, limit_bytes=2**40,
            counters={'uplink': 0, 'downlink': 0}, legacy_read_ms=now(), raw_read_ms=now())
        return 0
    broker = BrokerClient(accounts=frozenset({'fixture'}), path=Path(config['socket']))
    collector = QuotaCollector(store=store, gate=gate, accounts={'fixture': config['accounts']['fixture']['primary']['email']},
        node='one', generation_reader=lambda: broker.generation(deadline=time.monotonic()+4),
        stats_reader=StatsReader(XrayReadApi(binary=Path(config['binary']), server=config['api'])), clock=now)
    print('READY', flush=True)
    for index, request in enumerate(sys.stdin):
        if request.strip() == 'stop':
            break
        event = 'actual-worker:' + str(index)
        view = collector.poll_account(event, 'fixture')
        output = {'complete': view['observation_issue'] is None}
        if output['complete']:
            try:
                # Same committed event only: bounded lab retry of idempotent publication.
                for attempt in range(30):
                    try:
                        broker.publish_observation('fixture', event, deadline=time.monotonic()+4)
                        break
                    except Exception:
                        if attempt == 29:
                            raise
                        time.sleep(0.05)
                output['published'] = True
                # Reconcile is an explicit separate operation; never restores users.
                for _ in range(20):
                    try:
                        broker.reconcile_fence('fixture', event, deadline=time.monotonic()+4)
                        output['reconciled'] = True
                        break
                    except Exception:
                        time.sleep(0.05)
                snapshot = broker.snapshot('fixture', deadline=time.monotonic()+4)
                output['fresh_lease_unfenced'] = snapshot['lease_verified'] and not snapshot['fenced']
            except Exception:
                output['published'] = False
        print(json.dumps(output), flush=True)
    return 0


def probe(path):
    module = runpy.run_path(str(path.parent / 'broker-code'))
    config = module['secure_root_json'](path)
    result = {'checks': {}}
    checks = result['checks']
    stop = threading.Event()
    guard = listener = None
    try:
        listener = module['activated_listener'](path=config['socket'], group_id=65534)
        checks['manager_fd3_root_broker'] = listener.fileno() == 3 and os.geteuid() == 0
        reader = module['LinuxProcessIdentity'](binary=Path(config['binary']))
        class Process:
            def generation(self, *, deadline):
                return reader.discover(config['parent_pid'])
            def old_gone(self, old, *, deadline):
                return reader.old_gone(old)
            def restart(self, *, deadline):
                raise AssertionError('RESTART_FORBIDDEN')
        runtime = module['XrayRuntimeAdapter'](process=Process(),
            api=module['XrayApi'](binary=Path(config['binary']), server=config['api'], capability=config['capability']),
            snapshot_reader=module['NativeSnapshotReader'](accounts=config['accounts'], db_path=Path(config['native_db'])),
            bindings={'fixture': {role: {k: v[k] for k in ('tag', 'email', 'uuid')}
                                  for role, v in config['accounts']['fixture'].items()}})
        guard = module['acquire_journal'](Path(config['state']) / 'broker.db')
        broker = module['Broker'](journal_path=Path(config['state'])/'broker.db',
            source=module['LedgerSource'](Path(config['ledger']), {'fixture'}), runtime=runtime,
            accounts={'fixture': ('primary', 'reserve')}, clock=lambda: time.time_ns()//1000000)
        checks['cold_start_has_no_restored_lease'] = broker.snapshot('fixture')['lease_verified'] is False
        checks['cold_start_fences_actual_memberships'] = broker.fence_tick() == {'fixture': 'fenced'}
        service = module['BrokerSupervisor'](broker=broker,
            endpoint=module['Endpoint'](broker, worker_uid=config.get('worker_uid', 1000),
                                         portal_uid=config.get('portal_uid', 1001)),
            socket_path=Path(config['socket']), group_id=65534, release=guard.close)
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        service.run(listener, stop)
        guard = None
        checks['broker_clean_stop'] = True
    except Exception as exc:
        result['issue_type'] = type(exc).__name__
        if isinstance(exc, module['Unavailable']):
            result['broker_error_code'] = exc.code
    finally:
        Path(config['state'], 'probe.json').write_text(json.dumps(result))
        if listener is not None:
            listener.close()
        if guard is not None:
            guard.close()
    return 0 if checks and all(checks.values()) and 'issue_type' not in result else 1


def exercise(**context):
    config, checks, unit, state, lab = (context[k] for k in ('config', 'checks', 'unit', 'state', 'lab'))
    # The root fixture JSON is copied to a worker-readable file containing only disposable data.
    worker_config = Path(config['ledger']).parent / 'collector.json'
    worker_config.write_text(json.dumps(config))
    os.chown(worker_config, 1000, 1000)
    worker_config.chmod(0o600)
    child = subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__)), '--worker', str(worker_config)],
        user=1000, group=1000, extra_groups=[65534], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    def read():
        if not select.select([child.stdout], [], [], 8)[0]:
            raise RuntimeError('WORKER_DEADLINE')
        line = child.stdout.readline().strip()
        if not line:
            raise RuntimeError('WORKER_EXITED')
        return line
    def poll():
        child.stdin.write('poll\n'); child.stdin.flush()
        return json.loads(read())
    def control(*args):
        if subprocess.run(['/usr/bin/systemctl', *args], capture_output=True, timeout=10).returncode:
            raise RuntimeError('TRANSIENT_CONTROL_FAILED')
    phases = []
    try:
        checks['actual_nonroot_collector_ready'] = read() == 'READY'
        first = poll()
        expected = {'complete': True, 'published': True, 'reconciled': True, 'fresh_lease_unfenced': True}
        checks['real_stats_durable_observation_published'] = first == expected
        import sqlite3
        def account_times():
            with sqlite3.connect('file:'+config['ledger']+'?mode=ro', uri=True) as connection:
                return connection.execute("SELECT valid_at,attempt_at FROM accounts WHERE account='fixture'").fetchone()
        before_outage = account_times()
        with sqlite3.connect('file:'+config['ledger']+'?mode=ro', uri=True) as connection:
            totals = connection.execute("SELECT uplink+downlink FROM checkpoints WHERE account='fixture'").fetchone()
        checks['nonzero_real_xray_counters_committed'] = bool(totals and totals[0] > 0)
        control('kill', '--kill-whom=main', '--signal=STOP', unit+'.service')
        try:
            outage = poll()
        finally:
            control('kill', '--kill-whom=main', '--signal=CONT', unit+'.service')
        checks['broker_outage_incomplete_observation_not_published'] = outage == {'complete': False}
        after_outage = account_times()
        checks['outage_does_not_advance_valid_at'] = after_outage[0] == before_outage[0] and after_outage[1] >= before_outage[1]
        control('stop', unit+'.service')
        phases.append(json.loads((state/'probe.json').read_text()))
        recovered = poll()
        checks['fresh_observation_after_broker_restart'] = recovered == expected
        last_valid_ms = account_times()[0]
        # Kill producer only; root broker and real Xray continue independently.
        started = time.monotonic()
        child.kill(); child.wait(timeout=3)
        checks['collector_sigkill_reaped'] = child.returncode == -signal.SIGKILL
        # Broker snapshot comes from its durable root journal, never the worker.
        deadline = started + 14
        fenced = None
        memberships = None
        while time.monotonic() < deadline:
            with sqlite3.connect((state/'broker.db').as_uri()+'?mode=ro', uri=True) as connection:
                # Runtime proof, rather than wall-clock alone, establishes completion.
                memberships = [context['api'].users(tag, deadline=time.monotonic()+1) for tag in ('one', 'two')]
                fenced = connection.execute("SELECT active FROM fences WHERE account='fixture'").fetchone()
            if fenced and fenced[0] and all(not users for users in memberships):
                break
            time.sleep(0.1)
        elapsed = time.monotonic() - started
        observation_age_ms = time.time_ns()//1000000 - last_valid_ms
        checks['independent_fence_before_strict_15_seconds'] = bool(fenced and fenced[0] and memberships is not None
            and all(not users for users in memberships) and 0 <= observation_age_ms < 15000)
        checks['new_connections_remain_denied_after_worker_loss'] = all(
            lab['denied'](port, context['echo_port'], context['seed']['uuid']) for port in context['ports'])
        checks['previous_broker_phase_clean'] = all(p['checks'] and all(p['checks'].values()) and 'issue_type' not in p for p in phases)
        return {'worker_loss_to_fence_seconds': round(elapsed, 3), 'observation_age_at_fence_ms': observation_age_ms,
                'producer': 'actual_QuotaCollector_StatsReader_BrokerClient',
                'full_worker_composition': False, 'existing_sessions_terminated': False,
                'runtime_enable_implemented': False}
    finally:
        if child.poll() is None:
            child.kill(); child.wait(timeout=3)
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'worker', 'initialize', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    args = parser.parse_args()
    if args.probe:
        raise SystemExit(probe(args.probe))
    if args.worker:
        raise SystemExit(worker(args.worker))
    if args.initialize:
        raise SystemExit(worker(args.initialize, initialize=True))
    host = runpy.run_path(str(Path(__file__).with_name('13ag-broker-xray-sandbox-lab.py')))
    raise SystemExit(host['run'](args.archive, args.report, scenario={
        'path': Path(__file__).resolve(), 'writer_transform': lambda code: code,
        'prepare': prepare, 'exercise': exercise, 'xray_transform': xray_transform,
        'socket_group': 65534, 'scope': 'actual_collector_root_broker_xray_outage_local_fixture'}))
