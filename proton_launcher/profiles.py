# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .dll_overrides import clean_overrides as clean_dll_overrides
from .dxvk_tuning import FEATURE_LEVELS
from .launch_hooks import DEFAULT_TIMEOUT as HOOK_DEFAULT_TIMEOUT
from .launch_hooks import valid_timeout as valid_hook_timeout
from .library_view import (
    LibraryFilter,
    default_filter_setting,
    normalize_notes,
    normalize_tags,
    valid_filter_setting,
)
from .models import LaunchProfile
from .new_game_defaults import apply_new_game_defaults, clean_new_game_defaults
from .performance import valid_history as valid_performance_history

CONFIG_FORMAT = "proton-launcher"
SCHEMA_VERSION = 1
DEFAULT_PROFILE_ID = "default"
LIBRARY_SORTS = ("name", "recent", "playtime")
# Session records are deleted after 30 days; this comfortably covers them.
COUNTED_SESSION_LIMIT = 1000


def default_settings() -> dict[str, Any]:
    return {
        "custom_steam_roots": [],
        "custom_libraries": [],
        "custom_proton_locations": [],
        "default_proton": {"mode": "steam", "path": ""},
        "wemod_launcher_path": "",
        "close_behavior": "ask",
        "auto_hide_after_launch": False,
        "library_sort": "name",
        "show_hidden_games": False,
        # Game list filters (library_view.LibraryFilter) and View > Show
        # library sidebar.
        "library_filter": default_filter_setting(),
        "show_library_sidebar": False,
        # Games added with "Add game…": {"id", "name", "executable", "prefix"}.
        "custom_games": [],
        # Empty: $XDG_DATA_HOME/proton-launcher/save-backups.
        "save_backup_location": "",
        "check_proton_updates": True,
        "proton_update_last_check": 0,
        "proton_update_dismissed": [],
        # Startup check for games whose executable is gone (missing_games.py);
        # dismissed maps a game key to the problem that was ignored.
        "check_missing_games": True,
        "missing_games_dismissed": {},
        # Partial profile a new game's Default profile starts with
        # (new_game_defaults.py).
        "new_game_defaults": {},
        # Settings > Integrations; sent only to SteamGridDB (steamgriddb.py).
        # Plain text, like the rest of this file, which is written mode 0600.
        "steamgriddb_api_key": "",
    }


def default_config() -> dict[str, Any]:
    return {
        "format": CONFIG_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "settings": default_settings(),
        "last_game": "",
        "games": {},
    }


def default_profile(game_key: str) -> LaunchProfile:
    return LaunchProfile(DEFAULT_PROFILE_ID, "Default", game_key)


@dataclass(slots=True)
class ValidationIssue:
    path: str
    severity: str
    message: str
    auto_repairable: bool = False
    proposed_value: Any = None


@dataclass(slots=True)
class ValidationReport:
    issues: list[ValidationIssue] = field(default_factory=list)
    repaired: dict[str, Any] | None = None

    @property
    def errors(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    @property
    def changed(self) -> bool:
        return self.repaired is not None


class ConfigValidationError(ValueError):
    def __init__(
        self,
        path: Path,
        message: str,
        issues: list[ValidationIssue] | None = None,
    ):
        super().__init__(f"Could not load configuration {path}: {message}")
        self.path = path
        self.issues = issues or []


def _non_negative_number(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _non_negative_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# Optional per-game library metadata: (key, default, validator).
GAME_METADATA_FIELDS = (
    ("playtime_seconds", 0, _non_negative_number),
    ("last_played", 0, _non_negative_number),
    ("launch_count", 0, _non_negative_integer),
    ("favorite", False, lambda value: isinstance(value, bool)),
    ("hidden", False, lambda value: isinstance(value, bool)),
    ("save_backups", {}, lambda value: isinstance(value, dict)),
    ("performance_sessions", [], valid_performance_history),
    # The game's name, kept so a game that is gone can still be named.
    ("name", "", lambda value: isinstance(value, str)),
)
# Optional fields inside a game's "save_backups": (key, default, validator).
SAVE_BACKUP_FIELDS = (
    ("backup_after_exit", False, lambda value: isinstance(value, bool)),
)


class ConfigValidator:
    """Validate the public configuration format and apply lossless repairs."""

    PROFILE_STRINGS = {
        "id",
        "name",
        "game_key",
        "proton_path",
        "mode",
        "executable",
        "command",
        "arguments",
        "working_directory",
        "environment_text",
        "overlay_app_id",
        "gpu_device",
        "lsfg_mode",
        "lsfg_profile",
        "wait_for_executable",
        "followup_mode",
        "followup_executable",
        "followup_command",
        "followup_arguments",
        "dxvk_hud",
        "vkd3d_config",
        "vkd3d_feature_level",
        "dxvk_conf",
        "wine_debug",
        "gamescope_window_mode",
        "gamescope_scaler",
        "gamescope_filter",
        "gamescope_extra_arguments",
        "profile_prefix",
        "pre_launch_command",
        "post_exit_command",
        "wrapper_command",
    }
    PROFILE_BOOLEANS = {
        "pre_launch_abort_on_failure",
        "use_default_proton",
        "use_native_runtime",
        "run_as_admin",
        "launch_through_steam",
        "inject_steam_overlay",
        "apply_online_fix",
        "launch_wemod",
        "enable_gamemode",
        "enable_mangohud",
        "record_performance",
        "enable_gamescope",
        "enable_wayland",
        "prefer_discrete_gpu",
        "dlss_upgrade",
        "dlss_indicator",
        "streamline_upgrade",
        "fsr4_upgrade",
        "fsr4_indicator",
        "xess_upgrade",
        "use_optiscaler",
        "vulkan_reflex",
        "lsfg_performance_mode",
        "enable_hdr",
        "force_nvapi",
        "disable_esync",
        "disable_fsync",
        "use_wined3d",
        "hide_nvidia_gpu",
        "enable_proton_log",
        "force_large_address_aware",
        "prefer_sdl_input",
        "enable_wayland_raw_input",
        "gamescope_adaptive_sync",
        "followup_enabled",
        "wait_for_primary_executable",
        "followup_run_as_admin",
    }
    PROFILE_INTEGERS = {
        "gamescope_game_width",
        "gamescope_game_height",
        "gamescope_output_width",
        "gamescope_output_height",
        "gamescope_refresh_rate",
        "gamescope_fps_limit",
        "gamescope_sharpness",
        "lsfg_multiplier",
        "lsfg_flow_scale",
        "dxvk_frame_rate",
    }

    @classmethod
    def validate(cls, value: Any) -> ValidationReport:
        issues: list[ValidationIssue] = []
        if not isinstance(value, dict):
            return ValidationReport(
                [ValidationIssue("$", "error", "the top-level value must be an object")]
            )
        data = deepcopy(value)
        changed = False
        if data.get("format") != CONFIG_FORMAT:
            issues.append(
                ValidationIssue(
                    "$.format",
                    "error",
                    "this is not the first-public-release configuration format",
                )
            )
        version = data.get("schema_version")
        if version != SCHEMA_VERSION:
            message = (
                "configuration was created by a newer Proton Launcher"
                if isinstance(version, int) and version > SCHEMA_VERSION
                else f"expected schema version {SCHEMA_VERSION}"
            )
            issues.append(ValidationIssue("$.schema_version", "error", message))

        settings = data.get("settings")
        if settings is None:
            settings = default_settings()
            data["settings"] = settings
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings", "warning", "added missing settings", True, settings
                )
            )
        elif not isinstance(settings, dict):
            issues.append(
                ValidationIssue("$.settings", "error", "settings must be an object")
            )
            settings = {}

        defaults = default_settings()
        for key, default in defaults.items():
            if key not in settings:
                settings[key] = deepcopy(default)
                changed = True
                issues.append(
                    ValidationIssue(
                        f"$.settings.{key}",
                        "warning",
                        "added missing setting",
                        True,
                        default,
                    )
                )
        for key in (
            "custom_steam_roots",
            "custom_libraries",
            "custom_proton_locations",
        ):
            cls._validate_path_list(settings, key, issues)
            if isinstance(settings.get(key), list):
                cleaned = list(dict.fromkeys(item for item in settings[key] if item))
                if cleaned != settings[key]:
                    settings[key] = cleaned
                    changed = True
        if not isinstance(settings.get("wemod_launcher_path"), str):
            issues.append(
                ValidationIssue(
                    "$.settings.wemod_launcher_path",
                    "error",
                    "WeMod launcher path must be text",
                )
            )
        if not isinstance(settings.get("steamgriddb_api_key"), str):
            settings["steamgriddb_api_key"] = ""
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.steamgriddb_api_key",
                    "warning",
                    "cleared an invalid SteamGridDB API key",
                    True,
                    "",
                )
            )
        if settings.get("close_behavior") not in {
            "ask",
            "tray",
            "keep-running",
            "stop-and-exit",
        }:
            settings["close_behavior"] = "ask"
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.close_behavior",
                    "warning",
                    "reset invalid close behavior to ask",
                    True,
                    "ask",
                )
            )
        if not isinstance(settings.get("auto_hide_after_launch"), bool):
            issues.append(
                ValidationIssue(
                    "$.settings.auto_hide_after_launch",
                    "error",
                    "auto-hide setting must be true or false",
                )
            )
        if settings.get("library_sort") not in LIBRARY_SORTS:
            settings["library_sort"] = "name"
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.library_sort",
                    "warning",
                    "reset invalid library sort to name",
                    True,
                    "name",
                )
            )
        if not isinstance(settings.get("show_hidden_games"), bool):
            settings["show_hidden_games"] = False
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.show_hidden_games",
                    "warning",
                    "reset invalid hidden-games setting",
                    True,
                    False,
                )
            )
        # Save backup folder and Proton build update notices.
        for key, valid in (
            ("save_backup_location", lambda value: isinstance(value, str)),
            ("check_proton_updates", lambda value: isinstance(value, bool)),
            ("proton_update_last_check", _non_negative_number),
            (
                "proton_update_dismissed",
                lambda value: isinstance(value, list)
                and all(isinstance(item, str) for item in value),
            ),
            ("check_missing_games", lambda value: isinstance(value, bool)),
            (
                "missing_games_dismissed",
                lambda value: isinstance(value, dict)
                and all(isinstance(item, str) for item in value.values()),
            ),
        ):
            if not valid(settings.get(key)):
                settings[key] = deepcopy(defaults[key])
                changed = True
                issues.append(
                    ValidationIssue(
                        f"$.settings.{key}",
                        "warning",
                        f"reset invalid {key.replace('_', ' ')}",
                        True,
                        defaults[key],
                    )
                )
        # Library filters keep the known filter IDs and normalised tags.
        if not valid_filter_setting(settings.get("library_filter")):
            settings["library_filter"] = LibraryFilter.from_setting(
                settings.get("library_filter")
            ).to_setting()
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.library_filter",
                    "warning",
                    "normalised library filter",
                    True,
                    settings["library_filter"],
                )
            )
        if not isinstance(settings.get("show_library_sidebar"), bool):
            settings["show_library_sidebar"] = False
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.show_library_sidebar",
                    "warning",
                    "reset invalid library sidebar setting",
                    True,
                    False,
                )
            )
        if cls._validate_custom_games(settings, issues):
            changed = True
        if cls._validate_new_game_defaults(settings, issues):
            changed = True
        proton = settings.get("default_proton")
        if not isinstance(proton, dict):
            issues.append(
                ValidationIssue(
                    "$.settings.default_proton",
                    "error",
                    "default Proton setting must be an object",
                )
            )
        elif proton.get("mode") not in {"steam", "explicit"}:
            proton["mode"] = "steam"
            proton["path"] = ""
            changed = True
            issues.append(
                ValidationIssue(
                    "$.settings.default_proton.mode",
                    "warning",
                    "reset invalid Proton mode to Steam",
                    True,
                    "steam",
                )
            )
        elif not isinstance(proton.get("path", ""), str):
            issues.append(
                ValidationIssue(
                    "$.settings.default_proton.path",
                    "error",
                    "default Proton path must be text",
                )
            )

        if not isinstance(data.get("last_game", ""), str):
            data["last_game"] = ""
            changed = True
            issues.append(
                ValidationIssue(
                    "$.last_game",
                    "warning",
                    "cleared invalid last-game value",
                    True,
                    "",
                )
            )
        counted_sessions = data.get("counted_sessions", [])
        if not isinstance(counted_sessions, list) or not all(
            isinstance(item, str) for item in counted_sessions
        ):
            data["counted_sessions"] = []
            changed = True
            issues.append(
                ValidationIssue(
                    "$.counted_sessions",
                    "warning",
                    "reset invalid counted-session list",
                    True,
                    [],
                )
            )
        games = data.get("games")
        if games is None:
            games = {}
            data["games"] = games
            changed = True
            issues.append(
                ValidationIssue("$.games", "warning", "added games object", True, {})
            )
        elif not isinstance(games, dict):
            issues.append(
                ValidationIssue("$.games", "error", "games must be an object")
            )
            games = {}
        for game_key, game in games.items():
            game_path = f"$.games.{game_key}"
            if not isinstance(game, dict):
                issues.append(
                    ValidationIssue(game_path, "error", "game must be an object")
                )
                continue
            if not isinstance(game.get("prefix_override", ""), str):
                issues.append(
                    ValidationIssue(
                        f"{game_path}.prefix_override",
                        "error",
                        "prefix override must be text",
                    )
                )
            for key, default, valid in GAME_METADATA_FIELDS:
                if key in game and not valid(game[key]):
                    game[key] = deepcopy(default)
                    changed = True
                    issues.append(
                        ValidationIssue(
                            f"{game_path}.{key}",
                            "warning",
                            f"reset invalid {key.replace('_', ' ')}",
                            True,
                            default,
                        )
                    )
            # Tags and notes (library_view): cleaned and capped, not dropped.
            for key, normalize in (
                ("tags", normalize_tags),
                ("notes", normalize_notes),
            ):
                if key in game and game[key] != (cleaned := normalize(game[key])):
                    game[key] = cleaned
                    changed = True
                    issues.append(
                        ValidationIssue(
                            f"{game_path}.{key}",
                            "warning",
                            f"normalised {key}",
                            True,
                            cleaned,
                        )
                    )
            backups = game.get("save_backups")
            for key, default, valid in SAVE_BACKUP_FIELDS:
                if isinstance(backups, dict) and key in backups:
                    if not valid(backups[key]):
                        backups[key] = default
                        changed = True
                        issues.append(
                            ValidationIssue(
                                f"{game_path}.save_backups.{key}",
                                "warning",
                                f"reset invalid {key.replace('_', ' ')}",
                                True,
                                default,
                            )
                        )
            profiles = game.get("profiles")
            if profiles is None:
                profiles = {}
                game["profiles"] = profiles
                changed = True
            if not isinstance(profiles, dict):
                issues.append(
                    ValidationIssue(
                        f"{game_path}.profiles", "error", "profiles must be an object"
                    )
                )
                continue
            if DEFAULT_PROFILE_ID not in profiles:
                profiles[DEFAULT_PROFILE_ID] = default_profile(game_key).to_dict()
                changed = True
                issues.append(
                    ValidationIssue(
                        f"{game_path}.profiles.default",
                        "warning",
                        "created missing Default profile",
                        True,
                        profiles[DEFAULT_PROFILE_ID],
                    )
                )
            for profile_id, profile in profiles.items():
                if cls._validate_profile(
                    profile,
                    game_key,
                    profile_id,
                    f"{game_path}.profiles.{profile_id}",
                    issues,
                ):
                    changed = True
            last_profile = game.get("last_profile_id", DEFAULT_PROFILE_ID)
            if not isinstance(last_profile, str) or last_profile not in profiles:
                game["last_profile_id"] = DEFAULT_PROFILE_ID
                changed = True
        repaired = (
            data if changed and not any(i.severity == "error" for i in issues) else None
        )
        return ValidationReport(issues, repaired)

    @staticmethod
    def _validate_path_list(
        settings: dict[str, Any], key: str, issues: list[ValidationIssue]
    ) -> None:
        value = settings.get(key)
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            issues.append(
                ValidationIssue(
                    f"$.settings.{key}",
                    "error",
                    "location list must contain only text paths",
                )
            )

    @staticmethod
    def _validate_custom_games(
        settings: dict[str, Any], issues: list[ValidationIssue]
    ) -> bool:
        """Check "Add game…" records; returns whether duplicates were removed."""
        value = settings.get("custom_games")
        if not isinstance(value, list) or not all(
            isinstance(item, dict)
            and all(
                isinstance(item.get(name), str)
                for name in ("id", "name", "executable", "prefix")
            )
            and item["id"].strip()
            for item in value
        ):
            issues.append(
                ValidationIssue(
                    "$.settings.custom_games",
                    "error",
                    "custom games must be objects with text id, name, executable "
                    "and prefix values",
                )
            )
            return False
        # The ID is part of the game key; a copied entry would share profiles.
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in value:
            if item["id"] not in seen:
                seen.add(item["id"])
                unique.append(item)
        if len(unique) == len(value):
            return False
        settings["custom_games"] = unique
        issues.append(
            ValidationIssue(
                "$.settings.custom_games",
                "warning",
                "removed custom games with duplicate IDs",
                True,
                unique,
            )
        )
        return True

    @classmethod
    def _validate_new_game_defaults(
        cls, settings: dict[str, Any], issues: list[ValidationIssue]
    ) -> bool:
        """Keep only allowed, valid fields in the new-game profile template."""
        value = settings.get("new_game_defaults")

        def profile_errors(data: dict[str, Any]) -> set[str]:
            found: list[ValidationIssue] = []
            cls._validate_profile(deepcopy(data), "", "", "$.template", found)
            return {
                issue.path.rsplit(".", 1)[-1]
                for issue in found
                if issue.severity == "error" or issue.auto_repairable
            }

        cleaned, dropped = clean_new_game_defaults(value, profile_errors)
        if not dropped:
            return False
        settings["new_game_defaults"] = cleaned
        issues.append(
            ValidationIssue(
                "$.settings.new_game_defaults",
                "warning",
                "removed fields a new game's profile cannot start with: "
                + ", ".join(dropped),
                True,
                cleaned,
            )
        )
        return True

    @classmethod
    def _validate_profile(
        cls,
        profile: Any,
        game_key: str,
        profile_id: str,
        path: str,
        issues: list[ValidationIssue],
    ) -> bool:
        if not isinstance(profile, dict):
            issues.append(ValidationIssue(path, "error", "profile must be an object"))
            return False
        changed = False
        if "wemod_dll_overrides" in profile:
            del profile["wemod_dll_overrides"]
            changed = True
            issues.append(
                ValidationIssue(
                    f"{path}.wemod_dll_overrides",
                    "warning",
                    "removed obsolete custom WeMod DLL overrides",
                    True,
                )
            )
        expected = default_profile(game_key).to_dict()
        missing_fields: list[str] = []
        for key, default in expected.items():
            if key not in profile:
                profile[key] = deepcopy(default)
                changed = True
                missing_fields.append(key)
        if missing_fields:
            issues.append(
                ValidationIssue(
                    path,
                    "warning",
                    "added missing profile fields: " + ", ".join(missing_fields),
                    True,
                )
            )
        if profile.get("id") != profile_id:
            profile["id"] = profile_id
            changed = True
        if profile.get("game_key") != game_key:
            profile["game_key"] = game_key
            changed = True
        if profile_id == DEFAULT_PROFILE_ID:
            if profile.get("name") != "Default":
                profile["name"] = "Default"
                changed = True
        for key in cls.PROFILE_STRINGS:
            if not isinstance(profile.get(key), str):
                issues.append(
                    ValidationIssue(f"{path}.{key}", "error", f"{key} must be text")
                )
        own_prefix = profile.get("profile_prefix")
        if (
            isinstance(own_prefix, str)
            and own_prefix.strip()
            and not Path(os.path.expanduser(own_prefix.strip())).is_absolute()
        ):
            profile["profile_prefix"] = ""
            changed = True
            issues.append(
                ValidationIssue(
                    f"{path}.profile_prefix",
                    "warning",
                    "cleared a profile prefix that is not an absolute path",
                    True,
                    "",
                )
            )
        for key in cls.PROFILE_BOOLEANS:
            if not isinstance(profile.get(key), bool):
                issues.append(
                    ValidationIssue(
                        f"{path}.{key}", "error", f"{key} must be true or false"
                    )
                )
        if profile.get("use_native_runtime"):
            incompatible = {
                "use_default_proton": False,
                "run_as_admin": False,
                "launch_through_steam": False,
                "apply_online_fix": False,
                "launch_wemod": False,
                "followup_run_as_admin": False,
            }
            repaired = [
                key for key, expected_value in incompatible.items() if profile.get(key)
            ]
            if repaired:
                for key in repaired:
                    profile[key] = incompatible[key]
                changed = True
                issues.append(
                    ValidationIssue(
                        path,
                        "warning",
                        "disabled Proton-only fields in a native-runtime profile: "
                        + ", ".join(repaired),
                        True,
                    )
                )
        for key in cls.PROFILE_INTEGERS:
            value = profile.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                issues.append(
                    ValidationIssue(
                        f"{path}.{key}",
                        "error",
                        f"{key} must be a non-negative integer",
                    )
                )
        allowed_values = {
            "mode": {"executable", "command"},
            "followup_mode": {"executable", "command"},
            "dxvk_hud": {"off", "fps", "1", "full"},
            "gamescope_window_mode": {"borderless", "fullscreen", "windowed"},
            "gamescope_scaler": {"auto", "integer", "fit", "fill", "stretch"},
            "gamescope_filter": {"linear", "nearest", "fsr", "nis", "pixel"},
            "lsfg_mode": {"auto", "off", "profile", "custom"},
            "vkd3d_feature_level": {"", *FEATURE_LEVELS},
        }
        for key, allowed in allowed_values.items():
            if profile.get(key) not in allowed:
                issues.append(
                    ValidationIssue(
                        f"{path}.{key}",
                        "error",
                        f"{key} must be one of: {', '.join(sorted(allowed))}",
                    )
                )
        if (
            isinstance(profile.get("gamescope_sharpness"), int)
            and not 0 <= profile["gamescope_sharpness"] <= 20
        ):
            issues.append(
                ValidationIssue(
                    f"{path}.gamescope_sharpness",
                    "error",
                    "gamescope_sharpness must be between 0 and 20",
                )
            )
        # Pre-launch and post-exit command timeouts (launch_hooks.py).
        for key in ("pre_launch_timeout", "post_exit_timeout"):
            if not valid_hook_timeout(profile.get(key)):
                profile[key] = HOOK_DEFAULT_TIMEOUT
                changed = True
                issues.append(
                    ValidationIssue(
                        f"{path}.{key}",
                        "warning",
                        f"reset {key.replace('_', ' ')} to {HOOK_DEFAULT_TIMEOUT}",
                        True,
                        HOOK_DEFAULT_TIMEOUT,
                    )
                )
        # Structured DLL overrides (dll_overrides.py): normalise names and drop
        # entries Wine cannot use.
        overrides, repaired = clean_dll_overrides(profile.get("dll_overrides"))
        if repaired:
            profile["dll_overrides"] = overrides
            changed = True
            issues.append(
                ValidationIssue(
                    f"{path}.dll_overrides",
                    "warning",
                    "normalized DLL overrides and removed invalid entries",
                    True,
                    overrides,
                )
            )
        delay = profile.get("followup_delay")
        if not isinstance(delay, int | float) or isinstance(delay, bool) or delay < 0:
            issues.append(
                ValidationIssue(
                    f"{path}.followup_delay",
                    "error",
                    "follow-up delay must be a non-negative number",
                )
            )
        return changed


class ConfigStore:
    def __init__(self, path: Path | None = None, read_only: bool = False):
        self.path = path or Path.home() / ".config" / "proton-launcher" / "config.json"
        self.read_only = read_only
        self.data = default_config()
        self.validation_issues: list[ValidationIssue] = []
        self.load()

    @property
    def settings(self) -> dict[str, Any]:
        return self.data["settings"]

    def load(self) -> None:
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except json.JSONDecodeError as exc:
            raise ConfigValidationError(
                self.path,
                f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}",
            ) from exc
        except OSError as exc:
            raise ConfigValidationError(self.path, str(exc)) from exc
        report = ConfigValidator.validate(loaded)
        if report.errors:
            details = "; ".join(
                f"{issue.path}: {issue.message}" for issue in report.errors
            )
            raise ConfigValidationError(self.path, details, report.issues)
        self.data = report.repaired or loaded
        self.validation_issues = report.issues
        if report.repaired is not None:
            self.save(create_backup=True)

    def save(self, create_backup: bool = True) -> None:
        if self.read_only:
            return
        report = ConfigValidator.validate(self.data)
        if report.errors:
            details = "; ".join(
                f"{issue.path}: {issue.message}" for issue in report.errors
            )
            raise ConfigValidationError(self.path, details, report.issues)
        if report.repaired is not None:
            self.data = report.repaired
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if create_backup and self.path.exists():
            self._rotate_backups()
        fd, temporary = tempfile.mkstemp(
            prefix="config-", suffix=".json", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _rotate_backups(self) -> None:
        for number in range(3, 1, -1):
            older = self.path.with_name(f"{self.path.name}.bak.{number - 1}")
            newer = self.path.with_name(f"{self.path.name}.bak.{number}")
            if older.exists():
                os.replace(older, newer)
        shutil.copy2(self.path, self.path.with_name(f"{self.path.name}.bak.1"))

    def new_game_profile(
        self, game_key: str, template: LaunchProfile | None = None
    ) -> LaunchProfile:
        """The Default profile ensure_game would store; stores nothing."""
        # Settings → New game defaults; never applied to existing games.
        profile = apply_new_game_defaults(
            template or default_profile(game_key),
            self.settings.get("new_game_defaults"),
        )
        profile.id = DEFAULT_PROFILE_ID
        profile.name = "Default"
        profile.game_key = game_key
        return profile

    def ensure_game(self, game_key: str, template: LaunchProfile | None = None) -> None:
        if game_key in self.data["games"]:
            return
        profile = self.new_game_profile(game_key, template)
        self.data["games"][game_key] = {
            "prefix_override": "",
            "last_profile_id": DEFAULT_PROFILE_ID,
            "profiles": {DEFAULT_PROFILE_ID: profile.to_dict()},
        }
        self.save()

    def game_data(self, game_key: str) -> dict[str, Any]:
        self.ensure_game(game_key)
        return self.data["games"][game_key]

    def profiles(self, game_key: str) -> list[LaunchProfile]:
        game = self.game_data(game_key)
        return [LaunchProfile.from_dict(item) for item in game["profiles"].values()]

    def put_profile(self, profile: LaunchProfile) -> None:
        game = self.game_data(profile.game_key)
        if profile.id == DEFAULT_PROFILE_ID:
            profile.name = "Default"
        game["profiles"][profile.id] = profile.to_dict()
        game["last_profile_id"] = profile.id
        self.save()

    def delete_profile(self, profile: LaunchProfile) -> None:
        if profile.id == DEFAULT_PROFILE_ID:
            raise ValueError("The Default profile cannot be deleted")
        game = self.game_data(profile.game_key)
        game["profiles"].pop(profile.id, None)
        game["last_profile_id"] = DEFAULT_PROFILE_ID
        self.save()

    def record_playtime(
        self, game_key: str, seconds: float, ended_at: float, session_id: str = ""
    ) -> bool:
        """Add a finished session; ``ended_at`` is a Unix timestamp.

        A session ID already in ``counted_sessions`` is ignored, so a session
        whose record could not be marked as counted is never added twice.
        Returns whether the session was added.
        """
        counted = self.data.setdefault("counted_sessions", [])
        if session_id:
            if session_id in counted:
                return False
            counted.append(session_id)
            del counted[:-COUNTED_SESSION_LIMIT]
        game = self.game_data(game_key)
        game["playtime_seconds"] = float(game.get("playtime_seconds", 0)) + max(
            0.0, float(seconds)
        )
        game["launch_count"] = int(game.get("launch_count", 0)) + 1
        game["last_played"] = max(float(game.get("last_played", 0)), float(ended_at))
        return True

    def prefix_override(self, game_key: str) -> str:
        return str(self.game_data(game_key).get("prefix_override", ""))

    def set_prefix_override(self, game_key: str, path: str) -> None:
        self.game_data(game_key)["prefix_override"] = path
        self.save()

    def set_profile_prefix(self, game_key: str, profile_id: str, path: str) -> None:
        """Set one stored profile's own prefix without saving other edits."""
        profiles = self.game_data(game_key)["profiles"]
        if profile_id not in profiles:
            raise ValueError("Save the profile first")
        profiles[profile_id]["profile_prefix"] = path
        self.save()
