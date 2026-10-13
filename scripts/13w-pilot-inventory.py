"""Read-only, sanitized inventory for the explicitly selected user02 pilot."""
import json
from pathlib import Path
import sqlite3

import yaml


def inventory():
    raw = yaml.safe_load(Path('/etc/family-portal/config.yaml').read_text())
    users = [u for u in raw['users'] if u['username'] == 'user02']
    if len(users) != 1:
        raise ValueError()
    email = users[0]['client_email']
    with sqlite3.connect('file:/etc/x-ui/x-ui.db?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        canonical = conn.execute('SELECT * FROM clients WHERE email=?', (email,)).fetchall()
        traffic = conn.execute('SELECT * FROM client_traffics WHERE email=?', (email,)).fetchall()
        if len(canonical) != 1 or len(traffic) != 1:
            raise ValueError()
        bindings = conn.execute('SELECT inbound_id FROM client_inbounds WHERE client_id=?',
                                (canonical[0]['id'],)).fetchall()
        ids = {r[0] for r in bindings}
        all_inbounds = conn.execute('SELECT * FROM inbounds ORDER BY id').fetchall()
        descriptors = []
        for row in all_inbounds:
            settings = json.loads(row['settings'])
            clients = settings.get('clients', [])
            matches = [c for c in clients if c.get('email') == email]
            descriptors.append(dict(inbound_id=row['id'], port=row['port'],
                enabled=bool(row['enable']), selected_binding=row['id'] in ids,
                selected_client_count=len(matches),
                uuid_matches=bool(matches) and all(c.get('id') == canonical[0]['uuid'] for c in matches),
                client_count=len(clients), runtime_tag_column_present='tag' in row.keys(),
                local_node='node_id' not in row.keys() or row['node_id'] in (None,0)))
        return dict(selected_account='user02', binding_count=len(ids), inbounds=descriptors,
                    enabled=bool(canonical[0]['enable']), expiry_ms=canonical[0]['expiry_time'],
                    native_limit=canonical[0]['total_gb'],
                    native_used=int(traffic[0]['up'] or 0)+int(traffic[0]['down'] or 0),
                    configured_connection_count=len(raw.get('connections', [])),
                    legacy_extra_node_count=len(raw.get('extra_nodes', [])),
                    runtime_changes=False)


if __name__ == '__main__':
    try:
        print(json.dumps(inventory(), sort_keys=True))
    except Exception:
        print(json.dumps(dict(reason='PILOT_INVENTORY_UNAVAILABLE', runtime_changes=False)))
        raise SystemExit(1)
