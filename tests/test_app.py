"""The command line, model downloads and updates. No network: the web is faked."""
import hashlib
import re
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from guitar_remover import __version__, models, updater
from guitar_remover.api import cli

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api_cli(qapp, tmp_path, monkeypatch):
    from guitar_remover import app
    monkeypatch.setattr(app, "identify", lambda _: None)
    monkeypatch.setattr(cli, "base_dir", lambda: tmp_path / "agent-api")
    return cli.main


def test_version_and_help_from_the_real_entry_point(tmp_path):
    import os
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    run = [sys.executable, "-m", "guitar_remover"]
    assert subprocess.run([*run, "--version"], env=env, capture_output=True,
                          text=True).stdout.strip() == __version__
    r = subprocess.run([*run, "api", "--help"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "serve" in r.stdout


def test_agents_from_the_command_line(api_cli, tmp_path, capsys):
    f = tmp_path / "token"
    assert api_cli(["add", "Laptop", "--allow", "status,download", "--days", "2",
                    "--save", str(f)]) == 0
    token = f.read_text().strip()
    assert token not in capsys.readouterr().out
    if sys.platform != "win32":
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    store = cli.TokenStore(tmp_path / "agent-api")
    assert store.check(token).scopes == ["status", "download"]
    assert api_cli(["agents"]) == 0
    out = capsys.readouterr().out
    assert "Laptop" in out and token.split("_", 2)[2] not in out
    assert api_cli(["rotate", "Laptop"]) == 0
    new = next(w for w in capsys.readouterr().out.split() if w.startswith("gr_"))
    assert store.check(new) and not store.check(token)
    # A token that couldn't be saved must not replace the one that works.
    for bad in (f, tmp_path / "missing" / "x"):
        assert api_cli(["rotate", "Laptop", "--save", str(bad)]) == 1
        assert api_cli(["add", "Other", "--save", str(bad)]) == 1
    assert store.check(new) and len(store.clients()) == 1 and f.read_text().strip() == token
    assert api_cli(["add", "x", "--allow", "root"]) == 1
    assert api_cli(["add", "x", "--days", "0"]) == 1
    assert api_cli(["revoke", "Laptop"]) == 0 and not store.check(new)
    with pytest.raises(SystemExit):
        api_cli(["revoke", "Laptop"])


def test_tailscale_help_is_private(api_cli, capsys):
    assert api_cli(["tailscale"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"tailscale serve --bg --https=(\d+) http://127\.0\.0\.1:\1\n", out)
    assert "tailscale funnel" not in out


# -- downloads ---------------------------------------------------------------------
class Web:
    """httpx.stream for a few addresses."""

    def __init__(self, pages):
        self.pages = pages

    def stream(self, _method, url, **_):
        data = self.pages[url]

        class Response:
            headers = {"content-length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def raise_for_status(self):
                pass

            def iter_bytes(self, n):
                yield from (data[i:i + n] for i in range(0, len(data), n))
        return Response()


def fake_hub(monkeypatch, weights, claimed):
    import httpx
    import huggingface_hub as hub
    files = {"htdemucs_6s.yaml": b"models: ['abc']\n", "abc.safetensors": weights}

    def info(self, repo_id, files_metadata):
        return types.SimpleNamespace(siblings=[types.SimpleNamespace(
            rfilename=n, size=len(d), lfs=types.SimpleNamespace(sha256=claimed)
            if n.endswith("safetensors") else None) for n, d in files.items()])
    monkeypatch.setattr(hub.HfApi, "model_info", info)
    monkeypatch.setattr(hub, "hf_hub_url", lambda repo, name: name)
    monkeypatch.setattr(httpx, "stream", Web(files).stream)


def test_damaged_model_download_is_refused(tmp_path, monkeypatch):
    fake_hub(monkeypatch, b"weights", hashlib.sha256(b"other").hexdigest())
    with pytest.raises(RuntimeError, match="damaged"):
        models.download(tmp_path, models.DEFAULT_MODEL)
    assert not list(tmp_path.rglob("*.safetensors")) and not list(tmp_path.rglob("*.part"))
    fake_hub(monkeypatch, b"weights", hashlib.sha256(b"weights").hexdigest())
    models.download(tmp_path, models.DEFAULT_MODEL)
    assert [p.read_bytes() for p in tmp_path.rglob("*.safetensors")] == [b"weights"]


def test_updates_need_a_matching_checksum(tmp_path, monkeypatch):
    import httpx
    f = tmp_path / "app.zip"
    f.write_bytes(b"new version")
    good = hashlib.sha256(b"new version").hexdigest()
    monkeypatch.setattr(httpx, "stream", Web(
        {"good": f"{good}  app.zip\n".encode(), "bad": f"{'0' * 64}  app.zip\n".encode()}).stream)

    def release(url):
        return updater.Release("9.9.9", "", "", {"SHA256SUMS.txt": url} if url else {})
    updater._verify(release("good"), "app.zip", f)
    for url in ("bad", None):
        with pytest.raises(updater.UpdateError):
            updater._verify(release(url), "app.zip", f)
