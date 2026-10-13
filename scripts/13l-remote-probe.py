"""Read-only evidence probes within a staged synthetic pilot directory."""

import argparse
import json
import subprocess
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('state', 'primary', 'reserve'))
    args = parser.parse_args()
    folder = Path(__file__).resolve().parent
    if not folder.name.startswith('family-enforcement-') or folder.parent != Path('/tmp'):
        raise RuntimeError('FIXED_PILOT_DIRECTORY_REQUIRED')
    if args.action == 'state':
        state = json.loads((folder/'generation.json').read_text())
        core = state['core']
        ticks = Path(f"/proc/{core['pid']}/stat").read_text().rsplit(')', 1)[1].split()[19]
        if ticks != core['start_ticks'] or not state['443_ready']:
            raise RuntimeError('FRESH_GENERATION_REQUIRED')
        state['observer'] = json.loads((folder/'observer-summary.json').read_text())
        print(json.dumps(state))
        return
    source = json.loads((folder/'source/source-ready.json').read_text())
    if source['listen'] != '127.0.0.1' or not 1024 <= source['port'] <= 65535:
        raise RuntimeError('LOOPBACK_SOURCE_REQUIRED')
    base = f"https://127.0.0.1:{source['port']}"
    common = ['curl', '--silent', '--cacert', str(folder/'source/localhost.crt'),
              '--connect-timeout', '3', '--max-time', '5', '--output', '/dev/null',
              '--write-out', '%{http_code} %{size_download}']
    health = subprocess.run(common + [base+'/other'], capture_output=True, text=True, timeout=7)
    started = int(time.time()*1000)
    port = 10881 if args.action == 'primary' else 10882
    response = subprocess.run(common + ['--fail', '--proxy', f'socks5h://127.0.0.1:{port}',
                                        base+'/bounded'], capture_output=True, text=True, timeout=7)
    fields = response.stdout.split()
    # A down SOCKS process is not evidence that the VPN rejected this user.
    import socket
    with socket.create_connection(('127.0.0.1', port), timeout=2):
        pass
    print(json.dumps(dict(role=args.action, started_ms=started,
                         source_healthy=health.returncode==0 and health.stdout.split()[0]=='404',
                         exit=response.returncode, http=fields[0] if fields else None,
                         downloaded=int(float(fields[1])) if len(fields)==2 else -1)))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'error_type':type(error).__name__}))
        raise SystemExit(1)
