import argparse
import json
import sys
import threading

import pytest

import app.cli as cli
import app.core.history_store as history_store
import app.core.ignore_store as ignore_store
import app.core.settings_store as settings_store
from app.core.manager import PackageManager


class FakeManager(PackageManager):
    name = "Fake"
    category = "Language/Dev"

    def __init__(self, updates=None, fail=False, sync_cmd=None):
        self._updates = updates or []
        self._fail = fail
        self._sync_cmd = sync_cmd

    def is_available(self):
        return True

    async def check_updates(self):
        if self._fail:
            raise RuntimeError("registry unreachable")
        return list(self._updates)

    def get_upgrade_command(self, packages=None):
        return ["fake", "upgrade"] + list(packages or [])

    def get_install_command(self, package):
        return ["fake", "install", package]

    def get_sync_command(self):
        return self._sync_cmd


class OtherManager(FakeManager):
    name = "Other"


@pytest.fixture
def managers(monkeypatch, tmp_path):
    """Swap driver discovery for fakes and point both stores at a temp dir."""
    fake = FakeManager(updates=[
        {"name": "alpha", "current": "1.0", "new": "2.0"},
        {"name": "beta", "current": "1.0", "new": "1.1"},
    ])
    other = OtherManager(fail=True)
    pool = [fake, other]
    monkeypatch.setattr(cli, "discover_managers", lambda: pool)
    monkeypatch.setattr(cli, "get_all_managers", lambda: pool)

    ignore_path = tmp_path / "ignored.json"
    history_path = tmp_path / "history.jsonl"
    orig_ignore_init = ignore_store.IgnoreStore.__init__
    monkeypatch.setattr(
        ignore_store.IgnoreStore, "__init__",
        lambda self, path=ignore_path: orig_ignore_init(self, path),
    )
    orig_record = history_store.record_upgrade
    monkeypatch.setattr(
        history_store, "record_upgrade",
        lambda m, p, s, path=history_path, not_upgraded=None, verified=True: orig_record(
            m, p, s, path, not_upgraded, verified),
    )
    monkeypatch.setattr(
        settings_store, "_settings_instance", settings_store.SettingsStore(tmp_path / "settings.json")
    )
    return {"fake": fake, "other": other, "history": history_path, "ignore": ignore_path}


def run_json(capsys, *argv):
    code = cli.main(["--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_outdated_reports_updates_and_per_manager_errors(managers, capsys):
    code, data = run_json(capsys, "outdated")
    assert code == cli.EXIT_FAILED
    assert [u["name"] for u in data["updates"]] == ["alpha", "beta"]
    assert data["managers"]["Fake"] == {"ok": True, "count": 2}
    assert data["managers"]["Other"]["ok"] is False
    assert "registry unreachable" in data["managers"]["Other"]["error"]


def test_json_flag_accepted_after_subcommand(managers, capsys):
    code = cli.main(["outdated", "-m", "fake", "--json"])
    assert code == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out)["managers"] == {"Fake": {"ok": True, "count": 2}}


def test_unknown_manager_is_usage_error(managers, capsys):
    code = cli.main(["--json", "outdated", "-m", "nope"])
    assert code == cli.EXIT_USAGE
    assert "unknown" in json.loads(capsys.readouterr().out)["error"]


def test_upgrade_without_yes_only_plans(managers, capsys, monkeypatch):
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: ran.append(a))
    code, data = run_json(capsys, "upgrade", "-m", "fake")
    assert code == cli.EXIT_OK
    assert ran == []
    assert data["executed"] is False
    assert data["steps"][0]["command"] == ["fake", "upgrade", "alpha", "beta"]


def test_upgrade_skips_ignored_packages(managers, capsys):
    cli.main(["ignore", "add", "fake", "beta"])
    capsys.readouterr()
    _, data = run_json(capsys, "upgrade", "-m", "fake")
    assert data["steps"][0]["packages"] == ["alpha"]


def test_upgrade_with_yes_executes_and_records_history(managers, capsys, monkeypatch):
    class Done:
        returncode = 0

    calls = []

    def fake_run(cmd, **k):
        calls.append(cmd)
        managers["fake"]._updates = [u for u in managers["fake"]._updates if u["name"] != "alpha"]
        return Done()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    code, data = run_json(capsys, "upgrade", "-m", "fake", "alpha", "--yes")
    assert code == cli.EXIT_OK
    assert calls == [["fake", "upgrade", "alpha"]]
    assert data["steps"][0]["success"] is True
    entry = json.loads(managers["history"].read_text().splitlines()[0])
    assert entry["manager"] == "Fake" and entry["packages"] == ["alpha"] and entry["success"]


def test_upgrade_that_exits_0_but_changes_nothing_is_a_failure(managers, capsys, monkeypatch):
    """dnf's vendor-change skip (and similar) exit 0 without upgrading: re-check, don't trust."""
    class Done:
        returncode = 0

    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: Done())
    code, data = run_json(capsys, "upgrade", "-m", "fake", "alpha", "--yes")
    assert code == cli.EXIT_FAILED
    assert data["steps"][0]["not_upgraded"] == ["alpha"]
    entry = json.loads(managers["history"].read_text().splitlines()[0])
    assert entry["success"] is False and entry["not_upgraded"] == ["alpha"]


def test_disabled_manager_left_out_unless_named(managers, capsys):
    settings_store.get_settings().set_manager_enabled("Other", False)
    code, data = run_json(capsys, "outdated")
    assert "Other" not in data["managers"] and code == cli.EXIT_OK
    code, data = run_json(capsys, "outdated", "-m", "other")
    assert "Other" in data["managers"]


def test_skipped_version_hidden_until_a_newer_one_appears(managers, capsys):
    settings_store.get_settings().skip_version("Fake", "alpha", "2.0")
    _, data = run_json(capsys, "outdated", "-m", "fake")
    assert [u["name"] for u in data["updates"]] == ["beta"]
    managers["fake"]._updates[0]["new"] = "2.1"
    _, data = run_json(capsys, "outdated", "-m", "fake")
    assert [u["name"] for u in data["updates"]] == ["alpha", "beta"]


def test_failed_command_returns_failure(managers, capsys, monkeypatch):
    class Failed:
        returncode = 3

    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: Failed())
    code, data = run_json(capsys, "install", "-m", "fake", "pkg", "-y")
    assert code == cli.EXIT_FAILED
    assert data["steps"][0]["returncode"] == 3


def test_upgrade_packages_require_single_manager(managers, capsys):
    assert cli.main(["upgrade", "alpha"]) == cli.EXIT_USAGE


def test_sync_skips_managers_without_sync_command(managers, capsys):
    managers["fake"]._sync_cmd = ["fake", "refresh"]
    _, data = run_json(capsys, "sync")
    assert data["steps"] == [{"manager": "Fake", "command": ["fake", "refresh"]}]


def test_main_routes_subcommands_to_cli(monkeypatch):
    import app.main

    seen = {}
    monkeypatch.setattr(sys, "argv", ["run.py", "managers", "--json"])
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault("argv", argv) and 0)
    app.main.main()
    assert seen["argv"] == ["managers", "--json"]


def test_pacman_upgrade_plan_is_a_full_upgrade_not_a_partial_sync(managers, capsys, monkeypatch):
    from app.core.drivers.pacman import PacmanManager

    class OutdatedPacman(PacmanManager):
        def is_available(self):
            return True

        async def check_updates(self):
            return [{"name": "linux", "current": "6.1", "new": "6.2"}]

    pool = [OutdatedPacman()]
    monkeypatch.setattr(cli, "discover_managers", lambda: pool)
    monkeypatch.setattr(cli, "get_all_managers", lambda: pool)
    code, data = run_json(capsys, "upgrade", "-m", "pacman")
    assert code == cli.EXIT_OK
    command = data["steps"][0]["command"]
    assert "-Syu" in command and "-Sy" not in command
    assert "linux" not in command


NO_AGENT = (127, "Error creating textual authentication agent: Error opening current controlling "
                 "terminal for the process (`/dev/tty'): No such device or address\n")
CANCELLED = (127, "Error executing command as another user: Not authorized\n\n"
                  "This incident has been reported.\n")
NEEDS_PASSWORD = (1, "sudo: a password is required\n")
PACMAN = ["pkexec", "pacman", "-S", "--noconfirm", "pkg"]


@pytest.fixture
def privileged(monkeypatch):
    """Script the results of successive privileged runs and record what was executed."""
    state = {"results": [], "calls": [], "forgot": 0, "forget_ok": True, "saved": "secret123", "tty": False}

    def fake_run(cmd, args, input_bytes=None):
        state["calls"].append((cmd, input_bytes))
        return state["results"].pop(0)

    def forget():
        state["forgot"] += 1
        return state["forget_ok"]

    monkeypatch.setattr(cli, "_run_capturing", fake_run)
    monkeypatch.setattr("app.core.sudo_secret.load", lambda: state["saved"])
    monkeypatch.setattr("app.core.sudo_secret.forget", forget)
    monkeypatch.setattr(cli.sys, "stdin", type("In", (), {"isatty": lambda self: state["tty"]})())
    return state


def run_privileged(cmd=PACMAN):
    return cli._run_command(list(cmd), argparse.Namespace(json=False))


@pytest.mark.parametrize("result", [
    (0, ""),
    CANCELLED,
    (1, "error: target not found: pkg\n"),
    (1, "error: server said: not authorized\n"),  # the command's own failure, not pkexec's
    (126, "Error executing command as another user: Request dismissed\n"),
])
def test_pkexec_result_is_final_unless_there_is_no_agent(privileged, result):
    privileged["results"] = [result]
    assert run_privileged() == result[0]
    assert privileged["calls"] == [(PACMAN, None)]


PREFLIGHT = ["sudo", "-n", "-v"]
VALIDATE = ["sudo", "-S", "-p", "", "-v"]
UNATTENDED = ["sudo", "-n", *PACMAN[1:]]
INTERACTIVE = ["sudo", *PACMAN[1:]]
REJECTED = (1, "sudo: 1 incorrect password attempt\n")


def commands(state):
    return [cmd for cmd, _ in state["calls"]]


def test_cached_or_nopasswd_sudo_never_reads_the_keyring(privileged, monkeypatch):
    monkeypatch.setattr("app.core.sudo_secret.load", lambda: pytest.fail("keyring was read"))
    privileged["results"] = [NO_AGENT, (0, ""), (0, "")]
    assert run_privileged() == 0
    assert commands(privileged) == [PACMAN, PREFLIGHT, UNATTENDED]
    assert all(data is None for _, data in privileged["calls"])


def test_saved_password_only_reaches_sudo_validate(privileged):
    privileged["results"] = [NO_AGENT, NEEDS_PASSWORD, (0, ""), (0, "")]
    assert run_privileged() == 0
    assert commands(privileged) == [PACMAN, PREFLIGHT, VALIDATE, UNATTENDED]
    assert [data for _, data in privileged["calls"]] == [None, None, b"secret123\n", None]


@pytest.mark.parametrize("tty,final", [(False, UNATTENDED), (True, INTERACTIVE)])
@pytest.mark.parametrize("output", [
    "sudo: a password is required\n",  # e.g. a package script calling sudo itself
    "error: target not found: pkg\n",
])
def test_command_runs_once_whatever_it_prints(privileged, tty, final, output):
    privileged["tty"] = tty
    privileged["results"] = [NO_AGENT, (0, ""), (1, output)]
    assert run_privileged() == 1
    assert commands(privileged) == [PACMAN, PREFLIGHT, final]


@pytest.mark.parametrize("removed,message", [(True, "removed it from"), (False, "could not be removed")])
def test_rejected_saved_password_is_forgotten_and_reported_truthfully(privileged, capsys, removed, message):
    privileged["forget_ok"] = removed
    privileged["results"] = [NO_AGENT, NEEDS_PASSWORD, REJECTED, NEEDS_PASSWORD]
    assert run_privileged() == 1
    assert privileged["forgot"] == 1
    assert commands(privileged) == [PACMAN, PREFLIGHT, VALIDATE, UNATTENDED]
    assert message in capsys.readouterr().err


def test_validation_failing_for_another_reason_keeps_the_password(privileged):
    privileged["results"] = [NO_AGENT, NEEDS_PASSWORD, (1, "sudo: unable to open audit system\n"), (1, "")]
    assert run_privileged() == 1
    assert privileged["forgot"] == 0


@pytest.mark.parametrize("tty,final", [(False, UNATTENDED), (True, INTERACTIVE)])
def test_without_saved_password_the_command_runs_once(privileged, tty, final):
    privileged.update(saved=None, tty=tty)
    privileged["results"] = [NO_AGENT, NEEDS_PASSWORD, (0, "")]
    assert run_privileged() == 0
    assert commands(privileged) == [PACMAN, PREFLIGHT, final]


def test_unanswered_keyring_prompt_does_not_hang_the_run(privileged, monkeypatch, capsys):
    release = threading.Event()
    monkeypatch.setattr(cli, "_KEYRING_TIMEOUT", 0.05)
    monkeypatch.setattr("app.core.sudo_secret.load", lambda: release.wait(10) and "secret123")
    privileged["results"] = [NO_AGENT, NEEDS_PASSWORD, (1, "sudo: a password is required\n")]
    try:
        assert run_privileged() == 1
    finally:
        release.set()
    assert commands(privileged) == [PACMAN, PREFLIGHT, UNATTENDED]
    assert all(data is None for _, data in privileged["calls"])
    assert "keyring did not answer" in capsys.readouterr().err


def test_run_capturing_pipes_input_and_keeps_stderr(capsys):
    script = "import sys; sys.stderr.write('got ' + sys.stdin.readline()); sys.exit(3)"
    code, stderr = cli._run_capturing(
        [sys.executable, "-c", script], argparse.Namespace(json=False), input_bytes=b"line\n"
    )
    assert (code, stderr) == (3, "got line\n")
    assert "got line" in capsys.readouterr().err


def test_history_marks_a_run_unverified_when_the_recheck_fails(managers, capsys, monkeypatch):
    """Exit 0 plus a failed re-check must not be logged as a confirmed success."""
    class Done:
        returncode = 0

    async def broken_recheck(packages):
        raise RuntimeError("registry unreachable")

    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: Done())
    monkeypatch.setattr(managers["fake"], "still_outdated", broken_recheck)
    run_json(capsys, "upgrade", "-m", "fake", "alpha", "--yes")
    entry = json.loads(managers["history"].read_text().splitlines()[0])
    assert entry["success"] is True and entry["verified"] is False


def test_history_marks_a_confirmed_run_verified(managers, capsys, monkeypatch):
    class Done:
        returncode = 0

    async def nothing_left(packages):
        return []

    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: Done())
    monkeypatch.setattr(managers["fake"], "still_outdated", nothing_left)
    run_json(capsys, "upgrade", "-m", "fake", "alpha", "--yes")
    entry = json.loads(managers["history"].read_text().splitlines()[0])
    assert entry["success"] is True and entry["verified"] is True
