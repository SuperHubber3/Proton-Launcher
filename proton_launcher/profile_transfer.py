# SPDX-License-Identifier: GPL-3.0-only
"""Export a launch profile to a portable JSON file and import it back."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from .launch_hooks import COMMAND_FIELDS, configured_commands, describe_commands
from .models import GameEntry, LaunchProfile, ProtonInstallation
from .profiles import ConfigValidator
from .util import expanded_path

EXPORT_FORMAT = "proton-launcher-profile"
EXPORT_VERSION = 1
# Paths inside the game's install folder are stored relative to it.
INSTALL_RELATIVE_FIELDS = ("executable", "working_directory", "followup_executable")
MACHINE_FIELDS = ("gpu_device",)
# Start of the note import_profile adds when it leaves out host commands.
DROPPED_COMMANDS_NOTE = "Commands in the file were not imported"


def exported_commands(document: Any) -> dict[str, str]:
    """Host commands (pre-launch, post-exit, wrapper) in a profile export.

    They run arbitrary programs, so importing them needs the user's explicit
    consent after seeing them; import_profile leaves them out by default.
    """
    raw = document.get("profile") if isinstance(document, dict) else None
    return configured_commands(raw) if isinstance(raw, dict) else {}


def _relative_to(value: str, root: Path | None) -> str | None:
    if not value or root is None:
        return None
    try:
        return expanded_path(value).relative_to(root.resolve(strict=False)).as_posix()
    except ValueError:
        return None


def export_profile(
    profile: LaunchProfile,
    game: GameEntry,
    protons: list[ProtonInstallation] | None = None,
) -> dict[str, Any]:
    data = profile.to_dict()
    # A profile prefix is an absolute folder on this machine.
    for name in ("id", "game_key", "profile_prefix"):
        data.pop(name, None)
    relative: dict[str, str] = {}
    for name in INSTALL_RELATIVE_FIELDS:
        rebased = _relative_to(str(data.get(name, "")), game.install_dir)
        if rebased is not None:
            relative[name] = rebased
    proton_name = ""
    if profile.proton_path:
        # expanded_path resolves symlinks; discovered launchers may not be.
        wanted = expanded_path(profile.proton_path)
        proton = next(
            (item for item in protons or [] if expanded_path(item.launcher) == wanted),
            None,
        )
        proton_name = proton.display_name if proton else ""
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "game": {
            "name": game.name,
            "source": game.source.value,
            "app_id": game.app_id,
        },
        "install_relative": relative,
        "proton_name": proton_name,
        "profile": data,
    }


def import_profile(
    document: Any,
    game: GameEntry,
    existing_names: set[str],
    protons: list[ProtonInstallation] | None = None,
    keep_commands: bool = False,
) -> tuple[LaunchProfile, list[str]]:
    """Build a new profile for ``game``; returns it with notes for the user.

    Host commands from the file are dropped unless ``keep_commands`` is True,
    which the caller passes only after showing them (exported_commands).
    """
    if not isinstance(document, dict) or document.get("format") != EXPORT_FORMAT:
        raise ValueError("This file is not a Proton Launcher profile export")
    if document.get("version") != EXPORT_VERSION:
        raise ValueError("This profile export uses an unsupported version")
    raw = document.get("profile")
    if not isinstance(raw, dict):
        raise ValueError("The profile export has no profile")
    notes: list[str] = []
    source = document.get("game") if isinstance(document.get("game"), dict) else {}
    if source.get("app_id") not in {None, game.app_id}:
        notes.append(
            f"The profile was exported for {source.get('name') or 'another game'}"
        )

    profile_id = str(uuid.uuid4())
    defaults = LaunchProfile(profile_id, "", game.key).to_dict()
    data = {**defaults, **{key: value for key, value in raw.items() if key in defaults}}
    data["id"] = profile_id
    data["game_key"] = game.key
    for name in MACHINE_FIELDS:
        data[name] = defaults[name]
    # Exports leave the profile prefix out; a hand-edited file may not.
    if isinstance(raw.get("profile_prefix"), str) and raw["profile_prefix"].strip():
        notes.append(
            "The exported profile used its own prefix folder "
            f"({raw['profile_prefix'].strip()}); the imported profile uses the "
            "game's prefix"
        )
    data["profile_prefix"] = ""
    commands = configured_commands(raw)
    if commands and not keep_commands:
        for name in COMMAND_FIELDS:
            data[name] = defaults[name]
        notes.append(
            f"{DROPPED_COMMANDS_NOTE} (enter them under Configure → Commands "
            "if you trust them):\n"
            + "\n".join(f"  {line}" for line in describe_commands(commands))
        )
    relative = document.get("install_relative")
    if isinstance(relative, dict) and game.install_dir is not None:
        for name, value in relative.items():
            if name in INSTALL_RELATIVE_FIELDS and isinstance(value, str):
                candidate = (game.install_dir / value).resolve(strict=False)
                try:
                    candidate.relative_to(game.install_dir.resolve(strict=False))
                except ValueError:
                    continue
                data[name] = str(candidate)
    if data.get("proton_path") and not expanded_path(data["proton_path"]).is_file():
        wanted = str(document.get("proton_name") or "")
        match = next(
            (item for item in protons or [] if item.display_name == wanted), None
        )
        if match:
            data["proton_path"] = str(match.launcher)
        else:
            data["proton_path"] = ""
            data["use_default_proton"] = True
            notes.append(
                f"{wanted or 'The exported Proton build'} is not installed; "
                "using the default Proton"
            )

    base_name = str(data.get("name") or "Imported").strip() or "Imported"
    if base_name.casefold() == "default":
        base_name = "Imported"
    name = base_name
    counter = 2
    folded = {item.casefold() for item in existing_names}
    while name.casefold() in folded:
        name = f"{base_name} ({counter})"
        counter += 1
    data["name"] = name

    issues = []
    ConfigValidator._validate_profile(data, game.key, profile_id, "$.profile", issues)
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        raise ValueError(
            "The profile export is invalid: "
            + "; ".join(f"{issue.path}: {issue.message}" for issue in errors)
        )
    return LaunchProfile.from_dict(data), notes
