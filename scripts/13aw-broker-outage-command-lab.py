"""Actual broker outage during bound worker awaiting-runtime; disposable only."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys
import time
import traceback


ORIGINAL_BROKER_PID = None
OUTAGE_METADATA = {}


def outage(**context):
    global ORIGINAL_BROKER_PID
    root, checks, manager, dbrow = (context[k] for k in ('root', 'checks', 'manager', 'dbrow'))
    broker_unit = context['unit']+'.service'
    if not broker_unit.startswith('family-quota-xray-lab-') or '/' in broker_unit:
        raise RuntimeError('DISPOSABLE_BROKER_UNIT_REQUIRED')
    worker_unit = context['worker_unit']+'.service'
    old_phase = context['state']/'probe.json'
    if old_phase.exists():
        OUTAGE_METADATA['broker_phase_before_injection'] = json.loads(old_phase.read_text())
    manager(['/usr/bin/systemctl', 'reset-failed', broker_unit, context['unit']+'.socket'])
    manager(['/usr/bin/systemctl', 'start', broker_unit])
    ORIGINAL_BROKER_PID = manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', broker_unit])
    if ORIGINAL_BROKER_PID == '0':
        raise RuntimeError('LIVE_TEST_BROKER_REQUIRED')
    worker_pid = manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', worker_unit])
    gate_inode = (root/'ipc/worker.lock').stat().st_ino
    owner_inode = (root/'ipc/worker-owner.lock').stat().st_ino
    started = time.monotonic()
    manager(['/usr/bin/systemctl', 'kill', '--kill-whom=main', '--signal=STOP', broker_unit])
    try:
        checks['actual_broker_process_stopped_for_outage'] = manager(
            ['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', broker_unit]) == ORIGINAL_BROKER_PID and any(
                line.startswith('State:') and line.split()[1] in ('T', 't')
                for line in Path('/proc', ORIGINAL_BROKER_PID, 'status').read_text().splitlines())
        # Remove the finance-only lab pause: actual executor now attempts proof.
        (root/'data/pause-finance').unlink()
        deadline = started+14
        while time.monotonic() < deadline and not (root/'data/runtime-unavailable.json').exists():
            time.sleep(0.05)
        (root/'data/pause-finance').write_bytes(b'pause')
        if not (root/'data/runtime-unavailable.json').exists():
            raise RuntimeError('ACTUAL_RUNTIME_FAILURE_NOT_OBSERVED')
        observed = json.loads((root/'data/runtime-unavailable.json').read_text())
        checks['actual_runtime_verifier_rejects_broker_outage'] = observed == {
            'verified': False, 'reason': 'RUNTIME_UNAVAILABLE_OR_DRIFT'}
        checks['outage_keeps_command_awaiting_runtime'] = dbrow(root/'data/quota.db',
            "SELECT state FROM commands WHERE id='bound-native-commit-command'") == ('awaiting_runtime',)
        checks['outage_creates_no_financial_receipt'] = dbrow(root/'data/bot.db', 'SELECT COUNT(*) FROM quota_policy_receipts') == (0,)
        checks['outage_does_not_repeat_native_extension'] = dbrow(root/'data/xui.db', 'SELECT expiry_time,enable FROM clients') == (9_000_000_000_000+30*86400000, 0)
        checks['outage_preserves_worker_session_identity'] = (
            manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', worker_unit]) == worker_pid
            and (root/'ipc/worker.lock').stat().st_ino == gate_inode
            and (root/'ipc/worker-owner.lock').stat().st_ino == owner_inode)
        # Actual portal session/socket replay sees the same pending command.
        output = manager(['/usr/bin/python3', '-B', str(Path(context['config']['repository'])/'scripts/13av-bound-worker-xray-lab.py'),
            '--portal', 'submit', '--root', str(root)])
        pending = json.loads(output)
        checks['portal_replay_during_outage_stays_pending'] = pending['accepted'] and pending['replayed'] and pending['state'] == 'executing'
        checks['outage_keeps_new_connections_denied'] = all(context['lab']['denied'](
            port, context['echo_port'], context['seed']['uuid']) for port in context['ports'])
    finally:
        # Always resume the disposable broker, including failed assertions/timeouts.
        subprocess.run(['/usr/bin/systemctl', 'kill', '--kill-whom=main', '--signal=CONT', broker_unit],
            capture_output=True, timeout=10)
    manager(['/usr/bin/systemctl', 'stop', broker_unit])
    previous = json.loads((context['state']/'probe.json').read_text())
    OUTAGE_METADATA['broker_phase_after_injection'] = previous
    checks['injected_broker_process_reaped_before_restart'] = not Path('/proc', ORIGINAL_BROKER_PID).exists()
    manager(['/usr/bin/systemctl', 'reset-failed', broker_unit, context['unit']+'.socket'])
    OUTAGE_METADATA['outage_to_failed_proof_and_pending_check_seconds'] = round(time.monotonic()-started, 3)


def recovered(**context):
    checks, manager = context['checks'], context['manager']
    restarted_pid = manager(['/usr/bin/systemctl', 'show', '--property=MainPID', '--value', context['unit']+'.service'])
    checks['command_recovery_uses_restarted_actual_broker'] = restarted_pid not in ('0', ORIGINAL_BROKER_PID)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    args = parser.parse_args()
    if args.probe:
        config = json.loads(args.probe.read_text())
        base = runpy.run_path(str(Path(config['repository'])/'scripts/13au-worker-broker-xray-lab.py'))
        raise SystemExit(base['probe'](args.probe))
    repository = Path(__file__).resolve().parents[1]
    host = runpy.run_path(str(repository/'scripts/13ag-broker-xray-sandbox-lab.py'))
    bound = runpy.run_path(str(repository/'scripts/13av-bound-worker-xray-lab.py'))
    collector = runpy.run_path(str(repository/'scripts/13au-worker-broker-xray-lab.py'))
    def prepare(config, module, writer, native_dir):
        bound['prepare'](config, module, writer, native_dir)
        config['record_runtime_failures'] = True
        (Path(config['session_root'])/'bound.json').write_text(json.dumps(config))
    def exercise(**context):
        try:
            result = bound['exercise'](before_worker_crash=outage, after_worker_recovery=recovered,
                require_publication=False, **context)
        except Exception as error:
            # Location-only lab diagnostics; never dump raw responses/fixture identities.
            print(json.dumps({'issue_type': type(error).__name__, 'locations': [
                {'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                for frame in traceback.extract_tb(error.__traceback__)]}), file=sys.stderr)
            probe_result = context['state']/'probe.json'
            if probe_result.exists():
                print(json.dumps({'broker_phase': json.loads(probe_result.read_text())}), file=sys.stderr)
            raise
        result.update(broker_outage_at='awaiting_runtime',
            outage=OUTAGE_METADATA, scheduler_publication_required_in_this_scenario=False)
        return result
    try:
        status = host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
            prepare=prepare, exercise=exercise, writer_transform=lambda code: code,
            xray_transform=collector['xray_transform'], socket_group=65534, client_group=65534,
            scope='bound_worker_actual_broker_outage_awaiting_runtime_command_recovery'))
    finally:
        fixture = bound['prepare'].__globals__['FIXTURE']
        if fixture is not None:
            root = fixture.root
            fixture.doCleanups()
            result = json.loads(args.report.read_text())
            result['checks']['session_fixture_tree_removed'] = not root.exists()
            args.report.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
            if root.exists():
                raise RuntimeError('SESSION_FIXTURE_CLEANUP_FAILED')
    raise SystemExit(status)
