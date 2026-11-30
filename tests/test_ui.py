# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import vdf

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QMessageBox,
    QToolBar,
)

from proton_launcher.models import (
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
    SteamLaunchOption,
)  # noqa: E402
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.protondb import protondb_app_id  # noqa: E402
from proton_launcher.runtime_options_dialog import RuntimeOptionsDialog  # noqa: E402
from proton_launcher.sessions import SessionKind, SessionRecord  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402


class UiTests(unittest.TestCase):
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
        executable = library / "steamapps" / "common" / "Game" / "Game.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            steam,
            library,
            shortcut_exe=str(executable),
        )
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        self.window.games = [game]
        self.window.protons = [installation]
        self.window.default_proton = installation
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(game.label, game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        # Notices queued with QTimer.singleShot (such as the "Cannot launch"
        # box for a failed forwarded launch) open during the processEvents
        # above. Close them so they can't take input in later test files.
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QDialog) and widget.isVisible():
                widget.close()
                widget.deleteLater()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def test_toolbar_is_not_movable(self):
        self.assertFalse(self.window.findChild(QToolBar).isMovable())
        self.assertEqual(self.window.open_prefix_action.text(), "Open prefix")
        self.assertEqual(self.window.delete_prefix_action.text(), "Delete prefix…")

    def test_open_prefix_uses_desktop_file_manager(self):
        prefix = self.window.current_game().default_prefix
        prefix.mkdir(parents=True)
        with patch(
            "proton_launcher.ui.QDesktopServices.openUrl", return_value=True
        ) as open_url:
            self.window.open_prefix()
        self.assertEqual(open_url.call_count, 1)
        self.assertEqual(open_url.call_args.args[0].toLocalFile(), str(prefix))

    def test_delete_prefix_requires_confirmation(self):
        prefix = self.window.current_game().default_prefix
        prefix.mkdir(parents=True)
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No):
            with patch("proton_launcher.ui.subprocess.run") as run:
                self.window.delete_prefix()
        run.assert_not_called()
        self.assertTrue(prefix.exists())

    def test_requested_labels_and_default_profile(self):
        self.assertEqual(
            self.window.online_fix_checkbox.text(), "Apply online-fix overrides"
        )
        self.assertEqual(self.window.wemod_checkbox.text(), "Launch with WeMod")
        self.assertEqual(self.window.launch_wemod_button.text(), "Launch WeMod")
        self.assertEqual(self.window.profile_combo.itemText(0), "Default")
        self.assertFalse(self.window.delete_button.isEnabled())
        self.assertEqual(self.window.protondb_button.text(), "ProtonDB")
        self.assertFalse(self.window.protondb_button.isEnabled())
        self.assertFalse(self.window.skip_update_button.isEnabled())
        self.assertFalse(hasattr(self.window, "console_game_label"))
        self.assertGreaterEqual(
            self.window.proton_combo.findData("__native__"),
            0,
        )

    def test_native_runtime_selection_is_saved_and_disables_wine_options(self):
        self.window.proton_combo.setCurrentIndex(
            self.window.proton_combo.findData("__native__")
        )

        profile = self.window._profile_from_ui()

        self.assertTrue(profile.use_native_runtime)
        self.assertFalse(profile.use_default_proton)
        self.assertEqual(profile.proton_path, "")

        self.window._autosave_default()
        loaded = ConfigStore(self.tmp / "config.json")
        saved = next(
            item
            for item in loaded.profiles(self.window.current_game().key)
            if item.id == "default"
        )
        self.assertTrue(saved.use_native_runtime)
        self.assertFalse(saved.use_default_proton)
        self.assertEqual(saved.proton_path, "")
        self.assertFalse(self.window.admin_checkbox.isEnabled())
        self.assertFalse(self.window.steam_launch_checkbox.isEnabled())
        self.assertFalse(self.window.steam_launch_checkbox.isChecked())
        self.assertFalse(self.window.online_fix_checkbox.isEnabled())
        self.assertFalse(self.window.wemod_checkbox.isEnabled())
        self.assertFalse(self.window.wayland_checkbox.isEnabled())
        self.assertIn("directly", self.window.proton_combo.toolTip())

        dialog = RuntimeOptionsDialog(profile)
        self.assertFalse(dialog.force_nvapi.isEnabled())
        self.assertFalse(dialog.raw_input.isEnabled())
        self.assertFalse(dialog.sdl_input.isEnabled())
        self.assertFalse(dialog.dxvk_hud.isEnabled())
        self.assertFalse(dialog.tabs.isTabEnabled(2))
        self.assertTrue(dialog.tabs.isTabEnabled(1))
        dialog.close()

    def test_skip_update_edits_selected_steam_manifest(self):
        old_game = self.window.current_game()
        steamapps = old_game.library_root / "steamapps"
        manifest = steamapps / "appmanifest_42.acf"
        manifest.write_text(
            '"AppState"\n{\n\t"appid"\t\t"42"\n'
            '\t"StateFlags"\t\t"6"\n\t"name"\t\t"Example"\n}\n'
        )
        game = GameEntry(
            GameSource.STEAM,
            42,
            "Example",
            old_game.steam_root,
            old_game.library_root,
        )
        self.window.games = [game]
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(game.label, game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()

        self.assertTrue(self.window.skip_update_button.isEnabled())
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes):
            self.window.skip_update_button.click()

        with manifest.open() as handle:
            self.assertEqual(vdf.load(handle)["AppState"]["StateFlags"], "4")

    def test_skip_all_updates_edits_every_installed_steam_game(self):
        old_game = self.window.current_game()
        steamapps = old_game.library_root / "steamapps"
        games = []
        for app_id in (41, 42):
            manifest = steamapps / f"appmanifest_{app_id}.acf"
            manifest.write_text(
                '"AppState"\n{\n'
                f'\t"appid"\t\t"{app_id}"\n'
                '\t"StateFlags"\t\t"6"\n'
                f'\t"name"\t\t"Game {app_id}"\n}}\n'
            )
            games.append(
                GameEntry(
                    GameSource.STEAM,
                    app_id,
                    f"Game {app_id}",
                    old_game.steam_root,
                    old_game.library_root,
                )
            )
        self.window.games = games

        with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes):
            self.window.skip_all_updates()

        for app_id in (41, 42):
            with (steamapps / f"appmanifest_{app_id}.acf").open() as handle:
                self.assertEqual(vdf.load(handle)["AppState"]["StateFlags"], "4")

    def test_runtime_options_round_trip_through_profile_editor(self):
        self.window.gamemode_checkbox.setChecked(True)
        self.window.mangohud_checkbox.setChecked(True)
        self.window.gamescope_checkbox.setChecked(True)
        self.window.wayland_checkbox.setChecked(True)
        self.window.runtime_option_values.update(
            {
                "prefer_discrete_gpu": True,
                "gamescope_fps_limit": 72,
                "gamescope_filter": "fsr",
                "wine_debug": "+seh",
            }
        )

        profile = self.window._profile_from_ui()
        self.assertTrue(profile.enable_gamemode)
        self.assertTrue(profile.enable_mangohud)
        self.assertTrue(profile.enable_gamescope)
        self.assertTrue(profile.enable_wayland)
        self.assertTrue(profile.prefer_discrete_gpu)
        self.assertEqual(profile.gamescope_fps_limit, 72)
        self.assertEqual(profile.gamescope_filter, "fsr")
        self.assertEqual(profile.wine_debug, "+seh")

        self.window.load_profile(profile)
        self.assertTrue(self.window.gamemode_checkbox.isChecked())
        self.assertEqual(self.window.runtime_option_values["gamescope_fps_limit"], 72)

    def test_wemod_disables_wayland_options_without_clearing_them(self):
        self.window.wayland_checkbox.setChecked(True)
        self.window.gamescope_checkbox.setChecked(True)
        self.window.wemod_checkbox.setChecked(True)

        self.assertTrue(self.window.wayland_checkbox.isChecked())
        self.assertFalse(self.window.wayland_checkbox.isEnabled())
        self.assertIn("Unavailable with WeMod", self.window.wayland_checkbox.toolTip())
        self.assertTrue(self.window.gamescope_checkbox.isChecked())
        self.assertFalse(self.window.gamescope_checkbox.isEnabled())
        self.assertIn(
            "incompatible with WeMod", self.window.gamescope_checkbox.toolTip()
        )

        dialog = RuntimeOptionsDialog(
            LaunchProfile(
                id="test",
                name="Test",
                game_key="shortcut:42",
                launch_wemod=True,
                enable_hdr=True,
                enable_wayland_raw_input=True,
            )
        )
        self.assertTrue(dialog.hdr.isChecked())
        self.assertFalse(dialog.hdr.isEnabled())
        self.assertTrue(dialog.raw_input.isChecked())
        self.assertFalse(dialog.raw_input.isEnabled())
        self.assertFalse(dialog.tabs.isTabEnabled(1))
        dialog.close()

        self.window.wemod_checkbox.setChecked(False)
        self.assertTrue(self.window.wayland_checkbox.isChecked())
        self.assertTrue(self.window.wayland_checkbox.isEnabled())
        self.assertTrue(self.window.gamescope_checkbox.isChecked())
        self.assertTrue(self.window.gamescope_checkbox.isEnabled())

    def _add_second_game(self):
        first = self.window.games[0]
        second = GameEntry(
            GameSource.SHORTCUT, 7, "Another", first.steam_root, first.library_root
        )
        self.window.games.append(second)
        self.window._populate_game_combo(first.key)
        return first, second

    def test_favourites_sort_first_and_hidden_games_drop_out(self):
        first, second = self._add_second_game()
        keys = lambda: [  # noqa: E731
            self.window.game_combo.itemData(index)
            for index in range(self.window.game_combo.count())
        ]
        self.assertEqual(keys(), [second.key, first.key])
        self.window.favorite_button.setChecked(True)
        self.assertEqual(keys(), [first.key, second.key])
        self.assertTrue(self.window.store.game_data(first.key)["favorite"])
        self.assertIn("★", self.window.game_combo.itemText(0))

        self.window.game_combo.setCurrentIndex(1)
        self.window.hide_game_action.setChecked(True)
        # The selected game stays listed until the user moves away from it.
        self.assertIn(second.key, keys())
        self.window._populate_game_combo(first.key)
        self.assertEqual(keys(), [first.key])
        self.assertIn("1 hidden", self.window.game_count_label.text())
        self.window.show_hidden_action.setChecked(True)
        self.assertEqual(keys(), [first.key, second.key])

    def test_recently_played_sort_and_playtime_label(self):
        first, second = self._add_second_game()
        self.window.store.record_playtime(second.key, 3 * 3600 + 120, time.time())
        self.window._set_library_sort("recent")
        self.assertEqual(self.window.game_combo.itemData(0), second.key)
        self.window.game_combo.setCurrentIndex(0)
        self.assertIn("Played 3 h 2 min", self.window.playtime_label.text())
        self.assertIn("today", self.window.playtime_label.text())

    def test_finished_sessions_add_playtime(self):
        game = self.window.current_game()
        record = SessionRecord(
            "s",
            "primary",
            game.key,
            game.name,
            "/tmp",
            "process-group",
            started_at=1000.0,
            ended_at=1600.0,
        )
        with (
            patch.object(self.window.sessions, "take_finished", return_value=[record]),
            patch.object(self.window.sessions, "mark_playtime_counted") as mark,
        ):
            self.window._record_finished_sessions()
        self.assertEqual(
            self.window.store.game_data(game.key)["playtime_seconds"], 600.0
        )
        mark.assert_called_once_with(record)
        self.assertIn("Played 10 min", self.window.playtime_label.text())

    def test_instance_request_for_unknown_game_replies_without_a_dialog(self):
        replies = []
        with patch.object(QMessageBox, "warning") as warning:
            self.window.handle_instance_request(
                {"launch": "No Such Game"}, replies.append
            )
        warning.assert_not_called()
        self.assertEqual(replies[0]["ok"], False)
        self.assertIn("No detected game", replies[0]["message"])

    def test_instance_request_launches_the_selected_profile(self):
        replies = []
        with patch.object(self.window, "launch", return_value=True) as launch:
            self.window.handle_instance_request(
                {"launch": "shortcut:42", "profile": "Default"}, replies.append
            )
            self.assertTrue(replies[0]["ok"])
            self.app.processEvents()
        launch.assert_called_once()

    def test_upscaling_tab_follows_proton_support(self):
        proton = self.tmp / "ge-proton"
        proton.write_text('self.check_environment("PROTON_DLSS_UPGRADE", "dlss")\n')
        profile = LaunchProfile("t", "T", "shortcut:42", fsr4_upgrade=True)
        dialog = RuntimeOptionsDialog(profile, gpus=[], proton_path=str(proton))
        self.assertTrue(dialog.upscaler_checks["dlss_upgrade"].isEnabled())
        fsr4 = dialog.upscaler_checks["fsr4_upgrade"]
        self.assertFalse(fsr4.isEnabled())
        # An unsupported option keeps its saved value instead of being cleared.
        self.assertTrue(dialog.values()["fsr4_upgrade"])
        dialog.upscaler_checks["dlss_upgrade"].setChecked(True)
        dialog.lsfg_mode.setCurrentIndex(dialog.lsfg_mode.findData("custom"))
        self.assertTrue(dialog.lsfg_multiplier.isEnabled())
        values = dialog.values()
        self.assertTrue(values["dlss_upgrade"])
        self.assertEqual(values["lsfg_mode"], "custom")
        dialog.close()

    def test_failed_save_backup_can_cancel_the_launch(self):
        game = self.window.current_game()
        self.window.store.game_data(game.key)["save_backups"] = {
            "paths": ["%APPDATA%\\Example"],
            "backup_before_launch": True,
            "keep": 5,
        }
        with (
            patch(
                "proton_launcher.ui.backup_before_launch",
                side_effect=ValueError("disk full"),
            ),
            patch.object(QMessageBox, "warning", return_value=QMessageBox.Cancel),
            patch.object(self.window.sessions, "start") as start,
        ):
            self.assertFalse(self.window.launch())
        start.assert_not_called()

    def test_save_backup_runs_before_launch_when_enabled(self):
        game = self.window.current_game()
        self.window.store.game_data(game.key)["save_backups"] = {
            "paths": ["%APPDATA%\\Example"],
            "backup_before_launch": True,
            "keep": 5,
        }
        calls = []
        with (
            patch(
                "proton_launcher.ui.backup_before_launch",
                side_effect=lambda *args: calls.append(args),
            ),
            patch.object(self.window.sessions, "start") as start,
            patch.object(self.window, "_refresh_sessions"),
        ):
            start.return_value = SessionRecord(
                "r", "primary", game.key, game.name, "/tmp", "process-group"
            )
            self.assertTrue(self.window.launch())
        self.assertEqual(calls[0][0], game.key)
        self.assertEqual(calls[0][1]["paths"], ["%APPDATA%\\Example"])

    def test_forwarded_launch_failure_is_reported_without_a_modal_dialog(self):
        replies = []
        with (
            patch(
                "proton_launcher.ui.build_launch_spec",
                side_effect=ValueError("Proton launcher does not exist"),
            ),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "open"),
        ):
            self.window.handle_instance_request(
                {"launch": "shortcut:42"}, replies.append
            )
            warning.assert_not_called()
        self.assertEqual(
            replies, [{"ok": False, "message": "Proton launcher does not exist"}]
        )

    def test_hidden_game_can_still_be_launched_by_request(self):
        first, second = self._add_second_game()
        self.window.game_combo.setCurrentIndex(
            self.window.game_combo.findData(second.key)
        )
        self.window.hide_game_action.setChecked(True)
        self.window.game_combo.setCurrentIndex(
            self.window.game_combo.findData(first.key)
        )
        self.window._populate_game_combo(first.key)
        self.assertEqual(self.window.game_combo.findData(second.key), -1)
        with patch.object(self.window, "launch", return_value=True):
            ok, message = self.window.launch_from_request("shortcut:7")
        self.assertTrue(ok, message)
        self.assertEqual(self.window.current_game().key, second.key)

    def test_stale_poll_results_are_ignored(self):
        stale = self.window.sessions.revision
        game = self.window.current_game()
        with patch.object(self.window.sessions, "_start") as start:
            start.return_value = SessionRecord(
                "r", "primary", game.key, game.name, "/tmp", "process-group"
            )
            self.window.sessions.start(SessionKind.PRIMARY, None, "", "", Path())
        with patch.object(self.window, "_apply_sessions") as apply:
            self.window._sessions_polled(stale, [])
            apply.assert_not_called()
            self.window._sessions_polled(self.window.sessions.revision, [])
            apply.assert_called_once_with([])

    def test_playtime_save_failure_is_retried_without_double_counting(self):
        game = self.window.current_game()
        record = SessionRecord(
            "s1",
            "primary",
            game.key,
            game.name,
            "/tmp",
            "process-group",
            started_at=1000.0,
            ended_at=1300.0,
        )
        with (
            patch.object(
                self.window.sessions, "take_finished", side_effect=[[record], []]
            ),
            patch.object(self.window.sessions, "mark_playtime_counted") as mark,
            patch.object(
                self.window.store, "save", side_effect=[OSError("full"), None]
            ),
        ):
            self.window._record_finished_sessions()
            mark.assert_not_called()
            self.window._record_finished_sessions()
            mark.assert_called_once_with(record)
        self.assertEqual(
            self.window.store.game_data(game.key)["playtime_seconds"], 300.0
        )

    def test_runtime_dialog_selects_gpu(self):
        from proton_launcher.gpus import GpuDevice

        gpus = [
            GpuDevice("0000:66:00.0", "1002", "15bf", "amdgpu", "AMD Phoenix1", True),
            GpuDevice("0000:01:00.0", "10de", "2860", "nvidia", "NVIDIA RTX"),
        ]
        profile = LaunchProfile("test", "Test", "shortcut:42")
        dialog = RuntimeOptionsDialog(profile, gpus=gpus)
        self.assertEqual(dialog.gpu.currentData(), "")
        dialog.gpu.setCurrentIndex(dialog.gpu.findData("0000:01:00.0"))
        values = dialog.values()
        self.assertEqual(values["gpu_device"], "0000:01:00.0")
        self.assertFalse(values["prefer_discrete_gpu"])
        dialog.close()

        profile.prefer_discrete_gpu = True
        dialog = RuntimeOptionsDialog(profile, gpus=gpus)
        values = dialog.values()
        self.assertTrue(values["prefer_discrete_gpu"])
        self.assertEqual(values["gpu_device"], "")
        dialog.close()

        profile.gpu_device = "0000:09:00.0"
        dialog = RuntimeOptionsDialog(profile, gpus=gpus)
        self.assertIn("Missing GPU", dialog.gpu.currentText())
        self.assertEqual(dialog.values()["gpu_device"], "0000:09:00.0")
        dialog.close()

    def test_runtime_dialog_ignores_unknown_and_quick_toggle_values(self):
        dialog = MagicMock()
        dialog.exec.return_value = QDialog.Accepted
        dialog.values.return_value = {
            "prefer_discrete_gpu": True,
            "enable_gamemode": False,
            "unknown_option": "ignored",
        }
        self.window.gamemode_checkbox.setChecked(True)

        with patch("proton_launcher.ui.RuntimeOptionsDialog", return_value=dialog):
            self.window.configure_runtime_options()

        self.assertTrue(self.window.runtime_option_values["prefer_discrete_gpu"])
        self.assertNotIn("enable_gamemode", self.window.runtime_option_values)
        self.assertNotIn("unknown_option", self.window.runtime_option_values)
        self.assertTrue(self.window._profile_from_ui().enable_gamemode)

    def test_followup_launch_button_tracks_group_without_session_change(self):
        self.assertFalse(self.window.followup_launch_now_button.isEnabled())

        self.window.followup_group.setChecked(True)
        self.assertTrue(self.window.followup_launch_now_button.isEnabled())

        self.window.followup_group.setChecked(False)
        self.assertFalse(self.window.followup_launch_now_button.isEnabled())

    def test_session_controls_and_console_follow_selected_game(self):
        first = self.window.current_game()
        second_executable = self.tmp / "Second" / "Second.exe"
        second_executable.parent.mkdir()
        second_executable.touch()
        second = GameEntry(
            GameSource.SHORTCUT,
            43,
            "Second",
            first.steam_root,
            first.library_root,
            shortcut_exe=str(second_executable),
        )
        self.window.games.append(second)
        self.window.game_combo.addItem(second.label, second.key)
        first_record = SessionRecord(
            "first-session",
            "primary",
            first.key,
            first.name,
            str(first.default_prefix),
            "process-group",
        )

        self.window._log("first output", first.key)
        self.window._update_session_buttons([first_record])
        self.assertFalse(self.window.launch_button.isEnabled())

        self.window.game_combo.setCurrentIndex(1)
        self.window._log("second output", second.key)
        self.window._update_session_buttons([first_record])
        self.assertTrue(self.window.launch_button.isEnabled())
        self.assertEqual(self.window.log.toPlainText(), "second output")

        self.window.clear_log_button.click()
        self.assertEqual(self.window.log.toPlainText(), "")
        self.window.game_combo.setCurrentIndex(0)
        self.assertEqual(self.window.log.toPlainText(), "first output")

    def test_stop_all_only_stops_selected_game_sessions(self):
        game = self.window.current_game()
        selected = SessionRecord(
            "selected",
            "primary",
            game.key,
            game.name,
            str(game.default_prefix),
            "process-group",
        )
        other = SessionRecord(
            "other",
            "primary",
            "shortcut:99",
            "Other",
            str(self.tmp / "other-prefix"),
            "process-group",
        )
        with (
            patch.object(
                self.window.sessions, "active", return_value=[selected, other]
            ),
            patch.object(self.window.sessions, "stop") as stop,
            patch.object(self.window, "_refresh_sessions"),
        ):
            self.window.stop_all()

        stop.assert_called_once_with(selected)

    def test_steam_launch_option_updates_direct_launch_fields(self):
        old_game = self.window.current_game()
        game = GameEntry(
            GameSource.STEAM,
            42,
            "Example",
            old_game.steam_root,
            old_game.library_root,
            launch_options=(
                SteamLaunchOption("Play game", "/games/Game.exe"),
                SteamLaunchOption(
                    "Open launcher",
                    "/games/Launcher.exe",
                    "--settings",
                    "/games",
                ),
            ),
        )
        self.window.games = [game]
        self.window.game_combo.clear()
        self.window.game_combo.addItem(game.label, game.key)
        self.window.current_profile.game_key = game.key
        self.window.current_profile.executable = ""
        self.window.load_profile(self.window.current_profile)

        self.assertFalse(self.window.launch_option_combo.isHidden())
        self.assertEqual(self.window.launch_option_combo.currentText(), "Play game")
        self.assertEqual(self.window.exe_edit.text(), "/games/Game.exe")

        self.window.launch_option_combo.setCurrentIndex(1)

        self.assertEqual(self.window.exe_edit.text(), "/games/Launcher.exe")
        self.assertEqual(self.window.arguments_edit.text(), "--settings")
        self.assertEqual(self.window.working_edit.text(), "/games")

        self.window.arguments_edit.setText("--custom")
        self.assertEqual(
            self.window.launch_option_combo.currentText(), "Custom executable"
        )

    def test_unavailable_steam_launch_options_are_visible_but_disabled(self):
        old_game = self.window.current_game()
        game = GameEntry(
            GameSource.STEAM,
            42,
            "Example",
            old_game.steam_root,
            old_game.library_root,
            launch_options=(
                SteamLaunchOption(
                    "CN server", "/games/CN.exe", launch_index=0, available=False
                ),
                SteamLaunchOption("INT server", "/games/INT.exe", launch_index=1),
            ),
        )
        self.window.games = [game]
        self.window.game_combo.clear()
        self.window.game_combo.addItem(game.label, game.key)
        self.window.current_profile.game_key = game.key
        self.window.current_profile.executable = "/games/INT.exe"
        self.window.load_profile(self.window.current_profile)

        self.assertFalse(self.window.launch_option_combo.isHidden())
        self.assertEqual(
            self.window.launch_option_combo.itemText(0), "CN server (unavailable)"
        )
        self.assertFalse(self.window.launch_option_combo.model().item(0).isEnabled())
        self.assertTrue(self.window.launch_option_combo.model().item(1).isEnabled())
        self.assertEqual(self.window.launch_option_combo.currentText(), "INT server")

    def test_native_only_steam_game_defaults_to_no_proton(self):
        old_game = self.window.current_game()
        executable = self.tmp / "Library" / "steamapps" / "common" / "CS2" / "cs2.sh"
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch(mode=0o755)
        game = GameEntry(
            GameSource.STEAM,
            730,
            "Counter-Strike 2",
            old_game.steam_root,
            old_game.library_root,
            default_executable=str(executable),
            launch_options=(
                SteamLaunchOption(
                    "Play Counter-Strike 2",
                    str(executable),
                    launch_index=0,
                    platform="linux",
                ),
            ),
            default_uses_native_runtime=True,
        )
        self.window.games = [game]
        self.window.game_combo.clear()
        self.window.game_combo.addItem(game.label, game.key)
        self.window.game_changed()

        self.assertTrue(self.window.current_profile.use_native_runtime)
        self.assertEqual(self.window.exe_edit.text(), str(executable))
        self.assertEqual(self.window.proton_combo.currentData(), "__native__")

    def test_protondb_button_shows_rating_and_opens_game_page(self):
        old_game = self.window.current_game()
        game = GameEntry(
            GameSource.STEAM,
            1593500,
            "God of War",
            old_game.steam_root,
            old_game.library_root,
            old_game.install_dir,
            default_executable=old_game.shortcut_exe,
        )
        self.window.protondb_cache[game.app_id] = "Gold"
        self.window.games = [game]
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(game.label, game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()

        self.assertEqual(self.window.protondb_button.text(), "ProtonDB: Gold")
        self.assertTrue(self.window.protondb_button.isEnabled())
        with patch(
            "proton_launcher.ui.QDesktopServices.openUrl", return_value=True
        ) as open_url:
            self.window.protondb_button.click()
        self.assertEqual(
            open_url.call_args.args[0].toString(),
            "https://www.protondb.com/app/1593500",
        )

    def test_non_steam_protondb_button_uses_online_fix_real_app_id(self):
        game = self.window.current_game()
        executable = Path(game.shortcut_exe)
        (executable.parent / "OnlineFix.ini").write_text(
            "[Main]\nRealAppId=3844970\nFakeAppId=480\n"
        )
        self.window.protondb_cache[3844970] = "Platinum"
        self.window.protondb_app_ids.clear()

        with patch(
            "proton_launcher.ui.protondb_app_id",
            wraps=protondb_app_id,
        ) as resolve_app_id:
            self.window.game_changed()
            self.window.game_changed()
        resolve_app_id.assert_called_once_with(game)

        self.assertEqual(self.window.protondb_button.text(), "ProtonDB: Platinum")
        self.assertTrue(self.window.protondb_button.isEnabled())
        with patch(
            "proton_launcher.ui.QDesktopServices.openUrl", return_value=True
        ) as open_url:
            self.window.protondb_button.click()
        self.assertEqual(
            open_url.call_args.args[0].toString(),
            "https://www.protondb.com/app/3844970",
        )

    def test_online_fix_enables_but_does_not_lock_overlay(self):
        self.window.overlay_checkbox.setChecked(False)
        self.window.online_fix_checkbox.setChecked(True)
        self.assertTrue(self.window.overlay_checkbox.isChecked())
        self.window.overlay_checkbox.setChecked(False)
        self.assertFalse(self.window.overlay_checkbox.isChecked())
        self.assertTrue(self.window.overlay_checkbox.isEnabled())

    def test_default_profile_autosaves_raw_text(self):
        self.window.environment_edit.setPlainText('VALUE="unfinished')
        self.window._autosave_default()
        loaded = ConfigStore(self.tmp / "config.json")
        profile = loaded.profiles(self.window.current_game().key)[0]
        self.assertEqual(profile.environment_text, 'VALUE="unfinished')

    def test_new_non_steam_default_uses_prefix_recorded_proton(self):
        game = self.window.current_game()
        self.window.autosave_timer.stop()
        self.window.current_profile = None
        self.window.store.data["games"].pop(game.key)
        prefix = game.default_prefix
        prefix.mkdir(parents=True)
        proton_root = self.window.protons[0].root
        (prefix / "config_info").write_text(
            f"test-proton\n{proton_root}/files/share/fonts/\n"
        )
        self.window.game_changed()
        profile = self.window.store.profiles(game.key)[0]
        self.assertFalse(profile.use_default_proton)
        self.assertEqual(profile.proton_path, str(self.window.protons[0].launcher))

    def test_wemod_configure_opens_integrations_tab(self):
        with patch("proton_launcher.ui.SettingsDialog") as dialog:
            self.window.configure_wemod_button.click()
        self.assertEqual(dialog.call_args.kwargs["initial_tab"], "integrations")

    def test_launch_wemod_uses_selected_game_prefix(self):
        wemod_root = self.tmp / "wemod-launcher"
        launcher = wemod_root / "src" / "wemod.py"
        launcher.parent.mkdir(parents=True)
        launcher.touch()
        executable = wemod_root / "wemod_data" / "wemod_bin" / "WeMod.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        self.window.store.settings["wemod_launcher_path"] = str(launcher)
        self.window._update_wemod_status()
        self.assertTrue(self.window.launch_wemod_button.isEnabled())
        self.window.active_sessions = [
            SessionRecord(
                "wemod",
                "wemod",
                self.window.current_game().key,
                self.window.current_game().name,
                str(self.window.current_game().default_prefix),
                "process-group",
            )
        ]
        self.window._update_wemod_status()
        self.assertFalse(self.window.launch_wemod_button.isEnabled())
        self.window.active_sessions = []
        self.window._update_wemod_status()

        with (
            patch.object(self.window.sessions, "start") as start,
            patch.object(self.window, "_register_session"),
            patch.object(self.window, "_refresh_sessions"),
        ):
            self.window.launch_wemod()

        kind, spec, game_key, game_name, prefix = start.call_args.args
        self.assertEqual(kind.value, "wemod")
        self.assertEqual(game_key, self.window.current_game().key)
        self.assertEqual(game_name, self.window.current_game().name)
        self.assertEqual(
            prefix,
            self.window.current_game().default_prefix.resolve(strict=False),
        )
        self.assertEqual(spec.arguments[-1], "--wemod-only")

    def test_delete_wemod_requires_confirmation_and_keeps_prefix(self):
        prefix = self.window.current_game().default_prefix
        marker = prefix / "pfx" / ".wemod_installer"
        marker.parent.mkdir(parents=True)
        marker.touch()
        game_file = prefix / "pfx" / "drive_c" / "game" / "save.dat"
        game_file.parent.mkdir(parents=True)
        game_file.touch()
        self.window._update_wemod_status()
        self.assertTrue(self.window.delete_wemod_button.isEnabled())

        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No):
            self.window.delete_wemod()

        self.assertTrue(marker.is_file())
        self.assertTrue(game_file.is_file())

    def test_settings_shows_an_explicit_default_proton_as_installed(self):
        from proton_launcher.settings_dialog import SettingsDialog

        proton = self.window.protons[0]
        store = self.window.store
        store.settings["default_proton"] = {
            "mode": "explicit",
            "path": str(proton.launcher),
        }
        dialog = SettingsDialog(store, self.window.protons, "", [], [], "", None)
        try:
            self.assertEqual(dialog.default_proton.currentText(), proton.display_name)
            self.assertEqual(dialog.default_proton.count(), 2)
        finally:
            dialog.deleteLater()

    def test_proton_build_usage_lists_profiles_using_the_build(self):
        build = self.window.protons[0].root
        uses = self.window._proton_build_usage(build)
        self.assertEqual(uses, ["Profile “Default” of Example (via the default)"])
        self.assertEqual(self.window._proton_build_usage(self.tmp / "Other"), [])

    def test_proton_build_processes_finds_wine_started_from_the_build(self):
        build = self.tmp / "Build"
        script = build / "fake-proton"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\nsleep 30\n")
        script.chmod(0o755)
        process = subprocess.Popen([str(script)])
        try:
            deadline = time.monotonic() + 5
            found = []
            while not found and time.monotonic() < deadline:
                found = self.window._proton_build_processes(build)
            self.assertTrue(found)
            self.assertEqual(self.window._proton_build_processes(self.tmp / "Bui"), [])
        finally:
            process.kill()
            process.wait()

    def _named_profile_with_edit(self, name="Named", arguments="--edited"):
        with patch(
            "proton_launcher.ui.QInputDialog.getText", return_value=(name, True)
        ):
            self.window.new_profile()
        self.assertEqual(self.window.current_profile.name, name)
        self.window.arguments_edit.setText(arguments)
        self.assertTrue(self.window.named_profile_dirty)
        return self.window.current_profile

    def _stored_profiles(self):
        key = self.window.games[0].key
        return {item.name: item for item in self.window.store.profiles(key)}

    def test_quitting_asks_to_save_a_named_profile(self):
        self._named_profile_with_edit()
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.Save
        ) as question:
            self.assertTrue(self.window._resolve_unsaved_profile())
        question.assert_called_once()
        self.assertEqual(self._stored_profiles()["Named"].arguments, "--edited")

        self.window.arguments_edit.setText("--second")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            self.assertFalse(self.window._resolve_unsaved_profile())
        self.assertEqual(self._stored_profiles()["Named"].arguments, "--edited")

    def test_deleting_an_edited_profile_does_not_bring_it_back(self):
        self._named_profile_with_edit()
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.Yes
        ) as question:
            self.window.delete_profile()
        question.assert_called_once()
        self.assertEqual(list(self._stored_profiles()), ["Default"])
        self.assertEqual(self.window.current_profile.name, "Default")

    def test_new_profile_cancelled_at_the_save_prompt_creates_nothing(self):
        self._named_profile_with_edit("A")
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel),
            patch("proton_launcher.ui.QInputDialog.getText") as get_text,
        ):
            self.window.new_profile()
        get_text.assert_not_called()
        self.assertEqual(sorted(self._stored_profiles()), ["A", "Default"])
        self.assertTrue(self.window.named_profile_dirty)

    def test_saving_edits_of_a_game_that_disappeared(self):
        self._named_profile_with_edit()
        key = self.window.games[0].key
        other = GameEntry(
            GameSource.SHORTCUT, 7, "Other", self.tmp / "Steam", self.tmp / "Lib"
        )
        self.window.games = [other]
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(other.label, other.key)
        self.window.game_combo.blockSignals(False)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Save):
            self.window.game_changed()
        stored = {item.name: item for item in self.window.store.profiles(key)}
        self.assertEqual(stored["Named"].arguments, "--edited")

    def test_wemod_checkbox_stays_untickable_when_incompatible(self):
        self.window.wemod_checkbox.setChecked(True)
        self.window.steam_launch_checkbox.setChecked(True)
        self.window._wemod_mode_changed()
        self.assertTrue(self.window.wemod_checkbox.isEnabled())
        self.window.wemod_checkbox.setChecked(False)
        self.window._wemod_mode_changed()
        self.assertFalse(self.window.wemod_checkbox.isEnabled())

    def test_launch_through_steam_needs_no_proton(self):
        self.window.default_proton = None
        profile = self.window._profile_from_ui()
        profile.launch_through_steam = True
        self.assertEqual(self.window._resolved_profile(profile).proton_path, "")

    def test_console_holds_back_partial_lines_until_complete(self):
        log = self.tmp / "session.log"
        log.write_bytes("first line\nhalf é".encode()[:-1])
        record = MagicMock(id="r1", log_path=str(log), kind="primary")
        record.game_key = self.window.games[0].key
        self.window.session_records = {"r1": record}
        self.window.log_offsets = {"r1": 0}
        with patch.object(self.window, "_log") as log_line:
            self.window._tail_session_logs({"r1"})
            self.assertEqual(
                [call.args[0] for call in log_line.call_args_list], ["first line"]
            )
            with log.open("ab") as handle:
                handle.write("é".encode()[-1:] + b" done\n")
            log_line.reset_mock()
            self.window._tail_session_logs({"r1"})
            self.assertEqual(
                [call.args[0] for call in log_line.call_args_list], ["half é done"]
            )
            with log.open("ab") as handle:
                handle.write(b"no newline")
            log_line.reset_mock()
            self.window._tail_session_logs(set())
            self.assertEqual(
                [call.args[0] for call in log_line.call_args_list], ["no newline"]
            )


class InteractiveRepairTests(unittest.TestCase):
    def test_find_json_value_locates_missing_keys(self):
        from proton_launcher.__main__ import _find_json_value

        document = {"games": {"a.b": {"profiles": {"default": {}}}}}
        parent, key, current = _find_json_value(
            document, "$.games.a.b.profiles.default.mode"
        )
        self.assertIs(parent, document["games"]["a.b"]["profiles"]["default"])
        self.assertEqual(key, "mode")
        self.assertIsNone(current)

        parent, key, current = _find_json_value({"format": "x"}, "$.schema_version")
        self.assertEqual(key, "schema_version")
        self.assertIsNone(current)

    def test_find_json_value_still_locates_existing_keys(self):
        from proton_launcher.__main__ import _find_json_value

        document = {"settings": {"close_behavior": "ask"}}
        parent, key, current = _find_json_value(document, "$.settings.close_behavior")
        self.assertIs(parent, document["settings"])
        self.assertEqual(key, "close_behavior")
        self.assertEqual(current, "ask")


if __name__ == "__main__":
    unittest.main()
