from pathlib import Path

from app.core.atomic_io import atomic_write_text, quarantine_corrupt


def test_write_through_a_symlink_keeps_the_link_and_updates_the_target(tmp_path: Path):
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("old")
    link = tmp_path / "settings.json"
    link.symlink_to(real)

    atomic_write_text(link, "new")

    assert link.is_symlink()
    assert real.read_text() == "new"


def test_quarantine_through_a_symlink_moves_the_target_not_the_link(tmp_path: Path):
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("{truncated")
    link = tmp_path / "settings.json"
    link.symlink_to(real)

    moved = quarantine_corrupt(link, "bad json")
    atomic_write_text(link, "fresh")

    assert moved is not None and moved.parent == real.parent
    assert moved.read_text() == "{truncated"
    assert link.is_symlink()
    assert real.read_text() == "fresh"
