"""Drive the real UI: add a song, wait for it to finish, screenshot each stage.

usage: python tests/ui_smoke.py SONG OUT_DIR [light|dark]
"""
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QCoreApplication, Qt, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

song, out = Path(sys.argv[1]), Path(sys.argv[2])
scheme = sys.argv[3] if len(sys.argv) > 3 else "light"
out.mkdir(parents=True, exist_ok=True)

QCoreApplication.setOrganizationName("GuitarRemoverTest")
QCoreApplication.setApplicationName("Guitar Remover Test")
app = QApplication(sys.argv)
app.styleHints().setColorScheme(Qt.ColorScheme.Dark if scheme == "dark" else Qt.ColorScheme.Light)

from guitar_remover.app import _apply_platform_style  # noqa: E402
from guitar_remover.settings import Settings  # noqa: E402
from guitar_remover.ui.icon import app_icon  # noqa: E402
from guitar_remover.ui.main_window import MainWindow  # noqa: E402
from guitar_remover.ui.settings_dialog import SettingsDialog  # noqa: E402

_apply_platform_style(app)
app.setWindowIcon(app_icon())
s = Settings()
s.reset()
s.set("models_dir", os.environ.get("MODELS_DIR", ""))
s.set("output_dir", str(out / "tracks"))
s.set("update_mode", "off")
s.set("quality", int(os.environ.get("QUALITY", "1")))
win = MainWindow(s)
win.show()
t0 = time.monotonic()


def shot(name):
    win.grab().save(str(out / f"{scheme}-{name}.png"))
    print(f"[{time.monotonic() - t0:5.1f}s] shot {name}", flush=True)


state = {"stage": 0, "running_shot": False}


def tick():
    st = state["stage"]
    if st == 0 and win.hardware is not None:
        shot("1-empty")
        dlg = SettingsDialog(s, win.hardware, win, window=win)
        dlg.show()
        from PySide6.QtWidgets import QTabWidget
        tw = dlg.findChild(QTabWidget)
        for i in range(tw.count()):
            tw.setCurrentIndex(i)
            app.processEvents()
            dlg.grab().save(str(out / f"{scheme}-settings-{i}.png"))
        dlg.close()
        win.add_files([song])
        state["stage"] = 1
    elif st == 1:
        rows = list(win.rows.values())
        r = rows[0]
        if r.state == "running" and "Separating" in r.status.text() and r.bar.value() > 300 \
                and not state["running_shot"]:
            shot("2-running")
            state["running_shot"] = True
        if r.state in ("done", "failed", "cancelled"):
            print("row:", r.state, r.status.text().replace("\n", " | "), flush=True)
            shot("3-done")
            state["stage"] = 2
    elif st == 2 and win.players:
        pw = win.players[0]
        pw.resize(1000, 460)
        app.processEvents()
        pw.grab().save(str(out / f"{scheme}-4-player.png"))
        print("player tracks:", [t.name for t in pw.tracks], flush=True)
        # Select a stretch in the middle, mute the guitar, turn backing to 80%, zoom in.
        sr = pw.player.samplerate
        a = int(pw.player.length * 0.4)
        b = a + int(min(10 * sr, pw.player.length * 0.4))
        pw.timeline.selection = (a, b)
        pw.timeline.selection_changed.emit(pw.timeline.selection)
        pw.loop_btn.setChecked(True)
        pw.headers[0].mute.setChecked(True)
        pw.headers[1].vol.setValue(80)
        pw.timeline.zoom(3, pw.timeline.frame_to_x((a + b) // 2))
        # Play silently to exercise the real audio stream.
        pw.master.setValue(0)
        state["loop"] = (a / sr, b / sr)
        pw.player.seek(b - int(0.5 * sr))
        pw.toggle()
        state["play_t"] = time.monotonic()
        state["stage"] = 3
    elif st == 3 and time.monotonic() - state["play_t"] > 1.5:
        pw = win.players[0]
        sr = pw.player.samplerate
        pos = pw.player.position / sr
        print(f"playing={pw.player.playing} pos={pos:.2f}s (loop {state['loop'][0]:.2f} to "
              f"{state['loop'][1]:.2f}, started 0.5 before its end) err={pw.player.error}", flush=True)
        app.processEvents()
        pw.grab().save(str(out / f"{scheme}-5-player-loop.png"))
        pw.toggle()
        # A song that is already split: the player takes the vocals out of its
        # backing track, then swaps that in.
        print("vocals button:", pw.vocals_btn.text(), flush=True)
        pw.vocals_btn.click()
        print("while working:", pw.vocals_btn.text(), pw.vocals_btn.isEnabled(), flush=True)
        state["stage"] = 3.5
    elif st == 3.5:
        pw = next((w for w in win.players if w.isVisible()
                   and any("no vocals" in t.name for t in w.tracks)), None)
        if pw is not None:
            r = list(win.rows.values())[-1]
            print("removed:", r.title.text(), "|", r.status.text().replace("\n", " | "),
                  flush=True)
            print("player tracks:", [t.name for t in pw.tracks], "button:",
                  pw.vocals_btn.text(), flush=True)
            pw.master.setValue(0)
            pw.resize(1000, 460)
            app.processEvents()
            pw.grab().save(str(out / f"{scheme}-6-player-no-vocals.png"))
            pw.vocals_btn.click()  # and back again, which needs no processing
            state["stage"] = 3.7
    elif st == 3.7:
        pw = next(w for w in win.players if w.isVisible())
        print("brought back:", [t.name for t in pw.tracks], "button:", pw.vocals_btn.text(),
              "players open:", sum(w.isVisible() for w in win.players), flush=True)
        pw.close()
        # "Save Again" must reuse the remembered separation, here with the vocals
        # ticked off on the main window as well.
        s.set("format", "mp3")
        s.set("open_player_when_done", False)
        win.no_vocals.click()
        first = list(win.rows.values())[0]
        first.again.click()
        state["stage"] = 4
    elif st == 4:
        r = list(win.rows.values())[-1]
        if r.state in ("done", "failed", "cancelled"):
            print("save again:", r.state, r.status.text().replace("\n", " | "),
                  r.result.backing.name if r.result else "", flush=True)
            shot("7-no-vocals")
            state["stage"] = 5
            QTimer.singleShot(300, win.close)
            QTimer.singleShot(1500, app.quit)
    if time.monotonic() - t0 > 400:
        print("TIMEOUT", flush=True)
        app.quit()


timer = QTimer()
timer.timeout.connect(tick)
timer.start(200)
code = app.exec()
print("exit", code)
