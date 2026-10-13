"""Read-only Linux deployment preflight. Never activates or attests runtime."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
from contextlib import contextmanager

from app.quota_gate import WorkerBusy, WorkerGate


class _DeploymentUnavailable(ValueError):
    def __init__(self):
        super().__init__('DEPLOYMENT_PREFLIGHT_UNAVAILABLE')


@dataclass(frozen=True)
class _DeploymentPreflight:
    identities: tuple
    worker_uid: int
    portal_uid: int
    shared_gid: int
    runtime_accepted: bool = False


def _path(value):
    if (not isinstance(value, str) or not value.startswith('/')
            or str(PurePosixPath(value)) != value or '..' in PurePosixPath(value).parts
            or '\\' in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise _DeploymentUnavailable()
    return Path(value)


def _parse_manifest(raw: bytes, config) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise _DeploymentUnavailable()
            result[key] = value
        return result
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs)
    keys = {'schema_version', 'mode', 'runtime_accepted', 'worker_uid', 'portal_uid',
            'shared_gid', 'accounts', 'ledger_path', 'gate_path', 'gate_identity',
            'command_socket', 'broker_socket', 'code_path', 'code_sha256',
            'ownership_path', 'ownership_identity'}
    if (type(value) is not dict or set(value) != keys
            or type(value['schema_version']) is not int or value['schema_version'] != 2
            or value['mode'] != 'preflight' or value['runtime_accepted'] is not False):
        raise _DeploymentUnavailable()
    for key in ('worker_uid', 'portal_uid', 'shared_gid'):
        if type(value[key]) is not int or not 0 < value[key] < 2**32 - 1:
            raise _DeploymentUnavailable()
    if value['worker_uid'] == value['portal_uid']:
        raise _DeploymentUnavailable()
    if (not isinstance(value['code_sha256'], str)
            or re.fullmatch('[0-9a-f]{64}', value['code_sha256']) is None
            or type(value['gate_identity']) is not list or len(value['gate_identity']) != 2
            or any(type(item) is not int or item < 0 for item in value['gate_identity'])):
        raise _DeploymentUnavailable()
    if (type(value['ownership_identity']) is not list or len(value['ownership_identity']) != 2
            or any(type(item) is not int or item < 0 for item in value['ownership_identity'])):
        raise _DeploymentUnavailable()
    settings = config.quota_clients
    if settings.enabled is not False or not settings.accounts:
        raise _DeploymentUnavailable()
    expected = {account: {'email': config.users[account].client_email,
        'inbound_remark': config.users[account].inbound_remark or config.inbound_remark}
        for account in settings.accounts}
    if value['accounts'] != expected:
        raise _DeploymentUnavailable()
    for key in ('ledger_path', 'command_socket', 'broker_socket', 'gate_path', 'code_path', 'ownership_path'):
        _path(value[key])
    if (any(value[key] != str(getattr(settings, key)) for key in
            ('ledger_path', 'command_socket', 'broker_socket'))
            or len({value[key] for key in ('ledger_path', 'command_socket', 'broker_socket',
                                         'gate_path', 'code_path', 'ownership_path')}) != 6):
        raise _DeploymentUnavailable()
    return value


def _metadata(path, *, uid, gid=None, mode=None, directory=False, socket=False):
    item = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISSOCK if socket else stat.S_ISREG
    if (not kind(item.st_mode) or item.st_uid != uid
            or gid is not None and item.st_gid != gid
            or mode is not None and stat.S_IMODE(item.st_mode) != mode
            or mode is None and stat.S_IMODE(item.st_mode) & 0o7022
            or not directory and item.st_nlink != 1):
        raise _DeploymentUnavailable()
    # Reject extended ACLs rather than interpreting only their mode-bit mask.
    if 'system.posix_acl_access' in os.listxattr(path, follow_symlinks=False):
        raise _DeploymentUnavailable()
    if directory and 'system.posix_acl_default' in os.listxattr(path, follow_symlinks=False):
        raise _DeploymentUnavailable()
    return item


def _ancestors(path):
    for parent in path.parents:
        _metadata(parent, uid=0, directory=True)


def _read_root_file(path, *, mode=None, limit=65536):
    _ancestors(path)
    before = _metadata(path, uid=0, mode=mode)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise _DeploymentUnavailable()
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    current = path.lstat()
    fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
    if (len(raw) > limit or any(getattr(before, key) != getattr(after, key)
            or getattr(before, key) != getattr(current, key) for key in fields)):
        raise _DeploymentUnavailable()
    return raw


def _inspect_deployment(config, manifest_path: Path) -> _DeploymentPreflight:
    """Point-in-time DAC/path checks only; no IO to a socket or SQLite writer."""
    try:
        if os.name != 'posix' or not hasattr(os, 'O_NOFOLLOW'):
            raise _DeploymentUnavailable()
        path = _path(str(manifest_path))
        value = _parse_manifest(_read_root_file(path, mode=0o640), config)
        worker, portal, group = (value[key] for key in ('worker_uid', 'portal_uid', 'shared_gid'))
        # Portal may read the manifest through the same declared shared group.
        _metadata(path, uid=0, gid=group, mode=0o640)
        code = _path(value['code_path'])
        if hashlib.sha256(_read_root_file(code, limit=8 * 1024 * 1024)).hexdigest() != value['code_sha256']:
            raise _DeploymentUnavailable()
        identities = []
        for key in ('gate_path', 'command_socket', 'broker_socket', 'ownership_path'):
            target = _path(value[key])
            _ancestors(target)
            is_file = key in ('gate_path', 'ownership_path')
            item = _metadata(target, uid=0, gid=group,
                mode=0o640 if key == 'ownership_path' else 0o660, socket=not is_file)
            identity = (item.st_dev, item.st_ino)
            if key == 'gate_path' and list(identity) != value['gate_identity']:
                raise _DeploymentUnavailable()
            if key == 'ownership_path' and list(identity) != value['ownership_identity']:
                raise _DeploymentUnavailable()
            if is_file and item.st_size < 1:
                raise _DeploymentUnavailable()
            identities.append((key, *identity))
        ledger = _path(value['ledger_path'])
        _ancestors(ledger.parent)  # The one writable parent belongs only to worker.
        _metadata(ledger.parent, uid=worker, gid=group, mode=0o750, directory=True)
        item = _metadata(ledger, uid=worker, gid=group, mode=0o640)
        identities.append(('ledger_path', item.st_dev, item.st_ino))
        for suffix in ('-wal', '-shm'):
            sidecar = Path(str(ledger) + suffix)
            if os.path.lexists(sidecar):
                _metadata(sidecar, uid=worker, gid=group, mode=0o640)
        if len({(dev, inode) for _, dev, inode in identities}) != len(identities):
            raise _DeploymentUnavailable()
        return _DeploymentPreflight(tuple(identities), worker, portal, group)
    except Exception:
        raise _DeploymentUnavailable() from None


class _PinnedWorkerGate(WorkerGate):
    """Keep one existing FD; never create, truncate or switch to another inode."""

    def __init__(self, path, identity, group):
        super().__init__(path)
        self.identity, self.group = tuple(identity), group
        self._descriptor = None
        try:
            _ancestors(self.path)
            self._descriptor = os.open(self.path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            self.check()
        except Exception:
            if self._descriptor is not None:
                os.close(self._descriptor)
            self._descriptor = None
            raise _DeploymentUnavailable() from None

    def check(self):
        try:
            if self._descriptor is None:
                raise _DeploymentUnavailable()
            _ancestors(self.path)
            current = _metadata(self.path, uid=0, gid=self.group, mode=0o660)
            opened = os.fstat(self._descriptor)
            if (any((item.st_dev, item.st_ino) != self.identity or item.st_size < 1
                    for item in (current, opened))):
                raise _DeploymentUnavailable()
        except Exception:
            raise _DeploymentUnavailable() from None

    @contextmanager
    def hold(self):
        if getattr(self._local, 'depth', 0):
            self.check()
            self._local.depth += 1
            try:
                yield
            finally:
                self._local.depth -= 1
            return
        if not self._lock.acquire(blocking=False):
            raise WorkerBusy('WORKER_BUSY')
        locked = False
        try:
            import fcntl
            self.check()
            try:
                fcntl.flock(self._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WorkerBusy('WORKER_BUSY') from None
            locked = True
            self.check()
            self._local.depth = 1
            yield
        finally:
            self._local.depth = 0
            try:
                if locked:
                    fcntl.flock(self._descriptor, fcntl.LOCK_UN)
            finally:
                self._lock.release()

    def close(self):
        if not self._lock.acquire(blocking=False):
            raise WorkerBusy('WORKER_BUSY')
        try:
            if self._descriptor is not None:
                os.close(self._descriptor)
                self._descriptor = None
        finally:
            self._lock.release()


class _WorkerOwnership:
    """Exclusive lifetime flock on a separate, existing root-protected inode."""

    def __init__(self, path, identity, group):
        self.path, self.identity, self.group = path, tuple(identity), group
        self.pid, self._descriptor = os.getpid(), None
        try:
            import fcntl
            _ancestors(path)
            self._descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            self.check()
            fcntl.flock(self._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check()
        except Exception:
            self.close()
            raise _DeploymentUnavailable() from None

    def check(self):
        if self._descriptor is None or os.getpid() != self.pid:
            raise _DeploymentUnavailable()
        _ancestors(self.path)
        current = _metadata(self.path, uid=0, gid=self.group, mode=0o640)
        opened = os.fstat(self._descriptor)
        if any((item.st_dev, item.st_ino) != self.identity or item.st_size < 1
               for item in (current, opened)):
            raise _DeploymentUnavailable()

    def close(self):
        if self._descriptor is not None:
            # Closing rather than LOCK_UN avoids unlocking a parent's forked FD.
            os.close(self._descriptor)
            self._descriptor = None


class _DeploymentSession:
    """Explicit staged binding. Does not attest runtime or activate YAML config."""

    def __init__(self, config, manifest_path, *, role):
        if role not in ('worker', 'portal'):
            raise _DeploymentUnavailable()
        self.config, self.manifest_path, self.role = config, Path(manifest_path), role
        self.report = _inspect_deployment(config, self.manifest_path)
        raw = _read_root_file(self.manifest_path, mode=0o640)
        self._manifest_hash = hashlib.sha256(raw).digest()
        self._manifest = _parse_manifest(raw, config)
        self.gate = None
        self.ownership = None
        self._runtime_active = False
        self._runtime_lock = threading.Lock()
        try:
            self.check()
            if role == 'worker':
                self.ownership = _WorkerOwnership(_path(self._manifest['ownership_path']),
                    self._manifest['ownership_identity'], self.report.shared_gid)
            self.gate = _PinnedWorkerGate(_path(self._manifest['gate_path']),
                self._manifest['gate_identity'], self.report.shared_gid)
            self.check()
        except Exception:
            if self.gate is not None:
                self.gate.close()
            if self.ownership is not None:
                self.ownership.close()
            raise _DeploymentUnavailable() from None

    def check(self):
        try:
            expected = self.report.worker_uid if self.role == 'worker' else self.report.portal_uid
            if (os.getresuid() != (expected, expected, expected)
                    or 0 in os.getresgid() or 0 in os.getgroups()
                    or self.report.shared_gid not in {os.getegid(), *os.getgroups()}):
                raise _DeploymentUnavailable()
            current = _inspect_deployment(self.config, self.manifest_path)
            raw = _read_root_file(self.manifest_path, mode=0o640)
            if current != self.report or hashlib.sha256(raw).digest() != self._manifest_hash:
                raise _DeploymentUnavailable()
            if self.gate is not None:
                self.gate.check()
            if self.ownership is not None:
                self.ownership.check()
        except Exception:
            raise _DeploymentUnavailable() from None

    def check_worker(self, composition):
        self.check()
        inbox = composition.endpoint.inbox
        scheduler = composition.scheduler
        if (self.role != 'worker' or inbox.gate is not self.gate
                or inbox.path != self.config.quota_clients.ledger_path
                or scheduler.worker.inbox is not inbox
                or scheduler.safety.gate is not self.gate or scheduler.safety.path != inbox.path
                or scheduler.collector.gate is not self.gate):
            raise _DeploymentUnavailable()

    def close(self):
        with self._runtime_lock:
            if self._runtime_active:
                raise WorkerBusy('WORKER_STILL_RUNNING')
            if self.gate is not None:
                self.gate.close()
            if self.ownership is not None:
                self.ownership.close()

    def begin_worker(self):
        with self._runtime_lock:
            if self.role != 'worker' or self._runtime_active:
                raise _DeploymentUnavailable()
            self._runtime_active = True

    def finish_worker(self):
        with self._runtime_lock:
            self._runtime_active = False

    def __enter__(self):
        self.check()
        return self

    def __exit__(self, *_):
        self.close()
