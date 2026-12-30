"""The player's sound output and window, with a pretend sound card and no sound."""
import sys
import time
import types

import numpy as np
import pytest
import soundfile as sf
from fakes import SR, signal

from guitar_remover import audio_io
from guitar_remover.playback import Player, Track, compute_peaks, mixdown, output_rate


class Card:
    """What sounddevice offers, for a device that only does the given rates."""

    def __init__(self, *rates):
        self.rates, self.streams, self.fail_start = rates, [], False

    def check_output_settings(self, samplerate, **_):
        if samplerate not in self.rates:
            raise ValueError("Invalid sample rate")

    def query_devices(self, kind=None):
        return {"default_samplerate": float(self.rates[0]), "name": "Pretend"}

    def OutputStream(self, samplerate, **kw):  # noqa: N802
        self.check_output_settings(samplerate)
        card = self

        class Stream:
            closed = False

            def start(self):
                if card.fail_start:
                    raise RuntimeError("Device unavailable")

            def stop(self):
                pass

            def close(self):
                self.closed = True

            def play(self, frames):
                out = np.empty((frames, 2), np.float32)
                kw["callback"](out, frames, None, None)
                return out
        self.streams.append(Stream())
        return self.streams[-1]


@pytest.fixture
def card(monkeypatch):
    c = Card(44100)
    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(
        check_output_settings=c.check_output_settings, query_devices=c.query_devices,
        OutputStream=c.OutputStream))
    return c


def track(n=SR, value=0.1, name="t"):
    t = Track(name, None, np.full((n, 2), value, np.float32))
    compute_peaks(t)
    return t


def test_rate_follows_the_device(card):
    assert output_rate() == 44100
    card.rates = (48000,)
    assert output_rate() == 48000


def test_no_sound_library_is_explained(monkeypatch):
    class Missing:
        def __getattr__(self, _):
            raise OSError("PortAudio library not found")
    monkeypatch.setitem(sys.modules, "sounddevice", Missing())
    p = Player([track()])
    assert output_rate() == 44100 and not p.play() and not p.playing and p.error


def test_device_changes_to_another_rate(card):
    p = Player([track(SR * 2), track(SR)])
    p.position, p.loop = SR, (SR // 2, SR * 3 // 2)
    card.rates = (48000,)
    assert p.play() and p.samplerate == 48000
    assert (p.position, p.loop) == (48000, (24000, 72000)) and p.length == 96000
    assert [len(t.peaks) for t in p.tracks] == [375, 188]  # waveforms match the sound again
    out = card.streams[-1].play(512)
    assert np.allclose(out, 0.1, atol=0.01) and p.position == 48512


def test_failed_start_is_reported_and_can_be_tried_again(card):
    p = Player([track()])
    card.fail_start = True
    assert not p.play() and "Device unavailable" in p.error and card.streams[0].closed
    card.fail_start = False
    assert p.play() and p.playing


def test_very_short_and_uneven_tracks():
    t = track(3)
    assert len(t.peaks) == 1 and t.peaks[0] == pytest.approx(0.1)
    assert np.allclose(mixdown([track(10), track(4)])[:, 0], [0.2] * 4 + [0.1] * 6)
    assert len(track(1000).peaks) == 4  # the end of the song is drawn too


def test_export_is_neither_clipped_nor_turned_down():
    p = Player([track(value=0.8), track(value=0.8)])
    p.tracks[0].data[:100] *= 0.5
    p.master = 0.0  # the listening volume
    out = p.render()
    assert out.max() == pytest.approx(0.999, abs=1e-4)
    assert out[0, 0] / out[0, -1] == pytest.approx(0.75, abs=1e-4)  # shape kept: not clipped
    quiet = Player([track(value=0.3)])
    quiet.master = 0.5
    assert np.allclose(quiet.render(10, 20), 0.3) and quiet.render(10, 20).shape == (2, 10)


# -- the window -------------------------------------------------------------------
def pump(app, done, seconds=20):
    end = time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    assert done()


@pytest.fixture
def window(qapp, card, tmp_path, monkeypatch):
    from guitar_remover.ui import player as ui
    monkeypatch.setattr(ui.SongData, "path", property(lambda self: tmp_path / "song.json"),
                        raising=False)
    paths = [(n, audio_io.write(tmp_path / f"Song - {n}", signal(4 - i, seed=i), SR, "wav24"))
             for i, n in enumerate(("Guitar", "Bass", "Backing Track"))]
    w = ui.PlayerWindow(paths, "Song")
    w.show()
    yield w
    pump(qapp, lambda: w.export_btn.isEnabled())
    w.close()


def test_export_kinds(qapp, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from guitar_remover.ui.player import export_path
    assert export_path(tmp_path / "a.flac", ".wav") == (tmp_path / "a.flac", ".flac")
    assert export_path(tmp_path / "No. 1", ".mp3") == (tmp_path / "No. 1.mp3", ".mp3")
    window.headers[1].mute.setChecked(True)
    window.player.master = 0.1
    want = signal(4, seed=0).T.copy()
    want[:2 * SR] += signal(2, seed=2).T
    for name, kind, sub in (("a", "WAV (*.wav)", "PCM_24"), ("b", "FLAC (*.flac)", "PCM_24")):
        monkeypatch.setattr(QFileDialog, "getSaveFileName",
                            lambda *a, n=name, k=kind: (str(tmp_path / n), k))
        window.export_mix()
        pump(qapp, lambda: window.export_btn.isEnabled())
        f = next(tmp_path.glob(f"{name}.*"))
        assert sf.info(f).subtype == sub
        assert np.allclose(sf.read(f)[0], want, atol=1e-5)
    # Never over one of the tracks that are open.
    said = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: said.append(a[-1]))
    before = window.tracks[0].path.read_bytes()
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a: (str(window.tracks[0].path), "WAV (*.wav)"))
    window.export_mix()
    assert said and window.tracks[0].path.read_bytes() == before


def test_failed_transpose_is_shown(qapp, window, monkeypatch):
    from guitar_remover.ui import player as ui

    def broken(*_):
        raise RuntimeError("x")
    monkeypatch.setattr(ui, "transpose", broken)
    window._set_key(2)
    pump(qapp, lambda: window.key_label.text() != "Transposing…")
    assert window.key_label.text() == "Couldn't change key"


def test_transposed_audio_survives_a_change_of_device(qapp, window, card):
    window._set_key(1)
    pump(qapp, lambda: window.key_label.text() != "Transposing…")
    assert not np.array_equal(window.tracks[0].data, window.originals[0])
    window.timeline.selection = (SR, 2 * SR)
    card.rates = (48000,)
    window.toggle()
    assert window.player.playing and window.timeline.selection == (48000, 96000)
    assert [len(o) for o in window.originals] == [t.frames for t in window.tracks]
    window._set_key(0)
    pump(qapp, lambda: window.key_label.text() != "Transposing…")
    assert window.tracks[0].frames == window.originals[0].shape[0] == 4 * 48000


def test_number_keys_mute(qapp, window):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    window.activateWindow()
    qapp.processEvents()
    QTest.keyClick(window, Qt.Key.Key_2)
    assert [t.muted for t in window.tracks] == [False, True, False]
    QTest.keyClick(window, Qt.Key.Key_3, Qt.KeyboardModifier.ControlModifier)
    assert [t.solo for t in window.tracks] == [False, False, True]


