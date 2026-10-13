"""Native writer hands WAL ownership to worker; broker pins read-only lifecycle."""
import argparse
import gc
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    args = parser.parse_args()
    if args.probe:
        config = json.loads(args.probe.read_text())
        diagnosis = runpy.run_path(str(Path(config['repository'])/'scripts/13ax-broker-diagnosis-lab.py'))
        raise SystemExit(diagnosis['probe'](args.probe))
    repository = Path(__file__).resolve().parents[1]
    host = runpy.run_path(str(repository/'scripts/13ag-broker-xray-sandbox-lab.py'))
    bound = runpy.run_path(str(repository/'scripts/13av-bound-worker-xray-lab.py'))
    collector = runpy.run_path(str(repository/'scripts/13au-worker-broker-xray-lab.py'))
    writer = None
    diagnostics = {}
    def prepare(config, module, original_writer, native_dir):
        global writer
        bound['prepare'](config, module, original_writer, native_dir)
        # Dispose backup-only connections before starting the actual native owner.
        gc.collect()
        for suffix in ('-wal', '-shm'):
            item = Path(config['native_db']+suffix)
            if item.exists():
                os.chown(item, 65534, 65534)
                item.chmod(0o640)
        code = '''import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
connection.execute('SELECT * FROM clients').fetchall()
print('READY', flush=True)
sys.stdin.readline()
connection.close()
print('CLOSED', flush=True)
'''
        writer = subprocess.Popen(['/usr/bin/python3', '-I', '-B', '-c', code, config['native_db']],
            user=65534, group=65534, extra_groups=[], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        import select
        if not select.select([writer.stdout], [], [], 5)[0] or writer.stdout.readline().strip() != 'READY':
            raise RuntimeError('DISPOSABLE_NATIVE_WRITER_NOT_READY')
    def exercise(**context):
        checks = context['checks']
        native = context['config']['native_db']
        before = {suffix: Path(native+suffix).stat().st_ino for suffix in ('-wal', '-shm')}
        writer.stdin.write('close\n')
        writer.stdin.flush()
        writer.wait(timeout=5)
        checks['native_writer_closed_before_worker_financial_command'] = writer.returncode == 0 and writer.stdout.readline().strip() == 'CLOSED'
        checks['readonly_broker_retains_same_wal_sidecars'] = all(
            Path(native+suffix).exists() and Path(native+suffix).stat().st_ino == inode
            for suffix, inode in before.items())
        try:
            result = bound['exercise'](require_publication=False, **context)
        finally:
            trace = context['state']/'diagnosis.jsonl'
            diagnostics['diagnostic_exceptions'] = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
        checks['no_native_sqlite_or_supervisor_failure'] = not any(
            record.get('sqlite_errorname') or record.get('code') in (
                'NATIVE_MAPPING_UNAVAILABLE', 'SUPERVISOR_UNAVAILABLE', 'FENCE_ENFORCEMENT_UNAVAILABLE')
            for record in diagnostics['diagnostic_exceptions'])
        result.update(external_native_keepalive_after_broker_start=False,
            native_owner_uid=65534, native_reader_persistent_read_transaction=False,
            fresh_actual_native_commit_proof=True, publication_required=False)
        return result
    try:
        status = host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
            prepare=prepare, exercise=exercise, writer_transform=lambda code: code,
            xray_transform=collector['xray_transform'], socket_group=65534, client_group=65534,
            scope='readonly_native_wal_connection_lifecycle_real_worker_commit'))
    finally:
        if writer is not None:
            if writer.poll() is None:
                writer.kill()
                writer.wait(timeout=3)
            for stream in (writer.stdin, writer.stdout, writer.stderr):
                stream.close()
        fixture = bound['prepare'].__globals__['FIXTURE']
        if fixture is not None:
            root = fixture.root
            fixture.doCleanups()
            result = json.loads(args.report.read_text())
            result.update(diagnostics)
            result['checks']['session_fixture_tree_removed'] = not root.exists()
            args.report.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
    raise SystemExit(status)
