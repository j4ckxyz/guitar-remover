"""Reading and writing audio: odd files, tags and sample rates."""
import subprocess
import sys
import threading

import numpy as np
import pytest
import soundfile as sf
from fakes import SR, signal

from guitar_remover import audio_io
from guitar_remover.models import Cancelled


@pytest.mark.parametrize("fmt", ["mp3", "flac", "wav16"])
def test_tags_survive_special_characters(tmp_path, fmt):
    tags = {"title": "A=B; C #1 \\ D", "artist": "Exämple"}
    path = audio_io.write(tmp_path / "x", signal(), SR, fmt, tags)
    assert audio_io.read_tags(path) == tags


def test_chapter_titles_are_not_the_song_title(tmp_path):
    song = audio_io.write(tmp_path / "x", signal(), SR, "wav16")
    meta = tmp_path / "m.txt"
    meta.write_text(";FFMETADATA1\ntitle=Real\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=900\n"
                    "title=Chapter One\n")
    subprocess.run([audio_io.ffmpeg_exe(), "-loglevel", "error", "-i", str(song), "-i", str(meta),
                    "-map_metadata", "1", "-map_chapters", "1", str(tmp_path / "c.m4a")], check=True)
    assert audio_io.read_tags(tmp_path / "c.m4a")["title"] == "Real"


def test_ogg_tags(tmp_path):
    song = audio_io.write(tmp_path / "x", signal(), SR, "wav16")
    ogg = tmp_path / "x.ogg"
    subprocess.run([audio_io.ffmpeg_exe(), "-loglevel", "error", "-i", str(song), "-metadata",
                    "title=T; 1", "-c:a", "libvorbis", str(ogg)], check=True)
    assert audio_io.read_tags(ogg).get("title") == "T; 1"


def test_broken_samples_dont_spread(tmp_path):
    x = signal()
    x[0, 5], x[1, 9] = np.nan, np.inf
    sf.write(tmp_path / "x.wav", x.T, SR, subtype="FLOAT")
    y = audio_io.decode(tmp_path / "x.wav", SR)
    assert np.isfinite(y).all() and np.allclose(y[:, 20:], x[:, 20:], atol=1e-6)


def test_probe(tmp_path):
    path = audio_io.write(tmp_path / "x", signal(2, 48000), 48000, "flac")
    info = audio_io.probe(path, untrusted=True)
    assert (info.samplerate, info.channels, info.codec) == (48000, 2, "flac")
    assert info.duration == pytest.approx(2, abs=0.01)


def test_length_is_enforced_on_real_audio(tmp_path):
    path = audio_io.write(tmp_path / "x", signal(3), SR, "wav16")
    with pytest.raises(audio_io.TooLong):
        audio_io.decode(path, SR, max_seconds=2)
    assert audio_io.decode(path, SR, max_seconds=3).shape == (2, 3 * SR)


def test_decode_can_be_cancelled(tmp_path):
    path = audio_io.write(tmp_path / "x", signal(3), SR, "wav16")
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        audio_io.decode(path, SR, cancel=stop)


@pytest.mark.parametrize("text", [
    "ffconcat version 1.0\nfile '{0}'\n", "#EXTM3U\n#EXTINF:1,\n{0}\n",
    "#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/x.ts\n", "[playlist]\nFile1={0}\n"])
def test_playlists_cannot_reach_other_files(tmp_path, text):
    secret = audio_io.write(tmp_path / "secret", signal(), SR, "wav16")
    trap = tmp_path / "song.mp3"
    trap.write_text(text.format(secret))
    with pytest.raises(audio_io.AudioError):
        audio_io.decode(trap, SR, untrusted=True)
    assert audio_io.probe(trap, untrusted=True) is None


def test_names_that_look_like_options_or_addresses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = audio_io.write(tmp_path / "-i http:x", signal(), SR, "wav16")
    assert audio_io.decode(path.name, SR).shape[1] == SR


def test_failed_write_leaves_nothing(tmp_path):
    with pytest.raises(Exception):
        audio_io.write(tmp_path / "x", signal(), -1, "wav16")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("rate", [48000, 96000, 22050])
def test_resampling_keeps_time_and_level(rate):
    t = np.arange(SR) / SR
    x = np.stack([np.sin(2 * np.pi * 997 * t)] * 2).astype(np.float32) * 0.5
    y = audio_io.resample(x, SR, rate)
    assert y.shape == (2, rate)
    want = 0.5 * np.sin(2 * np.pi * 997 * np.arange(rate) / rate)
    err = (y[0] - want)[rate // 20: -rate // 20]
    assert 20 * np.log10(np.abs(err).max() / 0.5) < -60  # in time to a fraction of a sample


@pytest.mark.parametrize("name,want", [
    ("Mr. Brightside", "Mr. Brightside"), ("a/b\\c:d", "a_b_c_d"), ("../..", "_"), ("", "Untitled"),
    ("CON", "_CON"), ("nul.mp3", "_nul.mp3"), ("...", "Untitled")])
def test_safe_names(name, want):
    assert audio_io.safe_filename(name) == want


def test_long_names_fit_the_file_system(tmp_path):
    name = audio_io.safe_filename("音" * 200)
    path = audio_io.write(tmp_path / f"{name} - Backing Track (no vocals)", signal(0.1), SR, "flac")
    assert path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script")
def test_a_stuck_decoder_can_be_cancelled(tmp_path, monkeypatch):
    import time

    stuck = tmp_path / "ffmpeg"
    stuck.write_text("#!/bin/sh\nexec sleep 30\n")
    stuck.chmod(0o755)
    monkeypatch.setattr(audio_io, "ffmpeg_exe", lambda: str(stuck))
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    t = time.monotonic()
    with pytest.raises(Cancelled):
        audio_io.decode(tmp_path / "x.wav", 44100, cancel=cancel)
    assert time.monotonic() - t < 5
