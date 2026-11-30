# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QSplitter  # noqa: E402

from proton_launcher import __main__ as entry  # noqa: E402
from proton_launcher.cli import build_parser  # noqa: E402
from proton_launcher.couch_mode import (  # noqa: E402
    CouchModeController,
    CouchView,
    grid_move,
    library_order,
)
from proton_launcher.gamepad import GamepadMonitor, NavAction  # noqa: E402
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.sessions import SessionRecord  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402


def game(app_id: int, name: str) -> GameEntry:
    return GameEntry(GameSource.STEAM, app_id, name, Path("/s"), Path("/l"))


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.alpha, self.beta, self.gamma = (
            game(1, "Alpha"),
            game(2, "beta"),
            game(3, "Gamma"),
        )
        self.games = [self.gamma, self.beta, self.alpha]

    def names(self, games):
        return [item.name for item in games]

    def test_name_sort_puts_favourites_first(self):
        metadata = {self.gamma.key: {"favorite": True}}
        self.assertEqual(
            self.names(library_order(self.games, metadata)), ["Gamma", "Alpha", "beta"]
        )

    def test_hidden_games_are_left_out_unless_shown(self):
        metadata = {self.beta.key: {"hidden": True}}
        self.assertEqual(
            self.names(library_order(self.games, metadata)), ["Alpha", "Gamma"]
        )
        self.assertEqual(
            self.names(library_order(self.games, metadata, show_hidden=True)),
            ["Alpha", "beta", "Gamma"],
        )

    def test_recent_and_playtime_sorts(self):
        metadata = {
            self.alpha.key: {"last_played": 10, "playtime_seconds": 900},
            self.beta.key: {"last_played": 30, "playtime_seconds": 60},
            self.gamma.key: {"favorite": True},
        }
        self.assertEqual(
            self.names(library_order(self.games, metadata, "recent")),
            ["Gamma", "beta", "Alpha"],
        )
        self.assertEqual(
            self.names(library_order(self.games, metadata, "playtime")),
            ["Gamma", "Alpha", "beta"],
        )

    def test_grid_moves(self):
        # 7 tiles in rows of 3: 0 1 2 / 3 4 5 / 6
        self.assertEqual(grid_move(0, 7, 3, NavAction.LEFT), 0)
        self.assertEqual(grid_move(2, 7, 3, NavAction.RIGHT), 3)
        self.assertEqual(grid_move(6, 7, 3, NavAction.RIGHT), 6)
        self.assertEqual(grid_move(1, 7, 3, NavAction.UP), 1)
        self.assertEqual(grid_move(4, 7, 3, NavAction.UP), 1)
        self.assertEqual(grid_move(4, 7, 3, NavAction.DOWN), 6)
        self.assertEqual(grid_move(5, 7, 3, NavAction.DOWN), 6)
        self.assertEqual(grid_move(6, 7, 3, NavAction.DOWN), 6)
        self.assertEqual(grid_move(0, 0, 3, NavAction.DOWN), -1)


class CliTests(unittest.TestCase):
    def test_couch_flag_parses(self):
        self.assertTrue(build_parser().parse_args(["--couch"]).couch)
        self.assertFalse(build_parser().parse_args([]).couch)

    def test_couch_rejects_launch_and_hidden(self):
        for arguments in (["--couch", "--launch", "x"], ["--couch", "--hidden"]):
            with (
                patch("sys.stderr"),
                patch.object(entry, "QApplication") as application,
                self.assertRaises(SystemExit),
            ):
                entry.main(arguments)
            application.assert_not_called()

    def test_couch_flag_is_forwarded_to_a_running_instance(self):
        lock = MagicMock()
        lock.acquire.return_value = False
        with (
            patch.object(entry, "QApplication"),
            patch("proton_launcher.instance.InstanceLock", return_value=lock),
            patch(
                "proton_launcher.instance.forward_request",
                return_value={"ok": True, "message": "Couch mode"},
            ) as forward,
        ):
            self.assertEqual(entry.main(["--couch"]), 0)
        request = forward.call_args.args[0]
        self.assertTrue(request["couch"])
        self.assertEqual(request["launch"], "")


class CouchModeUiTests(unittest.TestCase):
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
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        steam = self.tmp / "Steam"
        library = self.tmp / "Library"
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        self.games = []
        for app_id, name in ((42, "Alpha"), (43, "Bravo"), (44, "Charlie")):
            executable = library / name / "Game.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            self.games.append(
                GameEntry(
                    GameSource.SHORTCUT,
                    app_id,
                    name,
                    steam,
                    library,
                    shortcut_exe=str(executable),
                )
            )
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        self.window.games = list(self.games)
        self.window.protons = [installation]
        self.window.default_proton = installation
        self.window._populate_game_combo(self.games[0].key)
        self.window.game_changed()
        self.controller = CouchModeController(
            self.window,
            GamepadMonitor(dev_root=self.tmp / "dev", sys_root=self.tmp / "sys"),
        )
        self.controller.input_allowed = lambda: True
        self.window.couch_mode = self.controller

    def tearDown(self):
        self.controller.exit()
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def enter(self) -> CouchView:
        self.window.enter_couch_mode()
        self.assertTrue(self.window.couch_mode_active())
        return self.controller.view

    def focused_name(self, view: CouchView) -> str:
        return view.focused_game().name

    def test_entering_and_leaving_swaps_the_central_widget(self):
        editor = self.window.centralWidget()
        view = self.enter()
        self.assertIs(self.window.centralWidget(), view)
        self.assertTrue(self.window.menuBar().isHidden())
        self.assertTrue(self.window.isFullScreen())
        QTest.keyClick(view, Qt.Key_Escape)
        self.assertFalse(self.window.couch_mode_active())
        self.assertIs(self.window.centralWidget(), editor)
        self.assertIsInstance(editor, QSplitter)
        self.assertFalse(self.window.menuBar().isHidden())
        self.assertFalse(self.window.isFullScreen())

    def test_keyboard_navigation_and_enter_launch(self):
        view = self.enter()
        self.assertEqual(self.focused_name(view), "Alpha")
        QTest.keyClick(view, Qt.Key_Right)
        QTest.keyClick(view, Qt.Key_Right)
        QTest.keyClick(view, Qt.Key_Left)
        self.assertEqual(self.focused_name(view), "Bravo")
        self.assertIn("Bravo", view.name_label.text())
        self.assertIn("Not played", view.playtime_label.text())
        self.assertEqual(view.profile_label.text(), "Profile: Default")
        with patch.object(self.window, "launch", return_value=True) as launch:
            QTest.keyClick(view, Qt.Key_Return)
        launch.assert_called_once_with()
        self.assertEqual(self.window.current_game().name, "Bravo")
        self.assertEqual(view.launched_key, self.games[1].key)
        self.assertTrue(self.window.couch_mode_active())

    def test_tiles_follow_favourites_and_hide_hidden_games(self):
        store = self.window.store
        store.game_data(self.games[2].key)["favorite"] = True
        store.game_data(self.games[1].key)["hidden"] = True
        view = self.enter()
        self.assertEqual([item.name for item in view.games], ["Charlie", "Alpha"])
        self.assertEqual(view.grid.favourites, {self.games[2].key})

    def test_profile_picker_choice_is_used_for_the_launch(self):
        key = self.games[0].key
        self.window.store.put_profile(
            LaunchProfile("alt", "Windowed", key, executable="x.exe")
        )
        self.window.store.game_data(key)["last_profile_id"] = "default"
        view = self.enter()
        QTest.keyClick(view, Qt.Key_Tab)
        self.assertTrue(view.menu.opened)
        self.assertEqual(view.menu.title.text(), "Profile for Alpha")
        QTest.keyClick(view, Qt.Key_Down)
        QTest.keyClick(view, Qt.Key_Return)
        self.assertFalse(view.menu.opened)
        self.assertEqual(view.profile_label.text(), "Profile: Windowed")
        with patch.object(self.window, "launch", return_value=True):
            QTest.keyClick(view, Qt.Key_Return)
        self.assertEqual(self.window.current_profile.id, "alt")

    def test_running_state_and_focus_return_when_the_game_ends(self):
        view = self.enter()
        target = self.games[2]
        with patch.object(self.window, "launch", return_value=True):
            view.grid.focus_index = 2
            view.handle_action(NavAction.ACCEPT)
        self.window.active_sessions = [
            SessionRecord("s", "primary", target.key, target.name, "/p", "systemd")
        ]
        view.sync()
        self.assertEqual(view.state_label.text(), "● Starting…")
        view.grid.focus_index = 0
        view._focus_changed()
        with patch.object(self.window, "launch") as launch:
            view.grid.focus_index = 2
            view.handle_action(NavAction.ACCEPT)
        launch.assert_not_called()
        self.assertIn("already running", view.message_label.text())

        view.grid.focus_index = 0
        finished = []
        view.game_finished.connect(finished.append)
        self.window.active_sessions = []
        view.sync()
        self.assertEqual(finished, [target.key])
        self.assertEqual(view.focused_game().key, target.key)
        self.assertEqual(view.state_label.text(), "Ready")

    def test_gamepad_navigates_and_back_opens_the_menu(self):
        view = self.enter()
        self.controller.gamepad_action("right", "/dev/input/event5")
        self.assertEqual(self.focused_name(view), "Bravo")
        self.controller.gamepad_action("back", "/dev/input/event5")
        self.assertTrue(view.menu.opened)
        self.assertTrue(self.window.couch_mode_active())
        labels = [label.text() for label in view.menu.labels]
        self.assertEqual(labels, ["Resume", "Exit couch mode", "Quit Proton Launcher"])
        self.controller.gamepad_action("down", "/dev/input/event5")
        self.controller.gamepad_action("accept", "/dev/input/event5")
        self.assertFalse(self.window.couch_mode_active())

    def test_start_menu_stops_the_running_game(self):
        view = self.enter()
        target = self.games[0]
        self.window.active_sessions = [
            SessionRecord(
                "s",
                "primary",
                target.key,
                target.name,
                "/p",
                "systemd",
                phase="running",
            )
        ]
        view.sync()
        self.assertEqual(view.state_label.text(), "● Running")
        self.controller.gamepad_action("menu", "/dev/input/event5")
        self.assertEqual(view.menu.labels[1].text(), "Stop Alpha")
        with patch.object(self.window, "stop_game_sessions") as stop:
            self.controller.gamepad_action("down", "/dev/input/event5")
            self.controller.gamepad_action("accept", "/dev/input/event5")
        stop.assert_called_once_with(target.key)

    def test_one_press_reported_by_keyboard_and_pad_moves_once(self):
        view = self.enter()
        now = [100.0]
        self.controller.clock = lambda: now[0]
        QTest.keyClick(view, Qt.Key_Right)
        now[0] += 0.02
        self.controller.gamepad_action("right", "/dev/input/event5")
        self.assertEqual(self.focused_name(view), "Bravo")
        now[0] += 0.5
        self.controller.gamepad_action("right", "/dev/input/event5")
        self.assertEqual(self.focused_name(view), "Charlie")

    def test_gamepad_is_ignored_while_another_application_has_focus(self):
        view = self.enter()
        self.controller.input_allowed = lambda: False
        self.controller.gamepad_action("right", "/dev/input/event5")
        self.assertEqual(self.focused_name(view), "Alpha")

    def test_gamepad_answers_a_modal_dialog(self):
        self.enter()
        box = QMessageBox(
            QMessageBox.Question,
            "Unsaved profile",
            "Save?",
            QMessageBox.Save | QMessageBox.Cancel,
            self.window,
        )
        box.setDefaultButton(QMessageBox.Save)
        box.setWindowModality(Qt.ApplicationModal)
        box.show()
        self.app.processEvents()
        self.assertIs(QApplication.activeModalWidget(), box)
        self.controller.gamepad_action("back", "/dev/input/event5")
        self.app.processEvents()
        self.assertFalse(box.isVisible())
        self.assertEqual(box.result(), QMessageBox.Cancel)
        self.assertEqual(self.focused_name(self.controller.view), "Alpha")

    def test_instance_request_enters_couch_mode(self):
        replies = []
        self.window.handle_instance_request(
            {"couch": True, "show": True}, replies.append
        )
        self.assertEqual(replies, [{"ok": True, "message": "Couch mode"}])
        deadline = time.monotonic() + 2
        while not self.window.couch_mode_active() and time.monotonic() < deadline:
            self.app.processEvents()
        self.assertTrue(self.window.couch_mode_active())

    def test_auto_hide_after_launch_is_skipped_in_couch_mode(self):
        self.window.store.settings["auto_hide_after_launch"] = True
        view = self.enter()
        record = SessionRecord(
            "s", "primary", self.games[0].key, "Alpha", "/p", "process-group"
        )
        with (
            patch.object(self.window.sessions, "start", return_value=record),
            patch.object(self.window.sessions, "active", return_value=[record]),
            patch(
                "proton_launcher.ui.QSystemTrayIcon.isSystemTrayAvailable",
                return_value=True,
            ),
        ):
            view.handle_action(NavAction.ACCEPT)
        self.assertTrue(self.window.isVisible())
        self.assertEqual(view.launched_key, self.games[0].key)


if __name__ == "__main__":
    unittest.main()
