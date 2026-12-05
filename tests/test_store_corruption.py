"""Corrupt and symlinked store files."""

import contextlib

import pytest

from app.core import atomic_io, history_store, ignore_store, settings_store

STORES = [
    (settings_store, settings_store.SettingsStore, '{"schema_version": 0, "disabled_managers": ["Keep"]}',
     lambda s: s.disabled_managers() == ["Keep"]),
    (ignore_store, ignore_store.IgnoreStore, '[{"manager": "DNF", "package": "keep"}]',
     lambda s: s.is_ignored("DNF", "keep")),
]


@pytest.mark.parametrize("module,cls,good,kept", STORES)
def test_invalid_utf8_is_quarantined_instead_of_crashing(tmp_path, module, cls, good, kept):
    path = tmp_path / "store.json"
    path.write_bytes(b"\xff\xfe garbage")
    cls(path)
    (moved,) = tmp_path.glob("store.json.corrupt-*")
    assert moved.read_bytes() == b"\xff\xfe garbage"


@pytest.mark.parametrize("module,cls,good,kept", STORES)
def test_file_replaced_before_the_lock_is_not_quarantined(tmp_path, monkeypatch, module, cls, good, kept):
    path = tmp_path / "store.json"
    path.write_text("{not json")

    @contextlib.contextmanager
    def other_process_saves_first(locked_path):
        path.write_text(good)
        with atomic_io.file_lock(locked_path):
            yield

    monkeypatch.setattr(module, "file_lock", other_process_saves_first)
    assert kept(cls(path))
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_symlink_and_target_share_one_lock(tmp_path):
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text("{}")
    link = tmp_path / "settings.json"
    link.symlink_to(target)
    for path in (link, target):
        with atomic_io.file_lock(path):
            pass
    assert [p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.lock")] == [
        "dotfiles/settings.json.lock"
    ]


def test_history_survives_invalid_utf8(tmp_path):
    path = tmp_path / "history.jsonl"
    path.write_bytes(b'\xff\xfe\n{"manager": "DNF", "packages": [], "success": true}\n')
    assert [r["manager"] for r in history_store.load_history(path)] == ["DNF"]
