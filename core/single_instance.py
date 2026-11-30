"""
One running copy per folder. Two copies of a bot would both act on the same signal.

Uses an OS file lock, not a PID file: the operating system releases it when the
process dies for any reason, so a crash or power cut never leaves the bot locked out.
"""
import os
from pathlib import Path


def acquire_lock(path):
    """Return the open lock file (keep a reference while running), or None if it is held."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle
