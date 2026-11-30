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
        help="profile name or ID to use with --launch, --diagnose, or --backup "
        "(default: last used)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print detected games and their profiles, then exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print --list or --diagnose output as JSON",
    )
    parser.add_argument(
        "--diagnose",
        metavar="GAME",
        help="check a game's setup without opening a window; exit status 0 OK, "
        "1 warnings, 2 problems",
    )
    parser.add_argument(
        "--backup",
        metavar="GAME",
        help="back up a game's configured save folders now",
    )
    parser.add_argument(
        "--stop",
        metavar="GAME",
        help="stop a game's running sessions",
    )
    parser.add_argument(
        "--stop-all",
        action="store_true",
        help="stop every running session",
    )
    parser.add_argument(
        "--proton-update",
        action="store_true",
        help="list newer releases of the installed community Proton builds",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="with --proton-update, install the newer releases without asking",
    )
    parser.add_argument(
        "--hidden",
        action="store_true",
        help="start minimized to the system tray",
    )
    parser.add_argument(
        "--couch",
        action="store_true",
        help="open the full-screen, gamepad-friendly library (couch mode); "
        "a running instance switches to it",
    )
    return parser


# Options that pick what the invocation does; at most one may be given.
COMMAND_OPTIONS = (
    ("launch", "--launch"),
    ("couch", "--couch"),
    ("list", "--list"),
    ("diagnose", "--diagnose"),
    ("backup", "--backup"),
    ("stop", "--stop"),
    ("stop_all", "--stop-all"),
    ("proton_update", "--proton-update"),
)
# Commands that print a result and exit without starting the GUI.
HEADLESS_COMMANDS = frozenset(
    ("--list", "--diagnose", "--backup", "--stop", "--stop-all", "--proton-update")
)
GAME_COMMANDS = ("--launch", "--diagnose", "--backup", "--stop")


def selected_commands(options: argparse.Namespace) -> list[str]:
    return [
        flag
        for dest, flag in COMMAND_OPTIONS
        if getattr(options, dest, None) not in (None, False)
    ]


def command_of(options: argparse.Namespace) -> str:
    """The command flag given, such as ``--list``; "" for the plain GUI."""
    chosen = selected_commands(options)
    return chosen[0] if chosen else ""


def usage_error(options: argparse.Namespace, unknown: list[str]) -> str:
    """Why this combination of options is invalid, or "" when it is fine."""
    chosen = selected_commands(options)
    if len(chosen) > 1:
        return f"{chosen[0]} cannot be combined with {chosen[1]}"
    command = chosen[0] if chosen else ""
    if command in GAME_COMMANDS:
        value = getattr(options, command.removeprefix("--"))
        if not str(value).strip():
            return f"{command} needs a game"
    if options.profile and command not in {"--launch", "--diagnose", "--backup"}:
        return "--profile requires --launch, --diagnose, or --backup"
    if options.json and command not in {"--list", "--diagnose"}:
        return "--json requires --list or --diagnose"
    if options.yes and command != "--proton-update":
        return "--yes requires --proton-update"
    if options.hidden and command not in {"", "--launch"}:
        return f"--hidden cannot be combined with {command}"
    if command in HEADLESS_COMMANDS and unknown:
        # Only the GUI passes unknown options on, to Qt.
        return "unrecognized arguments: " + " ".join(unknown)
    return ""


def short_reference(game: GameEntry, games: list[GameEntry]) -> str:
    """The shortest stable reference that still identifies ``game``."""
    if not game.source.is_steam:
        # Already short and stable, unlike the derived local app ID.
        return game.key
    short = f"{game.source.value}:{game.app_id}"
    same = [
        other
        for other in games
        if other.source == game.source and other.app_id == game.app_id
    ]
    return short if len(same) <= 1 else game.key


def refers_to(reference: str, game: GameEntry, games: list[GameEntry]) -> bool:
    """Whether a stored ``--launch`` reference means ``game``.

    True when ``reference`` resolves to ``game``, and also when it is a Steam
    reference that became ambiguous: ``steam:APPID`` written while only one
    Steam root had the app, or a full key whose root is no longer detected,
    once another root has the same app. Such a reference may mean ``game``,
    and it no longer launches anything as it is.
    """
    wanted = reference.strip()
    if wanted == game.key:
        return True
    try:
        return resolve_game(games, wanted) is game
    except ValueError:
        pass
    if not game.source.is_steam or any(other.key == wanted for other in games):
        return False
    source, separator, rest = wanted.partition(":")
    app_id_text = rest.rsplit(":", 1)[-1]
    return (
        bool(separator)
        and source.casefold() == game.source.value
        and app_id_text.isdigit()
        and int(app_id_text) == game.app_id
    )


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
