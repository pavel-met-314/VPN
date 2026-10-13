"""Approved passive window: backup gate, separate service, no VPN mutations."""
import hashlib
import importlib.util
import json
import os
import pwd
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

folder=Path(__file__).resolve().parent
owner=pwd.getpwnam('vpnadmin')
unit=Path('/etc/systemd/system/family-quota-shadow.service')
code=Path('/opt/family-quota-shadow')
data=Path('/var/lib/family-quota-shadow')


def publish(name,value):
    path=folder/name
    temp=folder/(name+'.tmp')
    temp.write_text(json.dumps(value))
    os.chown(temp,owner.pw_uid,owner.pw_gid)
    temp.chmod(0o600)
    temp.replace(path)


def run(*args):
    return subprocess.check_output(args,text=True,stderr=subprocess.DEVNULL,timeout=20).strip()


def fingerprint():
    with sqlite3.connect('file:/etc/x-ui/x-ui.db?mode=ro',uri=True) as db:
        rows={table:db.execute('SELECT * FROM '+table+' ORDER BY 1').fetchall()
              for table in ('clients','client_inbounds','inbounds')}
    # Inbound aggregate traffic is expected to change; compare config separately.
    with sqlite3.connect('file:/etc/x-ui/x-ui.db?mode=ro',uri=True) as db:
        fields=[r[1] for r in db.execute('PRAGMA table_info(inbounds)')
                if r[1] not in ('up','down','last_traffic_reset_time')]
        rows['inbounds']=db.execute('SELECT '+','.join(fields)+' FROM inbounds ORDER BY id').fetchall()
    return hashlib.sha256(json.dumps(rows,sort_keys=True).encode()).hexdigest()


def worker():
    installed=False
    content=b''
    try:
        if any(p.exists() for p in (unit,code,data)):
            raise RuntimeError('TARGET_ALREADY_EXISTS')
        before=fingerprint()
        core_before=run('systemctl','show','x-ui','--property=MainPID','--value')
        spec=importlib.util.spec_from_file_location('backup',folder/'13a-pilot-backup.py')
        backup=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backup)
        report=backup.perform_backup(folder/'backup-result.json')
        publish('backup-result.json',report)
        publish('window-result.json',{'status':'WAITING_OFFSITE_VERIFICATION'})
        deadline=time.monotonic()+1800
        while time.monotonic()<deadline:
            marker=folder/'start-shadow.txt'
            if marker.exists() and marker.read_text().strip()==report['sha256']:
                break
            time.sleep(1)
        else:
            raise RuntimeError('OFFSITE_GATE_TIMEOUT')
        if any(p.exists() for p in (unit,code,data)):
            raise RuntimeError('TARGET_ALREADY_EXISTS')
        manifest=json.loads((folder/'manifest.json').read_text())
        blobs={name:(folder/name).read_bytes() for name in manifest}
        if any(hashlib.sha256(blobs[name]).hexdigest()!=digest for name,digest in manifest.items()):
            raise RuntimeError('STAGING_HASH_MISMATCH')
        code.mkdir(mode=0o700)
        data.mkdir(mode=0o700)
        for name in ('13f-quota-ledger.py','13g-quota-shadow.py'):
            path=code/name
            path.write_bytes(blobs[name]); path.chmod(0o600)
        content=blobs['family-quota-shadow.service']
        with unit.open('xb') as stream:
            stream.write(content)
        unit.chmod(0o644)
        installed=True
        run('systemd-analyze','verify',str(unit))
        run('systemctl','daemon-reload')
        run('systemctl','start','--no-block','family-quota-shadow')
        publish('window-result.json',{'status':'RUNNING','duration':900,'vpn_restart':False})
        deadline=time.monotonic()+970
        time.sleep(2)
        while time.monotonic()<deadline:
            summary=data/'summary.json'
            if summary.exists():
                publish('observer-summary.json',json.loads(summary.read_text()))
            state=run('systemctl','show','family-quota-shadow','--property=ActiveState','--value')
            if state not in ('active','activating'):
                break
            time.sleep(5)
        else:
            run('systemctl','stop','family-quota-shadow')
        result=run('systemctl','show','family-quota-shadow','--property=Result','--value')
        evidence=folder/'shadow-evidence.db'
        with sqlite3.connect('file:'+str(data/'shadow.db')+'?mode=ro',uri=True) as original:
            with sqlite3.connect(evidence) as target:
                original.backup(target)
        os.chown(evidence,owner.pw_uid,owner.pw_gid); evidence.chmod(0o600)
        publish('window-result.json',{'status':'COMPLETE','service_result':result,
            'records_preserved':fingerprint()==before,
            'xui_main_pid_preserved':run('systemctl','show','x-ui','--property=MainPID','--value')==core_before,
            'services_active':run('systemctl','is-active','x-ui','family-portal').splitlines(),
            'vpn_restart':False})
    except Exception as error:
        if installed:
            try:
                run('systemctl','stop','family-quota-shadow')
                if unit.read_bytes()==content:
                    unit.unlink(); run('systemctl','daemon-reload')
            except Exception:
                pass
        publish('window-result.json',{'status':'FAILED','error_type':type(error).__name__,
                                      'vpn_restart':False})


if __name__=='__main__':
    if os.geteuid()!=0 or not str(folder).startswith('/tmp/family-quota-shadow-'):
        raise SystemExit('ROOT_STAGING_REQUIRED')
    os.umask(0o077)
    if os.fork():
        print('DETACHED_SHADOW_WINDOW_STARTED',flush=True)
        raise SystemExit(0)
    os.setsid(); signal.signal(signal.SIGHUP,signal.SIG_IGN)
    with (folder/'root-worker.log').open('a') as log, open('/dev/null') as null:
        os.dup2(null.fileno(),0); os.dup2(log.fileno(),1); os.dup2(log.fileno(),2)
    worker()
