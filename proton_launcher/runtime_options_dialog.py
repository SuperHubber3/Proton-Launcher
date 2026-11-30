# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .dll_overrides_tab import DllOverridesTab
from .dxvk_tab import DxvkTab
from .gpus import GpuDevice, detect_gpus, nvidia_selectable, nvidia_vulkan_only
from .launch_hooks_ui import CommandsTab
from .models import LaunchProfile
from .performance_dialog import record_performance_checkbox
from .upscalers import (
    UPSCALER_SWITCHES,
    detect_lsfg,
    lsfg_config_path,
    lsfg_profile_names,
    supported_switches,
)

DISCRETE_GPU_CHOICE = "switcheroo"


class RuntimeOptionsDialog(QDialog):
    def __init__(
        self,
        profile: LaunchProfile,
        parent=None,
        gpus: list[GpuDevice] | None = None,
        proton_path: str = "",
        template: bool = False,
        install_dir: Path | None = None,
    ):
        """``template=True`` edits Settings → New game defaults: the Commands
        tab then holds only the wrapper. ``install_dir`` is the game folder
        the DLL overrides tab scans for drop-in mods."""
        super().__init__(parent)
        self.gpus = detect_gpus() if gpus is None else gpus
        self.proton_path = proton_path or profile.proton_path
        self.setWindowTitle("Launch options")
        self.resize(640, 700)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._general_tab(profile), "General")
        self.tabs.addTab(self._gamescope_tab(profile), "Gamescope")
        self.tabs.addTab(self._troubleshooting_tab(profile), "Troubleshooting")
        self.tabs.addTab(self._upscaling_tab(profile), "Upscaling")
        # Pre-launch and post-exit commands and the wrapper (launch_hooks.py).
        self.commands = CommandsTab(profile, template=template)
        self.tabs.addTab(self.commands, "Commands")
        # DLL overrides and DXVK/VKD3D-Proton tuning (dll_overrides_tab.py,
        # dxvk_tab.py); neither applies to native launches.
        self.dll_tab = DllOverridesTab(
            profile, install_dir, scan=not template and not profile.use_native_runtime
        )
        self.tabs.addTab(self.dll_tab, "DLL overrides")
        self.dxvk_tab = DxvkTab(profile)
        self.tabs.addTab(self.dxvk_tab, "DXVK/VKD3D")
        self.wined3d.toggled.connect(self.dxvk_tab.set_wined3d)
        self.force_nvapi.toggled.connect(self.dxvk_tab.set_force_nvapi)
        if profile.enable_gamescope:
            self.fps_limit.valueChanged.connect(self.dxvk_tab.set_gamescope_fps_limit)
        if profile.use_native_runtime:
            for tab in (self.dll_tab, self.dxvk_tab):
                index = self.tabs.indexOf(tab)
                self.tabs.setTabEnabled(index, False)
                self.tabs.setTabToolTip(
                    index, "These options only apply to Proton and Wine programs"
                )
        if template:
            # DLL overrides name DLLs in one game's folder: not a default.
            index = self.tabs.indexOf(self.dll_tab)
            self.tabs.setTabEnabled(index, False)
            self.tabs.setTabToolTip(index, "DLL overrides are set for each game")
        if profile.launch_wemod:
            self.tabs.setTabEnabled(1, False)
            self.tabs.setTabToolTip(
                1, "Unavailable because Gamescope is incompatible with WeMod"
            )
        if profile.use_native_runtime:
            self.tabs.setTabEnabled(2, False)
            self.tabs.setTabToolTip(
                2, "These options only apply to Proton and Wine programs"
            )

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs)
        layout.addWidget(buttons)

    @staticmethod
    def _spin(value: int, maximum: int = 16384, automatic: bool = True) -> QSpinBox:
        widget = QSpinBox()
        widget.setRange(0, maximum)
        if automatic:
            widget.setSpecialValueText("Automatic")
        widget.setValue(value)
        return widget

    def _general_tab(self, profile: LaunchProfile) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        self.gpu = self._gpu_combo(profile)
        self.hdr = QCheckBox("Enable HDR (also enables native Wayland)")
        self.hdr.setChecked(profile.enable_hdr)
        self.force_nvapi = QCheckBox("Force NVAPI")
        self.force_nvapi.setChecked(profile.force_nvapi)
        self.raw_input = QCheckBox("Use unaccelerated mouse input on native Wayland")
        self.raw_input.setChecked(profile.enable_wayland_raw_input)
        if profile.launch_wemod:
            unavailable = (
                "Unavailable with WeMod because WeMod and the game share one Wine "
                "display driver"
            )
            for widget in (self.hdr, self.raw_input):
                widget.setEnabled(False)
                widget.setToolTip(unavailable)
        self.sdl_input = QCheckBox("Prefer SDL controller input")
        self.sdl_input.setChecked(profile.prefer_sdl_input)
        self.dxvk_hud = QComboBox()
        for label, value in (
            ("Off", "off"),
            ("FPS", "fps"),
            ("GPU and FPS", "1"),
            ("Full", "full"),
        ):
            self.dxvk_hud.addItem(label, value)
        self.dxvk_hud.setCurrentIndex(max(0, self.dxvk_hud.findData(profile.dxvk_hud)))
        if profile.use_native_runtime:
            self.hdr.setText("Enable HDR through Gamescope")
            unavailable = "This option only applies to Proton and Wine programs"
            for widget in (
                self.force_nvapi,
                self.raw_input,
                self.sdl_input,
                self.dxvk_hud,
            ):
                widget.setEnabled(False)
                widget.setToolTip(unavailable)
        form.addRow("GPU", self.gpu)
        form.addRow("HDR", self.hdr)
        form.addRow("NVIDIA", self.force_nvapi)
        form.addRow("Mouse", self.raw_input)
        form.addRow("Controller", self.sdl_input)
        form.addRow("DXVK HUD", self.dxvk_hud)
        self.record_performance = record_performance_checkbox(profile)
        form.addRow("MangoHud", self.record_performance)
        return tab

    def _gpu_combo(self, profile: LaunchProfile) -> QComboBox:
        combo = QComboBox()
        combo.addItem("System default", "")
        combo.setItemData(
            0, "Let the system and graphics drivers choose", Qt.ToolTipRole
        )
        combo.addItem("Discrete GPU (switcheroo-control)", DISCRETE_GPU_CHOICE)
        combo.setItemData(
            1,
            "Run through switcherooctl, which picks the first discrete GPU",
            Qt.ToolTipRole,
        )
        if not shutil.which("switcherooctl"):
            item = combo.model().item(1)
            if item is not None and not profile.prefer_discrete_gpu:
                item.setEnabled(False)
            combo.setItemData(1, "switcherooctl is not installed", Qt.ToolTipRole)
        for gpu in self.gpus:
            combo.addItem(gpu.label, gpu.slot)
            tooltip = f"PCI {gpu.slot} · {gpu.vendor_id}:{gpu.device_id} · {gpu.driver}"
            if not nvidia_selectable(gpu, self.gpus):
                item = combo.model().item(combo.count() - 1)
                if item is not None and profile.gpu_device.strip().lower() != gpu.slot:
                    item.setEnabled(False)
                tooltip = (
                    "Choosing one of several NVIDIA GPUs needs Mesa's "
                    "device-select Vulkan layer, which is not installed\n" + tooltip
                )
            elif nvidia_vulkan_only(gpu, self.gpus):
                tooltip = (
                    "Selects this GPU for Vulkan games (DXVK, VKD3D); OpenGL "
                    "games use the NVIDIA driver's default GPU\n" + tooltip
                )
            combo.setItemData(combo.count() - 1, tooltip, Qt.ToolTipRole)
        selected = profile.gpu_device.strip().lower()
        if selected:
            index = combo.findData(selected)
            if index < 0:
                combo.addItem(f"Missing GPU ({selected})", selected)
                index = combo.count() - 1
                combo.setItemData(
                    index,
                    "This GPU is not detected; launches fail until you choose "
                    "another GPU",
                    Qt.ToolTipRole,
                )
            combo.setCurrentIndex(index)
        elif profile.prefer_discrete_gpu:
            combo.setCurrentIndex(1)
        return combo

    def _gamescope_tab(self, profile: LaunchProfile) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        available = shutil.which("gamescope")
        status = QLabel(
            f"Found {available}" if available else "Gamescope is not installed"
        )
        form.addRow("Status", status)
        self.gamescope_mode = QComboBox()
        for label, value in (
            ("Borderless", "borderless"),
            ("Fullscreen", "fullscreen"),
            ("Windowed", "windowed"),
        ):
            self.gamescope_mode.addItem(label, value)
        self.gamescope_mode.setCurrentIndex(
            max(0, self.gamescope_mode.findData(profile.gamescope_window_mode))
        )
        self.game_width = self._spin(profile.gamescope_game_width)
        self.game_height = self._spin(profile.gamescope_game_height)
        self.output_width = self._spin(profile.gamescope_output_width)
        self.output_height = self._spin(profile.gamescope_output_height)
        self.refresh_rate = self._spin(profile.gamescope_refresh_rate, 1000)
        self.fps_limit = self._spin(profile.gamescope_fps_limit, 1000)
        self.gamescope_scaler = QComboBox()
        for value in ("auto", "integer", "fit", "fill", "stretch"):
            self.gamescope_scaler.addItem(value.capitalize(), value)
        self.gamescope_scaler.setCurrentIndex(
            max(0, self.gamescope_scaler.findData(profile.gamescope_scaler))
        )
        self.gamescope_filter = QComboBox()
        for value in ("linear", "nearest", "fsr", "nis", "pixel"):
            self.gamescope_filter.addItem(value.upper(), value)
        self.gamescope_filter.setCurrentIndex(
            max(0, self.gamescope_filter.findData(profile.gamescope_filter))
        )
        self.sharpness = self._spin(profile.gamescope_sharpness, 20, automatic=False)
        self.adaptive_sync = QCheckBox("Allow adaptive sync")
        self.adaptive_sync.setChecked(profile.gamescope_adaptive_sync)
        self.gamescope_extra = QLineEdit(profile.gamescope_extra_arguments)
        self.gamescope_extra.setPlaceholderText("Additional Gamescope arguments")

        game_size = QHBoxLayout()
        game_size.addWidget(self.game_width)
        game_size.addWidget(QLabel("×"))
        game_size.addWidget(self.game_height)
        output_size = QHBoxLayout()
        output_size.addWidget(self.output_width)
        output_size.addWidget(QLabel("×"))
        output_size.addWidget(self.output_height)
        form.addRow("Window mode", self.gamescope_mode)
        form.addRow("Game resolution", game_size)
        form.addRow("Output resolution", output_size)
        form.addRow("Refresh rate", self.refresh_rate)
        form.addRow("FPS limit", self.fps_limit)
        form.addRow("Scaling", self.gamescope_scaler)
        form.addRow("Filter", self.gamescope_filter)
        form.addRow("FSR/NIS sharpness", self.sharpness)
        form.addRow("", self.adaptive_sync)
        form.addRow("Extra arguments", self.gamescope_extra)
        return tab

    def _troubleshooting_tab(self, profile: LaunchProfile) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        self.disable_esync = QCheckBox("Disable Esync")
        self.disable_esync.setChecked(profile.disable_esync)
        self.disable_fsync = QCheckBox("Disable Fsync")
        self.disable_fsync.setChecked(profile.disable_fsync)
        self.wined3d = QCheckBox("Use WineD3D instead of DXVK")
        self.wined3d.setChecked(profile.use_wined3d)
        self.proton_log = QCheckBox("Write a Proton log")
        self.proton_log.setChecked(profile.enable_proton_log)
        self.large_address = QCheckBox("Force large-address-aware mode")
        self.large_address.setChecked(profile.force_large_address_aware)
        self.wine_debug = QLineEdit(profile.wine_debug)
        self.wine_debug.setPlaceholderText("For example: +relay,+seh")
        for widget in (
            self.disable_esync,
            self.disable_fsync,
            self.wined3d,
            self.proton_log,
            self.large_address,
        ):
            form.addRow("", widget)
        form.addRow("Wine debug channels", self.wine_debug)
        note = QLabel(
            "These switches are compatibility tools, not general performance boosts."
        )
        note.setWordWrap(True)
        form.addRow("", note)
        return tab

    def _upscaling_tab(self, profile: LaunchProfile) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        proton_group = QGroupBox("Proton upscaler upgrades")
        proton_form = QVBoxLayout(proton_group)
        supported = (
            set()
            if profile.use_native_runtime or not self.proton_path
            else supported_switches(self.proton_path)
        )
        self.upscaler_checks: dict[str, QCheckBox] = {}
        for switch in UPSCALER_SWITCHES:
            checkbox = QCheckBox(switch.label)
            checkbox.setChecked(bool(getattr(profile, switch.field)))
            tooltip = f"{switch.tooltip}\n{switch.variable}=1"
            if switch.variable not in supported:
                checkbox.setEnabled(False)
                tooltip = (
                    "Requires the native Linux runtime to be off"
                    if profile.use_native_runtime
                    else "The selected Proton build does not support this; use "
                    "GE-Proton, Proton-CachyOS, DW-Proton or Proton-EM"
                ) + f"\n{switch.variable}"
            checkbox.setToolTip(tooltip)
            self.upscaler_checks[switch.field] = checkbox
            proton_form.addWidget(checkbox)
        note = QLabel(
            "Upgrades download DLLs on first launch. To pin a version, add it to "
            "the profile environment, for example PROTON_DLSS_UPGRADE=310.2.1.0."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        proton_form.addWidget(note)
        layout.addWidget(proton_group)

        lsfg_group = QGroupBox("Lossless Scaling frame generation (lsfg-vk)")
        lsfg_form = QFormLayout(lsfg_group)
        install = detect_lsfg()
        if install is None:
            status = "lsfg-vk is not installed"
        elif install.legacy:
            status = f"lsfg-vk 1.x found ({install.manifest}); 2.0 or newer is needed"
        else:
            status = f"lsfg-vk {install.version or '2'} found"
        lsfg_form.addRow("Status", QLabel(status))
        self.lsfg_mode = QComboBox()
        for label, value in (
            ("Use lsfg-vk configuration", "auto"),
            ("Disabled for this game", "off"),
            ("Use a configured profile", "profile"),
            ("Custom settings", "custom"),
        ):
            self.lsfg_mode.addItem(label, value)
        self.lsfg_mode.setItemData(
            0,
            f"Profiles in {lsfg_config_path()} decide by executable name",
            Qt.ToolTipRole,
        )
        self.lsfg_profile = QComboBox()
        self.lsfg_profile.setEditable(True)
        self.lsfg_profile.addItems(lsfg_profile_names())
        self.lsfg_profile.setCurrentText(profile.lsfg_profile)
        self.lsfg_multiplier = self._spin(profile.lsfg_multiplier, 20, automatic=False)
        self.lsfg_multiplier.setMinimum(2)
        self.lsfg_multiplier.setSuffix("×")
        self.lsfg_flow_scale = self._spin(profile.lsfg_flow_scale, 100, automatic=False)
        self.lsfg_flow_scale.setMinimum(25)
        self.lsfg_flow_scale.setSuffix("%")
        self.lsfg_performance = QCheckBox("Performance mode (lighter model)")
        self.lsfg_performance.setChecked(profile.lsfg_performance_mode)
        lsfg_form.addRow("Mode", self.lsfg_mode)
        lsfg_form.addRow("Profile", self.lsfg_profile)
        lsfg_form.addRow("Multiplier", self.lsfg_multiplier)
        lsfg_form.addRow("Flow scale", self.lsfg_flow_scale)
        lsfg_form.addRow("", self.lsfg_performance)
        self.lsfg_mode.currentIndexChanged.connect(self._lsfg_mode_changed)
        self.lsfg_mode.setCurrentIndex(
            max(0, self.lsfg_mode.findData(profile.lsfg_mode))
        )
        self._lsfg_mode_changed()
        if install is None or install.legacy:
            for widget in (self.lsfg_mode, self.lsfg_profile):
                widget.setEnabled(profile.lsfg_mode != "auto")
        layout.addWidget(lsfg_group)
        layout.addStretch()
        return tab

    def _lsfg_mode_changed(self, *_args) -> None:
        mode = self.lsfg_mode.currentData()
        self.lsfg_profile.setEnabled(mode == "profile")
        for widget in (
            self.lsfg_multiplier,
            self.lsfg_flow_scale,
            self.lsfg_performance,
        ):
            widget.setEnabled(mode == "custom")

    def values(self) -> dict[str, object]:
        return {
            **self.dll_tab.values(),
            **self.dxvk_tab.values(),
            **{
                field: checkbox.isChecked()
                for field, checkbox in self.upscaler_checks.items()
            },
            "lsfg_mode": str(self.lsfg_mode.currentData()),
            "lsfg_profile": self.lsfg_profile.currentText().strip(),
            "lsfg_multiplier": self.lsfg_multiplier.value(),
            "lsfg_flow_scale": self.lsfg_flow_scale.value(),
            "lsfg_performance_mode": self.lsfg_performance.isChecked(),
            "prefer_discrete_gpu": self.gpu.currentData() == DISCRETE_GPU_CHOICE,
            "gpu_device": (
                ""
                if self.gpu.currentData() == DISCRETE_GPU_CHOICE
                else str(self.gpu.currentData())
            ),
            "enable_hdr": self.hdr.isChecked(),
            "force_nvapi": self.force_nvapi.isChecked(),
            "enable_wayland_raw_input": self.raw_input.isChecked(),
            "prefer_sdl_input": self.sdl_input.isChecked(),
            "dxvk_hud": str(self.dxvk_hud.currentData()),
            "record_performance": self.record_performance.isChecked(),
            "gamescope_window_mode": str(self.gamescope_mode.currentData()),
            "gamescope_game_width": self.game_width.value(),
            "gamescope_game_height": self.game_height.value(),
            "gamescope_output_width": self.output_width.value(),
            "gamescope_output_height": self.output_height.value(),
            "gamescope_refresh_rate": self.refresh_rate.value(),
            "gamescope_fps_limit": self.fps_limit.value(),
            "gamescope_scaler": str(self.gamescope_scaler.currentData()),
            "gamescope_filter": str(self.gamescope_filter.currentData()),
            "gamescope_sharpness": self.sharpness.value(),
            "gamescope_adaptive_sync": self.adaptive_sync.isChecked(),
            "gamescope_extra_arguments": self.gamescope_extra.text(),
            "disable_esync": self.disable_esync.isChecked(),
            "disable_fsync": self.disable_fsync.isChecked(),
            "use_wined3d": self.wined3d.isChecked(),
            "enable_proton_log": self.proton_log.isChecked(),
            "force_large_address_aware": self.large_address.isChecked(),
            "wine_debug": self.wine_debug.text(),
            **self.commands.values(),
        }
