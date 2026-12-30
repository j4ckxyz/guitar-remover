"""Settings → Agents: switch agent access on, and decide who can use it."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox, QGroupBox,
                               QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QVBoxLayout,
                               QWidget)

from ..api.cli import tailscale_help
from ..api.config import base_dir, private_dir
from ..api.tokens import TokenStore
from .widgets import secondary, small


def _hint(text: str) -> QLabel:
    lab = small(secondary(QLabel(text)), 0.9)
    lab.setWordWrap(True)
    return lab


class TokenDialog(QDialog):
    """Shows a new token, once."""

    def __init__(self, name: str, token: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New Token")
        self.setMinimumWidth(520)
        title = QLabel(f"Token for {name}")
        title.setTextFormat(Qt.TextFormat.PlainText)
        self.field = QLineEdit(token)
        self.field.setReadOnly(True)
        self.field.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.field.setCursorPosition(0)
        copy = QPushButton("Copy")
        copy.clicked.connect(lambda: (QApplication.clipboard().setText(token),
                                      copy.setText("Copied")))
        row = QHBoxLayout()
        row.addWidget(self.field, 1)
        row.addWidget(copy)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(title)
        lay.addLayout(row)
        lay.addWidget(_hint("Copy it now and give it to the agent: it can't be shown again. "
                            "Anyone who has it can use this computer to separate songs, so "
                            "keep it like a password."))
        lay.addWidget(buttons)


class AgentsTab(QWidget):
    def __init__(self, settings, window, parent=None):
        super().__init__(parent)
        self.s, self.win = settings, window
        self.on = QCheckBox("Let my agents send songs to this computer")
        self.on.toggled.connect(self._toggled)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setMinimumWidth(110)
        self.port.editingFinished.connect(self._port_changed)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("Port:"))
        port_row.addWidget(self.port)
        port_row.addStretch(1)

        who = QGroupBox("Agents that can sign in")
        self.list = QListWidget()
        self.list.setAccessibleName("Agents that can sign in")
        self.list.setMinimumHeight(110)
        self.list.currentItemChanged.connect(self._selected)
        self.add = QPushButton("Add…")
        self.add.clicked.connect(self._add)
        self.rotate = QPushButton("New Token…")
        self.rotate.setToolTip("Replace this agent's token. The old one stops working at once.")
        self.rotate.clicked.connect(self._rotate)
        self.remove = QPushButton("Remove…")
        self.remove.clicked.connect(self._remove)
        buttons = QHBoxLayout()
        for b in (self.add, self.rotate, self.remove):
            buttons.addWidget(b)
        buttons.addStretch(1)
        wl = QVBoxLayout(who)
        wl.addWidget(self.list)
        wl.addLayout(buttons)

        share = QGroupBox("From your other devices")
        sl = QVBoxLayout(share)
        sl.addWidget(_hint("Agent access only listens on this computer. Tailscale can pass it on "
                           "to your own devices, privately and encrypted. This app never changes "
                           "your network: you run the command yourself."))
        self.how = QPushButton("Show How…")
        self.how.clicked.connect(self._show_how)
        row = QHBoxLayout()
        row.addWidget(self.how)
        row.addStretch(1)
        sl.addLayout(row)

        lay = QVBoxLayout(self)
        lay.addWidget(self.on)
        lay.addWidget(_hint("Programs you trust can send a song and collect its parts. Songs take "
                            "turns with yours, and yours go first. Agents can't see your files, "
                            "and results are deleted after a day."))
        lay.addLayout(port_row)
        lay.addWidget(self.status)
        lay.addSpacing(6)
        lay.addWidget(who, 1)
        lay.addWidget(share)
        self.refresh()

    def _store(self) -> TokenStore:
        return TokenStore(private_dir(base_dir()))

    def refresh(self):
        for w, set_ in ((self.on, lambda: self.on.setChecked(self.s.get("api_enabled"))),
                        (self.port, lambda: self.port.setValue(self.s.get("api_port")))):
            w.blockSignals(True)
            set_()
            w.blockSignals(False)
        self._show_status(None)
        self.list.clear()
        try:
            clients = self._store().clients()
        except OSError as exc:
            self.status.setText(str(exc))
            clients = []
        for c in clients:
            text = c.name + ("  (expired)" if c.expired else
                             time.strftime("  (until %d %b %Y)", time.localtime(c.expires))
                             if c.expires else "")
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, c.id)
            item.setToolTip("Can " + "; ".join(c.scopes))
            self.list.addItem(item)
        self._selected()

    def _show_status(self, error: str | None):
        error = error or getattr(self.win, "_agent_error", None)
        self.status.setText(error or (f"On, at {self.win.api.address}" if self.win.api.address
                                      else "Off."))

    def _selected(self, *_):
        chosen = self.list.currentItem() is not None
        self.rotate.setEnabled(chosen)
        self.remove.setEnabled(chosen)

    def _toggled(self, on: bool):
        self.s.set("api_enabled", on)
        self._show_status(self.win.apply_api_setting())

    def _port_changed(self):
        if self.port.value() == self.s.get("api_port"):
            return
        self.s.set("api_port", self.port.value())
        if self.win.api.server:
            self.win.api.stop()
            self._show_status(self.win.apply_api_setting())

    def _add(self):
        name, ok = QInputDialog.getText(self, "Add an Agent", "What should it be called?")
        if not ok:
            return
        try:
            client, token = self._store().create(name)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Couldn't add the agent", str(exc))
            return
        self.refresh()
        TokenDialog(client.name, token, self).exec()

    def _current(self) -> tuple[str, str]:
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole), item.text()

    def _confirm(self, title: str, text: str) -> bool:
        return QMessageBox.question(
            self, title, text, QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Yes,
            QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes

    def _change(self, action):
        try:
            return action()
        except KeyError:  # removed from the command line meanwhile
            return None
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Couldn't change the agent", str(exc))
            return None
        finally:
            self.refresh()

    def _rotate(self):
        client_id, name = self._current()
        if self._confirm("Replace the token?", "The agent can't sign in until you give it the "
                         "new one."):
            if token := self._change(lambda: self._store().rotate(client_id)):
                TokenDialog(name, token, self).exec()

    def _remove(self):
        client_id, _name = self._current()
        if self._confirm("Remove this agent?", "It can't sign in any more, and its jobs and "
                         "results are deleted."):
            self._change(lambda: self._store().revoke(client_id))

    def _show_how(self):
        box = QDialog(self)
        box.setWindowTitle("Use It from Your Other Devices")
        text = QLabel(tailscale_help(self.s.get("api_port")))
        text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(box.reject)
        lay = QVBoxLayout(box)
        lay.addWidget(text)
        lay.addWidget(buttons)
        box.exec()
