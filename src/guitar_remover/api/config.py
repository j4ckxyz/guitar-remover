"""Limits for the agent API, and private files to keep its data in."""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

HOST = "127.0.0.1"  # never configurable: sharing goes through Tailscale Serve
MB, GB = 1 << 20, 1 << 30


@dataclass
class Limits:
    """Defaults suit a small home computer. Change them in limits.json."""
    max_upload_mb: int = 200
    max_minutes: float = 15.0  # of audio, measured on what is decoded
    max_channels: int = 8
    min_samplerate: int = 8000
    max_samplerate: int = 192000
    active_jobs_per_client: int = 3  # waiting or running
    active_jobs: int = 8  # all clients together
    jobs_per_hour: int = 20  # per client
    requests_per_minute: int = 120  # per client
    failed_logins_per_minute: int = 30  # all callers together
    uploads_per_client: int = 1  # at the same time
    uploads: int = 2
    downloads_per_client: int = 3
    connections: int = 24
    header_seconds: int = 15  # to send a complete request, without the body
    upload_seconds: int = 900
    download_seconds: int = 1800
    job_minutes: int = 60  # running time of one job
    results_hours: float = 24.0
    failed_hours: float = 1.0
    stored_mb_per_client: int = 3072
    stored_mb: int = 6144
    free_disk_mb: int = 5120  # always left free
    free_memory_mb: int = 1024  # needed to accept a job


def base_dir() -> Path:
    from PySide6.QtCore import QStandardPaths
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    return Path(base or Path.home() / ".guitar-remover") / "agent-api"


def private_dir(path: Path) -> Path:
    """Create ``path`` for this user only. Refuses links and other people's folders."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"{path} is not a folder")
    if sys.platform != "win32":  # on Windows the user profile's own permissions apply
        if st.st_uid != os.getuid():
            raise PermissionError(f"{path} belongs to another user")
        if st.st_mode & 0o077:
            os.chmod(path, 0o700)
    return path


def write_private(path: Path, text: str) -> None:
    """Replace a file in one step, readable by this user only from the start."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows, while something else is reading it
                if sys.platform != "win32" or attempt == 19:
                    raise
                time.sleep(0.05)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_limits(folder: Path) -> Limits:
    """Limits from limits.json, if there is one. Mistakes stop the server rather than
    quietly running it with different limits from the ones written down."""
    path = folder / "limits.json"
    if not path.exists():
        return Limits()
    try:
        data = dict(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"limits.json can't be read: {exc}") from None
    known = {f.name for f in fields(Limits)}
    if unknown := set(data) - known:
        raise ValueError(f"limits.json: unknown setting {', '.join(sorted(unknown))}")
    whole = {f.name for f in fields(Limits) if f.type == "int"}
    for k, v in data.items():
        if (isinstance(v, bool) or not isinstance(v, (int, float))
                or not (1 if k in whole else 0.001) <= v < 1e9):
            raise ValueError(f"limits.json: {k} must be a number above 0")
    return Limits(**{k: int(v) if k in whole else float(v) for k, v in data.items()})


def limits_dict(limits: Limits) -> dict:
    return asdict(limits)
