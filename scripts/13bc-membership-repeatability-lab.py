"""Repeat real removals and reproduce disposable shutdown cancellation."""
import argparse
import inspect
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]


def instrument(module, config):
    base = runpy.run_path(str(Path(config['repo'])/'scripts/13bb-live-membership-deadline-lab.py'))
    base['instrument'](module, config)
    state = Path(config['state'])
    lock = threading.Lock()
    def record(kind, **values):
        with lock, (state/'diagnostics.jsonl').open('a') as output:
            output.write(json.dumps(dict(kind=kind, monotonic=time.monotonic(), **values))+'\n')
    broker_file = module['Broker'].publish_observation.__code__.co_filename
    def trace(frame, event, arg):
        if frame.f_code.co_filename != broker_file:
            return None
        if event == 'exception':
            error = arg[1]
            if isinstance(error, module['Unavailable']):
                record('unavailable', function=frame.f_code.co_name, code=error.code)
                if frame.f_code.co_name == 'bounded_command':
                    for value in frame.f_locals.values():
                        if isinstance(value, original_popen) and value.returncode is not None:
                            record('rpc_process_exit', function='bounded_command', returncode=value.returncode)
            elif isinstance(error, subprocess.CalledProcessError):
                record('rpc_process_exit', function=frame.f_code.co_name, returncode=error.returncode)
        frame.f_trace_lines = False
        return trace
    sys.settrace(trace)
    threading.settrace(trace)
    original_remove = module['XrayApi'].remove
    original_popen = subprocess.Popen
    removed = set()
    paused = False
    def remove(self, tag, email, *, deadline):
        value = original_remove(self, tag, email, deadline=deadline)
        if (state/'race-armed').exists():
            removed.add(tag)
        return value
    def popen(argv, *args, **kwargs):
        nonlocal paused
        child = original_popen(argv, *args, **kwargs)
        if (config['race'] and not paused and removed == {'one', 'two'}
                and isinstance(argv, list) and argv[0] == config['binary'] and 'inbounduser' in argv):
            # Stop ONLY this disposable real CLI subprocess, never Xray or a live service.
            paused = True
            os.kill(child.pid, signal.SIGSTOP)
            record('post_removal_cli_paused', pid=child.pid)
            (state/'race-ready').touch()
        return child
    module['XrayApi'].remove = remove
    subprocess.Popen = popen
    original_tick = module['Broker'].fence_tick
    last_fence = None
    def tick(self):
        nonlocal last_fence
        value = original_tick(self)
        if value == {'fixture': 'fenced'}:
            snapshot = self.snapshot('fixture')
            lease = self._leases.get('fixture')
            reason = snapshot['reason']
            if reason != last_fence:
                record('verified_fence', reason=reason,
                    observation_age_ms=self.clock()-lease['valid_at'] if lease else None)
                last_fence = reason
        if 'unavailable' in value.values():
            record('fence_unavailable')
            (state/'fence-failed').touch()
        return value
    module['Broker'].fence_tick = tick
    if config['race']:
        original_serve = module['UnixTransport'].serve
        def serve(self, *args, **kwargs):
            value = original_serve(self, *args, **kwargs)
            # Select the shutdown interleaving where the fence result reaches supervisor first.
            deadline = time.monotonic()+2
            while not (state/'fence-failed').exists() and time.monotonic() < deadline:
                time.sleep(.01)
            time.sleep(.05)
            return value
        module['UnixTransport'].serve = serve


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
    config.update(repo=str(ROOT), competing=COMPETING, race=RACE)
    base = runpy.run_path(str(ROOT/'scripts/13au-worker-broker-xray-lab.py'))
    base['prepare'](config, module, writer, native_dir)


def exercise(**context):
    base = runpy.run_path(str(ROOT/'scripts/13bb-live-membership-deadline-lab.py'))
    state, checks = context['state'], context['checks']
    if not RACE:
        result = base['exercise'](**context)
        # Leave the supervisor running for further real, complete enforcement cycles.
        time.sleep(0.6)
        events = [json.loads(line) for line in (state/'diagnostics.jsonl').read_text().splitlines()] if (state/'diagnostics.jsonl').exists() else []
        checks['no_enforcement_or_supervisor_failure_before_stop'] = not any(
            item['kind'] == 'fence_unavailable' or item.get('code') in (
                'SUPERVISOR_UNAVAILABLE', 'FENCE_ENFORCEMENT_UNAVAILABLE') for item in events)
        result['diagnostics_before_stop'] = events
        return result
    source = inspect.getsource(base['exercise'])
    source = source.replace("(state/'enforcement.json').unlink(missing_ok=True)",
        "(state/'enforcement.json').unlink(missing_ok=True)\n        (state/'race-armed').touch()")
    start = source.index('        removed_age = None')
    end = source.index('    finally:', start)
    source = source[:start]+'''        deadline = time.monotonic()+14
        while not (state/'race-ready').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        checks['real_post_removal_cli_paused'] = (state/'race-ready').exists()
        checks['proof_not_completed_at_stop'] = not (state/'enforcement.json').exists()
        age = time.time_ns()//1000000-observed
        stopped = subprocess.run(['/usr/bin/systemctl', 'stop', context['unit']+'.service'], capture_output=True, timeout=10)
        checks['disposable_service_stop_succeeded'] = stopped.returncode == 0
        if stopped.returncode == 0:
            (state/'race-stopped').touch()
        result = json.loads((state/'probe.json').read_text())
        events = [json.loads(line) for line in (state/'diagnostics.jsonl').read_text().splitlines()]
        checks['expected_supervisor_unavailable_reproduced'] = result.get('broker_error_code') == 'SUPERVISOR_UNAVAILABLE'
        checks['cancelled_rpc_child_exit_observed'] = any(item['kind'] == 'rpc_process_exit' and item['returncode'] < 0 for item in events)
        checks['fence_failure_propagation_observed'] = any(item.get('code') == 'FENCE_ENFORCEMENT_UNAVAILABLE' for item in events)
        # Preserve expected negative result separately; host still checks every cold-start assertion.
        expected = dict(result)
        result.pop('issue_type', None); result.pop('broker_error_code', None)
        (state/'probe.json').write_text(json.dumps(result))
        return dict(expected_negative_probe=expected, diagnostics=events, observation_age_at_stop_ms=age,
            production_failure_cause_proven=False, runtime_enable_implemented=False, existing_sessions_terminated=False)
'''+source[end:]
    namespace = dict(base['exercise'].__globals__)
    exec(source, namespace)
    return namespace['exercise'](**context)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for option in ('probe', 'archive', 'report'):
        parser.add_argument('--'+option, type=Path)
    parser.add_argument('--competing', action='store_true')
    parser.add_argument('--race', action='store_true')
    args = parser.parse_args()
    if args.probe:
        raise SystemExit(probe(args.probe))
    COMPETING, RACE = args.competing, args.race
    host = runpy.run_path(str(ROOT/'scripts/13ag-broker-xray-sandbox-lab.py'))
    original_command = host['command']
    def command(argv, timeout=10):
        if RACE and argv[:2] == ['/usr/bin/systemctl', 'stop']:
            argv = list(argv)
            for item in argv[2:]:
                if item.startswith('family-quota-xray-lab-') and item.endswith('.service'):
                    if (Path('/var/lib')/item.removesuffix('.service')/'race-stopped').exists():
                        argv.remove(item)
        return original_command(argv, timeout=timeout)
    host['run'].__globals__['command'] = command
    base = runpy.run_path(str(ROOT/'scripts/13au-worker-broker-xray-lab.py'))
    raise SystemExit(host['run'](args.archive, args.report, scenario=dict(path=Path(__file__).resolve(),
        writer_transform=lambda code: code, prepare=prepare, exercise=exercise,
        xray_transform=base['xray_transform'], socket_group=65534,
        scope='real_membership_repeatability_and_expected_shutdown_cancellation')))
