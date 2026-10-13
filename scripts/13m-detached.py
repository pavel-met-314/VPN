"""Local Linux detached lifecycle prototype; no CLI or VPS operations."""

import json
import os
import subprocess
from pathlib import Path


def launch(folder: Path, worker: list[str], rollback: list[str], *, seconds: int):
    """Caller pins worker/rollback to its staged scripts. Watchdog must be
    independent of worker and must verify rollback, not merely send markers.
    No inherited terminal/SSH pipes. Each child owns a new process session.
    """
    if os.name != 'posix' or not 1 <= seconds <= 240:
        raise ValueError('BOUNDED_LINUX_LIFECYCLE_REQUIRED')
    folder = folder.resolve()
    if not folder.is_dir() or folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_REAL_DIRECTORY_REQUIRED')
    if (folder/'launch.json').exists():
        raise ValueError('SINGLE_LAUNCH_REQUIRED')
    with (folder/'watchdog.log').open('xb') as log:
        watchdog = subprocess.Popen(rollback + ['--deadline-seconds',str(seconds)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
            close_fds=True)
    try:
        with (folder/'controller.log').open('xb') as log:
            controller = subprocess.Popen(worker, stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, start_new_session=True, close_fds=True)
    except BaseException:
        # Watchdog remains alive and must execute cleanup even on launch failure.
        raise
    path = folder/'launch.json'
    path.write_text(json.dumps({'controller_pid':controller.pid,
                               'controller_ticks':Path(f'/proc/{controller.pid}/stat').read_text().rsplit(')',1)[1].split()[19],
                               'watchdog_pid':watchdog.pid,'seconds':seconds}))
    path.chmod(0o600)
    return controller, watchdog
