"""Nonblocking host-local ownership for the supervised attention CLI."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .contracts import AttentionContractError


def _single_regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _claim(fd: int) -> Callable[[], None] | None:
    try:
        if os.name == "posix":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None
        if os.name == "nt":
            import msvcrt
            # The first byte may be beyond EOF; never truncate the file.
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return lambda: msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except ImportError as exc:
        raise AttentionContractError("LOCAL_WORKER_LOCK_UNSUPPORTED") from exc
    except OSError as exc:
        contention = (errno.EAGAIN, errno.EWOULDBLOCK)
        if os.name == "nt":
            contention += (errno.EACCES, errno.EDEADLK)
        if exc.errno in contention:
            raise AttentionContractError("LOCAL_WORKER_ALREADY_RUNNING") from exc
        raise
    raise AttentionContractError("LOCAL_WORKER_LOCK_UNSUPPORTED")


@contextmanager
def local_worker(db_path: Path, journal_path: Path) -> Iterator[Path]:
    """Hold one worker per canonical SessionDB on a trusted local disk."""
    path = db_path.resolve(strict=True)
    if not _single_regular(path.lstat()):
        raise AttentionContractError("LOCAL_WORKER_DB_ALIAS_OR_INVALID")
    lock_path = path.with_name(path.name + ".attention-worker.lock")
    journal = journal_path.resolve()
    if journal == lock_path or (
        lock_path.exists() and journal.exists() and lock_path.samefile(journal)
    ):
        raise AttentionContractError("LOCAL_WORKER_JOURNAL_LOCK_CONFLICT")
    try:
        existing = lock_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not _single_regular(existing) or existing.st_size != 0:
            raise AttentionContractError("LOCAL_WORKER_LOCK_ALIAS_OR_INVALID")

    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        info = os.fstat(fd)
        visible = lock_path.lstat()
        if (
            not _single_regular(info) or not _single_regular(visible)
            or info.st_size != 0 or not os.path.samestat(info, visible)
        ):
            raise AttentionContractError("LOCAL_WORKER_LOCK_ALIAS_OR_INVALID")
        release = _claim(fd)
        try:
            yield path
        finally:
            if release is not None:
                release()
    finally:
        # Closing, including on process exit, releases the OS lock. Never
        # unlink this persistent sidecar: another worker may already own it.
        os.close(fd)
