"""Cooperative worker gate: process lock plus reentrancy in one thread."""
from contextlib import contextmanager
from pathlib import Path
import os
import threading


class WorkerBusy(RuntimeError):
    pass


class WorkerGate:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()
        self._lock = threading.Lock()
        self._local = threading.local()

    @contextmanager
    def hold(self):
        if getattr(self._local, "depth", 0):
            self._local.depth += 1
            try:
                yield
            finally:
                self._local.depth -= 1
            return
        if not self._lock.acquire(blocking=False):
            raise WorkerBusy("WORKER_BUSY")
        handle = None
        locked = False
        try:
            handle = self.path.open("a+b")
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise WorkerBusy("WORKER_BUSY") from None
            locked = True
            self._local.depth = 1
            yield
        finally:
            self._local.depth = 0
            if handle is not None:
                try:
                    if locked:
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()
            self._lock.release()
