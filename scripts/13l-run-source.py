"""Single bounded remote source + two native transfers, with child cleanup."""

import json
import os
import signal
import subprocess
import time
from pathlib import Path


def main():
    folder = Path(__file__).resolve().parent
    if folder.parent != Path('/tmp') or not folder.name.startswith('family-enforcement-'):
        raise RuntimeError('FIXED_PILOT_DIRECTORY_REQUIRED')
    plan = json.loads((folder/'source-plan.json').read_text())
    if json.loads((folder/'observer-state.json').read_text())['status'] != 'STARTED':
        raise RuntimeError('OBSERVER_REQUIRED')
    source = subprocess.Popen(['python3',str(folder/'13j-controlled-source.py'),
                               '--directory',str(folder/'source'),'--port',str(plan['port'])])
    native = None
    try:
        for _ in range(50):
            if (folder/'source/source-ready.json').exists():
                break
            if source.poll() is not None:
                raise RuntimeError('SOURCE_START_FAILED')
            time.sleep(.1)
        ready = json.loads((folder/'source/source-ready.json').read_text())
        if ready['port'] != plan['port']:
            raise RuntimeError('SOURCE_PORT_CHANGED')
        native = subprocess.Popen(['python3',str(folder/'13a-pilot-native.py'),
                                   '--directory',str(folder),'--with-raw','--source-ready',
                                   str(folder/'source/source-ready.json'),'--settle-seconds','45',
                                   'parallel'],start_new_session=True)
        if native.wait(timeout=100):
            raise RuntimeError('NATIVE_TEST_FAILED')
    finally:
        if native is not None and native.poll() is None:
            os.killpg(native.pid, signal.SIGTERM)
            try:
                native.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(native.pid, signal.SIGKILL); native.wait(timeout=5)
        if source.poll() is None:
            source.send_signal(signal.SIGTERM); source.wait(timeout=8)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('BOUNDED_ENFORCEMENT_STOPPED: '+type(error).__name__, flush=True)
        raise SystemExit(1)
