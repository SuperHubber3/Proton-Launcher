# SPDX-License-Identifier: GPL-3.0-only
"""Profile prefixes: a launch profile that runs in its own compatibility folder.

A profile's ``profile_prefix`` is empty by default, which means the game's
prefix (its override, else ``GameEntry.default_prefix``). When it is set, every
direct launch, prefix tool, save backup, diagnostic and mod manager setup for
that profile uses the profile's folder instead. Launch through Steam always
uses Steam's own prefix, so a profile prefix is refused there.

Folders the launcher creates for profiles live under
``$XDG_DATA_HOME/proton-launcher/prefixes/profiles`` and carry a small marker
file that records what they are (a copy of the game's prefix, or a new empty
prefix). Folders the user chose elsewhere have no marker and are never deleted
by the launcher.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .external_games import managed_prefix_root
from .models import GameEntry, LaunchProfile, ProtonInstallation
from .proton import read_prefix_metadata
from .util import configured_path, expanded_path

PROFILE_PREFIX_FOLDER = "profiles"
MARKER_NAME = ".proton-launcher-profile-prefix.json"
KIND_COPY = "copy"
KIND_EMPTY = "empty"

STEAM_LAUNCH_MESSAGE = (
    "Launch through Steam always uses Steam's own prefix for the game, so it "
    "cannot use this profile's prefix ({prefix}). Turn off Launch through "
    "Steam, or choose Profile prefix > Use the game's prefix again."
)
PROTONTRICKS_MESSAGE = (
    "Protontricks only works on the prefix Steam created for the game, not on "
    "this profile's own prefix ({prefix}). Use Winetricks or Install "
    "components, which run in the profile's prefix, or switch the profile "
    "back to the game's prefix first."
)


def profile_prefix_root(environ: Mapping[str, str] | None = None) -> Path:
    """The folder that holds the profile prefixes this app creates."""
    return managed_prefix_root(environ) / PROFILE_PREFIX_FOLDER


def profile_prefix_path(profile: LaunchProfile | None) -> Path | None:
    """The profile's own prefix, or None when it uses the game's prefix."""
    if profile is None or not profile.profile_prefix.strip():
        return None
    return expanded_path(profile.profile_prefix.strip())


def game_prefix(game: GameEntry, override: str = "") -> Path:
    """The game's prefix: its override, else its default (no profile)."""
    return (expanded_path(override) if override else game.default_prefix).resolve(
        strict=False
    )


def launch_prefix(
    game: GameEntry, profile: LaunchProfile | None, override: str = ""
) -> Path:
    """The prefix a direct launch of ``profile`` uses.

    The profile's own prefix when it has one, else the game's prefix. Launch
    through Steam is not covered: Steam always uses ``game.default_prefix``.
    """
    own = profile_prefix_path(profile)
    return own if own is not None else game_prefix(game, override)


def steam_launch_problem(profile: LaunchProfile | None) -> str:
    """Why ``profile`` cannot launch through Steam, or an empty string."""
    own = profile_prefix_path(profile)
    if own is None or profile is None or not profile.launch_through_steam:
        return ""
    return STEAM_LAUNCH_MESSAGE.format(prefix=own)


def require_steam_compatible(profile: LaunchProfile | None) -> None:
    """Raise ValueError when a Steam launch would ignore the profile prefix."""
    own = profile_prefix_path(profile)
    if own is not None:
        raise ValueError(STEAM_LAUNCH_MESSAGE.format(prefix=own))


def protontricks_problem(profile: LaunchProfile | None) -> str:
    own = profile_prefix_path(profile)
    return "" if own is None else PROTONTRICKS_MESSAGE.format(prefix=own)


# Folders --------------------------------------------------------------------


def _slug(value: str, limit: int = 32) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return slug[:limit].rstrip("-") or "x"


def managed_destination(root: Path, game: GameEntry, profile: LaunchProfile) -> Path:
    """A new, unused folder name for ``profile``'s prefix under ``root``.

    Named after the game and profile, with a short hash of their keys so two
    games with the same name never share a folder. A number is added when the
    name is taken, for example by an earlier copy.
    """
    digest = hashlib.sha256(f"{game.key}\0{profile.id}".encode()).hexdigest()[:8]
    base = f"{_slug(game.name)}-{_slug(profile.name, 24)}-{digest}"
    candidate = root / base
    number = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = root / f"{base}-{number}"
        number += 1
    return candidate


def is_managed(path: Path, root: Path | None = None) -> bool:
    """Whether ``path`` is a profile prefix folder this app created."""
    root = (root or profile_prefix_root()).resolve(strict=False)
    resolved = path.resolve(strict=False)
    return resolved.parent == root and (path / MARKER_NAME).is_file()


def write_marker(
    prefix: Path, kind: str, game_key: str, profile_id: str, source: Path | None
) -> None:
    data = {
        "kind": kind,
        "game_key": game_key,
        "profile_id": profile_id,
        "source": str(source) if source else "",
        "created": time.time(),
    }
    fd, temporary = tempfile.mkstemp(prefix=f"{MARKER_NAME}-", dir=prefix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(temporary, prefix / MARKER_NAME)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_marker(prefix: Path) -> dict[str, Any]:
    try:
        value = json.loads((prefix / MARKER_NAME).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def create_empty_prefix(destination: Path, game_key: str, profile_id: str) -> Path:
    """Create a new, empty compatibility folder; Proton fills it on launch."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir()
    write_marker(destination, KIND_EMPTY, game_key, profile_id, None)
    return destination


def check_existing_folder(path: Path) -> Path:
    """Return ``path`` if a profile may use it as its prefix.

    It must be a Proton compatibility folder (one that holds ``pfx/``) or an
    empty folder, which Proton turns into one on the first launch.
    """
    if path.is_symlink():
        path = path.resolve(strict=False)
    if not path.is_dir():
        raise ValueError(f"{path} is not a folder.")
    if (path / "pfx").is_dir():
        return path
    try:
        empty = next(path.iterdir(), None) is None
    except OSError as error:
        raise ValueError(f"{path} cannot be read: {error}") from error
    if empty:
        return path
    if path.name == "pfx" or (path / "drive_c").is_dir():
        raise ValueError(
            f"{path} is a Wine prefix, not a Proton compatibility folder. "
            "Choose the folder that contains it (the one with pfx/ inside)."
        )
    raise ValueError(
        f"{path} is not a Proton compatibility folder: it has no pfx/ folder "
        "and is not empty."
    )


def prefix_label(profile: LaunchProfile, prefix: Path) -> str:
    """Short text for the prefix badge, such as "copy for Testing"."""
    kind = read_marker(prefix).get("kind")
    if kind == KIND_COPY:
        return f"copy for {profile.name}"
    if kind == KIND_EMPTY:
        return f"new prefix for {profile.name}"
    return f"own folder for {profile.name}"


def recorded_proton(
    prefix: Path, protons: Iterable[ProtonInstallation]
) -> ProtonInstallation | None:
    """The installed Proton build that last used ``prefix``, if known."""
    protons = list(protons)
    metadata = read_prefix_metadata(prefix, protons)
    if metadata.state != "known" or metadata.proton_root is None:
        return None
    root = metadata.proton_root.resolve(strict=False)
    return next(
        (item for item in protons if item.root.resolve(strict=False) == root), None
    )


# Owners ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProfilePrefixOwner:
    """A profile prefix folder and the profile that uses it.

    ``profile_id`` is empty for a launcher-made folder no profile uses any
    more, for example after its profile was deleted.

    ``path`` is the configured path, not resolved, so a folder replaced by a
    link stays visible as a link to code that deletes it. Compare
    ``path.resolve()`` to find the same folder under another name.
    """

    path: Path
    game_key: str
    game_name: str
    profile_id: str = ""
    profile_name: str = ""

    @property
    def label(self) -> str:
        if not self.profile_id:
            return f"{self.game_name} (unused profile prefix)"
        return f"{self.game_name} · {self.profile_name} (profile prefix)"


def profile_prefix_owners(
    games_data: Mapping[str, Any],
    game_names: Mapping[str, str],
    root: Path | None = None,
    include_unused: bool = True,
) -> list[ProfilePrefixOwner]:
    """Every profile prefix in the configuration, plus unused managed folders.

    ``games_data`` is the configuration's ``games`` object and ``game_names``
    maps game keys to display names.
    """
    owners: list[ProfilePrefixOwner] = []
    used: set[Path] = set()
    for game_key, game in games_data.items():
        if not isinstance(game, dict) or not isinstance(game.get("profiles"), dict):
            continue
        name = game_names.get(game_key, game_key)
        for profile_id, profile in game["profiles"].items():
            if not isinstance(profile, dict):
                continue
            value = profile.get("profile_prefix", "")
            if not isinstance(value, str) or not value.strip():
                continue
            path = configured_path(value.strip())
            used.add(path.resolve(strict=False))
            owners.append(
                ProfilePrefixOwner(
                    path, game_key, name, profile_id, str(profile.get("name", ""))
                )
            )
    if not include_unused:
        return owners
    root = root or profile_prefix_root()
    try:
        children = sorted(root.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        if child.resolve(strict=False) in used or not (child / MARKER_NAME).is_file():
            continue
        game_key = str(read_marker(child).get("game_key", ""))
        owners.append(
            ProfilePrefixOwner(
                child.resolve(strict=False),
                game_key,
                game_names.get(game_key, game_key or child.name),
            )
        )
    return owners


def other_users(
    games_data: Mapping[str, Any],
    path: Path,
    game_key: str,
    profile_id: str,
    game_names: Mapping[str, str] | None = None,
) -> list[str]:
    """Names of other profiles whose prefix is ``path``."""
    wanted = path.resolve(strict=False)
    owners = profile_prefix_owners(games_data, game_names or {}, include_unused=False)
    return [
        f"{owner.game_name} · {owner.profile_name}"
        for owner in owners
        if owner.path.resolve(strict=False) == wanted
        and (owner.game_key, owner.profile_id) != (game_key, profile_id)
    ]


def badge(
    profile: LaunchProfile | None, prefix: Path, metadata_badge: str
) -> tuple[str, list[str]]:
    """Prefix badge text and extra tooltip lines for the active profile.

    With no profile prefix the badge is unchanged. Otherwise it names the
    profile, for example "Prefix: copy for Testing (GE-Proton10-1)".
    """
    if profile_prefix_path(profile) is None or profile is None:
        return metadata_badge, []
    state = metadata_badge.removeprefix("Prefix: ")
    lines = [f"This profile uses its own prefix instead of the game's: {prefix}"]
    source = str(read_marker(prefix).get("source", ""))
    if source:
        lines.append(f"Copied from: {source}")
    if profile.launch_through_steam:
        lines.append(
            "Launch through Steam cannot use it; Steam uses the game's own prefix."
        )
    return f"Prefix: {prefix_label(profile, prefix)} ({state})", lines
