"""Install only the new user02 shadow observer. Never restart working VPN."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time

import yaml

FILES = {'app/__init__.py','app/quota_shadow_worker.py','app/quota_collector.py',
         'app/quota_runtime_adapters.py','app/quota_runtime.py','app/quota_store.py',
         'app/quota_gate.py','app/xui_db.py','app/client_bindings.py','app/vless.py',
         'family-quota-shadow-user02.service'}
CODE=Path('/opt/family-quota-shadow-user02')
DATA=Path('/var/lib/family-quota-shadow-user02')
CONFIG=Path('/etc/family-quota-shadow-user02.json')
UNIT=Path('/etc/systemd/system/family-quota-shadow-user02.service')
SERVICE=UNIT.name


def command(*args):
    result=subprocess.run(args,capture_output=True,timeout=15)
    if result.returncode:
        raise RuntimeError('SHADOW_SERVICE_COMMAND_FAILED')


def package_files(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
        raise ValueError('PACKAGE_HASH_MISMATCH')
    contents={}
    with tarfile.open(path,'r:gz') as archive:
        members=archive.getmembers()
        if len(members)!=len(FILES) or {m.name for m in members}!=FILES:
            raise ValueError('PACKAGE_CONTENTS_INVALID')
        for member in members:
            if not member.isfile() or member.size>512*1024:
                raise ValueError('PACKAGE_MEMBER_INVALID')
            contents[member.name]=archive.extractfile(member).read()
    return contents


def wait_ready():
    command('/bin/systemctl','start',SERVICE)
    deadline=time.monotonic()+35
    while time.monotonic()<deadline:
        summary_path=DATA/'summary.json'
        if summary_path.exists():
            summary=json.loads(summary_path.read_text())
            if (summary.get('mode')=='shadow' and summary.get('observation_issue') is None
                    and summary['revision']>=3
                    and int(time.time()*1000)-summary['valid_at']<10000):
                command('/bin/systemctl','is-active','--quiet',SERVICE)
                command('/bin/systemctl','enable',SERVICE)
                return dict(status='PASS',mode='shadow',account='user02',
                            samples_confirmed=True,revision=summary['revision'],
                            quality=summary['quality'],working_vpn_changes=False)
        time.sleep(1)
    raise RuntimeError('FRESH_SHADOW_SAMPLES_UNAVAILABLE')


def install(package, digest, *, resume=False):
    if resume:
        if os.geteuid()!=0 or any(not p.exists() or p.is_symlink() for p in (CODE,DATA,CONFIG,UNIT)):
            raise ValueError('EXISTING_INSTALL_REQUIRED')
        contents=package_files(package,digest)
        for name,data in contents.items():
            target=UNIT if name==SERVICE else CODE/name
            if target.is_symlink() or target.stat().st_uid!=0 or target.read_bytes()!=data:
                raise ValueError('INSTALLED_CODE_DRIFT')
        config=json.loads(CONFIG.read_text())
        if config.get('account')!='user02' or config.get('directory')!=str(DATA):
            raise ValueError('CONFIG_DRIFT')
        try:
            return wait_ready()
        except Exception:
            subprocess.run(['/bin/systemctl','stop',SERVICE],capture_output=True,timeout=15)
            subprocess.run(['/bin/systemctl','disable',SERVICE],capture_output=True,timeout=15)
            raise
    if os.geteuid()!=0 or any(p.exists() or p.is_symlink() for p in (CODE,DATA,CONFIG,UNIT)):
        raise ValueError('EXCLUSIVE_INSTALL_REQUIRED')
    contents=package_files(package,digest)
    raw=yaml.safe_load(Path('/etc/family-portal/config.yaml').read_text())
    users=[u for u in raw['users'] if u['username']=='user02']
    if len(users)!=1:
        raise ValueError('PILOT_ACCOUNT_UNAVAILABLE')
    generated=json.loads(Path('/usr/local/x-ui/bin/config.json').read_text())
    endpoints=[i for i in generated['inbounds'] if i.get('tag')==generated['api']['tag']]
    if len(endpoints)!=1:
        raise ValueError('API_AMBIGUOUS')
    address=ipaddress.ip_address(endpoints[0]['listen'])
    port=endpoints[0]['port']
    if not address.is_loopback or type(port) is not int or not 1<=port<=65535:
        raise ValueError('LOOPBACK_REQUIRED')
    config=dict(account='user02',email=users[0]['client_email'],node='current-vps',
        binary='/usr/local/x-ui/bin/xray-linux-amd64',xui_db='/etc/x-ui/x-ui.db',
        directory=str(DATA),server=(f'[{address}]' if address.version==6 else str(address))+f':{port}')
    os.umask(0o077)
    CODE.mkdir(mode=0o755)
    (CODE/'app').mkdir(mode=0o755)
    DATA.mkdir(mode=0o700)
    for name,data in contents.items():
        destination=UNIT if name==SERVICE else CODE/name
        with destination.open('xb') as handle:
            handle.write(data)
        destination.chmod(0o644)
    with CONFIG.open('x') as handle:
        json.dump(config,handle)
    CONFIG.chmod(0o600)
    introduced=True
    try:
        command('/bin/systemctl','daemon-reload')
        return wait_ready()
    except Exception:
        if introduced:
            subprocess.run(['/bin/systemctl','stop',SERVICE],capture_output=True,timeout=15)
            subprocess.run(['/bin/systemctl','disable',SERVICE],capture_output=True,timeout=15)
        # New files/evidence remain for diagnosis. Backups are never removed.
        raise


if __name__=='__main__':
    try:
        parser=argparse.ArgumentParser()
        parser.add_argument('--package',type=Path,required=True)
        parser.add_argument('--sha256',required=True)
        parser.add_argument('--resume',action='store_true')
        args=parser.parse_args()
        result=install(args.package,args.sha256,resume=args.resume)
        print(json.dumps(result,sort_keys=True))
    except Exception:
        print(json.dumps(dict(status='FAIL',reason='SHADOW_INSTALL_UNAVAILABLE',working_vpn_changes=False)))
        raise SystemExit(1)
