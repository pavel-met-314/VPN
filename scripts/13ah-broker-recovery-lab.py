"""Native-fixture reload and real ledger reconciliation under the 13ag sandbox."""
import argparse
import json
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import sqlite3
import sys
import threading
import time


def writer_transform(code):
    loop = '''try:
 for request in sys.stdin:
  mode=request.strip()
  if mode=='stop':break
  if mode not in ('native_reload','external_reload'):raise ValueError()
  child.terminate();child.wait(timeout=2)
  config=json.load(open(sys.argv[4]))
  if mode=='native_reload':
   enabled=connection.execute('SELECT enable FROM clients').fetchone()[0]
   if enabled != 0:raise ValueError()
   for inbound in config['inbounds']:
    if inbound['protocol']=='vless':inbound['settings']['clients']=[]
  generated=sys.argv[1]+'.generated.json'
  with open(generated,'w') as output:json.dump(config,output)
  child=subprocess.Popen([sys.argv[3],'run','-config',generated],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  print('RELOADED',flush=True)
'''
    if 'try:sys.stdin.readline()' not in code:
        raise ValueError('WRITER_HOOK_CHANGED')
    return code.replace('try:sys.stdin.readline()\n', loop)


def write_observation(path, generation, event='obs', revision=1):
    import subprocess
    code = '''import json,sqlite3,sys,time
path,generation,event,revision=sys.argv[1:];revision=int(revision);now=time.time_ns()//1000000
connection=sqlite3.connect(path)
connection.executescript("""
CREATE TABLE IF NOT EXISTS accounts(account TEXT PRIMARY KEY,period TEXT,generation TEXT,revision INTEGER,valid_at INTEGER,attempt_at INTEGER);
CREATE TABLE IF NOT EXISTS periods(account TEXT,period TEXT,legacy INTEGER,delta INTEGER,limit_bytes INTEGER);
CREATE TABLE IF NOT EXISTS blocks(account TEXT,reason TEXT);
CREATE TABLE IF NOT EXISTS intents(account TEXT,state TEXT);
CREATE TABLE IF NOT EXISTS checkpoints(account TEXT,generation TEXT,uplink INTEGER,downlink INTEGER);
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,payload TEXT,result TEXT);
""")
connection.execute("INSERT OR REPLACE INTO accounts VALUES('fixture','p',?,?,?,?)",(generation,revision,now,now))
if not connection.execute('SELECT 1 FROM periods').fetchone():connection.execute("INSERT INTO periods VALUES('fixture','p',0,0,100)")
connection.execute('DELETE FROM checkpoints')
connection.execute("INSERT INTO checkpoints VALUES('fixture',?,10,20)",(generation,))
payload=dict(operation='observe',account='fixture',generation=generation,stable=True,observed_ms=now,counters=dict(uplink=10,downlink=20))
result=dict(account='fixture',period_id='p',revision=revision,observation_issue=None,valid_at=now)
connection.execute('INSERT INTO events VALUES(?,?,?)',(event,json.dumps(payload),json.dumps(result)))
connection.commit();connection.close()
'''
    result = subprocess.run([sys.executable,'-I','-B','-c',code,str(path),generation,event,str(revision)],
                            user=1000,group=1000,extra_groups=[],capture_output=True,timeout=5)
    if result.returncode:
        raise RuntimeError('OBSERVATION_FIXTURE_FAILED')


def prepare(config, module, writer, native_dir):
    reader = module['LinuxProcessIdentity'](binary=Path(config['binary']))
    ledger = native_dir / 'quota.db'
    write_observation(ledger, reader.discover(writer.pid))
    config['ledger'] = str(ledger)


def probe(path):
    module = runpy.run_path(str(path.parent / 'broker-code'))
    config = module['secure_root_json'](path)
    state = Path(config['state'])
    phase_path = state / 'phase'
    phase = int(phase_path.read_text()) + 1 if phase_path.exists() else 1
    phase_path.write_text(str(phase))
    result = dict(checks={}, phase=phase)
    checks = result['checks']
    stop = threading.Event()
    guard = listener = None
    try:
        listener = module['activated_listener'](path=config['socket'],group_id=1000)
        reader = module['LinuxProcessIdentity'](binary=Path(config['binary']))
        class Process:
            def generation(self, *, deadline):return reader.discover(config['parent_pid'])
            def old_gone(self, old, *, deadline):return reader.old_gone(old)
            def restart(self, *, deadline):raise AssertionError('RESTART_FORBIDDEN')
        api = module['XrayApi'](binary=Path(config['binary']),server=config['api'],capability=config['capability'])
        native = module['NativeSnapshotReader'](accounts=config['accounts'],db_path=Path(config['native_db']))
        runtime = module['XrayRuntimeAdapter'](process=Process(),api=api,snapshot_reader=native,
            bindings={'fixture':{name:{k:v[k] for k in ('tag','email','uuid')} for name,v in config['accounts']['fixture'].items()}})
        guard = module['acquire_journal'](state/'broker.db')
        broker = module['Broker'](journal_path=state/'broker.db',source=module['LedgerSource'](Path(config['ledger']),{'fixture'}),
            runtime=runtime,accounts={'fixture':('primary','reserve')},clock=lambda:time.time_ns()//1000000)
        checks['cold_start_never_restores_lease'] = broker.snapshot('fixture')['lease_verified'] is False
        checks['startup_fence_active'] = broker.snapshot('fixture')['fenced'] is True
        checks['cold_fence_runtime_verified'] = broker.fence_tick()=={'fixture':'fenced'}
        checks['native_disabled_policy'] = runtime.policy('fixture',deadline=time.monotonic()+4)['enable'] is False
        if phase==1:
            broker.publish_observation('fixture','obs',deadline=time.monotonic()+4)
            checks['fresh_publish_preserves_fence'] = broker.snapshot('fixture')['fenced'] is True
            broker.reconcile_fence('fixture','obs',deadline=time.monotonic()+4)
            checks['initial_complete_observation_reconciled'] = broker.snapshot('fixture')['fenced'] is False
            checks['reconcile_does_not_enable_runtime'] = set(runtime.memberships('fixture',deadline=time.monotonic()+4).values())=={'absent'}
        else:
            try:
                broker.publish_observation('fixture','obs',deadline=time.monotonic()+4)
            except module['Unavailable'] as exc:
                checks['old_observation_rejected'] = exc.code == 'OBSERVATION_UNAVAILABLE'
            else:
                checks['old_observation_rejected'] = False
        (state/'probe.json').write_text(json.dumps(result))
        service = module['BrokerSupervisor'](broker=broker,endpoint=module['Endpoint'](broker,worker_uid=1000,portal_uid=1001),
            socket_path=Path(config['socket']),group_id=1000,release=guard.close)
        signal.signal(signal.SIGTERM,lambda *_:stop.set())
        service.run(listener,stop)
        guard=None
        checks['supervisor_clean_stop']=True
    except Exception as exc:
        result['issue_type']=type(exc).__name__
        if isinstance(exc,module['Unavailable']):result['broker_error_code']=exc.code
    finally:
        (state/'probe.json').write_text(json.dumps(result))
        if listener is not None:listener.close()
        if guard is not None:guard.close()
    return 0 if all(checks.values()) and 'issue_type' not in result else 1


def exercise(**context):
    import subprocess
    config,writer,module,api,lab,checks=(context[k] for k in ('config','writer','module','api','lab','checks'))
    state,socket_path,unit=(context[k] for k in ('state','socket_path','unit'))
    completed_phases = []
    def request(operation, event=None):
        payload=dict(schema_version=1,operation=operation,account='fixture')
        if event is not None:payload['event_id']=event
        code='''import json,socket,struct,sys
with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
 s.settimeout(6);s.connect(sys.argv[1]);raw=sys.argv[2].encode();s.sendall(struct.pack('!I',len(raw))+raw)
 def exact(n):
  data=b''
  while len(data)<n:
   part=s.recv(n-len(data))
   if not part:raise EOFError()
   data+=part
  return data
 print(exact(struct.unpack('!I',exact(4))[0]).decode())
'''
        output=subprocess.run([sys.executable,'-I','-B','-c',code,str(socket_path),json.dumps(payload)],
            user=1000,group=1000,extra_groups=[],capture_output=True,timeout=8)
        if output.returncode:raise RuntimeError('WORKER_REQUEST_FAILED')
        return json.loads(output.stdout)
    def stop_service():
        if subprocess.run(['/usr/bin/systemctl','stop',unit+'.service'],capture_output=True,timeout=10).returncode:
            raise RuntimeError('SERVICE_STOP_FAILED')
        previous=json.loads((state/'probe.json').read_text())
        if 'issue_type' in previous or not all(previous['checks'].values()):raise RuntimeError('PHASE_FAILED')
        completed_phases.append(previous)
    def denied():
        return all(lab['denied'](p,context['echo_port'],context['seed']['uuid']) for p in context['ports'])
    for phase,mode in ((2,'native_reload'),(3,'external_reload')):
        stop_service()
        writer.stdin.write(mode+'\n');writer.stdin.flush()
        if not select.select([writer.stdout],[],[],4)[0] or writer.stdout.readline().strip()!='RELOADED':raise RuntimeError('RELOAD_FAILED')
        deadline=time.monotonic()+6
        while True:
            try:api.tags(deadline=min(deadline,time.monotonic()+1));break
            except Exception:
                if time.monotonic()>=deadline:raise RuntimeError('XRAY_NOT_READY')
                time.sleep(0.05)
        users = [api.users(tag,deadline=time.monotonic()+4) for tag in ('one','two')]
        checks['native_reload_keeps_memberships_absent' if phase==2 else 'external_reload_reintroduces_fixture_users'] = (
            all(not value for value in users) if phase==2 else all(value for value in users))
        response=request('snapshot')
        checks['restart_'+str(phase)+'_cold_fence'] = response.get('status')=='ok' and response['result']['fenced'] and not response['result']['lease_verified']
        checks['restart_'+str(phase)+'_new_connections_denied']=denied()
        phase_result=json.loads((state/'probe.json').read_text())
        checks['restart_'+str(phase)+'_old_observation_rejected']=phase_result['checks'].get('old_observation_rejected') is True
    generation=module['LinuxProcessIdentity'](binary=Path(config['binary'])).discover(writer.pid)
    write_observation(Path(config['ledger']),generation,event='fresh',revision=2)
    def stable_request(operation):
        for _ in range(30):
            response=request(operation,'fresh')
            if response.get('status')=='ok':return response
            if response.get('error',{}).get('code')!='FENCE_IN_PROGRESS':return response
            time.sleep(0.05)
        raise RuntimeError('FENCE_PRIORITY_BUSY')
    checks['new_complete_observation_published']=stable_request('publish_observation').get('status')=='ok'
    checks['publication_alone_keeps_fence']=request('snapshot')['result']['fenced'] is True
    checks['late_fresh_reconcile_verified']=stable_request('reconcile_fence').get('status')=='ok'
    checks['late_reconcile_clears_only_logical_fence']=request('snapshot')['result']['fenced'] is False and denied()
    return dict(completed_before_final_stop=completed_phases,
                native_generator='fixture_disabled_policy_only', runtime_enable_implemented=False)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--probe',type=Path);parser.add_argument('--archive',type=Path);parser.add_argument('--report',type=Path)
    args=parser.parse_args()
    if args.probe:raise SystemExit(probe(args.probe))
    host=runpy.run_path(str(Path(__file__).with_name('13ag-broker-xray-sandbox-lab.py')))
    raise SystemExit(host['run'](args.archive,args.report,scenario=dict(path=Path(__file__).resolve(),
        writer_transform=writer_transform,prepare=prepare,exercise=exercise)))
