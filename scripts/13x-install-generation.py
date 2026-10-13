"""Install one no-argument read-only root helper; no VPN restart or DB writes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

HELPER = Path('/usr/local/sbin/family-quota-generation')
RULE = Path('/etc/sudoers.d/family-quota-generation')
RULE_BYTES = b'family-portal ALL=(root) NOPASSWD: /usr/local/sbin/family-quota-generation ""\n'


def command(argv):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=6,
                            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C'})
    if result.returncode:
        raise ValueError('OPERATION_UNAVAILABLE')
    return result.stdout


def install(source, digest):
    if os.geteuid() != 0 or any(path.exists() or path.is_symlink() for path in (HELPER, RULE)):
        raise ValueError('EXCLUSIVE_ROOT_INSTALL_REQUIRED')
    for parent in (HELPER.parent, RULE.parent):
        if parent.is_symlink() or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022:
            raise ValueError('ROOT_OWNED_DIRECTORY_REQUIRED')
    data = source.read_bytes()
    if len(data) > 16384 or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('SOURCE_INTEGRITY_REQUIRED')
    if not data.startswith(b'#!/usr/bin/python3 -I\n'):
        raise ValueError('ISOLATED_PYTHON_REQUIRED')
    introduced = []
    os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix='family-generation-', dir='/run') as temp:
            draft = Path(temp) / 'sudoers'
            draft.write_bytes(RULE_BYTES)
            draft.chmod(0o440)
            command(['/usr/sbin/visudo', '-cf', str(draft)])
            with HELPER.open('xb') as handle:
                introduced.append(HELPER)
                handle.write(data)
            HELPER.chmod(0o755)
            with RULE.open('xb') as handle:
                introduced.append(RULE)
                handle.write(RULE_BYTES)
            RULE.chmod(0o440)
            command(['/usr/sbin/visudo', '-cf', str(RULE)])
            raw = command(['/usr/bin/sudo', '-u', 'family-portal', '--',
                           '/usr/bin/sudo', '-n', '--', str(HELPER)])
            value = json.loads(raw)
            if (set(value) != {'schema_version', 'generation'}
                    or value['schema_version'] != 1
                    or not isinstance(value['generation'], str)):
                raise ValueError('GENERATION_UNAVAILABLE')
        return dict(status='PASS', helper='generation-read-only',
                    portal_user_verified=True, working_vpn_changes=False)
    except Exception:
        # Only newly created, fixed helper/rule paths; never working files/backups.
        for path in reversed(introduced):
            path.unlink()
        raise


if __name__ == '__main__':
    try:
        parser = argparse.ArgumentParser()
        parser.add_argument('--source', type=Path, required=True)
        parser.add_argument('--sha256', required=True)
        args = parser.parse_args()
        print(json.dumps(install(args.source, args.sha256), sort_keys=True))
    except Exception:
        print('{"status":"FAIL","reason":"GENERATION_HELPER_INSTALL_UNAVAILABLE","working_vpn_changes":false}')
        raise SystemExit(1)
