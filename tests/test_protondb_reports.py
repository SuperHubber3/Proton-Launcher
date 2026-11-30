# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import http.client
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher import protondb_reports
from proton_launcher.models import (
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore
from proton_launcher.protondb_reports import (
    CACHE_ENTRY_LIMIT,
    CACHE_MAX_AGE_SECONDS,
    CACHE_RETENTION_SECONDS,
    COUNTS_URL,
    DataCounts,
    FetchError,
    ProtonDBHints,
    Report,
    ReportCache,
    ReportFormatError,
    ReportsNotFound,
    Summary,
    fetch_report_page,
    http_get,
    installation_names,
    load_hints,
    match_proton,
    parse_counts,
    parse_reports,
    parse_summary,
    profile_from_report,
    report_base_profile,
    report_launch_text,
    report_list_key,
    reported_proton,
    reports_url,
    unique_profile_name,
)

APP_ID = 1091500
COUNTS = {"reports": 461693, "timestamp": 1795376300, "uniqueGames": 41257}
SUMMARY = {
    "bestReportedTier": "platinum",
    "confidence": "strong",
    "score": 0.77,
    "tier": "gold",
    "total": 2803,
    "trendingTier": "platinum",
}


def _report(identifier, timestamp, **responses):
    return {
        "contributor": {"id": "1", "reportTally": 1},
        "id": identifier,
        "timestamp": timestamp,
        "device": {
            "hardwareType": "pc",
            "inferred": {"steam": {"gpu": "Example GPU", "os": "Example OS"}},
        },
        "responses": {"answerToWhatGame": str(APP_ID), "notes": {}, **responses},
    }


REPORT_PAGE = {
    "page": 1,
    "perPage": 40,
    "total": 2803,
    "reports": [
        _report(
            "older",
            1700000000,
            verdict="yes",
            variant="official",
            protonVersion="9.0-4",
            launchOptions="PROTON_NO_FSYNC=1 %command%",
        ),
        _report(
            "newer",
            1790000000,
            verdict="yes",
            variant="ge",
            protonVersion="10.0-3",
            customProtonVersion="GE-Proton9-20",
            launchOptions="DXVK_ASYNC=1 gamemoderun %command% -skipintro",
            launchFlagsUsed={"enableNvapi": True, "disableEsync": False},
            customizationsUsed={"winetricks": True, "lutris": False},
            concludingNotes="Runs well.",
            notes={"performanceFaults": "Some stutter."},
        ),
        _report(
            "broken",
            1750000000,
            verdict="no",
            variant="experimental",
            protonVersion="10.0-3",
        ),
        {"id": "invalid", "responses": "not a dict"},
    ],
}


def _bytes(value) -> bytes:
    return json.dumps(value).encode()


class FakeFetcher:
    """Serve canned responses by URL; anything else is a 404."""

    def __init__(self, responses: dict[str, object]):
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        response = self.responses.get(url)
        if isinstance(response, Exception):
            raise response
        if response is None:
            raise FetchError("ProtonDB answered HTTP 404", 404)
        return response if isinstance(response, bytes) else _bytes(response)


def _summary_url(app_id: int = APP_ID) -> str:
    return f"https://www.protondb.com/api/v1/reports/summaries/{app_id}.json"


def _fetcher(**overrides) -> FakeFetcher:
    counts = DataCounts(COUNTS["reports"], COUNTS["timestamp"])
    responses = {
        _summary_url(): SUMMARY,
        COUNTS_URL: COUNTS,
        reports_url(APP_ID, counts): REPORT_PAGE,
    }
    responses.update(overrides)
    return FakeFetcher(responses)


class ReportUrlTests(unittest.TestCase):
    def test_report_list_key_matches_protondb_web_app(self):
        # Verified against www.protondb.com on 2026-11-25: both URLs answered
        # 200 with this game's report list.
        counts = DataCounts(461693, 1795376300)
        self.assertEqual(report_list_key(APP_ID, counts, 1), 847437884)
        self.assertEqual(report_list_key(APP_ID, counts, "all"), 235303105)
        self.assertEqual(
            reports_url(APP_ID, counts),
            "https://www.protondb.com/data/reports/all-devices/app/847437884.json",
        )

    def test_report_list_key_handles_large_products_like_javascript(self):
        # 4294967295 * (461693 % 1795376300) exceeds 2**53; JavaScript prints
        # the double as 1982965386311435000.
        counts = DataCounts(461693, 1795376300)
        key = report_list_key(4294967295, counts, 1)
        self.assertIsInstance(key, int)
        self.assertGreaterEqual(key, 0)
        self.assertLess(key, 2**31 + 1)

    def test_parse_counts(self):
        self.assertEqual(parse_counts(_bytes(COUNTS)), DataCounts(461693, 1795376300))
        for bad in (b"[]", b"{", _bytes({"reports": 1}), _bytes({"timestamp": 5})):
            with self.assertRaises(ReportFormatError):
                parse_counts(bad)


class ParseTests(unittest.TestCase):
    def test_parse_summary_keeps_extra_fields(self):
        summary = parse_summary(_bytes(SUMMARY))
        self.assertEqual(
            summary,
            Summary("Gold", "Platinum", "Platinum", "Strong", 0.77, 2803),
        )
        self.assertIsNone(parse_summary(b"not json"))
        self.assertIsNone(parse_summary(_bytes({"unrelated": True})))

    def test_parse_reports_on_canned_page(self):
        page = parse_reports(_bytes(REPORT_PAGE))
        self.assertEqual(page.total, 2803)
        self.assertEqual(
            [report.id for report in page.reports], ["newer", "broken", "older"]
        )
        newer, broken, older = page.reports
        self.assertTrue(newer.works)
        self.assertEqual(newer.proton, "GE-Proton9-20")
        self.assertEqual(newer.launch_flags, ("PROTON_ENABLE_NVAPI",))
        self.assertEqual(newer.customizations, ("Winetricks",))
        self.assertEqual(newer.notes, "Runs well.\n\nSome stutter.")
        self.assertEqual(
            (newer.device, newer.gpu, newer.os), ("PC", "Example GPU", "Example OS")
        )
        self.assertFalse(broken.works)
        self.assertEqual(broken.proton, "Proton Experimental")
        self.assertEqual(older.proton, "Proton 9.0-4")
        self.assertEqual(
            report_launch_text(newer),
            "PROTON_ENABLE_NVAPI=1 DXVK_ASYNC=1 gamemoderun %command% -skipintro",
        )

    def test_parse_reports_rejects_unknown_shapes(self):
        with self.assertRaises(ReportFormatError):
            parse_reports(_bytes({"hits": []}))
        with self.assertRaises(ReportFormatError):
            parse_reports(_bytes({"reports": [{"id": "x"}]}))
        self.assertEqual(parse_reports(_bytes({"reports": []})).reports, ())

    def test_reported_proton_variants(self):
        self.assertEqual(reported_proton({"variant": "ge"}), "GE-Proton")
        self.assertEqual(
            reported_proton({"protonVersion": "Experimental"}), "Proton Experimental"
        )
        self.assertEqual(
            reported_proton({"variant": "notListed"}), "Unlisted Proton build"
        )
        self.assertEqual(reported_proton({"protonVersion": "5.13-4"}), "Proton 5.13-4")
        self.assertEqual(
            reported_proton({"variant": "older", "protonVersion": "7.0-6"}),
            "Proton 7.0-6",
        )

    def test_legacy_medal_rating(self):
        page = parse_reports(
            _bytes(
                {
                    "reports": [
                        _report("a", 1, medalRating="Borked", protonVersion="3.7-8"),
                        _report("b", 2, medalRating="Gold"),
                    ]
                }
            )
        )
        self.assertEqual([report.works for report in page.reports], [True, False])

    def test_report_dict_round_trip(self):
        report = parse_reports(_bytes(REPORT_PAGE)).reports[0]
        self.assertEqual(Report.from_dict(report.to_dict()), report)
        self.assertIsNone(Report.from_dict({"timestamp": "x"}))


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.directory.name) / "cache" / "reports.json"

    def tearDown(self):
        self.directory.cleanup()

    def test_page_retries_once_when_counts_changed(self):
        old = DataCounts(COUNTS["reports"], COUNTS["timestamp"])
        new = DataCounts(COUNTS["reports"] + 5, COUNTS["timestamp"] + 60)
        fetcher = FakeFetcher(
            {COUNTS_URL: COUNTS, reports_url(APP_ID, new): REPORT_PAGE}
        )

        def changing(url: str) -> bytes:
            data = fetcher(url)
            if url == COUNTS_URL:
                fetcher.responses[COUNTS_URL] = {
                    "reports": new.reports,
                    "timestamp": new.timestamp,
                }
            return data

        page = fetch_report_page(APP_ID, changing)
        self.assertEqual(len(page.reports), 3)
        self.assertEqual(
            fetcher.calls,
            [
                COUNTS_URL,
                reports_url(APP_ID, old),
                COUNTS_URL,
                reports_url(APP_ID, new),
            ],
        )

    def test_page_not_found_with_unchanged_counts(self):
        fetcher = FakeFetcher({COUNTS_URL: COUNTS})
        with self.assertRaises(ReportsNotFound):
            fetch_report_page(APP_ID, fetcher)
        self.assertEqual(len(fetcher.calls), 3)

    def test_load_hints_fetches_and_caches(self):
        fetcher = _fetcher()
        cache = ReportCache(self.cache_path)
        start = time.time()
        hints = load_hints(APP_ID, fetcher, cache, now=start)
        self.assertEqual(hints.summary.tier, "Gold")
        self.assertEqual(len(hints.reports), 3)
        self.assertEqual(hints.reports_error, "")
        self.assertFalse(hints.from_cache)

        reloaded = ReportCache(self.cache_path)
        # Within the cache age nothing is fetched.
        offline = FakeFetcher({})
        cached = load_hints(
            APP_ID, offline, reloaded, now=start + CACHE_MAX_AGE_SECONDS - 1
        )
        self.assertEqual(offline.calls, [])
        self.assertTrue(cached.from_cache)
        self.assertEqual(cached.reports, hints.reports)
        self.assertEqual(cached.summary, hints.summary)

    def test_expired_cache_refetches_and_falls_back_when_offline(self):
        cache = ReportCache(self.cache_path)
        load_hints(APP_ID, _fetcher(), cache, now=1000.0)
        offline = FakeFetcher(
            {
                _summary_url(): FetchError("offline"),
                COUNTS_URL: FetchError("offline"),
            }
        )
        later = 1000.0 + CACHE_MAX_AGE_SECONDS + 1
        hints = load_hints(APP_ID, offline, cache, now=later)
        self.assertTrue(offline.calls)
        self.assertTrue(hints.from_cache)
        self.assertEqual(len(hints.reports), 3)
        self.assertIn("could not be loaded", hints.reports_error)
        self.assertIn("Showing reports saved on", hints.reports_error)

        refreshed = load_hints(APP_ID, _fetcher(), cache, now=later)
        self.assertFalse(refreshed.from_cache)
        self.assertEqual(refreshed.fetched_at, later)

    def test_body_read_errors_become_fetch_errors_and_use_the_cache(self):
        cache = ReportCache(self.cache_path)
        load_hints(APP_ID, _fetcher(), cache, now=1000.0)

        class BrokenBody(io.BytesIO):
            def __init__(self, error):
                super().__init__()
                self.error = error

            def read(self, *_args):
                raise self.error

        errors = [
            http.client.IncompleteRead(b"partial", 100),
            http.client.RemoteDisconnected("closed"),
            http.client.LineTooLong("chunk size"),
        ]
        later = 1000.0 + CACHE_MAX_AGE_SECONDS + 1
        for error in errors:
            with self.subTest(type(error).__name__):
                with patch.object(
                    protondb_reports.urllib.request,
                    "urlopen",
                    side_effect=lambda *_a, error=error, **_k: BrokenBody(error),
                ):
                    with self.assertRaises(FetchError):
                        http_get(COUNTS_URL)
                    hints = load_hints(APP_ID, http_get, cache, now=later)
                self.assertTrue(hints.from_cache)
                self.assertEqual(len(hints.reports), 3)
                self.assertIn("Showing reports saved on", hints.reports_error)

    def test_refresh_ignores_fresh_cache(self):
        cache = ReportCache(self.cache_path)
        load_hints(APP_ID, _fetcher(), cache, now=1000.0)
        fetcher = _fetcher()
        load_hints(APP_ID, fetcher, cache, now=1001.0, refresh=True)
        self.assertIn(COUNTS_URL, fetcher.calls)

    def test_report_failure_without_cache_keeps_summary(self):
        fetcher = _fetcher(**{COUNTS_URL: b"<html>changed</html>"})
        hints = load_hints(APP_ID, fetcher, ReportCache(self.cache_path), now=5.0)
        self.assertEqual(hints.summary.tier, "Gold")
        self.assertEqual(hints.reports, ())
        self.assertIn("Reports could not be loaded", hints.reports_error)
        self.assertFalse(self.cache_path.exists())

    def test_missing_report_list_for_rated_game_is_an_error(self):
        fetcher = FakeFetcher({_summary_url(): SUMMARY, COUNTS_URL: COUNTS})
        hints = load_hints(APP_ID, fetcher, ReportCache(self.cache_path), now=5.0)
        self.assertIn("did not return", hints.reports_error)

    def test_unrated_game_has_no_reports_and_no_error(self):
        fetcher = FakeFetcher({COUNTS_URL: COUNTS})
        hints = load_hints(APP_ID, fetcher, ReportCache(self.cache_path), now=5.0)
        self.assertIsNone(hints.summary)
        self.assertEqual((hints.reports, hints.reports_error), ((), ""))

    def test_cache_drops_old_and_excess_entries(self):
        now = time.time()
        cache = ReportCache(self.cache_path)
        cache.put(ProtonDBHints(1, None, fetched_at=now - CACHE_RETENTION_SECONDS - 5))
        for app_id in range(2, CACHE_ENTRY_LIMIT + 3):
            cache.put(ProtonDBHints(app_id, None, fetched_at=now - 100 + app_id))
        reloaded = ReportCache(self.cache_path)
        self.assertEqual(len(reloaded.entries), CACHE_ENTRY_LIMIT)
        self.assertNotIn(1, reloaded.entries)
        self.assertNotIn(2, reloaded.entries)
        self.assertIn(CACHE_ENTRY_LIMIT + 2, reloaded.entries)

    def test_cache_ignores_corrupt_files(self):
        self.cache_path.parent.mkdir(parents=True)
        for text in (
            "{",
            "[]",
            json.dumps({"version": 99}),
            json.dumps(
                {"version": 1, "entries": {"x": {}, "5": {"fetched_at": "soon"}}}
            ),
        ):
            self.cache_path.write_text(text)
            self.assertEqual(ReportCache(self.cache_path).entries, {})


class ProtonMatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def _install(self, folder, display, tool_id="", version=""):
        root = self.root / folder
        root.mkdir()
        (root / "proton").touch()
        if version:
            (root / "version").write_text(f"1793687165 {version}\n")
        return ProtonInstallation(display, root / "proton", root, "test", tool_id)

    def test_installation_names_reads_version_file(self):
        item = self._install(
            "Proton-GE Latest", "Proton-GE Latest", "", "GE-Proton9-20"
        )
        self.assertEqual(
            installation_names(item),
            ["GE-Proton9-20", "Proton-GE Latest", "Proton-GE Latest"],
        )

    def test_exact_and_series_matches(self):
        latest = self._install("GE Latest", "Proton-GE Latest", version="GE-Proton9-20")
        older = self._install("GE-Proton9-7", "GE-Proton9-7", "GE-Proton9-7")
        ten = self._install("GE-Proton10-3", "GE-Proton10-3", "GE-Proton10-3")
        valve = self._install("Proton 9.0", "Proton 9.0 (Beta)")
        experimental = self._install(
            "Proton - Experimental",
            "Proton - Experimental",
            version="experimental-10.0-20251112-x86_64",
        )
        dw = self._install("DW", "DW-Proton Latest", version="dwproton-11.0-17")
        installs = [latest, older, ten, valve, experimental, dw]

        match = match_proton("GE-Proton9-20", installs)
        self.assertEqual((match.installation, match.exact), (latest, True))
        match = match_proton("GE-Proton9-7-x86_64", installs)
        self.assertEqual((match.installation, match.exact), (older, True))
        # Another GE-Proton9 build: the newest installed one of that series.
        match = match_proton("GE-Proton9-11", installs)
        self.assertEqual((match.installation, match.exact), (latest, False))
        match = match_proton("GE-Proton", installs)
        self.assertEqual(match.installation, ten)
        match = match_proton("Proton 9.0-4", installs)
        self.assertEqual((match.installation, match.exact), (valve, False))
        match = match_proton("Proton Experimental", installs)
        self.assertEqual((match.installation, match.exact), (experimental, True))
        match = match_proton("dwproton-11.0-17", installs)
        self.assertEqual((match.installation, match.exact), (dw, True))
        self.assertIsNone(match_proton("Proton 8.0-5", installs))
        self.assertIsNone(match_proton("GE-Proton8-25", installs))
        self.assertIsNone(match_proton("Unlisted Proton build", installs))
        self.assertIsNone(match_proton("", installs))

    def test_precomputed_names_avoid_disk_reads(self):
        item = ProtonInstallation("Custom", Path("/none/proton"), Path("/none"), "t")
        names = {item.launcher: ["GE-Proton9-20"]}
        self.assertEqual(
            match_proton("GE-Proton9-20", [item], names).installation, item
        )


class ProfileFromReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.game = GameEntry(
            GameSource.STEAM,
            APP_ID,
            "Example",
            self.tmp / "Steam",
            self.tmp / "Library",
            default_executable="Game.exe",
        )
        self.report = parse_reports(_bytes(REPORT_PAGE)).reports[0]

    def tearDown(self):
        self.directory.cleanup()

    def test_base_profile_keeps_what_the_current_profile_runs(self):
        current = LaunchProfile(
            "current",
            "Current",
            self.game.key,
            executable="Other.exe",
            arguments="-dx12",
            enable_mangohud=True,
        )
        base = report_base_profile(self.game, "New", current)
        self.assertNotEqual(base.id, current.id)
        self.assertEqual((base.executable, base.arguments), ("Other.exe", "-dx12"))
        self.assertFalse(base.enable_mangohud)
        fresh = report_base_profile(self.game, "New", None)
        self.assertEqual(fresh.executable, "Game.exe")
        self.assertEqual(fresh.overlay_app_id, str(APP_ID))

    def test_profile_from_report_applies_proton_and_options(self):
        proton = ProtonInstallation(
            "GE-Proton9-20", Path("/p/proton"), Path("/p"), "t", "GE-Proton9-20"
        )
        base = report_base_profile(self.game, "From report")
        result = profile_from_report(
            base, self.report, [proton], {proton.launcher: ["GE-Proton9-20"]}
        )
        profile = result.profile
        self.assertEqual(profile.proton_path, "/p/proton")
        self.assertFalse(profile.use_default_proton)
        self.assertTrue(profile.force_nvapi)
        self.assertTrue(profile.enable_gamemode)
        self.assertEqual(profile.environment_text, "DXVK_ASYNC=1")
        self.assertEqual(profile.arguments, "-skipintro")
        self.assertIn("GE-Proton9-20 → GE-Proton9-20", result.applied[0])
        self.assertEqual(result.not_applied, ["The reporter also used Winetricks"])

        # The profile is valid configuration.
        store = ConfigStore(self.tmp / "config.json")
        store.ensure_game(self.game.key)
        store.put_profile(profile)
        store.save()
        saved = ConfigStore(self.tmp / "config.json").profiles(self.game.key)
        self.assertIn(profile, saved)

    def test_missing_build_uses_launcher_default(self):
        base = report_base_profile(self.game, "From report")
        result = profile_from_report(base, self.report, [], {})
        self.assertTrue(result.profile.use_default_proton)
        self.assertEqual(result.profile.proton_path, "")
        self.assertIn("GE-Proton9-20 is not installed", result.not_applied[0])
        self.assertIn("Not applied:", result.summary_text())

    def test_unique_profile_name(self):
        self.assertEqual(unique_profile_name("A", ["B"]), "A")
        self.assertEqual(unique_profile_name("A", ["a", "A (2)"]), "A (3)")


if __name__ == "__main__":
    unittest.main()
