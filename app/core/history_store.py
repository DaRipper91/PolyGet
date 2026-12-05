"""Append-only JSON Lines log of upgrade and removal attempts."""

import json
import threading
import time
from pathlib import Path
from typing import Any

_HISTORY_PATH = Path.home() / ".local" / "share" / "polyget" / "history.jsonl"

# In-process guard only. Cross-process safety comes from opening in append mode and emitting each
# record in a single write(), which POSIX appends atomically; a threading.Lock cannot span processes.
_save_lock = threading.Lock()


def _append(path: Path, entry: dict[str, Any]) -> None:
    line = json.dumps(entry) + "\n"
    with _save_lock:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)


def record_upgrade(
    manager_name: str,
    packages: list[str],
    success: bool,
    path: Path = _HISTORY_PATH,
    not_upgraded: list[str] | None = None,
    verified: bool = True,
) -> None:
    """Log one upgrade run. `not_upgraded` lists packages still outdated after a run that
    exited 0; any such package makes the run a failure, since the tool claimed success.
    `verified` is False when the post-upgrade re-check could not run, so a success bit that
    rests only on the exit code is not presented as confirmed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": time.time(),
        "manager": manager_name,
        "packages": packages,
        "success": success and not not_upgraded,
        "verified": verified,  # True when the success bit reflects a post-upgrade re-check
    }
    if not_upgraded:
        entry["not_upgraded"] = not_upgraded
    _append(path, entry)


def record_removal(
    manager_name: str,
    packages: list[str],
    success: bool,
    path: Path = _HISTORY_PATH,
    not_removed: list[str] | None = None,
    verified: bool = True,
) -> None:
    """Log one removal run. `not_removed` lists packages still installed after a run that exited 0."""
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": time.time(),
        "action": "remove",
        "manager": manager_name,
        "packages": packages,
        "success": success and not not_removed,
        "verified": verified,
    }
    if not_removed:
        entry["not_removed"] = not_removed
    _append(path, entry)


def load_history(path: Path = _HISTORY_PATH, limit: int = 200) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    records = []
    for line in lines:
        try:
            rec = json.loads(line)
            # Old entries (before upgrade verification) lack the "verified" field;
            # mark them as unverified so the UI can distinguish them from entries
            # whose success bit reflects a post-upgrade re-check.
            if "verified" not in rec:
                rec["verified"] = False
            # Entries from before removals were logged are all upgrades.
            rec.setdefault("action", "upgrade")
            records.append(rec)
        except json.JSONDecodeError:
            continue
    return list(reversed(records))
