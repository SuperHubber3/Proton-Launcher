# SPDX-License-Identifier: GPL-3.0-only
"""Find games the launcher has used whose executable or install is gone.

A game counts as "seen" when the configuration holds more than the entry
that merely selecting it creates: playtime, a launch, a favourite, a prefix
override, save backups, a named profile, or an executable the user chose.
For those games :func:`classify_games` reports one of:

- ``EXECUTABLE``: the game is still listed, but a profile's executable is gone
  (moved, or removed by an update). Its prefix is never offered for deletion.
- ``GAME``: the game is not listed any more (uninstalled, removed from Steam
  or another launcher), or the executable of a game added with "Add game…"
  is gone. Its prefixes may be deleted.
- ``UNAVAILABLE``: the path is on a drive that is not there right now: a
  missing or unmounted mount point, a library root that is gone or empty, or
  a folder under ``/mnt``, ``/media`` or ``/run/media`` that no mount covers.
  These are never reported at startup and are never offered for deletion.

The checks touch the disk, so callers run them off the GUI thread. Nothing
here uses Qt.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import vdf

from .external_games import (
    LauncherLocations,
    external_key,
    managed_prefix,
    new_custom_game,
)
from .models import GameEntry, GameSource
from .prefix_storage import (
    PROC_ROOT,
    TOOL_APP_NAMES,
    StorageEntry,
    StorageError,
    check_prefix_deletion,
    delete_prefix,
    in_use,
    read_manifest,
)
from .profile_prefix import is_managed as is_managed_profile_prefix
from .save_backups import MANUAL_REASON, create_backup, normalize_backup_settings
from .sessions import SessionRecord
from .util import unquote_path

ENABLED_KEY = "check_missing_games"
DISMISSED_KEY = "missing_games_dismissed"
PROFILE_PREFIX_KEY = "profile_prefix"
# Game-data field with the game's name, so a game that is gone can still be
# named; written by :func:`remember_names`.
NAME_KEY = "name"
DEFAULT_PROFILE_ID = "default"

MEDIA_ROOTS = (Path("/mnt"), Path("/media"), Path("/run/media"))
WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_FSTAB_SKIP_TYPES = {"swap", "proc", "sysfs", "tmpfs", "devpts", "none"}


class MissingKind(StrEnum):
    EXECUTABLE = "executable"
    GAME = "game"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class MissingGame:
    key: str
    name: str
    kind: MissingKind
    # Missing executables, absolute; the first is the one "Find new
    # executable…" replaces. Empty when nothing more specific is known.
    paths: tuple[str, ...]
    detail: str
    source: GameSource | None = None
    # Whether the game is still in the library (discovered this start).
    listed: bool = False
    last_played: float = 0.0
    install_dir: Path | None = None
    # Prefix folders the game used that still exist: the game's prefix,
    # its override and its profiles' own prefixes.
    prefixes: tuple[Path, ...] = ()
    external_id: str = ""

    @property
    def fingerprint(self) -> str:
        """What "Ignore" remembers; a different problem is reported again."""
        return "|".join([self.kind.value, *sorted(self.paths)] or [self.detail])

    @property
    def can_delete(self) -> bool:
        return self.kind == MissingKind.GAME

    @property
    def problem(self) -> str:
        if self.kind == MissingKind.EXECUTABLE:
            return "Executable missing"
        if self.kind == MissingKind.UNAVAILABLE:
            return "Drive not available"
        return "Game missing"


# Settings ------------------------------------------------------------------


def valid_dismissals(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def is_dismissed(settings: Mapping[str, Any], missing: MissingGame) -> bool:
    dismissed = settings.get(DISMISSED_KEY)
    return valid_dismissals(dismissed) and dismissed.get(missing.key) == (
        missing.fingerprint
    )


def dismiss(settings: dict[str, Any], missing: MissingGame) -> None:
    dismissed = settings.get(DISMISSED_KEY)
    if not valid_dismissals(dismissed):
        dismissed = {}
    dismissed[missing.key] = missing.fingerprint
    settings[DISMISSED_KEY] = dismissed


def undismissed(
    settings: Mapping[str, Any], found: Iterable[MissingGame]
) -> list[MissingGame]:
    """What the startup notice reports: not ignored, not on a missing drive."""
    return [
        item
        for item in found
        if item.kind != MissingKind.UNAVAILABLE and not is_dismissed(settings, item)
    ]


def prune_dismissals(settings: dict[str, Any], found: Iterable[MissingGame]) -> bool:
    """Forget dismissals of games that are fine again; return whether any went."""
    dismissed = settings.get(DISMISSED_KEY)
    if not valid_dismissals(dismissed) or not dismissed:
        return False
    current = {item.key for item in found}
    kept = {key: value for key, value in dismissed.items() if key in current}
    if kept == dismissed:
        return False
    settings[DISMISSED_KEY] = kept
    return True


def describe(found: list[MissingGame]) -> str:
    if len(found) == 1:
        return f"{found[0].name} can't be found."
    return f"{len(found)} games can't be found."


# Drives and mounts ---------------------------------------------------------


def _unescape_mount(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _mount_points(path: Path, fstab: bool) -> set[Path]:
    points: set[Path] = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return points
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or fields[0].startswith("#"):
            continue
        if fstab and fields[2] in _FSTAB_SKIP_TYPES:
            continue
        point = _unescape_mount(fields[1])
        if point.startswith("/") and (not fstab or point != "/"):
            points.add(Path(point))
    return points


@dataclass(frozen=True, slots=True)
class MountTable:
    """Current mounts, the mount points ``/etc/fstab`` expects, media roots."""

    mounted: frozenset[Path] = frozenset()
    expected: frozenset[Path] = frozenset()
    media_roots: tuple[Path, ...] = MEDIA_ROOTS

    @classmethod
    def read(
        cls,
        mounts: Path = Path("/proc/self/mounts"),
        fstab: Path = Path("/etc/fstab"),
    ) -> MountTable:
        return cls(
            frozenset(_mount_points(mounts, False)),
            frozenset(_mount_points(fstab, True)),
        )


def _under(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _reason_for(path: Path, mounts: MountTable) -> str:
    for point in sorted(mounts.expected, key=lambda item: -len(item.parts)):
        if _under(path, point) and point not in mounts.mounted:
            return f"{point} is not mounted."
    existing = _nearest_existing(path)
    if existing == path:
        return ""
    missing = Path(*path.parts[: len(existing.parts) + 1])
    if existing == Path(existing.anchor):
        return f"{missing} does not exist; it may be a drive that is not mounted."
    for root in mounts.media_roots:
        if not _under(existing, root):
            continue
        # A mount at or below the media root that holds the folder means
        # the drive is there and the file is really gone.
        covered = any(
            _under(existing, point) and _under(point, root) for point in mounts.mounted
        )
        if not covered:
            return f"{missing} is not available; its drive may be disconnected."
    return ""


def unavailable_reason(path: Path | str, mounts: MountTable) -> str:
    """Why ``path`` is missing because its drive is not there, or ``""``.

    ``""`` means the drive is there and the file is really gone. The path is
    checked as written and with symbolic links resolved, so a link into an
    unmounted drive counts too.
    """
    absolute = _absolute(Path(path))
    reason = _reason_for(absolute, mounts)
    if reason:
        return reason
    resolved = absolute.resolve(strict=False)
    return _reason_for(resolved, mounts) if resolved != absolute else ""


def library_unavailable(library: Path, mounts: MountTable) -> str:
    """Why a Steam library cannot be read right now, or ``""``.

    ``""`` also covers a library that is reachable but no longer a library.
    """
    if (library / "steamapps").is_dir():
        return ""
    reason = unavailable_reason(library / "steamapps", mounts)
    if reason:
        return reason
    try:
        if library.is_dir() and not any(library.iterdir()):
            return f"{library} is empty, so its drive may not be mounted."
    except OSError as error:
        return f"{library} cannot be read: {error}"
    return ""


# Steam libraries -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SteamLibrary:
    path: Path
    # App IDs Steam lists for this library; empty for custom libraries.
    app_ids: frozenset[int] = frozenset()


def read_steam_libraries(
    steam_root: Path, custom_libraries: Iterable[str] = ()
) -> list[SteamLibrary]:
    """Every library a Steam root lists, including ones that are offline."""
    found: dict[Path, set[int]] = {_absolute(steam_root): set()}
    config = steam_root / "steamapps" / "libraryfolders.vdf"
    try:
        with config.open(encoding="utf-8", errors="replace") as handle:
            folders = vdf.load(handle).get("libraryfolders", {})
    except OSError, ValueError, SyntaxError, TypeError, AttributeError:
        folders = {}
    if isinstance(folders, dict):
        for entry in folders.values():
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            path = _absolute(Path(str(entry["path"])))
            apps = entry.get("apps", {})
            ids = {
                int(item)
                for item in (apps if isinstance(apps, dict) else {})
                if str(item).isdigit()
            }
            found.setdefault(path, set()).update(ids)
    for value in custom_libraries:
        if value:
            found.setdefault(_absolute(Path(value)), set())
    return [SteamLibrary(path, frozenset(ids)) for path, ids in found.items()]


def parse_steam_key(key: str) -> tuple[GameSource, Path, int] | None:
    """Split ``steam:<root>:<app ID>`` and ``shortcut:…`` keys."""
    source, _, rest = key.partition(":")
    root, _, app_id = rest.rpartition(":")
    if source not in {GameSource.STEAM.value, GameSource.SHORTCUT.value}:
        return None
    if not root or not app_id.isdigit():
        return None
    return GameSource(source), Path(root), int(app_id)


def _key_source(key: str) -> GameSource | None:
    try:
        return GameSource(key.partition(":")[0])
    except ValueError:
        return None


# Profiles ------------------------------------------------------------------


def resolve_executable(value: str, install_dir: Path | None) -> Path | None:
    """A profile's executable as an absolute path, or None when unknowable.

    A relative path is taken relative to the game's install folder, the way
    exported profiles store it; without an install folder it cannot be
    checked.
    """
    text = os.path.expandvars(os.path.expanduser(unquote_path(value)))
    if not text or WINDOWS_PATH.match(text):
        return None
    path = Path(text)
    if not path.is_absolute():
        if install_dir is None:
            return None
        path = install_dir / path
    return Path(os.path.normpath(path))


def _profiles(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        return {}
    return {key: item for key, item in profiles.items() if isinstance(item, dict)}


def _profile_executable(profile: Mapping[str, Any]) -> str:
    if profile.get("mode", "executable") != "executable":
        return ""
    if profile.get("launch_through_steam"):
        return ""  # Steam starts the game; the field is not used
    value = profile.get("executable", "")
    return value.strip() if isinstance(value, str) else ""


def _default_executables(game: GameEntry | None) -> set[Path]:
    if game is None:
        return set()
    values = [game.shortcut_exe, game.default_executable]
    values.extend(option.executable for option in game.launch_options)
    result = set()
    for value in values:
        path = resolve_executable(value, game.install_dir) if value else None
        if path is not None:
            result.add(path)
    return result


def has_activity(data: Mapping[str, Any]) -> bool:
    """Whether the launcher has launched or been set up for the game."""
    numbers = ("playtime_seconds", "last_played", "launch_count")
    if any(
        isinstance(data.get(name), int | float) and data.get(name, 0) > 0
        for name in numbers
    ):
        return True
    if data.get("favorite") is True:
        return True
    override = data.get("prefix_override", "")
    if isinstance(override, str) and override.strip():
        return True
    if normalize_backup_settings(data.get("save_backups", {})).get("paths"):
        return True
    profiles = _profiles(data)
    if any(key != DEFAULT_PROFILE_ID for key in profiles):
        return True
    return any(
        isinstance(item.get(PROFILE_PREFIX_KEY), str)
        and item[PROFILE_PREFIX_KEY].strip()
        for item in profiles.values()
    )


def game_seen(data: Mapping[str, Any], game: GameEntry | None = None) -> bool:
    """Whether a configuration entry counts as a game "seen before".

    Selecting a game creates its entry with a Default profile, so the entry
    alone does not count. ``game`` is the listed game, if any: a profile whose
    executable differs from what the game would get by default was set by
    the user.
    """
    if has_activity(data):
        return True
    if game is None:
        return False
    defaults = _default_executables(game)
    for profile in _profiles(data).values():
        value = _profile_executable(profile)
        path = resolve_executable(value, game.install_dir) if value else None
        if path is not None and path not in defaults:
            return True
    return False


def _missing_profile_paths(
    data: Mapping[str, Any], install_dir: Path | None
) -> list[str]:
    paths: list[str] = []
    for profile in _profiles(data).values():
        value = _profile_executable(profile)
        path = resolve_executable(value, install_dir) if value else None
        if path is None or str(path) in paths:
            continue
        try:
            exists = path.is_file()
        except OSError:
            exists = False
        if not exists:
            paths.append(str(path))
    return paths


# Prefixes ------------------------------------------------------------------


def _exists(path: Path) -> bool:
    return path.is_symlink() or path.is_dir()


def _profile_prefixes(data: Mapping[str, Any]) -> list[Path]:
    result = []
    for profile in _profiles(data).values():
        value = profile.get(PROFILE_PREFIX_KEY, "")
        if isinstance(value, str) and value.strip():
            result.append(_absolute(Path(os.path.expandvars(value.strip()))))
    return result


def leftover_prefixes(
    key: str,
    data: Mapping[str, Any],
    game: GameEntry | None,
    libraries: Iterable[Path],
    managed_root: Path,
) -> tuple[Path, ...]:
    """Existing prefix folders that belong to the game, game's own first."""
    candidates: list[Path] = []
    if game is not None:
        candidates.append(game.default_prefix)
    else:
        parsed = parse_steam_key(key)
        if parsed is not None:
            candidates.extend(
                Path(library) / "steamapps" / "compatdata" / str(parsed[2])
                for library in libraries
            )
        else:
            candidates.append(managed_prefix(managed_root, key))
    override = data.get("prefix_override", "")
    if isinstance(override, str) and override.strip():
        candidates.append(_absolute(Path(os.path.expandvars(override.strip()))))
    candidates.extend(_profile_prefixes(data))
    result: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve(strict=False)
        if resolved in seen or not _exists(path):
            continue
        seen.add(resolved)
        result.append(path)
    return tuple(result)


def own_prefix(missing: MissingGame, stored: Mapping[str, Any]) -> Path | None:
    """The game's own prefix among its leftovers (not a profile's prefix)."""
    data = stored.get(missing.key, {})
    profile_paths = {
        path.resolve(strict=False)
        for path in _profile_prefixes(data if isinstance(data, dict) else {})
    }
    return next(
        (
            path
            for path in missing.prefixes
            if path.resolve(strict=False) not in profile_paths
        ),
        None,
    )


def unreliable_sources(
    issues: Iterable[Any], locations: LauncherLocations
) -> frozenset[GameSource]:
    """Launchers whose files the last scan could not fully read.

    Their games that are not listed are not reported: they may only be
    unreadable. An issue outside every known launcher folder counts against
    all of them.
    """
    heroic = {GameSource.HEROIC_EPIC, GameSource.HEROIC_GOG, GameSource.HEROIC_AMAZON}
    roots: list[tuple[Path, set[GameSource]]] = [
        *((root, heroic) for root in locations.heroic),
        *((data, {GameSource.LUTRIS}) for data, _config in locations.lutris),
        *((config, {GameSource.LUTRIS}) for _data, config in locations.lutris),
        *((root, {GameSource.BOTTLES}) for root in locations.bottles),
    ]
    everything = frozenset({*heroic, GameSource.LUTRIS, GameSource.BOTTLES})
    result: set[GameSource] = set()
    for issue in issues:
        path = Path(getattr(issue, "path", Path()))
        matched = [sources for root, sources in roots if _under(path, root)]
        if not matched or path == Path():
            return everything
        for sources in matched:
            result |= sources
    return frozenset(result)


# Classification ------------------------------------------------------------


@dataclass(slots=True)
class CheckInput:
    """Everything :func:`classify_games` needs, gathered on the GUI thread."""

    games: list[GameEntry]
    # The configuration's ``games`` object (a copy).
    stored: dict[str, Any]
    custom_libraries: list[str] = field(default_factory=list)
    managed_root: Path = Path()
    # Skip games of these sources that are not listed: their launcher's
    # files could not all be read, so a missing game may just be unread.
    unreliable_sources: frozenset[GameSource] = frozenset()


def _with_reason(
    paths: list[str], mounts: MountTable
) -> tuple[list[str], list[tuple[str, str]]]:
    gone: list[str] = []
    offline: list[tuple[str, str]] = []
    for path in paths:
        reason = unavailable_reason(path, mounts)
        if reason:
            offline.append((path, reason))
        else:
            gone.append(path)
    return gone, offline


def _last_played(data: Mapping[str, Any]) -> float:
    value = data.get("last_played", 0)
    return float(value) if isinstance(value, int | float) else 0.0


def _stored_name(key: str, data: Mapping[str, Any]) -> str:
    value = data.get(NAME_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    parsed = parse_steam_key(key)
    if parsed is not None:
        source, _root, app_id = parsed
        kind = "Steam game" if source == GameSource.STEAM else "Non-Steam shortcut"
        return f"{kind} {app_id}"
    return key.partition(":")[2] or key


def _listed_game(
    game: GameEntry,
    data: Mapping[str, Any],
    mounts: MountTable,
    prefixes: tuple[Path, ...],
) -> MissingGame | None:
    paths = _missing_profile_paths(data, game.install_dir)
    common = {
        "key": game.key,
        "name": game.name,
        "source": game.source,
        "listed": True,
        "last_played": _last_played(data),
        "install_dir": game.install_dir,
        "prefixes": prefixes,
        "external_id": game.external_id,
    }
    if game.source == GameSource.CUSTOM:
        executable = resolve_executable(game.default_executable, None)
        if executable is not None and not executable.is_file():
            exe = str(executable)
            paths = [exe, *(path for path in paths if path != exe)]
            reason = unavailable_reason(exe, mounts)
            if reason:
                return MissingGame(
                    kind=MissingKind.UNAVAILABLE,
                    paths=tuple(paths),
                    detail=reason,
                    **common,
                )
            return MissingGame(
                kind=MissingKind.GAME,
                paths=tuple(paths),
                detail=f"The game's executable is gone: {exe}",
                **common,
            )
    if not paths:
        return None
    gone, offline = _with_reason(paths, mounts)
    if gone:
        detail = (
            f"The executable is gone: {gone[0]}"
            if len(gone) == 1
            else f"{len(gone)} profile executables are gone."
        )
        return MissingGame(
            kind=MissingKind.EXECUTABLE, paths=tuple(gone), detail=detail, **common
        )
    return MissingGame(
        kind=MissingKind.UNAVAILABLE,
        paths=tuple(path for path, _reason in offline),
        detail=offline[0][1],
        **common,
    )


def _steam_drive_problem(
    parsed: tuple[GameSource, Path, int],
    libraries: list[SteamLibrary],
    mounts: MountTable,
) -> str:
    source, root, app_id = parsed
    root_problem = library_unavailable(root, mounts)
    if root_problem:
        return f"The Steam folder is not available. {root_problem}"
    if source == GameSource.SHORTCUT:
        # Shortcuts live in the Steam folder's userdata, not in a library;
        # an offline executable is checked separately.
        return ""
    owning = [library for library in libraries if app_id in library.app_ids]
    if owning:
        for library in owning:
            reason = library_unavailable(library.path, mounts)
            if reason:
                return f"Its Steam library is not available. {reason}"
        return ""
    for library in libraries:
        reason = library_unavailable(library.path, mounts)
        if reason:
            return (
                "A Steam library is not available, and the game may be "
                f"installed there. {reason}"
            )
    return ""


def _has_manifest(libraries: list[SteamLibrary], app_id: int) -> bool:
    return any(
        (library.path / "steamapps" / f"appmanifest_{app_id}.acf").is_file()
        for library in libraries
    )


def _unlisted_game(
    key: str,
    data: Mapping[str, Any],
    check: CheckInput,
    mounts: MountTable,
    libraries_for: Callable[[Path], list[SteamLibrary]],
    listed: list[GameEntry],
) -> MissingGame | None:
    source = _key_source(key)
    if source is None:
        return None
    if source in check.unreliable_sources:
        return None
    paths = _missing_profile_paths(data, None)
    parsed = parse_steam_key(key)
    available: list[Path] = []
    problem = ""
    detail = ""
    if parsed is not None:
        source, root, app_id = parsed
        libraries = libraries_for(root)
        if source == GameSource.STEAM and _has_manifest(libraries, app_id):
            return None  # installed, but its manifest could not be read
        problem = _steam_drive_problem(parsed, libraries, mounts)
        available = [
            library.path
            for library in libraries
            if (library.path / "steamapps").is_dir()
        ]
        elsewhere = [
            game
            for game in listed
            if game.source == source and game.app_id == app_id and game.key != key
        ]
        if source == GameSource.STEAM:
            detail = f"Steam no longer lists the game (app {app_id})."
        else:
            detail = "Steam no longer has this non-Steam shortcut."
        if elsewhere:
            detail += f" It is listed under another Steam folder: {elsewhere[0].label}"
    else:
        detail = f"{source.display_name} no longer lists the game."
    gone, offline = _with_reason(paths, mounts)
    if not problem and offline and not gone:
        problem = offline[0][1]
    prefixes = leftover_prefixes(key, data, None, available, check.managed_root)
    common = {
        "key": key,
        "name": _stored_name(key, data),
        "source": source,
        "listed": False,
        "last_played": _last_played(data),
        "prefixes": prefixes,
        "external_id": "" if parsed is not None else key.partition(":")[2],
    }
    if problem:
        return MissingGame(
            kind=MissingKind.UNAVAILABLE,
            paths=tuple(paths),
            detail=problem,
            **common,
        )
    return MissingGame(
        kind=MissingKind.GAME, paths=tuple(gone), detail=detail, **common
    )


def classify_games(
    check: CheckInput,
    mounts: MountTable,
    libraries_for: Callable[[Path], list[SteamLibrary]] | None = None,
) -> list[MissingGame]:
    """Every seen game whose executable or install is gone, by name.

    ``libraries_for`` returns a Steam root's libraries (offline ones too);
    it defaults to :func:`read_steam_libraries` with the custom libraries.
    """
    if libraries_for is None:
        cache: dict[Path, list[SteamLibrary]] = {}

        def libraries_for(root: Path) -> list[SteamLibrary]:
            if root not in cache:
                cache[root] = read_steam_libraries(root, check.custom_libraries)
            return cache[root]

    by_key = {game.key: game for game in check.games}
    found: list[MissingGame] = []
    for key, data in check.stored.items():
        if not isinstance(data, dict):
            continue
        game = by_key.get(key)
        if not game_seen(data, game):
            continue
        if game is not None:
            prefixes = leftover_prefixes(key, data, game, (), check.managed_root)
            result = _listed_game(game, data, mounts, prefixes)
        else:
            result = _unlisted_game(
                key, data, check, mounts, libraries_for, check.games
            )
        if result is not None:
            found.append(result)
    found.sort(key=lambda item: (item.name.casefold(), item.key))
    return found


def run_check(check: CheckInput, mounts: MountTable | None = None) -> list[MissingGame]:
    """Read the mount table and classify; for a worker thread."""
    return classify_games(check, mounts or MountTable.read())


def remember_names(stored: dict[str, Any], games: Iterable[GameEntry]) -> bool:
    """Store the names of listed, seen games; return whether any changed.

    The configuration is keyed by game, not name, so without this a game
    that is gone could only be called "Steam game 1245620".
    """
    changed = False
    for game in games:
        data = stored.get(game.key)
        if not isinstance(data, dict) or data.get(NAME_KEY) == game.name:
            continue
        if game_seen(data, game):
            data[NAME_KEY] = game.name
            changed = True
    return changed


# Relinking -----------------------------------------------------------------


def _same(first: Path, second: Path) -> bool:
    return os.path.normpath(first) == os.path.normpath(second)


def relink_profiles(
    data: dict[str, Any],
    old_path: str,
    new_path: Path,
    install_dir: Path | None,
) -> list[str]:
    """Point every profile that used ``old_path`` at ``new_path``.

    A relative executable stays relative when the new file is inside the
    install folder. A working directory that was the old executable's
    folder follows it. Returns the IDs of the changed profiles.
    """
    old = Path(os.path.normpath(old_path))
    new_path = Path(os.path.normpath(_absolute(new_path)))
    changed: list[str] = []
    for profile_id, profile in _profiles(data).items():
        value = profile.get("executable", "")
        if not isinstance(value, str) or profile.get("mode", "executable") != (
            "executable"
        ):
            continue
        current = resolve_executable(value, install_dir)
        if current is None or not _same(current, old):
            continue
        relative = not Path(
            os.path.expandvars(os.path.expanduser(unquote_path(value)))
        ).is_absolute()
        if (
            relative
            and install_dir is not None
            and new_path.is_relative_to(install_dir)
        ):
            profile["executable"] = new_path.relative_to(install_dir).as_posix()
        else:
            profile["executable"] = str(new_path)
        working = profile.get("working_directory", "")
        if isinstance(working, str) and working.strip():
            text = unquote_path(working)
            if not WINDOWS_PATH.match(text) and _same(
                _absolute(Path(text)), old.parent
            ):
                profile["working_directory"] = str(new_path.parent)
        changed.append(profile_id)
    return changed


def relink_custom_game(
    records: list[Any], external_id: str, old_path: str, new_path: Path
) -> bool:
    """Update an "Add game…" record whose executable was ``old_path``."""
    for record in records:
        if not isinstance(record, dict) or record.get("id") != external_id:
            continue
        current = resolve_executable(str(record.get("executable", "")), None)
        if current is not None and _same(current, Path(old_path)):
            record["executable"] = str(_absolute(new_path))
            return True
    return False


def adopt_as_custom_game(
    stored: dict[str, Any],
    settings: dict[str, Any],
    missing: MissingGame,
    executable: Path,
    prefix: Path | None,
) -> tuple[str, dict[str, str]]:
    """Turn a game no launcher lists into an "Add game…" game.

    Its profiles, playtime and other data move to the new game's key; the
    executable of every profile that used a missing one (or none) becomes
    ``executable``, and Steam-only launch settings are turned off. Returns
    the new key and the new "Add game…" record.
    """
    record = new_custom_game(
        missing.name, str(_absolute(executable)), str(prefix) if prefix else ""
    )
    new_key = external_key(GameSource.CUSTOM, record["id"])
    data = deepcopy(stored.get(missing.key, {}))
    for old in missing.paths:
        relink_profiles(data, old, executable, None)
    for profile_id, profile in _profiles(data).items():
        profile["game_key"] = new_key
        profile["id"] = profile_id
        profile["launch_through_steam"] = False
        if (
            profile.get("mode", "executable") == "executable"
            and not str(profile.get("executable", "")).strip()
        ):
            profile["executable"] = str(_absolute(executable))
    stored.pop(missing.key, None)
    stored[new_key] = data
    settings["custom_games"] = [*settings.get("custom_games", []), record]
    dismissed = settings.get(DISMISSED_KEY)
    if valid_dismissals(dismissed):
        dismissed.pop(missing.key, None)
    return new_key, record


def forget_game(stored: dict[str, Any], settings: dict[str, Any], key: str) -> None:
    """Remove the launcher's data for a game, and its "Add game…" record."""
    stored.pop(key, None)
    dismissed = settings.get(DISMISSED_KEY)
    if valid_dismissals(dismissed):
        dismissed.pop(key, None)
    source, _, external_id = key.partition(":")
    if source == GameSource.CUSTOM.value and isinstance(
        settings.get("custom_games"), list
    ):
        settings["custom_games"] = [
            record
            for record in settings["custom_games"]
            if not (isinstance(record, dict) and record.get("id") == external_id)
        ]


# Deleting leftovers --------------------------------------------------------


@dataclass(slots=True)
class LeftoverPrefix:
    path: Path
    label: str
    entry: StorageEntry
    # Why it must not be deleted; empty when it may be.
    problem: str = ""

    @property
    def deletable(self) -> bool:
        return not self.problem


@dataclass(slots=True)
class DeletePlan:
    missing: MissingGame
    prefixes: list[LeftoverPrefix]
    # Save backup settings (with the effective folder) when the game has
    # save folders set up; None otherwise.
    backup_settings: dict[str, Any] | None = None

    @property
    def deletable(self) -> list[LeftoverPrefix]:
        return [item for item in self.prefixes if item.deletable]


def _storage_entry(path: Path, key: str, libraries: Iterable[Path]) -> StorageEntry:
    entry = StorageEntry([key], [key], prefix=path)
    resolved_parent = path.parent.resolve(strict=False)
    for library in libraries:
        compatdata = Path(library) / "steamapps" / "compatdata"
        if path.name.isdigit() and resolved_parent == compatdata.resolve(strict=False):
            app_id = int(path.name)
            entry.prefix_root = compatdata
            entry.library = Path(library)
            entry.app_id = app_id
            manifest = read_manifest([Path(library)], app_id)
            entry.tool = app_id in TOOL_APP_NAMES or bool(
                manifest and manifest.component
            )
            break
    return entry


def _prefix_owners(
    path: Path,
    key: str,
    games: Iterable[GameEntry],
    stored: Mapping[str, Any],
) -> list[str]:
    """Other games and profiles that use ``path`` as their prefix."""
    resolved = path.resolve(strict=False)
    owners: list[str] = []
    for game in games:
        if game.key == key:
            continue
        data = stored.get(game.key, {})
        override = data.get("prefix_override", "") if isinstance(data, dict) else ""
        candidates = [game.default_prefix]
        if isinstance(override, str) and override.strip():
            candidates.append(_absolute(Path(override.strip())))
        if any(item.resolve(strict=False) == resolved for item in candidates):
            owners.append(game.label)
    for other_key, data in stored.items():
        if other_key == key or not isinstance(data, dict):
            continue
        override = data.get("prefix_override", "")
        values = [override] if isinstance(override, str) else []
        values.extend(
            str(item.get(PROFILE_PREFIX_KEY, "")) for item in _profiles(data).values()
        )
        for value in values:
            if (
                value.strip()
                and _absolute(Path(value.strip())).resolve(strict=False) == resolved
            ):
                owners.append(other_key)
                break
    return list(dict.fromkeys(owners))


def _label(path: Path, missing: MissingGame, stored: Mapping[str, Any]) -> str:
    data = stored.get(missing.key, {})
    for profile in _profiles(data if isinstance(data, dict) else {}).values():
        value = profile.get(PROFILE_PREFIX_KEY, "")
        if (
            isinstance(value, str)
            and value.strip()
            and _absolute(Path(value.strip())) == path
        ):
            return f"Prefix of profile “{profile.get('name', '')}”"
    return "Game prefix"


def build_delete_plan(
    missing: MissingGame,
    *,
    games: Iterable[GameEntry],
    stored: Mapping[str, Any],
    libraries: Iterable[Path],
    protected: Iterable[Path],
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
    backup_settings: dict[str, Any] | None = None,
    profile_prefix_root: Path | None = None,
) -> DeletePlan:
    """What "Delete leftovers…" would remove, with a reason for each refusal.

    Only games that are gone (``MissingKind.GAME``) qualify. Every folder
    goes through the prefix storage guards: no Steam tool or runtime data,
    no symbolic links, nothing a running game uses, nothing that contains a
    library or install folder, and nothing another game or profile uses. A
    profile prefix the user chose (not one the launcher created) is kept.
    """
    if not missing.can_delete:
        raise ValueError(
            f"{missing.name} is still installed, so its prefix is not deleted."
        )
    games = list(games)
    libraries = list(libraries)
    protected = list(protected)
    records = list(records)
    profile_paths = set()
    data = stored.get(missing.key, {})
    if isinstance(data, dict):
        profile_paths = {path.resolve(strict=False) for path in _profile_prefixes(data)}
    items: list[LeftoverPrefix] = []
    for path in missing.prefixes:
        entry = _storage_entry(path, missing.key, libraries)
        label = _label(path, missing, stored)
        problem = ""
        try:
            check_prefix_deletion(entry, protected)
        except StorageError as error:
            problem = str(error)
        if not problem and path.resolve(strict=False) in profile_paths:
            if not is_managed_profile_prefix(path, profile_prefix_root):
                problem = (
                    f"{path} is a folder you chose for a profile; Proton "
                    "Launcher only deletes profile prefixes it created."
                )
        if not problem:
            owners = _prefix_owners(path, missing.key, games, stored)
            if owners:
                problem = f"{path} is also used by: " + ", ".join(owners)
        if not problem:
            users = in_use(entry, records, proc_root)
            if users:
                problem = f"{path} is in use:\n" + "\n".join(users)
        items.append(LeftoverPrefix(path, label, entry, problem))
    settings = None
    if (
        backup_settings is not None
        and normalize_backup_settings(backup_settings)["paths"]
    ):
        settings = backup_settings
    return DeletePlan(missing, items, settings)


@dataclass(slots=True)
class DeleteResult:
    deleted: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def execute_delete_plan(
    plan: DeletePlan,
    selected: Iterable[Path],
    *,
    protected: Iterable[Path],
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
    back_up: bool = False,
) -> DeleteResult:
    """Delete the selected, allowed prefixes; for a worker thread.

    With ``back_up`` the saves are backed up from each prefix first, and a
    failed backup stops before anything is deleted. Every guard runs again
    right before each deletion.
    """
    wanted = {path.resolve(strict=False) for path in selected}
    chosen = [
        item for item in plan.deletable if item.path.resolve(strict=False) in wanted
    ]
    protected = list(protected)
    records = list(records)
    result = DeleteResult()
    if back_up and plan.backup_settings is not None:
        # Every prefix deleted below needs its own archive, so pruning must not
        # take an earlier archive of this batch.
        created: list[Path] = []
        for item in chosen:
            try:
                backup = create_backup(
                    plan.missing.key,
                    plan.backup_settings,
                    item.path,
                    MANUAL_REASON,
                    protect=created,
                )
            except (OSError, ValueError) as error:
                raise StorageError(
                    f"The save backup failed, so nothing was deleted: {error}"
                ) from error
            if backup is not None:
                created.append(backup.path)
                result.notes.append(
                    f"Backed up {backup.file_count} save file(s) to {backup.path}"
                )
    for item in chosen:
        try:
            result.deleted.append(
                delete_prefix(item.entry, protected, records, proc_root)
            )
        except StorageError as error:
            result.errors.append(str(error))
    return result
