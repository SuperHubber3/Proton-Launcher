# SPDX-License-Identifier: GPL-3.0-only
"""Find Proton prefixes and shader caches, measure them, and clean them up.

Prefixes come from every Steam library's ``steamapps/compatdata`` folder, from
the loaded games (``GameEntry.default_prefix``, so launcher-managed prefixes
appear too) and from prefix overrides in the configuration. Shader caches come
from ``steamapps/shadercache``.

Deleting is guarded: Steam tool and runtime entries are never deleted, a
library prefix must be a real directory directly inside its library's
``compatdata`` folder, symbolic links are never followed, and a prefix that a
running session or process uses is refused.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import vdf

from .models import GameEntry, GameSource, ProtonInstallation
from .proton import read_prefix_metadata
from .sessions import SessionRecord
from .steam import is_component
from .util import configured_path, expanded_path

if TYPE_CHECKING:
    from .profile_prefix import ProfilePrefixOwner

PROC_ROOT = Path("/proc")

# Steam apps that are tools or runtimes rather than games. Steam sometimes
# creates compatdata folders for them; they must never be deleted. Installed
# tools are also recognised from their appmanifest (``steam.is_component``).
TOOL_APP_NAMES: dict[int, str] = {
    0: "Steam shared compatibility data",
    7: "Steam client",
    228980: "Steamworks Common Redistributables",
    858280: "Proton 3.7",
    891390: "Steam Play 2.0 Manifests",
    930400: "Proton 3.7 Beta",
    961940: "Proton 3.16",
    996510: "Proton 3.16 Beta",
    1054830: "Proton 4.2",
    1070560: "Steam Linux Runtime 1.0 (scout)",
    1113280: "Proton 4.11",
    1161040: "Proton BattlEye Runtime",
    1245040: "Proton 5.0",
    1391110: "Steam Linux Runtime 2.0 (soldier)",
    1420170: "Proton 5.13",
    1493710: "Proton Experimental",
    1580130: "Proton 6.3",
    1628350: "Steam Linux Runtime 3.0 (sniper)",
    1826330: "Proton EasyAntiCheat Runtime",
    1887720: "Proton 7.0",
    2180100: "Proton Hotfix",
    2348590: "Proton 8.0",
    2805730: "Proton 9.0",
    3658110: "Proton 10.0",
    4183110: "Steam Linux Runtime 4.0",
}

# Environment variables that tie a process to a prefix or shader cache.
_PATH_VARIABLES = (
    b"STEAM_COMPAT_DATA_PATH=",
    b"WINEPREFIX=",
    b"STEAM_COMPAT_SHADER_PATH=",
)
_APP_ID_VARIABLE = b"STEAM_COMPAT_APP_ID="


class StorageError(ValueError):
    """An action on a prefix or shader cache was refused or failed."""


class ScanCancelled(Exception):
    pass


@dataclass(slots=True)
class TreeSize:
    """Disk usage of one folder tree, like ``du``.

    ``bytes`` counts each hard-linked file once within the tree. ``unique``
    also skips files already counted in another tree measured with the same
    ``seen_links`` set, so the ``unique`` values of several trees add up to
    the space they use together.
    """

    bytes: int = 0
    unique: int = 0
    files: int = 0
    newest: float = 0.0
    errors: int = 0


@dataclass(slots=True)
class StorageEntry:
    names: list[str]
    game_keys: list[str] = field(default_factory=list)
    installed: bool = False
    tool: bool = False
    app_id: int | None = None
    library: Path | None = None
    prefix: Path | None = None
    # The library's compatdata folder when the prefix is a Steam library
    # prefix; None for prefixes in custom locations.
    prefix_root: Path | None = None
    shader_cache: Path | None = None
    measured: bool = False
    prefix_size: int = 0
    prefix_unique: int = 0
    shader_size: int = 0
    shader_unique: int = 0
    modified: float = 0.0
    proton: str = ""
    errors: int = 0
    # "Game · Profile" for each profile whose own prefix this is
    # (profile_prefix.py).
    profiles: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return ", ".join(self.names)

    @property
    def total_size(self) -> int:
        return self.prefix_size + self.shader_size

    @property
    def is_empty(self) -> bool:
        return self.prefix is None and self.shader_cache is None


@dataclass(slots=True)
class StorageTotals:
    entries: int = 0
    prefix_bytes: int = 0
    shader_bytes: int = 0
    unique_bytes: int = 0


def totals(entries: Iterable[StorageEntry]) -> StorageTotals:
    result = StorageTotals()
    for entry in entries:
        result.entries += 1
        result.prefix_bytes += entry.prefix_size
        result.shader_bytes += entry.shader_size
        result.unique_bytes += entry.prefix_unique + entry.shader_unique
    return result


# Measuring ------------------------------------------------------------------


def _usage(info: os.stat_result) -> int:
    return info.st_blocks * 512


def measure_tree(
    root: Path,
    seen_links: set[tuple[int, int]] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> TreeSize:
    """Measure ``root`` without following symbolic links inside it.

    ``root`` itself may be a link to a folder; links below it are counted as
    links, so a prefix's ``dosdevices/z:`` link to ``/`` adds nothing.
    """
    seen_links = set() if seen_links is None else seen_links
    result = TreeSize()
    local_links: set[tuple[int, int]] = set()
    try:
        info = os.stat(root)
    except OSError:
        result.errors += 1
        return result
    result.bytes = result.unique = _usage(info)
    result.newest = info.st_mtime
    if not stat.S_ISDIR(info.st_mode):
        result.files = 1
        return result
    stack = [os.fspath(root)]
    while stack:
        if cancelled():
            raise ScanCancelled
        directory = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError:
            result.errors += 1
            continue
        with iterator:
            for item in iterator:
                try:
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    result.errors += 1
                    continue
                result.newest = max(result.newest, info.st_mtime)
                size = _usage(info)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(item.path)
                    result.bytes += size
                    result.unique += size
                    continue
                if info.st_nlink > 1:
                    key = (info.st_dev, info.st_ino)
                    if key in local_links:
                        continue
                    local_links.add(key)
                    result.files += 1
                    result.bytes += size
                    if key not in seen_links:
                        seen_links.add(key)
                        result.unique += size
                    continue
                result.files += 1
                result.bytes += size
                result.unique += size
    return result


def describe_proton(prefix: Path, installations: list[ProtonInstallation]) -> str:
    metadata = read_prefix_metadata(prefix, installations)
    if metadata.state == "uninitialized":
        return "Uninitialized"
    if metadata.state == "known":
        return metadata.display_name
    return metadata.version or "Unknown"


def measure_entries(
    entries: list[StorageEntry],
    installations: list[ProtonInstallation],
    progress: Callable[[int, StorageEntry], None] = lambda _index, _entry: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> StorageTotals:
    """Fill in sizes, Proton versions and modification times in place.

    ``progress`` is called after each entry with its index.
    """
    seen_links: set[tuple[int, int]] = set()
    for index, entry in enumerate(entries):
        if cancelled():
            raise ScanCancelled
        newest = 0.0
        errors = 0
        if entry.prefix is not None:
            size = measure_tree(entry.prefix, seen_links, cancelled)
            entry.prefix_size, entry.prefix_unique = size.bytes, size.unique
            newest, errors = size.newest, size.errors
            entry.proton = describe_proton(entry.prefix, installations)
        if entry.shader_cache is not None:
            size = measure_tree(entry.shader_cache, seen_links, cancelled)
            entry.shader_size, entry.shader_unique = size.bytes, size.unique
            newest = max(newest, size.newest)
            errors += size.errors
        entry.modified = newest
        entry.errors = errors
        entry.measured = True
        progress(index, entry)
    return totals(entries)


# Finding prefixes -----------------------------------------------------------


def _resolved(path: Path) -> Path:
    return path.resolve(strict=False)


def game_prefix(game: GameEntry, override: str = "") -> Path:
    """The prefix a game launches with: its override, else its default."""
    return expanded_path(override) if override else game.default_prefix


def _game_installed(game: GameEntry) -> bool:
    return game.install_dir is None or game.install_dir.is_dir()


@dataclass(slots=True)
class _Manifest:
    name: str
    installed: bool
    component: bool


def read_manifest(libraries: Iterable[Path], app_id: int) -> _Manifest | None:
    """The appmanifest for ``app_id`` in any library, if one can be read."""
    for library in libraries:
        path = library / "steamapps" / f"appmanifest_{app_id}.acf"
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                state = vdf.load(handle).get("AppState", {})
        except OSError, ValueError, SyntaxError, TypeError, AttributeError:
            continue
        if not isinstance(state, dict):
            continue
        name = str(state.get("name", "")).strip()
        install_dir = str(state.get("installdir", "")).strip()
        installed = (
            bool(install_dir)
            and (library / "steamapps" / "common" / install_dir).is_dir()
        )
        return _Manifest(name, installed, is_component(app_id, name, install_dir))
    return None


def _unowned_identity(
    app_id: int | None, libraries: list[Path]
) -> tuple[str, bool, bool]:
    """Name, installed state and tool flag for an ID no loaded game owns."""
    if app_id is None:
        return "Unknown game", False, False
    manifest = read_manifest(libraries, app_id)
    if app_id in TOOL_APP_NAMES:
        name = manifest.name if manifest and manifest.name else TOOL_APP_NAMES[app_id]
        return name, bool(manifest and manifest.installed), True
    if manifest is not None:
        if manifest.component:
            return (
                manifest.name or f"Steam tool (ID {app_id})",
                manifest.installed,
                True,
            )
        if manifest.name:
            return manifest.name, manifest.installed, False
    return f"Uninstalled game (ID {app_id})", False, False


def _key_app_id(game_key: str) -> int | None:
    tail = game_key.rsplit(":", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _unique_libraries(libraries: Iterable[Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[Path] = set()
    for library in libraries:
        resolved = _resolved(library)
        if resolved not in seen:
            seen.add(resolved)
            result.append(resolved)
    return result


def _numbered_children(folder: Path) -> list[Path]:
    try:
        children = list(folder.iterdir())
    except OSError:
        return []
    return sorted(
        (
            child
            for child in children
            if child.name.isdigit() and (child.is_dir() or child.is_symlink())
        ),
        key=lambda child: int(child.name),
    )


def collect_entries(
    games: Iterable[GameEntry],
    overrides: dict[str, str],
    libraries: Iterable[Path],
    profile_prefixes: Iterable[ProfilePrefixOwner] = (),
) -> list[StorageEntry]:
    """List every prefix and shader cache that exists on disk.

    ``overrides`` maps game keys to prefix override paths from the
    configuration and may name games that are no longer loaded.
    ``profile_prefixes`` lists the profiles' own prefixes and unused
    launcher-made profile prefix folders.
    """
    games = list(games)
    libraries = _unique_libraries(libraries)
    owners_by_path: dict[Path, list[GameEntry]] = {}
    # Folders are matched by their resolved path, but deletion is checked on
    # the path as configured, so a prefix later replaced by a link is refused
    # instead of deleting the link's target.
    configured: dict[Path, Path] = {}

    def remember(path: Path) -> Path:
        path = configured_path(path)
        resolved = _resolved(path)
        if resolved not in configured or path.is_symlink():
            configured[resolved] = path
        return resolved

    for game in games:
        paths = {remember(game.default_prefix)}
        override = overrides.get(game.key, "")
        if override:
            paths.add(remember(configured_path(override)))
        for path in paths:
            owners_by_path.setdefault(path, []).append(game)

    entries: list[StorageEntry] = []
    by_prefix: dict[Path, StorageEntry] = {}
    by_library_id: dict[tuple[Path, int], StorageEntry] = {}

    def library_entry(library: Path, child: Path) -> StorageEntry:
        app_id = int(child.name)
        entry = by_library_id.get((library, app_id))
        if entry is not None:
            return entry
        compat = _resolved(library / "steamapps" / "compatdata" / child.name)
        owners = list(owners_by_path.get(compat, []))
        if not owners:
            owners = [
                game
                for game in games
                if game.source == GameSource.STEAM and game.app_id == app_id
            ]
        if owners:
            entry = StorageEntry(
                [game.name for game in owners],
                [game.key for game in owners],
                any(_game_installed(game) for game in owners),
            )
        else:
            name, installed, tool = _unowned_identity(app_id, libraries)
            entry = StorageEntry([name], [], installed, tool)
        entry.app_id = app_id
        entry.library = library
        by_library_id[(library, app_id)] = entry
        entries.append(entry)
        return entry

    for library in libraries:
        compatdata = library / "steamapps" / "compatdata"
        for child in _numbered_children(compatdata):
            entry = library_entry(library, child)
            entry.prefix = child
            entry.prefix_root = compatdata
            by_prefix[_resolved(child)] = entry
        for child in _numbered_children(library / "steamapps" / "shadercache"):
            library_entry(library, child).shader_cache = child

    # Prefixes outside Steam libraries: overrides and launcher-managed ones.
    for path, owners in owners_by_path.items():
        if path in by_prefix or not path.is_dir():
            continue
        entry = StorageEntry(
            [game.name for game in owners],
            [game.key for game in owners],
            any(_game_installed(game) for game in owners),
            prefix=configured.get(path, path),
        )
        by_prefix[path] = entry
        entries.append(entry)

    loaded = {game.key for game in games}
    for key, override in overrides.items():
        if key in loaded or not override:
            continue
        path = remember(configured_path(override))
        if not path.is_dir():
            continue
        existing = by_prefix.get(path)
        if existing is not None:
            if key not in existing.game_keys:
                existing.game_keys.append(key)
            continue
        app_id = _key_app_id(key)
        name, installed, _tool = _unowned_identity(app_id, libraries)
        entry = StorageEntry(
            [name], [key], installed, app_id=app_id, prefix=configured[path]
        )
        by_prefix[path] = entry
        entries.append(entry)

    # Profiles' own prefixes, named after their game and profile. The game's
    # key makes a running session of that game count as "in use".
    games_by_key = {game.key: game for game in games}
    for owner in profile_prefixes:
        # Deduplicate by the resolved folder, but keep the configured path as
        # the entry's prefix: if it was replaced by a link, the deletion check
        # must see the link and refuse, not delete the folder it points to.
        path = _resolved(owner.path)
        if not path.is_dir():
            continue
        game = games_by_key.get(owner.game_key)
        entry = by_prefix.get(path)
        if entry is None:
            entry = StorageEntry(
                [owner.label],
                installed=bool(owner.profile_id and game and _game_installed(game)),
                prefix=owner.path,
            )
            by_prefix[path] = entry
            entries.append(entry)
        elif owner.label not in entry.names:
            entry.names.append(owner.label)
        if owner.game_key and owner.game_key not in entry.game_keys:
            entry.game_keys.append(owner.game_key)
        if owner.profile_id:
            entry.profiles.append(f"{owner.game_name} · {owner.profile_name}")
    return entries


def protected_paths(
    games: Iterable[GameEntry],
    libraries: Iterable[Path],
    steam_roots: Iterable[Path] = (),
) -> frozenset[Path]:
    """Folders a prefix deletion must never remove or contain."""
    paths = {Path("/"), _resolved(Path.home())}
    for root in steam_roots:
        paths.add(_resolved(root))
    for library in libraries:
        steamapps = library / "steamapps"
        paths.update(
            _resolved(path)
            for path in (
                library,
                steamapps,
                steamapps / "common",
                steamapps / "compatdata",
                steamapps / "shadercache",
            )
        )
    for game in games:
        paths.add(_resolved(game.steam_root))
        paths.add(_resolved(game.library_root))
        if game.install_dir is not None:
            paths.add(_resolved(game.install_dir))
    return frozenset(paths)


# Safety checks --------------------------------------------------------------


def looks_like_prefix(path: Path) -> bool:
    """Whether ``path`` holds a Proton or Wine prefix."""
    return any(
        (
            (path / "pfx").is_dir(),
            (path / "drive_c").is_dir(),
            (path / "system.reg").is_file(),
            (path / "config_info").is_file(),
            (path / "version").is_file(),
        )
    )


def check_prefix_deletion(entry: StorageEntry, protected: Iterable[Path]) -> Path:
    """Return the folder to delete, or raise ``StorageError`` explaining why not."""
    if entry.prefix is None:
        raise StorageError("There is no prefix to delete.")
    if entry.tool:
        raise StorageError(
            f"{entry.prefix} belongs to a Steam tool or runtime and is never deleted."
        )
    path = entry.prefix
    if path.is_symlink():
        raise StorageError(
            f"{path} is a symbolic link to {_resolved(path)}. Proton Launcher "
            "does not delete through links; remove it yourself."
        )
    if not path.is_dir():
        raise StorageError(f"{path} does not exist.")
    resolved = _resolved(path)
    if entry.prefix_root is not None:
        root = _resolved(entry.prefix_root)
        if not path.name.isdigit() or resolved.parent != root:
            raise StorageError(f"{path} is not a prefix inside {root}.")
    else:
        if len(resolved.parts) < 4:
            raise StorageError(f"Refusing to delete the broad path {resolved}.")
        if not looks_like_prefix(resolved):
            raise StorageError(f"{resolved} does not look like a Proton prefix.")
    for item in protected:
        item = _resolved(item)
        if item == resolved or item.is_relative_to(resolved):
            raise StorageError(f"Refusing to delete {resolved}: it contains {item}.")
    return resolved


def check_shader_cache_clear(entry: StorageEntry) -> Path:
    """Return the shader cache folder to delete, or raise ``StorageError``."""
    path = entry.shader_cache
    if path is None or entry.library is None:
        raise StorageError("There is no shader cache to clear.")
    if path.is_symlink():
        raise StorageError(
            f"{path} is a symbolic link to {_resolved(path)}. Proton Launcher "
            "does not delete through links; remove it yourself."
        )
    if not path.is_dir():
        raise StorageError(f"{path} does not exist.")
    root = _resolved(entry.library / "steamapps" / "shadercache")
    resolved = _resolved(path)
    if not path.name.isdigit() or resolved.parent != root:
        raise StorageError(f"{path} is not a shader cache inside {root}.")
    return resolved


def _entry_paths(entry: StorageEntry) -> list[Path]:
    return [
        _resolved(path)
        for path in (entry.prefix, entry.shader_cache)
        if path is not None
    ]


def _inside(value: Path, roots: list[Path]) -> bool:
    return any(value == root or value.is_relative_to(root) for root in roots)


def running_sessions(
    entry: StorageEntry, records: Iterable[SessionRecord]
) -> list[str]:
    """Launcher sessions that use the entry's prefix or belong to its games."""
    roots = _entry_paths(entry)
    found: list[str] = []
    for record in records:
        uses_prefix = bool(record.prefix) and _inside(
            _resolved(Path(record.prefix)), roots
        )
        if uses_prefix or record.game_key in entry.game_keys:
            found.append(
                f"{record.game_name or 'A session'} is running ({record.kind})"
            )
    return found


def processes_using(entry: StorageEntry, proc_root: Path = PROC_ROOT) -> list[str]:
    """Running processes whose environment points into the entry's folders.

    Checks STEAM_COMPAT_DATA_PATH, WINEPREFIX and STEAM_COMPAT_SHADER_PATH,
    and STEAM_COMPAT_APP_ID for Steam library entries, so games started by
    Steam or other launchers are found too.
    """
    roots = _entry_paths(entry)
    app_id = (
        _APP_ID_VARIABLE + str(entry.app_id).encode()
        if entry.library is not None and entry.app_id
        else None
    )
    if not roots and app_id is None:
        return []
    cache: dict[bytes, bool] = {}

    def points_inside(value: bytes) -> bool:
        if value not in cache:
            cache[value] = bool(value) and _inside(
                Path(os.path.realpath(os.fsdecode(value))), roots
            )
        return cache[value]

    def matches(environment: list[bytes]) -> bool:
        if app_id is not None and app_id in environment:
            return True
        return any(
            item.startswith(variable) and points_inside(item[len(variable) :])
            for item in environment
            for variable in _PATH_VARIABLES
        )

    found: list[str] = []
    try:
        processes = list(proc_root.iterdir())
    except OSError:
        return []
    for process in processes:
        if not process.name.isdigit():
            continue
        try:
            environment = (process / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if not matches(environment):
            continue
        try:
            name = (process / "comm").read_text(errors="replace").strip()
        except OSError:
            name = "unknown"
        found.append(f"Process {process.name}: {name}")
    return found


def in_use(
    entry: StorageEntry,
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
) -> list[str]:
    return [*running_sessions(entry, records), *processes_using(entry, proc_root)]


# Cleanup --------------------------------------------------------------------


def _remove_tree(path: Path) -> None:
    # rmtree refuses a symlinked root and unlinks links inside the tree
    # rather than following them.
    shutil.rmtree(path)


def delete_prefix(
    entry: StorageEntry,
    protected: Iterable[Path],
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
) -> Path:
    """Delete the entry's prefix permanently after every safety check."""
    path = check_prefix_deletion(entry, protected)
    users = in_use(entry, records, proc_root)
    if users:
        raise StorageError(
            "The prefix is in use. Stop these first:\n" + "\n".join(users)
        )
    try:
        _remove_tree(path)
    except OSError as error:
        raise StorageError(f"Could not delete {path}: {error}") from error
    entry.prefix = None
    entry.prefix_root = None
    entry.prefix_size = entry.prefix_unique = 0
    entry.proton = ""
    return path


def clear_shader_cache(
    entry: StorageEntry,
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
) -> Path:
    """Delete the entry's Steam shader cache folder; Steam rebuilds it."""
    path = check_shader_cache_clear(entry)
    users = in_use(entry, records, proc_root)
    if users:
        raise StorageError(
            "The game is running. Stop these first:\n" + "\n".join(users)
        )
    try:
        _remove_tree(path)
    except OSError as error:
        raise StorageError(f"Could not clear {path}: {error}") from error
    entry.shader_cache = None
    entry.shader_size = entry.shader_unique = 0
    return path
