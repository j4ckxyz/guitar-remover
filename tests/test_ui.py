"""The main window and settings, with a pretend engine."""
import threading
import time

import pytest
from fakes import SR, signal
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QInputDialog, QMessageBox

from guitar_remover import audio_io, worklock
from guitar_remover.separator import PARTS
from guitar_remover.settings import Settings


def pump(app, done=lambda: False, seconds=10.0):
    end = time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    return done()


@pytest.fixture
def settings(qapp, tmp_path):
    s = Settings()
    s.reset()
    for k, v in {"output_dir": str(tmp_path / "out"), "cache_dir": str(tmp_path / "cache"),
                 "update_mode": "off", "open_player_when_done": False, "api_port": 18769}.items():
        s.set(k, v)
    yield s
    s.reset()


@pytest.fixture
def win(qapp, settings, fake_engine, tmp_path, monkeypatch):
    from guitar_remover.api import service
    from guitar_remover.ui import agents_tab, main_window
    monkeypatch.setattr(worklock, "default_path", lambda: tmp_path / "lock")
    for m in (service, agents_tab):
        monkeypatch.setattr(m, "base_dir", lambda: tmp_path / "agent-api")
    w = main_window.MainWindow(settings)
    w.show()
    assert pump(qapp, lambda: w.hardware is not None)
    yield w
    if fake_engine.hold:
        fake_engine.hold.set()
    w._force_quit = True
    w.close()
    assert not w.runner.isRunning() and w.api.server is None


def songs(folder, n, seconds=0.3):
    return [audio_io.write(folder / f"Song {i}", signal(seconds, seed=i), SR, "wav16")
            for i in range(n)]


def states(w):
    rows = [w.queue_layout.itemAt(i).widget() for i in range(w.queue_layout.count() - 1)]
    return [(r.src.stem, r.state) for r in rows]


def settle(app, w):
    assert pump(app, lambda: all(s not in ("waiting", "running") for _, s in states(w)))


# -- settings from earlier versions ------------------------------------------------
@pytest.mark.parametrize("old,saved,left", [
    ({}, ("guitar",), ("guitar",)),
    ({"remove_vocals": True}, ("guitar",), ("guitar", "vocals")),
    ({"target_stem": "bass"}, ("bass",), ("bass",)),
    ({"export_stems": True}, PARTS, ("guitar",)),
    ({"target_stem": "drums", "export_stems": True, "remove_vocals": True}, PARTS,
     ("vocals", "drums"))])
def test_choices_made_in_1_3_still_hold(settings, old, saved, left):
    for k, v in old.items():
        settings.set(k, v)
    assert settings.saved_parts() == saved and settings.left_out() == left
    settings.set_parts(("bass",), ())
    assert settings.saved_parts() == ("bass",) and settings.left_out() == ()


def test_nonsense_in_settings_is_survived(settings, tmp_path):
    settings.set("quality", 99)
    settings.set("save_parts", "banjo,,")
    settings.set("leave_out", "none")
    cfg = settings.job_config(tmp_path / "x.mp3")
    assert cfg.save_parts and cfg.save_backing and cfg.shifts >= 0


# -- what to make --------------------------------------------------------------------
def test_picking_parts(qapp, win, settings, tmp_path):
    p = win.parts
    labels = [p.preset.itemText(i) for i in range(p.preset.count())]
    p._preset_chosen(labels.index("Bass and backing track"))
    assert settings.saved_parts() == settings.left_out() == ("bass",)
    win.no_vocals.click()
    assert settings.left_out() == ("vocals", "bass") or set(settings.left_out()) == {"vocals", "bass"}
    ids = win.add_files(songs(tmp_path, 1))
    settle(qapp, win)
    names = sorted(f.name for f in win.rows[ids[0]].result.files)
    assert len(names) == 2 and any(n.endswith(" - Bass.wav") for n in names)
    assert any("Backing Track (no " in n for n in names), names


def test_something_is_always_made(win):
    for row in (win.parts.saved, win.parts.left_out):
        for c in row.chips.values():
            if c.isChecked():
                c.click()
    assert any(win.parts.value())


# -- the queue --------------------------------------------------------------------------
def test_cancel_retry_and_order(qapp, win, fake_engine, tmp_path):
    fake_engine.hold = threading.Event()
    ids = win.add_files(songs(tmp_path, 3))
    assert pump(qapp, lambda: states(win)[0][1] == "running")
    win._cancel_job(ids[1])
    assert pump(qapp, lambda: states(win)[1][1] == "cancelled")  # without waiting its turn
    win._retry_job(ids[1])
    assert [s for s, _ in states(win)] == ["Song 0", "Song 1", "Song 2"]  # keeps its place
    win.cancel_all()
    settle(qapp, win)
    assert {s for _, s in states(win)} == {"cancelled"}
    win.clear_finished()
    assert not win.rows


def test_one_bad_song_doesnt_stop_the_rest(qapp, win, tmp_path):
    bad = tmp_path / "Bad <b>name.mp3"
    bad.write_bytes(b"not audio" * 100)
    good = songs(tmp_path, 1)[0]
    a, b = win.add_files([bad, good])
    settle(qapp, win)
    assert win.rows[a].state == "failed" and win.rows[b].state == "done"
    assert "Traceback" not in win.rows[a].status.text() and win.rows[a].status.text()
    assert win.rows[a].title.textFormat() == Qt.TextFormat.PlainText  # names are never HTML


def test_swapping_the_backing_track_keeps_the_players_state(qapp, win, tmp_path):
    a, b, c = songs(tmp_path, 3, seconds=2)
    old = win.open_player([("Guitar", a), ("Backing Track", b)], "Song")
    old._seek(SR)
    old.master.setValue(20)
    old.headers[0].mute.setChecked(True)
    old.headers[1].vol.setValue(70)
    win._swap_backing(old, b, c)
    new = next(w for w in win.players if w.isVisible())
    assert new is not old and new.tracks[1].path == c and new.player.position == SR
    assert "0:01.0" in new.time.text() and new.player.master == old.player.master != 1
    assert new.tracks[0].muted and new.tracks[1].gain == old.tracks[1].gain != 1
    new.close()


def test_dropping_a_folder(qapp, win, tmp_path, monkeypatch):
    added = []
    monkeypatch.setattr(win, "add_files", added.extend)
    d = tmp_path / "Album"
    for n in ("One.mp3", "Two.flac", "cover.jpg", ".hidden.mp3", "One - Guitar.wav",
              "One - Backing Track.wav", "Acoustic - Guitar.mp3", "sub/Three.m4a",
              "Stems/One - Bass.wav"):
        (d / n).parent.mkdir(parents=True, exist_ok=True)
        (d / n).write_bytes(b"x")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(d)), QUrl("https://example.com/a.mp3")])
    win.dropEvent(QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime,
                             Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    names = {p.name for p in added}
    assert {"One.mp3", "Two.flac", "Three.m4a", "Acoustic - Guitar.mp3"} <= names
    assert not names & {"One - Guitar.wav", "One - Bass.wav", ".hidden.mp3", "a.mp3", "cover.jpg"}


# -- agents ------------------------------------------------------------------------------
def test_agents_tab(qapp, win, settings, monkeypatch):
    from guitar_remover.ui import agents_tab
    from guitar_remover.ui.settings_dialog import SettingsDialog
    assert win.api.server is None and not win.agent_label.isVisible()  # off by default
    d = SettingsDialog(settings, win.hardware, win, window=win)
    tab, shown = d.agents, []
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Laptop", True))
    monkeypatch.setattr(agents_tab.TokenDialog, "exec", lambda dlg: shown.append(dlg.field.text()))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    tab._add()
    tab.on.setChecked(True)
    assert win.api.address == "http://127.0.0.1:18769" and win.agent_label.isVisible()
    assert win.api.server.tokens.check(shown[0])
    tab.list.setCurrentRow(0)
    tab._rotate()
    assert win.api.server.tokens.check(shown[1]) and not win.api.server.tokens.check(shown[0])
    tab.list.setCurrentRow(0)
    tab._remove()
    assert tab.list.count() == 0 and not win.api.server.tokens.check(shown[1])
    tab.on.setChecked(False)
    assert win.api.server is None and not win.agent_label.isVisible()
    d.close()


def test_port_in_use_is_explained(qapp, win, settings):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        settings.set("api_port", s.getsockname()[1])
        settings.set("api_enabled", True)
        assert "couldn't start" in win.apply_api_setting() and win.agent_label.isVisible()


def test_everything_can_be_reached_by_keyboard_and_has_a_name(win):
    for chip in [*win.parts.saved.chips.values(), *win.parts.left_out.chips.values()]:
        assert chip.accessibleName() and chip.focusPolicy() & Qt.FocusPolicy.TabFocus
