"""Access tokens for agents, one per client. Only a hash is stored, so the file can't
be used to sign in, and a lost token can only be replaced, never looked up."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import private_dir, write_private

SCOPES = {
    "submit": "send songs, cancel and delete its own jobs",
    "status": "see its own jobs",
    "download": "download its own results",
}
_FORMAT = re.compile(r"gr_([0-9a-f]{12})_([A-Za-z0-9_-]{43})")


@dataclass
class Client:
    id: str
    name: str
    hash: str
    scopes: list[str] = field(default_factory=lambda: list(SCOPES))
    created: float = 0.0
    expires: float | None = None

    @property
    def expired(self) -> bool:
        return self.expires is not None and time.time() >= self.expires


def _digest(secret: str) -> str:
    # The secret is 256 random bits, so a plain hash can't be guessed backwards.
    return hashlib.sha256(secret.encode()).hexdigest()


class TokenStore:
    """clients.json. Re-read whenever it changes, so revoking from the command line or
    the app takes effect on a running server at the next request."""

    def __init__(self, folder: Path):
        self.folder = private_dir(folder)
        self.path = folder / "clients.json"
        self._lock = threading.RLock()
        self._stamp: tuple | None = None
        self._clients: dict[str, Client] = {}
        self.readable = True  # False: nobody can sign in, but nothing was taken away either

    @contextlib.contextmanager
    def _editing(self):
        """One change at a time, across processes: a revoke must never be undone by
        somebody else saving an older copy of the list."""
        from PySide6.QtCore import QLockFile
        lock = QLockFile(str(self.folder / "clients.lock"))
        with self._lock:
            if not lock.tryLock(5000):
                raise OSError("Another program is changing the list of agents. Try again.")
            try:
                if self.path.exists():  # never save over a list that can't be read
                    json.loads(self.path.read_text(encoding="utf-8"))["clients"]
                yield
            finally:
                lock.unlock()

    def _load(self) -> dict[str, Client]:
        with self._lock:
            try:
                st = self.path.stat()
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
                if stamp != self._stamp:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    self._clients = {c["id"]: Client(**c) for c in raw["clients"]}
                    self._stamp = stamp
                self.readable = True
            except FileNotFoundError:
                self._clients, self._stamp, self.readable = {}, None, True
            except (OSError, ValueError, KeyError, TypeError):
                self._clients, self._stamp = {}, None  # let nobody in
                self.readable = False
            return dict(self._clients)

    def _save(self, clients: dict[str, Client]) -> None:
        write_private(self.path, json.dumps({"clients": [asdict(c) for c in clients.values()]},
                                            indent=1))
        self._stamp = None

    # -- managing clients -----------------------------------------------------
    def clients(self) -> list[Client]:
        return sorted(self._load().values(), key=lambda c: c.created)

    def get(self, client_id: str) -> Client | None:
        return self._load().get(client_id)

    def create(self, name: str, scopes: list[str] | None = None,
               days: float | None = None) -> tuple[Client, str]:
        """A new client and its token, which is never available again."""
        name = "".join(ch for ch in name if ch.isprintable()).strip()[:60]
        if not name:
            raise ValueError("Give the agent a name.")
        scopes = list(scopes) if scopes is not None else list(SCOPES)
        if not scopes or set(scopes) - set(SCOPES):
            raise ValueError(f"Permissions can be: {', '.join(SCOPES)}.")
        if days is not None and not 0 < days < 36500:
            raise ValueError("The number of days must be more than 0.")
        secret = secrets.token_urlsafe(32)
        client = Client(secrets.token_hex(6), name, _digest(secret), scopes, time.time(),
                        time.time() + days * 86400 if days is not None else None)
        with self._editing():
            self._save({**self._load(), client.id: client})
        return client, f"gr_{client.id}_{secret}"

    def rotate(self, client_id: str) -> str:
        """A new token for the same client. The old one stops working at once."""
        with self._editing():
            clients = self._load()
            client = clients[client_id]
            secret = secrets.token_urlsafe(32)
            life = client.expires - client.created if client.expires else None
            clients[client_id] = Client(client.id, client.name, _digest(secret), client.scopes,
                                        time.time(), time.time() + life if life else None)
            self._save(clients)
        return f"gr_{client_id}_{secret}"

    def revoke(self, client_id: str) -> None:
        with self._editing():
            clients = self._load()
            del clients[client_id]
            self._save(clients)

    # -- signing in -------------------------------------------------------------
    def check(self, token: str) -> Client | None:
        m = _FORMAT.fullmatch(token)
        client = self._load().get(m[1]) if m else None
        # Compare something either way, so timing doesn't tell which client ids exist.
        expected = client.hash if client else "0" * 64
        ok = hmac.compare_digest(_digest(m[2] if m else ""), expected)
        return client if ok and client and not client.expired else None
