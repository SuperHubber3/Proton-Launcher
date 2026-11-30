# SPDX-License-Identifier: GPL-3.0-only
"""Windows games from outside Steam: Heroic, Lutris, Bottles and "Add game…".

Other launchers' files are only read, never written. Each game keeps the
launcher's own stable ID (``GameEntry.external_id``), so its key, and with it
its profiles, playtime and favourite flag, survive restarts, reinstalls into
another folder, switching between the native and Flatpak launcher, and
changes to the Steam roots.

Heroic games that Heroic runs with Proton keep Heroic's prefix, which already
has Proton's ``pfx/`` layout. Every other game gets a compatibility-data
directory of its own under ``$XDG_DATA_HOME/proton-launcher/prefixes``:
Lutris and Bottles prefixes are plain Wine prefixes, and Proton must not be
pointed at those.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import uuid
import zlib
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import DiscoveryIssue, GameEntry, GameSource
from .simple_yaml import loads as load_yaml
from .steam import _case_insensitive_path

HEROIC_FLATPAK = "com.heroicgameslauncher.hgl"
LUTRIS_FLATPAK = "net.lutris.Lutris"
BOTTLES_FLATPAK = "com.usebottles.bottles"
DEFAULT_STEAM_ROOT = Path("~/.local/share/Steam")
WINDOWS_DRIVE_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$")
# Lutris runs Windows games with its "wine" runner; every other runner is a
# native Linux game or an emulator.
LUTRIS_WINDOWS_RUNNERS = {"wine"}
CUSTOM_GAME_FIELDS = ("id", "name", "executable", "prefix")

_READ_ERRORS = (OSError, ValueError, TypeError, AttributeError, KeyError)


@dataclass(frozen=True, slots=True)
class LauncherLocations:
    """Where to look for other launchers' data; computed without touching disk."""

    heroic: tuple[Path, ...]
    # (data directory, config directory) pairs.
    lutris: tuple[tuple[Path, Path], ...]
    bottles: tuple[Path, ...]
    managed_prefixes: Path


def _xdg_home(environ: Mapping[str, str], name: str, default: str) -> Path:
    home = Path(environ.get("HOME") or Path.home())
    value = environ.get(name, "")
    return Path(value) if value and Path(value).is_absolute() else home / default


def managed_prefix_root(environ: Mapping[str, str] | None = None) -> Path:
    """The folder that holds compatibility-data directories this app creates."""
    environ = os.environ if environ is None else environ
    data_home = _xdg_home(environ, "XDG_DATA_HOME", ".local/share")
    return data_home / "proton-launcher" / "prefixes"


def launcher_locations(environ: Mapping[str, str] | None = None) -> LauncherLocations:
    """Native and Flatpak data locations of Heroic, Lutris and Bottles."""
    environ = os.environ if environ is None else environ
    home = Path(environ.get("HOME") or Path.home())
    config_home = _xdg_home(environ, "XDG_CONFIG_HOME", ".config")
    data_home = _xdg_home(environ, "XDG_DATA_HOME", ".local/share")
    flatpak = home / ".var" / "app"
    return LauncherLocations(
        heroic=(
            config_home / "heroic",
            flatpak / HEROIC_FLATPAK / "config" / "heroic",
        ),
        lutris=(
            (data_home / "lutris", config_home / "lutris"),
            (
                flatpak / LUTRIS_FLATPAK / "data" / "lutris",
                flatpak / LUTRIS_FLATPAK / "config" / "lutris",
            ),
        ),
        bottles=(
            data_home / "bottles",
            flatpak / BOTTLES_FLATPAK / "data" / "bottles",
        ),
        managed_prefixes=managed_prefix_root(environ),
    )


def external_key(source: GameSource, external_id: str) -> str:
    return f"{source.value}:{external_id}"


def external_app_id(key: str) -> int:
    """A stable local number for a game Steam does not know.

    Like Steam's own shortcut IDs it has the high bit set, so it can never be
    mistaken for a real Steam app ID.
    """
    return zlib.crc32(key.encode("utf-8")) | 0x80000000


def managed_prefix(root: Path, key: str) -> Path:
    """The app-managed compatibility-data directory for ``key``."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    source, _, rest = key.partition(":")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", f"{source}-{rest}").strip("-").lower()
    return root / f"{slug[:48].rstrip('-')}-{digest}"


@dataclass(frozen=True, slots=True)
class _Context:
    steam_root: Path
    managed_prefixes: Path

    def entry(
        self,
        source: GameSource,
        external_id: str,
        name: str,
        executable: Path,
        *,
        install_dir: Path | None = None,
        arguments: str = "",
        working_directory: str = "",
        prefix: Path | None = None,
    ) -> GameEntry:
        key = external_key(source, external_id)
        return GameEntry(
            source,
            external_app_id(key),
            name.strip() or executable.stem,
            self.steam_root,
            # Nothing Steam-specific lives here; the Steam root keeps the
            # prefix-deletion guard and runtime variables meaningful.
            self.steam_root,
            install_dir,
            default_executable=str(executable),
            shortcut_start_dir=working_directory,
            external_id=external_id,
            prefix_dir=prefix or managed_prefix(self.managed_prefixes, key),
            default_arguments=arguments.strip(),
        )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid JSON: {error}") from error


def _optional_json(
    path: Path, issues: list[DiscoveryIssue], what: str, default: Any = None
) -> Any:
    """Read a JSON file that may be missing; a broken one becomes an issue."""
    if not path.is_file():
        return default
    try:
        return _read_json(path)
    except _READ_ERRORS as error:
        issues.append(DiscoveryIssue(path, f"Could not read {what}: {error}"))
        return default


def _resolve_in(root: Path, value: str) -> Path | None:
    """Resolve a launcher's relative or absolute path, ignoring case like Wine."""
    value = value.strip().strip('"')
    if not value or WINDOWS_DRIVE_PATH.match(value):
        return None
    path = Path(os.path.expanduser(value))
    if path.is_absolute():
        return path if path.exists() else _case_insensitive_path(Path("/"), value)
    return _case_insensitive_path(root, value)


def _is_file(path: Path | None) -> bool:
    return path is not None and path.is_file()


def _join_arguments(*values: str) -> str:
    return " ".join(value.strip() for value in values if value and value.strip())


# Heroic ----------------------------------------------------------------------


def _heroic_home_path(value: str) -> str:
    # Heroic expands only a leading "~" (GameConfig.getSettings).
    return os.path.expanduser(value) if value.startswith("~") else value


class _HeroicSettings:
    """Per-game settings over Heroic's global defaults (GamesConfig/<app>.json)."""

    def __init__(self, root: Path, issues: list[DiscoveryIssue]):
        self.root = root
        self.issues = issues
        config = _optional_json(root / "config.json", issues, "Heroic settings", {})
        defaults = config.get("defaultSettings") if isinstance(config, dict) else None
        self.defaults = defaults if isinstance(defaults, dict) else {}

    def get(self, app_name: str) -> dict[str, Any] | None:
        """The game's merged settings, or None if Heroic never saved any."""
        path = self.root / "GamesConfig" / f"{app_name}.json"
        document = _optional_json(path, self.issues, "Heroic game settings")
        if not isinstance(document, dict):
            return None
        settings = document.get(app_name)
        if not isinstance(settings, dict):
            return None
        return {**self.defaults, **settings}

    @staticmethod
    def proton_prefix(settings: dict[str, Any] | None) -> Path | None:
        """Heroic's compatibility-data directory when it runs the game with Proton.

        Heroic passes ``winePrefix`` to Proton as ``STEAM_COMPAT_DATA_PATH``,
        so it already holds ``pfx/``. Prefixes Heroic runs with plain Wine are
        not usable by Proton.
        """
        if not settings:
            return None
        version = settings.get("wineVersion")
        prefix = _text(settings.get("winePrefix"))
        if not isinstance(version, dict) or _text(version.get("type")) != "proton":
            return None
        return Path(_heroic_home_path(prefix)) if prefix else None

    @staticmethod
    def target_executable(settings: dict[str, Any] | None) -> Path | None:
        target = _text((settings or {}).get("targetExe"))
        return Path(_heroic_home_path(target)) if target else None


def _heroic_entry(
    context: _Context,
    settings: _HeroicSettings,
    source: GameSource,
    app_name: str,
    title: str,
    install: Path,
    executable: Path | None,
    arguments: str = "",
    working_directory: str = "",
) -> GameEntry | None:
    game_settings = settings.get(app_name)
    target = settings.target_executable(game_settings)
    if target is not None and _is_file(target):
        executable, working_directory = target, ""
    if executable is None or not _is_file(executable):
        return None
    launcher_arguments = _text((game_settings or {}).get("launcherArgs"))
    return context.entry(
        source,
        app_name,
        title or install.name,
        executable,
        install_dir=install,
        arguments=_join_arguments(arguments, launcher_arguments),
        working_directory=working_directory,
        prefix=settings.proton_prefix(game_settings),
    )


def _legendary_games(
    root: Path, context: _Context, settings: _HeroicSettings
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    path = root / "legendaryConfig" / "legendary" / "installed.json"
    if not path.is_file():
        return [], []
    try:
        installed = _read_json(path)
        if not isinstance(installed, dict):
            raise ValueError("expected an object of installed games")
    except _READ_ERRORS as error:
        return [], [DiscoveryIssue(path, f"Could not read Epic games: {error}")]
    games: list[GameEntry] = []
    for app_name, item in installed.items():
        if not isinstance(item, dict) or item.get("is_dlc"):
            continue
        # Legendary's other platform is "Mac"; it installs nothing native for Linux.
        if _text(item.get("platform") or "Windows").casefold() != "windows":
            continue
        install_text = _text(item.get("install_path"))
        relative = _text(item.get("executable"))
        if not install_text or not relative:
            continue
        install = Path(install_text)
        game = _heroic_entry(
            context,
            settings,
            GameSource.HEROIC_EPIC,
            _text(item.get("app_name")) or str(app_name),
            _text(item.get("title")),
            install,
            _resolve_in(install, relative),
            _text(item.get("launch_parameters")),
        )
        if game:
            games.append(game)
    return games, []


def _gog_play_task(install: Path, app_name: str) -> dict[str, Any] | None:
    """The primary play task from the game's goggame-<id>.info file."""
    info = install / f"goggame-{app_name}.info"
    if not info.is_file():
        return None
    document = _read_json(info)
    tasks = document.get("playTasks") if isinstance(document, dict) else None
    if not isinstance(tasks, list):
        return None
    file_tasks = [
        task
        for task in tasks
        if isinstance(task, dict)
        and _text(task.get("path"))
        and _text(task.get("type") or "FileTask") == "FileTask"
    ]
    primary = next((task for task in file_tasks if task.get("isPrimary")), None)
    task = primary or (file_tasks[0] if file_tasks else None)
    if task is not None:
        task = {**task, "name": _text(document.get("name"))}
    return task


def _gog_games(
    root: Path, context: _Context, settings: _HeroicSettings
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    path = root / "gog_store" / "installed.json"
    if not path.is_file():
        return [], []
    try:
        document = _read_json(path)
        installed = document.get("installed") if isinstance(document, dict) else None
        if not isinstance(installed, list):
            raise ValueError("expected an 'installed' list")
    except _READ_ERRORS as error:
        return [], [DiscoveryIssue(path, f"Could not read GOG games: {error}")]
    issues: list[DiscoveryIssue] = []
    library = _optional_json(
        root / "store_cache" / "gog_library.json", issues, "the GOG library", {}
    )
    titles = {
        _text(item.get("app_name")): _text(item.get("title"))
        for item in (library.get("games", []) if isinstance(library, dict) else [])
        if isinstance(item, dict)
    }
    games: list[GameEntry] = []
    for item in installed:
        if not isinstance(item, dict) or item.get("is_dlc"):
            continue
        app_name = _text(item.get("appName"))
        install_text = _text(item.get("install_path"))
        # GOG also ships "linux" and "osx" builds; only Windows ones need Proton.
        platform = _text(item.get("platform") or "windows").casefold()
        if not app_name or not install_text or platform != "windows":
            continue
        install = Path(install_text)
        executable: Path | None = None
        arguments = working = ""
        title = titles.get(app_name, "")
        try:
            task = _gog_play_task(install, app_name)
        except _READ_ERRORS as error:
            issues.append(
                DiscoveryIssue(
                    install / f"goggame-{app_name}.info",
                    f"Could not read GOG game metadata: {error}",
                )
            )
            task = None
        if task is not None:
            title = task["name"] or title
            relative = _text(task.get("path"))
            working_relative = _text(task.get("workingDir"))
            executable = _resolve_in(install, relative)
            if not _is_file(executable) and working_relative:
                executable = _resolve_in(install / working_relative, relative)
            arguments = _text(task.get("arguments"))
            if working_relative:
                directory = _resolve_in(install, working_relative)
                working = str(directory) if directory and directory.is_dir() else ""
        elif _text(item.get("executable")):
            executable = _resolve_in(install, _text(item.get("executable")))
        game = _heroic_entry(
            context,
            settings,
            GameSource.HEROIC_GOG,
            app_name,
            title,
            install,
            executable,
            arguments,
            working,
        )
        if game:
            games.append(game)
    return games, issues


def _nile_games(
    root: Path, context: _Context, settings: _HeroicSettings
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    nile = root / "nile_config" / "nile"
    path = nile / "installed.json"
    if not path.is_file():
        return [], []
    try:
        installed = _read_json(path)
        if not isinstance(installed, list):
            raise ValueError("expected a list of installed games")
    except _READ_ERRORS as error:
        return [], [DiscoveryIssue(path, f"Could not read Amazon games: {error}")]
    issues: list[DiscoveryIssue] = []
    library = _optional_json(nile / "library.json", issues, "the Amazon library", [])
    titles: dict[str, str] = {}
    for item in library if isinstance(library, list) else []:
        product = item.get("product") if isinstance(item, dict) else None
        if isinstance(product, dict):
            titles[_text(product.get("id"))] = _text(product.get("title"))
    games: list[GameEntry] = []
    for item in installed:
        if not isinstance(item, dict):
            continue
        app_name, install_text = _text(item.get("id")), _text(item.get("path"))
        if not app_name or not install_text:
            continue
        install = Path(install_text)
        fuel_path = install / "fuel.json"
        if not fuel_path.is_file():
            continue
        try:
            fuel = _read_json(fuel_path)
            main = fuel.get("Main") if isinstance(fuel, dict) else None
            if not isinstance(main, dict):
                raise ValueError("no Main launch entry")
            command = _text(main.get("Command"))
            raw_arguments = main.get("Args") or []
            if not isinstance(raw_arguments, list):
                raise ValueError("Main.Args must be a list")
        except _READ_ERRORS as error:
            issues.append(
                DiscoveryIssue(fuel_path, f"Could not read Amazon game data: {error}")
            )
            continue
        subdirectory = _text(main.get("WorkingSubdirOverride"))
        working = _resolve_in(install, subdirectory) if subdirectory else None
        game = _heroic_entry(
            context,
            settings,
            GameSource.HEROIC_AMAZON,
            app_name,
            titles.get(app_name, ""),
            install,
            _resolve_in(install, command) if command else None,
            shlex.join(str(argument) for argument in raw_arguments),
            str(working) if working and working.is_dir() else "",
        )
        if game:
            games.append(game)
    return games, issues


def parse_heroic(
    root: Path, steam_root: Path, managed_prefixes: Path
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    """Installed Windows games from one Heroic configuration folder."""
    if not root.is_dir():
        return [], []
    context = _Context(steam_root, managed_prefixes)
    issues: list[DiscoveryIssue] = []
    settings = _HeroicSettings(root, issues)
    games: list[GameEntry] = []
    for reader in (_legendary_games, _gog_games, _nile_games):
        found, problems = reader(root, context, settings)
        games.extend(found)
        issues.extend(problems)
    return games, issues


# Lutris ----------------------------------------------------------------------


def _lutris_rows(database: Path) -> list[sqlite3.Row]:
    # Read-only: Lutris may be running and owns this database.
    uri = f"{database.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            "SELECT name, slug, runner, directory, configpath FROM games "
            "WHERE installed = 1"
        ).fetchall()


def parse_lutris(
    data_dir: Path, config_dir: Path, steam_root: Path, managed_prefixes: Path
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    """Installed Wine-runner games from one Lutris installation."""
    database = data_dir / "pga.db"
    if not database.is_file():
        return [], []
    try:
        rows = _lutris_rows(database)
    except (sqlite3.Error, OSError, ValueError) as error:
        return [], [DiscoveryIssue(database, f"Could not read Lutris games: {error}")]
    context = _Context(steam_root, managed_prefixes)
    # Lutris keeps game configs in ~/.config/lutris/games, or in its data
    # folder once ~/.config/lutris no longer exists.
    config_dirs = [config_dir / "games", data_dir / "games"]
    games: list[GameEntry] = []
    issues: list[DiscoveryIssue] = []
    for row in rows:
        if _text(row["runner"]) not in LUTRIS_WINDOWS_RUNNERS:
            continue
        config_name = _text(row["configpath"]) or _text(row["slug"])
        if not config_name or "/" in config_name:
            continue
        path = next(
            (
                directory / f"{config_name}.yml"
                for directory in config_dirs
                if (directory / f"{config_name}.yml").is_file()
            ),
            None,
        )
        if path is None:
            continue
        try:
            document = load_yaml(path.read_text(encoding="utf-8"))
            game_config = document.get("game") if isinstance(document, dict) else None
            if not isinstance(game_config, dict):
                raise ValueError("no game section")
        except _READ_ERRORS as error:
            issues.append(
                DiscoveryIssue(path, f"Could not read Lutris game config: {error}")
            )
            continue
        exe = _text(game_config.get("exe"))
        if not exe:
            continue
        directory = _text(row["directory"])
        expanded = os.path.expanduser(exe)
        if os.path.isabs(expanded):
            executable = _resolve_in(Path("/"), expanded)
        elif directory:
            executable = _resolve_in(Path(os.path.expanduser(directory)), exe)
        else:
            continue
        if executable is None or not _is_file(executable):
            continue
        arguments = game_config.get("args")
        working = _text(game_config.get("working_dir"))
        games.append(
            context.entry(
                GameSource.LUTRIS,
                config_name,
                _text(row["name"]) or config_name,
                executable,
                install_dir=Path(os.path.expanduser(directory)) if directory else None,
                arguments=_text(arguments) if isinstance(arguments, str) else "",
                working_directory=os.path.expanduser(working) if working else "",
            )
        )
    return games, issues


# Bottles ---------------------------------------------------------------------


def _bottles_directories(data_dir: Path, issues: list[DiscoveryIssue]) -> list[Path]:
    directories = [data_dir / "bottles"]
    settings = data_dir / "data.yml"
    if settings.is_file():
        try:
            document = load_yaml(settings.read_text(encoding="utf-8"))
            custom = _text(document.get("custom_bottles_path"))
            if custom:
                directories.append(Path(os.path.expanduser(custom)))
        except _READ_ERRORS as error:
            issues.append(
                DiscoveryIssue(settings, f"Could not read Bottles settings: {error}")
            )
    return directories


def _bottle_program_path(bottle: Path, value: str) -> Path | None:
    match = WINDOWS_DRIVE_PATH.match(value)
    if match:
        if match.group(1).casefold() != "c":
            return None
        return _case_insensitive_path(bottle / "drive_c", match.group(2))
    return _resolve_in(bottle, value)


def parse_bottles(
    data_dir: Path, steam_root: Path, managed_prefixes: Path
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    """Programs added to each bottle of one Bottles installation."""
    if not data_dir.is_dir():
        return [], []
    context = _Context(steam_root, managed_prefixes)
    issues: list[DiscoveryIssue] = []
    games: list[GameEntry] = []
    for directory in _bottles_directories(data_dir, issues):
        try:
            bottles = sorted(
                path for path in directory.iterdir() if (path / "bottle.yml").is_file()
            )
        except OSError:
            continue
        for bottle in bottles:
            path = bottle / "bottle.yml"
            try:
                document = load_yaml(path.read_text(encoding="utf-8"))
                if not isinstance(document, dict):
                    raise ValueError("expected a mapping")
                programs = document.get("External_Programs") or {}
                if not isinstance(programs, dict):
                    raise ValueError("External_Programs must be a mapping")
            except _READ_ERRORS as error:
                issues.append(DiscoveryIssue(path, f"Could not read bottle: {error}"))
                continue
            for program_id, program in programs.items():
                if not isinstance(program, dict) or program.get("removed"):
                    continue
                executable = _bottle_program_path(bottle, _text(program.get("path")))
                if executable is None or not _is_file(executable):
                    continue
                identifier = _text(program.get("id")) or str(program_id)
                folder = _text(program.get("folder"))
                games.append(
                    context.entry(
                        GameSource.BOTTLES,
                        f"{bottle.name}:{identifier}",
                        _text(program.get("name")) or executable.stem,
                        executable,
                        arguments=_text(program.get("arguments")),
                        working_directory=(
                            folder if folder and Path(folder).is_dir() else ""
                        ),
                    )
                )
    return games, issues


# Custom games ----------------------------------------------------------------


def new_custom_game(name: str, executable: str, prefix: str = "") -> dict[str, str]:
    """A settings record for a game added with "Add game…"."""
    return {
        "id": uuid.uuid4().hex,
        "name": name.strip(),
        "executable": executable.strip(),
        "prefix": prefix.strip(),
    }


def custom_games(
    records: Iterable[Any], steam_root: Path, managed_prefixes: Path
) -> list[GameEntry]:
    """Entries for "Add game…" records; they stay listed if the file is missing."""
    context = _Context(steam_root, managed_prefixes)
    games: list[GameEntry] = []
    for record in records:
        if not isinstance(record, dict) or not _text(record.get("id")):
            continue
        executable = Path(os.path.expanduser(_text(record.get("executable"))))
        prefix = _text(record.get("prefix"))
        games.append(
            context.entry(
                GameSource.CUSTOM,
                _text(record.get("id")),
                _text(record.get("name")) or executable.stem,
                executable,
                prefix=Path(os.path.expanduser(prefix)) if prefix else None,
            )
        )
    return games


def plain_wine_prefix(path: Path) -> bool:
    """Whether ``path`` is a Wine prefix itself rather than Proton compatdata."""
    return (path / "system.reg").is_file() or (path / "drive_c").is_dir()


def check_custom_game(
    name: str, executable: str, prefix: str = ""
) -> tuple[str, str, str]:
    """Validate "Add game…" input; returns the cleaned name, executable, prefix."""
    name = name.strip()
    if not name:
        raise ValueError("Enter a name for the game")
    if not executable.strip():
        raise ValueError("Choose the game's Windows executable")
    exe = Path(os.path.expanduser(executable.strip())).absolute()
    if not exe.is_file():
        raise ValueError(f"The executable does not exist: {exe}")
    if exe.suffix.casefold() != ".exe":
        raise ValueError("Choose a Windows .exe file")
    if not prefix.strip():
        return name, str(exe), ""
    folder = Path(os.path.expanduser(prefix.strip())).absolute()
    if folder.exists() and not folder.is_dir():
        raise ValueError(f"The prefix is not a folder: {folder}")
    if plain_wine_prefix(folder):
        raise ValueError(
            "That folder is a plain Wine prefix, which Proton cannot use. Choose "
            "an empty folder or a Proton compatibility-data folder (one that "
            "contains pfx), or leave the prefix empty."
        )
    return name, str(exe), str(folder)


# Discovery -------------------------------------------------------------------


def discover_launcher_games(
    locations: LauncherLocations, steam_root: Path
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    """Read Heroic, Lutris and Bottles; safe to call off the GUI thread.

    The native installation is read before the Flatpak one; a game both list
    keeps the first entry.
    """
    readers: list[Callable[[], tuple[list[GameEntry], list[DiscoveryIssue]]]] = []
    prefixes = locations.managed_prefixes
    for root in locations.heroic:
        readers.append(lambda root=root: parse_heroic(root, steam_root, prefixes))
    for data, config in locations.lutris:
        readers.append(
            lambda data=data, config=config: parse_lutris(
                data, config, steam_root, prefixes
            )
        )
    for root in locations.bottles:
        readers.append(lambda root=root: parse_bottles(root, steam_root, prefixes))
    games: list[GameEntry] = []
    issues: list[DiscoveryIssue] = []
    seen: set[str] = set()
    for reader in readers:
        try:
            found, problems = reader()
        except _READ_ERRORS as error:
            found, problems = [], [DiscoveryIssue(Path(), f"Import failed: {error}")]
        issues.extend(problems)
        for game in found:
            if game.key not in seen:
                seen.add(game.key)
                games.append(game)
    games.sort(key=lambda game: (game.name.casefold(), game.key))
    return games, issues


def default_steam_root(steam_roots: list[Path]) -> Path:
    """The Steam client Proton is told about (``STEAM_COMPAT_CLIENT_INSTALL_PATH``)."""
    return steam_roots[0] if steam_roots else DEFAULT_STEAM_ROOT.expanduser()


def discover_external_games(
    settings: Mapping[str, Any],
    steam_roots: list[Path],
    environ: Mapping[str, str] | None = None,
) -> tuple[list[GameEntry], list[DiscoveryIssue]]:
    """Custom and imported games in one call, for the command line."""
    locations = launcher_locations(environ)
    steam_root = default_steam_root(steam_roots)
    games = custom_games(
        settings.get("custom_games", []), steam_root, locations.managed_prefixes
    )
    imported, issues = discover_launcher_games(locations, steam_root)
    return [*games, *imported], issues
