"""Independent bounded cleanup worker for a staged synthetic pilot."""

import argparse
import importlib.util
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--directory',type=Path,required=True)
    p.add_argument('--deadline-seconds',type=int,required=True)
    args=p.parse_args();folder=args.directory.resolve()
    if not re.fullmatch(r'/tmp/family-enforcement-[a-f0-9]{32}',str(folder)) or not 1<=args.deadline_seconds<=240:
        raise ValueError('FIXED_BOUNDED_PILOT_REQUIRED')
    deadline=time.monotonic()+args.deadline_seconds
    while time.monotonic()<deadline:
        if (folder/'enforcement-result.json').exists():break
        time.sleep(.5)
    if not (folder/'enforcement-result.json').exists() and (folder/'launch.json').exists():
        launch=json.loads((folder/'launch.json').read_text())
        proc=Path('/proc',str(launch['controller_pid']))
        try:
            ticks=(proc/'stat').read_text().rsplit(')',1)[1].split()[19]
            cmd=(proc/'cmdline').read_bytes().decode().split('\0')
            if ticks==launch['controller_ticks'] and str(folder/'13m-server-controller.py') in cmd:
                os.killpg(launch['controller_pid'],signal.SIGTERM)
        except (FileNotFoundError,ProcessLookupError):pass
    scripts=Path(__file__).resolve().parent
    panel=load('panel',scripts/'13a-pilot-panel.py').Panel(folder/'private')
    adapter=load('adapter',scripts/'13l-pilot-disable.py').PilotAdapter(
        panel,generation=lambda:'unused',restart=lambda:None,probe=lambda _: {})
    cleanup=load('cleanup',scripts/'13m-server-cleanup.py')
    rules=load('rules',scripts/'13j-routing-exception.py')
    completed_cleanup=False
    if (folder/'enforcement-result.json').exists():
        result=json.loads((folder/'enforcement-result.json').read_text())
        completed_cleanup=(result.get('cleanup_errors')==[]
                           and (folder/'stop-observer.txt').exists()
                           and (folder/'restore-splice.txt').exists())
    # Do not repeat panel calls while a successfully requested restore restart
    # is in progress. Independent final checks still decide rollback_verified.
    errors=[] if completed_cleanup else cleanup.cleanup(panel,folder,adapter,rules)
    # Independently verify guardian restoration; issuing markers is not PASS.
    restored=False
    for _ in range(120):
        try:
            state=json.loads((folder/'guardian-result.json').read_text())
            config=json.loads(Path('/usr/local/x-ui/bin/config.json').read_text())
            if state['status']=='RESTORED' and not any(
                    r.get('ruleTag')==rules.TAG for r in config.get('routing',{}).get('rules',[])):
                restored=True;break
        except (FileNotFoundError,ValueError,KeyError):pass
        time.sleep(1)
    checks=[]
    for script in ('finish-cleanup.py','verify-final.py'):
        try:
            subprocess.run(['python3',str(folder/script)],check=True,capture_output=True,timeout=15)
            checks.append(True)
        except Exception:checks.append(False)
    (folder/'watchdog-result.json').write_text(json.dumps(dict(
        rollback_verified=restored and all(checks) and not errors,
        errors=errors,guardian_restored=restored,checks=checks)))


if __name__=='__main__':
    try:main()
    except Exception as e:
        print('WATCHDOG_FAILED: '+type(e).__name__)
        raise SystemExit(1)
