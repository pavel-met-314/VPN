"""Prepared server-local cleanup callbacks. No remote shell or root commands."""

import json
import urllib.parse
import urllib.request
from pathlib import Path


def restore_routing(panel, folder: Path, rules):
    data = panel.request('/panel/api/xray/', {})
    if isinstance(data,str): data=json.loads(data)
    current=data['xraySetting']
    if isinstance(current,str): current=json.loads(current)
    expected=json.loads((folder/'private/expected-rule.json').read_text())
    baseline=json.loads((folder/'private/template-before.json').read_text())
    matches=[r for r in current.get('routing',{}).get('rules',[]) if r.get('ruleTag')==rules.TAG]
    if not matches:
        # Already absent: preserve concurrent unrelated edits; never restore
        # the entire old template just to match the baseline.
        return
    restored=rules.remove(current,expected)
    token=panel.request('/csrf-token')
    body=urllib.parse.urlencode(dict(xraySetting=json.dumps(restored),
                                    outboundTestUrl=data['outboundTestUrl'])).encode()
    request=urllib.request.Request(panel.base.rstrip('/')+'/panel/api/xray/update',data=body,
        headers={'Content-Type':'application/x-www-form-urlencoded',
                 'X-CSRF-Token':token,'X-Requested-With':'XMLHttpRequest'})
    with panel.opener.open(request,timeout=30) as response:
        if not json.load(response).get('success'): raise RuntimeError('RESTORE_REJECTED')
    actual=panel.request('/panel/api/xray/',{})
    if isinstance(actual,str): actual=json.loads(actual)
    template=actual['xraySetting']
    if isinstance(template,str): template=json.loads(template)
    if template != restored: raise RuntimeError('RESTORE_NOT_CONFIRMED')


def cleanup(panel, folder, adapter, rules):
    """Route restoration precedes guardian splice restart so config regenerates.
    Failures remain explicit; restoring splice is attempted independently.
    Family/runtime/health verification is still mandatory after guardian READY.
    """
    errors=[]
    for label,action in (
        ('disable', lambda: adapter.disable('primary')),
        ('reserve', lambda: panel.request('/panel/api/inbounds/setEnable/3', {'enable':False})),
        ('routing', lambda: restore_routing(panel,folder,rules)),
        ('observer', lambda: (folder/'stop-observer.txt').touch()),
        ('splice', lambda: (folder/'restore-splice.txt').write_text('RESTORE_SPLICE'))):
        try: action()
        except Exception: errors.append(label)
    return errors
