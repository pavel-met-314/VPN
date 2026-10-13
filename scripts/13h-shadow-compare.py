"""Compare settled native pilot evidence with the independent shadow ledger."""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def compare(phase: dict, database: Path) -> dict:
    after = phase['after']
    before = phase['before']
    reasons = []
    if not after.get('generation_stable') or not before.get('generation_stable'):
        reasons.append('unstable_generation')
    if before.get('core_generation') != after.get('core_generation'):
        reasons.append('generation_changed')
    requests = phase.get('requests',[])
    if {r.get('role') for r in requests} != {'primary','reserve'} or len(requests) != 2:
        reasons.append('two_roles_required')
    if any(r.get('exit') != 0 or r.get('http') != '200' or
           r.get('downloaded') != r.get('requested') or not r.get('downloaded') for r in requests):
        reasons.append('transfer_failed')
    raw = after.get('raw_stats',{})
    if set(raw) != {'uplink','downlink'} or any(type(v) is not int or v < 0 for v in raw.values()):
        reasons.append('raw_invalid')
    core = after.get('core_generation',{}) or {}
    if core.get('splice_flags') != ['XRAY_BUF_SPLICE=disable']:
        reasons.append('splice_disable_not_verified')
    suffix = ':'+str(core.get('pid'))+':'+str(core.get('start_ticks'))
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
        if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            reasons.append('ledger_integrity')
        rows = connection.execute('SELECT node,generation,direction,value FROM checkpoints '
                                  'WHERE email=?',('family-pilot-reserve',)).fetchall()
        matching = [r for r in rows if r[1].endswith(suffix)]
        groups = {(r[0],r[1]) for r in matching}
        if len(groups) != 1:
            reasons.append('ledger_generation_missing_or_ambiguous')
        ledger = {r[2]:r[3] for r in matching}
        if ledger != raw:
            reasons.append('ledger_raw_mismatch')
        events = connection.execute('SELECT id,payload,result FROM events').fetchall()
    settled = False
    for identifier,payload,result in events:
        node,email,generation,counters,stable,reset = json.loads(payload)
        if email == 'family-pilot-reserve' and generation.endswith(suffix):
            issues = json.loads(result)['issues']
            if issues and counters:
                reasons.append('ledger_quality_issue')
            try:
                timestamp_ms = int(identifier.split(':',1)[0])//1000000
            except ValueError:
                continue
            if stable and counters == raw and timestamp_ms >= after.get('raw_observed_ms',2**63-1):
                settled = True
    if not settled:
        reasons.append('ledger_not_settled_after_native_sample')
    completed = min((r.get('time_ms',0) for r in requests),default=0)
    live_values = [sum(s['raw_stats'].values()) for s in phase.get('samples',[])
                   if s.get('generation_stable') and s.get('core_generation') == core
                   and s.get('raw_observed_ms',2**63-1) < completed
                   and set(s.get('raw_stats',{})) == {'uplink','downlink'}]
    live_growth = any(b > a > 0 for a,b in zip(live_values,live_values[1:]))
    if not live_growth:
        reasons.append('live_growth_not_observed')
    return {'status':'PASS' if not reasons else 'FAIL','reasons':sorted(set(reasons)),
            'raw_observed_bytes':sum(raw.values()) if not 'raw_invalid' in reasons else None,
            'ledger_generation_bytes':sum(ledger.values()),
            'native_live_growth_verified':live_growth,
            'quota_enforcement_verified':False}


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--phase',type=Path,required=True)
    parser.add_argument('--database',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=compare(json.loads(args.phase.read_text()),args.database)
    args.output.write_text(json.dumps(result,indent=2))
    print(json.dumps(result))
    raise SystemExit(0 if result['status']=='PASS' else 1)
