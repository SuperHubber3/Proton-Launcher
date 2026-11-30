# SPDX-License-Identifier: GPL-3.0-only
"""Find artwork for a game: the user's own image, then local caches.

Order: a custom image (custom_artwork.py), Steam's custom grid images, Steam's
library cache, and for imported games the images Heroic or Lutris cached
(launcher_artwork.py). Nothing here downloads.
"""

from __future__ import annotations

import re
from pathlib import Path

from .custom_artwork import custom_artwork
from .launcher_artwork import launcher_artwork
from .models import GameEntry, GameSource

ICON_NAME = re.compile(r"^[0-9a-f]{40}\.(?:jpg|png|ico)$")
NAMES = {
    "header": ("header.jpg",),
    "capsule": ("library_600x900.jpg", "library_capsule.jpg"),
    "hero": ("library_hero.jpg",),
    "logo": ("logo.png",),
}
LEGACY_SUFFIXES = {
    "header": ("_header.jpg",),
    "capsule": ("_library_600x900.jpg",),
    "hero": ("_library_hero.jpg",),
    "logo": ("_logo.png",),
    "icon": ("_icon.jpg",),
}
GRID_SUFFIXES = {
    "header": (".png", ".jpg"),
    "capsule": ("p.png", "p.jpg"),
    "hero": ("_hero.png", "_hero.jpg"),
    "logo": ("_logo.png",),
    "icon": ("_icon.png", "_icon.jpg"),
}


def _steam_artwork(steam_root: Path, app_id: int, kind: str) -> Path | None:
    cache = steam_root / "appcache" / "librarycache"
    folder = cache / str(app_id)
    if folder.is_dir():
        if kind == "icon":
            try:
                return next(
                    (
                        item
                        for item in sorted(folder.iterdir())
                        if item.is_file() and ICON_NAME.match(item.name)
                    ),
                    None,
                )
            except OSError:
                return None
        # Newer clients put each image in a content-hash subdirectory.
        for name in NAMES.get(kind, ()):
            direct = folder / name
            if direct.is_file():
                return direct
            try:
                nested = sorted(folder.glob(f"*/{name}"))
            except OSError:
                nested = []
            if nested:
                return nested[0]
    for suffix in LEGACY_SUFFIXES.get(kind, ()):
        legacy = cache / f"{app_id}{suffix}"
        if legacy.is_file():
            return legacy
    return None


def _grid_artwork(steam_root: Path, app_id: int, kind: str) -> Path | None:
    userdata = steam_root / "userdata"
    try:
        users = sorted(userdata.iterdir())
    except OSError:
        return None
    for user in users:
        grid = user / "config" / "grid"
        for suffix in GRID_SUFFIXES.get(kind, ()):
            path = grid / f"{app_id}{suffix}"
            if path.is_file():
                return path
    return None


def game_artwork(game: GameEntry, kind: str) -> Path | None:
    """Return a cached image for ``kind`` (icon, header, capsule, hero, logo)."""
    chosen = custom_artwork(game.key, kind)
    if chosen:
        return chosen
    if not game.source.is_steam:
        # Steam has no artwork for games it does not know.
        return launcher_artwork(game, kind)
    custom = _grid_artwork(game.steam_root, game.app_id, kind)
    if custom:
        return custom
    if game.source == GameSource.STEAM:
        return _steam_artwork(game.steam_root, game.app_id, kind)
    return None
