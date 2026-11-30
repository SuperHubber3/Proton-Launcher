# SPDX-License-Identifier: GPL-3.0-only
"""Settings a brand-new game's Default profile starts with.

The template is a partial profile dict in ``settings["new_game_defaults"]``:
field name -> value, for any :class:`LaunchProfile` field except the ones
below, which belong to one game (what to run, where, with which Proton) or
run commands. New ``LaunchProfile`` fields are allowed automatically.

It applies when a game gets its first profiles (``ConfigStore.ensure_game``)
and to "New profile". Existing profiles never change, and profiles made by
the mod manager setup, ProtonDB reports, imports and launch history do not
use it.

The wrapper command may be part of the template: the Settings tab shows it.
Pre-launch and post-exit commands may not: a command that runs for every new
game without the game's profile showing it would be too easy to forget.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import MISSING, fields, replace
from typing import Any

from .models import LaunchProfile

SETTINGS_KEY = "new_game_defaults"

EXCLUDED_FIELDS = frozenset(
    {
        # Identity.
        "id",
        "name",
        "game_key",
        # Which Proton: Steam's default, or the build that created a prefix.
        "proton_path",
        "use_default_proton",
        "use_native_runtime",
        # What runs, from where; these come from the game.
        "mode",
        "executable",
        "command",
        "arguments",
        "working_directory",
        "overlay_app_id",
        "profile_prefix",
        # Only valid for some games.
        "launch_through_steam",
        "inject_steam_overlay",
        "apply_online_fix",
        "launch_wemod",
        "run_as_admin",
        # Per-game DLL overrides (dll_overrides.py) name DLLs in that game's
        # folder.
        "dll_overrides",
        # Follow-up launches name the game's own programs.
        "followup_enabled",
        "wait_for_executable",
        "wait_for_primary_executable",
        "followup_delay",
        "followup_mode",
        "followup_executable",
        "followup_command",
        "followup_arguments",
        "followup_run_as_admin",
        # Host commands run code; only the wrapper may be a default.
        "pre_launch_command",
        "pre_launch_abort_on_failure",
        "pre_launch_timeout",
        "post_exit_command",
        "post_exit_timeout",
    }
)


def _defaults() -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in fields(LaunchProfile):
        if item.default is not MISSING:
            result[item.name] = item.default
        elif item.default_factory is not MISSING:
            result[item.name] = item.default_factory()
    return result


def template_fields() -> tuple[str, ...]:
    """Every LaunchProfile field a template may set."""
    return tuple(
        item.name for item in fields(LaunchProfile) if item.name not in EXCLUDED_FIELDS
    )


def _same_type(value: Any, default: Any) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, int | float) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list | tuple | dict):
        return isinstance(value, type(default))
    return default is None or isinstance(value, type(default))


def clean_new_game_defaults(
    value: Any,
    profile_errors: Callable[[dict[str, Any]], set[str]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Keep the template's allowed, well-typed fields.

    ``profile_errors`` takes a whole profile dict and returns the names of
    fields that fail profile validation (ConfigValidator passes its rules, so
    allowed values such as DXVK HUD modes are checked too). Returns the clean
    template and what was dropped.
    """
    if not isinstance(value, dict):
        return {}, ["(not an object)"]
    defaults = _defaults()
    allowed = set(template_fields())
    cleaned: dict[str, Any] = {}
    dropped: list[str] = []
    for key, item in value.items():
        if key not in allowed or not _same_type(item, defaults.get(key)):
            dropped.append(str(key))
            continue
        cleaned[key] = item
    if profile_errors is not None and cleaned:
        merged = {**defaults, "id": "", "name": "", "game_key": "", **cleaned}
        for key in sorted(profile_errors(merged) & cleaned.keys()):
            del cleaned[key]
            dropped.append(key)
    return cleaned, dropped


def template_from_profile(profile: LaunchProfile) -> dict[str, Any]:
    """The template fields where ``profile`` differs from a blank profile."""
    defaults = _defaults()
    return {
        name: getattr(profile, name)
        for name in template_fields()
        if getattr(profile, name) != defaults.get(name)
    }


def template_profile(template: Mapping[str, Any]) -> LaunchProfile:
    """A profile to edit the template with (Proton launch, no game)."""
    cleaned, _ = clean_new_game_defaults(dict(template))
    return replace(LaunchProfile("", "New game defaults", ""), **deepcopy(cleaned))


def apply_new_game_defaults(
    profile: LaunchProfile, template: Mapping[str, Any] | None
) -> LaunchProfile:
    """A copy of a new game's profile with the template applied.

    Game-specific fields of ``profile`` (executable, Proton choice, overlay
    app ID) are kept: the template cannot contain them.
    """
    cleaned, _ = clean_new_game_defaults(dict(template or {}))
    if not cleaned:
        return profile
    # Copies, so a dict or list value is not shared with the settings.
    result = replace(profile, **deepcopy(cleaned))
    if result.use_native_runtime and result.enable_hdr and not result.enable_gamescope:
        # Native games get HDR only through Gamescope; the launch would fail.
        result.enable_hdr = False
    return result
