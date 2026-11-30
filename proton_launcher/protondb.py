# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import configparser
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .models import GameEntry, GameSource

SUMMARY_URL = "https://www.protondb.com/api/v1/reports/summaries/{app_id}.json"
GAME_URL = "https://www.protondb.com/app/{app_id}"
MAX_APP_ID = 0xFFFFFFFF
# A shortcut's folder with more subfolders than this is not one game's folder.
METADATA_SUBDIRECTORY_LIMIT = 64
# Unreal Engine games keep their real binaries (and crack metadata) in
# <Project>/Binaries/Win64 below the bootstrap executable.
UNREAL_BINARY_DIRECTORIES = (("Binaries", "Win64"), ("Binaries", "Win32"))
CACHE_VERSION = 1
CACHE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
CACHE_RETENTION_SECONDS = 90 * 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class CachedRating:
    rating: str | None
    fetched_at: float


class ProtonDBCache:
    def __init__(self, path: Path | None = None):
        cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.path = path or cache_home / "proton-launcher" / "protondb.json"
        self.entries: dict[int, CachedRating] = {}
        self._load()

    def _load(self) -> None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return
        if not isinstance(value, dict) or value.get("version") != CACHE_VERSION:
            return
        entries = value.get("entries")
        if not isinstance(entries, dict):
            return
        now = time.time()
        for raw_app_id, raw_entry in entries.items():
            if not isinstance(raw_entry, dict):
                continue
            try:
                app_id = int(raw_app_id)
            except TypeError, ValueError:
                continue
            rating = raw_entry.get("rating")
            fetched_at = raw_entry.get("fetched_at")
            if (
                not 0 < app_id <= MAX_APP_ID
                or not (rating is None or isinstance(rating, str))
                or not isinstance(fetched_at, int | float)
                or isinstance(fetched_at, bool)
                or fetched_at <= 0
                or now - fetched_at > CACHE_RETENTION_SECONDS
            ):
                continue
            self.entries[app_id] = CachedRating(rating, float(fetched_at))

    def lookup(
        self, app_id: int, now: float | None = None
    ) -> tuple[bool, str | None, bool]:
        entry = self.entries.get(app_id)
        if not entry:
            return False, None, False
        current_time = time.time() if now is None else now
        fresh = current_time - entry.fetched_at <= CACHE_MAX_AGE_SECONDS
        return True, entry.rating, fresh

    def put(
        self, app_id: int, rating: str | None, fetched_at: float | None = None
    ) -> None:
        self.entries[app_id] = CachedRating(
            rating, time.time() if fetched_at is None else fetched_at
        )
        try:
            self._save()
        except OSError:
            pass

    def __setitem__(self, app_id: int, rating: str | None) -> None:
        self.put(app_id, rating)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        value = {
            "version": CACHE_VERSION,
            "entries": {
                str(app_id): {
                    "rating": entry.rating,
                    "fetched_at": entry.fetched_at,
                }
                for app_id, entry in sorted(self.entries.items())
            },
        }
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}-", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def summary_url(app_id: int) -> str:
    return SUMMARY_URL.format(app_id=app_id)


def game_url(app_id: int) -> str:
    return GAME_URL.format(app_id=app_id)


def parse_rating(data: bytes) -> str | None:
    try:
        payload = json.loads(data)
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    tier = payload.get("tier") if isinstance(payload, dict) else None
    if not isinstance(tier, str) or not tier.strip():
        return None
    return tier.strip().replace("-", " ").title()


def _app_id(value: str) -> int | None:
    value = value.strip().lstrip("\ufeff")
    if not value.isascii() or not value.isdigit():
        return None
    app_id = int(value)
    return app_id if 0 < app_id <= MAX_APP_ID else None


def _linux_path(value: str) -> Path | None:
    value = os.path.expandvars(os.path.expanduser(value.strip().strip("\"'")))
    if re.match(r"^[zZ]:[\\/]", value):
        value = "/" + value[3:].replace("\\", "/")
    elif re.match(r"^[a-zA-Z]:[\\/]", value):
        return None
    return Path(value).resolve(strict=False) if value else None


def _metadata_file(directory: Path, wanted: str) -> Path | None:
    try:
        return next(
            (
                path
                for path in directory.iterdir()
                if path.name.casefold() == wanted.casefold() and path.is_file()
            ),
            None,
        )
    except OSError:
        return None


def _child_directory(directory: Path, name: str) -> Path | None:
    try:
        return next(
            (
                path
                for path in directory.iterdir()
                if path.name.casefold() == name.casefold() and path.is_dir()
            ),
            None,
        )
    except OSError:
        return None


def _nearby_directories(directory: Path) -> list[Path]:
    """Folders next to a shortcut's executable that belong to the same game.

    Only direct subfolders and the Unreal Engine ``<Project>/Binaries/Win64``
    layout are searched. Home folders, the filesystem root and folders with
    many subfolders (a library of several games) are not searched at all.
    """
    try:
        resolved = directory.resolve(strict=False)
        home = Path.home().resolve(strict=False)
    except OSError, RuntimeError:
        return []
    if resolved == Path(resolved.anchor) or home.is_relative_to(resolved):
        return []
    children: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    is_directory = entry.is_dir()
                except OSError:
                    continue
                if not is_directory:
                    continue
                if len(children) >= METADATA_SUBDIRECTORY_LIMIT:
                    return []
                children.append(Path(entry.path))
    except OSError:
        return []
    children.sort(key=lambda path: path.name.casefold())
    result: list[Path] = []
    for child in children:
        result.append(child)
        for parts in UNREAL_BINARY_DIRECTORIES:
            current: Path | None = child
            for part in parts:
                current = _child_directory(current, part) if current else None
            if current:
                result.append(current)
    return result


def _unique_nearby_app_id(directories: list[Path], wanted: str, read_app_id):
    """The app ID found near the executable, if every match agrees on it."""
    found = set()
    for directory in directories:
        metadata = _metadata_file(directory, wanted)
        app_id = read_app_id(metadata) if metadata else None
        if app_id:
            found.add(app_id)
    return found.pop() if len(found) == 1 else None


def _online_fix_app_id(path: Path) -> int | None:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(path.read_text(encoding="utf-8-sig", errors="replace"))
        main = next(
            (section for section in parser.sections() if section.casefold() == "main"),
            "",
        )
        return _app_id(parser.get(main, "RealAppId", fallback="")) if main else None
    except OSError, configparser.Error:
        return None


def _steam_app_id(path: Path) -> int | None:
    try:
        return _app_id(path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        return None


def protondb_app_id(game: GameEntry) -> int | None:
    if game.source == GameSource.STEAM:
        return game.app_id

    # Other launchers' games have no Steam app ID of their own (their app_id
    # is a local number); like shortcuts, only files next to the game name one.
    directories: list[Path] = []
    executable_directory: Path | None = None
    for value, use_parent in (
        (game.shortcut_exe if game.source.is_steam else game.default_executable, True),
        (game.shortcut_start_dir, False),
    ):
        path = _linux_path(value)
        if path:
            directory = path.parent if use_parent else path
            if use_parent:
                executable_directory = directory
            if directory not in directories:
                directories.append(directory)

    for directory in directories:
        online_fix = _metadata_file(directory, "OnlineFix.ini")
        if online_fix:
            app_id = _online_fix_app_id(online_fix)
            if app_id:
                return app_id
    nearby = _nearby_directories(executable_directory) if executable_directory else []
    # Several games in nearby folders make the match ambiguous; skip it then.
    app_id = _unique_nearby_app_id(nearby, "OnlineFix.ini", _online_fix_app_id)
    if app_id:
        return app_id
    for directory in directories:
        steam_appid = _metadata_file(directory, "steam_appid.txt")
        if steam_appid:
            app_id = _steam_app_id(steam_appid)
            if app_id:
                return app_id
    return _unique_nearby_app_id(nearby, "steam_appid.txt", _steam_app_id)
