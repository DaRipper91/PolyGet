import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.core.settings_store import SettingsStore

ROOT = Path(__file__).resolve().parents[1]


def test_settings_store_roundtrip(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)

    assert store.get("version_scan.strict_matching") is True
    assert store.get("missing.key", "default") == "default"

    store.set("version_scan.strict_matching", False)
    assert store.get("version_scan.strict_matching") is False

    # Persist across instances
    store2 = SettingsStore(path=test_file)
    assert store2.get("version_scan.strict_matching") is False


def test_settings_store_alias_map(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)

    store.set_alias("ripgrep", "Pacman", "ripgrep")
    store.set_alias("ripgrep", "NPM", "ripgrep-all")

    assert store.resolve_name("Pacman", "ripgrep") == "ripgrep"
    assert store.resolve_name("NPM", "ripgrep-all") == "ripgrep"
    assert store.reverse_resolve("ripgrep", "Pacman") == "ripgrep"

    store.remove_alias("ripgrep", "Pacman")
    assert store.reverse_resolve("ripgrep", "Pacman") is None
    assert store.resolve_name("Pacman", "ripgrep") == "ripgrep"


def test_settings_store_skip_version(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)

    store.skip_version("NPM", "lodash", "4.17.20")
    assert store.is_skipped("NPM", {"name": "lodash", "new": "4.17.20"})
    assert not store.is_skipped("NPM", {"name": "lodash", "new": "4.17.21"})
    assert store.skipped_version("NPM", "lodash") == "4.17.20"

    store.unskip_version("NPM", "lodash")
    assert store.is_skipped("NPM", {"name": "lodash", "new": "4.17.20"}) is False
    assert store.skipped_version("NPM", "lodash") is None


def test_settings_store_project_dirs(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)

    assert store.add_project_dir("/tmp/proj1") is True
    assert store.add_project_dir("/tmp/proj1") is False  # duplicate
    assert store.add_project_dir("/tmp/proj2") is True
    assert store.get_project_dirs() == ["/tmp/proj1", "/tmp/proj2"]

    assert store.remove_project_dir("/tmp/proj1") is True
    assert store.remove_project_dir("/tmp/proj1") is False  # not tracked
    assert store.get_project_dirs() == ["/tmp/proj2"]


def _settings_worker(path: str, tag: str, count: int) -> None:
    # A fresh store per call mirrors a CLI run next to a live GUI: the file is the only shared state.
    for i in range(count):
        SettingsStore(path=Path(path)).set_alias(f"{tag}-{i}", "NPM", f"{tag}-pkg{i}")


def _all_aliases(path: Path) -> set[str]:
    return set(json.loads(path.read_text(encoding="utf-8"))["alias_map"])


def test_settings_store_shared_instance_threads_lose_no_updates(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)

    def set_many(prefix: str) -> None:
        for i in range(25):
            store.set(f"{prefix}.{i}", i)

    threads = [threading.Thread(target=set_many, args=(f"t{n}",)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    raw = json.loads(test_file.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    for n in range(6):
        assert raw[f"t{n}"] == {str(i): i for i in range(25)}


def test_settings_store_processes_lose_no_aliases(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    code = (
        "import sys; from tests.test_settings_store import _settings_worker; "
        "_settings_worker(sys.argv[1], sys.argv[2], 20)"
    )
    tags = [f"p{i}" for i in range(4)]
    procs = [subprocess.Popen([sys.executable, "-c", code, str(test_file), t], cwd=ROOT,
                              env={**os.environ, "PYTHONPATH": str(ROOT)}) for t in tags]
    for p in procs:
        assert p.wait(60) == 0
    assert _all_aliases(test_file) == {f"{t}-{i}" for t in tags for i in range(20)}


def test_settings_store_stale_instance_does_not_revert_another_edit(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    a = SettingsStore(path=test_file)
    b = SettingsStore(path=test_file)  # loaded before `a` saved anything
    a.set("ui.theme", "latte")
    b.set("ui.accent", "red")
    fresh = SettingsStore(path=test_file)
    assert fresh.get("ui.theme") == "latte"
    assert fresh.get("ui.accent") == "red"


def test_settings_store_compound_mutators_do_not_use_stale_state(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    a = SettingsStore(path=test_file)
    b = SettingsStore(path=test_file)
    a.set_manager_enabled("Snap", False)
    b.set_manager_enabled("Flatpak", False)
    a.add_project_dir("/tmp/one")
    b.add_project_dir("/tmp/two")
    fresh = SettingsStore(path=test_file)
    assert fresh.disabled_managers() == ["Flatpak", "Snap"]
    assert fresh.get_project_dirs() == ["/tmp/one", "/tmp/two"]


def test_settings_store_corrupt_file_is_quarantined_and_aliases_survive_on_disk(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    test_file.write_text('{"schema_version": 2, "alias_map": {"a": {"NPM": "x"}', encoding="utf-8")
    store = SettingsStore(path=test_file)
    backups = list(tmp_path.glob("settings.json.corrupt-*"))
    assert len(backups) == 1
    store.set("ui.compact_mode", True)  # must not wipe the only copy of the aliases
    assert '"alias_map": {"a"' in backups[0].read_text(encoding="utf-8")
    assert store.get("ui.compact_mode") is True


def test_settings_store_non_object_json_is_treated_as_corrupt(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    test_file.write_text("[1, 2, 3]", encoding="utf-8")
    store = SettingsStore(path=test_file)
    assert store.get("version_scan.strict_matching") is True
    assert len(list(tmp_path.glob("settings.json.corrupt-*"))) == 1


def test_settings_store_noop_mutation_does_not_rewrite_the_file(tmp_path: Path):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)
    store.set("ui.theme", "latte")
    mtime = test_file.stat().st_mtime_ns
    store.remove_alias("never-existed")
    store.unskip_version("NPM", "nothing")
    assert test_file.stat().st_mtime_ns == mtime


def test_settings_store_failed_replace_leaves_the_original_untouched(tmp_path: Path, monkeypatch):
    test_file = tmp_path / "settings.json"
    store = SettingsStore(path=test_file)
    store.set("ui.theme", "latte")
    before = test_file.read_text(encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("app.core.atomic_io.os.replace", boom)
    with pytest.raises(OSError):
        store.set("ui.theme", "mocha")
    monkeypatch.undo()
    assert test_file.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob(".settings.json.*.tmp"))
