"""Atomic JSON publication, pinned to the active trip's locked directory."""

from contextlib import contextmanager, suppress
from contextvars import ContextVar
import json
import os
from pathlib import Path
import uuid


_active_work = ContextVar("active_work", default=None)


@contextmanager
def locked_work(root, directory):
    # Readers close inherited descriptors. Keep the identity from the locked
    # directory so the same check also works inside a read-only worker.
    token = _active_work.set((root, os.fstat(directory)))
    try:
        check_work()
        yield
    finally:
        _active_work.reset(token)


def check_work():
    work = _active_work.get()
    if work:
        root, expected = work
        if not os.path.samestat(expected, root.lstat()):
            raise ValueError("Trip folder changed.")


def write_json_atomic(path: Path, payload: object) -> None:
    """Keep the previous document intact and never redirect a pending rename."""
    check_work()
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        check_work()
        temporary = ".vc-" + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            check_work()
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
            raise
    finally:
        os.close(directory)
