# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QDialog,
    QLineEdit,
    QPushButton,
    QSpinBox,
)

from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.runtime_options_dialog import RuntimeOptionsDialog  # noqa: E402
from proton_launcher.ui import RUNTIME_OPTION_FIELDS, MainWindow  # noqa: E402

NEW_FIELDS = {
    "dll_overrides",
    "dxvk_frame_rate",
    "hide_nvidia_gpu",
    "vkd3d_config",
    "vkd3d_feature_level",
    "dxvk_conf",
}


class GraphicsTabsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)
        self.environment = patch.dict(
            os.environ,
            {"HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state")},
        )
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def dialog(self, install_dir: Path | None = None, **changes):
        profile = LaunchProfile("id", "P", "steam:/root:1", **changes)
        dialog = RuntimeOptionsDialog(profile, gpus=[], install_dir=install_dir)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def wait_for_scan(self, dialog) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            QThreadPool.globalInstance().waitForDone(100)
            self.app.processEvents()
            if dialog.dll_tab.rescan_button.isEnabled():
                return
        self.fail("scan did not finish")

    def test_runtime_fields_include_new_fields(self):
        self.assertLessEqual(NEW_FIELDS, set(RUNTIME_OPTION_FIELDS))
        self.assertLessEqual(NEW_FIELDS, set(self.dialog().values()))

    def test_defaults_round_trip(self):
        values = self.dialog().values()
        self.assertEqual(values["dll_overrides"], {})
        self.assertEqual(values["dxvk_frame_rate"], 0)
        self.assertFalse(values["hide_nvidia_gpu"])
        self.assertEqual(values["vkd3d_config"], "")
        self.assertEqual(values["vkd3d_feature_level"], "")
        self.assertEqual(values["dxvk_conf"], "")

    def test_override_table(self):
        dialog = self.dialog(
            dll_overrides={"dxgi": "n,b", "winmm": ""},
            apply_online_fix=True,
            environment_text="WINEDLLOVERRIDES=winmm=n",
        )
        tab = dialog.dll_tab
        self.assertEqual(tab.table.rowCount(), 2)
        self.assertEqual(tab.values(), {"dll_overrides": {"dxgi": "n,b", "winmm": ""}})
        self.assertIn("winmm=;", tab.result.text())
        self.assertIn("dxgi=n,b", tab.result.text())

        row = tab.add_row("Version.DLL", "b,n")
        self.assertEqual(tab.overrides()["version"], "b,n")
        tab.table.selectRow(row)
        tab.remove_selected()
        self.assertNotIn("version", tab.overrides())

        combo = tab.table.cellWidget(0, 1)
        self.assertIsInstance(combo, QComboBox)
        combo.setCurrentIndex(combo.findData("n"))
        self.assertEqual(dialog.values()["dll_overrides"]["dxgi"], "n")
        self.assertIn("dxgi=n;", tab.result.text() + ";")

        tab.add_row("", "n,b")  # an empty name is ignored
        self.assertEqual(len(tab.overrides()), 2)

    def test_scan_suggests_override(self):
        game = self.tmp / "Game"
        game.mkdir()
        for name in ("game.exe", "dxgi.dll", "ReShade.ini"):
            (game / name).touch()
        dialog = self.dialog(install_dir=game, executable=str(game / "game.exe"))
        self.wait_for_scan(dialog)
        tab = dialog.dll_tab
        self.assertEqual(tab.findings_table.rowCount(), 1)
        self.assertEqual(
            tab.findings_table.item(0, 0).text(),
            "ReShade found: dxgi.dll + ReShade.ini",
        )
        button = tab.findings_table.cellWidget(0, 1)
        self.assertIsInstance(button, QPushButton)
        self.assertEqual(button.text(), "Add override n,b")
        button.click()
        self.assertEqual(tab.overrides(), {"dxgi": "n,b"})
        self.assertEqual(button.text(), "Added")
        self.assertFalse(button.isEnabled())

    def test_no_folder_to_scan(self):
        tab = self.dialog().dll_tab
        self.assertIn("no game folder", tab.scan_status.text())

    def test_dxvk_tab_values(self):
        dialog = self.dialog(
            dxvk_frame_rate=72,
            hide_nvidia_gpu=True,
            vkd3d_config="dxr,custom_flag",
            vkd3d_feature_level="12_2",
            dxvk_conf="dxgi.maxFrameLatency = 1\ndxvk.hud = fps\n",
        )
        tab = dialog.dxvk_tab
        self.assertTrue(tab.vkd3d_checks["dxr"].isChecked())
        self.assertEqual(tab.vkd3d_other.text(), "custom_flag")
        latency = tab.conf_widgets["dxgi.maxFrameLatency"]
        self.assertIsInstance(latency, QSpinBox)
        self.assertEqual(latency.value(), 1)
        self.assertEqual(tab.conf_extra.toPlainText(), "dxvk.hud = fps")
        values = dialog.values()
        self.assertEqual(values["dxvk_frame_rate"], 72)
        self.assertTrue(values["hide_nvidia_gpu"])
        self.assertEqual(values["vkd3d_config"], "dxr,custom_flag")
        self.assertEqual(values["vkd3d_feature_level"], "12_2")
        self.assertEqual(
            values["dxvk_conf"], "dxgi.maxFrameLatency = 1\n\ndxvk.hud = fps\n"
        )

        tab.vkd3d_checks["nodxr"].setChecked(True)
        anisotropy = tab.conf_widgets["d3d11.samplerAnisotropy"]
        anisotropy.setCurrentIndex(anisotropy.findData("16"))
        vendor = tab.conf_widgets["dxgi.customVendorId"]
        self.assertIsInstance(vendor, QLineEdit)
        vendor.setText("10DE")
        values = dialog.values()
        self.assertEqual(values["vkd3d_config"], "dxr,nodxr,custom_flag")
        self.assertIn("d3d11.samplerAnisotropy = 16\n", values["dxvk_conf"])
        self.assertIn("dxgi.customVendorId = 10de\n", values["dxvk_conf"])

    def test_wined3d_disables_dxvk_settings(self):
        dialog = self.dialog()
        tab = dialog.dxvk_tab
        self.assertTrue(tab.frame_rate.isEnabled())
        dialog.wined3d.setChecked(True)
        self.assertFalse(tab.frame_rate.isEnabled())
        self.assertFalse(tab.feature_level.isEnabled())
        self.assertFalse(tab.conf_extra.isEnabled())
        self.assertTrue(tab.hide_nvidia.isEnabled())
        tab.frame_rate.setValue(0)
        dialog.wined3d.setChecked(False)
        self.assertTrue(tab.frame_rate.isEnabled())

        dialog = self.dialog(use_wined3d=True, dxvk_frame_rate=60)
        self.assertFalse(dialog.dxvk_tab.frame_rate.isEnabled())
        self.assertIn("WineD3D", dialog.dxvk_tab.warnings.text())

    def test_native_profile_disables_tabs(self):
        dialog = self.dialog(use_native_runtime=True)
        for tab in (dialog.dll_tab, dialog.dxvk_tab):
            self.assertFalse(dialog.tabs.isTabEnabled(dialog.tabs.indexOf(tab)))
        self.assertEqual(dialog.dll_tab.scan_status.text(), "Not scanned")

    def test_conflict_warnings_follow_other_tabs(self):
        dialog = self.dialog(enable_gamescope=True, gamescope_fps_limit=30)
        tab = dialog.dxvk_tab
        self.assertTrue(tab.warnings.isHidden())
        tab.frame_rate.setValue(60)
        self.assertIn("Gamescope FPS limit (30)", tab.warnings.text())
        dialog.fps_limit.setValue(0)
        self.assertTrue(tab.warnings.isHidden())

        tab.hide_nvidia.setChecked(True)
        dialog.force_nvapi.setChecked(True)
        self.assertIn("Force NVAPI", tab.warnings.text())


class MainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)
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
        executable = self.tmp / "Library" / "Game" / "Game.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        self.game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            self.tmp / "Library",
            executable.parent,
            shortcut_exe=str(executable),
        )
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        self.window.games = [self.game]
        self.window.protons = [installation]
        self.window.default_proton = installation
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(self.game.label, self.game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.environment.stop()
        self.temporary.cleanup()

    def test_dialog_values_reach_the_profile_and_steam_options(self):
        dialog = MagicMock()
        dialog.exec.return_value = QDialog.Accepted
        dialog.values.return_value = {
            "dll_overrides": {"dxgi": "n,b"},
            "dxvk_frame_rate": 60,
            "vkd3d_feature_level": "12_1",
        }
        with patch(
            "proton_launcher.ui.RuntimeOptionsDialog", return_value=dialog
        ) as factory:
            self.window.configure_runtime_options()
        self.assertEqual(factory.call_args.kwargs["install_dir"], self.game.install_dir)
        profile = self.window._profile_from_ui()
        self.assertEqual(profile.dll_overrides, {"dxgi": "n,b"})
        self.assertEqual(profile.dxvk_frame_rate, 60)
        self.assertEqual(profile.vkd3d_feature_level, "12_1")

        self.window.environment_edit.setPlainText("WINEDLLOVERRIDES=winmm=n")
        self.window.copy_steam_launch_options()
        self.assertIn(
            "WINEDLLOVERRIDES='winmm=n;dxgi=n,b' %command%",
            QApplication.clipboard().text(),
        )


if __name__ == "__main__":
    unittest.main()
