"""A small multitrack player: waveforms of the guitar and backing track, with
playback, seeking, loop selection, per-track volume/mute/solo and mix export."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import numpy as np
import threading

from PySide6.QtCore import QEvent, QLineF, QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QKeySequence, QPainter,
                           QPalette, QPen, QPixmap, QShortcut)
from PySide6.QtWidgets import (QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
                               QInputDialog, QMenu, QLabel, QMessageBox, QPushButton,
                               QScrollBar, QSizePolicy, QSlider, QToolButton, QVBoxLayout,
                               QWidget)

from .. import APP_NAME, audio_io
from ..analysis import Tempo, analyse, click_track
from ..pitch import describe as describe_key
from ..pitch import transpose
from ..playback import PEAK_BLOCK, Player, Track, load_track, mixdown, output_rate
from ..separator import BACKING_LABEL, NO_VOCALS, is_backing_track, sibling
from ..songdata import SongData
from .widgets import mix as mix_color
from .widgets import PART_COLOURS, secondary, small, theme_icon

LANE_H = 116  # preferred lane height; lanes stretch with the window
MIN_LANE_H = 80
RULER_H = 44  # top row: saved loops; bottom row: bars (or time)
LOOP_ROW_H = 17
CTRL = "⌘" if sys.platform == "darwin" else "Ctrl"
TRACK_COLOURS = ["#f5793a", "#3a8ef5", "#2bb673", "#b35cf0", "#e84a6f", "#d9a400"]


def lane_colours(names: list[str]) -> list[str]:
    """Each part keeps its colour from the main window; anything else gets a spare one."""
    known = [PART_COLOURS.get(n.lower()) for n in names]
    spare = iter([c for c in TRACK_COLOURS[1:] + TRACK_COLOURS[:1] if c not in known])
    return [c or next(spare, TRACK_COLOURS[0]) for c in known]


def fmt_time(seconds: float, precise: bool = True) -> str:
    seconds = max(0.0, seconds)
    m, s = divmod(seconds, 60)
    return f"{int(m)}:{s:04.1f}" if precise else f"{int(m)}:{int(s):02d}"


class Timeline(QWidget):
    """Ruler plus one waveform lane per track. Click to move the playhead,
    drag to select a region to loop, Ctrl/⌘ + scroll or pinch to zoom."""

    seek_requested = Signal(int)
    selection_changed = Signal(object)  # (start, end) frames or None
    view_changed = Signal()
    loop_clicked = Signal(object)  # a saved loop dict

    def __init__(self, player: Player, parent=None):
        super().__init__(parent)
        self.player = player
        self.tracks = player.tracks
        self.colours = lane_colours([t.name for t in self.tracks])
        self.setAccessibleName("Waveforms")
        self.spp = 1.0  # samples per pixel, set by fit()
        self.offset = 0  # first visible sample
        self.selection: tuple[int, int] | None = None
        self._drag_from: int | None = None
        self._cache: QPixmap | None = None
        self.follow = True
        self.tempo = None  # analysis.Tempo once detected
        self.snap_bars = True
        self.loops: list[dict] = []  # saved loops, drawn as markers on the ruler
        self._loop_rects: list[tuple[QRectF, dict]] = []
        self.setMinimumHeight(RULER_H + MIN_LANE_H * len(self.tracks))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.grabGesture(Qt.GestureType.PinchGesture)

    def sizeHint(self):
        return QSize(800, RULER_H + LANE_H * len(self.tracks))

    # -- geometry -------------------------------------------------------------
    @property
    def lane_h(self) -> float:
        return (self.height() - RULER_H) / max(1, len(self.tracks))

    @property
    def length(self) -> int:
        return self.player.length

    def max_offset(self) -> int:
        return max(0, int(self.length - self.width() * self.spp))

    def fit(self):
        self.spp = max(1.0, self.length / max(1, self.width()))
        self.offset = 0
        self.invalidate()

    def zoom(self, factor: float, anchor_x: float | None = None):
        if anchor_x is None:
            anchor_x = self.width() / 2
        anchor = self.offset + anchor_x * self.spp
        fit_spp = max(1.0, self.length / max(1, self.width()))
        self.spp = float(np.clip(self.spp / factor, 4.0, fit_spp))
        self.offset = int(np.clip(anchor - anchor_x * self.spp, 0, self.max_offset()))
        self.invalidate()

    def x_to_frame(self, x: float) -> int:
        return int(np.clip(self.offset + x * self.spp, 0, self.length))

    def frame_to_x(self, f: int) -> float:
        return (f - self.offset) / self.spp

    def set_offset(self, off: int):
        off = int(np.clip(off, 0, self.max_offset()))
        if off != self.offset:
            self.offset = off
            self.invalidate()

    def invalidate(self):
        self._cache = None
        self.update()
        self.view_changed.emit()

    def resizeEvent(self, e):
        if e.oldSize().width() <= 0 or self.spp * e.oldSize().width() >= self.length * 0.999:
            self.fit()
        else:
            self.offset = min(self.offset, self.max_offset())
            self.invalidate()
        super().resizeEvent(e)

    def changeEvent(self, e):
        if e.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange,
                        QEvent.Type.StyleChange):
            self._cache = None
            self.update()
        super().changeEvent(e)

    # -- drawing ----------------------------------------------------------------
    def _columns(self, t: Track, width: int) -> tuple[np.ndarray, np.ndarray]:
        """Peak and RMS value for each pixel column in view."""
        start = self.offset
        edges = start + np.arange(width + 1) * self.spp
        if self.spp >= PEAK_BLOCK:
            n = len(t.peaks)
            idx = np.clip((edges / PEAK_BLOCK).astype(np.int64), 0, n)
            lo, hi = idx[:-1], np.maximum(idx[1:], idx[:-1] + 1)
            valid = lo < n
            lo, hi = np.minimum(lo, n - 1), np.minimum(hi, n)
            peak = _reduce_max(t.peaks, lo, hi)
            rms = _reduce_mean(t.rms, lo, hi)
            peak[~valid] = 0
            rms[~valid] = 0
            return peak, rms
        a = int(start)
        b = min(t.frames, int(edges[-1]) + 1)
        seg = np.abs(t.data[a:b]).max(axis=1) if b > a else np.zeros(0, np.float32)
        cols = np.clip(((np.arange(len(seg)) + a - start) / self.spp).astype(np.int64),
                       0, width - 1)
        peak = np.zeros(width, np.float32)
        np.maximum.at(peak, cols, seg)
        return peak, peak * 0.6

    def _render_cache(self) -> QPixmap:
        dpr = self.devicePixelRatioF()
        pm = QPixmap(QSize(int(self.width() * dpr), int(self.height() * dpr)))
        pm.setDevicePixelRatio(dpr)
        pal = self.palette()
        base = pal.color(QPalette.ColorRole.Base)
        window = pal.color(QPalette.ColorRole.Window)
        text = pal.color(QPalette.ColorRole.WindowText)
        dark = window.lightness() < 128
        pm.fill(window)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        w = self.width()

        # Ruler: saved loops on top, bar numbers (or time) underneath.
        p.fillRect(QRectF(0, 0, w, RULER_H), mix_color(window, text, 0.04))
        f = QFont(self.font())
        f.setPointSizeF(f.pointSizeF() * 0.8)
        p.setFont(f)
        sr = self.player.samplerate
        secs_per_px = self.spp / sr
        t0 = self.offset / sr
        tick_col = mix_color(window, text, 0.5)
        bar_lines: list[float] = []
        beat_lines: list[float] = []
        tp = self.tempo
        if tp is not None and len(tp.beats) > 1:
            px_per_beat = tp.beat_period() / secs_per_px
            px_per_bar = px_per_beat * tp.beats_per_bar
            label_every = next((n for n in (1, 2, 4, 8, 16, 32) if n * px_per_bar >= 34), 64)
            bars = tp.bar_starts
            for k, bt in enumerate(bars):
                x = (bt - t0) / secs_per_px
                if -40 <= x <= w:
                    bar_lines.append(x)
                    if k % label_every == 0:
                        p.setPen(tick_col)
                        p.drawLine(QLineF(x, RULER_H - 9, x, RULER_H))
                        p.drawText(QPointF(x + 3, RULER_H - 10), str(k + 1))
            if px_per_beat >= 10:
                for bt in tp.beats:
                    x = (bt - t0) / secs_per_px
                    if 0 <= x <= w:
                        beat_lines.append(x)
                        p.setPen(mix_color(window, text, 0.3))
                        p.drawLine(QLineF(x, RULER_H - 4, x, RULER_H))
        else:
            step = next((s for s in (0.1, 0.25, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300)
                         if s / secs_per_px >= 70), 600)
            tick = np.ceil(t0 / step) * step
            p.setPen(tick_col)
            while True:
                x = (tick - t0) / secs_per_px
                if x > w:
                    break
                p.drawLine(QLineF(x, RULER_H - 7, x, RULER_H))
                p.drawText(QPointF(x + 3, RULER_H - 9), fmt_time(tick, step < 1))
                tick += step
        # Saved loops
        self._loop_rects = []
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        accent = self.palette().color(QPalette.ColorRole.Accent)
        for loop in self.loops:
            x1 = (loop["start"] - t0) / secs_per_px
            x2 = (loop["end"] - t0) / secs_per_px
            if x2 < 0 or x1 > w:
                continue
            rect = QRectF(x1, 2, max(4.0, x2 - x1), LOOP_ROW_H - 3)
            fill = QColor(accent)
            fill.setAlphaF(0.28)
            p.setPen(QPen(accent, 1))
            p.setBrush(fill)
            p.drawRoundedRect(rect, 4, 4)
            p.setPen(text)
            p.drawText(rect.adjusted(5, 0, -3, 0),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       p.fontMetrics().elidedText(loop["name"], Qt.TextElideMode.ElideRight,
                                                  int(rect.width() - 8)))
            self._loop_rects.append((rect, loop))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setPen(mix_color(window, text, 0.15))
        p.drawLine(QLineF(0, RULER_H - 0.5, w, RULER_H - 0.5))

        any_solo = any(t.solo for t in self.tracks)
        for i, t in enumerate(self.tracks):
            lane_h = self.lane_h
            top = RULER_H + i * lane_h
            lane = QRectF(0, top + 1, w, lane_h - 2)
            p.fillRect(lane, mix_color(base, text, 0.03 if not dark else 0.05))
            colour = QColor(self.colours[i])
            silent = t.muted or (any_solo and not t.solo)
            if silent:
                colour = mix_color(colour, window, 0.72)
            light = mix_color(colour, base, 0.45)
            mid = top + lane_h / 2
            half = lane_h / 2 - 8
            peak, rms = self._columns(t, w)
            scale = half * min(t.gain, 2.0) / 1.0
            pk = np.minimum(peak * scale, half)
            rm = np.minimum(rms * scale, half)
            p.setPen(QPen(light, 1))
            p.drawLines([QLineF(x + 0.5, mid - h, x + 0.5, mid + h)
                         for x, h in enumerate(pk) if h > 0.3])
            p.setPen(QPen(colour, 1))
            p.drawLines([QLineF(x + 0.5, mid - h, x + 0.5, mid + h)
                         for x, h in enumerate(rm) if h > 0.3])
            p.setPen(mix_color(window, text, 0.12))
            p.drawLine(QLineF(0, mid, w, mid))
            p.drawLine(QLineF(0, top + lane_h - 0.5, w, top + lane_h - 0.5))
        h = self.height()
        if beat_lines:
            p.setPen(QPen(mix_color(window, text, 0.07), 1))
            p.drawLines([QLineF(x, RULER_H, x, h) for x in beat_lines])
        if bar_lines:
            p.setPen(QPen(mix_color(window, text, 0.16), 1))
            p.drawLines([QLineF(x, RULER_H, x, h) for x in bar_lines])
        p.end()
        return pm

    def paintEvent(self, _):
        if self._cache is None or self._cache.size() != self.size() * self.devicePixelRatioF():
            self._cache = self._render_cache()
        p = QPainter(self)
        p.drawPixmap(0, 0, self._cache)
        pal = self.palette()
        accent = pal.color(QPalette.ColorRole.Accent)
        text = pal.color(QPalette.ColorRole.WindowText)
        h = self.height()
        sel = self.selection
        if sel:
            x1, x2 = self.frame_to_x(sel[0]), self.frame_to_x(sel[1])
            c = QColor(accent)
            c.setAlphaF(0.22)
            p.fillRect(QRectF(x1, 0, x2 - x1, h), c)
            p.setPen(QPen(accent, 1))
            p.drawLine(QLineF(x1, 0, x1, h))
            p.drawLine(QLineF(x2, 0, x2, h))
        x = self.frame_to_x(self.player.position)
        if -2 <= x <= self.width() + 2:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(text, 1.5))
            p.drawLine(QLineF(x, 0, x, h))
            p.setBrush(text)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawPolygon([QPointF(x - 5, 0), QPointF(x + 5, 0), QPointF(x, 7)])

    def tick(self):
        """Called by the window's timer while playing."""
        if self.follow and self.player.playing:
            x = self.frame_to_x(self.player.position)
            if x > self.width() * 0.92 or x < 0:
                self.set_offset(int(self.player.position - self.width() * self.spp * 0.08))
        self.update()

    # -- mouse / gestures -------------------------------------------------------
    def _snap(self, frame: int, mods) -> int:
        """Snap to the nearest bar start (hold Alt/Option for free selection)."""
        if (not self.snap_bars or self.tempo is None or len(self.tempo.beats) < 2
                or mods & Qt.KeyboardModifier.AltModifier):
            return frame
        sr = self.player.samplerate
        return int(np.clip(self.tempo.snap(frame / sr, "bar") * sr, 0, self.length))

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            if e.position().y() < LOOP_ROW_H:
                for rect, loop in self._loop_rects:
                    if rect.contains(e.position()):
                        self.loop_clicked.emit(loop)
                        return
            self._drag_from = self.x_to_frame(e.position().x())
            self._pressed_x = e.position().x()

    def mouseMoveEvent(self, e):
        if self._drag_from is not None and abs(e.position().x() - self._pressed_x) > 3:
            f = self.x_to_frame(e.position().x())
            a, b = sorted((self._drag_from, f))
            a, b = self._snap(a, e.modifiers()), self._snap(b, e.modifiers())
            if b <= a and self.tempo is not None and self.snap_bars:
                b = self._snap(a + int(self.tempo.beat_period() * self.tempo.beats_per_bar
                                       * self.player.samplerate), e.modifiers())
            self.selection = (a, b)
            self.update()

    def mouseReleaseEvent(self, e):
        if self._drag_from is None:
            return
        if abs(e.position().x() - self._pressed_x) <= 3:
            self.selection = None
            self.selection_changed.emit(None)
            self.seek_requested.emit(self._drag_from)
        else:
            self.selection_changed.emit(self.selection)
            if self.selection:
                self.seek_requested.emit(self.selection[0])
        self._drag_from = None
        self.update()

    def wheelEvent(self, e):
        mods = e.modifiers()
        dy = e.angleDelta().y()
        dx = e.angleDelta().x()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
            self.zoom(1.0015 ** dy, e.position().x())
        else:
            pixels = e.pixelDelta()
            delta = (pixels.x() or pixels.y()) if not pixels.isNull() else (dx or dy) / 4
            if mods & Qt.KeyboardModifier.ShiftModifier and pixels.isNull():
                delta = dy / 4
            self.follow = False
            self.set_offset(int(self.offset - delta * self.spp))
        e.accept()

    def event(self, e):
        if e.type() == QEvent.Type.NativeGesture:
            if e.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                self.zoom(1 + e.value(), e.position().x())
                return True
        if e.type() == QEvent.Type.Gesture:
            g = e.gesture(Qt.GestureType.PinchGesture)
            if g is not None:
                self.zoom(g.scaleFactor(), self.mapFromGlobal(g.centerPoint().toPoint()).x())
                return True
        return super().event(e)


def _reduce_max(values: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    # Columns span >= 1 block and are contiguous, so reduceat on lo is exact
    # except the final column, which we bound by hi[-1].
    out = np.maximum.reduceat(values, lo).astype(np.float32)
    out[-1] = values[lo[-1]:hi[-1]].max()
    same = np.r_[lo[1:] == lo[:-1], False]  # reduceat quirk when lo[i] == lo[i+1]
    out[same] = values[lo[same]]
    return out


def _reduce_mean(values: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    csum = np.r_[0.0, np.cumsum(values, dtype=np.float64)]
    return ((csum[hi] - csum[lo]) / np.maximum(1, hi - lo)).astype(np.float32)


class TrackHeader(QWidget):
    """Name, mute/solo and volume for one lane."""

    changed = Signal()

    def __init__(self, track: Track, colour: str, parent=None, key: str = ""):
        super().__init__(parent)
        self.track = track
        self.colour = QColor(colour)
        self.setMinimumHeight(MIN_LANE_H)
        self.setFixedWidth(210)
        name = QLabel(track.name)
        name.setTextFormat(Qt.TextFormat.PlainText)
        f = name.font()
        f.setWeight(QFont.Weight.DemiBold)
        name.setFont(f)
        name.setToolTip(str(track.path or track.name))
        self.mute = QPushButton("Mute")
        self.mute.setCheckable(True)
        self.mute.setAccessibleName(f"Mute {track.name}")
        self.mute.setToolTip("Silence this track" + (f" ({key})" if key else ""))
        self.solo = QPushButton("Solo")
        self.solo.setCheckable(True)
        self.solo.setAccessibleName(f"Solo {track.name}")
        self.solo.setToolTip("Hear only this track" + (f" ({CTRL}+{key})" if key else ""))
        for b in (self.mute, self.solo):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.toggled.connect(self._apply)
        self.vol = QSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 200)
        self.vol.setValue(int(track.gain * 100))
        self.vol.setToolTip("Volume (double-click to reset)")
        self.vol.setAccessibleName(f"{track.name} volume")
        self.vol.valueChanged.connect(self._apply)
        self.vol.installEventFilter(self)
        self.vol_label = small(secondary(QLabel()), 0.85)
        self.vol_label.setMinimumWidth(38)
        self.vol_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        buttons.addWidget(self.mute)
        buttons.addWidget(self.solo)
        buttons.addStretch(1)
        vol_row = QHBoxLayout()
        vol_row.addWidget(self.vol, 1)
        vol_row.addWidget(self.vol_label)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 8, 10, 8)
        lay.setSpacing(4)
        lay.addWidget(name)
        lay.addLayout(buttons)
        lay.addLayout(vol_row)
        lay.addStretch(1)
        self._apply()

    def eventFilter(self, obj, e):
        if obj is self.vol and e.type() == QEvent.Type.MouseButtonDblClick:
            self.vol.setValue(100)
            return True
        return super().eventFilter(obj, e)

    def _apply(self, *_):
        self.track.gain = self.vol.value() / 100
        self.track.muted = self.mute.isChecked()
        self.track.solo = self.solo.isChecked()
        v = self.vol.value()
        self.vol_label.setText("Off" if v == 0 else f"{v}%")
        self.changed.emit()

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(QRectF(0, 6, 5, self.height() - 12), self.colour)


class _Bridge(QObject):
    """Carries results from worker threads back to the UI thread."""
    tempo_ready = Signal(object)
    transposed = Signal(int, object)  # semitones, list of arrays or None if it failed
    exported = Signal(str, str)  # file name, error message or ""


class PlayerWindow(QWidget):
    vocals_requested = Signal(object)  # the backing track to swap for its other version

    def __init__(self, paths: list[tuple[str, Path]], title: str, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{title} · {APP_NAME}")
        self.title = title
        rate = output_rate()
        self.tracks = [load_track(p, name, rate) for name, p in paths]
        self.player = Player(self.tracks, rate)
        self._rate = rate  # the rate self.originals and the timeline are in
        self.originals = [t.data for t in self.tracks]  # untransposed audio
        self.song = SongData(paths[0][1])
        self.semitones = 0
        self._bridge = _Bridge()
        self._bridge.tempo_ready.connect(self._tempo_ready)
        self._bridge.transposed.connect(self._transposed)
        self._bridge.exported.connect(self._exported)
        room = self.screen().availableGeometry().height() - 60 if self.screen() else 900
        self.resize(1060, min(room, RULER_H + LANE_H * len(self.tracks) + 150))
        self.setMinimumWidth(780)  # the top row, with its vocals button, just fits

        self.timeline = Timeline(self.player)
        self.timeline.seek_requested.connect(self._seek)
        self.timeline.selection_changed.connect(self._selection)
        self.timeline.view_changed.connect(self._sync_scrollbar)
        self.timeline.loop_clicked.connect(self._use_loop)
        self.timeline.loops = self.song.loops
        self.scroll = QScrollBar(Qt.Orientation.Horizontal)
        self.scroll.valueChanged.connect(self._scrolled)

        headers = QVBoxLayout()
        headers.setContentsMargins(0, RULER_H, 0, 0)
        headers.setSpacing(0)
        self.headers = []
        for i, t in enumerate(self.tracks):
            h = TrackHeader(t, self.timeline.colours[i], key=str(i + 1) if i < 9 else "")
            h.changed.connect(self.timeline.invalidate)
            headers.addWidget(h, 1)
            self.headers.append(h)

        body = QGridLayout()
        body.setSpacing(0)
        body.setContentsMargins(0, 0, 0, 0)
        body.addLayout(headers, 0, 0)
        body.addWidget(self.timeline, 0, 1)
        body.addWidget(self.scroll, 1, 1)
        body.setColumnStretch(1, 1)
        body.setRowStretch(0, 1)

        # Transport
        def tool(icon: str, fallback: str, tip: str, slot, shortcut: str | None = None):
            b = QToolButton()
            ic = theme_icon(icon)
            if ic.isNull():
                b.setText(fallback)
            else:
                b.setIcon(ic)
                b.setIconSize(QSize(20, 20))
            b.setToolTip(tip + (f" ({shortcut})" if shortcut else ""))
            b.setAccessibleName(tip)
            b.setAutoRaise(True)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(slot)
            return b

        self.to_start = tool("MediaSkipBackward", "⏮", "Go to start", self._home, "Home")
        self.back = tool("MediaSeekBackward", "⏪", "Back 5 seconds", lambda: self._skip(-5), "←")
        self.play_btn = tool("MediaPlaybackStart", "▶", "Play or pause", self.toggle, "Space")
        self.play_btn.setIconSize(QSize(28, 28))
        self.fwd = tool("MediaSeekForward", "⏩", "Forward 5 seconds", lambda: self._skip(5), "→")
        self.loop_btn = QPushButton("Loop Selection")
        self.loop_btn.setCheckable(True)
        self.loop_btn.setToolTip("Repeat the selected part (L). Drag across the waveform to select.")
        self.loop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.loop_btn.toggled.connect(self._apply_loop)
        self.loop_btn.setEnabled(False)
        self.time = QLabel()
        tf = QFont(self.time.font())
        tf.setStyleHint(QFont.StyleHint.Monospace)
        tf.setFeature(QFont.Tag("tnum"), 1)
        tf.setPointSizeF(tf.pointSizeF() * 1.15)
        self.time.setFont(tf)
        self.sel_label = small(secondary(QLabel("Drag across the waveforms to select a part")),
                               0.88)

        zoom_out = tool("ZoomOut", "−", "Zoom out", lambda: self.timeline.zoom(1 / 1.6), "−")
        zoom_in = tool("ZoomIn", "+", "Zoom in", lambda: self.timeline.zoom(1.6), "+")
        zoom_fit = tool("ZoomFitBest", "Fit", "Show the whole song", self.timeline.fit, "0")
        self.master = QSlider(Qt.Orientation.Horizontal)
        self.master.setRange(0, 100)
        self.master.setValue(100)
        self.master.setFixedWidth(110)
        self.master.setToolTip("Overall volume, for listening only")
        self.master.setAccessibleName("Overall volume")
        self.master.valueChanged.connect(lambda v: setattr(self.player, "master", v / 100))
        vol_icon = QLabel()
        ic = theme_icon("AudioVolumeHigh")
        if not ic.isNull():
            vol_icon.setPixmap(ic.pixmap(18, 18))
        self.export_btn = export = QPushButton("Export Mix…")
        export.setToolTip("Save this mix (with each track's volume, mute and solo) as a "
                          f"new file ({CTRL}+E)")
        export.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        export.clicked.connect(self.export_mix)
        self.vocals_btn = QPushButton()
        self.vocals_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vocals_btn.clicked.connect(
            lambda: self.vocals_requested.emit(self._swappable_backing()))
        self.set_vocals_busy(False)

        transport = QHBoxLayout()
        transport.setContentsMargins(14, 8, 14, 8)
        transport.setSpacing(4)
        for w in (self.to_start, self.back, self.play_btn, self.fwd):
            transport.addWidget(w)
        transport.addSpacing(10)
        transport.addWidget(self.time)
        transport.addSpacing(14)
        transport.addWidget(self.loop_btn)
        transport.addStretch(1)
        transport.addWidget(self.vocals_btn)
        transport.addSpacing(10)
        for w in (zoom_out, zoom_fit, zoom_in):
            transport.addWidget(w)
        transport.addSpacing(10)
        transport.addWidget(vol_icon)
        transport.addWidget(self.master)

        practice = self._build_practice_bar()

        hint = QHBoxLayout()
        hint.setContentsMargins(16, 8, 16, 10)
        hint.addWidget(self.sel_label, 1)
        hint.addWidget(small(secondary(QLabel(
            f"Space play/pause · ← → skip · 1 to {len(self.tracks)} mute · "
            f"{CTRL} + scroll to zoom")), 0.85))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addLayout(transport)
        root.addLayout(practice)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Plain)
        line.setForegroundRole(QPalette.ColorRole.Mid)
        root.addWidget(line)
        root.addLayout(body, 1)
        root.addLayout(hint)

        for key, slot in [("Space", self.toggle), ("Left", lambda: self._skip(-5)),
                          ("Right", lambda: self._skip(5)), ("Home", self._home),
                          ("End", lambda: self._seek(self.player.length)),
                          ("L", self.loop_btn.toggle), ("C", self.countin_btn.toggle),
                          ("+", lambda: self.timeline.zoom(1.6)),
                          ("=", lambda: self.timeline.zoom(1.6)),
                          ("-", lambda: self.timeline.zoom(1 / 1.6)), ("0", self.timeline.fit),
                          (QKeySequence.StandardKey.Close, self.close)]:
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(slot)
        for i, h in enumerate(self.headers[:9], 1):
            for key, button in ((str(i), h.mute), (f"Ctrl+{i}", h.solo)):
                QShortcut(QKeySequence(key), self).activated.connect(button.toggle)
        for key, button in (("Ctrl+E", self.export_btn), ("Ctrl+S", self.save_loop_btn)):
            QShortcut(QKeySequence(key), self).activated.connect(button.click)

        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        self._was_playing = False
        self._update_time()
        self._refresh_loops()

        # Tempo: remembered corrections, otherwise detect in the background.
        if self.song.data.get("tempo"):
            self._tempo_ready(Tempo.from_dict(self.song.data["tempo"]))
        else:
            self._detect_tempo()
        if self.song.data.get("transpose"):
            self._set_key(int(self.song.data["transpose"]))

    # -- transport ------------------------------------------------------------
    def toggle(self):
        if self.player.playing:
            self.player.pause()
        else:
            self.timeline.follow = True
            if not self.player.play(self._count_in_audio()):
                QMessageBox.warning(self, "Can't play audio", self.player.error or "")
            self._follow_rate()
        self._update_play_icon()

    def _follow_rate(self):
        """The output device changed to one with another sample rate: the player has
        converted its audio, so bring everything else that counts in frames along."""
        old, new = self._rate, self.player.samplerate
        if old == new:
            return
        self._rate = new
        if self.semitones:
            self.originals = [np.ascontiguousarray(audio_io.resample(d.T, old, new).T)
                              for d in self.originals]
        else:
            self.originals = [t.data for t in self.tracks]
        if sel := self.timeline.selection:
            self.timeline.selection = tuple(int(x * new / old) for x in sel)
        self.timeline.fit()
        self._update_time()

    def _update_play_icon(self):
        ic = theme_icon("MediaPlaybackPause" if self.player.playing else "MediaPlaybackStart")
        if ic.isNull():
            self.play_btn.setText("⏸" if self.player.playing else "▶")
        else:
            self.play_btn.setIcon(ic)

    def _seek(self, frame: int):
        self.player.seek(frame)
        self.timeline.follow = True
        self.timeline.update()
        self._update_time()

    def _skip(self, s: float):
        self.player.skip(s)
        self.timeline.follow = True
        x = self.timeline.frame_to_x(self.player.position)
        if not 0 <= x <= self.timeline.width():
            self.timeline.set_offset(int(self.player.position - self.timeline.width()
                                         * self.timeline.spp * 0.3))
        self.timeline.update()
        self._update_time()

    def _home(self):
        self._seek(self.player.loop[0] if self.player.loop else 0)
        self.timeline.set_offset(0 if not self.player.loop else self.timeline.offset)

    def _selection(self, sel):
        self.loop_btn.setEnabled(sel is not None)
        self.save_loop_btn.setEnabled(sel is not None)
        sr = self.player.samplerate
        if sel:
            a, b = sel
            self.sel_label.setText(f"Selected {fmt_time(a / sr)} to {fmt_time(b / sr)} "
                                   f"({fmt_time((b - a) / sr)})")
        else:
            self.sel_label.setText("Drag across the waveforms to select a part")
            self.loop_btn.setChecked(False)
        self._apply_loop()

    def _apply_loop(self, *_):
        on = self.loop_btn.isChecked() and self.timeline.selection is not None
        self.player.set_loop(self.timeline.selection if on else None)

    def _tick(self):
        if self.player.playing or self._was_playing:
            self.timeline.tick()
            self._update_time()
        if self._was_playing != self.player.playing:
            self._was_playing = self.player.playing
            self._update_play_icon()

    def _update_time(self):
        sr = self.player.samplerate
        if self.player.counting_in:
            self.time.setText("Count-in…")
            return
        self.time.setText(f"{fmt_time(self.player.position / sr)} / "
                          f"{fmt_time(self.player.length / sr)}")

    def _scrolled(self, v: int):
        self.timeline.follow = False
        self.timeline.set_offset(v)

    def _sync_scrollbar(self):
        tl = self.timeline
        self.scroll.blockSignals(True)
        self.scroll.setRange(0, tl.max_offset())
        self.scroll.setPageStep(int(tl.width() * tl.spp))
        self.scroll.setSingleStep(max(1, int(tl.spp * 20)))
        self.scroll.setValue(tl.offset)
        self.scroll.setVisible(tl.max_offset() > 0)
        self.scroll.blockSignals(False)

    # -- practice tools --------------------------------------------------------
    def _build_practice_bar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(14, 0, 14, 8)
        row.setSpacing(6)

        self.tempo_btn = QToolButton()
        self.tempo_btn.setText("Finding the beat…")
        self.tempo_btn.setToolTip("Detected tempo. Use the menu to fix half or double "
                                  "time, beats per bar, or where bar 1 starts.")
        self.tempo_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.tempo_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        menu = QMenu(self)
        menu.addAction("Double Tempo (×2)", lambda: self._edit_tempo(scale=2.0))
        menu.addAction("Halve Tempo (÷2)", lambda: self._edit_tempo(scale=0.5))
        menu.addSeparator()
        group = QActionGroup(self)
        self._bpb_actions = {}
        for n in (2, 3, 4, 6):
            act = QAction(f"{n} Beats per Bar", self, checkable=True)
            act.triggered.connect(lambda _=False, n=n: self._edit_tempo(beats_per_bar=n))
            group.addAction(act)
            menu.addAction(act)
            self._bpb_actions[n] = act
        menu.addSeparator()
        menu.addAction("Start Bars One Beat Later", lambda: self._edit_tempo(shift=1))
        menu.addAction("Start Bars One Beat Earlier", lambda: self._edit_tempo(shift=-1))
        menu.addSeparator()
        menu.addAction("Detect Again", self._redetect_tempo)
        self.tempo_btn.setMenu(menu)
        self.tempo_btn.setEnabled(False)

        self.snap_btn = QPushButton("Snap to Bars")
        self.snap_btn.setCheckable(True)
        self.snap_btn.setChecked(True)
        self.snap_btn.setToolTip("Selections start and end on bar lines "
                                 "(hold " + ("⌥" if sys.platform == "darwin" else "Alt")
                                 + " while dragging to select freely)")
        self.snap_btn.toggled.connect(lambda v: setattr(self.timeline, "snap_bars", v))
        self.countin_btn = QPushButton("Count-in")
        self.countin_btn.setCheckable(True)
        self.countin_btn.setToolTip("Play one bar of clicks before the music starts (C)")
        for b in (self.snap_btn, self.countin_btn):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setEnabled(False)

        self.key_down = QToolButton()
        self.key_down.setText("♭")
        self.key_down.setToolTip("Transpose down a semitone")
        self.key_up = QToolButton()
        self.key_up.setText("♯")
        self.key_up.setToolTip("Transpose up a semitone. For a song recorded in E♭ tuning, "
                               "go up one to play along in standard tuning.")
        self.key_label = QLabel(describe_key(0))
        self.key_label.setMinimumWidth(110)
        self.key_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.key_down.clicked.connect(lambda: self._set_key(self.semitones - 1))
        self.key_up.clicked.connect(lambda: self._set_key(self.semitones + 1))
        for b in (self.key_down, self.key_up):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            f = b.font()
            f.setPointSizeF(f.pointSizeF() * 1.3)
            b.setFont(f)
            b.setMinimumWidth(30)

        self.loops_box = QComboBox()
        self.loops_box.setMinimumWidth(170)
        self.loops_box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.loops_box.setToolTip("Your saved loops for this song")
        self.loops_box.activated.connect(self._loop_chosen)
        self.save_loop_btn = QPushButton("Save Loop…")
        self.save_loop_btn.setToolTip("Remember the selected part to practise later")
        self.save_loop_btn.setEnabled(False)
        self.save_loop_btn.clicked.connect(self._save_loop)
        self.loop_menu_btn = QToolButton()
        self.loop_menu_btn.setText("⋯")
        self.loop_menu_btn.setToolTip("Rename or delete the chosen loop")
        self.loop_menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        lm = QMenu(self)
        lm.addAction("Rename Loop…", self._rename_loop)
        lm.addAction("Delete Loop", self._delete_loop)
        self.loop_menu_btn.setMenu(lm)
        for b in (self.save_loop_btn, self.loop_menu_btn):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.transcribe_btn = QPushButton("Guitar to Tab…")
        self.transcribe_btn.setToolTip("Write out the guitar part as tab and MIDI")
        self.transcribe_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.transcribe_btn.clicked.connect(self._transcribe)

        row.addWidget(self.tempo_btn)
        row.addWidget(self.snap_btn)
        row.addWidget(self.countin_btn)
        row.addSpacing(14)
        row.addWidget(small(secondary(QLabel("Key")), 0.95))
        row.addWidget(self.key_down)
        row.addWidget(self.key_label)
        row.addWidget(self.key_up)
        row.addSpacing(14)
        row.addWidget(small(secondary(QLabel("Loops")), 0.95))
        row.addWidget(self.loops_box)
        row.addWidget(self.save_loop_btn)
        row.addWidget(self.loop_menu_btn)
        row.addStretch(1)
        row.addWidget(self.transcribe_btn)
        row.addWidget(self.export_btn)
        return row

    # vocals
    def _swappable_backing(self) -> Path | None:
        """The backing track, if it can be swapped for its version with or without
        the vocals."""
        for t in self.tracks:
            if t.path and (is_backing_track(t.path) or (
                    t.path.stem.endswith(f" - {BACKING_LABEL}{NO_VOCALS}")
                    and sibling(t.path, BACKING_LABEL))):
                return t.path
        return None

    def set_vocals_busy(self, busy: bool):
        backing = self._swappable_backing()
        self.vocals_btn.setVisible(backing is not None)
        self.vocals_btn.setEnabled(not busy)
        if busy:
            self.vocals_btn.setText("Removing Vocals…")
            self.vocals_btn.setToolTip("You can keep playing. The backing track without "
                                       "vocals opens here when it is ready.")
        elif backing and is_backing_track(backing):
            self.vocals_btn.setText("Remove Vocals")
            self.vocals_btn.setToolTip(
                "Play along with a backing track that has no vocals either. The first "
                "time, it takes about as long as splitting the song.")
        else:
            self.vocals_btn.setText("Bring Back Vocals")
            self.vocals_btn.setToolTip("Go back to the backing track with the vocals in")

    # tempo
    def _tempo_ready(self, tempo: Tempo):
        if tempo is None or len(tempo.beats) < 2:
            self.tempo_btn.setText("No steady beat found")
            self.tempo_btn.setEnabled(True)
            return
        self.timeline.tempo = tempo
        self.tempo_btn.setText(f"♩ {tempo.bpm:.0f} BPM · {tempo.beats_per_bar}/4")
        self.tempo_btn.setEnabled(True)
        if tempo.beats_per_bar in self._bpb_actions:
            self._bpb_actions[tempo.beats_per_bar].setChecked(True)
        self.snap_btn.setEnabled(True)
        self.countin_btn.setEnabled(True)
        self.timeline.invalidate()

    def _edit_tempo(self, scale: float | None = None, beats_per_bar: int | None = None,
                    shift: int = 0):
        tp = self.timeline.tempo
        if tp is None:
            return
        if scale:
            tp = tp.scaled(scale)
        if beats_per_bar:
            tp = Tempo(tp.bpm, tp.beats, beats_per_bar, tp.bar_offset % beats_per_bar,
                       tp.confidence)
        if shift:
            tp = Tempo(tp.bpm, tp.beats, tp.beats_per_bar,
                       (tp.bar_offset + shift) % tp.beats_per_bar, tp.confidence)
        self.song.set("tempo", tp.to_dict())
        self._tempo_ready(tp)

    def _redetect_tempo(self):
        self.song.set("tempo", None)
        self.tempo_btn.setText("Finding the beat…")
        self._detect_tempo()

    def _detect_tempo(self):
        tracks, rate, bridge = list(self.tracks), self.player.samplerate, self._bridge

        def work():
            try:
                tempo = analyse(mixdown(tracks), rate)
            except Exception as exc:  # noqa: BLE001 - silence, or a few samples of sound
                print(f"tempo: {exc}", file=sys.stderr)
                tempo = None
            bridge.tempo_ready.emit(tempo)
        threading.Thread(target=work, daemon=True).start()

    def _count_in_audio(self):
        tp = self.timeline.tempo
        if not self.countin_btn.isChecked() or tp is None:
            return None
        sr = self.player.samplerate
        period = tp.beat_period()
        n = tp.beats_per_bar
        times = np.arange(n) * period
        return click_track(times, np.arange(n) == 0, int(round(n * period * sr)), sr)

    # key
    def _set_key(self, semitones: int):
        semitones = int(np.clip(semitones, -12, 12))
        self.semitones = semitones
        self.key_label.setText("Transposing…" if semitones else describe_key(0))
        self.key_down.setEnabled(semitones > -12)
        self.key_up.setEnabled(semitones < 12)
        self.song.set("transpose", semitones)
        sr = self.player.samplerate
        originals, bridge = self.originals, self._bridge

        def work():
            try:
                out = [transpose(d, sr, semitones) for d in originals]
            except Exception as exc:  # noqa: BLE001
                print(f"transpose: {exc}", file=sys.stderr)
                out = None
            bridge.transposed.emit(semitones, out)
        threading.Thread(target=work, daemon=True).start()

    def _transposed(self, semitones: int, datas):
        if semitones != self.semitones:
            return  # the user has already moved on to another key
        if datas is None:
            self.key_label.setText("Couldn't change key")
            return
        self.player.replace_audio(datas)
        self.key_label.setText(describe_key(semitones).split(" (")[0])
        self.key_label.setToolTip(describe_key(semitones))

    # loops
    def _refresh_loops(self, select: dict | None = None):
        self.loops_box.blockSignals(True)
        self.loops_box.clear()
        if not self.song.loops:
            self.loops_box.addItem("No saved loops")
            self.loops_box.setEnabled(False)
        else:
            self.loops_box.setEnabled(True)
            self.loops_box.addItem("Choose a loop…", None)
            for lp in self.song.loops:
                self.loops_box.addItem(lp["name"], lp)
                self.loops_box.setItemData(self.loops_box.count() - 1,
                                           f"{fmt_time(lp['start'])} to {fmt_time(lp['end'])}",
                                           Qt.ItemDataRole.ToolTipRole)
            if select is not None:
                self.loops_box.setCurrentIndex(self.song.loops.index(select) + 1)
        self.loops_box.blockSignals(False)
        self.loop_menu_btn.setEnabled(self._current_loop() is not None)
        self.timeline.loops = self.song.loops
        self.timeline.invalidate()

    def _current_loop(self):
        return self.loops_box.currentData() if self.loops_box.isEnabled() else None

    def _loop_chosen(self, _index: int):
        loop = self._current_loop()
        self.loop_menu_btn.setEnabled(loop is not None)
        if loop:
            self._use_loop(loop)

    def _use_loop(self, loop: dict):
        sr = self.player.samplerate
        sel = (int(loop["start"] * sr), int(loop["end"] * sr))
        self.timeline.selection = sel
        self._selection(sel)
        self.loop_btn.setChecked(True)
        self._seek(sel[0])
        tl = self.timeline
        if not tl.offset <= sel[0] <= tl.offset + tl.width() * tl.spp:
            tl.set_offset(int(sel[0] - tl.width() * tl.spp * 0.1))
        if loop in self.song.loops:
            self.loops_box.setCurrentIndex(self.song.loops.index(loop) + 1)
            self.loop_menu_btn.setEnabled(True)

    def _default_loop_name(self, a: float, b: float) -> str:
        tp = self.timeline.tempo
        if tp is not None and len(tp.beats) > 1:
            first = int(round(tp.bar_number(a)))
            last = int(round(tp.bar_number(b))) - 1
            if last > first:
                return f"Bars {first} to {last}"
            return f"Bar {first}"
        return f"Loop {len(self.song.loops) + 1}"

    def _save_loop(self):
        sel = self.timeline.selection
        if not sel:
            return
        sr = self.player.samplerate
        a, b = sel[0] / sr, sel[1] / sr
        name, ok = QInputDialog.getText(self, "Save Loop", "Name this loop:",
                                        text=self._default_loop_name(a, b))
        if ok:
            loop = self.song.add_loop(name.strip() or self._default_loop_name(a, b), a, b)
            self._refresh_loops(select=loop)

    def _rename_loop(self):
        loop = self._current_loop()
        if not loop:
            return
        name, ok = QInputDialog.getText(self, "Rename Loop", "New name:", text=loop["name"])
        if ok and name.strip():
            self.song.rename_loop(loop, name.strip())
            self._refresh_loops(select=loop)

    def _delete_loop(self):
        loop = self._current_loop()
        if loop:
            self.song.remove_loop(loop)
            self._refresh_loops()

    # transcription
    def _transcribe(self):
        from .transcription import TranscriptionWindow
        idx = next((i for i, t in enumerate(self.tracks) if "guitar" in t.name.lower()), 0)
        folder = self.tracks[0].path.parent if self.tracks[0].path else None
        win = TranscriptionWindow(self.originals[idx], self.player.samplerate, self.title,
                                  self.timeline.tempo, folder, self)
        win.show()

    # -- export ---------------------------------------------------------------
    def export_mix(self):
        first = self.tracks[0].path
        folder = first.parent if first else Path.home()
        sel = self.timeline.selection
        suffix = " (selection)" if sel else ""
        kinds = {"WAV (*.wav)": ".wav", "FLAC (*.flac)": ".flac", "MP3 (*.mp3)": ".mp3"}
        title = audio_io.safe_filename(self.title)
        name, kind = QFileDialog.getSaveFileName(
            self, "Export Mix", str(folder / f"{title} - My Mix{suffix}.wav"), ";;".join(kinds))
        if not name:
            return
        path, ext = export_path(Path(name), kinds.get(kind, ".wav"))
        if path != Path(name) and path.exists() and QMessageBox.question(
                self, "Replace the file?", f"{path.name} already exists. Replace it?"
        ) != QMessageBox.StandardButton.Yes:
            return
        if any(t.path and t.path.exists() and path.exists() and t.path.samefile(path)
               for t in self.tracks):
            QMessageBox.warning(self, "Choose another name",
                                "That file is one of the tracks in this player.")
            return
        a, b = sel if sel else (0, self.player.length)
        self.export_btn.setEnabled(False)
        self.export_btn.setText("Exporting…")
        # What is mixed is decided now; turning a knob while it saves changes nothing.
        player = Player([copy.copy(t) for t in self.tracks], self.player.samplerate)
        bridge = self._bridge

        def work():
            try:
                audio_io.write(path, player.render(a, b), player.samplerate,
                               {".flac": "flac", ".mp3": "mp3"}.get(ext, "wav24"))
                bridge.exported.emit(path.name, "")
            except Exception as exc:  # noqa: BLE001
                bridge.exported.emit(path.name, str(exc) or type(exc).__name__)
        # Not a daemon: closing the window mustn't cut the file short.
        threading.Thread(target=work).start()

    def _exported(self, name: str, error: str):
        self.export_btn.setEnabled(True)
        self.export_btn.setText("Export Mix…")
        if error:
            QMessageBox.warning(self, "Export failed", error)
        else:
            self.sel_label.setText(f"Saved {name}")

    def closeEvent(self, e):
        self.timer.stop()
        self.player.close()
        super().closeEvent(e)


def export_path(path: Path, chosen: str) -> tuple[Path, str]:
    """Where to save, and as what: a known ending in the name decides, otherwise the
    kind picked in the dialog."""
    ext = path.suffix.lower()
    if ext in (".wav", ".flac", ".mp3"):
        return path, ext
    return path.with_name(path.name + chosen), chosen


def open_player(guitar: Path, backing: Path, title: str, parent=None) -> PlayerWindow:
    label_g = guitar.stem.rsplit(" - ", 1)[-1]
    label_b = backing.stem.rsplit(" - ", 1)[-1]
    win = PlayerWindow([(label_g, guitar), (label_b, backing)], title, parent)
    win.show()
    return win
