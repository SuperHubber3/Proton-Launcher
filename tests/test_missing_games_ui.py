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

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QFileDialog,
    QMenu,
    QMessageBox,
)

from proton_launcher.external_games import (  # noqa: E402
    external_key,
    managed_prefix,
    managed_prefix_root,
)
from proton_launcher.missing_games import (  # noqa: E402
    DISMISSED_KEY,
    MissingKind,
    MountTable,
)
from proton_launcher.missing_games_dialog import (  # noqa: E402
    DeleteLeftoversDialog,
    MissingGamesDialog,
)
from proton_launcher.models import (  # noqa: E402
    DiscoveryIssue,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _prefix(path: Path) -> Path:
    (path / "pfx" / "drive_c").mkdir(parents=True, exist_ok=True)
    _touch(path / "version", "GE-Proton10-1\n")
    return path


def _game_data(key: str, executable: str, **metadata) -> dict:
    profiles = {
        "default": LaunchProfile("default", "Default", key, executable=executable),
        "modded": LaunchProfile("modded", "Modded", key, executable=executable),
    }
    data = {
        "prefix_override": "",
        "last_profile_id": "default",
        "profiles": {pid: item.to_dict() for pid, item in profiles.items()},
        "launch_count": 1,
        "last_played": 1_700_000_000,
    }
    data.update(metadata)
    return data


class MissingGamesUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name).resolve()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_CONFIG_HOME": str(self.tmp / ".config"),
                "XDG_DATA_HOME": str(self.tmp / ".local" / "share"),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        self.windows: list[MainWindow] = []
        self.old_exe = str(self.tmp / "Games" / "Custom" / "Custom.exe")
        self.custom_key = "custom:abc"
        self.removed_exe = str(self.tmp / "Removed" / "game.exe")
        # No test may block on a modal message box.
        self.boxes = [
            patch.object(QMessageBox, name, return_value=value)
            for name, value in (
                ("information", QMessageBox.Ok),
                ("warning", QMessageBox.Ok),
                ("question", QMessageBox.No),
            )
        ]
        for box in self.boxes:
            box.start()

    def tearDown(self):
        for window in self.windows:
            window.external_library.pool.waitForDone(5000)
            window._force_quit = True
            window.close()
        self.settle()
        for box in self.boxes:
            box.stop()
        self.environment.stop()
        self.directory.cleanup()

    def settle(self, condition=lambda: True, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            QThreadPool.globalInstance().waitForDone(50)
            self.app.processEvents()
            if condition() or time.monotonic() > deadline:
                break
        self.app.processEvents()

    def store(self, custom_exe: str | None = None) -> ConfigStore:
        store = ConfigStore(self.tmp / "config.json")
        store.settings["check_proton_updates"] = False
        exe = custom_exe or self.old_exe
        store.settings["custom_games"] = [
            {"id": "abc", "name": "Custom", "executable": exe, "prefix": ""}
        ]
        store.data["games"][self.custom_key] = _game_data(self.custom_key, exe)
        store.save()
        return store

    def make_window(self, store: ConfigStore) -> MainWindow:
        window = MainWindow(store)
        window.missing_games.timer.stop()
        window.missing_games.mounts = MountTable(media_roots=(self.tmp / "media",))
        proton = _touch(self.tmp / "Proton" / "proton")
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        window.protons = [installation]
        window.default_proton = installation
        window.external_library.wait_for_scan()
        self.windows.append(window)
        return window

    def run_check(self, window: MainWindow) -> list:
        checker = window.missing_games
        checker.start(False)
        self.settle(lambda: not checker.is_busy())
        return checker.found

    # Notice -----------------------------------------------------------------

    def test_startup_check_shows_one_notice(self):
        store = self.store()
        lutris = external_key(GameSource.LUTRIS, "gone")
        store.data["games"][lutris] = _game_data(lutris, self.removed_exe)
        store.save()
        window = self.make_window(store)
        banner = window.missing_games.banner
        self.assertFalse(banner.isVisibleTo(window))
        found = self.run_check(window)
        self.assertEqual(
            sorted(item.key for item in found), sorted([self.custom_key, lutris])
        )
        self.assertTrue(banner.isVisibleTo(window))
        self.assertEqual(banner.label.text(), "2 games can't be found.")
        banner.dismiss_action.trigger()
        self.assertFalse(banner.isVisibleTo(window))
        # Names of listed games are kept for when they are gone.
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertEqual(saved["games"][self.custom_key]["name"], "Custom")

    def test_setting_turns_the_startup_check_off(self):
        store = self.store()
        store.settings["check_missing_games"] = False
        window = self.make_window(store)
        window.missing_games.schedule(0)
        self.assertFalse(window.missing_games.timer.isActive())
        store.settings["check_missing_games"] = True
        window.missing_games.schedule(10_000)
        self.assertTrue(window.missing_games.timer.isActive())

    def test_waits_for_the_launcher_scan(self):
        store = self.store(custom_exe=str(_touch(self.tmp / "ok" / "Ok.exe")))
        lutris = external_key(GameSource.LUTRIS, "gone")
        store.data["games"][lutris] = _game_data(lutris, self.removed_exe)
        store.save()
        window = self.make_window(store)
        checker = window.missing_games
        with patch.object(window.external_library, "scan_pending", return_value=True):
            checker.start(False)
        self.assertTrue(checker.waiting_for_scan)
        self.assertIsNone(checker.task)
        # A scan that could not read Lutris must not make its games missing.
        issue = DiscoveryIssue(Path(), "Game import failed: boom")
        window.external_library.scanApplied.emit([issue])
        self.settle(lambda: not checker.is_busy())
        self.assertEqual(checker.found, [])
        self.assertFalse(checker.banner.isVisibleTo(window))
        window.external_library.scanApplied.emit([])
        self.assertEqual([item.key for item in self.run_check(window)], [lutris])

    def test_tools_menu_check_reports_all_found(self):
        store = self.store(custom_exe=str(_touch(self.tmp / "ok" / "Ok.exe")))
        window = self.make_window(store)
        actions = [
            action.text()
            for menu in window.menuBar().findChildren(QMenu)
            for action in menu.actions()
        ]
        self.assertIn("Check for missing games…", actions)
        with patch.object(QMessageBox, "information") as information:
            window.missing_games.check_now()
            self.settle(lambda: information.called)
        information.assert_called_once()
        self.assertEqual(window.status.text(), "All games were found")

    # Review dialog ----------------------------------------------------------

    def open_review(self, window: MainWindow, action) -> MissingGamesDialog:
        result: dict = {}

        def exec_(dialog: MissingGamesDialog) -> int:
            result["dialog"] = dialog
            self.settle(lambda: dialog.task is None)
            action(dialog)
            return QDialog.Rejected

        with patch.object(MissingGamesDialog, "exec", exec_):
            window.missing_games.check_now()
            self.settle(lambda: "dialog" in result)
        return result["dialog"]

    def test_review_lists_games_with_prefix_size(self):
        store = self.store()
        prefix = _prefix(managed_prefix(managed_prefix_root(), self.custom_key))
        _touch(prefix / "pfx" / "drive_c" / "big.bin", "x" * 50_000)
        window = self.make_window(store)
        seen: dict = {}

        def inspect(dialog: MissingGamesDialog) -> None:
            row = dialog.rows[self.custom_key]
            seen["texts"] = [row.text(column) for column in range(6)]
            seen["buttons"] = [b.isEnabled() for b in dialog.buttons[self.custom_key]]

        self.open_review(window, inspect)
        name, problem, missing, played, prefix_text, size = seen["texts"]
        self.assertEqual((name, problem), ("Custom", "Game missing"))
        self.assertEqual(missing, self.old_exe)
        self.assertNotEqual(played, "Never")
        self.assertEqual(prefix_text, str(prefix))
        self.assertTrue(size.endswith(("KiB", "KB", "MiB")), size)
        self.assertEqual(seen["buttons"], [True, True, True])

    def test_find_new_executable_updates_custom_game_and_profiles(self):
        store = self.store()
        window = self.make_window(store)
        new = _touch(self.tmp / "Moved" / "Custom.exe")

        def find(dialog: MissingGamesDialog) -> None:
            with patch.object(
                QFileDialog, "getOpenFileName", return_value=(str(new), "")
            ) as picker:
                self.assertTrue(dialog.find_executable(self.custom_key))
            # The picker starts near the old location.
            self.assertEqual(picker.call_args.args[2], str(self.tmp))
            self.assertNotIn(self.custom_key, dialog.items)

        self.open_review(window, find)
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertEqual(saved["settings"]["custom_games"][0]["executable"], str(new))
        profiles = saved["games"][self.custom_key]["profiles"]
        self.assertEqual({item["executable"] for item in profiles.values()}, {str(new)})
        self.assertEqual(window.current_game().default_executable, str(new))
        self.assertEqual(window.exe_edit.text(), str(new))
        self.assertEqual(self.run_check(window), [])

    def test_listed_game_with_missing_executable_cannot_delete(self):
        store = self.store(custom_exe=str(_touch(self.tmp / "ok" / "Ok.exe")))
        window = self.make_window(store)
        # A listed game whose profile points at a file that is gone.
        data = store.data["games"][self.custom_key]
        data["profiles"]["modded"]["executable"] = str(self.tmp / "old" / "x.exe")
        seen: dict = {}

        def inspect(dialog: MissingGamesDialog) -> None:
            item = dialog.items[self.custom_key]
            seen["kind"] = item.kind
            seen["delete"] = dialog.buttons[self.custom_key][1].isEnabled()
            with patch.object(QMessageBox, "information"):
                seen["refused"] = not dialog.delete_leftovers(self.custom_key)

        self.open_review(window, inspect)
        self.assertEqual(
            seen, {"kind": MissingKind.EXECUTABLE, "delete": False, "refused": True}
        )

    def test_ignore_until_the_problem_changes(self):
        store = self.store()
        window = self.make_window(store)
        self.open_review(window, lambda dialog: dialog.ignore(self.custom_key))
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertIn(self.custom_key, saved["settings"][DISMISSED_KEY])
        self.run_check(window)
        self.assertFalse(window.missing_games.banner.isVisibleTo(window))
        # The on-demand check still lists it.
        self.assertEqual(len(window.missing_games.found), 1)
        # A different missing executable is reported again.
        other = str(self.tmp / "Elsewhere" / "Custom.exe")
        store.settings["custom_games"][0]["executable"] = other
        for game in window.games:
            if game.key == self.custom_key:
                game.default_executable = other
        self.run_check(window)
        self.assertTrue(window.missing_games.banner.isVisibleTo(window))

    def test_delete_leftovers_of_an_uninstalled_game(self):
        store = self.store(custom_exe=str(_touch(self.tmp / "ok" / "Ok.exe")))
        lutris = external_key(GameSource.LUTRIS, "gone")
        store.data["games"][lutris] = _game_data(lutris, self.removed_exe)
        store.save()
        prefix = _prefix(managed_prefix(managed_prefix_root(), lutris))
        window = self.make_window(store)
        shown: dict = {}

        def confirm(dialog: DeleteLeftoversDialog) -> int:
            shown["boxes"] = [
                (box.text(), box.isChecked()) for box, _ in dialog.prefix_boxes
            ]
            shown["forget_default"] = dialog.forget_box.isChecked()
            dialog.forget_box.setChecked(True)
            return QDialog.Accepted

        def delete(dialog: MissingGamesDialog) -> None:
            with patch.object(DeleteLeftoversDialog, "exec", confirm):
                self.assertTrue(dialog.delete_leftovers(lutris))
                self.settle(lambda: lutris not in dialog.items)

        self.open_review(window, delete)
        self.assertFalse(prefix.exists())
        self.assertFalse(shown["forget_default"])
        [(text, checked)] = shown["boxes"]
        self.assertIn(str(prefix), text)
        self.assertTrue(checked)
        self.assertNotIn(lutris, store.data["games"])
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertNotIn(lutris, saved["games"])

    def test_unlisted_game_can_become_a_custom_game(self):
        store = self.store(custom_exe=str(_touch(self.tmp / "ok" / "Ok.exe")))
        steam_key = f"steam:{self.tmp / 'Steam'}:4242"
        store.data["games"][steam_key] = _game_data(
            steam_key, self.removed_exe, name="Old Steam Game"
        )
        store.save()
        window = self.make_window(store)
        new = _touch(self.tmp / "Portable" / "Game.exe")

        def adopt(dialog: MissingGamesDialog) -> None:
            with (
                patch.object(
                    QFileDialog, "getOpenFileName", return_value=(str(new), "")
                ),
                patch.object(
                    QMessageBox, "question", return_value=QMessageBox.Yes
                ) as question,
            ):
                self.assertTrue(dialog.find_executable(steam_key))
            self.assertIn("Steam no longer lists", question.call_args.args[2])

        self.open_review(window, adopt)
        self.assertNotIn(steam_key, store.data["games"])
        added = [game for game in window.games if game.name == "Old Steam Game"]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0].source, GameSource.CUSTOM)
        data = store.data["games"][added[0].key]
        self.assertEqual(data["launch_count"], 1)
        self.assertEqual(
            {item["executable"] for item in data["profiles"].values()}, {str(new)}
        )


if __name__ == "__main__":
    unittest.main()
