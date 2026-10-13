"""Disposable local systemd activation/lifecycle lab with synthetic adapters."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import uuid


def probe(state, socket_path):
    import test_quota_composition as fixtures
    from app.quota_composition import _run_systemd_worker
    fixture = fixtures.CompositionTests()
    fixture.setUp()
    fixture.fixture.authorization.peer_uids = frozenset({0})
    checks = dict(manager_fd3_metadata=(os.environ.get('LISTEN_PID') == str(os.getpid())
                  and os.environ.get('LISTEN_FDS') == '1'), worker_uid=os.getuid() == 1000)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        _run_systemd_worker(fixture.composition, socket_path)
        checks['runtime_returned_cleanly'] = True
        checks['signal_handler_restored'] = signal.getsignal(signal.SIGTERM) == previous
        checks['command_completed_before_stop'] = fixture.composition.scheduler.worker.inbox.get('lab-command').state == 'completed'
        with fixture.ledger.fixture.store._connect() as conn:
            checks['one_financial_receipt'] = conn.execute('SELECT COUNT(*) FROM quota_policy_receipts').fetchone()[0] == 1
        checks['socket_inode_preserved_on_service_stop'] = socket_path.exists()
    finally:
        fixture.doCleanups()
        (state / 'probe.json').write_text(json.dumps(checks, sort_keys=True))


def command(argv):
    result = subprocess.run(argv, capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError('LAB_MANAGER_COMMAND_FAILED')
    return result.stdout.decode().strip()


def run(report):
    if os.geteuid() != 0:
        raise RuntimeError('LOCAL_ROOT_LAB_REQUIRED')
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / 'portal'), str(root / 'portal/tests')]
    from app.quota_transport import Command, Principal, SocketClient
    unit = 'family-quota-worker-lab-' + uuid.uuid4().hex
    checks = {}
    with tempfile.TemporaryDirectory(prefix='family-quota-worker-lab-', dir='/run') as temporary:
        directory = Path(temporary)
        directory.chmod(0o755)
        state = directory / 'state'
        state.mkdir(mode=0o700)
        os.chown(state, 1000, 1000)
        socket_path = directory / 'command.sock'
        try:
            command(['/usr/bin/systemd-run', '--quiet', '--collect', '--unit=' + unit,
                '--property=User=1000', '--property=Group=1000', '--property=Restart=no',
                '--property=NoNewPrivileges=yes', '--property=KillMode=control-group',
                '--property=TimeoutStopSec=15s', '--property=RuntimeMaxSec=40s',
                '--socket-property=ListenStream=' + str(socket_path),
                '--socket-property=SocketUser=1000', '--socket-property=SocketGroup=1000',
                '--socket-property=SocketMode=0660', '--socket-property=RemoveOnStop=yes',
                '--setenv=PYTHONPATH=' + str(root/'portal') + ':' + str(root/'portal/tests'),
                '/usr/bin/python3', '-B', str(Path(__file__).resolve()), '--probe',
                '--state', str(state), '--socket', str(socket_path)])
            inode = socket_path.stat().st_ino
            client = SocketClient(socket_path)
            request = Command('lab-command', 'alice', 'extend', Principal('portal_admin', 'owner'), 30).request()
            response = client.request(request)
            submit_status = response['status']
            submit_code = response.get('error', {}).get('code')
            # A definite pre-accept gate refusal may be retried in this lab;
            # lost/ambiguous responses are never automatically retried here.
            deadline = time.monotonic() + 3
            while response.get('error', {}).get('code') == 'WORKER_BUSY' and time.monotonic() < deadline:
                time.sleep(0.05)
                response = client.request(request)
            checks['manager_activated_socket_accepts_command'] = response['status'] == 'accepted'
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                response = client.request(dict(schema_version=1, operation='get', command_id='lab-command'))
                if response['status'] == 'completed':
                    break
                time.sleep(0.1)
            checks['actual_scheduler_completes_financial_command'] = response['status'] == 'completed'
            command(['/usr/bin/systemctl', 'stop', unit + '.service'])
            checks.update(json.loads((state/'probe.json').read_text()))
            checks['service_stop_keeps_manager_socket_inode'] = socket_path.stat().st_ino == inode
            command(['/usr/bin/systemctl', 'stop', unit + '.socket'])
            checks['socket_unit_stop_removes_only_lab_socket'] = not socket_path.exists()
        finally:
            subprocess.run(['/usr/bin/systemctl', 'stop', unit + '.service', unit + '.socket'],
                           capture_output=True, timeout=20)
    checks['temporary_tree_cleaned'] = not directory.exists()
    result = dict(checks=checks, first_submit_status=submit_status, first_submit_code=submit_code,
                  synthetic_broker_and_runtime=True, production_units_changed=False,
                  worker_uid=1000, manager='local_systemd')
    report.write_text(json.dumps(result, indent=2) + '\n')
    if not all(checks.values()):
        raise RuntimeError('LAB_CHECK_FAILED')
    print(json.dumps(dict(checks=len(checks), ok=True)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--state', type=Path)
    parser.add_argument('--socket', type=Path)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.probe:
        probe(args.state, args.socket)
    else:
        run(args.report.resolve())
