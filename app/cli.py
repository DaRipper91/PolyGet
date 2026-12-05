"""Non-interactive command-line interface for scripting and AI agents.

Every subcommand prints a human-readable table by default, or a single JSON document on stdout
with `--json`. Progress and child-process output always go to stderr, so `--json` stdout stays
machine-parseable. Commands that change the system (upgrade, install, remove, clean, sync) only print the exact
command they would run unless `--yes` is passed.

Exit codes: 0 success, 1 a manager or command failed, 2 usage error (unknown manager, bad args).
"""

import argparse
import asyncio
import codecs
import json
import shlex
import subprocess
import sys
import threading
from typing import Any

from app.core.manager import DriverError, PackageManager, describe_error, discover_managers, get_all_managers
from app.core.version_scan import cmd_newest
from app.core.debug_log import debug_log, subscribe, unsubscribe, _enable_file_logging

from app._version import __version__ as VERSION
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

_KEYRING_TIMEOUT = 30  # seconds to wait for a locked keyring to be unlocked

COMMANDS = (
    "managers", "outdated", "installed", "search", "audit", "repos", "repo-deck",
    "upgrade", "install", "remove", "review", "clean", "hooks", "sync", "history", "ignore", "projects", "catalog", "newest", "needs-restart", "system",
    "self-version", "debug", "mcp",
)


class UsageError(Exception):
    """Raised for bad user input that should exit with EXIT_USAGE."""


# --- Output helpers ---------------------------------------------------------------------------

def _emit(args: argparse.Namespace, payload: Any, human: str) -> None:
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(human)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _cell(value: Any, max_width: int = 70) -> str:
    text = str(value)
    return text if len(text) <= max_width else text[: max_width - 1] + "…"


def _table(rows: list[dict[str, Any]], columns: list[str]) -> str:
    """Plain aligned table for human output; --json keeps full, untruncated values."""
    if not rows:
        return "(none)"
    cells = [{c: _cell(r.get(c, "")) for c in columns} for r in rows]
    widths = {c: max(len(c), *(len(r[c]) for r in cells)) for c in columns}
    lines = ["  ".join(c.upper().ljust(widths[c]) for c in columns).rstrip()]
    for r in cells:
        lines.append("  ".join(r[c].ljust(widths[c]) for c in columns).rstrip())
    return "\n".join(lines)


# --- Manager selection ------------------------------------------------------------------------

def _select_managers(names: list[str] | None, available_only: bool = True) -> list[PackageManager]:
    """Resolve --manager values (case-insensitive) against discovered drivers.

    With no names, returns every available manager the user hasn't disabled in Settings. An
    unknown or unavailable name is a usage error rather than a silent skip, so a typo can't
    masquerade as "no updates". Naming a disabled manager explicitly still selects it.
    """
    from app.core.settings_store import get_settings

    pool = discover_managers() if available_only else get_all_managers()
    if not names:
        disabled = set(get_settings().disabled_managers())
        return [m for m in pool if m.name not in disabled]
    by_name = {m.name.lower(): m for m in pool}
    selected = []
    for name in names:
        mgr = by_name.get(name.lower())
        if mgr is None:
            known = sorted(m.name for m in get_all_managers())
            state = "not installed on this system" if name.lower() in {k.lower() for k in known} else "unknown"
            raise UsageError(f"Manager '{name}' is {state}. Known managers: {', '.join(known)}")
        selected.append(mgr)
    return selected


def _single_manager(name: str) -> PackageManager:
    return _select_managers([name])[0]


async def _gather_per_manager(managers: list[PackageManager], method: str, *call_args) -> dict[str, dict]:
    """Run one async driver method across managers concurrently, capturing per-manager errors."""

    async def run_one(mgr: PackageManager) -> tuple[str, dict]:
        debug_log.emit(f"[CLI] {mgr.name}.{method}({', '.join(str(a) for a in call_args)})")
        try:
            result = await getattr(mgr, method)(*call_args)
            debug_log.emit(f"[CLI] {mgr.name}.{method} → {len(result) if hasattr(result, '__len__') else result}")
            return mgr.name, {"ok": True, "result": result}
        except NotImplementedError as e:
            debug_log.emit(f"[CLI] {mgr.name}.{method} → unsupported: {describe_error(e)}")
            return mgr.name, {"ok": False, "unsupported": True, "error": describe_error(e)}
        except Exception as e:
            debug_log.emit(f"[CLI] {mgr.name}.{method} → error: {describe_error(e)}")
            return mgr.name, {"ok": False, "error": describe_error(e)}

    pairs = await asyncio.gather(*(run_one(m) for m in managers))
    return dict(pairs)


# --- Command execution ------------------------------------------------------------------------

def _run_command(cmd: list[str], args: argparse.Namespace) -> int:
    """Execute a driver-built argument list (never through a shell) and return its exit code.

    In --json mode the child's stdout is redirected to stderr so it can't corrupt the JSON
    document printed on stdout. A `pkexec` command that fails only because no polkit agent is
    available is retried through sudo.
    """
    _log(f"$ {' '.join(cmd)}")
    debug_log.emit(f"[CLI] executing: {' '.join(cmd)}")
    try:
        if cmd and cmd[0] == "pkexec":
            return _run_pkexec(cmd, args)
        proc = subprocess.run(cmd, stdout=sys.stderr if args.json else None, check=False)
    except FileNotFoundError as e:
        _log(f"error: {describe_error(e)}")
        return 127
    return proc.returncode


def _sudo_refused(stderr: str) -> bool:
    """True when `sudo -v` output says the password was rejected or missing. Only meaningful for
    runs with no command, where every line is sudo's or PAM's."""
    from app.core.sudo_secret import looks_like_sudo_auth_failure

    own = [line for line in stderr.splitlines() if line.startswith("sudo:")]
    return looks_like_sudo_auth_failure("\n".join(own))


def _load_saved_password() -> str | None:
    """Read the saved sudo password without waiting forever: a locked keyring asks to be unlocked
    on the desktop, which nobody may be there to answer."""
    from app.core import sudo_secret

    found: list[str | None] = []
    # Daemon, so a read that never returns cannot keep the process alive.
    reader = threading.Thread(target=lambda: found.append(sudo_secret.load()), daemon=True)
    reader.start()
    reader.join(_KEYRING_TIMEOUT)
    if reader.is_alive():
        _log("warning: the keyring did not answer (is it locked?); continuing without the saved password.")
    return found[0] if found else None


def _run_pkexec(cmd: list[str], args: argparse.Namespace) -> int:
    """Run a pkexec command, falling back to sudo when polkit has no agent to ask.

    Under sudo the command is run exactly once and its result is final: its stderr can contain
    anything, sudo's own messages included, so it never decides a retry. Any authentication
    happens beforehand with `sudo -v`, which runs no command and is the only thing ever given the
    saved password.
    """
    from app.core import sudo_secret

    code, stderr = _run_capturing(cmd, args)
    # 127 is pkexec's own "could not authorize"; the marker alone could come from the command.
    if code != 127 or not sudo_secret.looks_like_pkexec_no_agent_failure(stderr):
        return code

    _log("warning: no polkit authentication agent is available; falling back to sudo.")
    # The keyring is only read when sudo says it needs authentication: reading it can prompt.
    needs_auth = _run_capturing(["sudo", "-n", "-v"], args)[0] != 0
    password = _load_saved_password() if needs_auth else None
    if password is not None:
        code, stderr = _run_capturing(
            ["sudo", "-S", "-p", "", "-v"], args, input_bytes=password.encode() + b"\n"
        )
        if code != 0 and _sudo_refused(stderr):
            if sudo_secret.forget():
                _log("warning: sudo rejected the saved password; removed it from the keyring.")
            else:
                _log("warning: sudo rejected the saved password, and it could not be removed from the keyring.")

    # On a terminal sudo can still prompt for itself, without echo; otherwise it must not wait.
    sudo = ["sudo"] if sys.stdin.isatty() else ["sudo", "-n"]
    return _run_capturing([*sudo, *cmd[1:]], args)[0]


def _run_capturing(
    cmd: list[str], args: argparse.Namespace, input_bytes: bytes | None = None
) -> tuple[int, str]:
    """Like a plain run, but also keep a copy of stderr while still streaming it live."""
    debug_log.emit(f"[CLI] running: {' '.join(cmd)}")
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    captured: list[str] = []
    with subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_bytes is not None else None,
        stdout=sys.stderr if args.json else None,
        stderr=subprocess.PIPE,
    ) as proc:
        if input_bytes is not None:
            try:
                proc.stdin.write(input_bytes)
                proc.stdin.close()
            except BrokenPipeError:
                pass  # exited without reading; the return code tells the story
        while chunk := proc.stderr.read1(4096):
            text = decoder.decode(chunk)
            captured.append(text)
            sys.stderr.write(text)
            sys.stderr.flush()
    return proc.returncode, "".join(captured)


def _with_hooks(steps: list[dict[str, Any]], operation: str) -> list[dict[str, Any]]:
    """Surround an operation's steps with the user's matching pre/post hooks."""
    if not steps:
        return steps
    from app.core.hooks import hooks_for
    names = sorted({s["manager"] for s in steps})

    def as_steps(when: str) -> list[dict[str, Any]]:
        return [{"manager": f"hook:{when}", "hook": when, "command": h["command"]}
                for h in hooks_for(when, operation, names)]

    return as_steps("pre") + steps + as_steps("post")


def _plan_or_execute(
    args: argparse.Namespace,
    steps: list[dict[str, Any]],
    record: bool = False,
    verify: dict[str, PackageManager] | None = None,
    action: str = "upgrade",
) -> int:
    """Print the planned commands, and run them only when --yes was given.

    With `verify` (manager name -> driver), a step that exits 0 is re-checked, and any of its
    packages still outdated (action "upgrade") or still installed (action "remove") fail the
    step — several tools exit 0 having changed nothing.
    """
    if not steps:
        _emit(args, {"executed": False, "steps": []}, "Nothing to do.")
        return EXIT_OK

    if not args.yes:
        human = "Would run (pass --yes to execute):\n" + "\n".join(
            f"  [{s['manager']}] {' '.join(s['command'])}" for s in steps
        )
        _emit(args, {"executed": False, "steps": steps}, human)
        return EXIT_OK

    failed = False
    aborted_by = None
    for step in steps:
        if aborted_by is not None:
            # A failed pre-hook (e.g. the snapshot didn't happen) stops everything after it.
            step.update(returncode=None, success=False, skipped=f"pre-hook failed: {shlex.join(aborted_by)}")
            failed = True
            continue
        code = _run_command(step["command"], args)
        step["returncode"] = code
        step["success"] = code == 0
        # A failed exit is a definite failure; a clean exit is only confirmed once the re-check ran.
        step["verified"] = code != 0
        mgr = (verify or {}).get(step["manager"])
        leftover_key = "not_removed" if action == "remove" else "not_upgraded"
        if code == 0 and mgr is not None and step.get("packages"):
            check = mgr.still_installed if action == "remove" else mgr.still_outdated
            try:
                step[leftover_key] = asyncio.run(check(step["packages"]))
                step["verified"] = True
            except Exception as e:
                _log(f"! {step['manager']}: could not verify the {action}: {describe_error(e)}")
            step["success"] = not step.get(leftover_key)
        failed |= not step["success"]
        if step.get("hook") == "pre" and not step["success"]:
            aborted_by = step["command"]
        if step.get("hook"):
            continue
        if record and action == "remove":
            from app.core.history_store import record_removal
            record_removal(
                step["manager"], step.get("packages", []), code == 0,
                not_removed=step.get("not_removed"), verified=step["verified"],
            )
        elif record:
            from app.core.history_store import record_upgrade
            record_upgrade(
                step["manager"], step.get("packages", []), code == 0,
                not_upgraded=step.get("not_upgraded"), verified=step["verified"],
            )

    human = "\n".join(
        (f"SKIP [{s['manager']}] {s['skipped']}" if s.get("skipped") else
         f"{'ok  ' if s['success'] else 'FAIL'} [{s['manager']}] exit {s['returncode']}")
        + (f", still outdated: {', '.join(s['not_upgraded'])}" if s.get("not_upgraded") else "")
        + (f", still installed: {', '.join(s['not_removed'])}" if s.get("not_removed") else "")
        for s in steps
    )
    _emit(args, {"executed": True, "steps": steps}, human)
    return EXIT_FAILED if failed else EXIT_OK


# --- Subcommands ------------------------------------------------------------------------------

def cmd_managers(args: argparse.Namespace) -> int:
    managers = get_all_managers() if args.all else discover_managers()
    rows = [
        {
            "name": m.name,
            "category": m.category,
            "available": m.is_available(),
            "supports_repos": m.supports_repos,
        }
        for m in managers
    ]
    _emit(args, rows, _table(rows, ["name", "category", "available", "supports_repos"]))
    return EXIT_OK


async def _scan_outdated(managers: list[PackageManager], include_ignored: bool) -> tuple[dict, list[dict]]:
    from app.core.ignore_store import IgnoreStore

    from app.core.settings_store import get_settings

    store = IgnoreStore()
    settings = get_settings()
    results = await _gather_per_manager(managers, "check_updates")
    for name, res in results.items():
        if not res["ok"]:
            continue
        updates = []
        for pkg in res["result"]:
            pkg = dict(pkg)
            # A skipped version is hidden like an ignored package, until a newer one shows up.
            pkg["ignored"] = store.is_ignored(name, pkg.get("name", "")) or settings.is_skipped(name, pkg)
            if include_ignored or not pkg["ignored"]:
                updates.append(pkg)
        res["result"] = updates
    rows = [
        {"manager": name, **pkg}
        for name, res in results.items() if res["ok"]
        for pkg in res["result"]
    ]
    return results, rows


def _errors_text(results: dict[str, dict]) -> str:
    lines = [
        f"{'~' if res.get('unsupported') else '!'} {name}: {res.get('error', 'unknown error')}"
        for name, res in results.items() if not res.get("ok", False)
    ]
    return ("\n" + "\n".join(lines)) if lines else ""


def _any_failed(results: dict[str, dict]) -> bool:
    """True if any manager genuinely failed. 'Unsupported' (no such query) is not a failure."""
    return any(not r["ok"] and not r.get("unsupported") for r in results.values())


def cmd_outdated(args: argparse.Namespace) -> int:
    managers = _select_managers(args.manager)
    results, rows = asyncio.run(_scan_outdated(managers, args.include_ignored))
    payload = {
        "updates": rows,
        "managers": {
            n: (
                {"ok": True, "count": len(r["result"])} if r["ok"]
                else {"ok": False, "error": r["error"], **({"unsupported": True} if r.get("unsupported") else {})}
            )
            for n, r in results.items()
        },
    }
    columns = ["manager", "name", "current", "new"] + (["ignored"] if args.include_ignored else [])
    _emit(args, payload, _table(rows, columns) + _errors_text(results))
    return EXIT_FAILED if _any_failed(results) else EXIT_OK


def cmd_installed(args: argparse.Namespace) -> int:
    managers = _select_managers(args.manager)
    results = asyncio.run(_gather_per_manager(managers, "list_installed"))
    payload = {n: (r["result"] if r["ok"] else {"error": r["error"]}) for n, r in results.items()}
    rows = [{"manager": n, "name": p} for n, r in results.items() if r["ok"] for p in r["result"]]
    _emit(args, payload, _table(rows, ["manager", "name"]) + _errors_text(results))
    return EXIT_FAILED if any(not r["ok"] for r in results.values()) else EXIT_OK


def cmd_search(args: argparse.Namespace) -> int:
    managers = _select_managers(args.manager)
    results = asyncio.run(_gather_per_manager(managers, "search_packages", args.query))
    rows = []
    for name, res in results.items():
        if res["ok"]:
            rows.extend({"manager": name, **pkg} for pkg in res["result"][: args.limit])
    # Search is best-effort across many heterogeneous registries: one dead registry
    # must not discard the results the other managers did return, and must not fail
    # the query. Failures are still reported so "0 results" is never mistaken for
    # "every registry answered and nothing matched".
    #
    # Three outcomes are kept distinct:
    #   unsupported — this manager has no search API (expected, not worth printing)
    #   failed      — the query was attempted and broke (printed, but exit stays 0)
    #   ok/empty    — the search ran and found nothing
    failed = {n: r for n, r in results.items() if not r["ok"] and not r.get("unsupported")}
    _emit(
        args,
        {
            "results": rows,
            "errors": {n: r["error"] for n, r in failed.items()},
            "unsupported": sorted(
                n for n, r in results.items() if r.get("unsupported")
            ),
        },
        _table(rows, ["manager", "id", "version", "description"])
        + _errors_text(failed)
        + (
            "\n"
            + f"{len(failed)} of {len(results)} manager searches failed "
            "(results above are from the managers that answered)"
            if failed
            else ""
        ),
    )
    # Deliberately EXIT_OK: a partial search is still a successful search.
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    managers = _select_managers(args.manager)
    results = asyncio.run(_gather_per_manager(managers, "check_vulnerabilities"))
    rows = [{"manager": n, **v} for n, r in results.items() if r["ok"] for v in r["result"]]
    # Managers with no vulnerability scanner are expected, not failures — the base
    # class raises NotImplementedError for them. Only a manager that *has* a scanner
    # and failed to use it is a real error. This mirrors cmd_search's treatment of
    # unsupported, and keeps `audit` from exiting 1 on a machine where only npm
    # implements the query.
    errors = {n: r for n, r in results.items() if not r["ok"] and not r.get("unsupported")}
    _emit(
        args,
        {"results": rows, "errors": {n: r["error"] for n, r in errors.items()}},
        _table(rows, ["manager", "name", "severity", "advisory"]) + _errors_text(errors),
    )
    return EXIT_FAILED if errors else EXIT_OK


def cmd_repo_deck(args: argparse.Namespace) -> int:
    from app.ui.tui import find_repo_deck_cmd
    cmd = find_repo_deck_cmd()
    if not cmd:
        _log("Error: repo-config-deck not found.")
        return EXIT_FAILED
    try:
        res = subprocess.run(cmd)
        return res.returncode
    except KeyboardInterrupt:
        return EXIT_OK


def cmd_repos(args: argparse.Namespace) -> int:
    if getattr(args, "deck", False):
        return cmd_repo_deck(args)
    managers = [m for m in _select_managers(args.manager) if m.supports_repos]
    results = asyncio.run(_gather_per_manager(managers, "list_repos"))
    # Managers with no repo concept are expected, not failures — distinguish like cmd_audit.
    errors = {n: r for n, r in results.items() if not r["ok"] and not r.get("unsupported")}
    rows = [{"manager": n, **repo} for n, r in results.items() if r["ok"] for repo in r["result"]]
    _emit(args, rows, _table(rows, ["manager", "id", "enabled", "name", "url"]) + _errors_text(errors))
    return EXIT_FAILED if errors else EXIT_OK


def cmd_upgrade(args: argparse.Namespace) -> int:
    if args.packages and len(args.manager or []) != 1:
        raise UsageError("Naming specific packages requires exactly one --manager.")
    managers = _select_managers(args.manager)

    if args.packages:
        targets = {managers[0].name: list(args.packages)}
        scan_failed = False
    else:
        # Scan first so the upgrade targets exactly what `outdated` reports (minus ignored
        # packages), the same way the GUI's batch upgrade passes its selected packages.
        results, rows = asyncio.run(_scan_outdated(managers, include_ignored=False))
        scan_failed = _any_failed(results)
        for name, res in results.items():
            if not res["ok"]:
                _log(f"! {name}: skipped, update check failed: {res['error']}")
        targets = {}
        for row in rows:
            targets.setdefault(row["manager"], []).append(row["name"])

    by_name = {m.name: m for m in managers}
    steps = []
    build_failed = False
    for name, pkgs in targets.items():
        try:
            command = by_name[name].get_upgrade_command(pkgs)
        except (NotImplementedError, DriverError) as e:
            _log(f"! {name}: skipped, cannot build an upgrade command: {describe_error(e)}")
            build_failed = True
            continue
        steps.append({"manager": name, "packages": pkgs, "command": command})
        _review_hint(args, by_name[name], pkgs)
    code = _plan_or_execute(args, _with_hooks(steps, "upgrade"), record=True, verify=by_name)
    if args.yes and steps:
        _restart_hint()
    return EXIT_FAILED if scan_failed or build_failed else code


def _restart_hint() -> None:
    """After a real upgrade, say on stderr if a reboot is needed (stdout stays one JSON document)."""
    from app.core.restart import check_restart_needed
    result = asyncio.run(check_restart_needed())
    if result["needed"]:
        _log("Reboot needed to finish these updates" + (f": {'; '.join(result['reasons'])}" if result["reasons"] else "."))


def cmd_needs_restart(args: argparse.Namespace) -> int:
    from app.core.restart import check_restart_needed
    result = asyncio.run(check_restart_needed())
    verdict = {True: "Reboot needed", False: "No reboot needed", None: "Can't tell on this system"}[result["needed"]]
    human = f"{verdict} (checked with {result['method']})" + "".join(f"\n  - {r}" for r in result["reasons"])
    _emit(args, result, human)
    return EXIT_OK


def _has_build_scripts(mgr: PackageManager) -> bool:
    return type(mgr).get_build_script is not PackageManager.get_build_script


def _review_hint(args: argparse.Namespace, mgr: PackageManager, packages: list[str]) -> None:
    """Point at `review` before a plan that would build user-submitted scripts unread."""
    if packages and not args.yes and _has_build_scripts(mgr):
        _log(f"note: {mgr.name} packages run their build script as you. Read it first with "
             f"`polyget review -m {mgr.name.lower()} {' '.join(packages)}`.")


def cmd_install(args: argparse.Namespace) -> int:
    mgr = _single_manager(args.manager)
    steps = [
        {"manager": mgr.name, "packages": [pkg], "command": mgr.get_install_command(pkg)}
        for pkg in args.packages
    ]
    _review_hint(args, mgr, list(args.packages))
    return _plan_or_execute(args, steps)


def cmd_review(args: argparse.Namespace) -> int:
    mgr = _single_manager(args.manager)
    if not _has_build_scripts(mgr):
        raise UsageError(f"{mgr.name} packages have no build script to review")

    async def fetch(pkg: str) -> dict[str, Any]:
        try:
            url, script = await mgr.get_build_script(pkg)
            return {"package": pkg, "ok": True, "url": url, "script": script}
        except Exception as e:
            return {"package": pkg, "ok": False, "error": describe_error(e)}

    async def fetch_all() -> list[dict[str, Any]]:
        return list(await asyncio.gather(*(fetch(p) for p in args.packages)))

    results = asyncio.run(fetch_all())
    human = "\n\n".join(
        f"==> {r['package']}  ({r['url']})\n{r['script'].rstrip()}" if r["ok"]
        else f"==> {r['package']}: {r['error']}"
        for r in results
    )
    _emit(args, results, human)
    return EXIT_OK if all(r["ok"] for r in results) else EXIT_FAILED


def cmd_remove(args: argparse.Namespace) -> int:
    mgr = _single_manager(args.manager)
    pkgs = list(args.packages)
    try:
        if mgr.removes_one_at_a_time:
            steps = [{"manager": mgr.name, "packages": [p], "command": mgr.get_remove_command([p])} for p in pkgs]
        else:
            steps = [{"manager": mgr.name, "packages": pkgs, "command": mgr.get_remove_command(pkgs)}]
    except NotImplementedError as e:
        raise UsageError(describe_error(e)) from e

    # System managers drag dependencies along on removal; show those before anything runs. A
    # failed dry-run (not installed, still required by something) stops the removal outright.
    try:
        would_remove = asyncio.run(mgr.preview_remove(pkgs))
    except NotImplementedError:
        would_remove = None
    except DriverError as e:
        _log(f"! {mgr.name}: {describe_error(e)}")
        _emit(args, {"executed": False, "steps": steps, "error": describe_error(e)}, "Nothing removed.")
        return EXIT_FAILED
    if would_remove is not None:
        extra = [p for p in would_remove if p not in set(pkgs)]
        steps[0]["would_remove"] = would_remove
        if extra:
            _log(f"{mgr.name} would also remove {len(extra)} dependent package(s): {', '.join(extra)}")
    return _plan_or_execute(args, _with_hooks(steps, "remove"), record=True, verify={mgr.name: mgr}, action="remove")


def cmd_clean(args: argparse.Namespace) -> int:
    from app.core.janitor import human_size

    managers = _select_managers(args.manager)
    results = asyncio.run(_gather_per_manager(managers, "get_cleanup_targets"))
    targets = [t for r in results.values() if r["ok"] for t in r["result"]]
    if args.only:
        wanted = {o.lower() for o in args.only}
        targets = [t for t in targets if t["id"] in wanted or f"{t['manager']}:{t['id']}".lower() in wanted]
    errors = {n: r["error"] for n, r in results.items() if not r["ok"] and not r.get("unsupported")}
    for name, err in errors.items():
        _log(f"! {name}: {err}")

    if not args.yes:
        known = [t["bytes"] for t in targets if t["bytes"]]
        rows = [{"manager": t["manager"], "target": f"{t['id']}", "size": human_size(t["bytes"]),
                 "what": t["label"] + (f" ({len(t['items'])})" if t["items"] else "")} for t in targets]
        human = _table(rows, ["manager", "target", "size", "what"])
        if targets:
            human += f"\n\nAt least {human_size(sum(known))} reclaimable. Would run (pass --yes to execute):\n"
            human += "\n".join(f"  [{t['manager']}] {shlex.join(t['command'])}" for t in targets)
        _emit(args, {"executed": False, "targets": targets, "errors": errors}, human)
        return EXIT_FAILED if errors else EXIT_OK

    code = _plan_or_execute(args, [dict(t) for t in targets])
    return EXIT_FAILED if errors else code


def cmd_hooks(args: argparse.Namespace) -> int:
    from app.core import hooks

    if args.action == "add":
        if args.when not in hooks.WHEN or not args.hook_command:
            raise UsageError("usage: polyget hooks add pre|post [-m MANAGER]... [--on upgrade|remove] -- COMMAND [ARGS...]")
        try:
            hook = hooks.add_hook(args.when, args.hook_command, args.manager, args.on)
        except ValueError as e:
            raise UsageError(str(e)) from e
        _emit(args, hook, f"Added {hook['when']}-hook: {shlex.join(hook['command'])}")
        return EXIT_OK
    if args.action == "remove":
        try:
            removed = hooks.remove_hook(int(args.when or "0") - 1)
        except (ValueError, IndexError) as e:
            raise UsageError(f"hooks remove needs a number from `polyget hooks list` ({e})") from e
        _emit(args, removed, f"Removed {removed['when']}-hook: {shlex.join(removed['command'])}")
        return EXIT_OK
    listed = hooks.load_hooks()
    rows = [{"#": i + 1, "when": h["when"], "on": ",".join(h.get("on", [])),
             "managers": ",".join(h.get("managers") or []) or "(all)", "command": shlex.join(h["command"])}
            for i, h in enumerate(listed)]
    _emit(args, listed, _table(rows, ["#", "when", "on", "managers", "command"]))
    return EXIT_OK


def cmd_sync(args: argparse.Namespace) -> int:
    steps = []
    for mgr in _select_managers(args.manager):
        cmd = mgr.get_sync_command()
        if cmd:
            steps.append({"manager": mgr.name, "command": cmd})
    return _plan_or_execute(args, steps)


def cmd_history(args: argparse.Namespace) -> int:
    from datetime import datetime
    from app.core.history_store import load_history

    records = load_history(limit=args.limit)
    rows = [
        {
            "time": datetime.fromtimestamp(r.get("timestamp", 0)).strftime("%Y-%m-%d %H:%M"),
            "action": r.get("action", "upgrade"),
            "manager": r.get("manager", ""),
            "success": r.get("success"),
            "packages": ", ".join(r.get("packages") or []) or "(all)",
        }
        for r in records
    ]
    _emit(args, records, _table(rows, ["time", "action", "manager", "success", "packages"]))
    return EXIT_OK


def cmd_ignore(args: argparse.Namespace) -> int:
    from app.core.ignore_store import IgnoreStore

    store = IgnoreStore()
    if args.action in ("add", "remove"):
        if not args.manager or not args.package:
            raise UsageError(f"'ignore {args.action}' needs a manager and a package.")
        # Store the driver's canonical name so the GUI's lookups match.
        name = _select_managers([args.manager], available_only=False)[0].name
        (store.add if args.action == "add" else store.remove)(name, args.package)
    rows = [{"manager": m, "package": p} for m, p in store.all_entries()]
    _emit(args, rows, _table(rows, ["manager", "package"]))
    return EXIT_OK


def cmd_projects(args: argparse.Namespace) -> int:
    from pathlib import Path
    from app.core.settings_store import get_settings

    settings = get_settings()
    if args.action in ("add", "remove"):
        if not args.directory:
            raise UsageError(f"'projects {args.action}' needs a directory.")
        path = str(Path(args.directory).expanduser().resolve())
        if args.action == "add":
            if not Path(path).is_dir():
                raise UsageError(f"'{path}' is not a directory.")
            settings.add_project_dir(path)
        else:
            settings.remove_project_dir(path)
    rows = [
        {
            "directory": d,
            "bundler": (Path(d) / "Gemfile").is_file(),
            "gradle": (Path(d) / "gradlew").is_file(),
        }
        for d in settings.get_project_dirs()
    ]
    _emit(args, rows, _table(rows, ["directory", "bundler", "gradle"]))
    return EXIT_OK


def cmd_system(args: argparse.Namespace) -> int:
    from app.core.arch import describe_system

    info = describe_system()
    _emit(args, info, _table([info], ["arch", "distro_family", "platform"]))
    return EXIT_OK


async def _cmd_self_version_async(args: argparse.Namespace) -> int:
    """Show each package manager's own version string (self-report, not an upgrade check)."""
    managers = _select_managers(args.manager)
    results = await _gather_per_manager(managers, "get_self_version")
    rows = [
        {
            "manager": name,
            "version": (res["result"] if res["ok"] else None),
            "error": res.get("error") if not res["ok"] else None,
            "unsupported": res.get("unsupported", False),
        }
        for name, res in results.items()
    ]
    human_rows = [{"manager": r["manager"], "version": r["version"] or "n/a"} for r in rows]
    table = _table(human_rows, ["manager", "version"])
    errs = _errors_text({n: r for n, r in results.items() if not r["ok"]})
    _emit(args, rows, table + errs)
    return EXIT_FAILED if any(not r["ok"] for r in results.values()) else EXIT_OK


def cmd_self_version(args: argparse.Namespace) -> int:
    return asyncio.run(_cmd_self_version_async(args))


def cmd_catalog(args: argparse.Namespace) -> int:
    from app.core.catalog import load_catalog

    rows = [
        {
            "id": e.id,
            "name": e.name,
            "category": e.category,
            "installed": e.installed,
            "has_driver": e.has_driver,
            "arch": e.arch,
            "supported_on_this_arch": e.supports_this_arch(),
            "verified_on": e.verified_on,
            "verified_on_this_arch": e.verified_here(),
            "self_install": e.get_self_install_command(),
        }
        for e in load_catalog()
    ]
    human_rows = [{**r, "self_install": " ".join(r["self_install"] or [])} for r in rows]
    _emit(args, rows, _table(human_rows, ["id", "category", "installed", "has_driver", "supported_on_this_arch", "verified_on_this_arch", "self_install"]))
    return EXIT_OK


async def _cmd_newest_async(args: argparse.Namespace) -> int:
    managers = _select_managers(args.manager)
    exit_code, result = await cmd_newest(args, managers)
    # Build rows for human output
    rows = []
    caveats = []
    for s in result["suggestions"]:
        newest = s["newest"]
        note = s.get("note")
        installed_str = ", ".join(f"{m}={v}" for m, v in s["installed"].items())
        rows.append({
            "package": s["package"],
            "newest_manager": newest["manager"],
            "newest_version": newest["version"],
            "installed": installed_str,
        })
        if note == "cross-ecosystem-unverified":
            caveats.append(
                f"{s['package']}: {newest['manager']} {newest['version']} vs "
                f"{', '.join(f'{m} {v}' for m, v in s['installed'].items() if m != newest['manager'])}"
                " — these managers number the same release independently, so this is a"
                " lead, not a confirmed upgrade."
            )
        elif note:
            caveats.append(f"{s['package']}: {note}")
    payload = {
        "suggestions": result["suggestions"],
        "managers": result["managers"],
    }
    columns = ["package", "newest_manager", "newest_version", "installed"]
    caveat_text = ("\n! " + "\n! ".join(caveats)) if caveats else ""
    _emit(args, payload, _table(rows, columns) + caveat_text + _errors_text(result["managers"]))
    return exit_code


def cmd_newest_cli(args: argparse.Namespace) -> int:
    return asyncio.run(_cmd_newest_async(args))


# --- Parser -----------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    # --json is accepted before or after the subcommand. SUPPRESS on the subparser copy keeps
    # an omitted sub-level flag from overwriting a root-level `polyget --json <cmd>`.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="print one JSON document on stdout")
    common.add_argument("--debug-file", action="store_true", default=argparse.SUPPRESS,
                        help="write structured JSONL debug log to ~/.config/polyget/debug.log")

    parser = argparse.ArgumentParser(
        prog="polyget",
        description="Unified package management across every installed backend. "
                    "Run with no arguments for the GUI, or --tui for the terminal UI.",
        epilog="Exit codes: 0 ok, 1 a manager/command failed, 2 usage error.",
    )
    parser.add_argument("--json", action="store_true", help="print one JSON document on stdout")
    parser.add_argument("--version", action="version", version=f"polyget {VERSION}")
    parser.add_argument("--debug", action="store_true",
                        help="print verbose debug logs of all package-manager operations to stderr")
    parser.add_argument("--debug-file", action="store_true",
                        help="write structured JSONL debug log to ~/.config/polyget/debug.log")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text, parents=[common])
        p.set_defaults(func=func)
        return p

    def manager_filter(p: argparse.ArgumentParser) -> None:
        p.add_argument("-m", "--manager", action="append",
                       help="limit to this manager (repeatable; case-insensitive)")

    def confirm(p: argparse.ArgumentParser) -> None:
        p.add_argument("-y", "--yes", action="store_true",
                       help="actually run the commands (default: print them only)")

    p = add("managers", cmd_managers, "list package managers detected on this system")
    p.add_argument("--all", action="store_true", help="include drivers whose binary is missing")

    p = add("outdated", cmd_outdated, "list available updates across managers")
    manager_filter(p)
    p.add_argument("--include-ignored", action="store_true", help="also show ignored packages")

    p = add("installed", cmd_installed, "list installed packages")
    manager_filter(p)

    p = add("search", cmd_search, "search package sources")
    p.add_argument("query")
    manager_filter(p)
    p.add_argument("--limit", type=int, default=20, help="max results per manager (default 20)")

    p = add("audit", cmd_audit, "list known security advisories for installed packages")
    manager_filter(p)

    p = add("repos", cmd_repos, "list configured repositories/remotes")
    manager_filter(p)
    p.add_argument("--deck", action="store_true", help="launch the interactive Repository Control Deck")

    add("repo-deck", cmd_repo_deck, "launch the interactive Software Sources and Repository Control Deck")

    p = add("upgrade", cmd_upgrade, "upgrade outdated packages (skips ignored ones)")
    manager_filter(p)
    p.add_argument("packages", nargs="*", help="specific packages (requires one --manager)")
    confirm(p)

    p = add("install", cmd_install, "install packages with one manager")
    p.add_argument("-m", "--manager", required=True)
    p.add_argument("packages", nargs="+")
    confirm(p)

    p = add("remove", cmd_remove, "uninstall packages with one manager (previews dependencies first)")
    p.add_argument("-m", "--manager", required=True)
    p.add_argument("packages", nargs="+")
    confirm(p)

    p = add("review", cmd_review, "print the build script (e.g. AUR PKGBUILD) a package would run")
    p.add_argument("-m", "--manager", required=True)
    p.add_argument("packages", nargs="+")

    p = add("clean", cmd_clean, "reclaim space: orphaned dependencies, caches, leftover app data")
    manager_filter(p)
    p.add_argument("--only", action="append", metavar="TARGET",
                   help="limit to a target id (e.g. cache) or manager:id (e.g. pacman:orphans); repeatable")
    confirm(p)

    p = add("hooks", cmd_hooks, "commands to run before/after upgrades and removals (e.g. a snapshot)")
    p.add_argument("action", choices=["list", "add", "remove"], nargs="?", default="list")
    p.add_argument("when", nargs="?", help="add: pre or post; remove: the hook's number from `list`")
    p.add_argument("hook_command", nargs="*", help="add: the command, after -- so its own flags aren't read as polyget's")
    p.add_argument("-m", "--manager", action="append", help="add: only when this manager is involved (repeatable)")
    p.add_argument("--on", action="append", choices=["upgrade", "remove"], help="add: only for this operation")

    p = add("sync", cmd_sync, "refresh repository metadata")
    manager_filter(p)
    confirm(p)

    p = add("history", cmd_history, "show the upgrade and removal history log")
    p.add_argument("--limit", type=int, default=50)

    p = add("ignore", cmd_ignore, "manage packages excluded from upgrades")
    p.add_argument("action", choices=["list", "add", "remove"], nargs="?", default="list")
    p.add_argument("manager", nargs="?")
    p.add_argument("package", nargs="?")

    p = add("projects", cmd_projects, "manage project directories scanned by Bundler and Gradle")
    p.add_argument("action", choices=["list", "add", "remove"], nargs="?", default="list")
    p.add_argument("directory", nargs="?")

    add("needs-restart", cmd_needs_restart, "check whether updates installed since boot need a reboot")

    add("system", cmd_system, "show the detected CPU architecture and distro family")

    p = add("self-version", cmd_self_version, "show each package manager's own version")
    manager_filter(p)

    add("catalog", cmd_catalog, "list every cataloged manager, installed or not")

    p = add("newest", cmd_newest_cli, "show packages installed on multiple managers with a newer version elsewhere")
    manager_filter(p)
    p.add_argument("--include-ignored", action="store_true", help="also show ignored packages")

    p = add("debug", cmd_debug, "read/tail the structured debug log for AI tool consumption")
    p.add_argument("--tail", type=int, default=0, help="print last N log entries")
    p.add_argument("--state", action="store_true", help="print the state dump (current manager/update/error snapshot)")
    p.add_argument("--clear", action="store_true", help="truncate the debug log")

    add("mcp", cmd_mcp, "run the Model Context Protocol (MCP) stdio server")
    return parser


def cmd_debug(args: argparse.Namespace) -> int:
    """Read or tail the structured debug log for AI tool consumption."""
    from app.core.debug_log import _DEBUG_LOG_PATH, _STATE_DUMP_PATH

    # --state: dump current state and print path
    if getattr(args, "state", False):
        if _STATE_DUMP_PATH.exists():
            print(_STATE_DUMP_PATH.read_text(encoding="utf-8"))
        else:
            print(f"No state dump yet. Path: {_STATE_DUMP_PATH}")
        return EXIT_OK

    # --clear: truncate the log
    if getattr(args, "clear", False):
        if _DEBUG_LOG_PATH.exists():
            _DEBUG_LOG_PATH.write_text("", encoding="utf-8")
            _log(f"Cleared {_DEBUG_LOG_PATH}")
        return EXIT_OK

    # --tail N: print last N lines
    tail_n = getattr(args, "tail", 0)
    if tail_n > 0:
        if not _DEBUG_LOG_PATH.exists():
            _log(f"No debug log yet. Path: {_DEBUG_LOG_PATH}")
            _log("Enable with: polyget --debug-file <command>  or  POLYGET_DEBUG_FILE=1 polyget <command>")
            return EXIT_OK
        lines = _DEBUG_LOG_PATH.read_text(encoding="utf-8").splitlines()
        for line in lines[-tail_n:]:
            print(line)
        return EXIT_OK

    # Default: print log path and size
    if _DEBUG_LOG_PATH.exists():
        size = _DEBUG_LOG_PATH.stat().st_size
        lines = _DEBUG_LOG_PATH.read_text(encoding="utf-8").splitlines()
        print(f"Debug log: {_DEBUG_LOG_PATH} ({size} bytes, {len(lines)} entries)")
        print(f"State dump: {_STATE_DUMP_PATH}")
        print()
        print("Usage:")
        print("  polyget debug --tail 50     # last 50 entries")
        print("  polyget debug --state       # print state dump")
        print("  polyget debug --clear       # truncate log")
        print()
        print("Enable file logging:")
        print("  polyget --debug-file <command>     # one-shot")
        print("  POLYGET_DEBUG_FILE=1 polyget <cmd> # env var")
    else:
        print(f"No debug log yet. Path: {_DEBUG_LOG_PATH}")
        print()
        print("Enable file logging:")
        print("  polyget --debug-file <command>     # one-shot")
        print("  POLYGET_DEBUG_FILE=1 polyget <cmd> # env var")
    return EXIT_OK


def cmd_mcp(args: argparse.Namespace) -> int:
    """Run the PolyGet Model Context Protocol (MCP) server in stdio mode."""
    from app.mcp_server import run_server

    run_server()
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = sys.argv[1:] if argv is None else list(argv)
    # `hooks add ... -- CMD ARGS`: argparse before 3.12 rejects "--" after an option when the
    # command is a positional, so take everything after it ourselves.
    tail = None
    if "--" in argv:
        cut = argv.index("--")
        head, tail = argv[:cut], argv[cut + 1:]
    args = parser.parse_args(head if tail is not None else argv)
    if tail is not None:
        if args.command == "hooks":
            args.hook_command = args.hook_command + tail
        else:
            args = parser.parse_args(argv)

    # --debug-file: enable structured JSONL file logging (root or subcommand level)
    if getattr(args, "debug_file", False):
        _enable_file_logging()

    # --debug: forward every debug-log message to stderr so agents and
    # operators can watch package-manager and repo-sync operations live.
    _debug_subscriber = None
    if getattr(args, "debug", False):
        def _debug_cb(msg: str) -> None:
            _log(f"[debug] {msg}")
        subscribe(_debug_cb)
        _debug_subscriber = _debug_cb

    try:
        return args.func(args)
    except UsageError as e:
        if args.json:
            print(json.dumps({"error": str(e)}))
        _log(f"error: {e}")
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130
    finally:
        if _debug_subscriber is not None:
            unsubscribe(_debug_subscriber)
