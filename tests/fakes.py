"""Stand-ins for tests that must not need the model, a sound card or a network."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np

from guitar_remover import models, separator
from guitar_remover.hardware import Hardware

SR = 44100
SOURCES = ["drums", "bass", "other", "vocals", "guitar", "piano"]


def signal(seconds: float = 1.0, rate: int = SR, seed: int = 0, channels: int = 2) -> np.ndarray:
    """Noise bursts: a test signal, not music."""
    n = int(seconds * rate)
    env = np.exp(-((np.arange(n) / rate * 4) % 1) * 5)
    noise = np.random.default_rng(seed).standard_normal((channels, n)) * 0.1
    return (noise * env).astype(np.float32)


class FakeSeparator(separator.Separator):
    """The real Separator with the model replaced: each part is a fixed share of the song.
    ``hold`` keeps jobs running until it is set."""

    hold: threading.Event | None = None
    calls: list[Path] = []
    fail: Exception | None = None

    def _run_model(self, src, cfg, plan, progress, cancel, notes, tmp):
        type(self).calls.append(Path(src))
        mix = self._decode(src, SR, 2, cfg, cancel)
        progress("Separating", 0.5)
        if type(self).fail:
            raise type(self).fail
        while type(self).hold is not None and not type(self).hold.is_set():
            if cancel.is_set():
                raise models.Cancelled()
            time.sleep(0.005)
        shares = np.arange(1, 7, dtype=np.float32) / 21
        stems = {n: mix * s for n, s in zip(SOURCES, shares)}
        return stems, mix, SR, list(SOURCES), "cpu", 0.1


HARDWARE = Hardware("Test", "x", "Test CPU", 4, 8, 16 << 30)


class FakeSettings:
    """Plain values instead of the user's real settings."""

    def __init__(self, folder: Path, **values):
        self.folder, self.values = Path(folder), values

    def get(self, key):
        from guitar_remover.settings import DEFAULTS
        return self.values.get(key, DEFAULTS[key])

    @property
    def models_dir(self):
        return self.folder / "models"

    def stem_cache(self):
        from guitar_remover.stem_cache import StemCache
        return StemCache(self.folder / "cache", 0)

    def record_speed(self, *_):
        pass
