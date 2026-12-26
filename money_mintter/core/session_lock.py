from __future__ import annotations

import os


class SessionLock:
    """Local exclusive lock held until release or process exit.

    Keep the file in place. Unlinking a locked file can let a second process
    acquire a different inode under the same name. Age never overrides a holder.
    """
    def __init__(self, path: str, stale_hours: float = 12.0) -> None:
        self.path = path
        self.stale_hours = stale_hours  # retained for compatibility
        self._fd: int | None = None

    def acquire(self) -> bool:
        if self._fd is not None:
            return False
        fd = None
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fd = fd
            return True
        except OSError:
            if fd is not None:
                os.close(fd)
            return False

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
