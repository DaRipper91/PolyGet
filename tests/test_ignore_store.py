import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.core.ignore_store import IgnoreStore

ROOT = Path(__file__).resolve().parents[1]


def test_ignore_store_roundtrip(tmp_path: Path):
    test_file = tmp_path / "ignored.json"
    store = IgnoreStore(path=test_file)
    assert not store.is_ignored("Cargo", "satty")

    store.add("Cargo", "satty")
    assert store.is_ignored("Cargo", "satty")

    store2 = IgnoreStore(path=test_file)
    assert store2.is_ignored("Cargo", "satty")

    store2.remove("Cargo", "satty")
    assert not store2.is_ignored("Cargo", "satty")


def _ignore_worker(path: str, tag: str, count: int) -> None:
    # Each call builds a fresh store, as the GUI/CLI do, so the file is the only shared state.
    for i in range(count):
        IgnoreStore(path=Path(path)).add(tag, f"pkg{i}")


def _entries(path: Path) -> set[tuple[str, str]]:
    return {(item["manager"], item["package"]) for item in json.loads(path.read_text(encoding="utf-8"))}


def test_ignore_store_threads_lose_no_entries(tmp_path: Path):
    test_file = tmp_path / "ignored.json"
    tags = [f"t{i}" for i in range(6)]
    threads = [threading.Thread(target=_ignore_worker, args=(str(test_file), t, 25)) for t in tags]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert _entries(test_file) == {(t, f"pkg{i}") for t in tags for i in range(25)}


def test_ignore_store_processes_lose_no_entries(tmp_path: Path):
    test_file = tmp_path / "ignored.json"
    code = (
        "import sys; from tests.test_ignore_store import _ignore_worker; "
        "_ignore_worker(sys.argv[1], sys.argv[2], 25)"
    )
    tags = [f"p{i}" for i in range(4)]
    procs = [subprocess.Popen([sys.executable, "-c", code, str(test_file), t], cwd=ROOT,
                              env={**os.environ, "PYTHONPATH": str(ROOT)}) for t in tags]
    for p in procs:
        assert p.wait(60) == 0
    assert _entries(test_file) == {(t, f"pkg{i}") for t in tags for i in range(25)}


def test_ignore_store_add_remove_mix_keeps_the_right_entries(tmp_path: Path):
    test_file = tmp_path / "ignored.json"
    store = IgnoreStore(path=test_file)
    for i in range(10):
        store.add("m", f"pkg{i}")
    for i in range(0, 10, 2):
        store.remove("m", f"pkg{i}")
    assert _entries(test_file) == {("m", f"pkg{i}") for i in range(1, 10, 2)}


def test_two_stale_instances_both_survive(tmp_path: Path):
    test_file = tmp_path / "ignored.json"
    a = IgnoreStore(path=test_file)
    b = IgnoreStore(path=test_file)  # loaded before `a` wrote anything
    a.add("Cargo", "one")
    b.add("Cargo", "two")
    assert _entries(test_file) == {("Cargo", "one"), ("Cargo", "two")}
    assert b.is_ignored("Cargo", "one")


def test_corrupt_file_is_quarantined_not_treated_as_empty_in_place(tmp_path: Path):
    test_file = tmp_path / "ignored.json"
    test_file.write_text('[{"manager": "Cargo", "pack', encoding="utf-8")  # truncated mid-write
    store = IgnoreStore(path=test_file)
    assert store.all_entries() == []
    backups = list(tmp_path.glob("ignored.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8").startswith('[{"manager": "Cargo", "pack')
    store.add("Cargo", "satty")  # the next save must not destroy the only copy
    assert backups[0].exists()
    assert _entries(test_file) == {("Cargo", "satty")}


def test_failed_replace_leaves_the_original_untouched(tmp_path: Path, monkeypatch):
    test_file = tmp_path / "ignored.json"
    store = IgnoreStore(path=test_file)
    store.add("Cargo", "keep")
    before = test_file.read_text(encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("app.core.atomic_io.os.replace", boom)
    with pytest.raises(OSError):
        store.add("Cargo", "lost")
    monkeypatch.undo()
    assert test_file.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob(".ignored.json.*.tmp"))  # temp file cleaned up
