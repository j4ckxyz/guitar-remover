"""Custom widgets. Everything paints with the system palette so light/dark mode
and the user's accent colour are picked up automatically."""
from __future__ import annotations

import html
import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPalette, QPen
from PySide6.QtWidgets import (QAbstractButton, QComboBox, QFrame, QHBoxLayout, QLabel,
                               QProgressBar, QPushButton, QSizePolicy, QSlider, QToolButton,
                               QVBoxLayout, QWidget)

from ..audio_io import AUDIO_EXTENSIONS
from ..separator import BACKING_LABEL, PART_LABELS, PARTS, backing_label, ordered
from .icon import pick_path


def theme_icon(name: str) -> QIcon:
    """Native icons: SF Symbols on macOS, Segoe Fluent on Windows (Qt >= 6.7)."""
    enum = getattr(QIcon.ThemeIcon, name, None)
    icon = QIcon.fromTheme(enum) if enum is not None else QIcon()
    return icon


def reveal_in_file_manager(path: Path) -> None:
    path = Path(path)
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    elif sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(path)])
    else:
        # Most Linux file managers (Files, Dolphin, Nemo, Thunar…) implement this
        # freedesktop interface, which opens the folder with the file selected.
        try:
            from PySide6.QtDBus import QDBusConnection, QDBusMessage
            msg = QDBusMessage.createMethodCall(
                "org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                "org.freedesktop.FileManager1", "ShowItems")
            msg.setArguments([[QUrl.fromLocalFile(str(path)).toString()], ""])
            reply = QDBusConnection.sessionBus().call(msg)
            if reply.type() != QDBusMessage.MessageType.ErrorMessage:
                return
        except Exception:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))


def open_file(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


FILE_MANAGER = {"darwin": "Finder", "win32": "Explorer"}.get(sys.platform, "Files")


def mix(a: QColor, b: QColor, t: float) -> QColor:
    return QColor.fromRgbF(a.redF() * (1 - t) + b.redF() * t,
                           a.greenF() * (1 - t) + b.greenF() * t,
                           a.blueF() * (1 - t) + b.blueF() * t)


MAX_DROP = 2000  # songs from one drop: more than that is a mistake, not a playlist


def may_have_audio(urls) -> bool:
    """Quick check while dragging: never looks inside folders, which can be huge."""
    return any(u.isLocalFile() and (Path(u.toLocalFile()).suffix.lower() in AUDIO_EXTENSIONS
                                    or os.path.isdir(u.toLocalFile())) for u in urls)


def _own_output(folder: str, name: str, names: set[str]) -> bool:
    """A separate part we saved earlier, next to its backing track. Splitting those
    again when a whole folder is added would only make copies of copies."""
    if Path(folder).name == "Stems":
        return True
    stem = Path(name).stem
    song, _, label = stem.rpartition(" - ")
    return (label in PART_LABELS.values() or label.startswith(f"{BACKING_LABEL} (")) and any(
        n.startswith(f"{song} - {BACKING_LABEL}") for n in names if n != name)


def audio_files(urls) -> list[Path]:
    """Expand dropped files/folders to supported audio files."""
    out: list[Path] = []
    for u in urls:
        if not u.isLocalFile():
            continue
        p = Path(u.toLocalFile())
        if p.is_dir():
            for folder, dirs, files in os.walk(p):  # skips what it can't read
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                names = set(files)
                out += [Path(folder, f) for f in sorted(files)
                        if Path(f).suffix.lower() in AUDIO_EXTENSIONS
                        and not f.startswith(".") and not _own_output(folder, f, names)]
                if len(out) >= MAX_DROP:
                    return out[:MAX_DROP]
        elif p.suffix.lower() in AUDIO_EXTENSIONS:
            out.append(p)
    return out


class DropZone(QWidget):
    """Big friendly target: drop songs here or click to browse."""

    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._kbd_focus = False
        self.setAccessibleName("Add songs")
        self.setToolTip("Drop audio files or folders here, or click to choose")
        self._hover = False
        self._active = False  # something is being dragged over the window
        self.compact = False

    def set_drag_active(self, on: bool):
        self._active = on
        self.update()

    def set_compact(self, on: bool):
        self.compact = on
        self.setMinimumHeight(88 if on else 150)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed if on else QSizePolicy.Policy.Expanding)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return QSize(460, 88 if self.compact else 190)

    def enterEvent(self, e):
        self._hover = True
        self.update()

    def leaveEvent(self, e):
        self._hover = False
        self.update()

    def focusInEvent(self, e):
        self._kbd_focus = e.reason() in (Qt.FocusReason.TabFocusReason,
                                         Qt.FocusReason.BacktabFocusReason)
        self.update()
        super().focusInEvent(e)

    def focusOutEvent(self, e):
        self._kbd_focus = False
        self.update()
        super().focusOutEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(e)

    def paintEvent(self, _):
        pal = self.palette()
        accent = pal.color(QPalette.ColorRole.Accent)
        base = pal.color(QPalette.ColorRole.Window)
        text = pal.color(QPalette.ColorRole.WindowText)
        dark = base.lightness() < 128

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        hot = self._active or self._hover or self._kbd_focus
        fill = mix(base, accent, 0.14 if self._active else (0.07 if hot else 0.0))
        fill = mix(fill, text, 0.035 if not self._active else 0.0)
        border = accent if hot else mix(base, text, 0.30 if dark else 0.25)
        pen = QPen(border, 2.0 if self._active else 1.5)
        pen.setStyle(Qt.PenStyle.DashLine)
        pen.setDashPattern([5, 4])
        p.setPen(pen)
        p.setBrush(fill)
        p.drawRoundedRect(r, 14, 14)

        # Pick glyph
        glyph = accent if hot else mix(base, text, 0.45)
        cy = r.center().y() - (0 if self.compact else 22)
        if self.compact:
            gx = r.left() + 44
        else:
            gx = r.center().x()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glyph)
        p.drawPath(pick_path(gx, cy, 30 if self.compact else 40))
        cut = QPen(base, 2.4)
        cut.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(cut)
        for i, h in enumerate((5, 10, 7)):
            x = gx - 7 + i * 7
            p.drawLine(QPointF(x, cy - h / 2 - 2), QPointF(x, cy + h / 2 - 2))

        title = "Drop songs here" if not self._active else "Release to add"
        sub = "or click to choose files · MP3, WAV, FLAC, M4A and more"
        f = QFont(self.font())
        f.setPointSizeF(f.pointSizeF() * (1.25 if not self.compact else 1.1))
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.setPen(text)
        if self.compact:
            tr = QRectF(r.left() + 84, r.top(), r.width() - 100, r.height() / 2 + 2)
            p.drawText(tr, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom, title)
        else:
            tr = QRectF(r.left(), cy + 30, r.width(), 28)
            p.drawText(tr, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, title)
        f2 = QFont(self.font())
        f2.setPointSizeF(f2.pointSizeF() * 0.95)
        p.setFont(f2)
        p.setPen(mix(base, text, 0.62))
        if self.compact:
            sr = QRectF(r.left() + 84, r.center().y() + 4, r.width() - 100, 22)
            p.drawText(sr, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, sub)
        else:
            sr = QRectF(r.left() + 12, cy + 58, r.width() - 24, 22)
            p.drawText(sr, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, sub)


# One colour per part, the same on the main window and in the player.
PART_COLOURS = {"guitar": "#f5793a", "vocals": "#b35cf0", "drums": "#e84a6f",
                "bass": "#2bb673", "piano": "#d9a400", "other": "#4fa3b8"}


def heading(text: str) -> QLabel:
    label = QLabel(text)
    f = label.font()
    f.setWeight(QFont.Weight.DemiBold)
    label.setFont(f)
    return label


class PartChip(QAbstractButton):
    """A part to switch on or off, with its colour and a tick (never colour alone)."""

    def __init__(self, part: str, parent=None):
        super().__init__(parent)
        self.part = part
        self.setText(PART_LABELS[part])
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()) + 36, fm.height() + 12)

    minimumSizeHint = sizeHint

    def paintEvent(self, _):
        pal = self.palette()
        base = pal.color(QPalette.ColorRole.Window)
        text = pal.color(QPalette.ColorRole.WindowText)
        colour = QColor(PART_COLOURS[self.part])
        if not self.isEnabled():
            colour, text = mix(colour, base, 0.6), mix(base, text, 0.4)
        on = self.isChecked()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        fill = mix(base, colour, 0.20) if on else mix(base, text, 0.03)
        if self.underMouse() and self.isEnabled():
            fill = mix(fill, text, 0.06)
        p.setPen(QPen(colour if on else mix(base, text, 0.22), 1.2))
        p.setBrush(fill)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        if self.hasFocus():
            p.setPen(QPen(pal.color(QPalette.ColorRole.Accent), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        tw = self.fontMetrics().horizontalAdvance(self.text())
        x, cy = (self.width() - tw - 16) / 2, self.height() / 2
        if on:
            tick = QPen(text, 1.8)
            tick.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(tick)
            p.drawPolyline([QPointF(x, cy), QPointF(x + 3.5, cy + 3.5), QPointF(x + 9.5, cy - 4)])
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(mix(base, colour, 0.75))
            p.drawEllipse(QPointF(x + 5, cy), 3.5, 3.5)
        p.setPen(text)
        p.drawText(QRectF(x + 16, 0, tw + 4, self.height()), Qt.AlignmentFlag.AlignVCenter,
                   self.text())


class ChipRow(QWidget):
    changed = Signal()

    def __init__(self, tip: str, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(5)
        self.chips = {p: PartChip(p) for p in PARTS}
        for part, chip in self.chips.items():
            chip.setAccessibleName(f"{tip}: {PART_LABELS[part]}")
            chip.clicked.connect(self.changed)
            lay.addWidget(chip)

    def value(self) -> tuple[str, ...]:
        return tuple(p for p, c in self.chips.items() if c.isChecked() and not c.isHidden())

    def set_value(self, parts):
        for p, c in self.chips.items():
            c.setChecked(p in parts)


G, V, D, B = ("guitar",), ("vocals",), ("drums",), ("bass",)
PRESETS = [  # label, parts saved on their own, parts left out of the backing track
    ("Guitar and backing track", G, G),
    ("Guitar and backing track, no vocals", G, G + V),
    ("Bass and backing track", B, B),
    ("Drums and backing track", D, D),
    ("Vocals and instrumental", V, V),
    ("All six parts", PARTS, ()),
    ("All six parts and backing track", PARTS, G),
]


def describe_outputs(saved, left_out) -> str:
    """The files a song turns into, in words."""
    names = [PART_LABELS[p] for p in ordered(saved)]
    if len(names) == len(PARTS):
        names = ["All six parts"]
    if left_out:
        names.append(backing_label(left_out))
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


class PartPicker(QFrame):
    """Which files each song turns into: a preset for the usual choices, and a switch
    for every part underneath, always showing exactly what will be saved."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.preset = QComboBox()
        self.preset.setAccessibleName("What to make from each song")
        for label, saved, out in PRESETS:
            self.preset.addItem(label, (saved, out))
        self.preset.activated.connect(self._preset_chosen)
        self.saved = ChipRow("Save on its own")
        self.left_out = ChipRow("Leave out of the backing track")
        self.summary = small(secondary(QLabel()), 0.92)
        self.summary.setWordWrap(True)
        for row in (self.saved, self.left_out):
            row.changed.connect(self._chips_changed)

        top = QHBoxLayout()
        top.addWidget(heading("What to make"))
        top.addStretch(1)
        top.addWidget(self.preset)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 11)
        lay.setSpacing(5)
        lay.addLayout(top)
        for text, row in (("Save on their own", self.saved),
                          ("Leave out of the backing track", self.left_out)):
            label = small(secondary(QLabel(text)), 0.92)
            lay.addSpacing(2)
            lay.addWidget(label)
            lay.addWidget(row)
        lay.addSpacing(2)
        lay.addWidget(self.summary)
        self._last = (G, G)

    def paintEvent(self, e):
        paint_card(self)

    def value(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return self.saved.value(), self.left_out.value()

    def set_value(self, saved, left_out):
        self.saved.set_value(saved)
        self.left_out.set_value(left_out)
        self._last = self.value()
        self._refresh()

    def set_four_part_model(self, on: bool):
        """Four-part models hold the guitar together with keys and everything else."""
        for row in (self.saved, self.left_out):
            row.chips["piano"].setVisible(not on)
            row.chips["other"].setVisible(not on)
            chip = row.chips["guitar"]
            chip.setText("Guitar + other" if on else PART_LABELS["guitar"])
            chip.setToolTip("The chosen model can't tell the guitar from keys and synths"
                            if on else "")
            chip.updateGeometry()

    def _preset_chosen(self, i: int):
        data = self.preset.itemData(i)
        if data:
            self.set_value(*data)
            self.changed.emit()

    def _chips_changed(self):
        if self.value() == ((), ()):  # there has to be something to make
            self.set_value(*self._last)
            return
        self._last = self.value()
        self._refresh()
        self.changed.emit()

    def _refresh(self):
        saved, out = self.value()
        i = next((i for i, (_, a, b) in enumerate(PRESETS)
                  if set(a) == set(saved) and set(b) == set(out)), -1)
        custom = self.preset.findText("Custom")
        if i < 0:
            if custom < 0:
                self.preset.addItem("Custom", None)
                custom = self.preset.count() - 1
            i = custom
        elif custom >= 0:
            self.preset.removeItem(custom)
        self.preset.setCurrentIndex(i)
        n = len(saved) + bool(out)
        self.summary.setText(f"Each song becomes {n} file{'s' if n != 1 else ''}: "
                             f"{describe_outputs(saved, out)}.")


class ElidedLabel(QLabel):
    """Shows long paths as "/Users/me/…/Backing Tracks" instead of cutting them off."""

    def __init__(self, text: str = "", parent=None,
                 mode: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle):
        super().__init__(parent)
        self._full, self._mode = text, mode
        self.setTextFormat(Qt.TextFormat.PlainText)  # file names can look like HTML
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text: str):
        self._full = text
        self._elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def _elide(self):
        fm = self.fontMetrics()
        super().setText(fm.elidedText(self._full, self._mode, self.width()))


class StepSlider(QWidget):
    """A slider with words at both ends and a live caption underneath, so
    people choose "Faster ↔ Better" instead of typing numbers."""

    valueChanged = Signal(int)

    def __init__(self, left: str, right: str, steps: int, parent=None):
        super().__init__(parent)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, steps - 1)
        self.slider.setPageStep(1)
        self.slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.slider.setTickInterval(1)
        self.slider.valueChanged.connect(self.valueChanged)
        lo, hi = QLabel(left), QLabel(right)
        for lab in (lo, hi):
            lab.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(lo)
        row.addWidget(self.slider, 1)
        row.addWidget(hi)
        self.caption = QLabel()
        self.caption.setWordWrap(True)
        self.caption.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        # Room for two lines, so a busy queue can't squash the caption.
        self.caption.setMinimumHeight(self.caption.fontMetrics().lineSpacing() * 2 + 4)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        lay.addLayout(row)
        lay.addWidget(self.caption)

    def value(self) -> int:
        return self.slider.value()

    def setValue(self, v: int):
        self.slider.setValue(v)

    def setCaption(self, html: str):
        self.caption.setText(html)


def secondary(label: QLabel) -> QLabel:
    label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
    return label


def small(label: QLabel, scale: float = 0.92) -> QLabel:
    f = label.font()
    f.setPointSizeF(f.pointSizeF() * scale)
    label.setFont(f)
    return label


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds} s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m} min {s:02d} s" if m < 10 and s else f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min"


def paint_card(w: QWidget) -> None:
    pal = w.palette()
    base = pal.color(QPalette.ColorRole.Window)
    text = pal.color(QPalette.ColorRole.WindowText)
    p = QPainter(w)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(mix(base, text, 0.12), 1))
    p.setBrush(mix(base, text, 0.04 if base.lightness() > 128 else 0.06))
    p.drawRoundedRect(QRectF(w.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)


class JobRow(QFrame):
    """One song in the queue: name, progress, and actions when done."""

    cancel_requested = Signal(int)
    open_player_requested = Signal(int)
    export_again_requested = Signal(int)
    retry_requested = Signal(int)
    remove_requested = Signal(int)

    def __init__(self, job_id: int, src: Path, vocals_only: bool = False, parent=None,
                 makes: str = ""):
        super().__init__(parent)
        self.makes = makes  # the files being made, in words
        self.details = ""
        self.job_id = job_id
        self.src = src
        self.vocals_only = vocals_only  # an already split track having its vocals taken out
        self.result = None
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAutoFillBackground(False)

        self.title = ElidedLabel(src.stem, mode=Qt.TextElideMode.ElideRight)
        f = self.title.font()
        f.setWeight(QFont.Weight.DemiBold)
        self.title.setFont(f)
        self.title.setMinimumWidth(80)
        self.title.setToolTip(html.escape(str(src)))
        self.status = small(secondary(QLabel("Waiting…")))
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setMaximumHeight(8)
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.bar.setAccessibleName(f"Progress of {src.stem}")

        self.close_btn = QToolButton()
        self.close_btn.setAutoRaise(True)
        ic = theme_icon("WindowClose")
        if ic.isNull():
            ic = theme_icon("EditDelete")
        if ic.isNull():
            self.close_btn.setText("✕")
        else:
            self.close_btn.setIcon(ic)
        self._name_close("Cancel")
        self.close_btn.clicked.connect(self._close_clicked)

        self.actions = QWidget()
        al = QHBoxLayout(self.actions)
        al.setContentsMargins(0, 2, 0, 0)
        al.setSpacing(6)
        self.open_player = QPushButton("Open Player")
        self.open_player.setToolTip("See the waveforms, play them together, and change "
                                    "the volume of each track")
        self.open_player.setDefault(True)
        self.open_player.clicked.connect(lambda: self.open_player_requested.emit(self.job_id))
        self.reveal = QPushButton(f"Show in {FILE_MANAGER}")
        self.again = QPushButton("Save Again")
        self.again.setToolTip("Save this song again with your current settings (format, "
                              "vocals…). Takes seconds, because the separation is remembered.")
        self.again.clicked.connect(lambda: self.export_again_requested.emit(self.job_id))
        self.retry = QPushButton("Try Again")
        play = theme_icon("MediaPlaybackStart")
        if not play.isNull():
            self.open_player.setIcon(play)
        folder = theme_icon("FolderOpen")
        if not folder.isNull():
            self.reveal.setIcon(folder)
        self.reveal.clicked.connect(
            lambda: self.result and reveal_in_file_manager(self.result.files[0]))
        self.why = QPushButton("Details…")
        self.why.clicked.connect(self._show_details)
        self.retry.clicked.connect(lambda: self.retry_requested.emit(self.job_id))
        for b in (self.open_player, self.reveal, self.again, self.retry, self.why):
            al.addWidget(b)
        al.addStretch(1)
        self.actions.hide()
        self.retry.hide()
        self.why.hide()

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.title, 1)
        top.addWidget(self.close_btn)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 6, 10)
        lay.setSpacing(4)
        lay.addLayout(top)
        lay.addWidget(self.bar)
        lay.addWidget(self.status)
        lay.addWidget(self.actions)
        self.state = "waiting"

    def paintEvent(self, e):
        paint_card(self)

    def _name_close(self, text: str):
        self.close_btn.setToolTip(text)
        self.close_btn.setAccessibleName(f"{text}: {self.src.stem}")

    def _show_details(self):
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(QMessageBox.Icon.Warning, "What went wrong",
                          self.status.text().removeprefix("⚠︎ "),
                          QMessageBox.StandardButton.Close, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setInformativeText(str(self.src))
        box.setDetailedText(self.details)
        box.exec()

    def _close_clicked(self):
        if self.state in ("waiting", "running"):
            self.cancel_requested.emit(self.job_id)
        else:
            self.remove_requested.emit(self.job_id)

    def set_waiting(self, text="Waiting…"):
        self.state = "waiting"
        self.status.setText(text + (f" · {self.makes}" if self.makes else ""))
        self.bar.show()
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.actions.hide()
        self._name_close("Cancel")

    def set_running(self, stage: str, frac: float, eta: float | None = None):
        self.state = "running"
        if frac < 0:
            self.bar.setRange(0, 0)  # busy indicator
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(frac * 1000))
        text = stage
        if stage == "Separating" and frac >= 0:
            text = f"Separating · {frac * 100:.0f}%"
            if eta is not None:
                text += f" · about {fmt_duration(eta)} left"
        self.status.setText(text)

    def set_done(self, result, notes: str = ""):
        self.state = "done"
        self.result = result
        self.bar.hide()
        speed = result.audio_seconds / max(result.seconds, 0.01)
        done = "Vocals removed" if self.vocals_only else "Done"
        if getattr(result, "cached", False):
            txt = f"{done} in {fmt_duration(result.seconds)} · used the remembered separation"
        else:
            # "0.4× faster" would be nonsense on a slow computer.
            txt = f"{done} in {fmt_duration(result.seconds)} · {speed:.1f}× real time"
        n = len(result.files)
        if not self.vocals_only:
            txt += f" · {n} file{'s' if n != 1 else ''}"
        if notes:
            txt += f"\n{notes}"
        self.status.setText(txt)
        self.status.setToolTip(html.escape("\n".join(str(p) for p in result.files)))
        self.actions.show()
        self.open_player.show()
        self.again.show()
        self.reveal.show()
        self.retry.hide()
        self._name_close("Remove from list")

    def set_failed(self, message: str, details: str = ""):
        self.state = "failed"
        self.bar.hide()
        self.status.setText(f"⚠︎ {message}")
        self.details = details
        self.actions.show()
        self.open_player.hide()
        self.again.hide()
        self.reveal.hide()
        self.retry.show()
        self.why.setVisible(bool(details))
        self._name_close("Remove from list")

    def set_cancelled(self):
        self.state = "cancelled"
        self.bar.hide()
        self.status.setText("Cancelled")
        self.actions.show()
        self.open_player.hide()
        self.again.hide()
        self.reveal.hide()
        self.retry.show()
        self._name_close("Remove from list")
