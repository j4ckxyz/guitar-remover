"""User settings, stored natively (plist on macOS, registry on Windows)."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings, QStandardPaths

from . import APP_NAME, models
from .hardware import POWER_BALANCED
from .separator import DEFAULT_QUALITY, PARTS, QUALITY_PRESETS, JobConfig, ordered


def default_output_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return Path(base or Path.home() / "Downloads") / APP_NAME


# key -> default. Types are taken from the defaults.
DEFAULTS: dict[str, object] = {
    "quality": DEFAULT_QUALITY,
    "output_dir": "",  # empty -> default_output_dir()
    "save_next_to_original": False,
    "folder_per_song": True,
    "format": "wav24",
    # Comma-separated parts. "auto": follow the settings used up to version 1.3
    # (remove_vocals, target_stem and export_stems), so nothing changes on updating.
    "save_parts": "auto",
    "leave_out": "auto",
    "remove_vocals": False,
    "match_rate": False,  # save at the song's own sample rate
    "auto_start": True,
    "reveal_when_done": False,
    "open_player_when_done": True,
    "power": POWER_BALANCED,
    "use_gpu": True,
    # advanced
    "model": models.DEFAULT_MODEL,
    "target_stem": "auto",
    "custom_quality": False,
    "shifts": 1,
    "overlap": 0.25,
    "segment": 0.0,
    "backing_method": "stems",
    "clip_mode": "shared_gain",
    "export_stems": False,
    "device": "auto",
    "threads": 0,
    "models_dir": "",
    "keep_tags": True,
    "cache_gb": 3,  # space for remembered separations; 0 turns it off
    "cache_dir": "",
    "update_mode": "ask",  # "ask" | "auto" | "off"
    "update_last_check": 0.0,
    "update_skip": "",
    "api_enabled": False,  # agent access: off unless switched on here
    "api_port": 8766,
}


class Settings:
    def __init__(self):
        self._q = QSettings()

    def get(self, key: str):
        default = DEFAULTS[key]
        value = self._q.value(key, default)
        # QSettings (plist/registry/ini) may hand back strings.
        if isinstance(default, bool):
            return value if isinstance(value, bool) else str(value).lower() in ("1", "true")
        if isinstance(default, int):
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        if isinstance(default, float):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default
        return value if value is not None else default

    def set(self, key: str, value) -> None:
        self._q.setValue(key, value)

    def reset(self) -> None:
        perf = {k: self._q.value(k) for k in self._q.allKeys() if k.startswith("perf/")}
        self._q.clear()
        for k, v in perf.items():
            self._q.setValue(k, v)

    # -- which parts to make ---------------------------------------------------
    @property
    def _target(self) -> str:
        t = self.get("target_stem")
        return "guitar" if t == "auto" else t

    def saved_parts(self) -> tuple[str, ...]:
        """Parts saved as files of their own."""
        v = self.get("save_parts")
        if v == "auto":
            return PARTS if self.get("export_stems") else (self._target,)
        return ordered(p for p in v.split(",") if p in PARTS)

    def left_out(self) -> tuple[str, ...]:
        """Parts missing from the backing track. None: no backing track."""
        v = self.get("leave_out")
        if v == "auto":
            return ordered((self._target, *(("vocals",) if self.get("remove_vocals") else ())))
        return ordered(p for p in v.split(",") if p in PARTS)

    def set_parts(self, saved, left_out) -> None:
        self.set("save_parts", ",".join(ordered(saved)) or "none")
        self.set("leave_out", ",".join(ordered(left_out)) or "none")
        self.set("remove_vocals", "vocals" in left_out)  # still right after a downgrade

    # -- derived values ----------------------------------------------------
    @property
    def output_dir(self) -> Path:
        return Path(self.get("output_dir") or default_output_dir())

    @property
    def cache_dir(self) -> Path:
        from .stem_cache import default_cache_dir
        return Path(self.get("cache_dir") or default_cache_dir())

    def stem_cache(self):
        from .stem_cache import GB, StemCache
        return StemCache(self.cache_dir, int(self.get("cache_gb") * GB))

    @property
    def models_dir(self) -> Path:
        return Path(self.get("models_dir") or models.default_models_dir())

    def quality_params(self) -> tuple[int, float]:
        if self.get("custom_quality"):
            return self.get("shifts"), self.get("overlap")
        level = min(max(self.get("quality"), 0), len(QUALITY_PRESETS) - 1)
        shifts, overlap, *_ = QUALITY_PRESETS[level]
        return shifts, overlap

    def job_config(self, src: Path, vocals_only: bool = False) -> JobConfig:
        shifts, overlap = self.quality_params()
        out = src.parent if self.get("save_next_to_original") else self.output_dir
        saved, left_out = self.saved_parts(), self.left_out()
        if not saved and not left_out:
            saved = left_out = ("guitar",)
        target = (left_out or saved)[0]
        return JobConfig(
            model_ref=self.get("model"),
            target_stem="auto" if target == "guitar" else target,
            shifts=shifts,
            overlap=overlap,
            backing_method=self.get("backing_method"),
            also_remove=left_out[1:],
            save_parts=saved,
            save_backing=bool(left_out),
            match_rate=self.get("match_rate"),
            vocals_only=vocals_only,
            fmt=self.get("format"),
            clip_mode=self.get("clip_mode"),
            output_dir=out,
            folder_per_song=self.get("folder_per_song"),
            keep_tags=self.get("keep_tags"),
        )

    # -- learned speed, used for time estimates ---------------------------
    def seconds_per_audio_second(self, device: str, model: str) -> float:
        """Processing seconds per second of audio at cost 1.0."""
        guess = {"cuda": 0.04, "mps": 0.15, "cpu": 0.30}.get(device, 0.3)
        passes = models.CATALOG[model].passes if model in models.CATALOG else 1
        v = self._q.value(f"perf/{device}/{model}")
        try:
            return float(v)
        except (TypeError, ValueError):
            return guess * passes

    def record_speed(self, device: str, model: str, value: float) -> None:
        old = self._q.value(f"perf/{device}/{model}")
        try:
            value = 0.6 * float(old) + 0.4 * value
        except (TypeError, ValueError):
            pass
        self._q.setValue(f"perf/{device}/{model}", value)
