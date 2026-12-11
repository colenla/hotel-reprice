"""Exclusive file lock, dead-PID recovery only; NEVER evict a live writer by age.

An OS flock on a separate stable guard serializes creation/removal, preventing
stale-file cleanup from unlinking another contender's newly acquired lock.
No pipeline-lock calls here: global ordering stays pipeline -> write.
"""
from __future__ import annotations
import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path


def holder_alive(path: Path) -> bool:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return False
    try:
        pid = int(text.split("pid=", 1)[1].split()[0])
        if pid <= 0:
            return True
    except (ValueError, IndexError):
        return True  # ambiguous/corrupt => operator investigation, never steal
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class WriteLock:
    def __init__(self, path: Path, timeout_s: float = 120.0):
        self.path = path
        self.timeout_s = timeout_s
        self._fd = None

    @contextmanager
    def _guard(self):
        fd = os.open(str(self.path) + ".guard", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_s
        while True:
            with self._guard():
                if self.path.exists() and not holder_alive(self.path):
                    self.path.unlink()  # only guard holder can reclaim/create
                try:
                    self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.write(self._fd, f"pid={os.getpid()} ts={time.time()}\n".encode())
                    return self
            if time.monotonic() >= deadline:
                raise TimeoutError(f"lock busy: {self.path}")
            time.sleep(0.05)

    def __exit__(self, *exc):
        if self._fd is not None:
            try:
                with self._guard():
                    try:
                        if os.fstat(self._fd).st_ino == self.path.stat().st_ino:
                            self.path.unlink()
                    except FileNotFoundError:
                        pass
            finally:
                os.close(self._fd)
                self._fd = None
