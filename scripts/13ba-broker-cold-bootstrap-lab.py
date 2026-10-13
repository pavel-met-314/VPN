"""Disposable native WAL bootstrap and real broker SIGKILL/command recovery."""
import argparse
import gc
import json
import os
from pathlib import Path
import runpy
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback


def probe(path):
    module = runpy.run_path(str(path.parent/'broker-code'))
    config = module['secure_root_json'](path)
    result = dict(pid=os.getpid(), checks={})
    checks = result['checks']
    stop = threading.Event()
    listener = guard = native = None
    try:
        listener = module['activated_listener'](path=config['socket'], group_id=65534)
        checks['manager_fd3_root_broker'] = listener.fileno() == 3 and os.geteuid() == 0
        identity = module['LinuxProcessIdentity'](binary=Path(config['binary']))
        class Process:
            def generation(self, *, deadline):
                return identity.discover(config['parent_pid'])
            def old_gone(self, old, *, deadline):
                return identity.old_gone(old)
            def restart(self, *, deadline):
                raise AssertionError('RESTART_FORBIDDEN')
        native = module['NativeSnapshotReader'](accounts=config['accounts'], db_path=Path(config['native_db']))
        runtime = module['XrayRuntimeAdapter'](process=Process(),
            api=module['XrayApi'](binary=Path(config['binary']), server=config['api'], capability=config['capability']),
            snapshot_reader=native, bindings={'fixture': {role: {key: value[key] for key in ('tag', 'email', 'uuid')}
                for role, value in config['accounts']['fixture'].items()}})
        guard = module['acquire_journal'](Path(config['state'])/'broker.db')
        broker = module['Broker'](journal_path=Path(config['state'])/'broker.db',
            source=module['LedgerSource'](Path(config['ledger']), {'fixture'}), runtime=runtime,
            accounts={'fixture': ('primary', 'reserve')}, clock=lambda: time.time_ns()//1000000)
        checks['cold_start_has_no_restored_lease'] = not broker.snapshot('fixture')['lease_verified']
        checks['cold_start_fences_actual_memberships'] = broker.fence_tick() == {'fixture': 'fenced'}
        with (Path(config['state'])/'starts.jsonl').open('a') as output:
            output.write(json.dumps(dict(pid=os.getpid(), checks=dict(checks)))+'\n')
        def release():
            native.close()
            checks['native_reader_closed_before_journal_release'] = native._closed and native._connection is None
            guard.close()
        service = module['BrokerSupervisor'](broker=broker,
            endpoint=module['Endpoint'](broker, worker_uid=65534, portal_uid=1301),
            socket_path=Path(config['socket']), group_id=65534, release=release)
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        service.run(listener, stop)
        guard = None
        checks['broker_clean_stop'] = True
    except Exception as error:
        result['issue_type'] = type(error).__name__
        if isinstance(error, module['Unavailable']):
            result['broker_error_code'] = error.code
    finally:
        if native is not None:
            native.close()
        if guard is not None:
            guard.close()
        if listener is not None:
            listener.close()
        state = Path(config['state'])
        (state/'probe.json').write_text(json.dumps(result))
        with (state/'boots.jsonl').open('a') as output:
            output.write(json.dumps(result)+'\n')
    return 0 if checks and all(checks.values()) and 'issue_type' not in result else 1


class NativeOwner:
    def __init__(self, path):
        code = '''import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
connection.execute('SELECT * FROM clients').fetchall()
print('READY', flush=True)
sys.stdin.readline()
connection.close()
print('CLOSED', flush=True)
'''
        self.child = subprocess.Popen(['/usr/bin/python3', '-I', '-B', '-c', code, str(path)],
            user=65534, group=65534, extra_groups=[], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if not select.select([self.child.stdout], [], [], 5)[0] or self.child.stdout.readline().strip() != 'READY':
            self.cleanup()
            raise RuntimeError('DISPOSABLE_NATIVE_OWNER_NOT_READY')
    def close(self):
        self.child.stdin.write('close\n')
        self.child.stdin.flush()
        self.child.wait(timeout=5)
        return self.child.returncode == 0 and self.child.stdout.readline().strip() == 'CLOSED'
    def cleanup(self):
        if self.child.poll() is None:
            self.child.kill()
            self.child.wait(timeout=3)
        for stream in (self.child.stdin, self.child.stdout, self.child.stderr):
            stream.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    args = parser.parse_args()
    if args.probe:
        raise SystemExit(probe(args.probe))
    repository = Path(__file__).resolve().parents[1]
    host = runpy.run_path(str(repository/'scripts/13ag-broker-xray-sandbox-lab.py'))
    bound = runpy.run_path(str(repository/'scripts/13av-bound-worker-xray-lab.py'))
    collector = runpy.run_path(str(repository/'scripts/13au-worker-broker-xray-lab.py'))
    session_lab = runpy.run_path(str(repository/'scripts/13at-session-systemd-lab.py'))
    client_code = runpy.run_path(str(repository/'scripts/13ae-broker-root-boundary-lab.py'))['CLIENT']
    client_code = client_code.replace('root_peer=peer == 0)',
        "root_peer=peer == 0, result=response.get('result', {}))")
    owners = []
    metadata = {}
    def wait(check, *, seconds=8):
        until = time.monotonic()+seconds
        while time.monotonic() < until:
            if check():
                return
            time.sleep(0.05)
        raise RuntimeError('LOCAL_BOOTSTRAP_DEADLINE')
    def request(config, operation, **fields):
        payload = json.dumps(dict(schema_version=1, operation=operation, **fields))
        result = subprocess.run(['/usr/bin/python3', '-I', '-B', '-c', client_code,
            config['socket'], payload], user=65534, group=65534, extra_groups=[],
            capture_output=True, timeout=6)
        try:
            return json.loads(result.stdout)
        except (ValueError, UnicodeDecodeError):
            return dict(status='unavailable')
    def prepare(config, module, original_writer, native_dir):
        bound['prepare'](config, module, original_writer, native_dir)
        gc.collect()
        for suffix in ('-wal', '-shm'):
            item = Path(config['native_db']+suffix)
            if item.exists():
                os.chown(item, 65534, 65534)
                item.chmod(0o640)
        owners.append(NativeOwner(Path(config['native_db'])))
    def boots(state):
        path = state/'boots.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    def crash_broker(**context):
        config, checks, manager = context['config'], context['checks'], context['manager']
        unit = context['unit']+'.service'
        # Use a committed collector event; never manufacture or refresh a lease.
        published = False
        until = time.monotonic()+6
        while time.monotonic() < until:
            with sqlite3.connect(Path(config['ledger']).as_uri()+'?mode=ro', uri=True) as connection:
                row = connection.execute("SELECT id FROM events WHERE payload LIKE '%observe%' AND result LIKE '%\"observation_issue\": null%' ORDER BY rowid DESC LIMIT 1").fetchone()
            if row and request(config, 'publish_observation', account='fixture', event_id=row[0]).get('status') == 'ok':
                published = True
                break
            time.sleep(0.05)
        response = request(config, 'snapshot', account='fixture')
        checks['real_collector_lease_present_before_broker_sigkill'] = published and response.get('result', {}).get('lease_verified') is True
        if not checks['real_collector_lease_present_before_broker_sigkill']:
            raise RuntimeError('ACTUAL_WARM_LEASE_REQUIRED')
        old = manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', unit])
        if not old.isdecimal() or old == '0':
            raise RuntimeError('LIVE_DISPOSABLE_BROKER_REQUIRED')
        metadata['killed_broker_pid'] = int(old)
        manager(['/usr/bin/systemctl', 'kill', '--kill-whom=main', '--signal=KILL', unit])
        wait(lambda: not Path('/proc', old).exists())
        checks['broker_sigkill_process_reaped'] = True
        manager(['/usr/bin/systemctl', 'reset-failed', unit, context['unit']+'.socket'])
        manager(['/usr/bin/systemctl', 'start', unit])
        response = request(config, 'snapshot', account='fixture')
        starts = [json.loads(line) for line in (context['state']/'starts.jsonl').read_text().splitlines()]
        latest = starts[-1]
        checks['sigkill_cold_boot_never_restores_old_lease'] = latest['pid'] != int(old) and latest['checks'].get('cold_start_has_no_restored_lease') is True
        checks['sigkill_cold_boot_fences_before_serving'] = latest['checks'].get('cold_start_fences_actual_memberships') is True
        metadata['cold_start_after_sigkill'] = latest
        checks['cold_broker_after_sigkill_denies_new_connections'] = response.get('result', {}).get('fenced') is True and all(
            context['lab']['denied'](port, context['echo_port'], context['seed']['uuid']) for port in context['ports'])
    def recovered(**context):
        current = context['manager'](['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', context['unit']+'.service'])
        checks = context['checks']
        checks['command_recovery_uses_new_broker_process'] = current.isdecimal() and int(current) not in (0, metadata['killed_broker_pid'])
    def exercise(**context):
        config, checks, state = context['config'], context['checks'], context['state']
        manager = session_lab['manager']
        unit = context['unit']+'.service'
        if not unit.startswith('family-quota-xray-lab-') or '/' in unit:
            raise RuntimeError('DISPOSABLE_UNIT_REQUIRED')
        native = Path(config['native_db'])
        try:
            # Close read-only broker first, then the final native writer.
            manager(['/usr/bin/systemctl', 'stop', unit])
            checks['initial_broker_shutdown_closes_native_before_journal'] = boots(state)[-1]['checks'].get('native_reader_closed_before_journal_release') is True
            checks['last_native_owner_closed_before_missing_wal_start'] = owners[-1].close()
            checks['native_sidecars_absent_before_cold_boot'] = all(not Path(str(native)+suffix).exists() for suffix in ('-wal', '-shm'))
            if not checks['native_sidecars_absent_before_cold_boot']:
                raise RuntimeError('ABSENT_SIDECARS_REQUIRED')
            count = len(boots(state))
            manager(['/usr/bin/systemctl', 'start', unit])
            wait(lambda: len(boots(state)) > count)
            failed = boots(state)[-1]
            checks['cold_boot_without_sidecars_fails_closed'] = failed.get('broker_error_code') == 'SUPERVISOR_UNAVAILABLE' and failed['checks'].get('cold_start_fences_actual_memberships') is False
            checks['cold_boot_does_not_create_native_sidecars'] = all(not Path(str(native)+suffix).exists() for suffix in ('-wal', '-shm'))
            checks['failed_cold_boot_restores_no_lease'] = failed['checks'].get('cold_start_has_no_restored_lease') is True
            metadata['expected_missing_sidecars_boot'] = failed
            # Operator-style explicit local bootstrap, no automatic repair by broker.
            owners.append(NativeOwner(native))
            checks['native_owner_creates_sidecars_with_worker_ownership'] = all(
                Path(str(native)+suffix).stat().st_uid == 65534 for suffix in ('-wal', '-shm'))
            manager(['/usr/bin/systemctl', 'reset-failed', unit, context['unit']+'.socket'])
            manager(['/usr/bin/systemctl', 'start', unit])
            checks['broker_serves_after_explicit_native_bootstrap'] = request(config, 'snapshot', account='fixture').get('status') == 'ok'
            checks['native_owner_can_close_after_bootstrap'] = owners[-1].close()
            result = bound['exercise'](before_worker_crash=crash_broker,
                after_worker_recovery=recovered, require_publication=False, **context)
            metadata['boots_before_final_cleanup'] = boots(state)
            result.update(explicit_native_bootstrap=True, broker_sigkill_at='native_committed_awaiting_runtime',
                native_external_keepalive_during_financial_command=False, production_startup_orchestration=False)
            return result
        except Exception as error:
            metadata['failure_locations'] = [dict(file=Path(frame.filename).name,
                line=frame.lineno, function=frame.name) for frame in traceback.extract_tb(error.__traceback__)]
            metadata['boots_before_failure_cleanup'] = boots(state)
            raise
    try:
        status = host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
            prepare=prepare, exercise=exercise, writer_transform=lambda code: code,
            xray_transform=collector['xray_transform'], socket_group=65534, client_group=65534,
            scope='explicit_native_bootstrap_cold_broker_sigkill_bound_command_recovery'))
    finally:
        for owner in owners:
            owner.cleanup()
        fixture = bound['prepare'].__globals__['FIXTURE']
        if fixture is not None:
            root = fixture.root
            fixture.doCleanups()
            result = json.loads(args.report.read_text())
            result['bootstrap_diagnostics'] = metadata
            result['checks']['session_fixture_tree_removed'] = not root.exists()
            args.report.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
    raise SystemExit(status)
