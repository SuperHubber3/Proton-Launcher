# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import functools
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.protondb_reports import (  # noqa: E402
    FetchError,
    ProtonDBHints,
    ReportCache,
    Summary,
    load_hints,
    parse_reports,
)
from proton_launcher.protondb_tips_dialog import ProtonDBTipsDialog  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402
from tests.test_protondb_reports import (  # noqa: E402
    APP_ID,
    REPORT_PAGE,
    _bytes,
    _fetcher,
    _summary_url,
)

SUMMARY = Summary("Gold", "Platinum", "Platinum", "Strong", 0.77, 2803)


def _canned_hints(app_id: int = APP_ID) -> ProtonDBHints:
    page = parse_reports(_bytes(REPORT_PAGE))
    return ProtonDBHints(app_id, SUMMARY, page.reports, page.total, 1_790_000_000.0)


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        self.pool = QThreadPool()

    def tearDown(self):
        self.pool.waitForDone(5000)
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def wait_loaded(self, dialog: ProtonDBTipsDialog) -> None:
        self.assertTrue(dialog.pool.waitForDone(5000))
        for _ in range(50):
            self.app.processEvents()
            if dialog.hints is not None:
                return
        self.fail("ProtonDB hints were not delivered")


class TipsDialogTests(_Base):
    def make_dialog(self, loader, installations=()):
        dialog = ProtonDBTipsDialog(
            "Example", APP_ID, list(installations), loader=loader, pool=self.pool
        )
        self.addCleanup(dialog.deleteLater)
        self.wait_loaded(dialog)
        return dialog

    def test_shows_summary_reports_and_mapping(self):
        proton = ProtonInstallation(
            "GE-Proton9-20",
            self.tmp / "ge" / "proton",
            self.tmp / "ge",
            "test",
            "GE-Proton9-20",
        )
        dialog = self.make_dialog(
            lambda app_id, refresh=False: _canned_hints(app_id), [proton]
        )
        summary = dialog.summary_label.text()
        for text in ("Rating: Gold", "Trending: Platinum", "Confidence: Strong"):
            self.assertIn(text, summary)
        self.assertIn("2,803 reports", summary)
        self.assertIn("3 newest of 2,803", dialog.status_label.text())
        self.assertEqual(dialog.report_list.topLevelItemCount(), 3)
        first = dialog.report_list.topLevelItem(0)
        self.assertEqual(first.text(1), "Works")
        self.assertEqual(first.text(2), "GE-Proton9-20")

        details = dialog.details.toPlainText()
        self.assertIn("Proton: GE-Proton9-20", details)
        self.assertIn("PROTON_ENABLE_NVAPI=1 → Force NVAPI", details)
        self.assertIn("gamemoderun → GameMode", details)
        self.assertIn("The reporter also used Winetricks", details)
        self.assertIn("Runs well.", details)
        self.assertTrue(dialog.create_button.isEnabled())

        dialog.settings_only.setChecked(True)
        self.assertEqual(dialog.report_list.topLevelItemCount(), 2)

    def test_create_profile_asks_for_a_name_and_accepts(self):
        dialog = self.make_dialog(lambda app_id, refresh=False: _canned_hints(app_id))
        with patch(
            "proton_launcher.protondb_tips_dialog.QInputDialog.getText",
            return_value=("  Tuned  ", True),
        ) as get_text:
            dialog.create_button.click()
        self.assertIn("GE-Proton9-20", get_text.call_args.kwargs["text"])
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.profile_name, "Tuned")
        self.assertEqual(dialog.chosen_report.id, "newer")

    def test_failed_reports_still_show_summary_and_link(self):
        def loader(app_id, refresh=False):
            return ProtonDBHints(
                app_id, SUMMARY, reports_error="Reports could not be loaded: HTTP 500"
            )

        dialog = self.make_dialog(loader)
        self.assertIn("Rating: Gold", dialog.summary_label.text())
        self.assertIn("could not be loaded", dialog.status_label.text())
        self.assertIn("Open on ProtonDB", dialog.status_label.text())
        self.assertEqual(dialog.report_list.topLevelItemCount(), 0)
        self.assertFalse(dialog.create_button.isEnabled())
        with patch(
            "proton_launcher.protondb_tips_dialog.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            dialog.open_button.click()
        self.assertEqual(
            open_url.call_args.args[0].toString(),
            f"https://www.protondb.com/app/{APP_ID}",
        )

    def test_loader_exception_is_shown(self):
        def loader(app_id, refresh=False):
            raise RuntimeError("boom")

        dialog = self.make_dialog(loader)
        self.assertIn("boom", dialog.status_label.text())
        self.assertIn("no rating", dialog.summary_label.text())

    def test_network_is_mocked_through_the_real_loader(self):
        cache = ReportCache(self.tmp / "reports.json")
        fetcher = _fetcher()
        dialog = self.make_dialog(
            functools.partial(load_hints, fetch=fetcher, cache=cache)
        )
        self.assertEqual(dialog.report_list.topLevelItemCount(), 3)
        self.assertIn(_summary_url(), fetcher.calls)

        # Refresh goes back to the (mocked) network even though the cache is
        # fresh, and an outage then falls back to the saved reports.
        fetcher.responses = {_summary_url(): FetchError("offline")}
        dialog.hints = None
        dialog.refresh_button.click()
        self.wait_loaded(dialog)
        self.assertEqual(dialog.report_list.topLevelItemCount(), 3)
        self.assertIn("Showing reports saved on", dialog.status_label.text())


class MainWindowTipsTests(_Base):
    def setUp(self):
        super().setUp()
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        steam = self.tmp / "Steam"
        library = self.tmp / "Library"
        executable = library / "steamapps" / "common" / "Game" / "Game.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        proton = self.tmp / "GE-Proton9-20" / "proton"
        proton.parent.mkdir()
        proton.touch()
        self.installation = ProtonInstallation(
            "GE-Proton9-20", proton, proton.parent, "test", "GE-Proton9-20"
        )
        self.shortcut = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Shortcut",
            steam,
            library,
            shortcut_exe=str(self.tmp / "Shortcut" / "x.exe"),
        )
        self.steam_game = GameEntry(
            GameSource.STEAM,
            APP_ID,
            "Steam Game",
            steam,
            library,
            default_executable=str(executable),
        )
        # A cached rating keeps the window from requesting one.
        self.window.protondb_cache[APP_ID] = "Gold"
        self.window.games = [self.shortcut, self.steam_game]
        self.window.protons = [self.installation]
        self.window.default_proton = self.installation
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        for game in self.window.games:
            self.window.game_combo.addItem(game.label, game.key)
        self.window.game_combo.blockSignals(False)
        self.select(0)

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        super().tearDown()

    def select(self, index: int) -> None:
        self.window.game_combo.setCurrentIndex(index)
        self.window.game_changed()

    def test_action_needs_a_protondb_app_id(self):
        self.assertEqual(self.window.protondb_tips_action.text(), "ProtonDB tips…")
        self.assertFalse(self.window.protondb_tips_action.isEnabled())
        self.assertFalse(self.window.protondb_tips_button.isEnabled())
        self.select(1)
        self.assertTrue(self.window.protondb_tips_action.isEnabled())
        self.assertTrue(self.window.protondb_tips_button.isEnabled())

    def test_creating_a_profile_from_a_report_adds_and_selects_it(self):
        self.select(1)
        before = {
            profile.id for profile in self.window.store.profiles(self.steam_game.key)
        }
        test = self

        def fake_exec(dialog):
            test.wait_loaded(dialog)
            with patch(
                "proton_launcher.protondb_tips_dialog.QInputDialog.getText",
                return_value=("Default", True),
            ):
                dialog.create_profile()
            return dialog.result()

        factory = functools.partial(
            ProtonDBTipsDialog,
            loader=lambda app_id, refresh=False: _canned_hints(app_id),
            pool=self.pool,
        )
        with (
            patch("proton_launcher.ui.ProtonDBTipsDialog", factory),
            patch.object(ProtonDBTipsDialog, "exec", fake_exec),
            patch.object(QMessageBox, "information") as information,
        ):
            self.window.protondb_tips_action.trigger()

        profiles = self.window.store.profiles(self.steam_game.key)
        created = [profile for profile in profiles if profile.id not in before]
        self.assertEqual(len(created), 1)
        profile = created[0]
        # "Default" exists already, so the name gets a number, and the
        # existing Default profile is untouched.
        self.assertEqual(profile.name, "Default (2)")
        self.assertEqual(profile.proton_path, str(self.installation.launcher))
        self.assertTrue(profile.force_nvapi)
        self.assertTrue(profile.enable_gamemode)
        self.assertEqual(profile.arguments, "-skipintro")
        self.assertEqual(profile.executable, self.steam_game.default_executable)
        self.assertEqual(self.window.current_profile.id, profile.id)
        self.assertEqual(self.window.profile_combo.currentData(), profile.id)
        message = information.call_args.args[2]
        self.assertIn("Applied:", message)
        self.assertIn("The reporter also used Winetricks", message)


if __name__ == "__main__":
    unittest.main()
