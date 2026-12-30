"""One separation at a time on this computer, even when the desktop app and the agent
API run as separate programs. Each would otherwise plan to use the whole machine."""
from __future__ import annotations

import contextlib
import threading
from pathlib import Path


def default_path() -> Path:
    from PySide6.QtCore import QStandardPaths
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    return Path(base or Path.home() / ".guitar-remover") / "separation.lock"


@contextlib.contextmanager
def turn(progress, cancel: threading.Event, path: Path | None = None):
    """Wait for our turn, still cancellable. A crashed holder is detected and ignored."""
    from PySide6.QtCore import QLockFile

    from .models import Cancelled
    path = path or default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path))
    lock.setStaleLockTime(0)  # only stale when its process is gone, however long it takes
    waiting = False
    while not lock.tryLock(250):
        if lock.error() != QLockFile.LockError.LockFailedError:
            break  # can't use a lock file here (read-only folder, say): carry on without
        if cancel.is_set():
            raise Cancelled()
        if not waiting:
            progress("Waiting for another separation on this computer…", -1)
            waiting = True
    try:
        yield
    finally:
        if lock.isLocked():
            lock.unlock()
