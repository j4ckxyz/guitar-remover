"""`guitar-remover api …`: set up and run agent access from a terminal."""
from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .config import HOST, base_dir, private_dir
from .service import ApiService, ServiceError
from .tokens import SCOPES, TokenStore

TAILSCALE = """\
Agent access only listens on this computer ({address}). To reach it from your other
devices, let Tailscale pass it on, privately and encrypted:

  tailscale serve --bg --https={port} {address}

  See the address:   tailscale serve status
  Stop sharing:      tailscale serve --https={port} off

Agents then use https://<this-computer>.<your-tailnet>.ts.net:{port} with their token.
Only people and devices your tailnet's access rules allow can connect: limit port
{port} to the devices that need it (see docs/agent-api.md). Serve uses HTTPS certificates,
which put this computer's name in a public log.

Don't use Tailscale Funnel: it is public, and requests that come through it are refused."""


def tailscale_help(port: int) -> str:
    return TAILSCALE.format(port=port, address=f"http://{HOST}:{port}")


@contextlib.contextmanager
def _private_file(path: str | None):
    """Open the file for the token before the token exists: if this fails, no agent has
    been added, and no token replaced that nobody would ever see."""
    if not path:
        yield None
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            yield fh
    except BaseException:
        Path(path).unlink(missing_ok=True)
        raise


def _show_token(token: str, save: str | None, fh=None) -> None:
    if fh:
        fh.write(token + "\n")
        print(f"The token is in {save}, readable only by you. It can't be shown again.")
    else:
        print(f"\n  {token}\n\nCopy it now: it can't be shown again. Keep it out of web "
              "addresses, scripts and repositories.")


def _find(store: TokenStore, who: str):
    found = [c for c in store.clients() if who in (c.id, c.name)]
    if len(found) != 1:
        raise SystemExit(f"{'No agent' if not found else 'More than one agent'} is called "
                         f"{who!r}. See: guitar-remover api agents")
    return found[0]


def _download_model(settings) -> None:
    from .. import models
    ref = settings.get("model") if settings.get("model") in models.CATALOG \
        else models.DEFAULT_MODEL
    if models.is_downloaded(settings.models_dir, ref):
        return
    print(f"Downloading the separation model ({models.CATALOG[ref].size_mb} MB)…", flush=True)
    models.download(settings.models_dir, ref)


def _serve(settings, port: int | None) -> int:
    from ..runner import Runner
    runner = Runner(settings)
    failed: list[str] = []
    done = threading.Event()
    service = ApiService(settings, runner)
    try:
        address = service.start(port)
    except ServiceError as exc:
        print(exc, file=sys.stderr)
        return 1
    # Signals from the worker arrive on its own thread: there is no event loop here.
    from PySide6.QtCore import Qt
    runner.broken.connect(lambda msg, _d: (failed.append(msg), done.set()),
                          Qt.ConnectionType.DirectConnection)
    runner.start()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    print(f"Agent access is on at {address} (this computer only). Ctrl+C stops it.",
          flush=True)
    if not TokenStore(base_dir()).clients():
        print("No agent can sign in yet. Add one with: guitar-remover api add NAME")
    while not done.wait(0.5):  # short waits keep Ctrl+C working on Windows
        pass
    print("Stopping…", flush=True)
    service.stop()
    if not runner.stop():
        sys.stdout.flush()
        os._exit(0)  # stuck in a library call; unfinished jobs resume at the next start
    if failed:
        print(failed[0], file=sys.stderr)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    from ..app import identify
    from ..updater import attach_console
    attach_console()
    p = argparse.ArgumentParser(
        prog="guitar-remover api",
        description="Let your own agents send songs to this computer and collect the parts. "
                    "Off unless you run it here or switch it on in Settings.")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    c = sub.add_parser("setup", help="download the model if needed and add a first agent")
    c.add_argument("--name", default="My agent")
    c.add_argument("--save", metavar="FILE", help="write the token to a new private file")
    c = sub.add_parser("serve", help="run agent access without the window")
    c.add_argument("--port", type=int)
    c = sub.add_parser("add", help="add an agent and show its token once")
    c.add_argument("name")
    c.add_argument("--allow", default=",".join(SCOPES), metavar="LIST",
                   help=f"comma-separated permissions: {', '.join(SCOPES)} (default: all)")
    c.add_argument("--days", type=float, help="stop working after this many days")
    c.add_argument("--save", metavar="FILE", help="write the token to a new private file")
    sub.add_parser("agents", help="list the agents that can sign in")
    c = sub.add_parser("rotate", help="replace an agent's token")
    c.add_argument("agent", help="its name or id")
    c.add_argument("--save", metavar="FILE", help="write the token to a new private file")
    c = sub.add_parser("revoke", help="remove an agent, its jobs and its files")
    c.add_argument("agent", help="its name or id")
    sub.add_parser("tailscale", help="show how to share it with your own devices")
    a = p.parse_args(argv)

    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    identify(app)
    from ..settings import Settings
    settings = Settings()
    if a.cmd == "serve":
        return _serve(settings, a.port)
    if a.cmd == "tailscale":
        print(tailscale_help(settings.get("api_port")))
        return 0
    if getattr(a, "save", None) and Path(a.save).exists():
        print(f"{a.save} already exists. Choose a new file.", file=sys.stderr)
        return 1
    try:
        store = TokenStore(private_dir(base_dir()))
        if a.cmd == "setup":
            _download_model(settings)
            with _private_file(a.save) as fh:
                client, token = store.create(a.name)
                print(f"Added {client.name} ({client.id}).")
                _show_token(token, a.save, fh)
            print("\nStart it with 'guitar-remover api serve', or switch it on in the app under "
                  "Settings, Agents.")
        elif a.cmd == "add":
            with _private_file(a.save) as fh:
                client, token = store.create(a.name, a.allow.split(","), a.days)
                print(f"Added {client.name} ({client.id}).")
                _show_token(token, a.save, fh)
        elif a.cmd == "agents":
            for cl in store.clients():
                until = "" if cl.expires is None else (
                    "  expired" if cl.expired else
                    time.strftime("  until %Y-%m-%d", time.localtime(cl.expires)))
                print(f"{cl.id}  {cl.name}  [{', '.join(cl.scopes)}]{until}")
            if not store.clients():
                print("No agents yet. Add one with: guitar-remover api add NAME")
        elif a.cmd == "rotate":
            client = _find(store, a.agent)
            with _private_file(a.save) as fh:
                _show_token(store.rotate(client.id), a.save, fh)
        elif a.cmd == "revoke":
            client = _find(store, a.agent)
            store.revoke(client.id)
            print(f"{client.name} can't sign in any more. Its jobs and files are deleted "
                  "while agent access is running, or when it next starts.")
    except (ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
