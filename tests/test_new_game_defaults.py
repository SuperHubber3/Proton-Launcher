# SPDX-License-Identifier: GPL-3.0-only
"""Settings → New game defaults: the template a new game's profile starts with."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher.mod_managers import MANAGERS, manager_profile  # noqa: E402
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    PrefixMetadata,
    ProtonInstallation,
)
from proton_launcher.new_game_defaults import (  # noqa: E402
    EXCLUDED_FIELDS,
    apply_new_game_defaults,
    clean_new_game_defaults,
    template_fields,
    template_from_profile,
    template_profile,
)
from proton_launcher.new_game_defaults_dialog import (  # noqa: E402
    NewGameDefaultsTab,
    summary_lines,
)
from proton_launcher.profiles import (  # noqa: E402
    DEFAULT_PROFILE_ID,
    ConfigStore,
    ConfigValidator,
    default_config,
)
from proton_launcher.settings_dialog import SettingsDialog  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402

TEMPLATE = {
    "enable_gamemode": True,
    "enable_mangohud": True,
    "record_performance": True,
    "enable_gamescope": True,
    "gamescope_output_width": 2560,
    "gamescope_output_height": 1440,
    "gamescope_refresh_rate": 144,
    "enable_wayland": True,
    "enable_hdr": True,
    "dxvk_hud": "fps",
    "environment_text": "DXVK_ASYNC=1",
    "wrapper_command": "obs-gamecapture",
}


class TemplateTests(unittest.TestCase):
    def test_game_specific_and_command_fields_are_excluded(self):
        fields = set(template_fields())
        for name in (
            "executable",
            "arguments",
            "working_directory",
            "profile_prefix",
            "overlay_app_id",
            "proton_path",
            "pre_launch_command",
            "post_exit_command",
        ):
            self.assertNotIn(name, fields)
        self.assertIn("wrapper_command", fields)
        self.assertNotIn("dll_overrides", fields)
        self.assertIn("dxvk_frame_rate", fields)
        self.assertIn("gpu_device", fields)
        # Generic: every other LaunchProfile field is allowed.
        everything = set(LaunchProfile.__dataclass_fields__)
        self.assertEqual(fields, everything - EXCLUDED_FIELDS)

    def test_clean_drops_unknown_denied_and_mistyped_fields(self):
        cleaned, dropped = clean_new_game_defaults(
            {
                **TEMPLATE,
                "executable": "/x.exe",
                "pre_launch_command": "rm -rf ~",
                "nonsense": 1,
                "enable_gamemode": "yes",
                "gamescope_refresh_rate": True,
            }
        )
        self.assertEqual(
            sorted(dropped),
            sorted(
                [
                    "executable",
                    "pre_launch_command",
                    "nonsense",
                    "enable_gamemode",
                    "gamescope_refresh_rate",
                ]
            ),
        )
        self.assertNotIn("executable", cleaned)
        self.assertEqual(cleaned["dxvk_hud"], "fps")
        self.assertEqual(clean_new_game_defaults("x"), ({}, ["(not an object)"]))

    def test_validator_repairs_the_setting_with_profile_rules(self):
        data = default_config()
        data["settings"]["new_game_defaults"] = {
            **TEMPLATE,
            "dxvk_hud": "bogus",
            "gamescope_sharpness": 99,
            "working_directory": "/somewhere",
        }
        report = ConfigValidator.validate(data)
        self.assertFalse(report.errors)
        repaired = report.repaired["settings"]["new_game_defaults"]
        self.assertNotIn("dxvk_hud", repaired)
        self.assertNotIn("gamescope_sharpness", repaired)
        self.assertNotIn("working_directory", repaired)
        self.assertTrue(repaired["enable_gamemode"])
        data["settings"]["new_game_defaults"] = []
        repaired = ConfigValidator.validate(data).repaired
        self.assertEqual(repaired["settings"]["new_game_defaults"], {})
        # A valid template needs no repair.
        clean = default_config()
        clean["settings"]["new_game_defaults"] = dict(TEMPLATE)
        report = ConfigValidator.validate(clean)
        self.assertFalse(
            [i for i in report.issues if "new_game_defaults" in i.path], report.issues
        )

    def test_apply_keeps_game_fields_and_fixes_native_hdr(self):
        profile = LaunchProfile(
            "default",
            "Default",
            "k",
            proton_path="/p/proton",
            use_default_proton=False,
            executable="/g.exe",
            overlay_app_id="480",
        )
        result = apply_new_game_defaults(profile, TEMPLATE)
        self.assertEqual(result.proton_path, "/p/proton")
        self.assertFalse(result.use_default_proton)
        self.assertEqual(result.executable, "/g.exe")
        self.assertEqual(result.overlay_app_id, "480")
        self.assertTrue(result.enable_gamemode)
        self.assertEqual(result.wrapper_command, "obs-gamecapture")
        self.assertEqual(result.gamescope_refresh_rate, 144)
        self.assertIs(apply_new_game_defaults(profile, {}), profile)
        native = LaunchProfile("d", "D", "k", use_native_runtime=True)
        no_gamescope = {**TEMPLATE, "enable_gamescope": False}
        self.assertFalse(apply_new_game_defaults(native, no_gamescope).enable_hdr)
        self.assertTrue(apply_new_game_defaults(native, TEMPLATE).enable_hdr)

    def test_template_round_trip(self):
        profile = template_profile(TEMPLATE)
        self.assertEqual(template_from_profile(profile), TEMPLATE)
        self.assertEqual(template_from_profile(LaunchProfile("", "", "")), {})


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def test_new_game_gets_the_template_and_existing_games_do_not(self):
        store = ConfigStore(self.tmp / "config.json")
        store.ensure_game("old")
        store.settings["new_game_defaults"] = dict(TEMPLATE)
        store.save()
        store = ConfigStore(self.tmp / "config.json")
        store.ensure_game("old")
        store.ensure_game("new")
        (old,) = store.profiles("old")
        (new,) = store.profiles("new")
        self.assertFalse(old.enable_gamemode)
        self.assertEqual(old.wrapper_command, "")
        self.assertTrue(new.enable_gamemode)
        self.assertEqual(new.environment_text, "DXVK_ASYNC=1")
        self.assertEqual(
            (new.id, new.name, new.game_key), ("default", "Default", "new")
        )
        # The template's own fields do not leak game-specific values.
        self.assertEqual(new.executable, "")

    def test_mod_manager_profiles_do_not_use_it(self):
        store = ConfigStore(self.tmp / "config.json")
        store.settings["new_game_defaults"] = dict(TEMPLATE)
        game = GameEntry(GameSource.SHORTCUT, 7, "Game", self.tmp, self.tmp)
        base = LaunchProfile("default", "Default", game.key, proton_path="/p")
        manager = MANAGERS[0]
        profile = manager_profile(game, base, manager, self.tmp / "mo2.exe")
        self.assertFalse(profile.enable_gamemode)
        self.assertEqual(profile.wrapper_command, "")


class QtCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)


class DialogTests(QtCase):
    def test_tab_edits_the_template_with_the_options_dialog(self):
        tab = NewGameDefaultsTab({"enable_gamemode": True})
        self.assertTrue(tab.switches["enable_gamemode"].isChecked())
        with patch(
            "proton_launcher.runtime_options_dialog.detect_gpus", return_value=[]
        ):
            dialog = tab.options_dialog()
        commands = dialog.commands
        # Template mode: only the wrapper, no pre-launch or post-exit command.
        self.assertTrue(commands.before_group.isHidden())
        self.assertTrue(commands.after_group.isHidden())
        self.assertFalse(dialog.tabs.isTabEnabled(dialog.tabs.indexOf(dialog.dll_tab)))
        commands.wrapper.setText("obs-gamecapture")
        values = dialog.values()
        self.assertNotIn("pre_launch_command", values)
        dialog.dxvk_hud.setCurrentIndex(dialog.dxvk_hud.findData("fps"))
        dialog.hdr.setChecked(True)
        tab.apply_options(dialog.values())
        dialog.close()
        result = tab.values()
        self.assertEqual(result["wrapper_command"], "obs-gamecapture")
        self.assertEqual(result["dxvk_hud"], "fps")
        self.assertTrue(result["enable_hdr"])
        self.assertTrue(result["enable_wayland"])
        self.assertIn("Wrapper command: obs-gamecapture", tab.summary.text())
        tab.environment.setPlainText("not valid")
        with self.assertRaises(ValueError):
            tab.values()
        tab.reset()
        self.assertEqual(tab.values(), {})
        self.assertIn("built-in defaults", tab.summary.text())
        tab.close()

    def test_summary_lines(self):
        lines = summary_lines({"dxvk_hud": "fps", "environment_text": "A=1\nB=2"})
        self.assertIn("DXVK HUD: FPS", lines)
        self.assertIn("Profile environment: 2 lines", lines)

    def test_settings_dialog_saves_the_template(self):
        store = ConfigStore(self.tmp / "config.json")
        with patch.dict(os.environ, {"HOME": str(self.tmp)}):
            dialog = SettingsDialog(
                store,
                [],
                "",
                [],
                [],
                "test",
                lambda: None,
                initial_tab="new-game-defaults",
            )
            self.assertIs(dialog.tabs.currentWidget(), dialog.new_game_defaults)
            dialog.new_game_defaults.switches["enable_mangohud"].setChecked(True)
            dialog._save()
        self.assertEqual(
            ConfigStore(self.tmp / "config.json").settings["new_game_defaults"],
            {"enable_mangohud": True},
        )
        dialog.close()


class MainWindowTests(QtCase):
    def setUp(self):
        super().setUp()
        environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        store = ConfigStore(self.tmp / "config.json")
        # Known before the template was set.
        store.ensure_game("shortcut:old")
        store.settings["new_game_defaults"] = {
            "enable_gamemode": True,
            "wrapper_command": "obs-gamecapture",
        }
        self.window = MainWindow(store)
        self.addCleanup(self._close)

    def _close(self):
        self.window.performance.pool.waitForDone(5000)
        self.window.launch_history.tracker.wait()
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()

    def select(self, game: GameEntry) -> None:
        window = self.window
        window.games = [game]
        window.game_combo.blockSignals(True)
        window.game_combo.clear()
        window.game_combo.addItem(game.label, game.key)
        window.game_combo.blockSignals(False)
        window.game_combo.setCurrentIndex(0)
        window.game_changed()

    def test_new_game_starts_with_the_template_and_keeps_its_proton(self):
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        installation = ProtonInstallation(
            "Prefix Proton", proton, proton.parent, "test", "test"
        )
        self.window.protons = [installation]
        prefix = self.tmp / "compat"
        game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            self.tmp / "Library",
            shortcut_exe=str(self.tmp / "Example.exe"),
            prefix_dir=prefix,
        )
        metadata = PrefixMetadata(
            prefix, "known", "Prefix Proton", proton_root=proton.parent
        )
        with patch("proton_launcher.ui.read_prefix_metadata", return_value=metadata):
            self.select(game)
        (profile,) = self.window.store.profiles(game.key)
        self.assertTrue(profile.enable_gamemode)
        self.assertEqual(profile.wrapper_command, "obs-gamecapture")
        self.assertEqual(profile.executable, str(self.tmp / "Example.exe"))
        # "Keep the Proton that created this prefix" still applies.
        self.assertEqual(profile.proton_path, str(proton))
        self.assertFalse(profile.use_default_proton)
        self.assertTrue(self.window.gamemode_checkbox.isChecked())
        self.assertEqual(
            self.window.runtime_option_values["wrapper_command"], "obs-gamecapture"
        )

    def test_existing_game_is_unchanged_and_new_profile_uses_it(self):
        game = GameEntry(GameSource.SHORTCUT, 1, "Old", self.tmp, self.tmp)
        self.window.store.data["games"][game.key] = self.window.store.data["games"].pop(
            "shortcut:old"
        )
        self.select(game)
        (profile,) = self.window.store.profiles(game.key)
        self.assertFalse(profile.enable_gamemode)
        with patch(
            "proton_launcher.ui.QInputDialog.getText", return_value=("Second", True)
        ):
            self.window.new_profile()
        second = next(
            item
            for item in self.window.store.profiles(game.key)
            if item.id != DEFAULT_PROFILE_ID
        )
        self.assertTrue(second.enable_gamemode)
        self.assertEqual(second.wrapper_command, "obs-gamecapture")


if __name__ == "__main__":
    unittest.main()
