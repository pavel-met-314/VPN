"""Real local Xray/native WAL/Broker under transient systemd sandbox."""
import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid
import zipfile


def command(argv, timeout=10):
    return subprocess.run(argv, capture_output=True, timeout=timeout)


def probe(path):
    module = runpy.run_path(str(path.parent / 'broker-code'))
    config = module['secure_root_json'](path)
    result = dict(checks={})
    checks = result['checks']
    stop = threading.Event()
    guard = listener = None
    try:
        listener = module['activated_listener'](path=config['socket'], group_id=1000)
        checks['manager_socket_activation'] = listener.fileno() == 3
        fields = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
        checks['exact_capabilities_and_nnp'] = (int(fields['CapEff'], 16) == (1 << 2 | 1 << 19)
            and int(fields['CapBnd'], 16) == (1 << 2 | 1 << 19) and fields['NoNewPrivs'].strip() == '1')
        reader = module['LinuxProcessIdentity'](binary=Path(config['binary']))
        class Process:
            def generation(self, *, deadline):
                return reader.discover(config['parent_pid'])
            def old_gone(self, old, *, deadline):
                return reader.old_gone(old)
            def restart(self, *, deadline):
                raise AssertionError('LAB_RESTART_FORBIDDEN')
        api = module['XrayApi'](binary=Path(config['binary']), server=config['api'], capability=config['capability'])
        native = module['NativeSnapshotReader'](accounts=config['accounts'], db_path=Path(config['native_db']))
        bindings = {'fixture': {name: {key: value[key] for key in ('tag', 'email', 'uuid')}
                               for name, value in config['accounts']['fixture'].items()}}
        runtime = module['XrayRuntimeAdapter'](process=Process(), api=api, snapshot_reader=native, bindings=bindings)
        generation = runtime.generation(deadline=time.monotonic() + 4)
        policy = runtime.policy('fixture', deadline=time.monotonic() + 4)
        checks['native_disabled_wal_policy'] = policy['enable'] is False and Path(config['native_db'] + '-wal').exists()
        checks['both_runtime_users_present'] = set(runtime.memberships('fixture', deadline=time.monotonic() + 4).values()) == {'present'}
        source = SimpleNamespace(current=lambda account: dict(account=account, period='p', generation=generation,
            revision=1, valid_at=1000, attempt_at=1000, limit_bytes=100, reasons=['manual'], pending=True),
            target=lambda request: policy)
        journal = Path(config['state']) / 'broker.db'
        guard = module['acquire_journal'](journal)
        broker = module['Broker'](journal_path=journal, source=source, runtime=runtime,
                                accounts={'fixture': ('primary', 'reserve')}, clock=lambda: time.time_ns() // 1000000)
        request = dict(action_id='lab:1', account='fixture', period='p', intent_ids=[1],
                       operation='disable_new', target_hash=module['digest'](policy), old_generation=generation)
        broker.reserve(request, deadline=time.monotonic() + 4)
        checks['durable_action_replay_no_second_dispatch'] = broker.reserve(request, deadline=time.monotonic() + 4)['replayed'] is True
        proof = broker.get('lab:1', deadline=time.monotonic() + 4)
        checks['broker_complete_membership_proof'] = proof['new_connections']['new_connections_state_verified'] is True and set(proof['new_connections']['roles_checked'].values()) == {'absent'}
        checks['disable_does_not_claim_termination'] = 'termination' not in proof and proof['new_connections']['existing_sessions_terminated'] is False
        checks['generation_unchanged'] = runtime.generation(deadline=time.monotonic() + 4) == generation
        checks['native_policy_unchanged'] = runtime.policy('fixture', deadline=time.monotonic() + 4) == policy
        checks['cold_fence_reapplied'] = broker.fence_tick() == {'fixture': 'fenced'}
        checks['logical_fence_active'] = broker.snapshot('fixture')['fenced'] is True
        Path(config['state'], 'probe.json').write_text(json.dumps(result))
        service = module['BrokerSupervisor'](broker=broker,
            endpoint=module['Endpoint'](broker, worker_uid=1000, portal_uid=1001),
            socket_path=Path(config['socket']), group_id=1000, release=guard.close)
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        service.run(listener, stop)
        guard = None
        checks['supervisor_clean_stop'] = True
    except Exception as exc:
        result['issue_type'] = type(exc).__name__
        if isinstance(exc, module['Unavailable']):
            result['broker_error_code'] = exc.code
    finally:
        Path(config['state'], 'probe.json').write_text(json.dumps(result))
        if listener is not None:
            listener.close()
        if guard is not None:
            guard.close()
    return 0 if all(checks.values()) and 'issue_type' not in result else 1


def run(archive, report, *, scenario=None):
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('LOCAL_LINUX_ROOT_REQUIRED')
    if report.exists():
        raise SystemExit('NEW_REPORT_PATH_REQUIRED')
    root = Path(__file__).resolve().parents[1]
    helpers = {name: runpy.run_path(str(root / 'scripts' / name)) for name in
               ('13z-broker-linux-lab.py', '13ae-broker-root-boundary-lab.py', '13af-broker-systemd-lab.py')}
    lab = helpers['13z-broker-linux-lab.py']
    unit = 'family-quota-xray-lab-' + uuid.uuid4().hex
    state = Path('/var/lib') / unit
    result = dict(schema_version=1, scope='real_xray_native_wal_transient_broker_sandbox_injected_ledger',
                  status='failed', runtime_accepted=False, checks={},
                  source_sha256={name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in
                    ('scripts/13ag-broker-xray-sandbox-lab.py', 'scripts/family-quota-broker',
                     'scripts/13z-broker-linux-lab.py', 'scripts/13ae-broker-root-boundary-lab.py',
                     'scripts/13af-broker-systemd-lab.py', 'scripts/systemd/family-quota-broker.service')})
    if scenario is not None:
        result['scope'] = scenario.get('scope', 'real_xray_sandbox_native_fixture_reload_real_ledger_reconciliation')
        result['source_sha256']['scripts/' + scenario['path'].name] = hashlib.sha256(scenario['path'].read_bytes()).hexdigest()
    writer = echo = echo_thread = None
    connections = []
    started = False
    try:
        if state.exists():
            raise RuntimeError('FIXTURE_COLLISION')
        if hashlib.sha256(archive.read_bytes()).hexdigest() != lab['ARCHIVE_SHA']:
            raise RuntimeError('ARCHIVE_HASH_MISMATCH')
        with tempfile.TemporaryDirectory(prefix='family-quota-xray-sandbox-', dir='/var/lib') as name:
            sandbox = Path(name)
            sandbox.chmod(0o755)
            for source, destination in ((root / 'scripts/family-quota-broker', 'broker-code'),
                (scenario['path'] if scenario else Path(__file__), 'probe.py')):
                shutil.copyfile(source, sandbox / destination)
                (sandbox / destination).chmod(0o644)
            binary = sandbox / 'xray'
            with zipfile.ZipFile(archive) as package:
                binary.write_bytes(package.read('xray'))
            binary.chmod(0o755)
            binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
            if binary_hash != '402c34d5d537a48c858d6d227c1e660eda8bf8abe9d1258d54faa66b8b263b78':
                raise RuntimeError('BINARY_HASH_MISMATCH')
            result['binary_sha256'] = binary_hash
            seed = dict(email='fixture@example.invalid', uuid=str(uuid.uuid4()))
            ports = [lab['port']() for _ in range(3)]
            if len(set(ports)) != 3:
                raise RuntimeError('PORT_COLLISION')
            echo = lab['EchoServer'](('127.0.0.1', 0), lab['Echo'])
            echo_port = echo.server_address[1]
            echo_thread = threading.Thread(target=echo.serve_forever)
            echo_thread.start()
            xr_config = dict(log=dict(loglevel='none'), api=dict(tag='api', services=['HandlerService']),
                inbounds=[dict(tag='api-in', listen='127.0.0.1', port=ports[0], protocol='dokodemo-door',
                               settings=dict(address='127.0.0.1'))] + [
                    dict(tag=tag, listen='127.0.0.1', port=port, protocol='vless',
                         settings=dict(clients=[dict(id=seed['uuid'], email=seed['email'])], decryption='none'),
                         streamSettings=dict(network='tcp', security='none')) for tag, port in zip(('one','two'),ports[1:])],
                outbounds=[dict(tag='blocked', protocol='blackhole'), dict(tag='echo', protocol='freedom',
                    settings=dict(finalRules=[dict(action='allow', network='tcp', ip=['127.0.0.1/32'], port=str(echo_port)),dict(action='block',blockDelay='0')]))],
                routing=dict(rules=[dict(type='field', inboundTag=['api-in'], outboundTag='api'),
                    dict(type='field', inboundTag=['one','two'], ip=['127.0.0.1'], port=str(echo_port), outboundTag='echo')]))
            xr_path = sandbox / 'xray.json'
            if scenario is not None and 'xray_transform' in scenario:
                scenario['xray_transform'](xr_config)
            xr_path.write_text(json.dumps(xr_config))
            xr_path.chmod(0o644)
            native_dir = sandbox / 'native'
            native_dir.mkdir(mode=0o700)
            os.chown(native_dir,1000,1000)
            writer_code = helpers['13af-broker-systemd-lab.py']['WRITER'].replace(
                "child = subprocess.Popen(['/usr/bin/sleep','60'])",
                "child = subprocess.Popen([sys.argv[3],'run','-config',sys.argv[4]],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)")
            if scenario is not None:
                writer_code = scenario['writer_transform'](writer_code)
            writer = subprocess.Popen([sys.executable,'-I','-B','-c',writer_code,str(native_dir / 'xui.db'),json.dumps(seed),str(binary),str(xr_path)],
                user=1000,group=1000,extra_groups=[],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
            if not select.select([writer.stdout],[],[],5)[0] or writer.stdout.readline().strip() != 'READY':
                raise RuntimeError('WRITER_NOT_READY')
            module = runpy.run_path(str(root / 'scripts/family-quota-broker'))
            capability = dict(binary_sha256=binary_hash,rmu_confirmed=True,empty_users='omitted')
            api_server = '127.0.0.1:' + str(ports[0])
            api = module['XrayApi'](binary=binary,server=api_server,capability=capability)
            deadline = time.monotonic()+8
            while True:
                try:
                    api.tags(deadline=min(deadline,time.monotonic()+1));break
                except Exception:
                    if time.monotonic()>=deadline:raise RuntimeError('XRAY_NOT_READY')
                    time.sleep(0.05)
            for port in ports[1:]:
                connections.append(lab['stream'](port,echo_port,seed['uuid']))
            accounts = {'fixture':{role:dict(inbound_id=i,remark=tag,tag=tag,**seed)
                for i,(role,tag) in enumerate((('primary','one'),('reserve','two')),1)}}
            socket_path = sandbox / 'broker.sock'
            config_path = sandbox / 'probe.json'
            probe_config = dict(socket=str(socket_path),binary=str(binary),api=api_server,
                capability=capability,accounts=accounts,native_db=str(native_dir/'xui.db'),parent_pid=writer.pid,state=str(state))
            if scenario is not None:
                scenario['prepare'](probe_config, module, writer, native_dir)
                socket_path = Path(probe_config['socket'])
            config_path.write_text(json.dumps(probe_config))
            config_path.chmod(0o600)
            parser = configparser.ConfigParser(interpolation=None,strict=False);parser.optionxform=str
            parser.read(root/'scripts/systemd/family-quota-broker.service',encoding='utf-8-sig')
            argv = ['/usr/bin/systemd-run','--quiet','--no-ask-password','--collect','--unit='+unit,
                '--socket-property=ListenStream='+str(socket_path),'--socket-property=SocketUser=root',
                '--socket-property=SocketGroup='+str(scenario.get('socket_group', 1000) if scenario else 1000),
                '--socket-property=SocketMode=0660','--socket-property=RemoveOnStop=yes']
            for key,value in parser['Service'].items():
                if key not in {'ExecStart','Restart','RestartSec','StateDirectory','ReadWritePaths'}:
                    argv.append('--property='+key+'='+value)
            argv += ['--property=Restart=no','--property=RuntimeMaxSec=40','--property=StateDirectory='+unit,
                     '--property=ReadWritePaths='+str(state),'/usr/bin/python3','-I','-B',str(sandbox/'probe.py'),'--probe',str(config_path)]
            started=True
            launch=command(argv)
            if launch.returncode:raise RuntimeError('TRANSIENT_LAUNCH_FAILED')
            payload=json.dumps(dict(schema_version=1,operation='snapshot',account='fixture'))
            response=subprocess.run([sys.executable,'-I','-B','-c',helpers['13ae-broker-root-boundary-lab.py']['CLIENT'],str(socket_path),payload],
                user=probe_config.get('worker_uid', 1000),
                group=scenario.get('client_group', 1000) if scenario else 1000,
                extra_groups=[scenario['socket_group']] if scenario and 'socket_group' in scenario else [],capture_output=True,timeout=10)
            decoded=json.loads(response.stdout)
            result['checks']['real_worker_request_and_root_peer']=decoded.get('status')=='ok' and decoded.get('root_peer') is True
            result['checks']['both_new_vless_connections_denied']=all(lab['denied'](p,echo_port,seed['uuid']) for p in ports[1:])
            for connection in connections:connection.sendall(b'live')
            result['checks']['both_existing_streams_survive']=all(lab['exact'](c,4)==b'live' for c in connections)
            if scenario is not None:
                result['recovery'] = scenario['exercise'](config=probe_config, writer=writer, module=module, api=api,
                    lab=lab, ports=ports[1:], echo_port=echo_port, seed=seed, unit=unit,
                    state=state, socket_path=socket_path, checks=result['checks'])
            stopped_unit=command(['/usr/bin/systemctl','stop',unit+'.socket',unit+'.service'])
            result['checks']['test_units_stopped']=stopped_unit.returncode==0
            started=False
            probe_result=json.loads((state/'probe.json').read_text())
            result['checks'].update(probe_result['checks'])
            if 'issue_type' in probe_result:result['issue_type']=probe_result['issue_type']
            if 'broker_error_code' in probe_result:result['broker_error_code']=probe_result['broker_error_code']
            # Stop processes before their config/WAL tree is removed.
            for connection in connections:
                connection.close()
            connections.clear()
            writer.stdin.write('stop\n')
            writer.stdin.flush()
            writer.communicate(timeout=4)
            result['checks']['xray_and_native_writer_reaped'] = writer.returncode == 0
            writer = None
            echo.shutdown()
            echo.server_close()
            echo_thread.join(2)
            result['checks']['echo_thread_reaped'] = not echo_thread.is_alive()
            echo = None
        result['checks']['temporary_runtime_tree_removed'] = not sandbox.exists()
    except Exception as exc:
        result['issue_type']=type(exc).__name__
    finally:
        if started:command(['/usr/bin/systemctl','stop',unit+'.socket',unit+'.service'])
        for connection in connections:connection.close()
        if writer is not None:
            writer.stdin.write('stop\n');writer.stdin.flush();writer.communicate(timeout=4)
            result['checks']['xray_and_native_writer_reaped']=writer.returncode==0
        if echo is not None:echo.shutdown();echo.server_close();echo_thread.join(2)
        if state.parent != Path('/var/lib') or state.name != unit:raise RuntimeError('UNSAFE_CLEANUP_PATH')
        if state.exists():shutil.rmtree(state)
        result['checks']['temporary_state_removed']=not state.exists()
        if result['checks'] and all(result['checks'].values()) and 'issue_type' not in result:
            result['status']='local_xray_sandbox_checks_passed'
        with report.open('x',encoding='utf-8') as output:json.dump(result,output,indent=2,sort_keys=True);output.write('\n')
    print(json.dumps(result,sort_keys=True))
    return 0 if result['status']=='local_xray_sandbox_checks_passed' else 1


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--probe',type=Path);parser.add_argument('--archive',type=Path);parser.add_argument('--report',type=Path)
    args=parser.parse_args()
    raise SystemExit(probe(args.probe) if args.probe else run(args.archive,args.report))
