"""Force an actual worker native commit between actual broker fence snapshots."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import threading
import time
import traceback


def probe(path):
    config = json.loads(path.read_text())
    root = Path(config['session_root'])
    original = runpy.run_path
    def instrument(*args, **kwargs):
        module = original(*args, **kwargs)
        if 'NativeSnapshotReader' in module:
            reader = module['NativeSnapshotReader']
            class CoordinatedReader(reader):
                def __call__(self, account, *, deadline):
                    value = super().__call__(account, deadline=deadline)
                    marker = root/'ipc/fence-native-snapshot-ready'
                    if (threading.current_thread().name == 'quota-broker-fence'
                            and (root/'data/native-commit-requested').exists()
                            and sys._getframe(2).f_code.co_name == '_snapshot'
                            and sys._getframe(3).f_code.co_name == 'disable_new'
                            and 'before' not in sys._getframe(3).f_locals
                            and not marker.exists()):
                        marker.write_bytes(b'ready')
                        marker.chmod(0o444)
                        until = min(deadline, time.monotonic()+1)
                        while time.monotonic() < until and not (root/'data/commit-seen').exists():
                            time.sleep(0.005)
                        (Path(config['state'])/'rendezvous.json').write_text(json.dumps(dict(
                            commit_seen=(root/'data/commit-seen').exists(),
                            callers=[sys._getframe(index).f_code.co_name for index in range(1, 5)])))
                    return value
            module['NativeSnapshotReader'] = CoordinatedReader
        return module
    diagnosis = original(str(Path(config['repository'])/'scripts/13ax-broker-diagnosis-lab.py'))
    runpy.run_path = instrument
    try:
        return diagnosis['probe'](path)
    finally:
        runpy.run_path = original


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
    keepalive = None
    diagnostics = {}
    def prepare(config, module, writer, native_dir):
        global keepalive
        bound['prepare'](config, module, writer, native_dir)
        root = Path(config['session_root'])
        keepalive = sqlite3.connect(config['native_db'])
        assert keepalive.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        keepalive.execute('SELECT * FROM clients').fetchall()
        for suffix in ('-wal', '-shm'):
            item = Path(config['native_db']+suffix)
            os.chown(item, 65534, 65534)
            item.chmod(0o640)
        # Change only the disposable worker copy; real XuiAdmin still commits.
        worker_copy = root/'worker.py'
        code = worker_copy.read_text()
        needle = '            result = super().apply_absolute_target(**kwargs)'
        assert code.count(needle) == 1
        replacement = '''            if not (root/'data/commit-seen').exists():
                (root/'data/native-commit-requested').write_bytes(b'requested')
                until = time.monotonic()+3
                while time.monotonic() < until and not (root/'ipc/fence-native-snapshot-ready').exists():
                    time.sleep(0.005)
                if not (root/'ipc/fence-native-snapshot-ready').exists():
                    raise RuntimeError('CONTROLLED_FENCE_RENDEZVOUS_FAILED')
            result = super().apply_absolute_target(**kwargs)'''
        worker_copy.write_text(code.replace(needle, replacement))
        worker_copy.chmod(0o444)
        fixture = bound['prepare'].__globals__['FIXTURE']
        fixture.value['code_sha256'] = hashlib.sha256(worker_copy.read_bytes()).hexdigest()
        fixture.save()
        os.chown(root/'authority.json', 0, 65534)
    def exercise(**context):
        try:
            result = bound['exercise'](require_publication=False, **context)
        except Exception as error:
            diagnostics['failure_locations'] = [dict(file=Path(frame.filename).name,
                function=frame.name, line=frame.lineno) for frame in traceback.extract_tb(error.__traceback__)]
            raise
        finally:
            trace = context['state']/'diagnosis.jsonl'
            diagnostics['diagnostic_exceptions'] = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
            rendezvous = context['state']/'rendezvous.json'
            diagnostics['rendezvous'] = json.loads(rendezvous.read_text()) if rendezvous.exists() else None
        records = diagnostics['diagnostic_exceptions']
        context['checks']['actual_native_commit_crossed_fence_snapshot_pair'] = any(
            item.get('code') == 'RUNTIME_DRIFT' and item.get('native_policy_fields_changed') == ['expiry']
            and item.get('native_expiry_delta_ms') == 30*86400000 for item in records)
        context['checks']['broker_survives_controlled_native_commit'] = not any(
            item.get('code') in ('SUPERVISOR_UNAVAILABLE', 'FENCE_ENFORCEMENT_UNAVAILABLE') for item in records)
        result.update(native_wal_fixture_keepalive=True, controlled_actual_commit=True,
                      proof_retry_deadline_renewed=False, publication_required=False)
        return result
    try:
        status = host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
            prepare=prepare, exercise=exercise, writer_transform=lambda code: code,
            xray_transform=collector['xray_transform'], socket_group=65534, client_group=65534,
            scope='bounded_fence_recovery_actual_native_commit_local_fixture'))
    finally:
        if keepalive is not None:
            keepalive.close()
        fixture = bound['prepare'].__globals__['FIXTURE']
        if fixture is not None:
            root = fixture.root
            fixture.doCleanups()
            result = json.loads(args.report.read_text())
            result.update(diagnostics)
            result['checks']['session_fixture_tree_removed'] = not root.exists()
            args.report.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
    raise SystemExit(status)
