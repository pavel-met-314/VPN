"""Explicit staged synthetic pilot coordinator. Not a production daemon."""

import argparse
import importlib.util
import json
import re
import subprocess
import time
from pathlib import Path


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--remote-directory', required=True)
    parser.add_argument('--ssh-key', type=Path, required=True)
    parser.add_argument('--execute-approved-pilot', action='store_true')
    args = parser.parse_args()
    folder = args.directory.resolve()
    remote = args.remote_directory
    if (not args.execute_approved_pilot or not folder.name.startswith('qa-enforcement-')
            or not re.fullmatch(r'/tmp/family-enforcement-[a-f0-9]{32}', remote)):
        raise ValueError('EXPLICIT_STAGED_PILOT_REQUIRED')
    scripts = Path(__file__).resolve().parent
    adapter_module = load('native_disable', scripts/'13l-pilot-disable.py')
    executor_module = load('quota_executor', scripts/'13k-quota-executor.py')
    panel_module = load('pilot_panel', scripts/'13a-pilot-panel.py')
    ssh = ['ssh','-i',str(args.ssh_key),'-o','StrictHostKeyChecking=yes',
           '-o','ConnectTimeout=5','-o','ServerAliveInterval=10','vpnadmin@2.26.9.208']

    def command(text):
        r = subprocess.run(ssh+[text],capture_output=True,text=True,timeout=20)
        if r.returncode:
            raise RuntimeError('REMOTE_COMMAND_FAILED')
        return r.stdout

    def evidence(action):
        return json.loads(command(f'python3 {remote}/13l-remote-probe.py {action}'))

    def generation():
        state = evidence('state')
        if int(time.time()*1000)-state['time_ms'] > 5000:
            raise RuntimeError('GUARDIAN_GENERATION_STALE')
        core = state['core']
        return f"{core['pid']}:{core['start_ticks']}"

    def restart():
        state = evidence('state')['core']
        request = dict(email=adapter_module.EMAIL,expected_pid=state['pid'],
                       expected_ticks=state['start_ticks'])
        # Strictly controlled JSON keys/values; stdin avoids shell interpolation.
        body = json.dumps(request).encode()
        r = subprocess.run(ssh+[f'umask 077; cat > {remote}/quota-restart.json.tmp; '
                                f'mv {remote}/quota-restart.json.tmp {remote}/quota-restart.json'],
                           input=body,capture_output=True,timeout=15)
        if r.returncode:
            raise RuntimeError('RESTART_REQUEST_FAILED')
        old = f"{state['pid']}:{state['start_ticks']}"
        deadline = time.monotonic()+20
        while time.monotonic() < deadline:
            try:
                if generation()!=old:
                    return
            except (RuntimeError, ValueError, subprocess.SubprocessError):
                pass
            time.sleep(1)
        raise RuntimeError('RESTART_NOT_CONFIRMED')

    panel = panel_module.Panel(folder/'private')
    adapter = adapter_module.PilotAdapter(panel,generation=generation,
                                         restart=restart,probe=evidence)
    executor = executor_module.Executor(folder/'private/intents.db')
    run = None
    output = (folder/'native-output.txt').open('w')
    result = {'status':'FAIL','confirmed':False}
    cleanup_errors = []
    try:
        client = adapter.client()
        if client['enable'] is not True:
            raise RuntimeError('PREPARED_ENABLED_SYNTHETIC_REQUIRED')
        state = evidence('state')
        if state['core']['splice_flags'] != ['XRAY_BUF_SPLICE=disable']:
            raise RuntimeError('TEMPORARY_SPLICE_REQUIRED')
        result['before_generation'] = generation()
        run = subprocess.Popen(ssh+[f'python3 {remote}/13l-run-source.py'],stdout=output,stderr=output)
        deadline = time.monotonic()+45
        while time.monotonic()<deadline:
            state = evidence('state')
            observer = state['observer']
            last = observer['last']
            age = int(time.time()*1000)-observer['time_ms']
            # Failed polls are not valid observations; track a separate valid time.
            if not last['issues']:
                valid_time = observer['time_ms']
            if 'valid_time' not in locals():
                valid_time = int(time.time()*1000)
            if int(time.time()*1000)-valid_time > 15000:
                executor.apply(adapter_module.EMAIL,folder.name,terminate=False,adapter=adapter)
                raise RuntimeError('ACCOUNTING_STALE_NOT_QUOTA_PASS')
            if last['period_used'] >= 2097152 and not last['issues'] and age<=15000:
                if generation()!=result['before_generation']:
                    raise RuntimeError('GENERATION_CHANGED_BEFORE_QUOTA')
                result['trigger'] = dict(used_bytes=last['period_used'],issues=[],
                    generation_stable=True,age_ms=age,time_ms=int(time.time()*1000))
                executor.apply(adapter_module.EMAIL,folder.name,terminate=True,adapter=adapter)
                result['confirmed']=True
                result['restart_confirmed_ms']=int(time.time()*1000)
                result['after_generation']=generation()
                result['new_connections']=[evidence(role) for role in ('primary','reserve')]
                break
            if run.poll() is not None:
                raise RuntimeError('TRANSFERS_ENDED_BEFORE_TRIGGER')
            time.sleep(1)
        else:
            raise RuntimeError('QUOTA_TRIGGER_TIMEOUT')
        if run.wait(timeout=100):
            raise RuntimeError('REMOTE_TRANSFER_RUN_FAILED')
        native = json.loads(command(f'cat {remote}/native-parallel-result.json'))
        result['requests']=native['requests']
        family = json.loads(command(f'python3 {remote}/verify-family.py'))
        result['family_preserved']=family['family_count']==10 and all(
            family.get(k) is True for k in ('family_records_preserved',
                                           'family_bindings_preserved','primary_config_preserved'))
        adapter_module.verify_result(result)
        result['status']='PASS'
    except Exception as error:
        result['error_type']=type(error).__name__
        # Only deliberately constant exception labels can be included.
        label=str(error)
        if re.fullmatch('[A-Z_]+',label): result['reason']=label
    finally:
        if run is not None and run.poll() is None:
            try: run.wait(timeout=110)
            except subprocess.TimeoutExpired:
                run.terminate();run.wait(timeout=5)
                cleanup_errors.append('REMOTE_CHILD_STATE_UNCONFIRMED')
        for name, text in (
            ('snapshot', f'touch {remote}/snapshot-final.txt'),
            ('disable', None), ('routing', None),
            ('observer', f'touch {remote}/stop-observer.txt'),
            ('splice', f'printf RESTORE_SPLICE > {remote}/restore-splice.txt')):
            try:
                if name in ('disable','routing'):
                    script='control.py' if name=='disable' else 'route-control.py'
                    action='cleanup' if name=='disable' else 'restore'
                    subprocess.run(['python',str(folder/script),action],check=True,
                                   capture_output=True,timeout=90)
                else:
                    command(text)
                if name=='snapshot': time.sleep(2)
            except Exception:
                cleanup_errors.append(name)
        executor.close(); output.close()
        result['cleanup_errors']=cleanup_errors
        result['rollback_verified']=False  # Final health/fingerprints must be checked separately.
        if cleanup_errors: result['status']='FAIL'
        (folder/'enforcement-result.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(dict(status=result['status'],cleanup_errors=cleanup_errors,
                         rollback_verified=False)))
    return 0 if result['status']=='PASS' else 1


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print('ENFORCEMENT_RUNNER_STOPPED: '+type(error).__name__)
        raise SystemExit(1)
