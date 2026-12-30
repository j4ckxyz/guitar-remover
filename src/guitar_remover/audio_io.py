"""Decoding and encoding audio with a bundled ffmpeg (via imageio-ffmpeg)."""
from __future__ import annotations

import collections
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".aif",
    ".aiff", ".wma", ".alac", ".mp4", ".m4v", ".mov", ".mkv", ".webm",
}

FORMATS = {
    # key: (label, extension)
    "wav16": ("WAV · 16-bit (CD quality)", ".wav"),
    "wav24": ("WAV · 24-bit (studio)", ".wav"),
    "wav32f": ("WAV · 32-bit float (no clipping)", ".wav"),
    "flac": ("FLAC · lossless, smaller files", ".flac"),
    "mp3": ("MP3 · 320 kbps, smallest files", ".mp3"),
}

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW


def ffmpeg_exe() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


# For files we didn't choose (uploads): only plain audio containers, and never a
# format that can point FFmpeg at other files or addresses (playlists and the like).
SAFE_DEMUXERS = "wav,w64,flac,mp3,ogg,mov,aac,aiff"


class AudioError(RuntimeError):
    """The file can't be used as audio. The message is fit to show people."""


class TooLong(AudioError):
    pass


@dataclass(frozen=True)
class AudioInfo:
    duration: float | None  # seconds, None if the file doesn't say
    samplerate: int
    channels: int
    codec: str


def _input(path: str | os.PathLike, untrusted: bool = False) -> list[str]:
    """FFmpeg input arguments. Local files only, whatever the file's contents ask for."""
    args = ["-nostdin", "-hide_banner", "-protocol_whitelist", "file,pipe"]
    if untrusted:
        args += ["-format_whitelist", SAFE_DEMUXERS, "-max_alloc", str(256 << 20)]
    # An absolute path can't be mistaken for an option or a "protocol:" address.
    return [ffmpeg_exe(), *args, "-i", os.path.abspath(path)]


_CHANNELS = {"mono": 1, "stereo": 2, "2.1": 3, "quad": 4, "4.0": 4, "5.0": 5, "5.1": 6,
             "6.1": 7, "7.1": 8}


def probe(path: str | os.PathLike, untrusted: bool = False) -> AudioInfo | None:
    """What FFmpeg's banner says about the first audio stream (no ffprobe needed)."""
    try:
        out = subprocess.run(_input(path, untrusted), capture_output=True, text=True,
                             encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
                             timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"^\s*Stream #\S+.*?: Audio: (\w+).*?, (\d+) Hz, ([^,\n]+)", out.stderr, re.M)
    if not m:
        return None
    codec, rate, layout = m.groups()
    n = re.match(r"(\d+) channels", layout)
    channels = int(n.group(1)) if n else _CHANNELS.get(layout.split("(")[0].strip(), 2)
    d = re.search(r"^\s*Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", out.stderr, re.M)
    duration = int(d[1]) * 3600 + int(d[2]) * 60 + float(d[3]) if d else None
    return AudioInfo(duration, int(rate), channels, codec)


def probe_duration(path: str | os.PathLike) -> float | None:
    info = probe(path)
    return info.duration if info else None


def decode(path: str | os.PathLike, samplerate: int, channels: int = 2, *,
           untrusted: bool = False, max_seconds: float | None = None,
           cancel: threading.Event | None = None) -> np.ndarray:
    """Decode any audio/video file to float32 array of shape (channels, samples).

    ``max_seconds`` is enforced on what really comes out, not on what the file's
    header claims, so memory use stays bounded."""
    cmd = _input(path, untrusted) + [
        "-loglevel", "error", "-map", "0:a:0", "-vn", "-f", "f32le", "-acodec", "pcm_f32le",
        "-ac", str(channels), "-ar", str(samplerate), "-"]
    frame = 4 * channels
    limit = int(max_seconds * samplerate) * frame if max_seconds else None
    data = bytearray()
    errors: collections.deque[bytes] = collections.deque(maxlen=20)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
    # Drained alongside: a damaged file can produce enough messages to fill the pipe.
    drain = threading.Thread(target=lambda: errors.extend(iter(
        lambda: proc.stderr.readline(4096), b"")), daemon=True)
    drain.start()
    if cancel is not None:
        # Also when FFmpeg is stuck on a damaged file and nothing arrives any more.
        def watch():
            while proc.poll() is None:
                if cancel.wait(0.25):
                    proc.kill()
                    return
        threading.Thread(target=watch, daemon=True).start()
    try:
        while chunk := proc.stdout.read(1 << 20):
            data += chunk
            if limit is not None and len(data) > limit:
                raise TooLong(f"This file is longer than the {max_seconds / 60:.0f} minutes "
                              "allowed.")
            if cancel is not None and cancel.is_set():
                break
        if cancel is not None and cancel.is_set():
            from .models import Cancelled
            raise Cancelled()
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        drain.join(5)
        proc.stdout.close()
        proc.stderr.close()
    if proc.returncode != 0 or len(data) < frame:
        msg = [e.decode(errors="replace").strip() for e in errors]
        msg = [m for m in msg if m]
        raise AudioError("Couldn't read this file as audio." + (f"\n{msg[-1]}" if msg else ""))
    out = np.frombuffer(data, dtype=np.float32, count=len(data) // frame * channels)
    out = out.reshape(-1, channels).T.copy()
    if not np.isfinite(out.sum(dtype=np.float64)):
        # One bad sample in a 32-bit float file would turn the whole song into silence.
        np.nan_to_num(out, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    return out


def resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """(channels, samples) at another sample rate, keeping the timing exact."""
    if src_rate == dst_rate:
        return audio
    channels, n = audio.shape
    fmt = ["-f", "f32le", "-ac", str(channels)]
    cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", *fmt,
           "-ar", str(src_rate), "-i", "-", "-af",
           f"aresample={dst_rate}:filter_size=64:phase_shift=10:cutoff=0.97", *fmt, "-"]
    proc = subprocess.run(cmd, input=np.ascontiguousarray(audio.T, np.float32).tobytes(),
                          capture_output=True, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError("Couldn't change the sample rate: "
                           + proc.stderr.decode(errors="replace").strip()[-200:])
    got = np.frombuffer(proc.stdout, np.float32).reshape(-1, channels).T
    out = np.zeros((channels, round(n * dst_rate / src_rate)), np.float32)
    m = min(out.shape[1], got.shape[1])
    out[:, :m] = got[:, :m]
    return out


_TAG = re.compile(r"((?:\\.|[^\\=\n])*)=((?:\\.|[^\\\n])*)(?:\n|$)", re.S)


def _parse_tags(text: str) -> dict[str, str]:
    """The song's own tags from FFmpeg's ffmetadata text: "\\" escapes undone, and
    [CHAPTER] or [STREAM] sections (which have titles of their own) left out."""
    text = re.split(r"^\[[A-Z]+\]$", text, maxsplit=1, flags=re.M)[0]
    text = "".join(line for line in text.splitlines(True) if not line.startswith(";"))
    tags = {}
    for k, v in _TAG.findall(text):
        if k.lower() in ("title", "artist", "album", "date", "genre"):
            tags[k.lower()] = re.sub(r"\\(.)", r"\1", v, flags=re.S)
    return tags


def read_tags(path: str | os.PathLike, untrusted: bool = False) -> dict[str, str]:
    """Best-effort title/artist tags so outputs keep useful metadata."""
    for where in ("0", "0:s:a:0"):  # Ogg and Opus keep tags on the audio stream
        try:
            out = subprocess.run(_input(path, untrusted) + [
                "-loglevel", "error", "-map_metadata", where, "-f", "ffmetadata", "-"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=_NO_WINDOW, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return {}
        if tags := _parse_tags(out.stdout):
            return tags
    return {}


def write(path: Path, audio: np.ndarray, samplerate: int, fmt: str,
          tags: dict[str, str] | None = None) -> Path:
    """Write (channels, samples) float32 audio. Returns the final path."""
    ext = FORMATS[fmt][1]
    # Only swap a real audio extension: the dot in "Mr. Brightside - Guitar" isn't one.
    if path.suffix.lower() in AUDIO_EXTENSIONS:
        path = path.with_suffix(ext)
    else:
        path = path.with_name(path.name + ext)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".part" + path.suffix)
    try:
        _encode(tmp, audio, samplerate, fmt, tags or {})
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _encode(dest: Path, audio: np.ndarray, samplerate: int, fmt: str,
            tags: dict[str, str]) -> None:
    interleaved = np.ascontiguousarray(audio.T, dtype=np.float32)
    if fmt == "mp3":
        cmd = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "f32le", "-ar", str(samplerate), "-ac", str(audio.shape[0]),
               "-i", "-", "-codec:a", "libmp3lame", "-b:a", "320k"]
        for k, v in tags.items():
            cmd += ["-metadata", f"{k}={v}"]
        cmd += [os.path.abspath(dest)]
        proc = subprocess.run(cmd, input=interleaved.tobytes(), capture_output=True,
                              creationflags=_NO_WINDOW)
        if proc.returncode != 0:
            raise RuntimeError("MP3 encoding failed: " + proc.stderr.decode(errors="replace"))
        return
    import soundfile as sf
    subtype = {"wav16": "PCM_16", "wav24": "PCM_24", "wav32f": "FLOAT", "flac": "PCM_24"}[fmt]
    with sf.SoundFile(str(dest), "w", samplerate=samplerate, channels=audio.shape[0],
                      subtype=subtype, format="FLAC" if fmt == "flac" else "WAV") as f:
        for k, v in tags.items():
            try:
                setattr(f, k, v)
            except Exception:
                pass
        f.write(interleaved)


_WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *(f"{d}{i}" for d in ("com", "lpt")
                                                  for i in range(1, 10))}


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:150]
    # File systems count bytes, and " - Backing Track (no vocals).part.flac" follows.
    name = name.encode("utf-8", "ignore")[:180].decode("utf-8", "ignore").strip(" .")
    if name.split(".")[0].lower() in _WINDOWS_DEVICES:  # Windows can't create "Con - Guitar"
        name = "_" + name
    return name or "Untitled"
