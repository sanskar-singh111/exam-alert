"""Make sure only one copy runs at a time (two copies could double-send alerts)."""

from __future__ import annotations

import os
from pathlib import Path


class SingleInstance:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh   # the OS releases the lock when this process exits
        return True

    def release(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None
