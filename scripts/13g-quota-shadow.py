"""Bounded, read-only Xray observer; writes only its separate shadow directory."""

import argparse
import importlib.util
import json
import os
import signal
import subprocess
import time
import uuid
from pathlib import Path

spec = importlib.util.spec_from_file_location('shadow_ledger',
    Path(__file__).with_name('13f-quota-ledger.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def command(*arguments: str) -> str:
    return subprocess.check_output(arguments, text=True, stderr=subprocess.DEVNULL, timeout=4)


def snapshot() -> tuple[str, int]:
    parent = command('systemctl', 'show', 'x-ui', '--property=MainPID', '--value').strip()
    if not parent.isdecimal() or parent == '0':
        raise RuntimeError('CORE_UNAVAILABLE')
    children = set()
    for path in Path('/proc', parent, 'task').glob('*/children'):
        try:
            children.update(path.read_text().split())
        except FileNotFoundError:
            continue
    cores = []
    for pid in children:
        try:
            if Path('/proc',pid,'exe').readlink().name.startswith('xray-linux'):
                ticks = Path('/proc',pid,'stat').read_text().rsplit(')',1)[1].split()[19]
                cores.append(pid+':'+ticks)
        except FileNotFoundError:
            continue
    if len(cores) != 1:
        raise RuntimeError('CORE_AMBIGUOUS')
    config = json.loads(Path('/usr/local/x-ui/bin/config.json').read_text())
    tag = config.get('api',{}).get('tag')
    endpoints = [i for i in config.get('inbounds',[]) if i.get('tag') == tag]
    if len(endpoints) != 1 or endpoints[0].get('listen') != '127.0.0.1':
        raise RuntimeError('LOCAL_API_REQUIRED')
    port = endpoints[0]['port']
    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError('INVALID_API_PORT')
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()+':'+cores[0], port


def parse_stats(raw: str, email: str) -> dict:
    prefix = 'user>>>'+email+'>>>traffic>>>'
    counters = {}
    for stat in json.loads(raw).get('stat',[]):
        name = stat.get('name','')
        if not name.startswith(prefix):
            continue
        direction = name[len(prefix):]
        value = stat.get('value',0)
        # CLI protobuf JSON may encode int64 as a decimal string.
        if isinstance(value,str) and value.isdecimal():
            value = int(value)
        if direction not in ('uplink','downlink') or direction in counters:
            raise ValueError('COUNTER_SHAPE_INVALID')
        if type(value) is not int or not 0 <= value <= 2**63-1:
            raise ValueError('COUNTER_VALUE_INVALID')
        counters[direction] = value
    return counters


def collect(ledger, binary: Path, node: str, email: str,
            read_snapshot=snapshot, run_command=command) -> dict:
    generation, counters, stable = 'unavailable', None, True
    try:
        generation, port = read_snapshot()
        raw = run_command(str(binary),'api','statsquery',f'--server=127.0.0.1:{port}',
                          '-pattern=user>>>'+email+'>>>','-reset=false')
        counters = parse_stats(raw,email)
        stable = (generation,port) == read_snapshot()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        counters = None
    return ledger.observe(str(time.time_ns())+':'+uuid.uuid4().hex,
                          node=node,email=email,generation=generation,
                          counters=counters,stable=stable)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--directory',type=Path,required=True)
    parser.add_argument('--node',default='current-vps')
    parser.add_argument('--duration',type=int,default=900)
    parser.add_argument('--interval',type=int,default=5)
    args = parser.parse_args()
    if os.name != 'posix' or os.geteuid() != 0:
        raise RuntimeError('LINUX_ROOT_OBSERVER_REQUIRED')
    if not 1 <= args.duration <= 900 or not 5 <= args.interval <= 60:
        raise ValueError('BOUNDED_WINDOW_REQUIRED')
    directory = args.directory.resolve()
    if directory != Path('/var/lib/family-quota-shadow'):
        raise ValueError('DEDICATED_DIRECTORY_REQUIRED')
    if not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_DIRECTORY_REQUIRED')
    binary = Path('/usr/local/x-ui/bin/xray-linux-amd64')
    os.umask(0o077)
    # One approved synthetic identity only; family identities cannot be selected.
    email = 'family-pilot-reserve'
    import fcntl
    with (directory/'observer.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name in ('shadow.db','summary.json'):
            if (directory/name).is_symlink():
                raise ValueError('SYMLINK_OUTPUT_REJECTED')
        ledger = module.Ledger(directory/'shadow.db')
        stopping = [False]
        def stop(*_):
            stopping[0] = True
        signal.signal(signal.SIGTERM,stop)
        signal.signal(signal.SIGINT,stop)
        started, polls, errors = time.monotonic(), 0, 0
        try:
            while not stopping[0] and time.monotonic()-started < args.duration:
                if (directory/'shadow.db').stat().st_size > 32*1024*1024:
                    raise RuntimeError('SHADOW_SIZE_LIMIT')
                result = collect(ledger,binary,args.node,email)
                polls += 1
                errors += bool(result['issues'])
                summary = {'time_ms':int(time.time()*1000),'polls':polls,
                           'polls_with_issues':errors,'last':result,'shadow_only':True}
                temporary = directory/'summary.tmp'
                with temporary.open('x') as output:
                    json.dump(summary,output)
                temporary.replace(directory/'summary.json')
                print(json.dumps({'poll':polls,'issues':result['issues']}),flush=True)
                deadline = min(started+args.duration,time.monotonic()+args.interval)
                while not stopping[0] and time.monotonic() < deadline:
                    time.sleep(min(0.2,deadline-time.monotonic()))
        finally:
            ledger.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('SHADOW_STOPPED: '+type(error).__name__,flush=True)
        raise SystemExit(1)
