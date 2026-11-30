# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from proton_launcher.external_games import (  # noqa: E402
    managed_prefix,
    managed_prefix_root,
)
from proton_launcher.external_library import AddGameDialog  # noqa: E402
from proton_launcher.models import GameSource, ProtonInstallation  # noqa: E402
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _fill_dialog(name: str, executable: Path, prefix: str = ""):
    def exec_(dialog: AddGameDialog) -> int:
        dialog.name_edit.setText(name)
        dialog.executable_edit.setText(str(executable))
        dialog.prefix_edit.setText(prefix)
        dialog.accept()
        return dialog.result()

    return exec_


class ExternalLibraryUiTests(unittest.TestCase):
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
                "XDG_CONFIG_HOME": str(self.tmp / ".config"),
                "XDG_DATA_HOME": str(self.tmp / ".local" / "share"),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        self.exe = _touch(self.tmp / "Games" / "Custom" / "Custom.exe")
        self.windows: list[MainWindow] = []

    def tearDown(self):
        for window in self.windows:
            window.external_library.pool.waitForDone(5000)
            window._force_quit = True
            window.close()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def make_window(self, store: ConfigStore | None = None) -> MainWindow:
        store = store or ConfigStore(self.tmp / "config.json")
        # No network: the Proton update check stays off in these tests.
        store.settings["check_proton_updates"] = False
        window = MainWindow(store)
        proton = _touch(self.tmp / "Proton" / "proton")
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        window.protons = [installation]
        window.default_proton = installation
        window.external_library.wait_for_scan()
        self.windows.append(window)
        return window

    def add_game(self, window: MainWindow, name: str = "My Game", prefix: str = ""):
        with patch.object(AddGameDialog, "exec", _fill_dialog(name, self.exe, prefix)):
            return window.external_library.add_game()

    def test_add_game_lists_and_saves_it(self):
        window = self.make_window()
        self.assertFalse(window.remove_game_action.isEnabled())
        game = self.add_game(window)
        self.assertIsNotNone(game)
        current = window.current_game()
        self.assertEqual(current.key, game.key)
        self.assertEqual(current.source, GameSource.CUSTOM)
        self.assertIn("My Game (Custom)", window.game_combo.currentText())
        self.assertEqual(window.exe_edit.text(), str(self.exe))
        self.assertEqual(
            current.default_prefix, managed_prefix(managed_prefix_root(), game.key)
        )
        # Saved in the new settings key and kept after a restart.
        saved = json.loads((self.tmp / "config.json").read_text())
        records = saved["settings"]["custom_games"]
        self.assertEqual(
            [(record["name"], record["executable"]) for record in records],
            [("My Game", str(self.exe))],
        )
        reopened = self.make_window(ConfigStore(self.tmp / "config.json"))
        self.assertEqual(reopened.current_game().key, game.key)

    def test_steam_only_controls_are_disabled(self):
        window = self.make_window()
        self.add_game(window)
        self.assertTrue(window.remove_game_action.isEnabled())
        self.assertFalse(window.steam_launch_checkbox.isEnabled())
        self.assertFalse(window.overlay_checkbox.isEnabled())
        self.assertFalse(window.copy_steam_options_action.isEnabled())
        self.assertFalse(window.protondb_button.isEnabled())
        self.assertFalse(window.skip_update_button.isEnabled())
        self.assertEqual(window.current_profile.overlay_app_id, "")
        window.online_fix_checkbox.setChecked(True)
        self.assertFalse(window.overlay_checkbox.isChecked())

    def test_add_game_with_prefix_and_rejects_wine_prefix(self):
        window = self.make_window()
        wine_prefix = self.tmp / "wine"
        _touch(wine_prefix / "system.reg")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertIsNone(self.add_game(window, prefix=str(wine_prefix)))
        warning.assert_called_once()
        self.assertEqual(window.store.settings["custom_games"], [])

        compat = self.tmp / "compat"
        game = self.add_game(window, prefix=str(compat))
        self.assertEqual(game.default_prefix, compat)
        self.assertEqual(window._prefix_for_game(game), compat)

    def test_remove_from_library(self):
        window = self.make_window()
        game = self.add_game(window)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.assertFalse(window.external_library.remove_current())
        self.assertEqual(len(window.store.settings["custom_games"]), 1)

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(window.external_library.remove_current())
        self.assertEqual(window.store.settings["custom_games"], [])
        self.assertNotIn(game.key, window.store.data["games"])
        self.assertEqual(window.game_combo.findData(game.key), -1)
        self.assertNotIn(game.key, {item.key for item in window.games})
        self.assertFalse(window.remove_game_action.isEnabled())
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertNotIn(game.key, saved["games"])

    def test_remove_is_only_for_added_games(self):
        bottle = self.tmp / ".local" / "share" / "bottles" / "bottles" / "B"
        program = _touch(bottle / "drive_c" / "game.exe")
        _touch(
            bottle / "bottle.yml",
            f"External_Programs:\n  p1:\n    name: Bottled\n    path: {program}\n",
        )
        window = self.make_window()
        index = window.game_combo.findData("bottles:B:p1")
        self.assertGreaterEqual(index, 0)
        window.game_combo.setCurrentIndex(index)
        self.assertEqual(window.current_game().label, "Bottled (Bottles)")
        self.assertFalse(window.remove_game_action.isEnabled())
        self.assertFalse(window.external_library.remove_current())
        self.assertFalse(window.steam_launch_checkbox.isEnabled())

    def test_scanned_game_is_selected_again_after_restart(self):
        bottle = self.tmp / ".local" / "share" / "bottles" / "bottles" / "B"
        program = _touch(bottle / "drive_c" / "game.exe")
        _touch(
            bottle / "bottle.yml",
            f"External_Programs:\n  p1:\n    name: Bottled\n    path: {program}\n",
        )
        store = ConfigStore(self.tmp / "config.json")
        store.data["last_game"] = "bottles:B:p1"
        window = self.make_window(store)
        self.assertEqual(window.current_game().key, "bottles:B:p1")
        self.assertEqual(window.exe_edit.text(), str(program))

    def test_command_line_finds_scanned_games(self):
        bottle = self.tmp / ".local" / "share" / "bottles" / "bottles" / "B"
        program = _touch(bottle / "drive_c" / "game.exe")
        _touch(
            bottle / "bottle.yml",
            f"External_Programs:\n  p1:\n    name: Bottled\n    path: {program}\n",
        )
        window = self.make_window()
        window.refresh()
        game, profile = window.select_game_and_profile("bottles:B:p1", "")
        self.assertEqual(game.name, "Bottled")
        self.assertEqual(profile.executable, str(program))

    def test_dialog_fills_name_from_executable(self):
        dialog = AddGameDialog()
        with patch(
            "proton_launcher.external_library.QFileDialog.getOpenFileName",
            return_value=(str(self.exe), ""),
        ):
            dialog.browse_executable()
        self.assertEqual(dialog.name_edit.text(), "Custom")
        self.assertEqual(dialog.executable_edit.text(), str(self.exe))
        dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
