"""Agent jobs: checked uploads in, separated parts out, each in a private folder that
only its owner's token can see and that deletes itself."""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO

import psutil

from .. import audio_io, models
from ..runner import Listener
from ..separator import PARTS, QUALITY_PRESETS, JobConfig, ordered
from .config import MB, Limits, private_dir, write_private
from .tokens import Client, TokenStore

QUALITIES = {label.lower(): (shifts, overlap) for shifts, overlap, label, _ in QUALITY_PRESETS}
BYTES_PER_SAMPLE = {"wav16": 2, "wav24": 3, "wav32f": 4, "flac": 3, "mp3": 1}
ACTIVE = ("queued", "running")
JOB_ID = re.compile(r"job_[0-9a-f]{32}")
UPLOAD = "upload"  # name on disk: nothing the client sends ever becomes a path


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retry_after = retry_after


@dataclass
class Options:
    parts: list[str]
    leave_out: list[str]
    format: str = "flac"
    quality: str = "balanced"
    sample_rate: str = "model"

    @classmethod
    def parse(cls, q: dict[str, str]) -> Options:
        def names(key: str, default: str) -> list[str]:
            v = q.get(key, default).lower()
            if v in ("all", "none"):
                return list(PARTS) if v == "all" else []
            got = v.split(",")
            if bad := [p for p in got if p not in PARTS]:
                raise ApiError(400, "bad_option", f"{key}: unknown part {bad[0][:20]!r}. Use "
                               f"{', '.join(PARTS)}, all or none.")
            return list(ordered(got))

        def one_of(key: str, allowed, default: str) -> str:
            v = q.get(key, default).lower()
            if v not in allowed:
                raise ApiError(400, "bad_option", f"{key} must be one of: {', '.join(allowed)}.")
            return v

        o = cls(names("parts", "guitar"), names("leave_out", "guitar"),
                one_of("format", list(audio_io.FORMATS), "flac"),
                one_of("quality", list(QUALITIES), "balanced"),
                one_of("sample_rate", ["model", "source"], "model"))
        if not o.parts and not o.leave_out:
            raise ApiError(400, "bad_option", "Ask for at least one part, or for a backing "
                           "track with leave_out.")
        return o

    @property
    def files(self) -> int:
        return len(self.parts) + bool(self.leave_out)


@dataclass
class ApiJob:
    id: str
    client: str
    name: str
    options: dict
    sha256: str
    upload_bytes: int
    duration: float | None
    created: float
    status: str = "queued"
    stage: str = ""
    progress: float = 0.0
    started: float | None = None
    finished: float | None = None
    expires: float | None = None
    attempts: int = 0
    estimate: int = 0  # bytes the results may take
    error: dict | None = None
    files: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def looks_like_audio(head: bytes) -> bool:
    """The container's signature. FFmpeg has the last word; this turns most wrong files
    away after a few bytes."""
    return (head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE"
            or head[:4] in (b"fLaC", b"OggS") or head[:3] == b"ID3"
            or head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC")
            or head[4:8] == b"ftyp"
            or len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)


class _Window:
    """Counts events per key in a sliding window."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.events: dict[str, deque[float]] = defaultdict(deque)

    def hit(self, key: str, limit: int, now: float | None = None) -> int:
        """0 and counted if allowed, else the seconds to wait."""
        now = time.monotonic() if now is None else now
        q = self.events[key]
        while q and q[0] <= now - self.seconds:
            q.popleft()
        if len(q) >= limit:
            return max(1, math.ceil(q[0] + self.seconds - now))
        q.append(now)
        return 0


class _Events(Listener):
    def __init__(self, manager: JobManager, job_id: str):
        self.m, self.id = manager, job_id

    def started(self):
        self.m._on_started(self.id)

    def progress(self, stage, frac):
        self.m._on_progress(self.id, stage, frac)

    def finished(self, result):
        self.m._on_finished(self.id, result)

    def failed(self, exc, message):
        self.m._on_failed(self.id, exc)

    def cancelled(self):
        self.m._on_cancelled(self.id)


class JobManager:
    def __init__(self, folder: Path, limits: Limits, tokens: TokenStore, runner, settings):
        self.root = private_dir(private_dir(folder) / "jobs")
        self.limits, self.tokens = limits, tokens
        self.runner, self.settings = runner, settings
        self._lock = threading.RLock()
        self.jobs: dict[str, ApiJob] = {}
        self._running: dict[str, int] = {}  # job -> its number in the shared queue
        self._deadlines: dict[str, float] = {}
        self._why: dict[str, str] = {}  # why we asked for a job to stop
        self._purge: set[str] = set()  # deleted by the client, but still stopping
        self._uploading: dict[str, int] = defaultdict(int)
        self._downloading: dict[str, int] = defaultdict(int)
        self._reserved = 0  # bytes promised to uploads that are under way
        self._per_hour = _Window(3600)
        self.stopping = False

    # -- starting, stopping and cleaning up ----------------------------------
    def recover(self) -> None:
        """Pick up where the last run ended. A job that was running gets one more try,
        in case the computer simply shut down; after that it may be what crashed it."""
        with self._lock:
            self._recover()
        self.sweep()

    def _recover(self) -> None:
        for d in sorted(self.root.iterdir()):
            if not JOB_ID.fullmatch(d.name) or d.is_symlink():
                continue
            try:
                job = ApiJob(**json.loads((d / "job.json").read_text(encoding="utf-8")))
                Options(**job.options)
                if job.id != d.name:
                    raise ValueError("wrong id")
            except (OSError, ValueError, TypeError):
                shutil.rmtree(d, ignore_errors=True)  # an upload that never finished
                continue
            self.jobs[job.id] = job
            if job.status not in ACTIVE:
                continue
            shutil.rmtree(d / "out", ignore_errors=True)
            if job.attempts >= 2 or not (d / UPLOAD).is_file():
                self._end(job, "failed", "interrupted", "The computer or the app stopped while "
                          "this job was running. Send it again.")
            else:
                job.status, job.progress = "queued", 0.0
                self._submit(job)

    def stop(self) -> None:
        """Stop working. Unfinished jobs stay queued for the next start."""
        with self._lock:
            self.stopping = True
            numbers = list(self._running.values())
        for n in numbers:
            self.runner.cancel(n)

    def sweep(self) -> None:
        """Expired results, jobs that run too long, and everything that belonged to a
        client whose access was taken away."""
        now = time.time()
        with self._lock:
            clients = {c.id for c in self.tokens.clients()}
            sure = self.tokens.readable  # a list we can't read takes nobody's jobs away
            for job in list(self.jobs.values()):
                if sure and job.client not in clients:
                    self._remove(job)
                elif job.status in ACTIVE:
                    if time.monotonic() > self._deadlines.get(job.id, math.inf):
                        self._stop_job(job, "timeout")
                elif job.expires and now >= job.expires:
                    self._remove(job)
            known = set(self.jobs) | self._purge
            for d in self.root.iterdir():  # leftovers, e.g. files Windows held open
                if (JOB_ID.fullmatch(d.name) and d.name not in known
                        and now - d.lstat().st_mtime > self.limits.upload_seconds + 60):
                    shutil.rmtree(d, ignore_errors=True)

    # -- taking in a song -------------------------------------------------------
    def _check_room(self, client: Client, keep: int, work: int = 0) -> None:
        """``keep``: bytes to store until the job expires. ``work``: only while it runs."""
        lim = self.limits
        mine = [j for j in self.jobs.values() if j.client == client.id]
        active = [j for j in self.jobs.values() if j.status in ACTIVE]

        def stored(jobs) -> int:
            return sum(j.estimate if j.status in ACTIVE else sum(f["bytes"] for f in j.files)
                       for j in jobs)
        if sum(j.status in ACTIVE for j in mine) >= lim.active_jobs_per_client:
            raise ApiError(429, "too_many_jobs", f"You already have {lim.active_jobs_per_client} "
                           "unfinished jobs. Wait for one to finish.", 30)
        if len(active) >= lim.active_jobs:
            raise ApiError(503, "queue_full", "The queue is full. Try again later.", 120)
        if keep > min(lim.stored_mb_per_client, lim.stored_mb) * MB:
            raise ApiError(413, "results_too_large", "The results would be too large. Ask for "
                           "fewer parts, FLAC, or the model's sample rate.")
        if stored(mine) + keep > lim.stored_mb_per_client * MB:
            raise ApiError(429, "storage_full", "Your results are using all the space you are "
                           "allowed. Delete jobs you have collected.", 300)
        if stored(self.jobs.values()) + keep > lim.stored_mb * MB:
            raise ApiError(503, "storage_full", "No room for more results at the moment.", 600)
        promised = self._reserved + sum(j.estimate for j in active)
        for where in (self.root, Path(tempfile.gettempdir())):
            if shutil.disk_usage(where).free - promised - keep - work < lim.free_disk_mb * MB:
                raise ApiError(503, "disk_low", "This computer is low on disk space.", 600)
        if psutil.virtual_memory().available < lim.free_memory_mb * MB:
            raise ApiError(503, "memory_low", "This computer is low on memory.", 60)

    @contextlib.contextmanager
    def admit(self, client: Client, length: int):
        """Every check that is possible before reading the song. Holds an upload slot."""
        lim = self.limits
        if length > lim.max_upload_mb * MB:
            raise ApiError(413, "too_large", f"Files can be up to {lim.max_upload_mb} MB.")
        if self.model() is None:
            raise ApiError(503, "model_missing", "The separation model isn't on this computer "
                           "yet. Run 'guitar-remover api setup' there.", 3600)
        with self._lock:
            if self.stopping:
                raise ApiError(503, "stopping", "The app is closing.", 60)
            self._check_room(client, length)
            if self._uploading[client.id] >= lim.uploads_per_client:
                raise ApiError(429, "too_many_uploads", "Send one file at a time.", 10)
            if sum(self._uploading.values()) >= lim.uploads:
                raise ApiError(503, "busy", "Other files are being sent. Try again shortly.", 10)
            if wait := self._per_hour.hit(client.id, lim.jobs_per_hour):
                raise ApiError(429, "hourly_limit", f"You can send {lim.jobs_per_hour} songs an "
                               "hour.", wait)
            self._uploading[client.id] += 1
            self._reserved += length
        try:
            yield
        finally:
            with self._lock:
                self._uploading[client.id] -= 1
                self._reserved -= length

    def receive(self, client: Client, name: str, options: Options, body: BinaryIO,
                length: int) -> tuple[ApiJob, bool]:
        """Store, check and queue an upload (inside ``admit``). Returns the job, and
        whether it is an earlier one for the same song and options."""
        job_id = f"job_{secrets.token_hex(16)}"
        d = self.root / job_id
        d.mkdir(mode=0o700)
        try:
            digest = self._store(d / UPLOAD, body, length)
            duration = self._inspect(d / UPLOAD)
            rate = 48000 if options.sample_rate == "model" else self.limits.max_samplerate
            if options.sample_rate == "source" and (info := audio_io.probe(d / UPLOAD, True)):
                rate = info.samplerate
            seconds = duration or self.limits.max_minutes * 60
            estimate = int(options.files * seconds * rate * 2 * BYTES_PER_SAMPLE[options.format])
            work = int(seconds * 44100 * 2 * 4 * (len(PARTS) + 1))
            opts = asdict(options)
            with self._lock:
                for j in self.jobs.values():
                    if (j.client == client.id and j.sha256 == digest and j.options == opts
                            and j.status in (*ACTIVE, "done")):
                        shutil.rmtree(d, ignore_errors=True)
                        return j, True
                self._check_room(client, estimate, work)
                job = ApiJob(job_id, client.id, name, opts, digest, length, duration,
                             time.time(), estimate=estimate)
                self._save(job)
                self.jobs[job_id] = job
                self._submit(job)
            return job, False
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise

    @staticmethod
    def _store(path: Path, body: BinaryIO, length: int) -> str:
        digest, left, head = hashlib.sha256(), length, b""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     0o600)
        with os.fdopen(fd, "wb") as fh:
            while left:
                chunk = body.read(min(left, 1 << 16))
                if not chunk:
                    raise ApiError(400, "incomplete", "The file didn't arrive completely.")
                if not head:
                    head = chunk[:16]
                    if not looks_like_audio(head):
                        raise _not_audio()
                fh.write(chunk)
                digest.update(chunk)
                left -= len(chunk)
        return digest.hexdigest()

    def _inspect(self, path: Path) -> float | None:
        """Refuse what the file itself admits to. What it hides is caught while decoding."""
        lim, info = self.limits, audio_io.probe(path, untrusted=True)
        if info is None:
            raise _not_audio()
        if info.duration and info.duration > lim.max_minutes * 60:
            raise ApiError(413, "too_long", f"Songs can be up to {lim.max_minutes:g} minutes.")
        if not lim.min_samplerate <= info.samplerate <= lim.max_samplerate:
            raise ApiError(415, "unsupported_audio", f"The sample rate must be between "
                           f"{lim.min_samplerate} and {lim.max_samplerate} Hz.")
        if info.channels > lim.max_channels:
            raise ApiError(415, "unsupported_audio", f"At most {lim.max_channels} channels.")
        return info.duration

    # -- running -------------------------------------------------------------
    def model(self) -> str | None:
        """The model to use: the one chosen in the app if it is a known one, and only if
        it is already here. An agent can never cause a download."""
        ref = self.settings.get("model")
        for m in (ref, models.DEFAULT_MODEL):
            if m in models.CATALOG and models.is_downloaded(self.settings.models_dir, m):
                return m
        return None

    def _submit(self, job: ApiJob) -> None:
        """Hand the job to the shared worker. Needs the lock: it may start at once."""
        o, d = Options(**job.options), self.root / job.id
        shifts, overlap = QUALITIES[o.quality]
        target = (o.leave_out or o.parts)[0]
        cfg = JobConfig(
            model_ref=self.model() or models.DEFAULT_MODEL,
            target_stem="auto" if target == "guitar" else target,
            shifts=shifts, overlap=overlap, also_remove=tuple(o.leave_out[1:]),
            save_parts=tuple(o.parts), save_backing=bool(o.leave_out), fmt=o.format,
            output_dir=d / "out", folder_per_song=False,
            match_rate=o.sample_rate == "source", untrusted=True,
            max_seconds=self.limits.max_minutes * 60, title=job.name)
        self._running[job.id] = self.runner.submit(d / UPLOAD, cfg, _Events(self, job.id))

    def _on_started(self, job_id: str) -> None:
        with self._lock:
            if job := self.jobs.get(job_id):
                job.status, job.started = "running", time.time()
                job.attempts += 1
                self._deadlines[job_id] = time.monotonic() + self.limits.job_minutes * 60
                self._save(job)

    def _on_progress(self, job_id: str, stage: str, frac: float) -> None:
        with self._lock:
            if (job := self.jobs.get(job_id)) and job_id not in self._why:
                job.stage = stage
                if stage == "Separating":
                    job.progress = round(max(frac, 0.0), 3)
                elif stage.startswith("Waiting"):  # not this job's fault
                    self._deadlines[job_id] = time.monotonic() + self.limits.job_minutes * 60

    def _on_finished(self, job_id: str, result) -> None:
        files, seen = [], set()
        try:
            for path in (result.backing, *result.stems, result.guitar):
                if path is None:
                    continue
                label = path.stem.removeprefix(f"{UPLOAD} - ")
                key = "backing" if path == result.backing else label.lower()
                if key in seen:  # the guitar, which a complete set holds twice
                    path.unlink(missing_ok=True)
                    continue
                seen.add(key)
                with open(path, "rb") as fh:
                    digest = hashlib.file_digest(fh, "sha256") if sys.version_info >= (3, 11) \
                        else _digest_file(fh)
                files.append({"id": key, "label": label, "bytes": path.stat().st_size,
                              "sha256": digest.hexdigest(),
                              "path": path.relative_to(self.root / job_id).as_posix()})
        except OSError as exc:
            return self._on_failed(job_id, exc)
        with self._lock:
            if job := self.jobs.get(job_id):
                job.files, job.progress = files, 1.0
                job.notes = [n for n in result.notes if "clipping" in n or "separate" in n]
                self._end(job, "done")
            else:
                self._finish_purge(job_id)

    def _on_failed(self, job_id: str, exc: Exception) -> None:
        # Only messages meant for people leave this computer: others can hold local paths.
        if isinstance(exc, audio_io.TooLong):
            code, message = "too_long", str(exc)
        elif isinstance(exc, audio_io.AudioError):
            code, message = "bad_audio", str(exc).splitlines()[0]
        elif isinstance(exc, MemoryError) or "out of memory" in str(exc).lower():
            code, message = "out_of_memory", "This computer ran out of memory."
        elif isinstance(exc, OSError):
            code, message = "storage_full", "The results couldn't be saved on this computer."
        else:
            code, message = "internal", "The separation failed on this computer."
        print(f"api: {job_id} failed: {type(exc).__name__}", file=sys.stderr)
        with self._lock:
            if job := self.jobs.get(job_id):
                self._end(job, "failed", code, message)
            else:
                self._finish_purge(job_id)

    def _on_cancelled(self, job_id: str) -> None:
        with self._lock:
            job, why = self.jobs.get(job_id), self._why.pop(job_id, None)
            if job is None:
                self._finish_purge(job_id)
            elif why == "timeout":
                self._end(job, "failed", "timeout", "The job took too long. Try a shorter song "
                          "or a faster quality.")
            elif why is None and self.stopping:
                if job.status == "running":
                    job.attempts -= 1  # closing the app isn't a crash
                job.status = "queued"
                self._forget_run(job_id)
                self._save(job)
            else:
                self._end(job, "cancelled")

    def _end(self, job: ApiJob, status: str, code: str | None = None,
             message: str | None = None) -> None:
        d = self.root / job.id
        job.status, job.stage, job.finished = status, "", time.time()
        job.error = {"code": code, "message": message} if code else None
        hours = self.limits.results_hours if status == "done" else self.limits.failed_hours
        job.expires = job.finished + hours * 3600
        self._forget_run(job.id)
        (d / UPLOAD).unlink(missing_ok=True)  # the song itself isn't needed any more
        if status != "done":
            shutil.rmtree(d / "out", ignore_errors=True)
        self._save(job)

    def _forget_run(self, job_id: str) -> None:
        for d in (self._running, self._deadlines, self._why):
            d.pop(job_id, None)

    def _save(self, job: ApiJob) -> None:
        try:
            write_private(self.root / job.id / "job.json", json.dumps(asdict(job)))
        except OSError as exc:
            print(f"api: couldn't save {job.id}: {type(exc).__name__}", file=sys.stderr)

    def _stop_job(self, job: ApiJob, why: str) -> None:
        self._why[job.id] = why
        self.runner.cancel(self._running.get(job.id, -1))

    def _remove(self, job: ApiJob) -> None:
        del self.jobs[job.id]
        if job.id in self._running:
            self._purge.add(job.id)  # its folder goes once the worker has let go of it
            self._stop_job(job, "deleted")
        else:
            shutil.rmtree(self.root / job.id, ignore_errors=True)

    def _finish_purge(self, job_id: str) -> None:
        self._purge.discard(job_id)
        self._forget_run(job_id)
        shutil.rmtree(self.root / job_id, ignore_errors=True)

    # -- what a client can ask for its own jobs ----------------------------------
    def get(self, client: Client, job_id: str) -> ApiJob:
        with self._lock:
            job = self.jobs.get(job_id)
            # Somebody else's job looks exactly like one that doesn't exist.
            if job is None or job.client != client.id:
                raise ApiError(404, "not_found", "No such job.")
            return job

    def list(self, client: Client) -> list[ApiJob]:
        with self._lock:
            return sorted((j for j in self.jobs.values() if j.client == client.id),
                          key=lambda j: j.created, reverse=True)

    def cancel(self, client: Client, job_id: str) -> ApiJob:
        with self._lock:
            job = self.get(client, job_id)
            if job.status in ACTIVE:
                job.stage = "Cancelling"
                self._stop_job(job, "client")
            return job

    def delete(self, client: Client, job_id: str) -> None:
        with self._lock:
            self._remove(self.get(client, job_id))

    @contextlib.contextmanager
    def open_file(self, client: Client, job_id: str, file_id: str):
        """(open file, its record, name to save it under)"""
        with self._lock:
            job = self.get(client, job_id)
            if job.status != "done":
                raise ApiError(409, "not_ready", f"This job is {job.status}.",
                               10 if job.status in ACTIVE else None)
            rec = next((f for f in job.files if f["id"] == file_id), None)
            if rec is None:
                raise ApiError(404, "not_found", "No such file.")
            if self._downloading[client.id] >= self.limits.downloads_per_client:
                raise ApiError(429, "too_many_downloads", "Download fewer files at once.", 10)
            try:
                fd = os.open(self.root / job.id / rec["path"], os.O_RDONLY
                             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            except OSError:  # removed or replaced behind our back
                raise ApiError(410, "gone", "This file is no longer there.") from None
            self._downloading[client.id] += 1
        try:
            with os.fdopen(fd, "rb") as fh:
                yield fh, rec, file_name(job, rec)
        finally:
            with self._lock:
                self._downloading[client.id] -= 1

    def describe(self, job: ApiJob) -> dict:
        """A job as the client sees it: no paths, no client ids."""
        with self._lock:
            return {
                "id": job.id, "name": job.name, "status": job.status, "stage": job.stage,
                "progress": job.progress, "options": dict(job.options),
                "duration_seconds": job.duration, "created_at": _iso(job.created),
                "started_at": _iso(job.started), "finished_at": _iso(job.finished),
                "expires_at": _iso(job.expires), "error": job.error, "notes": list(job.notes),
                "files": [{"id": f["id"], "filename": file_name(job, f), "bytes": f["bytes"],
                           "sha256": f["sha256"],
                           "url": f"/v1/jobs/{job.id}/files/{f['id']}"} for f in job.files]}


def file_name(job: ApiJob, rec: dict) -> str:
    return audio_io.safe_filename(job.name) + f" - {rec['label']}{Path(rec['path']).suffix}"


def _digest_file(fh):
    h = hashlib.sha256()
    while block := fh.read(1 << 20):
        h.update(block)
    return h


def _not_audio() -> ApiError:
    return ApiError(415, "unsupported_audio", "This isn't an audio file we can read. Send WAV, "
                    "FLAC, MP3, M4A, AAC, Ogg, Opus or AIFF.")


def _iso(t: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None
