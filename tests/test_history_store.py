import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from app.core.history_store import record_removal, record_upgrade, load_history

ROOT = Path(__file__).resolve().parents[1]


def test_history_store_roundtrip(tmp_path: Path):
    test_file = tmp_path / "history.jsonl"

    record_upgrade("NPM", ["lodash", "express"], True, path=test_file)
    record_upgrade("Pacman", ["firefox"], False, not_upgraded=["firefox"], path=test_file)
    record_upgrade("Flatpak", ["org.gnome.Calculator"], True, path=test_file)

    records = load_history(path=test_file)
    assert len(records) == 3

    assert records[0]["manager"] == "Flatpak"
    assert records[0]["packages"] == ["org.gnome.Calculator"]
    assert records[0]["success"] is True

    assert records[1]["manager"] == "Pacman"
    assert records[1]["packages"] == ["firefox"]
    assert records[1]["success"] is False
    assert records[1]["not_upgraded"] == ["firefox"]

    assert records[2]["manager"] == "NPM"
    assert records[2]["packages"] == ["lodash", "express"]
    assert records[2]["success"] is True

    # File must still be valid JSONL: one valid JSON object per line.
    lines = test_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for line in lines:
        json.loads(line)


def test_history_store_empty_when_no_file(tmp_path: Path):
    test_file = tmp_path / "history.jsonl"
    assert not test_file.exists()
    assert load_history(path=test_file) == []


def _history_worker(path: str, tag: str, count: int, removals: bool) -> None:
    for i in range(count):
        # Large payloads make an interleaved (non-atomic) append visible.
        packages = [f"{tag}-pkg{i}-{n}" for n in range(200)]
        if removals and i % 2:
            record_removal(tag, packages, True, path=Path(path))
        else:
            record_upgrade(tag, packages, True, path=Path(path))


def _assert_intact(path: Path, tags: list[str], per_tag: int) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(tags) * per_tag
    records = [json.loads(line) for line in lines]  # raises on any torn line
    for tag in tags:
        assert sum(1 for r in records if r["manager"] == tag) == per_tag
    assert all(len(r["packages"]) == 200 for r in records)


def test_history_store_threads_do_not_interleave_or_lose_records(tmp_path: Path):
    """Real threads contending on record_upgrade() and record_removal()."""
    test_file = tmp_path / "history.jsonl"
    tags = [f"t{i}" for i in range(8)]
    threads = [threading.Thread(target=_history_worker, args=(str(test_file), t, 50, True)) for t in tags]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    _assert_intact(test_file, tags, 50)


def test_history_store_processes_do_not_interleave_or_lose_records(tmp_path: Path):
    """The cross-process guarantee comes from O_APPEND single-write, not the threading.Lock."""
    test_file = tmp_path / "history.jsonl"
    code = (
        "import sys; from pathlib import Path; from tests.test_history_store import _history_worker; "
        "_history_worker(sys.argv[1], sys.argv[2], 50, True)"
    )
    tags = [f"p{i}" for i in range(4)]
    procs = [subprocess.Popen([sys.executable, "-c", code, str(test_file), t], cwd=ROOT,
                              env={**os.environ, "PYTHONPATH": str(ROOT)}) for t in tags]
    for p in procs:
        assert p.wait(60) == 0
    _assert_intact(test_file, tags, 50)


def test_unverified_runs_are_recorded_as_unverified(tmp_path: Path):
    test_file = tmp_path / "history.jsonl"
    record_upgrade("Pipx", ["a"], True, path=test_file, verified=False)
    record_removal("Pipx", ["b"], True, path=test_file, verified=False)
    record_upgrade("Pipx", ["c"], True, path=test_file)
    verified = {r["packages"][0]: r["verified"] for r in load_history(path=test_file)}
    assert verified == {"a": False, "b": False, "c": True}


def test_removals_are_logged_with_their_action(tmp_path: Path):
    test_file = tmp_path / "history.jsonl"
    record_upgrade("Cargo", ["satty"], True, path=test_file)
    record_removal("Pacman", ["ripgrep"], True, path=test_file, not_removed=["ripgrep"])
    removal, upgrade = load_history(path=test_file)
    assert removal["action"] == "remove" and removal["success"] is False
    assert removal["not_removed"] == ["ripgrep"]
    # Entries written before removals existed carry no action; they read back as upgrades.
    assert upgrade["action"] == "upgrade"
