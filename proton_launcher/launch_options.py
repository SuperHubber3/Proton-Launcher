# SPDX-License-Identifier: GPL-3.0-only
"""Turn a Steam launch-options string into launch profile settings.

Steam runs launch options through a shell with ``%command%`` replaced by the
game command. Text before ``%command%`` is environment assignments and
wrapper programs; text after it is game arguments. This module never runs a
shell: it splits the string with :mod:`shlex` and maps what it recognizes to
:class:`LaunchProfile` fields. Everything else is reported as not applied.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field, replace
from typing import Any

from .launch_hooks import HOOK_FIELDS
from .models import LaunchProfile
from .upscalers import UPSCALER_SWITCHES

COMMAND_TOKEN = "%command%"
ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
SHELL_OPERATORS = frozenset(
    {";", ";;", "&", "&&", "|", "||", "|&", "(", ")", "<", ">", ">>", ">&", "<&"}
)
FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})

# Environment variables with a profile switch: name -> (field, label).
BOOLEAN_VARIABLES: dict[str, tuple[str, str]] = {
    "PROTON_ENABLE_NVAPI": ("force_nvapi", "Force NVAPI"),
    "PROTON_FORCE_NVAPI": ("force_nvapi", "Force NVAPI"),
    "PROTON_NO_ESYNC": ("disable_esync", "Disable esync"),
    "PROTON_NO_FSYNC": ("disable_fsync", "Disable fsync"),
    "PROTON_USE_WINED3D": ("use_wined3d", "Use WineD3D"),
    "PROTON_USE_WINED3D11": ("use_wined3d", "Use WineD3D"),
    "PROTON_LOG": ("enable_proton_log", "Proton log"),
    "PROTON_ENABLE_WAYLAND": ("enable_wayland", "Wayland"),
    "PROTON_USE_WAYLAND": ("enable_wayland", "Wayland"),
    "PROTON_ENABLE_HDR": ("enable_hdr", "HDR"),
    "PROTON_FORCE_LARGE_ADDRESS_AWARE": (
        "force_large_address_aware",
        "Force large address aware",
    ),
    "PROTON_PREFER_SDL": ("prefer_sdl_input", "Prefer SDL input"),
    "PROTON_USE_SDL": ("prefer_sdl_input", "Prefer SDL input"),
    "WAYLANDDRV_RAWINPUT": ("enable_wayland_raw_input", "Wayland raw input"),
    "MANGOHUD": ("enable_mangohud", "MangoHud"),
}
# Upscaler switches keep a version pin ("PROTON_DLSS_UPGRADE=310.2.1") in the
# environment; the runner leaves a pinned value in place.
UPSCALER_VARIABLES: dict[str, tuple[str, str]] = {
    switch.variable: (switch.field, switch.label) for switch in UPSCALER_SWITCHES
}
DXVK_HUD_VALUES = frozenset({"fps", "1", "full"})
# Other variables a report may set: game, Wine and graphics-driver settings
# only. Launch options come from other people and the profile's environment
# reaches host programs (the runner, Gamescope, wrappers), so loader and
# interpreter variables (LD_PRELOAD, PYTHONPATH, PATH, ...) are dropped.
ENVIRONMENT_PREFIXES = (
    "PROTON_",
    "DXVK_",
    "VKD3D_",
    "WINE_",
    "__GL_",
    "__NV_",
    "NV_",
    "RADV_",
    "AMD_",
    "ANV_",
    "INTEL_",
    "MESA_",
    "mesa_",
    "GALLIUM_",
    "LIBGL_",
    "DRI_",
    "VK_",
    "ENABLE_",
    "DISABLE_",
    "VKBASALT",
    "MANGOHUD",
    "WAYLANDDRV_",
    "SDL_",
    "PULSE_",
    "STAGING_",
    "LC_",
)
ENVIRONMENT_NAMES = frozenset(
    {
        "WINEDLLOVERRIDES",
        "WINEDEBUG",
        "WINEESYNC",
        "WINEFSYNC",
        "vblank_mode",
        "LANG",
        "LANGUAGE",
        "TZ",
    }
)
# Within those, names that pick files or code to load (VK_ICD_FILENAMES,
# SDL_DYNAMIC_API, VK_LAYER_PATH, ...).
ENVIRONMENT_DENIED_PARTS = (
    "PATH",
    "FILE",
    "LIBRARY",
    "PRELOAD",
    "DYNAMIC_API",
    "_DIR",
    "PREFIX",
)
# Wrapper programs placed before %command%: name -> (field, label).
WRAPPERS: dict[str, tuple[str, str]] = {
    "gamemoderun": ("enable_gamemode", "GameMode"),
    "mangohud": ("enable_mangohud", "MangoHud"),
    "prime-run": ("prefer_discrete_gpu", "Prefer the discrete GPU"),
}
IGNORED_PREFIX_WORDS = frozenset({"env", "export"})

GAMESCOPE_INTEGER_FLAGS: dict[str, tuple[str, str]] = {
    "-w": ("gamescope_game_width", "game width"),
    "--nested-width": ("gamescope_game_width", "game width"),
    "-h": ("gamescope_game_height", "game height"),
    "--nested-height": ("gamescope_game_height", "game height"),
    "-W": ("gamescope_output_width", "output width"),
    "--output-width": ("gamescope_output_width", "output width"),
    "-H": ("gamescope_output_height", "output height"),
    "--output-height": ("gamescope_output_height", "output height"),
    "-r": ("gamescope_refresh_rate", "refresh rate"),
    "--nested-refresh": ("gamescope_refresh_rate", "refresh rate"),
    "--framerate-limit": ("gamescope_fps_limit", "frame rate limit"),
}
GAMESCOPE_SWITCHES: dict[str, tuple[str, Any, str]] = {
    "-f": ("gamescope_window_mode", "fullscreen", "fullscreen"),
    "--fullscreen": ("gamescope_window_mode", "fullscreen", "fullscreen"),
    "-b": ("gamescope_window_mode", "borderless", "borderless"),
    "--borderless": ("gamescope_window_mode", "borderless", "borderless"),
    "--adaptive-sync": ("gamescope_adaptive_sync", True, "adaptive sync"),
    "--hdr-enabled": ("enable_hdr", True, "HDR"),
    "--mangoapp": ("enable_mangohud", True, "MangoHud"),
    # Options from gamescope 3.11 and older.
    "-U": ("gamescope_filter", "fsr", "FSR upscaling"),
    "--fsr-upscaling": ("gamescope_filter", "fsr", "FSR upscaling"),
    "-Y": ("gamescope_filter", "nis", "NIS upscaling"),
    "--nis-upscaling": ("gamescope_filter", "nis", "NIS upscaling"),
    "-i": ("gamescope_scaler", "integer", "integer scaling"),
    "--integer-scale": ("gamescope_scaler", "integer", "integer scaling"),
    "-n": ("gamescope_filter", "nearest", "nearest-neighbour filter"),
    "--nearest-neighbor-filter": (
        "gamescope_filter",
        "nearest",
        "nearest-neighbour filter",
    ),
}
GAMESCOPE_CHOICE_FLAGS: dict[str, tuple[str, frozenset[str], str]] = {
    "-S": (
        "gamescope_scaler",
        frozenset({"auto", "integer", "fit", "fill", "stretch"}),
        "scaler",
    ),
    "--scaler": (
        "gamescope_scaler",
        frozenset({"auto", "integer", "fit", "fill", "stretch"}),
        "scaler",
    ),
    "-F": (
        "gamescope_filter",
        frozenset({"linear", "nearest", "fsr", "nis", "pixel"}),
        "filter",
    ),
    "--filter": (
        "gamescope_filter",
        frozenset({"linear", "nearest", "fsr", "nis", "pixel"}),
        "filter",
    ),
}
GAMESCOPE_SHARPNESS_FLAGS = frozenset({"--sharpness", "--fsr-sharpness"})
GAMESCOPE_MAX_SHARPNESS = 20
SHORT_ATTACHED_VALUE = re.compile(r"^(-[whWHrSF])(.+)$")


@dataclass(slots=True)
class ParsedLaunchOptions:
    """Profile settings recognized in one launch-options string."""

    source: str = ""
    # LaunchProfile field name -> value.
    changes: dict[str, Any] = field(default_factory=dict)
    environment: dict[str, str] = field(default_factory=dict)
    arguments: list[str] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    not_applied: list[str] = field(default_factory=list)
    has_command: bool = False

    @property
    def empty(self) -> bool:
        return not (
            self.changes or self.environment or self.arguments or self.not_applied
        )


def _split(text: str) -> tuple[list[str], str]:
    """Split like a POSIX shell; shell operators become separate tokens."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer), ""
    except ValueError as exc:
        # An unclosed quote: fall back to whitespace splitting.
        return text.split(), f"Quotes are unbalanced ({exc}); split on spaces instead"


def importable_variable(name: str) -> bool:
    """Whether a report may set environment variable ``name``."""
    if name not in ENVIRONMENT_NAMES and not name.startswith(ENVIRONMENT_PREFIXES):
        return False
    upper = name.upper()  # names are ASCII (ENV_ASSIGNMENT)
    return not any(part in upper for part in ENVIRONMENT_DENIED_PARTS)


def _truthy(value: str) -> bool:
    return value.strip().casefold() not in FALSE_VALUES


def _display(tokens: list[str]) -> str:
    """Tokens for people to read: quoted only where spaces would mislead."""
    return " ".join(
        shlex.quote(token) if not token or any(c.isspace() for c in token) else token
        for token in tokens
    )


class _Parser:
    def __init__(self, result: ParsedLaunchOptions):
        self.result = result
        self.unknown: list[str] = []

    def set(self, name: str, value: Any, description: str) -> None:
        self.result.changes[name] = value
        self.result.applied.append(description)

    def flush_unknown(self) -> None:
        if self.unknown:
            self.result.not_applied.append(
                f"{_display(self.unknown)} (unknown wrapper or command)"
            )
            self.unknown = []

    def environment(self, name: str, value: str) -> None:
        assignment = f"{name}={value}"
        if "$" in value or "`" in value:
            self.result.not_applied.append(
                f"{assignment} (uses shell expansion, which profiles do not run)"
            )
            return
        if value.startswith(("/", "~")):
            self.result.not_applied.append(
                f"{assignment} (points to a file on the reporter's computer)"
            )
            return
        if name in BOOLEAN_VARIABLES and value.strip() == "1":
            field_name, label = BOOLEAN_VARIABLES[name]
            self.set(field_name, True, f"{assignment} → {label}")
            return
        if name in UPSCALER_VARIABLES and _truthy(value):
            field_name, label = UPSCALER_VARIABLES[name]
            if value.strip() != "1":
                # Keep the version pin; the switch alone would request "1".
                self.result.environment[name] = value
            self.set(field_name, True, f"{assignment} → {label}")
            return
        if name == "DXVK_HUD" and value.strip() in DXVK_HUD_VALUES:
            self.set("dxvk_hud", value.strip(), f"{assignment} → DXVK HUD")
            return
        if not importable_variable(name):
            self.result.not_applied.append(
                f"{assignment} (not a game or graphics setting; other "
                "environment variables are not imported)"
            )
            return
        self.result.environment[name] = value
        self.result.applied.append(f"{assignment} → environment")

    def gamescope(self, tokens: list[str]) -> None:
        """Map gamescope options; options without a profile field stay extra."""
        self.set("enable_gamescope", True, "gamescope → Gamescope")
        mode = "windowed"
        extra: list[str] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            flag, attached = token, None
            if token.startswith("--") and "=" in token:
                flag, attached = token.split("=", 1)
            else:
                match = SHORT_ATTACHED_VALUE.match(token)
                if match:
                    flag, attached = match.groups()
            takes_value = (
                flag in GAMESCOPE_INTEGER_FLAGS
                or flag in GAMESCOPE_CHOICE_FLAGS
                or flag in GAMESCOPE_SHARPNESS_FLAGS
            )
            if not takes_value and attached is None and flag in GAMESCOPE_SWITCHES:
                field_name, value, label = GAMESCOPE_SWITCHES[flag]
                if field_name == "gamescope_window_mode":
                    mode = value
                else:
                    self.set(field_name, value, f"gamescope {flag} → {label}")
                index += 1
                continue
            if not takes_value:
                extra.append(token)
                index += 1
                continue
            if attached is None:
                if index + 1 >= len(tokens):
                    extra.append(token)
                    index += 1
                    continue
                value_text = tokens[index + 1]
                original = [token, value_text]
                index += 2
            else:
                value_text = attached
                original = [token]
                index += 1
            if not self._gamescope_value(flag, value_text):
                extra.extend(original)
        self.set("gamescope_window_mode", mode, f"gamescope window mode → {mode}")
        if extra:
            self.set(
                "gamescope_extra_arguments",
                shlex.join(extra),
                f"gamescope {_display(extra)} → Gamescope extra arguments",
            )

    def _gamescope_value(self, flag: str, value: str) -> bool:
        if flag in GAMESCOPE_INTEGER_FLAGS:
            field_name, label = GAMESCOPE_INTEGER_FLAGS[flag]
            if not value.isascii() or not value.isdigit() or int(value) <= 0:
                return False
            self.set(field_name, int(value), f"gamescope {flag} {value} → {label}")
            return True
        if flag in GAMESCOPE_CHOICE_FLAGS:
            field_name, allowed, label = GAMESCOPE_CHOICE_FLAGS[flag]
            if value.casefold() not in allowed:
                return False
            self.set(
                field_name, value.casefold(), f"gamescope {flag} {value} → {label}"
            )
            return True
        if not value.isascii() or not value.isdigit():
            return False
        sharpness = int(value)
        if sharpness > GAMESCOPE_MAX_SHARPNESS:
            return False
        self.set(
            "gamescope_sharpness", sharpness, f"gamescope {flag} {value} → sharpness"
        )
        return True

    def prefix(self, tokens: list[str], has_command: bool) -> list[str]:
        """Handle the part before %command%; returns leftover game arguments."""
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in IGNORED_PREFIX_WORDS and not self.unknown:
                index += 1
                continue
            assignment = ENV_ASSIGNMENT.match(token)
            if assignment and not self.unknown:
                self.environment(*assignment.groups())
                index += 1
                continue
            program = token.rsplit("/", 1)[-1]
            if program == "gamescope":
                self.flush_unknown()
                try:
                    end = tokens.index("--", index + 1)
                except ValueError:
                    end = len(tokens)
                self.gamescope(tokens[index + 1 : end])
                index = end + 1
                continue
            if program in WRAPPERS:
                self.flush_unknown()
                field_name, label = WRAPPERS[program]
                self.set(field_name, True, f"{token} → {label}")
                index += 1
                continue
            if (
                program == "switcherooctl"
                and index + 1 < len(tokens)
                and tokens[index + 1] == "launch"
            ):
                self.flush_unknown()
                self.set(
                    "prefer_discrete_gpu",
                    True,
                    "switcherooctl launch → Prefer the discrete GPU",
                )
                index += 2
                continue
            if assignment:
                # An assignment after an unknown wrapper is an argument to it,
                # but a new run of assignments usually starts a new part.
                self.flush_unknown()
                continue
            if not has_command and token.startswith("-") and not self.unknown:
                # Without %command%, Steam passes the text to the game as
                # arguments; treat the first option as the start of those.
                self.flush_unknown()
                return tokens[index:]
            self.unknown.append(token)
            index += 1
        self.flush_unknown()
        return []


def _command_index(tokens: list[str]) -> int:
    return next(
        (
            index
            for index, token in enumerate(tokens)
            if token.casefold() == COMMAND_TOKEN
        ),
        -1,
    )


def parse_launch_options(text: str) -> ParsedLaunchOptions:
    """Map a Steam launch-options string to profile settings, deterministically."""
    result = ParsedLaunchOptions(source=text)
    tokens, warning = _split(text.replace("\r", " "))
    if warning:
        result.not_applied.append(warning)
    operator = next(
        (index for index, token in enumerate(tokens) if token in SHELL_OPERATORS),
        len(tokens),
    )
    if operator < len(tokens):
        start = operator
        if tokens[operator][:1] in "<>" and operator and tokens[operator - 1].isdigit():
            start -= 1  # "2>&1": the descriptor belongs to the redirection
        result.not_applied.append(
            f"{' '.join(tokens[start:])} (shell redirections and extra commands "
            "are not run)"
        )
        tokens = tokens[:start]
    command = _command_index(tokens)
    result.has_command = command >= 0
    parser = _Parser(result)
    if command >= 0:
        parser.prefix(tokens[:command], has_command=True)
        result.arguments = tokens[command + 1 :]
        if _command_index(result.arguments) >= 0:
            result.not_applied.append(f"{COMMAND_TOKEN} appears more than once")
            result.arguments = [
                token for token in result.arguments if token.casefold() != COMMAND_TOKEN
            ]
    else:
        result.arguments = parser.prefix(tokens, has_command=False)
        if tokens and any(COMMAND_TOKEN in token.casefold() for token in tokens):
            result.not_applied.append(
                f"{COMMAND_TOKEN} is inside another argument and was ignored"
            )
    if result.arguments:
        result.applied.append(f"{_display(result.arguments)} → game arguments")
    return result


def _environment_line(name: str, value: str) -> str:
    if value != value.strip() or value[:1] in {"'", '"'}:
        quote = "'" if "'" not in value else '"'
        return f"{name}={quote}{value}{quote}"
    return f"{name}={value}"


def merge_environment_text(existing: str, values: dict[str, str]) -> str:
    """Set NAME=value lines in an environment editor text, keeping other lines."""
    lines = existing.splitlines()
    remaining = dict(values)
    merged: list[str] = []
    for line in lines:
        name = line.split("=", 1)[0].strip() if "=" in line else ""
        if name in remaining:
            merged.append(_environment_line(name, remaining.pop(name)))
        else:
            merged.append(line)
    merged.extend(_environment_line(name, value) for name, value in remaining.items())
    return "\n".join(merged)


def merge_arguments(existing: str, additions: list[str]) -> str:
    """Append arguments that the profile does not already pass."""
    try:
        current = shlex.split(existing)
    except ValueError:
        return " ".join(part for part in (existing, shlex.join(additions)) if part)
    new = [argument for argument in additions if argument not in current]
    return shlex.join([*current, *new]) if new or current else ""


def apply_launch_options(
    profile: LaunchProfile, parsed: ParsedLaunchOptions
) -> LaunchProfile:
    """Return a copy of ``profile`` with the parsed settings applied."""
    # Launch options come from other people (ProtonDB reports): they never
    # set host commands. Unknown wrappers stay in ``not_applied``.
    changes = {
        name: value for name, value in parsed.changes.items() if name not in HOOK_FIELDS
    }
    if parsed.environment:
        changes["environment_text"] = merge_environment_text(
            profile.environment_text, parsed.environment
        )
    if parsed.arguments:
        changes["arguments"] = merge_arguments(profile.arguments, parsed.arguments)
    return replace(profile, **changes)
