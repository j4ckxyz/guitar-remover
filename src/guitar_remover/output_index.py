"""Remembers which song each set of saved files came from, so two different songs
with the same name ("01 Intro.mp3" on two albums) don't overwrite each other."""
from __future__ import annotations

import json
import os
from pathlib import Path

LIMIT = 5000  # entries kept, newest last


def default_path() -> Path:
    from PySide6.QtCore import QStandardPaths
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    return Path(base or Path.home() / ".guitar-remover") / "outputs.json"


class OutputIndex:
    def __init__(self, path: Path | None = None):
        self.path = path or default_path()

    def _load(self) -> dict[str, list[str]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def claim(self, folder: Path, song: str, src: Path, content: str,
              per_song: bool) -> str:
        """The name to save ``src`` under: ``song``, or "song (2)" if that name is
        taken by another song. Saving the same song again reuses its name, even after
        the file was edited in place or moved."""
        index = self._load()
        me = [os.path.abspath(src), content]
        n = 1
        while True:
            name = song if n == 1 else f"{song} ({n})"
            key = os.path.abspath(folder / name).casefold()
            owner = index.get(key)
            if owner and (owner[0] == me[0] or owner[1] == me[1]):
                break
            taken = _has_files(folder / name if per_song else folder, name, per_song)
            # Files from before this index existed are taken to be this song's.
            if not taken or (owner is None and n == 1):
                break
            n += 1
        index.pop(key, None)
        index[key] = me
        self._save(dict(list(index.items())[-LIMIT:]))
        return name

    def _save(self, index: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass  # only costs the protection, never the song


def _has_files(folder: Path, song: str, per_song: bool) -> bool:
    # Without a folder per song, "Stems" is shared by every song and proves nothing.
    try:
        return any(f.startswith(f"{song} - ") or (per_song and f == "Stems")
                   for f in os.listdir(folder))
    except OSError:
        return False
