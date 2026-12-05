"""PolyGet settings — alias maps, UI preferences, and scan policies."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.core.atomic_io import atomic_write_text, file_lock, quarantine_corrupt

_SETTINGS_PATH = Path.home() / ".config" / "polyget" / "settings.json"

# In-process guard on top of the cross-process file lock in atomic_io, so concurrent GUI + CLI
# (or two GUI instances) can't interleave writes or lose updates.
_save_lock = threading.Lock()


class SettingsStore:
    """JSON-backed settings store with versioned schema."""

    SCHEMA_VERSION = 2

    def __init__(self, path: Path = _SETTINGS_PATH) -> None:
        self._path = path
        self._data = self._load()

    def _load(self, strict: bool = False, locked: bool = False) -> dict[str, Any]:
        """Read the file. A missing file means defaults; a corrupt one is quarantined, never
        silently replaced in place. ``strict`` lets I/O errors propagate so a mutation can't
        overwrite a file it couldn't read. ``locked`` says the caller holds the file lock; without
        it a corrupt file is re-read under the lock before anything is moved aside."""
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return self._defaults()
        except OSError:
            if strict:
                raise
            return self._defaults()
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise TypeError(f"expected a JSON object, got {type(data).__name__}")
            # Migration if needed
            if data.get("schema_version", 0) < self.SCHEMA_VERSION:
                data = self._migrate(data)
            return data
        except (ValueError, TypeError) as e:
            if locked:
                quarantine_corrupt(self._path, e)
                return self._defaults()
        try:
            with file_lock(self._path):
                return self._load(strict, locked=True)
        except OSError:
            if strict:
                raise
            return self._defaults()

    def _defaults(self) -> dict[str, Any]:
        return {
            "schema_version": self.SCHEMA_VERSION,
            "alias_map": {},  # { "normalized_name": { "NPM": "pkg1", "Pacman": "pkg2" } }
            "version_scan": {
                "include_ignored": False,
                "show_suppressed": False,
                "strict_matching": True,  # exact normalized-name only, no aliases
                # Distro-vs-runtime version comparisons span two independent version
                # schemes and can be wrong (Arch ships protobuf 36.1, the Ruby gem is
                # 4.36.1 — same release, different numbering). Set False to restrict
                # results to managers that share a version scheme.
                "include_cross_ecosystem": True,
                # Extra manager pairs whose version numbers are not reliably
                # comparable, as [[managerA, managerB], ...]. Pairs known to be bad are
                # already excluded in code (RubyGems vs any distro, npm/pnpm/yarn vs
                # each other); add entries here for pairs you hit in the wild instead
                # of waiting for a code change.
                "untrusted_pairs": [],
            },
            "dnf": {
                # Packages allowed to switch vendor on upgrade (e.g. Fedora → a third-party
                # repo) even though dnf.conf's allow_vendor_change is off.
                "allow_vendor_change": [],
            },
            # Managers the user switched off: not scanned by the GUI, and left out of CLI
            # commands that don't name managers explicitly.
            "disabled_managers": [],
            # Updates hidden until a newer version appears: {manager: {package: version}}.
            "skipped_versions": {},
            # Per-project managers (Bundler, Gradle) have no global package list, so they
            # scan these directories instead. Empty means "nothing configured", not "clean".
            "projects": {"dirs": []},
            "ui": {
                "show_version_check_badge": True,
                "compact_mode": False,
                "scan_on_launch": True,
                "confirm_commands": True,  # show the exact command before PolyGet runs it
                "touch_mode": False,
                "sidebar_header": "banner",  # banner | brand | status (see app/ui/sidebar.py)
                "sidebar_nav": "list",  # list | grouped | rail
                "theme": "mocha",  # a key of app/ui/themes.THEMES, or "system"
                "theme_dark": "mocha",  # used by "system" when the desktop is dark
                "theme_light": "latte",  # ... and when it's light
                "accent": None,  # None = the theme's own; else an ACCENT_ROLES name
            },
            "tray": {
                "enabled": False,  # tray icon, close-to-tray, and background scans
                "scan_interval_hours": 6,  # 0 = no background scans
                "notify": True,
            },
            "notify": {
                # "every" | "digest" | "off". Unset means: follow the older tray.notify switch.
                "new_updates": None,
                "digest_hour": 8,
                "only_major": False,
                "finished": True,   # upgrade done/progress, only when the window isn't in front
                "password": True,   # an upgrade may be waiting on a password prompt
                "failures": True,
                "restart": True,  # an upgrade needs a reboot to finish
                "quiet_hours": False,  # hold background notifications between these hours
                "quiet_start": 22,
                "quiet_end": 8,
            },
        }

    def _migrate(self, data: dict[str, Any]) -> dict[str, Any]:
        defaults = self._defaults()
        # Merge missing keys from defaults
        for key, value in defaults.items():
            if key not in data:
                data[key] = value
            elif isinstance(value, dict) and isinstance(data.get(key), dict):
                for sub_key, sub_value in value.items():
                    if sub_key not in data[key]:
                        data[key][sub_key] = sub_value
        data["schema_version"] = self.SCHEMA_VERSION
        return data

    def _write(self) -> None:
        atomic_write_text(self._path, json.dumps(self._data, indent=2))

    def _save(self) -> None:
        with file_lock(self._path), _save_lock:
            self._write()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Reload from disk under the lock, let the caller mutate ``self._data``, then write
        back only if something changed. This keeps a stale instance from reverting another
        process's edit."""
        with file_lock(self._path), _save_lock:
            self._data = self._load(strict=True, locked=True)
            before = json.dumps(self._data, sort_keys=True)
            yield
            if json.dumps(self._data, sort_keys=True) != before or not self._path.exists():
                self._write()

    # --- Accessors ---

    def get(self, key: str, default: Any = None) -> Any:
        """Get a nested key using dot notation (e.g., 'version_scan.strict_matching')."""
        parts = key.split(".")
        cur = self._data
        for part in parts:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def _set_in_data(self, key: str, value: Any) -> None:
        parts = key.split(".")
        cur = self._data
        for part in parts[:-1]:
            if part not in cur:
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value

    def set(self, key: str, value: Any) -> None:
        """Set a nested key using dot notation."""
        with self._transaction():
            self._set_in_data(key, value)

    # --- Alias map helpers ---

    def get_alias_map(self) -> dict[str, dict[str, str]]:
        """Return the alias map: {normalized_name: {manager: actual_name}}."""
        return self._data.get("alias_map", {})

    def set_alias(self, normalized_name: str, manager: str, actual_name: str) -> None:
        """Add an alias mapping for a package name on a specific manager."""
        with self._transaction():
            alias_map = self._data.setdefault("alias_map", {})
            if normalized_name not in alias_map:
                alias_map[normalized_name] = {}
            alias_map[normalized_name][manager] = actual_name

    def remove_alias(self, normalized_name: str, manager: str | None = None) -> None:
        """Remove an alias. If manager is None, remove the entire normalized_name entry."""
        with self._transaction():
            alias_map = self._data.get("alias_map", {})
            if normalized_name in alias_map:
                if manager is None:
                    del alias_map[normalized_name]
                elif manager in alias_map[normalized_name]:
                    del alias_map[normalized_name][manager]
                    if not alias_map[normalized_name]:
                        del alias_map[normalized_name]

    def resolve_name(self, manager: str, actual_name: str) -> str:
        """Resolve an actual package name to its normalized form (for matching).

        Checks the alias map first; if the actual_name is an alias target for the
        given manager, returns the normalized key. Otherwise returns the
        standard normalized form (lowercase + prefix strip).
        """
        from app.core.version_scan import _normalize_name

        alias_map = self.get_alias_map()
        for norm_name, managers in alias_map.items():
            if managers.get(manager) == actual_name:
                return norm_name
        return _normalize_name(actual_name)

    def reverse_resolve(self, normalized_name: str, manager: str) -> str | None:
        """Given a normalized name, return the actual name for a specific manager if aliased."""
        alias_map = self.get_alias_map()
        if normalized_name in alias_map and manager in alias_map[normalized_name]:
            return alias_map[normalized_name][manager]
        return None

    # --- Disabled managers / skipped versions ---

    def disabled_managers(self) -> list[str]:
        return list(self._data.get("disabled_managers", []))

    def set_manager_enabled(self, manager: str, enabled: bool) -> None:
        with self._transaction():
            disabled = [m for m in self.disabled_managers() if m != manager]
            if not enabled:
                disabled.append(manager)
            self._set_in_data("disabled_managers", sorted(disabled))

    def skipped_version(self, manager: str, package: str) -> str | None:
        return self._data.get("skipped_versions", {}).get(manager, {}).get(package)

    def is_skipped(self, manager: str, update: dict[str, Any]) -> bool:
        """True when the user skipped exactly the version this update offers."""
        skipped = self.skipped_version(manager, update.get("name", ""))
        return skipped is not None and skipped == update.get("new")

    def skip_version(self, manager: str, package: str, version: str) -> None:
        with self._transaction():
            self._data.setdefault("skipped_versions", {}).setdefault(manager, {})[package] = version

    def unskip_version(self, manager: str, package: str) -> None:
        with self._transaction():
            per_manager = self._data.get("skipped_versions", {}).get(manager, {})
            if per_manager.pop(package, None) is not None and not per_manager:
                del self._data["skipped_versions"][manager]

    def all_skipped(self) -> list[tuple[str, str, str]]:
        return sorted(
            (m, p, v) for m, pkgs in self._data.get("skipped_versions", {}).items() for p, v in pkgs.items()
        )

    # --- Version scan settings ---

    def get_version_scan_settings(self) -> dict[str, Any]:
        return self._data.get("version_scan", self._defaults()["version_scan"])

    def set_version_scan_setting(self, key: str, value: Any) -> None:
        self.set(f"version_scan.{key}", value)

    # --- Tracked project directories (Bundler, Gradle) ---

    def get_project_dirs(self) -> list[str]:
        return list(self.get("projects.dirs", []) or [])

    def add_project_dir(self, path: str) -> bool:
        """Track a project directory. Returns False if it was already tracked."""
        with self._transaction():
            dirs = self.get_project_dirs()
            if path in dirs:
                return False
            self._set_in_data("projects.dirs", dirs + [path])
            return True

    def remove_project_dir(self, path: str) -> bool:
        """Stop tracking a project directory. Returns False if it was not tracked."""
        with self._transaction():
            dirs = self.get_project_dirs()
            if path not in dirs:
                return False
            self._set_in_data("projects.dirs", [d for d in dirs if d != path])
            return True

    # --- UI settings ---

    def get_ui_settings(self) -> dict[str, Any]:
        return self._data.get("ui", self._defaults()["ui"])

    def set_ui_setting(self, key: str, value: Any) -> None:
        self.set(f"ui.{key}", value)


# Global instance for convenience
_settings_instance: SettingsStore | None = None


def get_settings() -> SettingsStore:
    global _settings_instance
    if _settings_instance is None:
        _settings_instance = SettingsStore()
    return _settings_instance