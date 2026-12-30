"""Starts and stops the agent API around a Runner: the desktop app's own, or one made
for `guitar-remover api serve`."""
from __future__ import annotations

import threading

from .config import HOST, base_dir, load_limits, private_dir
from .jobs import JobManager
from .server import ApiServer
from .tokens import TokenStore

SWEEP_SECONDS = 15
POLL_SECONDS = 0.5  # how often late connections are looked for


class ServiceError(RuntimeError):
    pass


class ApiService:
    def __init__(self, settings, runner):
        self.settings, self.runner = settings, runner
        self.server: ApiServer | None = None
        self.jobs: JobManager | None = None
        self._lock = None
        self._stop = threading.Event()

    @property
    def address(self) -> str | None:
        return f"http://{HOST}:{self.server.server_port}" if self.server else None

    def start(self, port: int | None = None) -> str:
        from PySide6.QtCore import QLockFile
        if self.server:
            return self.address
        port = self.settings.get("api_port") if port is None else port
        lock = None
        try:
            folder = private_dir(base_dir())
            lock = QLockFile(str(folder / "server.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise ServiceError("Agent access is already running in another copy of the app.")
            limits, tokens = load_limits(folder), TokenStore(folder)
            jobs = JobManager(folder, limits, tokens, self.runner, self.settings)
            server = ApiServer(port, limits, tokens, jobs)
        except (OSError, OverflowError) as exc:
            if lock is not None:
                lock.unlock()
            raise ServiceError(f"Agent access couldn't start on port {port}: "
                               f"{getattr(exc, 'strerror', None) or exc}") from exc
        except ValueError as exc:
            lock.unlock()
            raise ServiceError(str(exc)) from exc
        self.server, self.jobs, self._lock = server, jobs, lock
        jobs.recover()
        self._stop = threading.Event()
        threading.Thread(target=server.serve_forever, args=(POLL_SECONDS,), name="agent-api",
                         daemon=True).start()
        threading.Thread(target=self._sweep, args=(self._stop, jobs), name="agent-api-sweep",
                         daemon=True).start()
        return self.address

    @staticmethod
    def _sweep(stop: threading.Event, jobs: JobManager) -> None:
        import sys
        while not stop.wait(SWEEP_SECONDS):
            try:
                jobs.sweep()
            except OSError as exc:
                print(f"api: clean-up failed: {type(exc).__name__}", file=sys.stderr)

    def stop(self) -> None:
        if not self.server:
            return
        self._stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.jobs.stop()
        self._lock.unlock()
        self.server = self.jobs = self._lock = None
