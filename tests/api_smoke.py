"""Agent access with the real model, over loopback: send, share the computer with the
desktop app's queue, cancel half-way, download and check. Stops its server at the end.

usage: MODELS_DIR=folder python tests/api_smoke.py [SONG]     (default: a test signal)
"""
import hashlib
import http.client
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).parent)]

import numpy as np  # noqa: E402
from fakes import SR, FakeSettings, signal  # noqa: E402
from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402

from guitar_remover import audio_io, models  # noqa: E402
from guitar_remover.api import service  # noqa: E402
from guitar_remover.api.tokens import TokenStore  # noqa: E402
from guitar_remover.runner import Runner  # noqa: E402
from guitar_remover.separator import PARTS, JobConfig  # noqa: E402


class Settings(FakeSettings):
    @property
    def models_dir(self):
        return Path(os.environ.get("MODELS_DIR") or models.default_models_dir())


class Desktop:
    """Waits for a song the way the window does, through the queue's signals."""

    def __init__(self, runner):
        self.done, self.result, self.error = threading.Event(), None, None

        direct = Qt.ConnectionType.DirectConnection  # there is no event loop here
        runner.finished_job.connect(lambda _, r: self.finished(r), direct)
        runner.failed_job.connect(lambda _, m, d: self.failed(m), direct)

    def finished(self, result):
        self.result = result
        self.done.set()

    def failed(self, message):
        self.error = message
        self.done.set()


def main(tmp: Path) -> None:
    app = QCoreApplication([])
    service.base_dir = lambda: tmp / "agent-api"
    settings = Settings(tmp)
    token = TokenStore(service.private_dir(service.base_dir())).create("smoke")[1]
    runner = Runner(settings)
    api = service.ApiService(settings, runner)
    print("listening on", api.start(0), flush=True)
    port = api.server.server_port
    runner.start()

    def call(method, path, body=None, auth=token):
        while True:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            c.request(method, path, body, {"Authorization": f"Bearer {auth}"})
            r = c.getresponse()
            data = r.read()
            c.close()
            if r.status != 429:
                return r.status, data
            time.sleep(int(r.headers["Retry-After"]))

    def job(path):
        return json.loads(call("GET", path)[1])

    def wait(job_id, *states):
        while (j := job(f"/v1/jobs/{job_id}"))["status"] not in states:
            assert j["status"] in ("queued", "running"), j
            time.sleep(1)
        return j

    song = Path(sys.argv[1]) if len(sys.argv) > 1 else \
        audio_io.write(tmp / "signal", signal(12), SR, "wav16")
    data = song.read_bytes()
    try:
        assert call("POST", "/v1/jobs", data, "wrong")[0] == 401
        t = time.monotonic()
        status, body = call("POST", "/v1/jobs?parts=all&leave_out=guitar&quality=fastest"
                            "&format=wav32f&sample_rate=source&name=Smoke", data)
        first = json.loads(body)
        assert status == 202, body
        # Cancelled in the middle of the separation, which must stop at once.
        second = json.loads(call("POST", "/v1/jobs?parts=bass&leave_out=none&quality=high",
                                 data)[1])
        wait(first["id"], "running")
        # A song from the desktop app goes before the agent's next one.
        mine = Desktop(runner)
        runner.submit(song, JobConfig(shifts=0, overlap=0.1, output_dir=tmp / "out"))
        done = wait(first["id"], "done")
        print(f"agent's song done in {time.monotonic() - t:.1f} s", flush=True)
        assert mine.done.wait(300) and not mine.error, mine.error
        assert job(f"/v1/jobs/{second['id']}")["status"] in ("queued", "running")
        print("desktop song done, before the agent's second", flush=True)
        while job(f"/v1/jobs/{second['id']}")["progress"] <= 0:
            time.sleep(0.5)
        t = time.monotonic()
        call("POST", f"/v1/jobs/{second['id']}/cancel")
        wait(second["id"], "cancelled")
        print(f"cancelled half-way, stopped after {time.monotonic() - t:.1f} s", flush=True)

        got = {}
        for f in done["files"]:
            status, data = call("GET", f["url"])
            assert status == 200 and hashlib.sha256(data).hexdigest() == f["sha256"]
            (tmp / "got.wav").write_bytes(data)
            got[f["id"]] = audio_io.decode(tmp / "got.wav", SR, 2)
        assert set(got) == {*PARTS, "backing"}
        rest = sum(got[p] for p in PARTS if p != "guitar")
        assert len({x.shape for x in got.values()}) == 1
        print(f"7 files, checksums match, lengths equal, backing track = the other five parts "
              f"to within {np.abs(rest - got['backing']).max():.1e}", flush=True)
        assert call("DELETE", f"/v1/jobs/{done['id']}")[0] == 204
        assert not (tmp / "agent-api" / "jobs" / done["id"]).exists()
    finally:
        api.stop()
        stopped = runner.stop()
    assert stopped
    try:
        call("GET", "/v1/info")
        raise SystemExit("the server is still there")
    except ConnectionRefusedError:
        print("OK, server stopped", flush=True)
    del app


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gr-api-smoke-") as folder:
        main(Path(folder))
