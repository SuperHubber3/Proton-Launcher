# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import unittest
from pathlib import Path

from proton_launcher import couch_mode
from proton_launcher.library_view import (
    MAX_NOTES_LENGTH,
    MAX_TAG_LENGTH,
    MAX_TAGS,
    RECENT_DAYS,
    LibraryFilter,
    all_tags,
    cached_protondb_tier,
    default_filter_setting,
    library_order,
    library_tabs,
    matches_search,
    normalize_notes,
    normalize_tags,
    pcgamingwiki_url,
    playtime_badge,
    step_tab,
    valid_filter_setting,
)
from proton_launcher.models import GameEntry, GameSource
from proton_launcher.profiles import ConfigValidator, default_config

NOW = 1_800_000_000.0
DAY = 86400


def steam(app_id: int, name: str) -> GameEntry:
    return GameEntry(GameSource.STEAM, app_id, name, Path("/s"), Path("/l"))


def other(source: GameSource, name: str) -> GameEntry:
    return GameEntry(source, 0, name, Path("/s"), Path("/l"), external_id=name)


class LibraryOrderTests(unittest.TestCase):
    def setUp(self):
        self.alpha = steam(1, "Alpha")
        self.beta = GameEntry(GameSource.SHORTCUT, 2, "beta", Path("/s"), Path("/l"))
        self.gamma = other(GameSource.HEROIC_GOG, "Gamma")
        self.delta = other(GameSource.LUTRIS, "Delta")
        self.games = [self.delta, self.gamma, self.beta, self.alpha]
        self.metadata = {
            self.alpha.key: {
                "last_played": NOW - DAY,
                "playtime_seconds": 600,
                "tags": ["Co-op"],
            },
            self.beta.key: {
                "last_played": NOW - (RECENT_DAYS + 1) * DAY,
                "playtime_seconds": 9000,
                "notes": "Needs DXVK 1.10",
            },
            self.gamma.key: {"favorite": True, "tags": ["co-op", "RPG"]},
            self.delta.key: {"hidden": True, "tags": ["RPG"]},
        }

    def names(self, **kwargs) -> list[str]:
        sort = kwargs.pop("sort", "name")
        return [
            game.name
            for game in library_order(
                self.games, self.metadata, sort, now=NOW, **kwargs
            )
        ]

    def filtered(self, **groups) -> list[str]:
        library_filter = LibraryFilter(
            **{key: frozenset(value) for key, value in groups.items()}
        )
        return self.names(library_filter=library_filter, running={self.delta.key})

    def test_sort_modes_keep_favourites_first(self):
        self.assertEqual(self.names(), ["Gamma", "Alpha", "beta"])
        self.assertEqual(self.names(sort="recent"), ["Gamma", "Alpha", "beta"])
        self.assertEqual(self.names(sort="playtime"), ["Gamma", "beta", "Alpha"])

    def test_hidden_games_and_the_kept_selection(self):
        self.assertNotIn("Delta", self.names())
        self.assertIn("Delta", self.names(show_hidden=True))
        self.assertIn("Delta", self.names(keep=self.delta.key))

    def test_source_filters(self):
        self.assertEqual(self.filtered(sources={"steam"}), ["Alpha"])
        self.assertEqual(self.filtered(sources={"shortcut"}), ["beta"])
        self.assertEqual(self.filtered(sources={"heroic"}), ["Gamma"])
        self.assertEqual(self.filtered(sources={"steam", "heroic"}), ["Gamma", "Alpha"])
        # Hidden games stay hidden whatever the filter.
        self.assertEqual(self.filtered(sources={"lutris"}), [])
        self.assertEqual(self.filtered(sources={"custom", "bottles"}), [])

    def test_status_filters(self):
        self.assertEqual(self.filtered(statuses={"favorites"}), ["Gamma"])
        self.assertEqual(self.filtered(statuses={"recent"}), ["Alpha"])
        self.assertEqual(self.filtered(statuses={"never-played"}), ["Gamma"])
        self.assertEqual(self.filtered(statuses={"has-notes"}), ["beta"])
        self.assertEqual(
            self.filtered(statuses={"favorites", "has-notes"}), ["Gamma", "beta"]
        )
        running = self.names(
            library_filter=LibraryFilter(statuses=frozenset({"running"})),
            running={self.alpha.key},
        )
        self.assertEqual(running, ["Alpha"])

    def test_tag_filters_ignore_case_and_combine_with_other_groups(self):
        self.assertEqual(self.filtered(tags={"co-op"}), ["Gamma", "Alpha"])
        self.assertEqual(self.filtered(tags={"rpg"}), ["Gamma"])
        self.assertEqual(self.filtered(tags={"co-op"}, sources={"steam"}), ["Alpha"])
        self.assertEqual(self.filtered(tags={"co-op"}, statuses={"has-notes"}), [])

    def test_kept_selection_outside_the_filter(self):
        library_filter = LibraryFilter(sources=frozenset({"steam"}))
        self.assertEqual(
            [
                game.name
                for game in library_order(
                    self.games,
                    self.metadata,
                    library_filter=library_filter,
                    keep=self.beta.key,
                    now=NOW,
                )
            ],
            ["Alpha", "beta"],
        )

    def test_couch_mode_uses_the_shared_order(self):
        self.assertIs(couch_mode.library_order, library_order)
        self.assertFalse(hasattr(couch_mode, "library_sort_key"))

    def test_search_matches_names_and_tags(self):
        self.assertTrue(matches_search(self.alpha, self.metadata[self.alpha.key], ""))
        self.assertTrue(matches_search(self.alpha, {}, "alp"))
        self.assertTrue(
            matches_search(self.gamma, self.metadata[self.gamma.key], "rpg")
        )
        self.assertTrue(
            matches_search(self.gamma, self.metadata[self.gamma.key], "gam CO-OP")
        )
        self.assertFalse(matches_search(self.alpha, {}, "alpha beta"))
        # casefold, not the locale: a Turkish dotted capital still matches.
        self.assertTrue(matches_search(steam(9, "IDLE"), {}, "idle"))

    def test_tabs_for_couch_mode(self):
        tabs = library_tabs(self.games, self.metadata)
        self.assertEqual(
            [tab.label for tab in tabs],
            [
                "All",
                "Favourites",
                "Recent",
                # The first spelling in library order names the tag.
                "co-op",
                "RPG",
                "Steam",
                "Non-Steam shortcut",
                "Heroic",
            ],
        )
        recent = tabs[2]
        self.assertEqual(recent.sort, "recent")
        rpg = next(tab for tab in tabs if tab.label == "RPG")
        self.assertEqual(
            [
                game.name
                for game in library_order(
                    self.games, self.metadata, library_filter=rpg.library_filter
                )
            ],
            ["Gamma"],
        )
        # One source: no source tabs that would repeat All.
        single = library_tabs([self.alpha], self.metadata)
        self.assertEqual(
            [tab.id for tab in single], ["all", "favorites", "recent", "tag:co-op"]
        )

    def test_step_tab_wraps(self):
        self.assertEqual(step_tab(0, 4, -1), 3)
        self.assertEqual(step_tab(3, 4, 1), 0)
        self.assertEqual(step_tab(1, 4, 1), 2)
        self.assertEqual(step_tab(9, 4, 1), 0)
        self.assertEqual(step_tab(0, 0, 1), -1)


class FilterSettingTests(unittest.TestCase):
    def test_round_trip_and_toggle(self):
        library_filter = LibraryFilter().toggled("sources", "steam")
        library_filter = library_filter.toggled("tags", "Co-op")
        library_filter = library_filter.toggled("statuses", "recent")
        setting = library_filter.to_setting()
        self.assertEqual(
            setting, {"sources": ["steam"], "statuses": ["recent"], "tags": ["co-op"]}
        )
        self.assertTrue(valid_filter_setting(setting))
        self.assertEqual(LibraryFilter.from_setting(setting), library_filter)
        self.assertEqual(library_filter.count, 3)
        self.assertFalse(library_filter.toggled("sources", "steam").sources)

    def test_unknown_items_are_dropped(self):
        stored = {"sources": ["steam", "origin"], "statuses": 5, "tags": ["  A  b "]}
        self.assertFalse(valid_filter_setting(stored))
        self.assertEqual(
            LibraryFilter.from_setting(stored).to_setting(),
            {"sources": ["steam"], "statuses": [], "tags": ["a b"]},
        )
        self.assertEqual(LibraryFilter.from_setting(None), LibraryFilter())

    def test_validator_normalises_settings_tags_and_notes(self):
        config = default_config()
        self.assertEqual(config["settings"]["library_filter"], default_filter_setting())
        self.assertFalse(config["settings"]["show_library_sidebar"])
        config["settings"]["library_filter"] = {"sources": ["nope", "lutris"]}
        config["settings"]["show_library_sidebar"] = "yes"
        config["games"]["steam:/s:1"] = {
            "profiles": {},
            "tags": ["  RPG ", "rpg", "", 7, "a,b", "x" * 50],
            "notes": "line\r\nnext\x00 ",
        }
        config["games"]["steam:/s:2"] = {"profiles": {}, "tags": "oops", "notes": 3}
        report = ConfigValidator.validate(config)
        self.assertFalse(report.errors)
        repaired = report.repaired
        self.assertEqual(
            repaired["settings"]["library_filter"],
            {"sources": ["lutris"], "statuses": [], "tags": []},
        )
        self.assertIs(repaired["settings"]["show_library_sidebar"], False)
        game = repaired["games"]["steam:/s:1"]
        self.assertEqual(game["tags"], ["RPG", "a b", "x" * MAX_TAG_LENGTH])
        self.assertEqual(game["notes"], "line\nnext")
        self.assertEqual(repaired["games"]["steam:/s:2"]["tags"], ["oops"])
        self.assertEqual(repaired["games"]["steam:/s:2"]["notes"], "")
        paths = {issue.path for issue in report.issues}
        self.assertIn("$.games.steam:/s:1.tags", paths)
        self.assertIn("$.settings.library_filter", paths)


class TagsAndNotesTests(unittest.TestCase):
    def test_tags_are_normalised_and_limited(self):
        self.assertEqual(normalize_tags("co-op,  Co-Op , rpg,,"), ["co-op", "rpg"])
        self.assertEqual(normalize_tags(["a\tb", "c\nd"]), ["ab", "cd"])
        self.assertEqual(
            len(normalize_tags([f"t{index}" for index in range(50)])), MAX_TAGS
        )
        self.assertEqual(normalize_tags({"a": 1}), [])
        # Case folding is not locale-dependent: "I" and "ı" stay distinct tags.
        self.assertEqual(normalize_tags(["I", "ı", "i"]), ["I", "ı"])

    def test_notes_are_plain_text_and_capped(self):
        self.assertEqual(normalize_notes("  a\r\n\tb\x07  "), "a\n\tb")
        self.assertEqual(
            len(normalize_notes("x" * (MAX_NOTES_LENGTH + 5))), MAX_NOTES_LENGTH
        )
        self.assertEqual(normalize_notes(None), "")

    def test_all_tags_merges_spellings(self):
        metadata = {
            "a": {"tags": ["rpg", "Co-op"]},
            "b": {"tags": ["RPG", "Indie"]},
            "c": "broken",
        }
        self.assertEqual(all_tags(metadata), ["Co-op", "Indie", "rpg"])


class BadgeAndLinkTests(unittest.TestCase):
    def test_pcgamingwiki_urls(self):
        self.assertEqual(
            pcgamingwiki_url(steam(1245620, "ELDEN RING")),
            "https://www.pcgamingwiki.com/api/appid.php?appid=1245620",
        )
        shortcut = GameEntry(
            GameSource.SHORTCUT,
            3_000_000_000,
            "The Witcher 3: Wild Hunt",
            Path("/s"),
            Path("/l"),
        )
        self.assertEqual(
            pcgamingwiki_url(shortcut),
            "https://www.pcgamingwiki.com/wiki/Special:Search"
            "?search=The+Witcher+3%3A+Wild+Hunt",
        )
        # A Steam app ID found next to the executable is used when known.
        self.assertEqual(
            pcgamingwiki_url(shortcut, 292030),
            "https://www.pcgamingwiki.com/api/appid.php?appid=292030",
        )
        self.assertIn(
            "search=Caf%C3%A9+%26+Co",
            pcgamingwiki_url(other(GameSource.CUSTOM, "Café & Co")),
        )

    def test_playtime_badge(self):
        self.assertEqual(playtime_badge({}), "")
        self.assertEqual(playtime_badge({"playtime_seconds": 20}), "1 min")
        self.assertEqual(playtime_badge({"playtime_seconds": 35 * 60}), "35 min")
        self.assertEqual(playtime_badge({"playtime_seconds": 5400}), "1.5 h")
        self.assertEqual(playtime_badge({"playtime_seconds": 7200}), "2 h")
        self.assertEqual(playtime_badge({"playtime_seconds": 45 * 3600}), "45 h")

    def test_cached_tier_never_scans_non_steam_games(self):
        class Cache:
            def lookup(self, app_id):
                return (True, "gold", True) if app_id == 10 else (False, None, False)

        self.assertEqual(cached_protondb_tier(steam(10, "A"), Cache(), {}), "gold")
        self.assertEqual(cached_protondb_tier(steam(11, "B"), Cache(), {}), "")
        shortcut = GameEntry(GameSource.SHORTCUT, 99, "C", Path("/s"), Path("/l"))
        self.assertEqual(cached_protondb_tier(shortcut, Cache(), {}), "")
        self.assertEqual(
            cached_protondb_tier(shortcut, Cache(), {shortcut.key: 10}), "gold"
        )


if __name__ == "__main__":
    unittest.main()
