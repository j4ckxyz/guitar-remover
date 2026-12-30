"""The agent API over real loopback connections. The model is faked; tests/api_smoke.py
does the same with the real one."""
import hashlib
import http.client
import json
import os
import socket
import stat
import struct
import sys
import threading
import time

import numpy as np
import pytest
import soundfile as sf
from fakes import SR, FakeSettings, signal

from guitar_remover import audio_io, models, worklock
from guitar_remover.api import config, service
from guitar_remover.api.config import Limits
from guitar_remover.api.jobs import JobManager
from guitar_remover.api.tokens import TokenStore
from guitar_remover.runner import Runner
from guitar_remover.separator import PARTS


class Api:
    """A running server and a small client for it."""

    def __init__(self, folder, engine):
        self.folder, self.engine = folder, engine
        self.settings = FakeSettings(folder)
        self.store = TokenStore(config.private_dir(folder / "agent-api"))
        self.token = self.store.create("one")[1]
        self.runner = self.service = None

    def start(self, **limits):
        (self.folder / "agent-api" / "limits.json").write_text(json.dumps(
            {"free_disk_mb": 1, "free_memory_mb": 1, **limits}))
        self.runner = Runner(self.settings)
        self.service = service.ApiService(self.settings, self.runner)
        self.service.start(0)
        self.runner.start()
        return self

    def stop(self):
        if self.service:
            self.service.stop()
            assert self.runner.stop()
        self.service = None

    @property
    def port(self):
        return self.service.server.server_port

    @property
    def jobs(self) -> JobManager:
        return self.service.jobs

    def call(self, method, path, body=None, token=None, headers=None, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Authorization": f"Bearer {token or self.token}", **(headers or {})}
        try:
            c.request(method, path, body, {k: v for k, v in h.items() if v is not None})
            r = c.getresponse()
            data = r.read()
        finally:
            c.close()
        return r, data if raw else (json.loads(data) if data else None)

    def send(self, body, query="", **kw):
        return self.call("POST", "/v1/jobs" + (f"?{query}" if query else ""), body, **kw)

    def wait(self, job_id, *status, token=None):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            job = self.call("GET", f"/v1/jobs/{job_id}", token=token)[1]
            if job["status"] in status:
                return job
            time.sleep(0.02)
        raise AssertionError(job)

    def on_disk(self):
        return sorted(p.name for p in (self.folder / "agent-api" / "jobs").iterdir())


@pytest.fixture
def api(qapp, fake_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(service, "base_dir", lambda: tmp_path / "agent-api")
    monkeypatch.setattr(worklock, "default_path", lambda: tmp_path / "lock")
    monkeypatch.setattr(models, "is_downloaded", lambda *_: True)
    a = Api(tmp_path, fake_engine)
    yield a
    if fake_engine.hold:
        fake_engine.hold.set()
    a.stop()


@pytest.fixture(scope="module")
def wav(tmp_path_factory):
    return audio_io.write(tmp_path_factory.mktemp("w") / "x", signal(), SR, "wav16").read_bytes()


def other(seed, tmp_path):
    return audio_io.write(tmp_path / f"s{seed}", signal(0.5, seed=seed), SR, "wav16").read_bytes()


def code(answer):
    return answer[0].status, answer[1]["error"]["code"]


# -- the normal round trip ---------------------------------------------------------
def test_send_poll_download_delete(api, wav, tmp_path):
    api.start()
    r, job = api.send(wav, "parts=all&leave_out=guitar&format=wav32f&name=My%20S%C3%B6ng")
    assert r.status == 202 and not job["reused"] and job["duration_seconds"] == 1.0
    job = api.wait(job["id"], "done", "failed")
    assert job["status"] == "done" and job["progress"] == 1.0 and job["expires_at"]
    assert {f["id"] for f in job["files"]} == {*PARTS, "backing"}
    got = {}
    for f in job["files"]:
        r, data = api.call("GET", f["url"], raw=True)
        assert r.status == 200 and len(data) == f["bytes"]
        assert hashlib.sha256(data).hexdigest() == f["sha256"] == r.headers["X-Content-SHA256"]
        (tmp_path / "d.wav").write_bytes(data)
        got[f["id"]], rate = sf.read(tmp_path / "d.wav", dtype="float32")
        assert rate == SR and len(got[f["id"]]) == SR
    assert "filename*=UTF-8''My%20S%C3%B6ng" in r.headers["Content-Disposition"]
    want = signal().T
    assert np.allclose(sum(got[p] for p in PARTS), want, atol=1e-4)
    assert np.allclose(got["backing"], want - got["guitar"], atol=1e-4)
    folder = tmp_path / "agent-api" / "jobs" / job["id"]
    assert not (folder / "upload").exists()  # the song itself is gone once it's done
    assert not (tmp_path / "cache").exists()  # and no separation is remembered
    r, _ = api.call("DELETE", f"/v1/jobs/{job['id']}")
    assert r.status == 204 and not folder.exists()
    assert code(api.call("GET", f"/v1/jobs/{job['id']}")) == (404, "not_found")


def test_same_song_again_is_not_separated_twice(api, wav):
    api.start()
    a = api.send(wav)[1]
    api.wait(a["id"], "done")
    r, b = api.send(wav)
    assert r.status == 200 and b["reused"] and b["id"] == a["id"]
    assert api.send(wav, "format=mp3")[1]["id"] != a["id"]
    assert len(api.on_disk()) == 2


def test_info_and_openapi(api):
    api.start()
    info = api.call("GET", "/v1/info")[1]
    assert info["ready"] and info["limits"]["active_jobs"] == 8
    doc = api.call("GET", "/v1/openapi.json")[1]
    from guitar_remover.api.server import _ROUTES
    for method, pattern, *_ in _ROUTES:
        path = pattern.pattern.replace(r"\.", ".").replace("(job_[0-9a-f]{32})", "{job_id}") \
            .replace("([a-z]{1,12})", "{file_id}")
        assert path == "/v1/openapi.json" or method.lower() in doc["paths"][path]


def test_the_guide_matches_the_code():
    import re
    from dataclasses import fields
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs" / "agent-api.md").read_text(encoding="utf-8")
    code_ = "".join(p.read_text(encoding="utf-8")
                    for p in (root / "src" / "guitar_remover" / "api").glob("*.py"))
    for status, name in re.findall(r'ApiError\((\d+), "(\w+)"', code_):
        assert re.search(rf"^\| [^|]*{status}[^|]* \|[^|]*`{name}`", guide, re.M), (status, name)
    defaults = Limits()
    for f in fields(Limits):
        row = re.search(rf"^\| ([^|]*`{f.name}`[^|]*) \| ([^|]+) \|", guide, re.M)
        names = re.findall(r"`(\w+)`", row[1])
        assert float(row[2].split(",")[names.index(f.name)]) == getattr(defaults, f.name), f.name


# -- who gets in -------------------------------------------------------------------
@pytest.mark.parametrize("auth", [
    None, "", "Bearer", "Bearer ", "Bearer x", "Basic {t}", "{t}", "Bearer {t}x", "Bearer {T}",
    "Bearer gr_000000000000_" + "A" * 43, "Bearer {t} {t}"])
@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/info"), ("GET", "/v1/openapi.json"), ("GET", "/v1/jobs"), ("POST", "/v1/jobs"),
    ("GET", "/"), ("GET", "/v1/jobs/job_" + "0" * 32)])
def test_nothing_without_a_token(api, auth, method, path):
    if api.service is None:
        api.start(failed_logins_per_minute=1000)
    if auth is not None:
        auth = auth.replace("{t}", api.token).replace("{T}", api.token.upper())
    r, body = api.call(method, path, headers={"Authorization": auth})
    assert (r.status, body["error"]["code"]) == (401, "unauthorized")
    assert r.headers["WWW-Authenticate"] == "Bearer"


def test_token_in_the_address_does_not_count(api):
    api.start()
    assert api.call("GET", f"/v1/info?token={api.token}",
                    headers={"Authorization": None})[0].status == 401


def test_body_is_not_wanted_before_the_token_is_checked(api):
    api.start()
    for token, first in (("wrong", b"401"), (api.token, b"100")):
        with socket.create_connection(("127.0.0.1", api.port), timeout=5) as s:
            s.sendall(f"POST /v1/jobs HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}"
                      "\r\nContent-Length: 5000000\r\nExpect: 100-continue\r\n\r\n".encode())
            assert s.recv(100).split()[1] == first


def test_failed_logins_are_slowed_down_but_never_lock_out(api):
    api.start(failed_logins_per_minute=3)
    got = [api.call("GET", "/v1/info", token="nope") for _ in range(5)]
    assert [r.status for r, _ in got] == [401] * 3 + [429] * 2
    assert int(got[-1][0].headers["Retry-After"]) > 0
    assert api.call("GET", "/v1/info")[0].status == 200


def test_permissions(api, wav):
    api.start()
    look = api.store.create("viewer", ["status"])[1]
    assert api.call("GET", "/v1/jobs", token=look)[0].status == 200
    assert code(api.send(wav, token=look)) == (403, "forbidden")
    job = api.send(wav)[1]
    assert code(api.call("DELETE", f"/v1/jobs/{job['id']}", token=look)) == (403, "forbidden")
    assert code(api.call("GET", f"/v1/jobs/{job['id']}/files/guitar", token=look))[0] == 403


def test_clients_cannot_see_each_other(api, wav):
    api.start()
    two = api.store.create("two")[1]
    job = api.wait(api.send(wav)[1]["id"], "done")
    base = f"/v1/jobs/{job['id']}"
    nothing = api.call("GET", "/v1/jobs/job_" + "0" * 32, token=two)
    for method, path in (("GET", base), ("GET", f"{base}/files/guitar"), ("DELETE", base),
                         ("POST", f"{base}/cancel")):
        r, body = api.call(method, path, token=two)
        assert r.status == 404 and body == nothing[1]
    assert api.call("GET", "/v1/jobs", token=two)[1] == {"jobs": []}
    assert not api.send(wav, token=two)[1]["reused"]  # nor learn that a song was here before
    assert api.call("GET", base)[0].status == 200


def test_rotate_and_revoke_work_at_once(api, wav):
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "done")
    # Another process (the command line) changes the file under the running server.
    cli = TokenStore(api.folder / "agent-api")
    client = cli.clients()[0].id
    new = cli.rotate(client)
    assert api.call("GET", "/v1/info")[0].status == 401
    assert api.call("GET", f"/v1/jobs/{job['id']}", token=new)[0].status == 200
    cli.revoke(client)
    assert api.call("GET", "/v1/info", token=new)[0].status == 401
    api.jobs.sweep()
    assert not api.on_disk()


def test_revoking_stops_running_jobs(api, wav):
    api.engine.hold = threading.Event()
    api.start()
    job = api.send(wav)[1]
    api.wait(job["id"], "running")
    api.store.revoke(api.store.clients()[0].id)
    api.jobs.sweep()
    end = time.monotonic() + 5
    while api.on_disk() and time.monotonic() < end:
        time.sleep(0.02)
    assert not api.on_disk() and api.runner.pending() == 0


def test_tokens_expire(api, monkeypatch):
    _, token = api.store.create("short", days=1)
    assert api.store.check(token)
    for days in (0, -1, float("nan")):  # never "for ever" by accident
        with pytest.raises(ValueError):
            api.store.create("x", days=days)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 86401)
    assert api.store.check(token) is None


def test_only_hashes_are_stored_and_privately(api, capfd):
    api.start()
    secret = api.token.split("_", 2)[2]
    api.call("GET", "/v1/info")
    api.call("GET", f"/v1/{secret}")
    for f in (api.folder / "agent-api").rglob("*"):
        if f.is_file():
            assert secret.encode() not in f.read_bytes()
        if sys.platform != "win32" and f.name != "limits.json" and not f.name.endswith(".lock"):
            assert not stat.S_IMODE(f.stat().st_mode) & 0o077, f
    out = capfd.readouterr()
    assert "client=" in out.err and secret not in out.err + out.out


def test_damaged_client_list_lets_nobody_in_and_is_kept(api):
    path = api.store.path
    path.write_text("{ not json")
    assert api.store.check(api.token) is None
    with pytest.raises(ValueError):
        api.store.create("x")
    assert path.read_text() == "{ not json"


def test_unreadable_client_list_deletes_no_jobs(api, wav):
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "done")["id"]
    good = api.store.path.read_text()
    api.store.path.write_text("{ not json")
    api.jobs.sweep()
    assert api.call("GET", "/v1/jobs")[0].status == 401 and api.on_disk() == [job]
    api.store.path.write_text(good)
    assert api.call("GET", f"/v1/jobs/{job}")[0].status == 200


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_private_folders(tmp_path):
    d = tmp_path / "d"
    d.mkdir(mode=0o755)
    config.private_dir(d)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    (tmp_path / "link").symlink_to(d)
    with pytest.raises(PermissionError):
        config.private_dir(tmp_path / "link")


# -- where requests may come from ------------------------------------------------
def test_only_listens_on_this_computer(api):
    api.start()
    assert api.service.server.socket.getsockname()[0] == "127.0.0.1"


@pytest.mark.parametrize("headers,status", [
    ({"Host": "evil.example"}, 403), ({"Host": "127.0.0.1.evil.example"}, 403),
    ({"Origin": "https://evil.example"}, 403), ({"Origin": "null"}, 403),
    ({"Tailscale-Funnel-Request": "?1"}, 403), ({"Host": "box.tail1234.ts.net:8766"}, 200),
    ({"Host": "box.tail1234.ts.net"}, 200), ({"Host": "localhost:1"}, 200)])
def test_web_pages_and_funnel_are_refused(api, headers, status):
    api.start()
    r, _ = api.call("GET", "/v1/info", headers=headers)
    assert r.status == status and "Access-Control-Allow-Origin" not in r.headers


# -- uploads ---------------------------------------------------------------------
def raw(api, head, body=b"", timeout=10):
    with socket.create_connection(("127.0.0.1", api.port), timeout=timeout) as s:
        s.sendall(head.replace("\n", "\r\n").replace("TOKEN", api.token).encode() + body)
        data = b""
        try:
            while chunk := s.recv(65536):
                data += chunk
        except ConnectionResetError:
            pass
    return int(data.split()[1]) if data else None


HEAD = "POST /v1/jobs HTTP/1.1\nHost: localhost\nAuthorization: Bearer TOKEN\n"


@pytest.mark.parametrize("extra,status", [
    ("", 411), ("Transfer-Encoding: chunked\n", 411), ("Content-Length: 0\n", 400),
    ("Content-Length: 5\nContent-Length: 6\n", 400), ("Content-Length: -5\n", 400),
    ("Content-Length: +5\n", 400), ("Content-Length: 5\nTransfer-Encoding: chunked\n", 411),
    ("Content-Length: 999999999999\n", 413)])
def test_ambiguous_or_oversized_requests(api, extra, status):
    api.start()
    assert raw(api, HEAD + extra + "\n") == status
    assert not api.on_disk()


def bad_files(wav):
    huge = bytearray(wav)
    huge[24:28] = struct.pack("<I", 3_000_000)
    many = bytearray(wav)
    many[22:24], many[32:34] = struct.pack("<H", 64), struct.pack("<H", 128)
    return {
        "text": b"definitely not audio, just text " * 10, "empty-ish": b"R",
        "zip": b"PK\x03\x04" + b"\0" * 500, "elf": b"\x7fELF" + b"\0" * 500,
        "playlist": b"#EXTM3U\n#EXTINF:1,\n/etc/passwd\n", "concat": b"ffconcat version 1.0\nfile x\n",
        "riff only": b"RIFF\xff\xff\xff\xffWAVE", "avi": b"RIFF\0\0\0\0AVI " + b"\0" * 100,
        "fake flac": b"fLaC" + b"\xff" * 500, "fake id3": b"ID3" + b"#EXTM3U\nfile:///etc/passwd\n" * 9,
        "fake mp4": b"\0\0\0\x18ftypM4A " + os.urandom(500), "rate": bytes(huge), "channels": bytes(many)}


@pytest.mark.parametrize("kind", list(bad_files(b"\0" * 100)))
def test_files_that_are_not_songs(api, wav, kind):
    api.start()
    r, body = api.send(bad_files(wav)[kind])
    if r.status == 202:  # passed for audio at first sight: the decoder has the last word
        body = api.wait(body["id"], "failed")
        assert body["error"]["code"] == "bad_audio" and str(api.folder) not in json.dumps(body)
    else:
        assert (r.status, body["error"]["code"]) == (415, "unsupported_audio"), body
        assert not api.on_disk()


def test_too_long(api, tmp_path):
    api.start(max_minutes=0.05)
    song = audio_io.write(tmp_path / "x", signal(5), SR, "wav16").read_bytes()
    assert code(api.send(song)) == (413, "too_long")
    # A header that lies about the length only gets as far as the decoder.
    real = audio_io.probe
    try:
        audio_io.probe = lambda *a, **k: audio_io.AudioInfo(1.0, SR, 2, "pcm")
        job = api.send(song)[1]
    finally:
        audio_io.probe = real
    assert api.wait(job["id"], "failed")["error"]["code"] == "too_long"


def test_upload_that_stops_halfway(api, wav):
    api.start()
    with socket.create_connection(("127.0.0.1", api.port), timeout=5) as s:
        s.sendall((HEAD.replace("\n", "\r\n").replace("TOKEN", api.token)
                   + f"Content-Length: {len(wav)}\r\n\r\n").encode() + wav[:5000])
        s.shutdown(socket.SHUT_WR)
        assert s.recv(1000).split()[1] == b"400"
    assert not api.on_disk() and api.jobs._reserved == 0
    assert api.send(wav)[0].status == 202  # and the upload slot is free again


@pytest.mark.parametrize("query", [
    "parts=banjo", "parts=none&leave_out=none", "format=exe", "quality=9", "sample_rate=1", "x=1",
    "parts=guitar&parts=bass", "path=/etc/passwd", "url=http://example.com/a.mp3", "parts=",
    "name=%ff", "a", "model=../../x"])
def test_bad_options(api, wav, query):
    api.start()
    assert api.send(wav, query)[0].status == 400 and not api.on_disk()


@pytest.mark.parametrize("name", ["..%2F..%2Fetc%2Fpasswd", "%2Fetc%2Fx", "C:%5Cx", "a%0D%0AX-Evil:1",
                                  "%22;x=%22", "$(touch%20x)", "CON", "-rf", "%00"])
def test_names_never_become_paths_or_headers(api, wav, name):
    api.start()
    job = api.wait(api.send(wav, f"name={name}")[1]["id"], "done")
    for f in job["files"]:
        assert not set(f["filename"]) & set('/\\:"\r\n\0') and not f["filename"].startswith(".")
        r, _ = api.call("GET", f["url"], raw=True)
        assert r.status == 200 and "X-Evil" not in r.headers
    files = {p.relative_to(api.folder / "agent-api" / "jobs" / job["id"]).as_posix()
             for p in (api.folder / "agent-api" / "jobs" / job["id"]).rglob("*") if p.is_file()}
    assert files == {"job.json", "out/upload - Guitar.flac", "out/upload - Backing Track.flac"}


@pytest.mark.parametrize("tail", [
    "../job.json", "..%2fjob.json", "%2e%2e/job.json", "upload", "job", "guitar/../../x",
    "guitar%00", "GUITAR", "guitar.flac", ""])
def test_only_listed_files_can_be_fetched(api, wav, tail):
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "done")
    assert code(api.call("GET", f"/v1/jobs/{job['id']}/files/{tail}"))[0] == 404


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
def test_links_are_not_followed(api, wav):
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "done")
    f = api.folder / "agent-api" / "jobs" / job["id"] / "out" / "upload - Guitar.flac"
    f.unlink()
    f.symlink_to("/etc/hostname")
    assert code(api.call("GET", f"/v1/jobs/{job['id']}/files/guitar")) == (410, "gone")


# -- limits ------------------------------------------------------------------------
def test_queue_limits(api, tmp_path):
    api.engine.hold = threading.Event()
    api.start(active_jobs_per_client=2, active_jobs=3)
    two = api.store.create("two")[1]
    songs = [other(i, tmp_path) for i in range(4)]
    assert [api.send(s)[0].status for s in songs[:2]] == [202, 202]
    r, body = api.send(songs[2])
    assert (r.status, body["error"]["code"]) == (429, "too_many_jobs") and r.headers["Retry-After"]
    assert api.send(songs[0], token=two)[0].status == 202
    r, body = api.send(songs[1], token=two)
    assert (r.status, body["error"]["code"]) == (503, "queue_full") and r.headers["Retry-After"]
    assert len(api.on_disk()) == 3
    api.engine.hold.set()
    for j in api.call("GET", "/v1/jobs")[1]["jobs"]:
        api.wait(j["id"], "done")
    assert api.send(songs[2])[0].status == 202


@pytest.mark.parametrize("limits,want", [
    ({"jobs_per_hour": 1}, (429, "hourly_limit")),
    ({"max_upload_mb": 1}, (413, "too_large")), ({"stored_mb": 1}, (413, "results_too_large")), ({"free_disk_mb": 900_000_000}, (503, "disk_low")),
    ({"free_memory_mb": 900_000_000}, (503, "memory_low"))])
def test_other_limits(api, wav, tmp_path, limits, want):
    api.start(**limits)
    song = b"RIFF" + b"\0" * 2_000_000 if "max_upload_mb" in limits else other(9, tmp_path)
    if "jobs_per_hour" in limits:
        assert api.send(wav)[0].status == 202
    r, body = api.send(song, "parts=all&format=wav32f")
    assert (r.status, body["error"]["code"]) == want


def test_request_rate(api):
    api.start(requests_per_minute=3)
    got = [api.call("GET", "/v1/info")[0].status for _ in range(5)]
    assert got == [200] * 3 + [429] * 2
    two = api.store.create("two")[1]
    assert api.call("GET", "/v1/info", token=two)[0].status == 200


def test_one_upload_at_a_time(api, wav):
    api.start()
    with socket.create_connection(("127.0.0.1", api.port), timeout=5) as s:
        s.sendall((HEAD.replace("\n", "\r\n").replace("TOKEN", api.token)
                   + "Content-Length: 100000\r\n\r\n").encode() + wav[:100])
        end = time.monotonic() + 5
        while not api.jobs._reserved and time.monotonic() < end:
            time.sleep(0.01)
        assert code(api.send(wav)) == (429, "too_many_uploads")


def test_slow_and_idle_connections_are_dropped(api):
    api.start(header_seconds=1, connections=2)
    idle = [socket.create_connection(("127.0.0.1", api.port), timeout=5) for _ in range(2)]
    time.sleep(0.2)
    assert raw(api, "GET /v1/info HTTP/1.1\n\n") == 503  # full
    t0 = time.monotonic()
    for s in idle:
        with s:
            try:
                while time.monotonic() - t0 < 5:  # a byte at a time doesn't help
                    s.sendall(b"G")
                    s.settimeout(0.2)
                    try:
                        if s.recv(100) == b"":
                            break
                    except TimeoutError:
                        continue
            except OSError:
                pass
    assert time.monotonic() - t0 < 4
    time.sleep(0.1)
    assert api.call("GET", "/v1/info")[0].status == 200


def test_limits_file_is_checked(tmp_path):
    f = tmp_path / "limits.json"
    for bad in ('{"nope": 1}', '{"active_jobs": 0}', '{"active_jobs": 0.5}', '[1]', '{"active_jobs": "x"}', '{"uploads": true}', "[",
                '{"max_minutes": NaN}'):
        f.write_text(bad)
        with pytest.raises(ValueError):
            config.load_limits(tmp_path)
    f.write_text('{"max_minutes": 5}')
    assert config.load_limits(tmp_path).max_minutes == 5


# -- stopping, expiring, recovering ------------------------------------------------
def test_cancel_running_and_waiting(api, tmp_path):
    api.engine.hold = threading.Event()
    api.start()
    a, b = (api.send(other(i, tmp_path))[1]["id"] for i in (1, 2))
    api.wait(a, "running")
    assert api.call("POST", f"/v1/jobs/{b}/cancel")[1]["status"] == "cancelled"
    api.call("POST", f"/v1/jobs/{a}/cancel")
    assert api.wait(a, "cancelled")["files"] == []
    for j in (a, b):
        assert os.listdir(api.folder / "agent-api" / "jobs" / j) == ["job.json"]
        assert code(api.call("GET", f"/v1/jobs/{j}/files/guitar")) == (409, "not_ready")
    r, again = api.send(other(1, tmp_path))
    assert r.status == 202 and not again["reused"]  # a cancelled job can be sent again


def test_delete_while_running(api, wav):
    api.engine.hold = threading.Event()
    api.start()
    job = api.send(wav)[1]["id"]
    api.wait(job, "running")
    assert api.call("DELETE", f"/v1/jobs/{job}")[0].status == 204
    end = time.monotonic() + 5
    while api.on_disk() and time.monotonic() < end:
        time.sleep(0.02)
    assert not api.on_disk() and not api.jobs._running and not api.jobs._purge


def test_time_limit(api, wav):
    api.engine.hold = threading.Event()
    api.start(job_minutes=1)
    job = api.send(wav)[1]["id"]
    api.wait(job, "running")
    api.jobs._deadlines[job] = 0
    api.jobs.sweep()
    assert api.wait(job, "failed")["error"]["code"] == "timeout"


def test_results_expire(api, wav, monkeypatch):
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "done")["id"]
    keep = api.folder / "agent-api" / "jobs" / "not-ours.txt"
    keep.write_text("x")
    api.jobs.sweep()
    assert job in api.on_disk()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 25 * 3600)
    api.jobs.sweep()
    assert api.on_disk() == ["not-ours.txt"]  # only ever deletes its own


def test_failures_dont_tell_paths(api, wav):
    api.engine.fail = RuntimeError(f"cannot open {api.folder}/secret")
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "failed")
    assert job["error"]["code"] == "internal" and str(api.folder) not in json.dumps(job)


def test_restart_finishes_what_was_waiting(api, tmp_path):
    api.engine.hold = threading.Event()
    api.start()
    ids = [api.send(other(i, tmp_path))[1]["id"] for i in range(3)]
    api.wait(ids[0], "running")
    api.stop()
    api.engine.hold.set()
    api.start()
    for i in ids:
        assert api.wait(i, "done")["files"]


def test_a_job_that_keeps_crashing_the_app_is_given_up(api, wav):
    api.start()
    job = api.wait(api.send(wav)[1]["id"], "done")["id"]
    api.stop()
    d = api.folder / "agent-api" / "jobs" / job
    meta = json.loads((d / "job.json").read_text())
    (d / "upload").write_bytes(wav)
    for attempts, want in ((1, "done"), (2, "failed")):
        (d / "upload").write_bytes(wav)
        (d / "job.json").write_text(json.dumps({**meta, "status": "running", "attempts": attempts}))
        api.start()
        got = api.wait(job, "done", "failed")
        assert got["status"] == want
        api.stop()
    assert got["error"]["code"] == "interrupted"


def test_only_one_server_at_a_time(api):
    api.start()
    with pytest.raises(service.ServiceError, match="already running"):
        service.ApiService(api.settings, api.runner).start(0)


def test_no_model_means_no_download(api, wav, monkeypatch):
    monkeypatch.setattr(models, "is_downloaded", lambda *_: False)
    monkeypatch.setattr(models, "download", lambda *a, **k: pytest.fail("downloaded"))
    api.start()
    assert code(api.send(wav)) == (503, "model_missing")
