"""Persisted per-package ignore list, keyed by manager name + package name."""

import json
import threading
from pathlib import Path

from app.core.atomic_io import atomic_write_text, file_lock, quarantine_corrupt

_IGNORE_PATH = Path.home() / ".config" / "polyget" / "ignored_packages.json"

# In-process guard on top of the cross-process file lock in atomic_io, so concurrent GUI + CLI
# (or two GUI instances) can't interleave writes or lose updates.
_save_lock = threading.Lock()


class IgnoreStore:
    """Simple JSON-backed set of (manager_name, package_name) pairs to exclude from auto-select."""

    def __init__(self, path: Path = _IGNORE_PATH) -> None:
        self._path = path
        self._entries: set[tuple[str, str]] = self._load()

    def _load(self, strict: bool = False, locked: bool = False) -> set[tuple[str, str]]:
        """Read the file. A missing file is empty; a corrupt one is quarantined, never read as empty
        in place. ``strict`` lets I/O errors propagate so a mutation can't overwrite what it couldn't read.
        ``locked`` says the caller holds the file lock; without it a corrupt file is re-read under the
        lock first, so a good file another process has just written is never moved aside."""
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return set()
        except OSError:
            if strict:
                raise
            return set()
        try:
            return {(item["manager"], item["package"]) for item in json.loads(raw.decode("utf-8"))}
        except (ValueError, KeyError, TypeError) as e:
            if locked:
                quarantine_corrupt(self._path, e)
                return set()
        try:
            with file_lock(self._path):
                return self._load(strict, locked=True)
        except OSError:
            if strict:
                raise
            return set()

    def _write(self) -> None:
        payload = [{"manager": m, "package": p} for m, p in sorted(self._entries)]
        atomic_write_text(self._path, json.dumps(payload, indent=2))

    def _save(self) -> None:
        with file_lock(self._path), _save_lock:
            self._write()

    def _mutate(self, change) -> None:
        """Re-read the file under the lock, apply ``change`` to the fresh set, and write it back."""
        with file_lock(self._path), _save_lock:
            self._entries = self._load(strict=True, locked=True)
            change(self._entries)
            self._write()

    def is_ignored(self, manager_name: str, package_name: str) -> bool:
        return (manager_name, package_name) in self._entries

    def add(self, manager_name: str, package_name: str) -> None:
        self._mutate(lambda entries: entries.add((manager_name, package_name)))

    def remove(self, manager_name: str, package_name: str) -> None:
        self._mutate(lambda entries: entries.discard((manager_name, package_name)))

    def all_entries(self) -> list[tuple[str, str]]:
        return sorted(self._entries)
