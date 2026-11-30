# SPDX-License-Identifier: GPL-3.0-only
"""Artwork Heroic and Lutris have already downloaded; read-only, never fetched.

Heroic (``src/backend/images_cache.ts``) stores every image it showed in
``<config>/heroic/images-cache/<sha256 of the exact URL>`` with no extension.
The URLs come from its library caches in ``store_cache/``. Its library cards
ask for Epic portraits and logos with a ``?h=400&resize=1&w=300`` suffix, and
that suffix is part of the hashed URL, so both spellings are tried.

Lutris keeps banners and cover art under ``<data>/lutris/{banners,coverart}``
as ``<slug>.jpg`` or ``.png`` and icons as
``<data>/icons/hicolor/128x128/apps/lutris_<slug>.png``. Games are imported by
their config name, so the slug is looked up in ``pga.db``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from .custom_artwork import image_type
from .external_games import LauncherLocations, launcher_locations
from .models import GameEntry, GameSource

HEROIC_LIBRARIES = {
    GameSource.HEROIC_EPIC: ("legendary_library.json", "library"),
    GameSource.HEROIC_GOG: ("gog_library.json", "games"),
    GameSource.HEROIC_AMAZON: ("nile_library.json", "library"),
}
# GameCard/constants.ts getImageFormatting and the card logo.
HEROIC_CARD_SUFFIX = "?h=400&resize=1&w=300"
# Heroic's field names for each kind; ``art_square`` is the portrait image and
# ``art_cover`` the wide one, despite the names.
HEROIC_FIELDS = {
    "header": ("art_cover",),
    "capsule": ("art_square",),
    "hero": ("art_background", "art_cover"),
    "logo": ("art_logo",),
    "icon": ("art_icon",),
}
LUTRIS_MEDIA = {
    "header": ("banners", ("{slug}.jpg", "{slug}.png")),
    "capsule": ("coverart", ("{slug}.jpg", "{slug}.png")),
}

_lock = threading.Lock()
# path -> (mtime_ns, size, parsed value)
_file_cache: dict[Path, tuple[int, int, Any]] = {}


def _cached(path: Path, load: Callable[[Path], Any]) -> Any:
    """Parse ``path`` once per modification; None when it cannot be read."""
    try:
        stat = path.stat()
    except OSError:
        return None
    stamp = (stat.st_mtime_ns, stat.st_size)
    with _lock:
        cached = _file_cache.get(path)
        if cached is not None and cached[:2] == stamp:
            return cached[2]
    try:
        value = load(path)
    except OSError, ValueError, TypeError, sqlite3.Error:
        value = None
    with _lock:
        _file_cache[path] = (*stamp, value)
    return value


def clear_cache() -> None:
    with _lock:
        _file_cache.clear()


def _is_image(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        with path.open("rb") as handle:
            return image_type(handle.read(16)) is not None
    except OSError:
        return False


# Heroic ----------------------------------------------------------------------


def _heroic_library(path: Path, list_key: str) -> dict[str, dict[str, Any]]:
    def load(file: Path) -> dict[str, dict[str, Any]]:
        document = json.loads(file.read_text(encoding="utf-8"))
        items = document.get(list_key) if isinstance(document, dict) else None
        if not isinstance(items, list):
            return {}
        return {
            str(item["app_name"]): item
            for item in items
            if isinstance(item, dict) and item.get("app_name")
        }

    return _cached(path, load) or {}


def heroic_image_path(root: Path, url: str) -> Path:
    return root / "images-cache" / hashlib.sha256(url.encode("utf-8")).hexdigest()


def _heroic_urls(item: dict[str, Any], kind: str) -> list[str]:
    overrides = item.get("overrides")
    overrides = overrides if isinstance(overrides, dict) else {}
    urls: list[str] = []
    for field in HEROIC_FIELDS.get(kind, ()):
        for source in (overrides, item):
            value = source.get(field)
            if isinstance(value, str) and value.strip():
                urls.append(value.strip())
    result: list[str] = []
    for url in urls:
        for variant in (url, url + HEROIC_CARD_SUFFIX):
            if variant not in result:
                result.append(variant)
    return result


def heroic_artwork(
    game: GameEntry, kind: str, locations: LauncherLocations | None = None
) -> Path | None:
    library = HEROIC_LIBRARIES.get(game.source)
    if library is None or not game.external_id:
        return None
    locations = locations or launcher_locations()
    file_name, list_key = library
    for root in locations.heroic:
        item = _heroic_library(root / "store_cache" / file_name, list_key).get(
            game.external_id
        )
        if not item:
            continue
        for url in _heroic_urls(item, kind):
            path = heroic_image_path(root, url)
            if _is_image(path):
                return path
    return None


# Lutris ----------------------------------------------------------------------


def _lutris_slugs(database: Path) -> dict[str, str]:
    def load(file: Path) -> dict[str, str]:
        # Read-only: Lutris may be running and owns this database.
        uri = f"{file.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            rows = connection.execute("SELECT slug, configpath FROM games").fetchall()
        slugs: dict[str, str] = {}
        for slug, config_path in rows:
            if not slug:
                continue
            slugs.setdefault(str(config_path or slug), str(slug))
            slugs.setdefault(str(slug), str(slug))
        return slugs

    return _cached(database, load) or {}


def lutris_artwork(
    game: GameEntry, kind: str, locations: LauncherLocations | None = None
) -> Path | None:
    if game.source != GameSource.LUTRIS or not game.external_id:
        return None
    locations = locations or launcher_locations()
    for data_dir, _config_dir in locations.lutris:
        slug = _lutris_slugs(data_dir / "pga.db").get(game.external_id)
        if not slug or "/" in slug:
            continue
        candidates: list[Path] = []
        if kind in LUTRIS_MEDIA:
            folder, patterns = LUTRIS_MEDIA[kind]
            candidates = [
                data_dir / folder / pattern.format(slug=slug) for pattern in patterns
            ]
        elif kind == "icon":
            candidates = [
                data_dir.parent
                / "icons"
                / "hicolor"
                / "128x128"
                / "apps"
                / f"lutris_{slug}.png"
            ]
        for path in candidates:
            if _is_image(path):
                return path
    return None


def launcher_artwork(
    game: GameEntry, kind: str, locations: LauncherLocations | None = None
) -> Path | None:
    """Artwork another launcher cached for an imported game."""
    if game.source in HEROIC_LIBRARIES:
        return heroic_artwork(game, kind, locations)
    if game.source == GameSource.LUTRIS:
        return lutris_artwork(game, kind, locations)
    return None
