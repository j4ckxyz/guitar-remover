"""Keeps every test away from the real settings, remembered songs and models."""
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).parent)]


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("GuitarRemoverTest")
    app.setApplicationName("Guitar Remover Test")
    return app


@pytest.fixture
def fake_engine(monkeypatch):
    """A Runner that works, without PyTorch or a model."""
    import fakes
    from guitar_remover import hardware, separator
    fakes.FakeSeparator.hold = fakes.FakeSeparator.fail = None
    fakes.FakeSeparator.calls = []
    monkeypatch.setattr(separator, "Separator", fakes.FakeSeparator)
    monkeypatch.setattr(hardware, "detect", lambda: fakes.HARDWARE)
    yield fakes.FakeSeparator
    if fakes.FakeSeparator.hold:
        fakes.FakeSeparator.hold.set()
