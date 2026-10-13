"""Explicit launcher for prepared detached server-side synthetic pilot."""

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--directory',type=Path,required=True)
    p.add_argument('--launch-approved-pilot',action='store_true')
    args=p.parse_args();folder=args.directory.resolve()
    if (not args.launch_approved_pilot or os.name!='posix'
            or not re.fullmatch(r'/tmp/family-enforcement-[a-f0-9]{32}',str(folder))
            or folder.stat().st_uid!=os.getuid() or folder.stat().st_mode & 0o077):
        raise ValueError('EXPLICIT_PRIVATE_STAGED_PILOT_REQUIRED')
    required=('13m-server-controller.py','13m-watchdog.py','13m-server-cleanup.py','13m-detached.py',
              '13k-quota-executor.py','13l-pilot-disable.py','13a-pilot-panel.py',
              '13j-routing-exception.py','13l-run-source.py','13l-remote-probe.py',
              '13a-pilot-native.py','13j-controlled-source.py','finish-cleanup.py',
              'verify-family.py','verify-final.py','private/panel-session.json',
              'private/panel-cookies.txt','private/expected-rule.json',
              'private/template-before.json','source-plan.json','observer-state.json')
    for name in required:
        file=folder/name
        if file.is_symlink() or not file.is_file():raise ValueError('STAGED_FILE_REQUIRED')
    endpoint=urlsplit(json.loads((folder/'private/panel-session.json').read_text())['base'])
    if endpoint.scheme!='http' or endpoint.hostname!='127.0.0.1' or endpoint.port!=24025:
        raise ValueError('SERVER_LOCAL_PANEL_REQUIRED')
    if json.loads((folder/'observer-state.json').read_text())['status']!='STARTED':
        raise ValueError('OBSERVER_REQUIRED')
    spec=importlib.util.spec_from_file_location('detached',Path(__file__).with_name('13m-detached.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    m.launch(folder,[sys.executable,str(folder/'13m-server-controller.py'),'--directory',str(folder),
                     '--execute-approved-pilot'],
             [sys.executable,str(folder/'13m-watchdog.py'),'--directory',str(folder)],seconds=240)
    print('DETACHED_CONTROLLER_AND_WATCHDOG_STARTED')


if __name__=='__main__':
    try:main()
    except Exception as e:
        print('DETACHED_LAUNCH_STOPPED: '+type(e).__name__)
        raise SystemExit(1)
