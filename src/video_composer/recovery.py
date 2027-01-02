"""Deadlines and source identity shared by resumable trip operations."""

from __future__ import annotations

from contextlib import suppress
import errno
import hashlib
import os
from pathlib import Path
import pickle
import select
import signal
import socket
import stat
import subprocess
import time

from .checkpoints import check_work
from .preflight import work_boundary_finding


class ArchiveUnavailable(RuntimeError):
    def __init__(self, reason="archive_unavailable"):
        super().__init__(reason)


class RecoveryWindow:
    """Start on first use and keep the same monotonic deadline until reset."""

    def __init__(self, clock=None, sleep=None, *, seconds=300):
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.seconds = seconds
        self.deadline = None

    def remaining(self):
        now = self.clock()
        if self.deadline is None:
            self.deadline = now + self.seconds
        return max(0, self.deadline - now)

    def wait(self, delay=1):
        remaining = self.remaining()
        if remaining:
            self.sleep(min(delay, remaining))
        return self.remaining() > 0

    def reset(self):
        self.deadline = None


def identity(info):
    return [info.st_dev, info.st_ino]


def stamp(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


_MAX_REPLY = 16 * 1024 * 1024
_progress_socket = None


def progress():
    """Called only after another successful chunk of a read-only operation."""
    if _progress_socket is not None:
        _progress_socket.sendall(b".")


def source_hash(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(data)
            progress()
    return result.hexdigest()


def _close_inherited(keep):
    # Single-threaded after fork. The descriptor used by listdir itself
    # has already closed. A caller may have lowered either limit since open.
    for directory in ("/proc/self/fd", "/dev/fd"):
        try:
            opened = {int(name) for name in os.listdir(directory) if name.isdigit()}
        except OSError:
            continue
        if keep in opened:
            for fd in opened:
                if fd >= 3 and fd != keep:
                    try:
                        os.close(fd)
                    except OSError as exc:
                        if exc.errno != errno.EBADF:
                            raise
            return
    # No descriptor filesystem. Close the full range of POSIX int fds.
    os.closerange(3, keep)
    os.closerange(keep + 1, 2**31 - 1)


def _reader(channel, operation):
    # A private socket with no external peer. Only this trusted Python worker
    # serializes results. Native tools never inherit the socket or job locks.
    global _progress_socket
    try:
        os.setsid()
        _close_inherited(channel.fileno())
        with open(os.devnull, "r+b") as null:
            for target in (0, 1, 2):
                os.dup2(null.fileno(), target)
        _progress_socket = channel
        try:
            result = (True, operation())
        except Exception as exc:
            result = (False, exc)
        payload = pickle.dumps(result)
        if len(payload) <= _MAX_REPLY:
            channel.sendall(b"=" + payload)
    finally:
        os._exit(0)


def _stop_reader(pid):
    # Never join a process blocked in an uninterruptible kernel read.
    # Darwin can return EPERM for a group whose only member is a zombie.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)
    until = time.perf_counter() + .1
    while not os.waitpid(pid, os.WNOHANG)[0]:
        if time.perf_counter() >= until:
            raise ArchiveUnavailable()
        select.select([], [], [], .001)


def read_source(operation, window=None, *, heartbeat=True):
    """Run one read-only callable under an owner-side inactivity deadline.

    No job publication, network requests or shared state updates in operation.
    A short or oversized reply is a failed read, never a partial result.
    """
    check_work()
    window = window or RecoveryWindow()
    if not window.remaining():
        raise ArchiveUnavailable()
    owner, worker = socket.socketpair()
    with owner, worker:
        pid = os.fork()
        if not pid:
            owner.close()
            _reader(worker, operation)
        worker.close()
        payload = bytearray()
        try:
            while len(payload) <= _MAX_REPLY + 1:
                remaining = window.remaining()
                if not remaining or not select.select([owner], [], [], remaining)[0]:
                    raise ArchiveUnavailable()
                data = owner.recv(65536)
                if not window.remaining():
                    raise ArchiveUnavailable()
                if not data:
                    break
                if not payload and data.startswith(b"."):
                    if heartbeat:
                        window.reset()
                    data = data.lstrip(b".")
                payload.extend(data)
        finally:
            _stop_reader(pid)
    check_work()
    if not window.remaining() or not payload.startswith(b"=") or len(payload) > _MAX_REPLY + 1:
        raise ArchiveUnavailable()
    try:
        success, value = pickle.loads(payload[1:])
    except (EOFError, pickle.UnpicklingError, TypeError) as exc:
        raise ArchiveUnavailable() from exc
    if not success:
        raise value
    return value


def check_root(source, work):
    resolved = source.resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISDIR(info.st_mode) or not os.access(resolved, os.R_OK | os.X_OK):
        raise OSError("Archive is inaccessible.")
    finding = work_boundary_finding(resolved, work)
    if finding and finding.message.startswith("Cannot verify"):
        raise OSError("Cannot verify archive boundary.")
    if finding:
        raise ValueError("Choose separate source and trip folders.")
    if source != resolved:
        raise ArchiveUnavailable("archive_changed")
    return identity(info)


def _same_inventory(source, known):
    confirmed = False
    for row in known:
        if not row.get("sha256"):
            continue
        path = Path(row["path"])
        if (source not in path.parents or path.resolve(strict=True) != path
                or not path.is_file() or source_hash(path) != row["sha256"]):
            return False
        confirmed = True
    return confirmed


class SourceGuard:
    def __init__(self, source, work, expected=None, *, window=None, known=()):
        self.source, self.work = source, work
        self.expected = expected
        self.window = window or RecoveryWindow()
        self.known = known
        self.generation = 0
        self.on_recovery = None
        self.stamps = {}

    def _inspect(self):
        current = check_root(self.source, self.work)
        if self.expected != current and (self.expected is not None or self.known):
            if not _same_inventory(self.source, self.known):
                raise ArchiveUnavailable("archive_changed")
            if check_root(self.source, self.work) != current:
                raise ArchiveUnavailable("archive_changed")
        return current

    def check_root(self, *, allow_missing=False, retrying=False, during_wait=None):
        if (not self.source.is_absolute() or self.source == self.work
                or self.source in self.work.parents or self.work in self.source.parents):
            raise ValueError("Expected a separate, absolute archive path.")
        reason = "archive_unavailable"
        lost = False
        while self.window.remaining():
            try:
                current = read_source(self._inspect, self.window, heartbeat=False)
                if self.window.remaining():
                    recovered = lost or (self.expected is not None and current != self.expected)
                    self.expected = current
                    break
            except (OSError, ArchiveUnavailable) as exc:
                reason = str(exc) if isinstance(exc, ArchiveUnavailable) else "archive_unavailable"
                if allow_missing:
                    return
                lost = True
                if during_wait and self.window.remaining():
                    during_wait()
            if not self.window.wait():
                raise ArchiveUnavailable(reason)
        else:
            raise ArchiveUnavailable(reason)
        if recovered:
            self.generation += 1
            if self.on_recovery:
                self.on_recovery()
        if not retrying:
            self.window.reset()

    def _check_paths(self, paths):
        for path in paths:
            try:
                if path.resolve(strict=True) == path and stamp(path) == self.stamps.get(path):
                    continue
            except (OSError, RuntimeError):
                # Let a missing volume take the normal recovery path.
                check_root(self.source, self.work)
            raise ArchiveUnavailable("archive_changed")

    def read_source(self, operation, *, errors=(), paths=()):
        """Retry only a failed local read after confirmed archive loss."""
        recoverable = (OSError, ValueError, subprocess.SubprocessError) + errors
        paths = tuple(dict.fromkeys(paths))

        def checked_read():
            # Both checks run in the bounded worker. Results from a different
            # file must never reach a cache key or a model under the old hash.
            self._check_paths(paths)
            result = operation()
            self._check_paths(paths)
            return result

        while True:
            generation = self.generation
            try:
                value = read_source(checked_read if paths else operation, self.window)
            except recoverable:
                self.check_root(retrying=True)
                if generation == self.generation:
                    self.window.reset()
                    raise
            else:
                self.window.reset()
                return value
