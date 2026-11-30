# SPDX-License-Identifier: GPL-3.0-only
"""The library's order and filters, shared by the main window and couch mode.

Everything here is pure: it takes games, their stored metadata and the set of
running game keys, so the game list, the sidebar and couch mode's tabs cannot
drift apart. Per-game tags and notes are normalised here too; the config
validator and the Tags & notes dialog use the same rules.
"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

from .models import GameEntry, GameSource

# "Recently played" means within this many days.
RECENT_DAYS = 14
MAX_TAGS = 20
MAX_TAG_LENGTH = 32
MAX_NOTES_LENGTH = 10_000

PCGAMINGWIKI_APPID_URL = "https://www.pcgamingwiki.com/api/appid.php?appid={app_id}"
PCGAMINGWIKI_SEARCH_URL = "https://www.pcgamingwiki.com/wiki/Special:Search?search="

# Filter IDs stored in settings["library_filter"], with their menu labels.
SOURCE_FILTERS: dict[str, tuple[str, frozenset[GameSource]]] = {
    "steam": ("Steam", frozenset({GameSource.STEAM})),
    "shortcut": ("Non-Steam shortcut", frozenset({GameSource.SHORTCUT})),
    "heroic": (
        "Heroic",
        frozenset(
            {GameSource.HEROIC_EPIC, GameSource.HEROIC_GOG, GameSource.HEROIC_AMAZON}
        ),
    ),
    "lutris": ("Lutris", frozenset({GameSource.LUTRIS})),
    "bottles": ("Bottles", frozenset({GameSource.BOTTLES})),
    "custom": ("Custom", frozenset({GameSource.CUSTOM})),
}
STATUS_FILTERS: dict[str, str] = {
    "running": "Running",
    "favorites": "Favourites",
    "recent": "Recently played",
    "never-played": "Never played",
    "has-notes": "Has notes",
}


def source_filter_id(source: GameSource) -> str:
    return next(
        (key for key, (_label, sources) in SOURCE_FILTERS.items() if source in sources),
        "custom",
    )


# Tags and notes.


def _clean_text(text: str, keep: str = "") -> str:
    return "".join(
        character
        for character in text
        if character in keep or unicodedata.category(character)[0] != "C"
    )


def tag_key(tag: str) -> str:
    """Tags compare without case; casefold does not depend on the locale."""
    return tag.casefold()


def normalize_tag(value: Any) -> str:
    """One tag: printable, single-spaced, no commas, at most MAX_TAG_LENGTH."""
    if not isinstance(value, str):
        return ""
    text = _clean_text(value).replace(",", " ")
    return " ".join(text.split())[:MAX_TAG_LENGTH].strip()


def normalize_tags(value: Any) -> list[str]:
    """Clean tags, drop empty ones and case-insensitive duplicates, cap count."""
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list | tuple):
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for item in value:
        tag = normalize_tag(item)
        if tag and tag_key(tag) not in seen:
            seen.add(tag_key(tag))
            tags.append(tag)
            if len(tags) == MAX_TAGS:
                break
    return tags


def normalize_notes(value: Any) -> str:
    """Plain text with Unix line endings, at most MAX_NOTES_LENGTH characters."""
    if not isinstance(value, str):
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = _clean_text(text, keep="\n\t")
    return text.strip()[:MAX_NOTES_LENGTH].rstrip()


def game_tags(meta: Mapping[str, Any]) -> list[str]:
    return normalize_tags(meta.get("tags", []))


def has_notes(meta: Mapping[str, Any]) -> bool:
    notes = meta.get("notes")
    return isinstance(notes, str) and bool(notes.strip())


def all_tags(metadata: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Every tag in use, first spelling wins, sorted without case."""
    found: dict[str, str] = {}
    for meta in metadata.values():
        if isinstance(meta, Mapping):
            for tag in game_tags(meta):
                found.setdefault(tag_key(tag), tag)
    return sorted(found.values(), key=lambda tag: (tag_key(tag), tag))


# Filters.


@dataclass(frozen=True, slots=True)
class LibraryFilter:
    """Games must match one checked item in each group that has any checked."""

    sources: frozenset[str] = frozenset()
    statuses: frozenset[str] = frozenset()
    tags: frozenset[str] = frozenset()

    @property
    def active(self) -> bool:
        return bool(self.sources or self.statuses or self.tags)

    @property
    def count(self) -> int:
        return len(self.sources) + len(self.statuses) + len(self.tags)

    def to_setting(self) -> dict[str, list[str]]:
        return {
            "sources": [key for key in SOURCE_FILTERS if key in self.sources],
            "statuses": [key for key in STATUS_FILTERS if key in self.statuses],
            "tags": sorted(self.tags),
        }

    @classmethod
    def from_setting(cls, value: Any) -> LibraryFilter:
        if not isinstance(value, Mapping):
            return cls()

        def items(name: str) -> list:
            raw = value.get(name)
            return raw if isinstance(raw, list) else []

        return cls(
            frozenset(item for item in items("sources") if item in SOURCE_FILTERS),
            frozenset(item for item in items("statuses") if item in STATUS_FILTERS),
            frozenset(tag_key(tag) for tag in normalize_tags(items("tags"))),
        )

    def toggled(self, group: str, item: str) -> LibraryFilter:
        """A copy with ``item`` added to or removed from ``group``."""
        if group == "tags":
            item = tag_key(item)
        current: frozenset[str] = getattr(self, group)
        changed = current - {item} if item in current else current | {item}
        return LibraryFilter(
            **{
                name: changed if name == group else getattr(self, name)
                for name in ("sources", "statuses", "tags")
            }
        )


def default_filter_setting() -> dict[str, list[str]]:
    return LibraryFilter().to_setting()


def valid_filter_setting(value: Any) -> bool:
    """Whether a stored filter is already in its normalised form."""
    return (
        isinstance(value, dict)
        and set(value) == {"sources", "statuses", "tags"}
        and LibraryFilter.from_setting(value).to_setting() == value
    )


def is_recent(meta: Mapping[str, Any], now: float) -> bool:
    last_played = _number(meta.get("last_played"))
    return last_played > 0 and now - last_played <= RECENT_DAYS * 86400


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def status_matches(
    status: str,
    game: GameEntry,
    meta: Mapping[str, Any],
    running: Collection[str],
    now: float,
) -> bool:
    if status == "running":
        return game.key in running
    if status == "favorites":
        return bool(meta.get("favorite"))
    if status == "recent":
        return is_recent(meta, now)
    if status == "never-played":
        return not _number(meta.get("last_played"))
    if status == "has-notes":
        return has_notes(meta)
    return False


def matches_filter(
    game: GameEntry,
    meta: Mapping[str, Any],
    library_filter: LibraryFilter,
    running: Collection[str] = (),
    now: float | None = None,
) -> bool:
    if library_filter.sources and (
        source_filter_id(game.source) not in library_filter.sources
    ):
        return False
    if library_filter.statuses:
        current = time.time() if now is None else now
        if not any(
            status_matches(status, game, meta, running, current)
            for status in library_filter.statuses
        ):
            return False
    if library_filter.tags and not any(
        tag_key(tag) in library_filter.tags for tag in game_tags(meta)
    ):
        return False
    return True


def matches_search(game: GameEntry, meta: Mapping[str, Any], text: str) -> bool:
    """Every word of ``text`` appears in the game's name or one of its tags."""
    words = text.casefold().split()
    if not words:
        return True
    haystack = " ".join([game.name, *game_tags(meta)]).casefold()
    return all(word in haystack for word in words)


# Order.


def library_sort_key(game: GameEntry, meta: Mapping[str, Any], sort: str) -> tuple:
    """Favourites first, then the chosen sort, then the name."""
    name = game.name.casefold()
    not_favourite = not meta.get("favorite")
    if sort == "recent":
        return (not_favourite, -_number(meta.get("last_played")), name)
    if sort == "playtime":
        return (not_favourite, -_number(meta.get("playtime_seconds")), name)
    return (not_favourite, name)


def library_order(
    games: Iterable[GameEntry],
    metadata: Mapping[str, Mapping[str, Any]],
    sort: str = "name",
    show_hidden: bool = False,
    *,
    library_filter: LibraryFilter | None = None,
    running: Collection[str] = (),
    keep: str | None = None,
    now: float | None = None,
) -> list[GameEntry]:
    """The visible games in library order.

    ``keep`` is a game key listed even when it is hidden or filtered out, so
    the selected game does not vanish from under the user.
    """
    current = time.time() if now is None else now
    wanted = library_filter or LibraryFilter()
    visible = []
    for game in games:
        meta = metadata.get(game.key, {})
        if game.key == keep or (
            (show_hidden or not meta.get("hidden"))
            and matches_filter(game, meta, wanted, running, current)
        ):
            visible.append(game)
    return sorted(
        visible,
        key=lambda game: library_sort_key(game, metadata.get(game.key, {}), sort),
    )


def is_listed(
    game: GameEntry,
    meta: Mapping[str, Any],
    show_hidden: bool,
    library_filter: LibraryFilter,
    running: Collection[str] = (),
    now: float | None = None,
) -> bool:
    """Whether ``game`` would be listed without being kept as the selection."""
    if meta.get("hidden") and not show_hidden:
        return False
    return matches_filter(game, meta, library_filter, running, now)


# Couch mode's tabs.


@dataclass(frozen=True, slots=True)
class LibraryTab:
    id: str
    label: str
    library_filter: LibraryFilter = field(default_factory=LibraryFilter)
    # A sort that replaces the library sort, such as "recent" for Recent.
    sort: str = ""


def library_tabs(
    games: Iterable[GameEntry],
    metadata: Mapping[str, Mapping[str, Any]],
    show_hidden: bool = False,
) -> list[LibraryTab]:
    """All, Favourites, Recent, one tab per tag, and one per source present.

    Source tabs only appear when the library has games from several sources;
    with one source the tab would repeat All.
    """
    listed = [
        game
        for game in games
        if show_hidden or not metadata.get(game.key, {}).get("hidden")
    ]
    tabs = [
        LibraryTab("all", "All"),
        LibraryTab(
            "favorites", "Favourites", LibraryFilter(statuses=frozenset({"favorites"}))
        ),
        LibraryTab(
            "recent",
            "Recent",
            LibraryFilter(statuses=frozenset({"recent"})),
            sort="recent",
        ),
    ]
    tags = all_tags({game.key: metadata.get(game.key, {}) for game in listed})
    tabs.extend(
        LibraryTab(
            f"tag:{tag_key(tag)}", tag, LibraryFilter(tags=frozenset({tag_key(tag)}))
        )
        for tag in tags
    )
    present = {source_filter_id(game.source) for game in listed}
    if len(present) > 1:
        tabs.extend(
            LibraryTab(f"source:{key}", label, LibraryFilter(sources=frozenset({key})))
            for key, (label, _sources) in SOURCE_FILTERS.items()
            if key in present
        )
    return tabs


def step_tab(index: int, count: int, step: int) -> int:
    """The tab ``step`` places from ``index``, wrapping at both ends."""
    if count <= 0:
        return -1
    return (max(0, min(index, count - 1)) + step) % count


# Badges.

PROTONDB_TIERS = ("native", "platinum", "gold", "silver", "bronze", "borked", "pending")


def protondb_tier_label(rating: str | None) -> str:
    if not rating:
        return ""
    return rating.strip().capitalize()


def playtime_badge(meta: Mapping[str, Any]) -> str:
    """A short playtime such as "12 h" or "35 min"; empty if never played."""
    seconds = _number(meta.get("playtime_seconds"))
    if seconds <= 0:
        return ""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{max(1, minutes)} min"
    hours = seconds / 3600
    return f"{hours:.1f} h".replace(".0 h", " h") if hours < 10 else f"{int(hours)} h"


# PCGamingWiki.


def pcgamingwiki_url(game: GameEntry, steam_app_id: int | None = None) -> str:
    """The game's PCGamingWiki article by Steam app ID, or a search by name.

    PCGamingWiki's appid.php redirects to the article for a Steam app ID; the
    search page jumps straight to an article whose title matches exactly.
    """
    app_id = steam_app_id
    if app_id is None and game.source == GameSource.STEAM:
        app_id = game.app_id
    if app_id and app_id > 0:
        return PCGAMINGWIKI_APPID_URL.format(app_id=int(app_id))
    return PCGAMINGWIKI_SEARCH_URL + quote_plus(game.name.strip())


def cached_protondb_tier(
    game: GameEntry, cache: Any, known_app_ids: Mapping[str, int | None]
) -> str:
    """The ProtonDB tier already cached for ``game``; never fetches or scans.

    Steam games use their app ID; other games only the app ID the main window
    already found for them (``known_app_ids``), since finding one reads files.
    """
    app_id = (
        game.app_id if game.source == GameSource.STEAM else known_app_ids.get(game.key)
    )
    if not app_id:
        return ""
    try:
        cached, rating, _fresh = cache.lookup(app_id)
    except Exception:  # noqa: BLE001 - a broken cache only loses the badge
        return ""
    return str(rating or "") if cached else ""
