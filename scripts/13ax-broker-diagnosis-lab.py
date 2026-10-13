"""Exception-only tracing of unchanged broker in disposable full worker lab."""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import sys
import threading
import time
import traceback


DIAGNOSTICS = {}


def probe(path):
    config = json.loads(path.read_text())
    destination = Path(config['state']) / 'diagnosis.jsonl'
    lock = threading.Lock()
    original_run_path = runpy.run_path
    def traced_run_path(*arguments, **keywords):
        module = original_run_path(*arguments, **keywords)
        if 'NativeSnapshotReader' in module:
            original_reader = module['NativeSnapshotReader']
            class ObservedReader(original_reader):
                def __init__(self, **kwargs):
                    super().__init__(**kwargs)
                    self.latest = threading.local()
                def __call__(self, account, *, deadline):
                    value = super().__call__(account, deadline=deadline)
                    self.latest.value = value
                    return value
            module['NativeSnapshotReader'] = ObservedReader
        return module
    def trace(frame, event, argument):
        if Path(frame.f_code.co_filename).name != 'broker-code':
            return None
        frame.f_trace_lines = False
        if event == 'exception':
            exception = argument[1]
            code = getattr(exception, 'code', None)
            record = dict(pid=os.getpid(), monotonic=round(time.monotonic(), 6),
                          function=frame.f_code.co_name, line=frame.f_lineno,
                          issue_type=type(exception).__name__,
                          thread='fence' if threading.current_thread().name == 'quota-broker-fence' else 'request_or_startup')
            if isinstance(code, str) and re.fullmatch('[A-Z_]{1,80}', code):
                record['code'] = code
            if code in ('RUNTIME_DRIFT', 'DISABLE_NOT_VERIFIED') and frame.f_code.co_name == 'disable_new':
                before = frame.f_locals.get('before')
                adapter = frame.f_locals.get('self')
                after = getattr(adapter.snapshot_reader.latest, 'value', None)
                if isinstance(before, dict) and isinstance(after, dict):
                    record['native_policy_fields_changed'] = [key for key in before['policy']
                        if before['policy'][key] != after['policy'][key]]
                    record['native_roles_changed'] = before['roles'] != after['roles']
                    record['native_expiry_delta_ms'] = after['policy']['expiry']-before['policy']['expiry']
            if isinstance(exception, OSError):
                record['errno'] = exception.errno
            sqlite_name = getattr(exception, 'sqlite_errorname', None)
            if isinstance(sqlite_name, str) and re.fullmatch('SQLITE_[A-Z_]{1,80}', sqlite_name):
                record['sqlite_errorname'] = sqlite_name
                record['sqlite_errorcode'] = exception.sqlite_errorcode
                native = Path(config['native_db'])
                record['native_parent_mount_readonly'] = bool(os.statvfs(native.parent).f_flag & os.ST_RDONLY)
                record['native_files'] = {}
                for suffix in ('', '-wal', '-shm', '-journal'):
                    item = Path(str(native)+suffix)
                    if item.exists():
                        metadata = item.stat()
                        record['native_files'][suffix or 'db'] = dict(uid=metadata.st_uid,
                            mode=oct(metadata.st_mode & 0o777), size=metadata.st_size)
            if not isinstance(exception, (StopIteration, GeneratorExit, ProcessLookupError, FileExistsError, TimeoutError)):
                with lock, destination.open('a') as output:
                    output.write(json.dumps(record)+'\n')
        return trace
    base = runpy.run_path(str(Path(config['repository'])/'scripts/13au-worker-broker-xray-lab.py'))
    sys.settrace(trace)
    threading.settrace(trace)
    runpy.run_path = traced_run_path
    try:
        return base['probe'](path)
    finally:
        sys.settrace(None)
        threading.settrace(None)
        runpy.run_path = original_run_path


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    parser.add_argument('--native-wal', action='store_true')
    args = parser.parse_args()
    if args.probe:
        raise SystemExit(probe(args.probe))
    repository = Path(__file__).resolve().parents[1]
    host = runpy.run_path(str(repository/'scripts/13ag-broker-xray-sandbox-lab.py'))
    bound = runpy.run_path(str(repository/'scripts/13av-bound-worker-xray-lab.py'))
    collector = runpy.run_path(str(repository/'scripts/13au-worker-broker-xray-lab.py'))
    native_keepalive = None
    def prepare(config, module, writer, native_dir):
        global native_keepalive
        bound['prepare'](config, module, writer, native_dir)
        connection = sqlite3.connect(config['native_db'])
        DIAGNOSTICS['initial_native_journal_mode'] = connection.execute('PRAGMA journal_mode').fetchone()[0]
        if args.native_wal:
            DIAGNOSTICS['control_native_journal_mode'] = connection.execute('PRAGMA journal_mode=WAL').fetchone()[0]
            connection.execute('SELECT * FROM clients').fetchall()
            for suffix in ('-wal', '-shm'):
                item = Path(config['native_db']+suffix)
                os.chown(item, 65534, 65534)
                item.chmod(0o640)
            native_keepalive = connection
        else:
            connection.close()
        DIAGNOSTICS['native_wal_keepalive_control'] = args.native_wal
    def exercise(**context):
        try:
            result = bound['exercise'](require_publication=False, **context)
        except Exception as exception:
            DIAGNOSTICS['lab_failure_locations'] = [dict(file=Path(frame.filename).name,
                line=frame.lineno, function=frame.name) for frame in traceback.extract_tb(exception.__traceback__)]
            raise
        finally:
            diagnostic = context['state']/'diagnosis.jsonl'
            DIAGNOSTICS['diagnostic_exceptions'] = [json.loads(line) for line in diagnostic.read_text().splitlines()] if diagnostic.exists() else []
            phase = context['state']/'probe.json'
            DIAGNOSTICS['broker_phase_before_cleanup'] = json.loads(phase.read_text()) if phase.exists() else None
        result['no_broker_stop_injection'] = True
        result['trace_changes_broker_source'] = False
        return result
    try:
        status = host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
            prepare=prepare, exercise=exercise, writer_transform=lambda code: code,
            xray_transform=collector['xray_transform'], socket_group=65534, client_group=65534,
            scope='unchanged_broker_exception_diagnosis_without_STOP_injection'))
    finally:
        if native_keepalive is not None:
            native_keepalive.close()
        fixture = bound['prepare'].__globals__['FIXTURE']
        if fixture is not None:
            root = fixture.root
            fixture.doCleanups()
            result = json.loads(args.report.read_text())
            result.update(DIAGNOSTICS)
            result['checks']['session_fixture_tree_removed'] = not root.exists()
            args.report.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
            if root.exists():
                raise RuntimeError('SESSION_FIXTURE_CLEANUP_FAILED')
    raise SystemExit(status)
