"""The separation engine: song in, separated parts and a backing track out."""
from __future__ import annotations

import contextlib
import errno
import gc
import math
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from . import audio_io, models
from .hardware import ResourcePlan, set_low_priority
from .models import Cancelled
from .output_index import OutputIndex
from .stem_cache import CacheDamaged, StemCache, content_hash, legacy_key, make_key

TEMP_PREFIX = "guitar-remover-job-"
SPARE_DISK = 300 << 20  # working files must leave at least this much free

# Speed-vs-quality slider positions -> (shifts, overlap, label, blurb).
# The wording is deliberately modest: extra passes average out small random
# differences, they don't change what the model can hear (see README, "Quality").
QUALITY_PRESETS = [
    (0, 0.10, "Fastest", "Close to the others, with slightly rougher joins"),
    (0, 0.25, "Fast", "As quick as Balanced, and the same every time"),
    (1, 0.25, "Balanced", "The model's standard setting, right for most songs"),
    (2, 0.25, "High", "Averages two passes: a small improvement, twice the time"),
    (3, 0.50, "Best", "Averages overlapping passes: a little cleaner, over 4× the time"),
]
DEFAULT_QUALITY = 2

# Every part htdemucs_6s knows, in the order people see them.
PARTS = ("guitar", "vocals", "drums", "bass", "piano", "other")
PART_LABELS = {p: p.title() for p in PARTS}

BACKING_LABEL = "Backing Track"
NO_VOCALS = " (no vocals)"


def ordered(parts) -> tuple[str, ...]:
    return tuple(sorted(set(parts), key=lambda p: (PARTS.index(p) if p in PARTS else 99, p)))


def backing_label(removed) -> str:
    """Name for the mix that is left. The usual two keep the names they have always had;
    any other lists what is missing, so different mixes never overwrite each other."""
    removed = set(removed)
    if removed == {"guitar"}:
        return BACKING_LABEL
    if removed == {"guitar", "vocals"}:
        return BACKING_LABEL + NO_VOCALS
    if removed == {"vocals"}:
        return "Instrumental"
    return f"{BACKING_LABEL} (no {', '.join(ordered(removed))})"


def available_part(name: str, sources) -> str | None:
    """The model's part that holds ``name``: 4-part models keep the guitar in 'other'."""
    if name in sources:
        return name
    return "other" if name == "guitar" and "other" in sources else None


def preset_cost(shifts: int, overlap: float) -> float:
    return max(1, shifts) / (1.0 - overlap)


def is_backing_track(path: Path) -> bool:
    """A backing track saved earlier, with the vocals still in it."""
    return Path(path).stem.endswith(f" - {BACKING_LABEL}")


def sibling(track: Path, label: str) -> Path | None:
    """Another saved track of the same song: sibling(backing, "Guitar")."""
    song = Path(track).stem.rsplit(" - ", 1)[0]
    for ext in sorted({ext for _, ext in audio_io.FORMATS.values()}):
        other = Path(track).with_name(f"{song} - {label}{ext}")
        if other.is_file():
            return other
    return None


@dataclass
class JobConfig:
    model_ref: str = models.DEFAULT_MODEL
    target_stem: str = "auto"  # "auto" -> guitar, or "other" for 4-stem models
    shifts: int = 1
    overlap: float = 0.25
    backing_method: str = "stems"  # "stems": sum of other stems, "residual": original - guitar
    also_remove: tuple[str, ...] = ()  # e.g. ("vocals",) for a karaoke-style backing track
    # Parts to save on their own. None: just the target (and all with export_stems).
    save_parts: tuple[str, ...] | None = None
    save_backing: bool = True
    # The song is a track that is already split: only take the vocals out of it and
    # save the result next to it.
    vocals_only: bool = False
    export_stems: bool = False
    fmt: str = "wav24"
    clip_mode: str = "shared_gain"  # "shared_gain" | "clamp" | "none"
    output_dir: Path = field(default_factory=Path.home)
    folder_per_song: bool = True
    keep_tags: bool = True
    match_rate: bool = False  # save at the song's own sample rate, not the model's 44.1 kHz
    # For files that came from somewhere else (the agent API).
    untrusted: bool = False
    max_seconds: float | None = None
    title: str | None = None  # for the tags, when the file itself has a made-up name


@dataclass
class Written:
    guitar: Path | None  # the target part, whatever it is
    backing: Path | None
    stems: list[Path]
    folder: Path
    play: list[Path]  # what to open in the player: these add up to the song, once


@dataclass
class JobResult:
    guitar: Path | None  # None: not asked for, or no guitar track beside a split track
    backing: Path | None  # None: only separate parts were asked for
    stems: list[Path]
    folder: Path
    seconds: float
    audio_seconds: float
    separate_seconds: float  # model time only, for speed estimates
    device: str
    notes: list[str]
    cached: bool = False  # separation came from the cache (no model run)
    cache_key: str | None = None
    play: list[Path] = field(default_factory=list)

    @property
    def files(self) -> list[Path]:
        return [p for p in (self.guitar, self.backing, *self.stems) if p]


ProgressFn = Callable[[str, float], None]  # (stage text, 0..1 or -1 for busy)


class Separator:
    """Keeps a model loaded between jobs so a queue of songs runs quickly."""

    def __init__(self, models_dir: Path, turn=None):
        self.models_dir = models_dir
        # Context manager factory (progress, cancel) held while the model runs, so two
        # copies of the app take turns instead of exhausting the computer together.
        self.turn = turn or (lambda progress, cancel: contextlib.nullcontext())
        self._model = None
        self._model_ref: str | None = None
        self._lock = threading.Lock()

    # -- model management ------------------------------------------------
    def ensure_model(self, ref: str, progress: ProgressFn, cancel: threading.Event):
        if self._model is not None and self._model_ref == ref:
            return self._model
        self.unload()
        if not models.is_downloaded(self.models_dir, ref):
            def dl(done: int, total: int):
                if total:
                    progress(f"Downloading model · {done / 1e6:.0f} of {total / 1e6:.0f} MB",
                             done / total)
            progress("Downloading model…", -1)
            models.download(self.models_dir, ref, dl, cancel)
        progress("Loading model…", -1)
        self._model = models.load(self.models_dir, ref)
        self._model_ref = ref
        return self._model

    def unload(self):
        self._model = None
        self._model_ref = None
        _free_memory()

    # -- the actual work -------------------------------------------------
    def run(self, src: Path, cfg: JobConfig, plan: ResourcePlan,
            progress: ProgressFn, cancel: threading.Event,
            cache: StemCache | None = None, index: OutputIndex | None = None) -> JobResult:
        with self._lock:
            t0 = time.monotonic()
            content = key = hit = None
            if (cache is not None and cache.enabled) or index is not None:
                progress("Checking for a saved separation…", -1)
                content = content_hash(src)
            if cache is not None and cache.enabled:
                args = (cfg.model_ref, cfg.shifts, cfg.overlap, plan.segment)
                key = make_key(src, *args, content=content)
                hit = cache.get(key) or cache.adopt(legacy_key(src, *args), key, src)
            if hit:
                try:
                    return self._finish(src, cfg, plan, progress, cancel, cache, index,
                                        content, key, hit, t0)
                except CacheDamaged:
                    cache.drop(key)  # separate it again instead of failing for ever
            return self._finish(src, cfg, plan, progress, cancel, cache, index, content, key,
                                None, t0)

    def _finish(self, src, cfg, plan, progress, cancel, cache, index, content, key, hit,
                t0) -> JobResult:
        notes = list(plan.notes)
        stems = None
        # Windows can't delete files that are still open, which must never hide why a job
        # ended. Whatever is left is swept up at the next start (see sweep_temp).
        with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX + f"{os.getpid()}-",
                                         ignore_cleanup_errors=True) as tmp:
            try:
                progress("Reading audio…", -1)
                if cancel.is_set():
                    raise Cancelled()
                if hit:
                    sr, sources = hit["samplerate"], hit["sources"]
                    mix_np = self._decode(src, sr, 2, cfg, cancel)
                    stems = hit["stems"]
                    device, t_sep = "cache", 0.0
                    notes.append("Used the saved separation, so no processing was needed.")
                else:
                    with self.turn(progress, cancel):
                        stems, mix_np, sr, sources, device, t_sep = self._run_model(
                            src, cfg, plan, progress, cancel, notes, Path(tmp))
                target = "vocals" if cfg.vocals_only else cfg.target_stem
                found = available_part("guitar" if target == "auto" else target, sources)
                if found is None:
                    raise RuntimeError(f"This model has no '{target}' part "
                                       f"(it has: {', '.join(sources)}).")
                if key and not hit and not cache.read_only:
                    progress("Remembering this separation…", -1)
                    try:
                        cache.put(key, sr, stems, {"song": src.name, "model": cfg.model_ref})
                    except Exception as exc:  # disk full, say: not worth failing the job
                        notes.append(f"Couldn't save the separation for later: {exc}")
                if cancel.is_set():
                    raise Cancelled()
                progress("Saving…", -1)
                if cfg.vocals_only:
                    out = self._write_no_vocals(src, cfg, stems, mix_np, sr, notes)
                else:
                    out = self._write_outputs(src, cfg, stems, mix_np, sr, found, notes,
                                              index, content)
            finally:
                if stems is not None and not hit:
                    _close(stems)
                del stems
                _free_memory()
                set_low_priority(False)
        return JobResult(out.guitar, out.backing, out.stems, out.folder,
                         time.monotonic() - t0, mix_np.shape[1] / sr, t_sep, device, notes,
                         cached=bool(hit), cache_key=key, play=out.play)

    @staticmethod
    def _decode(src, sr, channels, cfg, cancel):
        return audio_io.decode(src, sr, channels, untrusted=cfg.untrusted,
                               max_seconds=cfg.max_seconds, cancel=cancel)

    def _run_model(self, src, cfg, plan, progress, cancel, notes, tmp: Path):
        import torch

        set_low_priority(plan.low_priority)
        torch.set_num_threads(plan.threads)
        model = self.ensure_model(cfg.model_ref, progress, cancel)
        sources = list(model.sources)
        progress("Reading audio…", -1)
        mix_np = self._decode(src, model.samplerate, model.audio_channels, cfg, cancel)
        length = mix_np.shape[1]
        if length < model.samplerate // 10:
            raise audio_io.AudioError("This file is too short to separate.")
        need = 4 * model.audio_channels * length * len(sources)
        if shutil.disk_usage(tmp).free < need + SPARE_DISK:
            raise OSError(errno.ENOSPC, "No space left for the working files "
                          f"({need / 1e9:.1f} GB needed)")

        mix = torch.from_numpy(mix_np)
        ref = mix.mean(0)
        mean, std = float(ref.mean()), float(ref.std()) or 1.0
        mix = ((mix - mean) / std)[None]  # (1, C, T), stays on CPU

        device = plan.device
        t_sep = time.monotonic()
        try:
            stems = self._separate(model, mix, sources, cfg, plan, device, progress,
                                   cancel, tmp)
        except (Cancelled, MemoryError):
            raise
        except RuntimeError as exc:
            if device == "cpu" or "out of memory" in str(exc).lower() and device == "cuda":
                raise
            # Some GPUs/drivers lack an op: retry on the CPU instead of failing.
            notes.append(f"GPU failed ({str(exc).splitlines()[0][:80]}), used CPU instead.")
            device = "cpu"
            _free_memory()
            stems = self._separate(model, mix, sources, cfg, plan, device, progress,
                                   cancel, tmp)
        del mix
        t_sep = time.monotonic() - t_sep
        # Undo normalisation in place, block by block, on the disk-backed buffers.
        step = model.samplerate * 30
        for buf in stems.values():
            for i in range(0, buf.shape[1], step):
                buf[:, i:i + step] *= std
                buf[:, i:i + step] += mean
        return stems, mix_np, model.samplerate, sources, device, t_sep

    def _write_outputs(self, src, cfg, stems, mix_np, sr, target, notes,
                       index: OutputIndex | None = None, content: str | None = None) -> Written:
        names = list(stems)
        if cfg.save_parts is None:
            wanted = {target, *(names if cfg.export_stems else ())}
        else:
            wanted = {available_part(p, names) for p in cfg.save_parts} - {None}
            if missing := [p for p in cfg.save_parts if available_part(p, names) is None]:
                notes.append(f"This model has no separate {' or '.join(missing)}.")
        removed = {target, *(available_part(p, names) for p in cfg.also_remove)} - {None}
        if not cfg.save_backing:
            removed = set()
            if not wanted:
                raise RuntimeError("None of the chosen parts exist in this model "
                                   f"(it has: {', '.join(names)}).")

        # Parts are looked up by name and read once at most: remembered ones are
        # decoded on every access, so a part that isn't needed is never decoded.
        subtract = cfg.backing_method == "residual"
        parts: dict[str, np.ndarray] = {}
        backing = None
        for name in names:
            in_mix = cfg.save_backing and ((name in removed) == subtract)
            if not in_mix and name not in wanted:
                continue
            audio = stems[name]
            if in_mix:
                if backing is None:
                    backing = (_fit(mix_np, audio.shape[1]).copy() if subtract
                               else np.zeros(audio.shape, np.float32))
                if subtract:
                    backing -= audio
                else:
                    backing += audio
            if name in wanted:
                parts[name] = np.array(audio, np.float32)
        if cfg.save_backing and backing is None:
            backing = np.zeros_like(mix_np)  # every part was taken out

        if cfg.match_rate and (info := audio_io.probe(src, cfg.untrusted)):
            rate = _own_rate(info.samplerate, cfg.fmt)
            parts = {n: audio_io.resample(a, sr, rate) for n, a in parts.items()}
            backing = None if backing is None else audio_io.resample(backing, sr, rate)
            sr = rate
        # Keep every file at matched levels so they still add up.
        _limit([*parts.values(), *([] if backing is None else [backing])], cfg, notes)

        tags = audio_io.read_tags(src, cfg.untrusted) if cfg.keep_tags else {}
        title = song = audio_io.safe_filename(src.stem)
        folder = Path(cfg.output_dir)
        if index is not None and content:
            song = index.claim(folder, song, src, content, cfg.folder_per_song)
            if song != title:
                notes.append(f"Another song is already saved as “{title}”, so this one is "
                             f"“{song}”.")
        if cfg.folder_per_song:
            folder = folder / song

        def save(where: Path, label: str, audio: np.ndarray) -> Path:
            t = {**tags, "title": f"{tags.get('title', cfg.title or title)} ({label})"} if tags else {}
            return audio_io.write(where / f"{song} - {label}", audio, sr, cfg.fmt, t)

        # A complete set goes in its own folder, ready to drag into a DAW. The removed
        # part and the backing track stay on top, where they have always been.
        full = len(names) > 1 and set(parts) == set(names)
        top = [n for n in ordered(parts) if not full or (cfg.save_backing and n == target)]
        saved = {n: save(folder, n.title(), parts[n]) for n in top}
        stem_paths = [save(folder / "Stems", n.title(), parts[n])
                      for n in ordered(parts)] if full else []
        g_path, b_path = saved.get(target), None
        if backing is not None:
            as_guitar = "other" if "guitar" not in names else None  # 4-part models
            b_path = save(folder, backing_label("guitar" if n == as_guitar else n
                                                for n in removed), backing)
        if full:
            play = stem_paths
        elif b_path:
            play = [saved[n] for n in ordered(removed) if n in saved] + [b_path]
        else:
            play = list(saved.values())
        rest = [p for n, p in saved.items() if n != target]
        return Written(g_path, b_path, rest + stem_paths, folder, play)

    def _write_no_vocals(self, src, cfg, stems, mix_np, sr, notes):
        """For a track that is already split: the same track without its vocals,
        saved next to it. Nothing else is rewritten, so the guitar track saved with
        it (and the loops remembered for it) stay as they are."""
        if cfg.backing_method == "residual":
            vocals = stems["vocals"]
            backing = _fit(mix_np, vocals.shape[1]) - vocals
        else:
            backing = sum(stems[name] for name in list(stems) if name != "vocals")
        if cfg.match_rate and (info := audio_io.probe(src, cfg.untrusted)):
            rate = _own_rate(info.samplerate, cfg.fmt)
            backing, sr = audio_io.resample(backing, sr, rate), rate
        _limit([backing], cfg, notes)
        tags = audio_io.read_tags(src) if cfg.keep_tags else {}
        if "title" in tags:
            tags["title"] += NO_VOCALS
        name = audio_io.safe_filename(src.stem) + NO_VOCALS
        b_path = audio_io.write(src.with_name(name), backing, sr, cfg.fmt, tags)
        guitar = sibling(src, "Guitar")
        return Written(guitar, b_path, [], src.parent, [p for p in (guitar, b_path) if p])

    def _separate(self, model, mix, sources, cfg: JobConfig, plan: ResourcePlan,
                  device: str, progress: ProgressFn, cancel: threading.Event,
                  tmp: Path) -> dict[str, np.ndarray]:
        """Run the model block by block into disk-backed buffers (one per part),
        so memory use stays flat however long the song is."""
        from demucs.apply import BagOfModels

        sr = model.samplerate
        _, channels, length = mix.shape
        sub_models = model.models if isinstance(model, BagOfModels) else [model]
        max_seg = min(float(getattr(m, "segment", 1e9)) for m in sub_models)
        segment = min(plan.segment, max_seg) if plan.segment else None
        seg_len = int(sr * (segment or max_seg if max_seg < 1e9 else 10.0))
        stride = max(1, int((1 - cfg.overlap) * seg_len))

        # Blocks are aligned to the window stride and padded by whole windows on
        # both sides, so inside its core region each block sees exactly the same
        # windows as one full-length pass would. Only a short crossfade is needed
        # (for random time shifts, which differ between blocks).
        block = max(1, round(plan.block_seconds * sr / stride)) * stride
        pad = math.ceil(seg_len / stride) * stride
        xf = min(int(0.5 * sr), stride)
        cuts = list(range(block, length, block))
        if cuts and length - cuts[-1] < block // 4:
            cuts.pop()  # fold a short tail into the previous block
        bounds = [0, *cuts, length]
        spans = []  # (process_start, process_end, keep_start, keep_end)
        for i in range(len(bounds) - 1):
            ks = bounds[i] - (xf // 2 if i > 0 else 0)
            ke = bounds[i + 1] + (xf // 2 if i < len(bounds) - 2 else 0)
            spans.append((max(0, bounds[i] - pad), min(length, bounds[i + 1] + pad), ks, ke))

        extra = int(0.5 * sr) if cfg.shifts else 0
        passes = max(1, cfg.shifts) * len(sub_models)
        total = sum(math.ceil((e - s + extra / 2) / stride) for s, e, _, _ in spans) * passes
        done = 0
        lock = threading.Lock()

        def cb(d: dict):
            nonlocal done
            if cancel.is_set():
                raise Cancelled()
            if d.get("state") == "end":
                with lock:
                    done += 1
                    frac = min(0.99, done / total)
                progress("Separating", frac)

        out = {name: np.lib.format.open_memmap(tmp / f"{name}.npy", mode="w+",
                                               dtype=np.float32, shape=(channels, length))
               for name in sources}

        try:
            with _stops_soon(model, cancel):
                self._fill(out, model, mix, sources, cfg, plan, device, progress, cb,
                           spans, xf, segment)
        except BaseException:
            _close(out)
            raise
        return out

    @staticmethod
    def _fill(out, model, mix, sources, cfg, plan, device, progress, cb, spans, xf, segment):
        import torch
        from demucs.apply import TensorChunk, apply_model

        progress("Separating", 0.0)
        last = len(spans) - 1
        for i, (s, e, ks, ke) in enumerate(spans):
            n = ke - ks
            w = np.ones(n, np.float32)
            if i > 0:
                w[:xf] = np.linspace(0, 1, xf, dtype=np.float32)
            if i < last:
                w[-xf:] = np.linspace(1, 0, xf, dtype=np.float32)
            # TensorChunk also lets the model pad with real audio past the edges.
            chunk = TensorChunk(mix, s, e - s)
            with torch.inference_mode():
                est = apply_model(model, chunk, shifts=cfg.shifts, split=True,
                                  overlap=cfg.overlap, device=device,
                                  num_workers=plan.workers, segment=segment,
                                  callback=cb, progress=False)[0]
            est = est[..., ks - s:ke - s].numpy()  # (sources, C, n)
            for j, name in enumerate(sources):
                out[name][:, ks:ke] += est[j] * w
            del est
            if device != "cpu":
                _empty_device_cache()


def _own_rate(rate: int, fmt: str) -> int:
    """The song's own sample rate, or the nearest that can be saved. MP3 has few."""
    if fmt == "mp3":
        return min((32000, 44100, 48000), key=lambda r: abs(r - rate))
    return min(max(rate, 8000), 192000)


@contextlib.contextmanager
def _stops_soon(model, cancel: threading.Event):
    """Notice a cancel between the model's layers too, not only between windows of the
    song: on a slow computer a single window takes many seconds."""
    def check(*_):
        if cancel.is_set():
            raise Cancelled()
    hooks = [m.register_forward_pre_hook(check) for m in model.modules()]
    try:
        yield
    finally:
        for h in hooks:
            h.remove()


def _close(buffers: dict[str, np.ndarray]) -> None:
    """Let go of the working files now: Windows can't delete them while they're mapped,
    and the traceback of a cancelled job would otherwise keep them alive."""
    buffers.clear()


def _fit(audio: np.ndarray, length: int) -> np.ndarray:
    """Exactly ``length`` samples: another FFmpeg version may decode a few more or less."""
    if audio.shape[1] >= length:
        return audio[:, :length]
    return np.pad(audio, ((0, 0), (0, length - audio.shape[1])))


def sweep_temp() -> None:
    """Delete working files left behind by a copy of the app that crashed."""
    import psutil
    for d in Path(tempfile.gettempdir()).glob(TEMP_PREFIX + "*"):
        pid = d.name.removeprefix(TEMP_PREFIX).split("-")[0]
        if pid.isdigit() and not psutil.pid_exists(int(pid)) and not d.is_symlink():
            shutil.rmtree(d, ignore_errors=True)


def _limit(tracks: list[np.ndarray], cfg: JobConfig, notes: list[str]) -> None:
    """Keep the tracks from clipping, in place, by the same amount for all of them."""
    if cfg.clip_mode == "shared_gain" and cfg.fmt != "wav32f":
        peak = max(max(float(a.max()), -float(a.min())) for a in tracks if a.size)
        if peak > 0.999:
            gain = 0.999 / peak
            for a in tracks:
                a *= gain
            notes.append(f"Lowered volume by {-20 * math.log10(gain):.1f} dB "
                         "to avoid clipping.")
    elif cfg.clip_mode == "clamp":
        for a in tracks:
            np.clip(a, -1, 1, out=a)


def _empty_device_cache():
    try:
        import torch
        if torch.backends.mps.is_available():
            torch.mps.empty_cache()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _free_memory():
    gc.collect()
    _empty_device_cache()
