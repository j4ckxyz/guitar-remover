"""Output writing: which parts end up in the backing track (no model needed)."""
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from guitar_remover import audio_io, separator  # noqa: E402
from guitar_remover.stem_cache import StemCache  # noqa: E402

SR = 8000
PARTS = ["drums", "bass", "other", "vocals", "guitar", "piano"]


class CountingStems(Mapping):
    """Parts that record how often each one is read, like the lazily decoded cache."""

    def __init__(self, parts: dict[str, np.ndarray]):
        self.parts, self.reads = parts, Counter()

    def __getitem__(self, name):
        self.reads[name] += 1
        return self.parts[name]

    def __iter__(self):
        return iter(self.parts)

    def __len__(self):
        return len(self.parts)


@pytest.fixture
def parts():
    rng = np.random.default_rng(1)
    return {n: (rng.standard_normal((2, SR)) * 0.05).astype(np.float32) for n in PARTS}


def write(tmp_path, stems, **cfg):
    cfg = separator.JobConfig(output_dir=tmp_path, fmt="wav32f", keep_tags=False, **cfg)
    mix = sum(getattr(stems, "parts", stems).values())
    notes: list[str] = []
    out = separator.Separator(tmp_path)._write_outputs(
        tmp_path / "Song.mp3", cfg, stems, mix, SR, "guitar", notes)
    return (out.guitar, out.backing, out.stems, out.folder), notes


def read(path: Path) -> np.ndarray:
    return sf.read(str(path), dtype="float32", always_2d=True)[0].T


def test_guitar_only(tmp_path, parts):
    (guitar, backing, extra, folder), _ = write(tmp_path, parts)
    assert backing.name == "Song - Backing Track.wav"
    assert np.allclose(read(guitar), parts["guitar"], atol=1e-6)
    rest = sum(parts[n] for n in PARTS if n != "guitar")
    assert np.allclose(read(backing), rest, atol=1e-6)
    assert not extra


def test_guitar_and_vocals_removed_in_one_file(tmp_path, parts):
    (guitar, backing, extra, folder), _ = write(tmp_path, parts, also_remove=("vocals",))
    assert backing.name == "Song - Backing Track (no vocals).wav"
    band = sum(parts[n] for n in ("drums", "bass", "other", "piano"))
    assert np.allclose(read(backing), band, atol=1e-6)
    # One backing track, plus the guitar on its own for the player: nothing else.
    assert sorted(p.name for p in folder.rglob("*") if p.is_file()) == [
        "Song - Backing Track (no vocals).wav", "Song - Guitar.wav"]


def test_removed_parts_are_not_read_for_the_backing(tmp_path, parts):
    stems = CountingStems(parts)
    write(tmp_path, stems, also_remove=("vocals",))
    assert stems.reads["vocals"] == 0
    assert stems.reads["guitar"] == 1  # only for the guitar file itself
    assert all(stems.reads[n] == 1 for n in ("drums", "bass", "other", "piano"))


def test_residual_method_matches(tmp_path, parts):
    (_, backing, _, _), _ = write(tmp_path, parts, also_remove=("vocals",),
                                  backing_method="residual")
    band = sum(parts[n] for n in ("drums", "bass", "other", "piano"))
    assert np.allclose(read(backing), band, atol=1e-5)


def test_model_without_vocals_keeps_plain_name(tmp_path, parts):
    del parts["vocals"]
    (_, backing, _, _), _ = write(tmp_path, parts, also_remove=("vocals",))
    assert backing.name == "Song - Backing Track.wav"


def test_remembered_separation_gives_the_same_backing(tmp_path, parts):
    cache = StemCache(tmp_path / "cache", 1 << 30)
    cache.put("key", SR, parts)
    hit = cache.get("key")
    assert list(hit["stems"]) == PARTS
    (_, backing, _, _), _ = write(tmp_path / "out", hit["stems"], also_remove=("vocals",))
    band = sum(parts[n] for n in ("drums", "bass", "other", "piano"))
    assert np.allclose(read(backing), band, atol=1e-4)  # 24-bit FLAC round trip


# -- taking the vocals out of a track that is already split ------------------
def split_song(tmp_path, parts, with_guitar=True) -> Path:
    """The files an earlier split left behind. Returns the backing track."""
    folder = tmp_path / "Mr. Song"
    backing = sum(parts[n] for n in PARTS if n != "guitar")
    if with_guitar:
        audio_io.write(folder / "Mr. Song - Guitar", parts["guitar"], SR, "wav32f")
    return audio_io.write(folder / "Mr. Song - Backing Track", backing, SR, "wav32f")


def no_vocals(tmp_path, src, stems, **cfg):
    cfg = separator.JobConfig(output_dir=tmp_path / "elsewhere", fmt="wav32f",
                              keep_tags=False, vocals_only=True, **cfg)
    out = separator.Separator(tmp_path)._write_no_vocals(
        src, cfg, stems, read(src), SR, [])
    return out.guitar, out.backing, out.stems, out.folder


def test_full_stop_in_the_name_is_not_an_extension(tmp_path, parts):
    a = audio_io.write(tmp_path / "Mr. Song - Guitar", parts["guitar"], SR, "wav16")
    b = audio_io.write(tmp_path / "Mr. Song - Backing Track", parts["bass"], SR, "wav16")
    assert (a.name, b.name) == ("Mr. Song - Guitar.wav", "Mr. Song - Backing Track.wav")
    assert audio_io.write(tmp_path / "My Mix.wav", parts["bass"], SR, "flac").name == "My Mix.flac"


def test_backing_track_is_recognised(tmp_path, parts):
    backing = split_song(tmp_path, parts)
    assert separator.is_backing_track(backing)
    assert not separator.is_backing_track(backing.with_name("Mr. Song - Guitar.wav"))
    assert not separator.is_backing_track(
        backing.with_name("Mr. Song - Backing Track (no vocals).wav"))
    assert separator.sibling(backing, "Guitar").name == "Mr. Song - Guitar.wav"
    assert separator.sibling(backing, "Backing Track (no vocals)") is None


def test_vocals_taken_out_of_a_split_song(tmp_path, parts):
    backing = split_song(tmp_path, parts)
    before = {f: f.read_bytes() for f in backing.parent.iterdir()}
    # What the model finds in a backing track: no guitar left, everything else.
    found = dict(parts, guitar=np.zeros_like(parts["guitar"]))
    guitar, out, extra, folder = no_vocals(tmp_path, backing, found)
    assert out == backing.with_name("Mr. Song - Backing Track (no vocals).wav")
    assert guitar == backing.with_name("Mr. Song - Guitar.wav") and folder == backing.parent
    band = sum(parts[n] for n in ("drums", "bass", "other", "piano"))
    assert np.allclose(read(out), band, atol=1e-6)
    # The files that were already there are untouched, and nothing goes elsewhere.
    assert all(f.read_bytes() == data for f, data in before.items())
    assert sorted(f.name for f in tmp_path.rglob("*.wav")) == [
        "Mr. Song - Backing Track (no vocals).wav", "Mr. Song - Backing Track.wav",
        "Mr. Song - Guitar.wav"]


def test_vocals_taken_out_by_subtracting(tmp_path, parts):
    backing = split_song(tmp_path, parts, with_guitar=False)
    found = dict(parts, guitar=np.zeros_like(parts["guitar"]))
    guitar, out, _, _ = no_vocals(tmp_path, backing, found, backing_method="residual")
    assert guitar is None
    band = sum(parts[n] for n in ("drums", "bass", "other", "piano"))
    assert np.allclose(read(out), band, atol=1e-5)
