"""Choosing parts, reusing separations, naming files: the engine around the model."""
import os
import threading
import time

import numpy as np
import pytest
import soundfile as sf
from fakes import HARDWARE, SR, FakeSeparator, signal

from guitar_remover import audio_io, hardware, separator, stem_cache
from guitar_remover.models import Cancelled
from guitar_remover.output_index import OutputIndex
from guitar_remover.separator import PARTS, JobConfig, backing_label

PLAN = hardware.plan_resources(HARDWARE)


@pytest.fixture
def song(tmp_path):
    return audio_io.write(tmp_path / "in" / "Test", signal(), SR, "wav32f")


@pytest.fixture
def sep(tmp_path, fake_engine):
    return FakeSeparator(tmp_path)


def run(sep, song, tmp_path, cache=None, index=None, **cfg):
    cfg = JobConfig(output_dir=tmp_path / "out", fmt="wav32f", **cfg)
    return sep.run(song, cfg, PLAN, lambda *a: None, threading.Event(), cache, index)


def read(p):
    return sf.read(str(p), dtype="float32", always_2d=True)[0].T


def names(res):
    return sorted(p.name.removeprefix("Test - ").removesuffix(".wav") for p in res.files)


@pytest.mark.parametrize("saved,target,also,backing,want", [
    (("guitar",), "auto", (), True, ["Backing Track", "Guitar"]),
    (("guitar",), "auto", ("vocals",), True, ["Backing Track (no vocals)", "Guitar"]),
    (("bass",), "bass", (), True, ["Backing Track (no bass)", "Bass"]),
    (("vocals",), "vocals", (), True, ["Instrumental", "Vocals"]),
    (("bass", "drums"), "bass", (), False, ["Bass", "Drums"]),
    ((), "auto", ("bass", "drums"), True, ["Backing Track (no guitar, drums, bass)"]),
])
def test_any_choice_of_parts(sep, song, tmp_path, saved, target, also, backing, want):
    res = run(sep, song, tmp_path, target_stem=target, also_remove=also, save_parts=saved,
              save_backing=backing)
    assert names(res) == want
    assert all(p.parent.name == "Test" for p in res.files)


def test_all_parts_add_up_to_the_song(sep, song, tmp_path):
    res = run(sep, song, tmp_path, save_parts=PARTS, save_backing=False)
    assert len(res.files) == 6 and {p.parent.name for p in res.files} == {"Stems"}
    assert res.play == res.stems  # the player opens the six parts, each heard once
    assert np.allclose(sum(read(p) for p in res.files), read(song), atol=1e-5)
    assert {read(p).shape for p in res.files} == {read(song).shape}


def test_all_parts_with_backing_keeps_the_old_layout(sep, song, tmp_path):
    new = run(sep, song, tmp_path / "a", save_parts=PARTS)
    old = run(sep, song, tmp_path / "b", export_stems=True)  # as version 1.3 asked for it
    for res in (new, old):
        assert res.guitar.parent.name == "Test" and res.backing.parent.name == "Test"
        assert len(list((res.folder / "Stems").iterdir())) == 6


@pytest.mark.parametrize("cfg", [{}, {"also_remove": ("vocals",)},
                                 {"save_parts": ("guitar", "bass"), "target_stem": "bass"}])
def test_the_player_never_plays_a_part_twice(sep, song, tmp_path, cfg):
    res = run(sep, song, tmp_path, **cfg)
    total = sum(read(p) for p in res.play)
    full = read(song)
    left = [p for p in cfg.get("also_remove", ())]
    assert np.abs(total).max() <= np.abs(full).max() + 1e-5
    if not left:
        assert np.allclose(total, full, atol=1e-5)


def test_labels_are_different_for_different_mixes():
    import itertools
    sets = [c for n in range(1, 7) for c in itertools.combinations(PARTS, n)]
    labels = [backing_label(s) for s in sets]
    assert len(set(labels)) == len(labels)
    assert backing_label({"guitar"}) == "Backing Track"
    assert backing_label({"guitar", "vocals"}) == "Backing Track (no vocals)"


def test_source_sample_rate(sep, tmp_path):
    song = audio_io.write(tmp_path / "Test", signal(1, 48000), 48000, "wav24")
    a = run(sep, song, tmp_path, match_rate=True)
    assert {sf.info(str(p)).samplerate for p in a.files} == {48000}
    assert {sf.info(str(p)).frames for p in a.files} == {48000}
    b = run(sep, song, tmp_path / "b")
    assert {sf.info(str(p)).samplerate for p in b.files} == {44100}


def test_missing_part_is_skipped_or_explained(tmp_path):
    stems = {n: signal(seed=i) for i, n in enumerate(("drums", "bass", "other", "vocals"))}
    s, mix, notes = separator.Separator(tmp_path), sum(stems.values()), []
    cfg = JobConfig(output_dir=tmp_path, save_parts=("guitar", "piano", "bass"), keep_tags=False)
    out = s._write_outputs(tmp_path / "S.mp3", cfg, stems, mix, SR, "other", notes)
    assert out.guitar.name == "S - Other.wav" and out.backing.name == "S - Backing Track.wav"
    assert any("piano" in n for n in notes)
    cfg = JobConfig(output_dir=tmp_path, save_parts=("piano",), save_backing=False)
    with pytest.raises(RuntimeError, match="None of the chosen"):
        s._write_outputs(tmp_path / "S.mp3", cfg, stems, mix, SR, "other", [])


def test_leaving_out_other_from_a_six_part_model_says_so(sep, song, tmp_path):
    res = run(sep, song, tmp_path, target_stem="other", save_parts=("other",))
    assert names(res) == ["Backing Track (no other)", "Other"]


# -- remembered separations --------------------------------------------------
@pytest.fixture
def cache(tmp_path):
    return stem_cache.StemCache(tmp_path / "cache", 1 << 30)


def test_remembered_and_repaired(sep, song, tmp_path, cache, fake_engine):
    first = run(sep, song, tmp_path, cache)
    again = run(sep, song, tmp_path, cache)
    assert again.cached and len(fake_engine.calls) == 1
    assert np.allclose(read(first.guitar), read(again.guitar), atol=1e-5)
    for damage in (lambda f: f.write_bytes(f.read_bytes()[:60]), lambda f: f.unlink()):
        damage(cache.root / first.cache_key / "guitar.flac")
        res = run(sep, song, tmp_path, cache)  # separated again instead of failing
        assert not res.cached and np.allclose(read(first.guitar), read(res.guitar), atol=1e-5)
        assert run(sep, song, tmp_path, cache).cached


@pytest.mark.parametrize("size", [6 << 20, 20 << 20])
def test_songs_that_differ_in_the_middle_are_different(tmp_path, size):
    a, b = bytearray(size), bytearray(size)
    b[size // 2 + (2 << 20)] = 1
    (tmp_path / "a").write_bytes(a)
    (tmp_path / "b").write_bytes(b)
    args = ("m", 1, 0.25, None)
    assert stem_cache.make_key(tmp_path / "a", *args) != stem_cache.make_key(tmp_path / "b", *args)


def test_songs_remembered_by_version_1_3_are_kept(sep, song, tmp_path, cache, fake_engine):
    args = ("htdemucs_6s", 1, 0.25, None)
    res = run(sep, song, tmp_path, cache)
    old = cache.root / stem_cache.legacy_key(song, *args)
    os.replace(cache.root / res.cache_key, old)
    assert run(sep, song, tmp_path, cache).cached and len(fake_engine.calls) == 1
    # But not if the file changed since: the old key could be another song's.
    os.replace(cache.root / res.cache_key, old)
    os.utime(song, (time.time() + 60,) * 2)
    assert not run(sep, song, tmp_path, cache).cached


def test_full_disk_only_costs_the_memory(sep, song, tmp_path, cache, monkeypatch):
    def broken(*a, **k):
        raise sf.LibsndfileError(2, "disk full")
    monkeypatch.setattr(stem_cache.StemCache, "_write_entry", staticmethod(broken))
    res = run(sep, song, tmp_path, cache)
    assert res.guitar.exists() and any("for later" in n for n in res.notes)
    assert not list(cache.root.iterdir())


def test_read_only_cache_remembers_nothing(sep, song, tmp_path, cache):
    cache.read_only = True
    run(sep, song, tmp_path, cache)
    assert not cache.root.exists()


# -- same names, different songs ------------------------------------------------
@pytest.mark.parametrize("per_song", [True, False])
def test_same_named_songs_are_kept_apart(sep, tmp_path, per_song):
    index = OutputIndex(tmp_path / "outputs.json")
    a = audio_io.write(tmp_path / "Album 1" / "Test", signal(seed=1), SR, "wav16")
    b = audio_io.write(tmp_path / "Album 2" / "Test", signal(seed=2), SR, "wav16")
    ra = run(sep, a, tmp_path, index=index, folder_per_song=per_song, save_parts=PARTS)
    before = ra.guitar.read_bytes()
    rb = run(sep, b, tmp_path, index=index, folder_per_song=per_song)
    assert rb.guitar.name == "Test (2) - Guitar.wav" and any("Another song" in n for n in rb.notes)
    assert ra.guitar.read_bytes() == before
    # Saving either again goes back to its own files, also after an edit in place.
    assert run(sep, a, tmp_path, index=index, folder_per_song=per_song).guitar == ra.guitar
    audio_io.write(b, signal(seed=3), SR, "wav16")
    assert run(sep, b, tmp_path, index=index, folder_per_song=per_song).guitar == rb.guitar


def test_files_from_before_the_index_are_updated_in_place(sep, song, tmp_path):
    old = run(sep, song, tmp_path)
    assert run(sep, song, tmp_path, index=OutputIndex(tmp_path / "i.json")).guitar == old.guitar


# -- stopping ----------------------------------------------------------------
def test_nothing_left_behind(sep, song, tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        sep.run(song, JobConfig(output_dir=tmp_path / "out"), PLAN, lambda *a: None, cancel)
    assert not list(tmp_path.glob("guitar-remover-*")) and not (tmp_path / "out").exists()
    dead = tmp_path / f"{separator.TEMP_PREFIX}99999999-x"
    mine = tmp_path / f"{separator.TEMP_PREFIX}{os.getpid()}-x"
    update = tmp_path / "guitar-remover-update-x"
    for d in (dead, mine, update):
        d.mkdir()
    separator.sweep_temp()
    assert not dead.exists() and mine.exists() and update.exists()


def test_own_sample_rate_is_one_the_format_has():
    from guitar_remover.separator import _own_rate
    assert [_own_rate(r, "mp3") for r in (8000, 22050, 44100, 96000)] == [32000, 32000, 44100, 48000]
    assert [_own_rate(r, "flac") for r in (4000, 22050, 96000, 384000)] == [8000, 22050, 96000, 192000]
