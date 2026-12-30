"""The shared queue: order, cancelling, failures, and taking turns between programs."""
import threading
import time

import pytest
from fakes import SR, FakeSettings, signal
from PySide6.QtCore import Qt

from guitar_remover import audio_io, worklock
from guitar_remover.models import Cancelled
from guitar_remover.runner import Listener, Runner
from guitar_remover.separator import JobConfig


class Log(Listener):
    def __init__(self, events, name):
        self.events, self.name = events, name

    def __getattribute__(self, key):
        if key in ("started", "finished", "failed", "cancelled"):
            return lambda *a: self.events.append((key, self.name))
        return super().__getattribute__(key)


@pytest.fixture
def runner(qapp, fake_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(worklock, "default_path", lambda: tmp_path / "lock")
    monkeypatch.setattr("guitar_remover.output_index.default_path", lambda: tmp_path / "o.json")
    fake_engine.hold = threading.Event()
    r = Runner(FakeSettings(tmp_path))
    r.events = []
    for name in ("started_job", "finished_job", "failed_job", "cancelled_job"):
        getattr(r, name).connect(lambda i, *a, n=name: r.events.append((n, i)),
                                 Qt.ConnectionType.DirectConnection)
    r.start()
    yield r
    assert r.stop()


def wait(cond, timeout=10):
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    assert cond()


def add(r, tmp_path, name, listener=None):
    src = audio_io.write(tmp_path / name, signal(0.3), SR, "wav16")
    return r.submit(src, JobConfig(output_dir=tmp_path / "out"), listener)


def test_waiting_songs_cancel_at_once_and_people_go_first(runner, fake_engine, tmp_path):
    ev = runner.events
    a = add(runner, tmp_path, "a")
    wait(lambda: ("started_job", a) in ev)
    agent = add(runner, tmp_path, "agent", Log(ev, "agent"))
    gone = add(runner, tmp_path, "gone", Log(ev, "gone"))
    b, c = add(runner, tmp_path, "b"), add(runner, tmp_path, "c")
    runner.cancel(b)
    runner.cancel(gone)
    # Reported while "a" is still busy, not after it.
    assert ("cancelled_job", b) in ev and ("cancelled", "gone") in ev
    assert ("finished_job", a) not in ev
    fake_engine.hold.set()
    wait(lambda: ("finished", "agent") in ev)
    assert [e for e in ev if "finished" in e[0]] == [
        ("finished_job", a), ("finished_job", c), ("finished", "agent")]
    assert runner.pending() == 0 and agent


def test_running_song_cancels_and_the_next_one_works(runner, fake_engine, tmp_path):
    a = add(runner, tmp_path, "a")
    wait(lambda: ("started_job", a) in runner.events)
    runner.cancel(a)
    wait(lambda: ("cancelled_job", a) in runner.events)
    fake_engine.hold.set()
    b = add(runner, tmp_path, "b")
    wait(lambda: ("finished_job", b) in runner.events)
    assert ("finished_job", a) not in runner.events


def test_failures_dont_stop_the_queue(runner, fake_engine, tmp_path):
    fake_engine.hold.set()
    fake_engine.fail = OSError(28, "No space left on device")
    messages = []
    runner.failed_job.connect(lambda i, m, d: messages.append(m), Qt.ConnectionType.DirectConnection)
    a = add(runner, tmp_path, "a")
    wait(lambda: ("failed_job", a) in runner.events)
    assert messages == ["There isn't enough free disk space for this song."]
    fake_engine.fail = None
    b = add(runner, tmp_path, "b")
    wait(lambda: ("finished_job", b) in runner.events)


def test_engine_that_cannot_start_says_so(qapp, fake_engine, tmp_path, monkeypatch):
    from guitar_remover import hardware

    def boom():
        raise ImportError("no torch")
    monkeypatch.setattr(hardware, "detect", boom)
    r, got = Runner(FakeSettings(tmp_path)), []
    r.broken.connect(lambda m, d: got.append(m), Qt.ConnectionType.DirectConnection)
    r.failed_job.connect(lambda i, m, d: got.append(m), Qt.ConnectionType.DirectConnection)
    add(r, tmp_path, "a")
    r.start()
    wait(lambda: len(got) == 2)
    assert all("couldn't start" in m for m in got) and r.stop()


def test_two_programs_take_turns(qapp, tmp_path):
    path, stages, inside = tmp_path / "lock", [], threading.Event()
    with worklock.turn(lambda *a: None, threading.Event(), path):
        def second():
            with worklock.turn(lambda s, f: stages.append(s), threading.Event(), path):
                inside.set()
        t = threading.Thread(target=second)
        t.start()
        wait(lambda: stages)
        assert not inside.is_set()
        cancel = threading.Event()
        threading.Timer(0.1, cancel.set).start()
        with pytest.raises(Cancelled), worklock.turn(lambda *a: None, cancel, path):
            pass
    t.join(5)
    assert inside.is_set() and "Waiting" in stages[0]
