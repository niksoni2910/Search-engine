"""Stop two runs of the same job from working on the same files at once."""
from __future__ import annotations

import datetime as dt
import os
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt

    _LOCK_AT = 1 << 30      # far past the text, so another process can still read who holds the lock

    def _lock(fd: int) -> None:
        os.lseek(fd, _LOCK_AT, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_AT, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def run_lock(path: Path):
    """Hold `path` as a lock file for the duration of the block.

    The operating system holds the lock and lets go of it when the process
    ends, however it ends, so a crashed run never blocks the next one and a
    long run is never taken for a crashed one. The file itself stays behind,
    and means nothing on its own.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        try:
            _lock(fd)
        except OSError:
            holder = path.read_text(encoding="utf-8", errors="replace").strip()
            raise AlreadyRunning(f"another run is in progress ({holder}); lock file: {path}") from None
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"pid {os.getpid()} since {dt.datetime.now():%Y-%m-%d %H:%M}".encode("utf-8"))
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
