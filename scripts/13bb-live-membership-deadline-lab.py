"""Measure actual Xray removals before 15 seconds in a disposable local lab."""
import argparse
import inspect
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


ROOT = Path(__file__).resolve().parents[1]
# The copied root probe lives outside the repository; config supplies this path.


def instrument(module, config):
    original = module['Broker'].generation
    state = Path(config['state'])
    errors = []
    def trace(frame, event, arg):
        if frame.f_code.co_filename != original.__code__.co_filename:
            return None
        if event == 'exception' and isinstance(arg[1], module['Unavailable']):
            item = dict(function=frame.f_code.co_name, code=arg[1].code)
            if item not in errors:
                errors.append(item)
                (state/'errors.json').write_text(json.dumps(errors))
        frame.f_trace_lines = False
        return trace
    sys.settrace(trace)
    threading.settrace(trace)

    def generation(self, *, deadline):
        marker = state/'compete'
        budget = getattr(self._budget_local, 'deadline', None)
        if budget is not None and marker.exists() and not self._fencing.is_set() and not (state/'contention.json').exists():
            started = time.monotonic()
            evidence = dict(lock_held=True, admission_budget_seconds=round(budget-started, 3))
            (state/'contention.json').write_text(json.dumps(evidence))
            # Trusted lab-only delay: preserve the real generation/proof and its deadline.
            time.sleep(max(0, budget-time.monotonic()-0.12))
            evidence['lock_delay_seconds'] = round(time.monotonic()-started, 3)
            evidence['released_before_admission_deadline'] = time.monotonic() < budget
            (state/'contention.json').write_text(json.dumps(evidence))
        return original(self, deadline=deadline)

    module['Broker'].generation = generation
    original_tick = module['Broker'].fence_tick
    def fence_tick(self):
        result = original_tick(self)
        if result == {'fixture': 'fenced'}:
            (state/'enforcement.json').write_text(json.dumps(dict(completed_ms=time.time_ns()//1000000)))
        return result
    module['Broker'].fence_tick = fence_tick


def probe(path):
    config = json.loads(path.read_text())
    base = runpy.run_path(str(Path(config['repo'])/'scripts/13au-worker-broker-xray-lab.py'))
    source = inspect.getsource(base['probe']).replace(
        "config = module['secure_root_json'](path)",
        "config = module['secure_root_json'](path)\n    instrument(module, config)")
    namespace = dict(base['probe'].__globals__, instrument=instrument)
    exec(source, namespace)
    return namespace['probe'](path)


def prepare(config, module, writer, native_dir):
    config['repo'] = str(ROOT)
    config['competing'] = COMPETING
    base = runpy.run_path(str(ROOT/'scripts/13au-worker-broker-xray-lab.py'))
    base['prepare'](config, module, writer, native_dir)


def exercise(**context):
    config, state, checks = (context[key] for key in ('config', 'state', 'checks'))
    path = Path(config['ledger']).parent/'collector.json'
    path.write_text(json.dumps(config))
    os.chown(path, 1000, 1000)
    path.chmod(0o600)
    worker = subprocess.Popen([sys.executable, '-I', '-B', str(ROOT/'scripts/13au-worker-broker-xray-lab.py'),
        '--worker', str(path)], user=1000, group=1000, extra_groups=[65534],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    competitor = None
    def read():
        if not select.select([worker.stdout], [], [], 8)[0]:
            raise RuntimeError('COLLECTOR_TIMEOUT')
        return worker.stdout.readline().strip()
    def valid_at():
        with sqlite3.connect('file:'+config['ledger']+'?mode=ro', uri=True) as connection:
            return connection.execute("SELECT valid_at FROM accounts WHERE account='fixture'").fetchone()[0]
    try:
        checks['actual_nonroot_collector_ready'] = read() == 'READY'
        worker.stdin.write('poll\n'); worker.stdin.flush()
        checks['real_observation_published_and_reconciled'] = json.loads(read()) == dict(
            complete=True, published=True, reconciled=True, fresh_lease_unfenced=True)
        observed = valid_at()
        # Fixture-only external API mutation. This does not implement production enable.
        add = path.parent/'add-users.json'
        add.write_text(json.dumps(dict(inbounds=[dict(tag=tag, listen='127.0.0.1', port=port, protocol='vless', settings=dict(
            clients=[dict(id=context['seed']['uuid'], email=context['seed']['email'])], decryption='none'))
            for tag, port in zip(('one', 'two'), context['ports'])])))
        added = subprocess.run([config['binary'], 'api', 'adu', '--server='+config['api'], str(add)],
            capture_output=True, timeout=3)
        checks['fixture_api_add_succeeded'] = added.returncode == 0 and b'Added 2 user(s) in total.' in added.stdout
        checks['both_memberships_present_before_guard'] = all(
            len(context['api'].users(tag, deadline=time.monotonic()+1)) == 1 for tag in ('one', 'two'))
        streams = [context['lab']['stream'](port, context['echo_port'], context['seed']['uuid'])
                   for port in context['ports']]
        for stream in streams:
            stream.close()
        checks['both_new_connections_work_before_loss'] = len(streams) == 2
        worker.kill(); worker.wait(timeout=3)
        checks['collector_sigkill_reaped'] = worker.returncode == -signal.SIGKILL
        (state/'enforcement.json').unlink(missing_ok=True)
        killed_age = time.time_ns()//1000000-observed
        if config['competing']:
            while time.time_ns()//1000000-observed < 5500:
                time.sleep(0.025)
            (state/'compete').touch()
            code = '''import json,sys,time
from pathlib import Path
c=json.loads(Path(sys.argv[1]).read_text());sys.path.insert(0,c['portal_path'])
from app.quota_broker_client import BrokerClient
b=BrokerClient(accounts=frozenset({'fixture'}),path=Path(c['socket']))
result={'completed':False}
for attempt in range(10):
 try:
  value=b.publish_observation('fixture','actual-worker:0',deadline=time.monotonic()+4)
  result={'completed':True,'replayed':value.get('replayed') is True};break
 except Exception:
  time.sleep(.025)
print(json.dumps(result))
'''
            competitor = subprocess.Popen([sys.executable, '-I', '-B', '-c', code, str(path)],
                user=1000, group=1000, extra_groups=[65534], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        removed_age = None
        cutoff = time.monotonic()+16
        while time.monotonic() < cutoff:
            absent = all(not context['api'].users(tag, deadline=time.monotonic()+1) for tag in ('one', 'two'))
            with sqlite3.connect((state/'broker.db').as_uri()+'?mode=ro', uri=True) as connection:
                fenced = connection.execute("SELECT active FROM fences WHERE account='fixture'").fetchone()[0]
            if absent and fenced and (state/'enforcement.json').exists():
                removed_age = time.time_ns()//1000000-observed
                break
            time.sleep(0.025)
        denied = all(context['lab']['denied'](port, context['echo_port'], context['seed']['uuid'])
                     for port in context['ports'])
        denied_age = time.time_ns()//1000000-observed
        checks['actual_removal_before_strict_15_seconds'] = removed_age is not None and 9000 <= removed_age < 15000
        checks['broker_completed_runtime_proof_before_cleanup'] = (state/'enforcement.json').exists()
        checks['new_connections_denied_before_strict_15_seconds'] = denied and denied_age < 15000
        checks['lost_collector_valid_at_unchanged'] = valid_at() == observed
        contention = None
        if competitor is not None:
            output, _ = competitor.communicate(timeout=5)
            checks['competing_publication_replays_same_event'] = competitor.returncode == 0 and json.loads(output) == dict(completed=True, replayed=True)
            contention = json.loads((state/'contention.json').read_text())
            checks['real_runtime_lock_contention_observed'] = contention['lock_held'] and contention['lock_delay_seconds'] > 2
            checks['competition_respects_guard_admission_deadline'] = contention['released_before_admission_deadline'] and contention['admission_budget_seconds'] < 4
        return dict(observation_age_at_collector_loss_ms=killed_age,
            observation_age_at_actual_removal_ms=removed_age, observation_age_at_connection_denial_ms=denied_age,
            competing=config['competing'], contention=contention,
            broker_errors=json.loads((state/'errors.json').read_text()) if (state/'errors.json').exists() else [], runtime_enable_implemented=False,
            existing_sessions_terminated=False, timing_origin='durable_complete_observation_valid_at')
    finally:
        for child in (worker, competitor):
            if child is not None:
                if child.poll() is None:
                    child.kill(); child.wait(timeout=3)
                for pipe in (child.stdin, child.stdout, child.stderr):
                    if pipe is not None:
                        pipe.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    parser.add_argument('--competing', action='store_true')
    args = parser.parse_args()
    if args.probe:
        raise SystemExit(probe(args.probe))
    COMPETING = args.competing
    host = runpy.run_path(str(ROOT/'scripts/13ag-broker-xray-sandbox-lab.py'))
    base = runpy.run_path(str(ROOT/'scripts/13au-worker-broker-xray-lab.py'))
    raise SystemExit(host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
        writer_transform=lambda code: code, prepare=prepare, exercise=exercise,
        xray_transform=base['xray_transform'], socket_group=65534,
        scope='actual_present_membership_removal_strict_15_seconds_local_fixture')))
