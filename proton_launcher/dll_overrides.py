# SPDX-License-Identifier: GPL-3.0-only
"""Parse, normalise, and merge Wine DLL overrides (``WINEDLLOVERRIDES``).

A profile can keep a structured list of overrides (``LaunchProfile.dll_overrides``,
DLL name → load order). The game's final ``WINEDLLOVERRIDES`` combines, per DLL,
from lowest to highest precedence:

1. the online-fix defaults, when **Apply online-fix overrides** is on;
2. ``WINEDLLOVERRIDES`` from the profile environment text (or the launcher's
   own environment when the text does not set it);
3. the structured list.

So a structured entry always wins for its DLL, and the environment text wins
over the online-fix defaults. Profiles without structured entries keep the
older behaviour exactly: online-fix replaces the whole variable, otherwise the
environment value is passed through untouched.

WeMod's own override (``version=n,b``) applies to the WeMod process only and
is never merged into the game's value.
"""

from __future__ import annotations

from collections.abc import Mapping

from .models import DEFAULT_NON_STEAM_WINEDLLOVERRIDES

# Load orders offered for a structured entry, with labels for the editor.
# The empty mode disables the DLL.
MODES: tuple[tuple[str, str], ...] = (
    ("n,b", "Native, then builtin (n,b)"),
    ("b,n", "Builtin, then native (b,n)"),
    ("n", "Native only (n)"),
    ("b", "Builtin only (b)"),
    ("", "Disabled"),
)
MODE_VALUES = frozenset(mode for mode, _label in MODES)
_FORBIDDEN = frozenset(";=,\"'\n\r\t")


def normalize_name(name: str) -> str:
    """Lower-case a DLL name and drop a ``.dll`` suffix.

    Wine compares override names case-insensitively and accepts names with or
    without ``.dll``; other suffixes (``steam.exe``, ``winex11.drv``) stay.
    Returns "" for a name that cannot be used in an override.
    """
    # str.lower() is locale-independent, so "I" never becomes a dotless ı.
    value = name.strip().lower()
    if value.endswith(".dll"):
        value = value[:-4].rstrip()
    if not value or any(character in _FORBIDDEN for character in value):
        return ""
    return value


def normalize_mode(mode: str) -> str:
    """Remove spaces from a load order such as ``" n , b "``."""
    return "".join(mode.split()).lower()


def parse_overrides(value: str) -> dict[str, str]:
    """Parse a ``WINEDLLOVERRIDES`` value into normalised name → load order.

    Entries are ``name1,name2=order`` separated by ``;``. An entry without
    ``=`` is ignored, as Wine ignores it. A later entry for the same DLL
    replaces an earlier one.
    """
    result: dict[str, str] = {}
    for entry in value.split(";"):
        names, separator, mode = entry.partition("=")
        if not separator:
            continue
        order = normalize_mode(mode)
        for raw in names.split(","):
            name = normalize_name(raw)
            if name:
                result.pop(name, None)
                result[name] = order
    return result


def format_overrides(overrides: Mapping[str, str]) -> str:
    """Render overrides as a ``WINEDLLOVERRIDES`` value."""
    return ";".join(f"{name}={mode}" for name, mode in overrides.items())


def merge_overrides(*layers: Mapping[str, str]) -> dict[str, str]:
    """Merge override layers; a later layer wins for each DLL.

    A DLL keeps the position where it first appeared.
    """
    result: dict[str, str] = {}
    for layer in layers:
        for name, mode in layer.items():
            key = normalize_name(name)
            if key:
                result[key] = normalize_mode(mode)
    return result


def clean_overrides(value: object) -> tuple[dict[str, str], bool]:
    """Repair a stored structured list; returns it and whether it changed.

    Names are normalised, unknown load orders and unusable names are dropped,
    and anything that is not an object becomes an empty list.
    """
    if not isinstance(value, dict):
        return {}, True
    cleaned: dict[str, str] = {}
    for raw_name, raw_mode in value.items():
        if not isinstance(raw_name, str) or not isinstance(raw_mode, str):
            continue
        name = normalize_name(raw_name)
        mode = normalize_mode(raw_mode)
        if name and mode in MODE_VALUES:
            cleaned[name] = mode
    return cleaned, cleaned != value


def game_dll_overrides(
    structured: Mapping[str, str],
    environment_value: str | None,
    apply_online_fix: bool,
) -> str | None:
    """The game's final ``WINEDLLOVERRIDES``, or None to leave it unset.

    ``environment_value`` is the value after the profile environment text was
    applied (None when unset).
    """
    if not structured:
        if apply_online_fix:
            return DEFAULT_NON_STEAM_WINEDLLOVERRIDES
        return environment_value
    layers: list[Mapping[str, str]] = []
    if apply_online_fix:
        layers.append(parse_overrides(DEFAULT_NON_STEAM_WINEDLLOVERRIDES))
    if environment_value:
        layers.append(parse_overrides(environment_value))
    layers.append(structured)
    return format_overrides(merge_overrides(*layers))


def describe_overrides(overrides: Mapping[str, str]) -> str:
    """Short human text, for example ``dxgi=n,b; winmm=disabled``."""
    if not overrides:
        return ""
    return "; ".join(
        f"{name}={mode or 'disabled'}" for name, mode in sorted(overrides.items())
    )


def mode_label(mode: str) -> str:
    return next((label for value, label in MODES if value == mode), mode)
