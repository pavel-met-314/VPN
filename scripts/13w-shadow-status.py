"""Read-only, credential-free readiness report for the installed pilot observer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time


SUMMARY = Path('/var/lib/family-quota-shadow-user02/summary.json')


def sample(path=SUMMARY, *, now_ms=None):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError('INVALID_SUMMARY')
    value = json.loads(path.read_text())
    now = int(time.time() * 1000) if now_ms is None else now_ms
    for key in ('used_bytes', 'limit_bytes', 'valid_at', 'attempt_at', 'revision'):
        if type(value[key]) is not int or not 0 <= value[key] <= 2**63 - 1:
            raise ValueError('INVALID_SUMMARY_NUMBER')
    if (value['mode'] != 'shadow' or value['observation_issue'] is not None
            or not 0 <= now - value['valid_at'] <= 10000
            or not value['valid_at'] <= value['attempt_at'] <= now
            or value['limit_bytes'] != 0 or value['blocked_reasons'] != []
            or value['quality'] not in ('observed', 'degraded')
            or not isinstance(value['gaps'], list)
            or any(item not in ('legacy_partial', 'previous_generation_tail_unknown',
                               'api_error', 'generation_unstable', 'retired_generation',
                               'counter_regressed') for item in value['gaps'])):
        raise ValueError('SHADOW_NOT_READY')
    if value['quality'] != ('degraded' if value['gaps'] else 'observed'):
        raise ValueError('INVALID_SUMMARY_QUALITY')
    return value


def compare(first, second):
    if (second['revision'] <= first['revision']
            or second['valid_at'] <= first['valid_at']
            or second['used_bytes'] < first['used_bytes']):
        raise ValueError('SHADOW_NOT_ADVANCING')
    return dict(status='PASS', account='user02', mode='shadow',
                revision=second['revision'], used_bytes=second['used_bytes'],
                limit_bytes=second['limit_bytes'], quality=second['quality'],
                gaps=second['gaps'], samples_advancing=True,
                working_vpn_changes=False)


def active(service):
    result = subprocess.run(['/bin/systemctl', 'is-active', service],
                            capture_output=True, text=True, timeout=3)
    if result.returncode != 0 or result.stdout.strip() != 'active':
        raise ValueError('SERVICE_NOT_ACTIVE')


def main():
    if os.geteuid() != 0:
        raise ValueError('ROOT_READ_REQUIRED')
    active('family-quota-shadow-user02')
    active('x-ui')
    active('family-portal')
    first = sample()
    time.sleep(6)
    second = sample()
    active('family-quota-shadow-user02')
    active('x-ui')
    active('family-portal')
    return compare(first, second)


if __name__ == '__main__':
    try:
        print(json.dumps(main(), sort_keys=True))
    except Exception:
        print(json.dumps(dict(status='FAIL', reason='SHADOW_STATUS_UNAVAILABLE',
                              working_vpn_changes=False)))
        raise SystemExit(1)
