# SPDX-License-Identifier: GPL-3.0-only
"""Command-line arguments and game/profile lookup shared with the GUI."""

from __future__ import annotations

import argparse
from dataclasses import dataclass

from .models import GameEntry, GameSource, LaunchProfile
from .profiles import DEFAULT_PROFILE_ID


@dataclass(slots=True)
class LaunchRequest:
    game: str
    profile: str = ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proton-launcher",
        description="Run Windows games through Proton outside Steam.",
    )
    parser.add_argument(
        "--launch",
        metavar="GAME",
        help="launch a game: its name, Steam app ID, steam:APPID, shortcut:APPID, "
        "or the key printed by --list",
    )
    parser.add_argument(
        "--profile",
        metavar="PROFILE",
        default="",
        help="profile name or ID to use with --launch (default: last used)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print detected games and their profiles, then exit",
    )
    parser.add_argument(
        "--hidden",
        action="store_true",
        help="start minimized to the system tray",
    )
    return parser


def short_reference(game: GameEntry, games: list[GameEntry]) -> str:
    """The shortest stable reference that still identifies ``game``."""
    short = f"{game.source.value}:{game.app_id}"
    same = [
        other
        for other in games
        if other.source == game.source and other.app_id == game.app_id
    ]
    return short if len(same) <= 1 else game.key


def resolve_game(games: list[GameEntry], reference: str) -> GameEntry:
    wanted = reference.strip()
    if not wanted:
        raise ValueError("Name the game to launch")
    exact = next((game for game in games if game.key == wanted), None)
    if exact:
        return exact
    source: GameSource | None = None
    app_id_text = wanted
    for candidate in GameSource:
        prefix = f"{candidate.value}:"
        if wanted.casefold().startswith(prefix):
            source = candidate
            # Full keys look like "steam:/path/to/Steam:42"; the app ID is last.
            app_id_text = wanted.rsplit(":", 1)[1]
            break
    if app_id_text.isdigit():
        app_id = int(app_id_text)
        matches = [
            game
            for game in games
            if game.app_id == app_id and (source is None or game.source == source)
        ]
        if source is None:
            steam = [game for game in matches if game.source == GameSource.STEAM]
            matches = steam or matches
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(
                f"“{reference}” matches several games; use one of: "
                + ", ".join(game.key for game in matches)
            )
        if source is not None:
            raise ValueError(f"No detected game matches “{reference}”")
    folded = wanted.casefold()
    named = [game for game in games if game.name.casefold() == folded]
    if not named:
        named = [game for game in games if folded in game.name.casefold()]
    if len(named) == 1:
        return named[0]
    if not named:
        raise ValueError(f"No detected game matches “{reference}”")
    raise ValueError(
        f"“{reference}” matches several games: "
        + ", ".join(sorted(game.name for game in named)[:8])
    )


def resolve_profile(
    profiles: list[LaunchProfile], reference: str, last_profile_id: str = ""
) -> LaunchProfile:
    if not profiles:
        raise ValueError("The game has no profiles")
    wanted = reference.strip()
    if not wanted:
        chosen = last_profile_id or DEFAULT_PROFILE_ID
        return next(
            (profile for profile in profiles if profile.id == chosen), profiles[0]
        )
    by_id = next((profile for profile in profiles if profile.id == wanted), None)
    if by_id:
        return by_id
    named = [
        profile for profile in profiles if profile.name.casefold() == wanted.casefold()
    ]
    if len(named) == 1:
        return named[0]
    if named:
        raise ValueError(f"Several profiles are named “{reference}”; use its ID")
    raise ValueError(
        f"No profile named “{reference}”; available: "
        + ", ".join(profile.name for profile in profiles)
    )
