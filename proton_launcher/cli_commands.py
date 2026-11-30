# SPDX-License-Identifier: GPL-3.0-only
"""Command-line actions that print a result and exit without the GUI.

``--list``, ``--diagnose``, ``--backup``, ``--stop``, ``--stop-all`` and
``--proton-update`` never create a QApplication, so they work over SSH and
without a display. The configuration is opened read-only: none of these
commands write ``config.json``, so they cannot race a running launcher's
saves. Session records and save backups are written with the same file locks
the launcher and its session workers use. ``--stop`` asks a running launcher
first, so its window shows the change; without one it stops the sessions
itself.

JSON output (``--list --json`` and ``--diagnose --json``) carries a
``"version"`` number that changes only when a field is removed or changes
meaning; new fields may be added without a version change.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from .cli import resolve_game, resolve_profile, short_reference
from .diagnostics import (
    CheckResult,
    DiagnosticContext,
    Status,
    describe_launch,
    format_report,
    overall_status,
    run_diagnostics,
)
from .external_games import discover_external_games
from .models import GameEntry, GameSource, LaunchProfile, ProtonInstallation
from .profile_prefix import launch_prefix
from .profiles import DEFAULT_PROFILE_ID, ConfigStore, ConfigValidationError
from .proton import (
    discover_protons,
    discover_steam_default_tool,
    read_prefix_metadata,
    resolve_proton_choice,
)
from .proton_builds import (
    SOURCES_BY_ID,
    AlreadyInstalledError,
    ProtonBuildError,
    ReleaseClient,
    discover_targets,
    format_size,
    install_release,
    list_installed,
)
from .proton_updates import BuildUpdate, check_for_updates
from .protondb import ProtonDBCache, protondb_app_id
from .save_backups import (
    MANUAL_REASON,
    BackupLocationUnavailable,
    create_backup,
    has_save_data,
    with_backup_location,
)
from .save_backups import format_size as format_backup_size
from .sessions import SessionKind, SessionManager, SessionRecord, state_root
from .steam import discover_games, discover_libraries, discover_steam_roots
from .util import unquote_path

LIST_SCHEMA_VERSION = 1
DIAGNOSE_SCHEMA_VERSION = 1

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CANCELLED = 130
DIAGNOSE_EXIT_CODES = {Status.OK: 0, Status.WARNING: 1, Status.PROBLEM: 2}
# --diagnose uses 1 and 2 for its findings, so "could not run" gets its own.
DIAGNOSE_NOT_RUN = 3

# How long --stop waits for a launcher that holds the instance lock but has
# not started listening yet.
FORWARD_WAIT_SECONDS = 15.0
STOP_COMMANDS = frozenset(("stop", "stop-all"))


class CommandError(Exception):
    """A command could not run; the message is printed on stderr."""

    def __init__(self, message: str, exit_code: int = EXIT_FAILED):
        super().__init__(message)
        self.exit_code = exit_code


class UsageError(CommandError):
    """A bad game or profile reference: exit status 2, like argparse errors."""

    def __init__(self, message: str):
        super().__init__(message, EXIT_USAGE)


@dataclass(slots=True)
class Library:
    store: ConfigStore
    games: list[GameEntry]
    steam_roots: list[Path]
    issues: list[str] = field(default_factory=list)


def open_store(path: Path | None = None) -> ConfigStore:
    """The configuration, read-only so nothing here races the GUI's saves."""
    try:
        return ConfigStore(path, read_only=True)
    except ConfigValidationError as error:
        raise CommandError(f"Configuration error: {error}") from error


def load_library(store: ConfigStore) -> Library:
    """Steam games, shortcuts, and imported or added games, like the GUI."""
    settings = store.settings
    games, issues = discover_games(
        settings["custom_steam_roots"], settings["custom_libraries"]
    )
    steam_roots = discover_steam_roots(settings["custom_steam_roots"])
    external, external_issues = discover_external_games(settings, steam_roots)
    games.extend(external)
    problems = [
        f"{issue.path}: {issue.message}" for issue in [*issues, *external_issues]
    ]
    return Library(store, games, steam_roots, problems)


def find_game(library: Library, reference: str) -> GameEntry:
    try:
        return resolve_game(library.games, reference)
    except ValueError as error:
        raise UsageError(str(error)) from error


def new_game_profile(
    game: GameEntry, protons: list[ProtonInstallation] | None = None
) -> LaunchProfile:
    """The GUI's template for a new game's Default profile.

    ConfigStore.new_game_profile applies the New game defaults to it.
    """
    profile = LaunchProfile(
        DEFAULT_PROFILE_ID,
        "Default",
        game.key,
        executable=game.shortcut_exe or game.default_executable,
        arguments=game.default_arguments,
        working_directory=game.shortcut_start_dir,
        overlay_app_id=game.default_overlay_app_id,
        use_default_proton=not game.default_uses_native_runtime,
        use_native_runtime=game.default_uses_native_runtime,
    )
    if game.source != GameSource.STEAM and protons:
        # Prefixes Steam did not create keep the Proton that created them. A
        # game with no stored data has no prefix override yet.
        prefix = game.default_prefix.resolve(strict=False)
        metadata = read_prefix_metadata(prefix, protons)
        if metadata.state == "known" and metadata.proton_root:
            root = metadata.proton_root.resolve(strict=False)
            match = next(
                (item for item in protons if item.root.resolve(strict=False) == root),
                None,
            )
            if match:
                profile.proton_path = str(match.launcher)
                profile.use_default_proton = False
    return profile


def game_profiles(
    store: ConfigStore,
    game: GameEntry,
    protons: list[ProtonInstallation] | None = None,
) -> list[LaunchProfile]:
    if game.key not in store.data["games"]:
        # What the GUI would store on first selecting the game (New game
        # defaults included), without storing it.
        return [store.new_game_profile(game.key, new_game_profile(game, protons))]
    profiles = store.profiles(game.key)
    profiles.sort(
        key=lambda item: (item.id != DEFAULT_PROFILE_ID, item.name.casefold())
    )
    return profiles


def find_profile(
    store: ConfigStore,
    game: GameEntry,
    reference: str,
    protons: list[ProtonInstallation] | None = None,
) -> LaunchProfile:
    last = str(store.data["games"].get(game.key, {}).get("last_profile_id", ""))
    try:
        return resolve_profile(game_profiles(store, game, protons), reference, last)
    except ValueError as error:
        raise UsageError(str(error)) from error


def game_prefix_for(store: ConfigStore, game: GameEntry, profile: LaunchProfile):
    override = str(store.data["games"].get(game.key, {}).get("prefix_override", ""))
    return launch_prefix(game, profile, override)


def _session_manager(err: TextIO) -> SessionManager | None:
    try:
        return SessionManager()
    except OSError as error:
        print(f"Running sessions are unknown: {error}", file=err)
        return None


def _running_game_keys(sessions: SessionManager | None) -> set[str]:
    if sessions is None:
        return set()
    return {
        record.game_key
        for record in sessions.active()
        if record.kind == SessionKind.PRIMARY.value
    }


# --list


def _timestamp(value: Any) -> str | None:
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        return None
    moment = datetime.fromtimestamp(float(value), UTC).replace(microsecond=0)
    return moment.isoformat().replace("+00:00", "Z")


def is_installed(game: GameEntry) -> bool:
    """Whether the game's folder or executable is there right now.

    Games are listed because Steam or another launcher says they are
    installed; this also catches a library on a drive that is not mounted.
    A game with nothing to check counts as installed.
    """
    if game.install_dir is not None:
        return game.install_dir.is_dir()
    text = unquote_path(game.shortcut_exe or game.default_executable).strip()
    if not text.startswith("/"):
        return True
    return Path(text).exists()


def _protondb_entry(game: GameEntry, cache: ProtonDBCache | None) -> dict | None:
    try:
        app_id = protondb_app_id(game)
    except OSError:
        app_id = None
    if not app_id:
        return None
    found, tier, fresh = cache.lookup(app_id) if cache else (False, None, False)
    return {"app_id": app_id, "tier": tier if found else None, "cached": found}


def game_document(
    game: GameEntry,
    games: list[GameEntry],
    store: ConfigStore,
    running: set[str],
    protondb: ProtonDBCache | None,
) -> dict[str, Any]:
    data = store.data["games"].get(game.key, {})
    profiles = game_profiles(store, game)
    playtime = data.get("playtime_seconds", 0)
    return {
        "key": game.key,
        "reference": short_reference(game, games),
        "name": game.name,
        "source": game.source.value,
        "app_id": game.app_id if game.source.is_steam else None,
        "installed": is_installed(game),
        "running": game.key in running,
        "playtime_seconds": int(playtime) if isinstance(playtime, int | float) else 0,
        "launch_count": int(data.get("launch_count", 0) or 0),
        "last_played": _timestamp(data.get("last_played", 0)),
        "favorite": bool(data.get("favorite", False)),
        "hidden": bool(data.get("hidden", False)),
        "last_profile_id": str(data.get("last_profile_id") or DEFAULT_PROFILE_ID),
        "profiles": [{"id": item.id, "name": item.name} for item in profiles],
        "protondb": _protondb_entry(game, protondb),
    }


def list_document(
    library: Library,
    running: set[str],
    protondb: ProtonDBCache | None,
) -> dict[str, Any]:
    games = sorted(library.games, key=lambda item: item.name.casefold())
    return {
        "version": LIST_SCHEMA_VERSION,
        "games": [
            game_document(game, library.games, library.store, running, protondb)
            for game in games
        ],
    }


def run_list(
    json_output: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    store = open_store()
    library = load_library(store)
    if json_output:
        running = _running_game_keys(_session_manager(err))
        document = list_document(library, running, ProtonDBCache())
        json.dump(document, out, indent=2, ensure_ascii=False)
        out.write("\n")
        return EXIT_OK
    games = library.games
    for game in sorted(games, key=lambda item: item.name.casefold()):
        print(f"{short_reference(game, games)}\t{game.name}", file=out)
        for profile in (
            store.profiles(game.key) if game.key in store.data["games"] else []
        ):
            print(f"    profile {profile.id}\t{profile.name}", file=out)
    return EXIT_OK


# --diagnose


@dataclass(slots=True)
class ProtonSetup:
    protons: list[ProtonInstallation]
    default: ProtonInstallation | None
    warning: str = ""


def discover_proton_setup(store: ConfigStore, steam_roots: list[Path]) -> ProtonSetup:
    settings = store.settings
    libraries: list[Path] = []
    for root in steam_roots:
        libraries.extend(discover_libraries(root, settings["custom_libraries"]))
    protons, _issues = discover_protons(
        settings["custom_proton_locations"], steam_roots, libraries
    )
    default, warning = resolve_proton_choice(
        protons, settings["default_proton"], discover_steam_default_tool(steam_roots)
    )
    return ProtonSetup(protons, default, warning)


def resolved_profile(
    profile: LaunchProfile, default: ProtonInstallation | None
) -> LaunchProfile:
    """The profile with the launcher default Proton filled in, as the GUI does."""
    if profile.use_native_runtime or profile.launch_through_steam:
        return replace(profile, proton_path="")
    if not profile.use_default_proton:
        return profile
    if default is None:
        raise ValueError("No default Proton installation is available")
    return replace(profile, proton_path=str(default.launcher))


def check_document(result: CheckResult) -> dict[str, Any]:
    return {
        "category": result.category,
        "title": result.title,
        "status": result.status.value,
        "explanation": result.explanation,
        "fix": result.fix,
        "details": list(result.details),
    }


def diagnose_document(
    game: GameEntry,
    games: list[GameEntry],
    profile: LaunchProfile,
    results: list[CheckResult],
    generated_at: float,
) -> dict[str, Any]:
    return {
        "version": DIAGNOSE_SCHEMA_VERSION,
        "game": {
            "key": game.key,
            "reference": short_reference(game, games),
            "name": game.name,
        },
        "profile": {"id": profile.id, "name": profile.name},
        "launch": describe_launch(profile),
        "generated_at": _timestamp(generated_at),
        "overall": overall_status(results).value,
        "checks": [check_document(result) for result in results],
    }


def run_diagnose(
    reference: str,
    profile_reference: str = "",
    json_output: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        store = open_store()
    except CommandError as error:
        raise CommandError(str(error), DIAGNOSE_NOT_RUN) from error
    library = load_library(store)
    game = find_game(library, reference)
    setup = discover_proton_setup(store, library.steam_roots)
    profile = find_profile(store, game, profile_reference, setup.protons)
    proton_error = ""
    try:
        profile = resolved_profile(profile, setup.default)
    except ValueError as error:
        proton_error = str(error)
    context = DiagnosticContext(
        game,
        profile,
        game_prefix_for(store, game, profile),
        list(setup.protons),
        proton_error,
        state_root() / "sessions",
    )
    progress: Callable[[str], None] | None = None
    if not json_output and err.isatty():

        def progress(stage: str) -> None:
            print(stage, file=err)

    results = run_diagnostics(context, progress=progress)
    generated_at = time.time()
    if json_output:
        document = diagnose_document(
            game, library.games, profile, results, generated_at
        )
        json.dump(document, out, indent=2, ensure_ascii=False)
        out.write("\n")
    else:
        out.write(format_report(game, profile, results, generated_at))
    return DIAGNOSE_EXIT_CODES[overall_status(results)]


# --backup


def run_backup(
    reference: str,
    profile_reference: str = "",
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    store = open_store()
    library = load_library(store)
    game = find_game(library, reference)
    profile = find_profile(store, game, profile_reference)
    prefix = game_prefix_for(store, game, profile)
    settings = with_backup_location(
        store.data["games"].get(game.key, {}).get("save_backups", {}),
        str(store.settings.get("save_backup_location", "")),
    )
    if not settings["paths"]:
        raise CommandError(
            f"{game.name} has no save locations; add them in Tools > Save backups"
        )
    if game.key in _running_game_keys(_session_manager(err)):
        print(
            f"{game.name} is running; files it is writing may be caught mid-save",
            file=err,
        )
    try:
        info = create_backup(game.key, settings, prefix, MANUAL_REASON)
    except BackupLocationUnavailable as error:
        raise CommandError(f"The backup folder is not available: {error}") from error
    except (ValueError, OSError) as error:
        raise CommandError(f"The saves could not be backed up: {error}") from error
    if info is not None:
        noun = "file" if info.file_count == 1 else "files"
        print(
            f"Backed up {info.file_count} {noun} "
            f"({format_backup_size(info.total_bytes)}) to {info.path}",
            file=out,
        )
        return EXIT_OK
    if has_save_data(settings, prefix):
        print(
            f"The saves of {game.name} have not changed since the last backup",
            file=out,
        )
        return EXIT_OK
    raise CommandError(f"No save files were found for {game.name} in {prefix}")


# --stop and --stop-all


def stop_sessions(
    sessions: SessionManager,
    games: list[GameEntry],
    reference: str,
    everything: bool = False,
) -> tuple[list[SessionRecord], str]:
    """Stop a game's sessions, or all of them; return them and what was meant.

    A reference that matches no listed game can still name a running
    session by its game key or exact name (for example a game whose library
    drive was unmounted while it ran). Raises ValueError when nothing matches.
    """
    active = sessions.active()
    if everything:
        chosen, label = active, "every game"
    else:
        try:
            game = resolve_game(games, reference)
        except ValueError:
            wanted = reference.strip().casefold()
            chosen = [
                record
                for record in active
                if record.game_key == reference.strip()
                or record.game_name.casefold() == wanted
            ]
            if not chosen:
                raise
            label = chosen[0].game_name
        else:
            chosen = [record for record in active if record.game_key == game.key]
            label = game.name
    for record in chosen:
        sessions.stop(record)
    return chosen, label


def describe_stop(stopped: list[SessionRecord], label: str) -> str:
    if not stopped:
        if label == "every game":
            return "No sessions are running"
        return f"{label} is not running"
    noun = "session" if len(stopped) == 1 else "sessions"
    return f"Stopping {len(stopped)} {noun} of {label}"


def answer_stop_request(
    request: dict[str, Any], games: list[GameEntry], sessions: SessionManager
) -> dict[str, Any]:
    """The running launcher's reply to a forwarded --stop or --stop-all."""
    everything = request.get("command") == "stop-all"
    try:
        stopped, label = stop_sessions(
            sessions, games, str(request.get("stop") or ""), everything
        )
    except ValueError as error:
        return {"ok": False, "handled": "stop", "usage": True, "message": str(error)}
    except OSError as error:
        return {"ok": False, "handled": "stop", "message": str(error)}
    return {
        "ok": True,
        "handled": "stop",
        "stopped": len(stopped),
        "message": describe_stop(stopped, label),
    }


def ask_running_instance(
    request: dict[str, Any], wait: float = FORWARD_WAIT_SECONDS
) -> dict[str, Any] | None:
    """Forward ``request`` to a running launcher; None when none is running.

    The instance lock tells a running (or starting) launcher from none at
    all, so no time is spent waiting when nothing runs.
    """
    from .instance import InstanceLock, forward_request

    lock = InstanceLock()
    try:
        free = lock.acquire()
    except OSError:
        free = False
    if free:
        lock.release()
        return None
    deadline = time.monotonic() + wait
    reply = forward_request(request)
    while reply is None and time.monotonic() < deadline:
        time.sleep(0.2)
        reply = forward_request(request)
    return reply


def run_stop(
    reference: str = "",
    everything: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    request = {
        "command": "stop-all" if everything else "stop",
        "stop": "" if everything else reference,
        # An older launcher without stop support treats this as "show
        # nothing" and answers without "handled".
        "launch": "",
        "show": False,
    }
    reply = ask_running_instance(request)
    if reply is not None and reply.get("handled") == "stop":
        message = str(reply.get("message", ""))
        if reply.get("ok"):
            print(message, file=out)
            return EXIT_OK
        print(message or "The running launcher refused to stop", file=err)
        return EXIT_USAGE if reply.get("usage") else EXIT_FAILED
    if reply is not None:
        print(
            "The running launcher does not support --stop; stopping directly",
            file=err,
        )
    sessions = _session_manager(err)
    if sessions is None:
        raise CommandError("Cannot read the session records")
    games = [] if everything else load_library(open_store()).games
    try:
        stopped, label = stop_sessions(sessions, games, reference, everything)
    except ValueError as error:
        raise UsageError(str(error)) from error
    print(describe_stop(stopped, label), file=out)
    return EXIT_OK


# --proton-update


class _InstallProgress:
    """Download and extraction progress on stderr, in place on a terminal."""

    def __init__(self, label: str, stream: TextIO):
        self.label = label
        self.stream = stream
        self.terminal = stream.isatty()
        self.last: tuple[str, int] = ("", -1)

    def __call__(self, stage: str, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total > 0 else -1
        step = percent if self.terminal else (percent // 25) * 25
        if (stage, step) == self.last:
            return
        self.last = (stage, step)
        verb = {"download": "downloading", "extract": "extracting"}.get(
            stage, "verifying"
        )
        text = f"{self.label}: {verb}"
        if percent >= 0:
            text += f" {percent}%"
            if stage == "download":
                text += f" of {format_size(total)}"
        if self.terminal:
            self.stream.write(f"\r\033[K{text}")
        else:
            self.stream.write(text + "\n")
        self.stream.flush()

    def finish(self) -> None:
        if self.terminal and self.last[0]:
            self.stream.write("\r\033[K")
            self.stream.flush()


def _install_update(
    update: BuildUpdate,
    client: ReleaseClient,
    steam_roots: list[Path],
    err: TextIO,
) -> Path:
    source = SOURCES_BY_ID[update.source_id]
    feed = client.fetch_releases(source)
    release = next((item for item in feed.releases if item.tag == update.tag), None)
    if release is None:
        raise ProtonBuildError(f"{update.tag} is no longer listed")
    asset = next(
        (item for item in release.assets if item.name == update.asset_name), None
    )
    if asset is None:
        raise ProtonBuildError(f"{update.asset_name} is no longer published")
    # Install next to the build being updated.
    target = next(
        (
            target
            for target in discover_targets(steam_roots)
            if any(build.source_id == source.id for build in list_installed(target))
        ),
        None,
    )
    if target is None:
        raise ProtonBuildError(f"No Steam install holds a {source.name} build")
    progress = _InstallProgress(update.label, err)
    try:
        result = install_release(target, source, release, asset, client, progress)
    finally:
        progress.finish()
    return result.path


def run_proton_update(
    install: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
    client: ReleaseClient | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    store = open_store()
    steam_roots = discover_steam_roots(store.settings["custom_steam_roots"])
    client = client or ReleaseClient()
    result = check_for_updates(steam_roots, client)
    for problem in result.errors:
        print(f"Could not check {problem}", file=err)
    if not result.completed:
        raise CommandError("No release list could be loaded")
    if not result.updates:
        print("Every installed community Proton build is up to date", file=out)
        return EXIT_OK
    for update in result.updates:
        installed = ", ".join(update.installed) or "none"
        print(f"{update.label}\t(installed: {installed})", file=out)
    if not install:
        return EXIT_OK
    failed = False
    for update in result.updates:
        try:
            path = _install_update(update, client, steam_roots, err)
        except AlreadyInstalledError as error:
            print(f"{update.label} is already installed at {error}", file=err)
            continue
        except (ProtonBuildError, OSError) as error:
            print(f"Could not install {update.label}: {error}", file=err)
            failed = True
            continue
        print(f"Installed {path}", file=out)
    if not failed:
        print("Restart Steam to use the new builds", file=out)
    return EXIT_FAILED if failed else EXIT_OK


# Dispatch


def run(options: argparse.Namespace) -> int:
    """Run the headless command ``options`` selects; return the exit status."""
    try:
        if options.list:
            return run_list(options.json)
        if options.diagnose is not None:
            return run_diagnose(options.diagnose, options.profile, options.json)
        if options.backup is not None:
            return run_backup(options.backup, options.profile)
        if options.stop is not None or options.stop_all:
            return run_stop(options.stop or "", options.stop_all)
        if options.proton_update:
            return run_proton_update(options.yes)
    except CommandError as error:
        print(error, file=sys.stderr)
        return error.exit_code
    except KeyboardInterrupt:
        print("Cancelled", file=sys.stderr)
        return EXIT_CANCELLED
    except BrokenPipeError:
        # Output piped into "head" and similar; not an error. Point stdout
        # at /dev/null so the interpreter's final flush stays quiet.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return EXIT_OK
    raise ValueError("No headless command was selected")
