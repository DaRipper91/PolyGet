"""Crash-safe, multi-process-safe file helpers for PolyGet's small JSON stores.

Writers replace the whole file atomically so a concurrent reader never sees a torn file, and
read-modify-write cycles run under an ``flock`` on a sibling lock file so two processes (a GUI
and a CLI run, say) cannot overwrite each other's edits. Linux-only by design; flock behaviour
on network filesystems (sshfs/NFS) has not been tested.
"""

import fcntl
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file in the same directory and ``os.replace``.

    A symlinked ``path`` is resolved first: replacing the link itself would turn it into a regular
    file and leave its target (a dotfiles checkout, say) stale."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive cross-process (and cross-thread) lock for ``path``'s read-modify-write.

    The lock belongs to the resolved file, so a symlink and its target share it. Not reentrant."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def quarantine_corrupt(path: Path, reason: object) -> Path | None:
    """Move an unparseable file aside so the next save cannot destroy the only copy of it.

    For a symlink the target is moved, so the link stays and the next save recreates the target."""
    path = Path(os.path.realpath(path))
    target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    n = 0
    while target.exists():
        n += 1
        target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}-{n}")
    try:
        os.replace(path, target)
    except FileNotFoundError:
        return None  # another process already moved it
    logger.error("%s is unreadable (%s); moved to %s and starting from defaults", path, reason, target)
    return target
