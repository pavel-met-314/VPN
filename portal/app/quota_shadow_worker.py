"""Read-only VPN observer for one explicitly selected account; separate ledger."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import time
import uuid

from app.quota_collector import QuotaCollector, StatsReader
from app.quota_gate import WorkerGate
from app.quota_runtime_adapters import LinuxReader, XrayReadApi, _bounded_process, read_bounded
from app.quota_store import QuotaStore
from app.xui_db import XuiDatabase


def core_generation(binary: Path) -> str:
    parent = _bounded_process(['/bin/systemctl','show','x-ui','--property=MainPID','--value'],
                              timeout=2,limit=128).strip()
    if not parent.isascii() or not parent.isdigit() or int(parent)<=0:
        raise ValueError('CORE_UNAVAILABLE')
    children=set()
    for task in Path('/proc',parent,'task').glob('*/children'):
        children.update(read_bounded(task,65536).decode('ascii').split())
    identity=binary.stat()
    candidates=[]
    for child in children:
        if not child.isascii() or not child.isdigit():
            raise ValueError('INVALID_CHILD')
        try:
            exe=Path('/proc',child,'exe').stat()
            if (exe.st_dev,exe.st_ino)==(identity.st_dev,identity.st_ino):
                candidates.append(int(child))
        except FileNotFoundError:
            continue
    if len(candidates)!=1:
        raise ValueError('CORE_AMBIGUOUS')
    return LinuxReader().generation(candidates[0],binary)


def bootstrap(*, store, account, email, node, xui, generation, stats, clock, monotonic):
    try:
        store.snapshot(account,clock())
        return
    except LookupError:
        pass
    before=generation()
    native=xui.get_client_traffic(email)
    if native is None:
        raise ValueError('NATIVE_UNAVAILABLE')
    legacy_ms=clock()
    deadline=monotonic()+4
    counters=stats(email,deadline=deadline)
    if generation()!=before or monotonic()>=deadline:
        raise ValueError('GENERATION_UNSTABLE')
    raw_ms=clock()
    store.migrate('shadow-baseline:'+account,account=account,node=node,
        period='shadow-initial',generation=before,legacy_bytes=native.used,
        limit_bytes=native.total_limit,counters=counters,
        legacy_read_ms=legacy_ms,raw_read_ms=raw_ms)


def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,required=True)
    args=parser.parse_args(argv)
    config=json.loads(read_bounded(args.config,16384))
    if (set(config)!={'account','email','node','binary','server','xui_db','directory'}
            or config['account']!='user02' or config['node']!='current-vps'
            or config['binary']!='/usr/local/x-ui/bin/xray-linux-amd64'
            or config['xui_db']!='/etc/x-ui/x-ui.db'
            or config['directory']!='/var/lib/family-quota-shadow-user02'
            or not isinstance(config['email'],str) or not config['email']):
        raise ValueError('INVALID_SHADOW_CONFIGURATION')
    directory=Path(config['directory'])
    if not directory.is_dir() or directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_DIRECTORY_REQUIRED')
    for name in ('shadow.db','worker.lock','summary.json'):
        if (directory/name).is_symlink():
            raise ValueError('SYMLINK_REJECTED')
    os.umask(0o077)
    gate=WorkerGate(directory/'worker.lock')
    store=QuotaStore(directory/'shadow.db',gate=gate)
    binary=Path(config['binary'])
    generation=lambda:core_generation(binary)
    clock=lambda:int(time.time()*1000)
    api=XrayReadApi(binary=binary,server=config['server'])
    stats=StatsReader(api)
    with gate.hold():
        bootstrap(store=store,account=config['account'],email=config['email'],node=config['node'],
            xui=XuiDatabase(Path(config['xui_db'])),generation=generation,stats=stats,
            clock=clock,monotonic=time.monotonic)
    collector=QuotaCollector(store=store,gate=gate,accounts={config['account']:config['email']},
        node=config['node'],generation_reader=generation,stats_reader=stats,clock=clock)
    stopped=False
    def stop(*_):
        nonlocal stopped
        stopped=True
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    while not stopped:
        started=time.monotonic()
        result=collector.poll(uuid.uuid4().hex)[config['account']]
        # Keep only safe accounting metadata, never email or credentials.
        summary={key:result[key] for key in ('used_bytes','limit_bytes','valid_at','attempt_at',
            'revision','quality','gaps','blocked_reasons','observation_issue')}
        summary['mode']='shadow'
        temp=directory/'summary.tmp'
        with temp.open('w') as stream:
            json.dump(summary,stream,sort_keys=True)
        temp.replace(directory/'summary.json')
        while not stopped and time.monotonic()-started<5:
            time.sleep(0.2)
    return 0


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except Exception:
        print('SHADOW_WORKER_UNAVAILABLE',flush=True)
        raise SystemExit(1)
