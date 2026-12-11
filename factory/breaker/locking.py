"""Advisory file locks (fcntl.flock) for shared state/queue/outbox files.

`locked(path)` takes an exclusive lock on `<path>.lock`. It is re-entrant
within a process (nested calls on the same path reuse the held lock), so a
breaker transition can hold the health lock while the store writes.
"""
import contextlib
import fcntl
import os
import threading

_held = {}
_mutex = threading.RLock()


@contextlib.contextmanager
def locked(path: str):
    lock_path = os.path.abspath(path) + ".lock"
    with _mutex:
        if lock_path in _held:
            _held[lock_path][1] += 1
            try:
                yield
            finally:
                _held[lock_path][1] -= 1
            return
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            _held[lock_path] = [fd, 1]
            try:
                yield
            finally:
                del _held[lock_path]
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
