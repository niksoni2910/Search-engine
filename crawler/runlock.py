"""Stop two runs of the same job from working on the same files at once."""
from __future__ import annotations

import datetime as dt
import os
from contextlib import contextmanager
from pathlib import Path


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def run_lock(path: Path, stale_hours: float = 6):
    """Hold `path` as a lock file for the duration of the block.

    A lock older than `stale_hours` is assumed to be left over from a run
    that crashed or was killed, and is taken over.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        age = dt.datetime.now().timestamp() - path.stat().st_mtime
        if age < stale_hours * 3600:
            holder = path.read_text(encoding="utf-8", errors="replace").strip()
            raise AlreadyRunning(f"another run is in progress ({holder}); lock file: {path}")
        path.unlink(missing_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"pid {os.getpid()} since {dt.datetime.now():%Y-%m-%d %H:%M}")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)
