"""Prepared native panel adapter for one synthetic identity; no CLI/deploy."""

import copy

EMAIL = 'family-pilot-reserve'
QUOTA = 64 * 1024 * 1024
ROLES = {'primary': 1, 'reserve': 3}


def stable_fields(client):
    # The native API refreshes updatedAt on every edit; all policy/identity
    # fields, including createdAt, must remain identical.
    return {k:v for k,v in client.items() if k not in ('enable', 'updatedAt')}


class PilotAdapter:
    def __init__(self, panel, *, generation, restart, probe):
        self.panel = panel
        self.generation = generation
        self.restart = restart
        self.probe = probe
        self.baseline = None

    def client(self):
        data = self.panel.client()
        client = data['client']
        if (client['email'] != EMAIL or set(data['inboundIds']) != set(ROLES.values())
                or client.get('limitIp') != 0 or client.get('totalGB') != QUOTA):
            raise RuntimeError('SYNTHETIC_BASELINE_REQUIRED')
        self.panel.reserve()
        return copy.deepcopy(client)

    def disable(self, role):
        if role not in ROLES:
            raise ValueError('FIXED_ROLE_REQUIRED')
        client = self.client()
        stable = stable_fields(client)
        if self.baseline is None:
            self.baseline = stable
        elif self.baseline != stable:
            raise RuntimeError('SYNTHETIC_FIELDS_CHANGED')
        if client['enable'] is not False:
            body = copy.deepcopy(client)
            body.pop('limitIp')  # Never send a limitIp update, even unchanged.
            body['id'] = body['uuid']
            body['enable'] = False
            self.panel.request('/panel/api/clients/update/' + EMAIL, body)
        actual = self.client()
        if actual['enable'] is not False or stable_fields(actual) != stable:
            raise RuntimeError('DISABLE_NOT_PRESERVED')

    def blocked(self, role):
        if role not in ROLES:
            raise ValueError('FIXED_ROLE_REQUIRED')
        client = self.client()
        if client['enable'] is not False:
            return False
        if self.baseline is not None and stable_fields(client) != self.baseline:
            raise RuntimeError('SYNTHETIC_FIELDS_CHANGED')
        # Probe must check source health separately and return full evidence.
        evidence = self.probe(role)
        return (evidence.get('source_healthy') is True
                and evidence.get('exit', 0) != 0
                and evidence.get('downloaded') == 0
                and evidence.get('http') == '000')


def verify_result(result: dict) -> None:
    """Reject unrelated download errors masquerading as quota termination."""
    trigger = result['trigger']
    if (trigger['used_bytes'] < 2 * 1024 * 1024
            or trigger['issues'] or trigger['generation_stable'] is not True
            or trigger['age_ms'] > 15000):
        raise ValueError('VALID_QUOTA_TRIGGER_REQUIRED')
    if result['before_generation'] == result['after_generation']:
        raise ValueError('RESTART_REQUIRED')
    requests = result['requests']
    if len(requests) != 2 or {r['role'] for r in requests} != set(ROLES):
        raise ValueError('BOTH_ACTIVE_TRANSFERS_REQUIRED')
    if not all(r['started_ms'] < trigger['time_ms'] <= r['time_ms']
               and r['exit'] != 0 and r['http'] == '200'
               and r['requested'] == 8388608
               and 0 < r['downloaded'] < r['requested'] for r in requests):
        raise ValueError('BOTH_TRANSFERS_MUST_END_AFTER_TRIGGER')
    probes = result['new_connections']
    if len(probes) != 2 or {r['role'] for r in probes} != set(ROLES):
        raise ValueError('BOTH_NEW_PROBES_REQUIRED')
    if not all(r['source_healthy'] is True and r['exit'] != 0
               and r['downloaded'] == 0 and r['http'] == '000'
               and r['started_ms'] >= result['restart_confirmed_ms'] for r in probes):
        raise ValueError('POST_RESTART_DENIAL_REQUIRED')
    if result['confirmed'] is not True or result['family_preserved'] is not True:
        raise ValueError('CONFIRMATION_AND_FAMILY_CHECK_REQUIRED')
