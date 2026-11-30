# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher import proton_builds as pb  # noqa: E402
from proton_launcher import proton_updates as pu  # noqa: E402
from proton_launcher.profiles import ConfigValidator, default_config  # noqa: E402
from proton_launcher.proton_update_notice import ProtonUpdateNotifier  # noqa: E402
from tests.test_proton_builds import (  # noqa: E402
    CACHYOS_RELEASES,
    EM_RELEASES,
    FIXTURES,
    GE_RELEASES,
    V3_CPUINFO,
    FakeOpener,
    make_build,
    release,
)

GE = pb.SOURCES_BY_ID["ge-proton"]
CACHYOS = pb.SOURCES_BY_ID["proton-cachyos"]
DW = pb.SOURCES_BY_ID["dw-proton"]
EM = pb.SOURCES_BY_ID["proton-em"]
DAY = pu.CHECK_INTERVAL_SECONDS
V3 = {CACHYOS.id: "x86_64_v3"}
BASELINE = {CACHYOS.id: "x86_64"}


def feed(source_id: str, payload: list[dict]) -> pb.ReleaseFeed:
    return pb.ReleaseFeed(source_id, tuple(pb.parse_releases(payload)), 0.0)


def all_feeds(fixtures: dict | None = None) -> dict[str, pb.ReleaseFeed]:
    return {key: feed(key, value) for key, value in (fixtures or FIXTURES).items()}


class TempDir(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        environment = patch.dict(
            os.environ,
            {"HOME": str(self.tmp / "home"), "XDG_CACHE_HOME": str(self.tmp / "c")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.steam = self.tmp / "Steam"
        self.tools = self.steam / "compatibilitytools.d"
        self.tools.mkdir(parents=True)

    def builds(self) -> list[pb.InstalledBuild]:
        return pb.list_installed(pb.InstallTarget("Native", self.steam))


class FindUpdatesTests(TempDir):
    def updates(self, variants=None, fixtures=None) -> dict[str, pu.BuildUpdate]:
        found = pu.find_updates(self.builds(), all_feeds(fixtures), variants or V3)
        return {update.source_id: update for update in found}

    def test_nothing_installed_means_no_updates(self):
        self.assertEqual(self.updates(), {})

    def test_ge_proton_older_build_gets_the_newest_release(self):
        make_build(self.tools, "GE-Proton10-1", version="GE-Proton10-1")
        update = self.updates()[GE.id]
        self.assertEqual(update.tag, "GE-Proton11-12")
        self.assertEqual(update.asset_name, "GE-Proton11-12-x86_64.tar.gz")
        self.assertEqual(update.key, "ge-proton:GE-Proton11-12")
        self.assertEqual(update.label, "GE-Proton11-12")
        self.assertEqual(update.installed, ("GE-Proton10-1",))

    def test_newest_installed_or_renamed_build_is_up_to_date(self):
        make_build(self.tools, "GE-Proton11-12")
        self.assertEqual(self.updates(), {})
        # ProtonPlus renames the folder but keeps the tag in "version".
        other = self.tmp / "Other"
        (other / "compatibilitytools.d").mkdir(parents=True)
        self.steam = other
        self.tools = other / "compatibilitytools.d"
        make_build(self.tools, "GE-Proton Latest", version="GE-Proton11-12")
        self.assertEqual(self.updates(), {})

    def test_cachyos_update_keeps_the_installed_arch_level(self):
        make_build(self.tools, "proton-cachyos-10.0-20250101-slr-x86_64_v3")
        update = self.updates(BASELINE)[CACHYOS.id]
        self.assertEqual(update.tag, "cachyos-11.0-20261015-slr")
        self.assertEqual(update.variant_id, "x86_64_v3")
        self.assertEqual(
            update.asset_name, "proton-cachyos-11.0-20261015-slr-x86_64_v3.tar.xz"
        )
        self.assertEqual(update.label, "Proton-CachyOS cachyos-11.0-20261015-slr")

    def test_cachyos_baseline_install_is_offered_the_baseline_build(self):
        make_build(self.tools, "proton-cachyos-10.0-20250101-slr-x86_64")
        update = self.updates(V3)[CACHYOS.id]
        self.assertEqual(update.variant_id, "x86_64")
        self.assertEqual(
            update.asset_name, "proton-cachyos-11.0-20261015-slr-x86_64.tar.xz"
        )

    def test_cachyos_newest_release_in_another_arch_level_is_not_an_update(self):
        make_build(self.tools, "proton-cachyos-11.0-20261015-slr-x86_64")
        make_build(self.tools, "proton-cachyos-10.0-20250101-slr-x86_64_v3")
        self.assertNotIn(CACHYOS.id, self.updates(V3))
        self.assertNotIn(CACHYOS.id, self.updates(BASELINE))

    def test_dw_and_em_families(self):
        make_build(self.tools, "dwproton-11.0-10-x86_64", version="dwproton-11.0-10")
        make_build(self.tools, "proton-EM-10.0-30", version="EM-10.0-30")
        updates = self.updates()
        self.assertEqual(updates[DW.id].tag, "dwproton-11.0-17")
        # The newer EM pre-release is never offered.
        self.assertEqual(updates[EM.id].tag, "EM-10.0-37-HDR")
        self.assertEqual(set(updates), {DW.id, EM.id})

    def test_a_newer_pre_release_already_installed_suppresses_the_notice(self):
        fixtures = {
            EM.id: [
                release("EM-10.0-38-TEST", ["proton-EM-10.0-38-TEST.tar.xz"]),
                *EM_RELEASES,
            ]
        }
        fixtures[EM.id][0]["prerelease"] = True
        make_build(self.tools, "proton-EM-10.0-38-TEST", version="EM-10.0-38-TEST")
        self.assertEqual(self.updates(fixtures=fixtures), {})

    def test_families_without_a_feed_are_skipped(self):
        make_build(self.tools, "GE-Proton10-1")
        make_build(self.tools, "dwproton-11.0-10-x86_64")
        found = pu.find_updates(self.builds(), {GE.id: feed(GE.id, GE_RELEASES)})
        self.assertEqual([update.source_id for update in found], [GE.id])


class ThrottleAndDismissTests(unittest.TestCase):
    def test_check_is_due_once_a_day_and_can_be_turned_off(self):
        now = 1_800_000_000.0
        self.assertTrue(pu.is_check_due({}, now))
        self.assertTrue(pu.is_check_due({"proton_update_last_check": 0}, now))
        recent = {"proton_update_last_check": now - DAY + 60}
        self.assertFalse(pu.is_check_due(recent, now))
        self.assertTrue(pu.is_check_due({"proton_update_last_check": now - DAY}, now))
        # A clock that went backwards does not block checks for days.
        self.assertTrue(pu.is_check_due({"proton_update_last_check": now + 60}, now))
        self.assertFalse(pu.is_check_due({"check_proton_updates": False}, now))
        self.assertFalse(
            pu.is_check_due(
                {"proton_update_last_check": "junk", "check_proton_updates": 0}, now
            )
        )

    def test_dismissed_versions_are_hidden_and_newer_ones_are_not(self):
        settings: dict = {}
        first = pu.BuildUpdate(GE.id, "GE-Proton11-12")
        cachy = pu.BuildUpdate(CACHYOS.id, "cachyos-11.0-20261015-slr", "x86_64_v3")
        pu.dismiss(settings, [first, cachy])
        self.assertEqual(
            settings["proton_update_dismissed"],
            ["ge-proton:GE-Proton11-12", "proton-cachyos:cachyos-11.0-20261015-slr"],
        )
        newer = pu.BuildUpdate(GE.id, "GE-Proton11-13")
        self.assertEqual(pu.undismissed([first, cachy, newer], settings), [newer])
        # Dismissing again does not duplicate entries.
        pu.dismiss(settings, [first])
        self.assertEqual(len(settings["proton_update_dismissed"]), 2)

    def test_dismissed_list_is_capped(self):
        settings = {"proton_update_dismissed": ["old", 3]}
        updates = [pu.BuildUpdate(GE.id, f"GE-Proton{n}") for n in range(300)]
        pu.dismiss(settings, updates)
        values = settings["proton_update_dismissed"]
        self.assertEqual(len(values), pu.MAX_DISMISSED)
        self.assertEqual(values[-1], "ge-proton:GE-Proton299")
        self.assertNotIn("old", values)

    def test_describe_updates(self):
        self.assertEqual(pu.describe_updates([]), "")
        text = pu.describe_updates(
            [
                pu.BuildUpdate(GE.id, "GE-Proton11-12"),
                pu.BuildUpdate(DW.id, "dwproton-11.0-17"),
            ]
        )
        self.assertEqual(
            text,
            "New Proton builds are available: GE-Proton11-12, "
            "DW-Proton dwproton-11.0-17",
        )


class SettingsTests(unittest.TestCase):
    def test_defaults_and_repairs(self):
        settings = default_config()["settings"]
        self.assertIs(settings["check_proton_updates"], True)
        self.assertEqual(settings["proton_update_last_check"], 0)
        self.assertEqual(settings["proton_update_dismissed"], [])
        config = default_config()
        config["settings"].update(
            check_proton_updates="yes",
            proton_update_last_check=-5,
            proton_update_dismissed=["ok", 4],
        )
        report = ConfigValidator.validate(config)
        self.assertEqual(report.errors, [])
        repaired = report.repaired["settings"]
        self.assertIs(repaired["check_proton_updates"], True)
        self.assertEqual(repaired["proton_update_last_check"], 0)
        self.assertEqual(repaired["proton_update_dismissed"], [])
        config["settings"].pop("check_proton_updates")
        self.assertIs(
            ConfigValidator.validate(config).repaired["settings"][
                "check_proton_updates"
            ],
            True,
        )


class CheckForUpdatesTests(TempDir):
    def client(self, opener: FakeOpener) -> pb.ReleaseClient:
        return pb.ReleaseClient(opener, self.tmp / "cache", token="")

    def test_only_installed_families_are_fetched(self):
        make_build(self.tools, "GE-Proton10-1")
        opener = FakeOpener().add_feeds()
        result = pu.check_for_updates([self.steam], self.client(opener), frozenset())
        self.assertTrue(result.completed)
        self.assertEqual([update.tag for update in result.updates], ["GE-Proton11-12"])
        self.assertEqual([url for url, _ in opener.calls], [GE.api_url()])

    def test_no_installed_builds_means_no_network(self):
        opener = FakeOpener().add_feeds()
        result = pu.check_for_updates([self.steam], self.client(opener), frozenset())
        self.assertTrue(result.completed)
        self.assertEqual(result.updates, [])
        self.assertEqual(opener.calls, [])

    def test_network_failures_are_reported_not_raised(self):
        make_build(self.tools, "GE-Proton10-1")
        make_build(self.tools, "dwproton-11.0-10-x86_64")
        with self.assertLogs("proton_launcher.proton_updates", "INFO") as logs:
            result = pu.check_for_updates(
                [self.steam], self.client(FakeOpener()), frozenset()
            )
        self.assertFalse(result.completed)
        self.assertEqual(result.updates, [])
        self.assertEqual(len(result.errors), 2)
        self.assertIn("offline", "\n".join(logs.output))

        # One family failing still reports the other.
        opener = FakeOpener().add_feeds({GE.id: GE_RELEASES})
        result = pu.check_for_updates([self.steam], self.client(opener), frozenset())
        self.assertTrue(result.completed)
        self.assertEqual([update.source_id for update in result.updates], [GE.id])
        self.assertEqual(len(result.errors), 1)

    def test_cachyos_variant_follows_the_cpu_when_it_cannot_be_inferred(self):
        flags = pb.read_cpu_flags(V3_CPUINFO)
        self.assertEqual(pu.default_variants(flags), V3)
        self.assertEqual(pu.default_variants(frozenset()), BASELINE)
        make_build(self.tools, "proton-cachyos-10.0-20250101-slr-x86_64_v3")
        opener = FakeOpener().add_feeds({CACHYOS.id: CACHYOS_RELEASES})
        result = pu.check_for_updates([self.steam], self.client(opener), frozenset())
        self.assertEqual(result.updates[0].variant_id, "x86_64_v3")


class FakeStore:
    def __init__(self, settings: dict | None = None):
        self.settings = {**default_config()["settings"], **(settings or {})}
        self.saves: list[bool] = []

    def save(self, create_backup: bool = True) -> None:
        self.saves.append(create_backup)


class NotifierTests(TempDir):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, store: FakeStore, opener: FakeOpener, now: float):
        notifier = ProtonUpdateNotifier(
            store,
            lambda: [self.steam],
            client_factory=lambda: pb.ReleaseClient(
                opener, self.tmp / "cache", token=""
            ),
            clock=lambda: now,
            cpu_flags=frozenset(),
        )
        self.addCleanup(notifier.banner.deleteLater)
        self.addCleanup(notifier.deleteLater)
        found: list = []
        shown: list = []
        notifier.updatesFound.connect(found.append)
        notifier.showRequested.connect(shown.append)
        return notifier, found, shown

    def wait(self, notifier: ProtonUpdateNotifier) -> None:
        deadline = time.monotonic() + 10
        while notifier.is_busy() and time.monotonic() < deadline:
            QThreadPool.globalInstance().waitForDone(50)
            QCoreApplication.processEvents()
        self.assertFalse(notifier.is_busy())

    def test_check_shows_banner_records_time_and_dismisses(self):
        make_build(self.tools, "GE-Proton10-1")
        now = 1_800_000_000.0
        store = FakeStore()
        opener = FakeOpener().add_feeds()
        notifier, found, shown = self.make(store, opener, now)
        self.assertTrue(notifier.check_if_due())
        self.wait(notifier)
        self.assertEqual(store.settings["proton_update_last_check"], now)
        # The timestamp does not rotate the config's backups.
        self.assertEqual(store.saves, [False])
        self.assertEqual(
            [[u.tag for u in batch] for batch in found], [["GE-Proton11-12"]]
        )
        self.assertFalse(notifier.banner.isHidden())
        self.assertIn("GE-Proton11-12", notifier.banner.label.text())

        # Within a day nothing is fetched again.
        calls = len(opener.calls)
        self.assertFalse(notifier.check_if_due())
        self.assertEqual(len(opener.calls), calls)

        notifier.banner.dismiss_action.trigger()
        self.assertTrue(notifier.banner.isHidden())
        self.assertEqual(
            store.settings["proton_update_dismissed"], ["ge-proton:GE-Proton11-12"]
        )
        self.assertEqual(shown, [])

        # A day later the same version stays dismissed.
        later, found_later, _ = self.make(store, opener, now + DAY)
        self.assertTrue(later.check_if_due())
        self.wait(later)
        self.assertEqual(found_later, [])
        self.assertTrue(later.banner.isHidden())
        self.assertEqual(store.settings["proton_update_last_check"], now + DAY)

    def test_show_requests_the_builds_dialog(self):
        make_build(self.tools, "GE-Proton10-1")
        store = FakeStore()
        notifier, _found, shown = self.make(store, FakeOpener().add_feeds(), 5.0 * DAY)
        notifier.check_if_due()
        self.wait(notifier)
        notifier.banner.show_action.trigger()
        self.assertEqual(
            [[u.tag for u in batch] for batch in shown], [["GE-Proton11-12"]]
        )
        self.assertTrue(notifier.banner.isHidden())
        # Show is not a dismissal.
        self.assertEqual(store.settings["proton_update_dismissed"], [])

    def test_offline_check_is_silent_and_retried_next_start(self):
        make_build(self.tools, "GE-Proton10-1")
        store = FakeStore()
        notifier, found, _ = self.make(store, FakeOpener(), 5.0 * DAY)
        with self.assertLogs("proton_launcher", "INFO"):
            self.assertTrue(notifier.check_if_due())
            self.wait(notifier)
        self.assertEqual(found, [])
        self.assertTrue(notifier.banner.isHidden())
        self.assertEqual(store.settings["proton_update_last_check"], 0)
        self.assertTrue(notifier.check_if_due())
        self.wait(notifier)

    def test_disabled_setting_skips_the_check(self):
        make_build(self.tools, "GE-Proton10-1")
        opener = FakeOpener().add_feeds()
        store = FakeStore({"check_proton_updates": False})
        notifier, _found, _shown = self.make(store, opener, 5.0 * DAY)
        self.assertFalse(notifier.check_if_due())
        self.assertEqual(opener.calls, [])


class MainWindowTests(TempDir):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        super().setUp()
        environment = patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        from proton_launcher.profiles import ConfigStore
        from proton_launcher.ui import MainWindow

        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))

        def close():
            self.window._force_quit = True
            self.window.close()
            self.app.processEvents()

        self.addCleanup(close)

    def test_banner_show_opens_builds_dialog_with_the_update(self):
        notifier = self.window.proton_update_notifier
        banner = notifier.banner
        self.assertIs(banner.parent(), self.window)
        self.assertTrue(banner.isHidden())
        update = pu.BuildUpdate(GE.id, "GE-Proton11-12")
        with (
            patch.object(self.window.tray, "isVisible", return_value=True),
            patch.object(self.window.tray, "showMessage") as message,
        ):
            notifier._finished(pu.UpdateCheckResult([update]))
        self.assertFalse(banner.isHidden())
        message.assert_called_once()
        self.assertIn("GE-Proton11-12", message.call_args.args[1])
        with patch("proton_launcher.ui.ProtonManagerDialog") as dialog:
            dialog.return_value.changed = False
            banner.show_action.trigger()
        self.assertEqual(dialog.call_args.kwargs["highlight"], [update])
        self.assertTrue(banner.isHidden())
        # The menu action passes a bool, which is not a highlight.
        with patch("proton_launcher.ui.ProtonManagerDialog") as dialog:
            dialog.return_value.changed = False
            self.window.open_proton_builds(False)
        self.assertIsNone(dialog.call_args.kwargs["highlight"])


class DialogHighlightTests(TempDir):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_highlighted_update_is_selected_with_its_variant(self):
        from proton_launcher.proton_manager_dialog import ProtonManagerDialog

        make_build(self.tools, "proton-cachyos-10.0-20250101-slr-x86_64_v3")
        update = pu.BuildUpdate(CACHYOS.id, "cachyos-11.0-20261015-slr", "x86_64")
        client = pb.ReleaseClient(FakeOpener(), self.tmp / "cache", token="")
        dialog = ProtonManagerDialog(
            client=client,
            cpu_flags=pb.read_cpu_flags(V3_CPUINFO),
            targets=[pb.InstallTarget("Native", self.steam)],
            auto_refresh=False,
            highlight=[update],
        )
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.variants[CACHYOS.id], "x86_64")
        self.assertEqual(dialog.variant_combo.currentData(), "x86_64")
        dialog.tabs.setCurrentIndex(1)
        feeds = all_feeds(json.loads(json.dumps(FIXTURES)))
        dialog._releases_loaded((feeds, {}))
        self.assertEqual(dialog.tabs.currentIndex(), 0)
        selection = dialog._selected_release()
        self.assertIsNotNone(selection)
        source, chosen, asset = selection
        self.assertEqual((source.id, chosen.tag), (CACHYOS.id, update.tag))
        self.assertEqual(asset.name, "proton-cachyos-11.0-20261015-slr-x86_64.tar.xz")
        self.assertTrue(dialog.install_button.isEnabled())
        self.assertEqual(dialog.highlight, [])
        # A later refresh keeps the user's own selection.
        dialog.release_tree.clearSelection()
        dialog._releases_loaded((feeds, {}))
        self.assertIsNone(dialog._selected_release())

    def test_unknown_highlight_is_ignored(self):
        from proton_launcher.proton_manager_dialog import ProtonManagerDialog

        client = pb.ReleaseClient(FakeOpener(), self.tmp / "cache", token="")
        dialog = ProtonManagerDialog(
            client=client,
            cpu_flags=frozenset(),
            targets=[],
            auto_refresh=False,
            highlight=[pu.BuildUpdate("nope", "x", "bogus")],
        )
        self.addCleanup(dialog.deleteLater)
        dialog._releases_loaded((all_feeds(), {}))
        self.assertIsNone(dialog._selected_release())
        self.assertEqual(dialog.variants[CACHYOS.id], "x86_64")


if __name__ == "__main__":
    unittest.main()
