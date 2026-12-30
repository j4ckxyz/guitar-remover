"""Background worker: runs jobs one at a time off the UI thread. Songs added in the
window and songs sent by agents share this one queue, worker and loaded model."""
from __future__ import annotations

import itertools
import queue
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from .models import Cancelled
from .separator import JobConfig, JobResult, preset_cost


IDLE_UNLOAD = 300.0  # seconds without work before the model's memory is given back
SONG, AGENT = 0, 1  # priorities: the person at the computer goes first


class Listener:
    """What the agent API gets told about its jobs, instead of the window. Called from
    the worker thread, or from whichever thread cancels a waiting job."""

    def started(self) -> None: ...
    def progress(self, stage: str, frac: float) -> None: ...
    def finished(self, result: JobResult) -> None: ...
    def failed(self, exc: Exception, message: str) -> None: ...
    def cancelled(self) -> None: ...


@dataclass
class Job:
    id: int
    src: Path
    cfg: JobConfig
    listener: Listener | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    running: bool = False


class Runner(QThread):
    """Owns the Separator (and so the loaded model). Signals arrive on the UI thread."""

    ready = Signal(object)  # Hardware
    broken = Signal(str, str)  # the engine can't start: message, details
    started_job = Signal(int)
    progress = Signal(int, str, float)
    finished_job = Signal(int, object)  # JobResult
    failed_job = Signal(int, str, str)  # message, details
    cancelled_job = Signal(int)
    agent_busy = Signal(bool)
    idle = Signal()

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._ids = itertools.count(1)
        self._jobs: dict[int, Job] = {}
        self._lock = threading.Lock()
        self.hardware = None
        self.separator = None
        self.error: str | None = None
        self.current: int | None = None

    # -- called from any thread ----------------------------------------------
    def submit(self, src: Path, cfg: JobConfig, listener: Listener | None = None) -> int:
        job = Job(next(self._ids), src, cfg, listener)
        with self._lock:
            self._jobs[job.id] = job
        self._queue.put((AGENT if listener else SONG, job.id))
        return job.id

    def cancel(self, job_id: int) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.cancel.set()
            if job.running:
                return  # the worker reports it once it has stopped
            del self._jobs[job_id]
        # Still waiting: say so now, not when the song ahead of it is done.
        self._report(job, "cancelled")

    def cancel_all(self) -> None:
        with self._lock:
            ids = list(self._jobs)
        for job_id in ids:
            self.cancel(job_id)

    def stop(self, wait_ms: int = 15000) -> bool:
        """Cancel everything. False if the worker is still busy inside a library call."""
        self.cancel_all()
        self._queue.put((-1, 0))
        return self.wait(wait_ms)

    def pending(self) -> int:
        with self._lock:
            return len(self._jobs)

    # -- worker thread -------------------------------------------------------
    def run(self):
        # Importing torch takes a few seconds; do it here, not on the UI thread.
        try:
            from . import hardware
            from .separator import Separator, sweep_temp
            from .worklock import turn

            sweep_temp()
            self.hardware = hardware.detect()
            self.separator = Separator(self.settings.models_dir, turn)
        except Exception as exc:
            self.error = f"The separation engine couldn't start: {_friendly(exc)}"
            self.broken.emit(self.error, traceback.format_exc())
        else:
            self.ready.emit(self.hardware)

        while True:
            try:
                _, job_id = self._queue.get(timeout=IDLE_UNLOAD)
            except queue.Empty:
                if self.separator is not None:
                    self.separator.unload()
                continue
            if job_id == 0:
                break
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None:
                    continue  # cancelled while it waited
                job.running = True
                self.current = job.id
            self._run_one(job)
            if self._queue.empty():
                self.idle.emit()

    def _run_one(self, job: Job) -> None:
        self._report(job, "started")
        try:
            if self.error:
                raise RuntimeError(self.error)
            outcome = ("finished", self._run_job(job))
        except Cancelled:
            outcome = ("cancelled",)
        except MemoryError as exc:
            outcome = ("failed", exc, "Ran out of memory. Try the Light power setting or "
                       "close other apps.", traceback.format_exc())
        except Exception as exc:
            outcome = ("failed", exc, _friendly(exc), traceback.format_exc())
        with self._lock:
            self._jobs.pop(job.id, None)
            self.current = None
        self._report(job, *outcome)

    def _report(self, job: Job, what: str, *args) -> None:
        if job.listener is not None:
            if what == "started":
                self.agent_busy.emit(True)
            elif job.running:
                self.agent_busy.emit(False)
            if what == "failed":
                args = args[:2]
            try:
                getattr(job.listener, what)(*args)
            except Exception:  # must never take the worker down
                traceback.print_exc()
        elif what == "started":
            self.started_job.emit(job.id)
        elif what == "finished":
            self.finished_job.emit(job.id, *args)
        elif what == "cancelled":
            self.cancelled_job.emit(job.id)
        else:
            _exc, message, details = args
            self.failed_job.emit(job.id, message, details)

    def _run_job(self, job: Job) -> JobResult:
        from . import hardware
        from .output_index import OutputIndex

        s, agent = self.settings, job.listener is not None
        device = s.get("device")
        if device == "auto" and not s.get("use_gpu"):
            device = "cpu"
        power = s.get("power")
        plan = hardware.plan_resources(self.hardware, power, device, s.get("threads"),
                                       s.get("segment"))
        if agent:
            # Leave room for whoever is using the computer, and keep blocks small.
            light = hardware.plan_resources(self.hardware, hardware.POWER_LIGHT, device,
                                            0, s.get("segment"))
            plan.threads = min(plan.threads, light.threads)
            plan.workers = 0
            plan.block_seconds = min(plan.block_seconds, light.block_seconds)
        self.separator.models_dir = s.models_dir

        def progress(stage: str, frac: float):
            if agent:
                job.listener.progress(stage, frac)
            else:
                self.progress.emit(job.id, stage, frac)

        cache = s.stem_cache()
        cache.read_only = agent  # an agent's results expire, so nothing else keeps a copy
        result = self.separator.run(job.src, job.cfg, plan, progress, job.cancel, cache,
                                    None if agent else OutputIndex())
        # Learn how fast this machine is, for future time estimates.
        cost = preset_cost(job.cfg.shifts, job.cfg.overlap)
        if result.audio_seconds > 20 and not result.cached and not agent:
            s.record_speed(result.device, job.cfg.model_ref,
                           result.separate_seconds / result.audio_seconds / cost)
        return result


def _friendly(exc: Exception) -> str:
    msg = str(exc).strip() or type(exc).__name__
    low = (type(exc).__name__ + " " + msg).lower()
    if "out of memory" in low:
        return "Ran out of memory. Try the Light power setting in Settings."
    if isinstance(exc, PermissionError):
        return f"No permission to save here: {exc.filename or 'the chosen folder'}"
    if any(k in low for k in ("connecterror", "name resolution", "network", "timed out",
                              "connection", "offlinemode")):
        return ("Couldn't download the separation model. It is needed once: connect to the "
                "internet and try again.")
    if "no space left" in low or "not enough space" in low or "disk quota" in low:
        return "There isn't enough free disk space for this song."
    return msg.splitlines()[0][:300]
