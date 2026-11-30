# SPDX-License-Identifier: GPL-3.0-only
"""The "DXVK/VKD3D" tab of the Launch options dialog."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .dxvk_tuning import (
    DXVK_CONF_KEYS,
    FEATURE_LEVELS,
    MAX_FRAME_RATE,
    VKD3D_FLAG_NAMES,
    VKD3D_FLAGS,
    ConfKey,
    parse_dxvk_conf,
    render_dxvk_conf,
    tuning_warnings,
    vkd3d_flags,
)
from .models import LaunchProfile

WINED3D_TOOLTIP = (
    "WineD3D replaces DXVK and VKD3D-Proton, so these settings do not apply"
)


class DxvkTab(QWidget):
    """Edit the DXVK/VKD3D-Proton fields of a profile."""

    def __init__(self, profile: LaunchProfile, parent: QWidget | None = None):
        super().__init__(parent)
        self.profile = profile
        self._use_wined3d = profile.use_wined3d
        self._force_nvapi = profile.force_nvapi
        self._gamescope_fps_limit = profile.gamescope_fps_limit
        layout = QVBoxLayout(self)

        general = QGroupBox("Frame rate and GPU")
        general_form = QFormLayout(general)
        self.frame_rate = QSpinBox()
        self.frame_rate.setRange(0, MAX_FRAME_RATE)
        self.frame_rate.setSpecialValueText("Off")
        self.frame_rate.setSuffix(" FPS")
        self.frame_rate.setValue(profile.dxvk_frame_rate)
        self.frame_rate.setToolTip(
            "Limits Direct3D 8–12 games through DXVK and VKD3D-Proton; works "
            "without Gamescope. OpenGL and Vulkan games are not limited.\n"
            "Sets DXVK_FRAME_RATE, VKD3D_FRAME_RATE, and dxgi/d3d9.maxFrameRate "
            "in DXVK_CONFIG."
        )
        self.hide_nvidia = QCheckBox("Hide NVIDIA GPU")
        self.hide_nvidia.setChecked(profile.hide_nvidia_gpu)
        self.hide_nvidia.setToolTip(
            "Report the NVIDIA GPU as an AMD GPU to the game "
            "(PROTON_HIDE_NVIDIA_GPU=1). Proton ignores it while Force NVAPI is on."
        )
        general_form.addRow("FPS cap", self.frame_rate)
        general_form.addRow("NVIDIA", self.hide_nvidia)
        layout.addWidget(general)

        vkd3d = QGroupBox("VKD3D-Proton (Direct3D 12)")
        vkd3d_layout = QVBoxLayout(vkd3d)
        grid = QGridLayout()
        flags = vkd3d_flags(profile.vkd3d_config)
        self.vkd3d_checks: dict[str, QCheckBox] = {}
        for index, flag in enumerate(VKD3D_FLAGS):
            checkbox = QCheckBox(flag.label)
            checkbox.setChecked(flag.flag in flags)
            checkbox.setToolTip(f"{flag.tooltip}\nVKD3D_CONFIG={flag.flag}")
            self.vkd3d_checks[flag.flag] = checkbox
            grid.addWidget(checkbox, index // 2, index % 2)
        vkd3d_layout.addLayout(grid)
        vkd3d_form = QFormLayout()
        self.vkd3d_other = QLineEdit(
            ",".join(flag for flag in flags if flag not in VKD3D_FLAG_NAMES)
        )
        self.vkd3d_other.setPlaceholderText("Other VKD3D_CONFIG flags, comma-separated")
        self.feature_level = QComboBox()
        self.feature_level.addItem("Default", "")
        for level in FEATURE_LEVELS:
            self.feature_level.addItem(level.replace("_", "."), level)
        self.feature_level.setCurrentIndex(
            max(0, self.feature_level.findData(profile.vkd3d_feature_level))
        )
        self.feature_level.setToolTip(
            "Direct3D 12 feature level reported to the game (VKD3D_FEATURE_LEVEL)"
        )
        vkd3d_form.addRow("Other flags", self.vkd3d_other)
        vkd3d_form.addRow("Feature level", self.feature_level)
        vkd3d_layout.addLayout(vkd3d_form)
        layout.addWidget(vkd3d)

        conf = QGroupBox("dxvk.conf")
        conf_form = QFormLayout(conf)
        values, extra = parse_dxvk_conf(profile.dxvk_conf)
        self.conf_widgets: dict[str, QWidget] = {}
        for key in DXVK_CONF_KEYS:
            widget = self._conf_widget(key, values.get(key.key, ""))
            widget.setToolTip(f"{key.tooltip}\n{key.key}")
            self.conf_widgets[key.key] = widget
            conf_form.addRow(key.label, widget)
        self.conf_extra = QPlainTextEdit(extra)
        self.conf_extra.setPlaceholderText("Other dxvk.conf lines, key = value")
        self.conf_extra.setMaximumHeight(90)
        conf_form.addRow("Other settings", self.conf_extra)
        conf_note = QLabel(
            "Saved with the profile and passed to DXVK through DXVK_CONFIG_FILE."
        )
        conf_note.setWordWrap(True)
        conf_form.addRow("", conf_note)
        layout.addWidget(conf)

        self.warnings = QLabel()
        self.warnings.setWordWrap(True)
        layout.addWidget(self.warnings)
        layout.addStretch()

        self._dxvk_widgets: list[QWidget] = [
            self.frame_rate,
            *self.vkd3d_checks.values(),
            self.vkd3d_other,
            self.feature_level,
            *self.conf_widgets.values(),
            self.conf_extra,
        ]
        for widget in self._dxvk_widgets:
            self._connect(widget)
        self.hide_nvidia.toggled.connect(self.update_warnings)
        self._apply_wined3d()
        self.update_warnings()

    @staticmethod
    def _conf_widget(key: ConfKey, value: str) -> QWidget:
        if key.kind == "int":
            spin = QSpinBox()
            spin.setRange(0, key.maximum)
            spin.setSpecialValueText("Default")
            spin.setValue(int(value) if value else 0)
            return spin
        if key.kind == "hex4":
            edit = QLineEdit(value)
            edit.setPlaceholderText("Default")
            edit.setMaxLength(4)
            edit.setValidator(
                QRegularExpressionValidator(QRegularExpression("[0-9A-Fa-f]{0,4}"))
            )
            return edit
        combo = QComboBox()
        for choice, label in key.choices:
            combo.addItem(label, choice)
        combo.setCurrentIndex(max(0, combo.findData(value)))
        return combo

    def _connect(self, widget: QWidget) -> None:
        if isinstance(widget, QSpinBox):
            widget.valueChanged.connect(self.update_warnings)
        elif isinstance(widget, QComboBox):
            widget.currentIndexChanged.connect(self.update_warnings)
        elif isinstance(widget, QCheckBox):
            widget.toggled.connect(self.update_warnings)
        elif isinstance(widget, QLineEdit | QPlainTextEdit):
            widget.textChanged.connect(self.update_warnings)

    @staticmethod
    def _conf_value(key: ConfKey, widget: QWidget) -> str:
        if isinstance(widget, QSpinBox):
            return str(widget.value()) if widget.value() else ""
        if isinstance(widget, QLineEdit):
            text = widget.text().strip().lower()
            return text if len(text) == 4 else ""
        if isinstance(widget, QComboBox):
            return str(widget.currentData() or "")
        return ""

    def conf_text(self) -> str:
        values = {
            key.key: self._conf_value(key, self.conf_widgets[key.key])
            for key in DXVK_CONF_KEYS
        }
        return render_dxvk_conf(values, self.conf_extra.toPlainText())

    def vkd3d_text(self) -> str:
        flags = [flag for flag, box in self.vkd3d_checks.items() if box.isChecked()]
        for flag in vkd3d_flags(self.vkd3d_other.text()):
            if flag not in flags:
                flags.append(flag)
        return ",".join(flags)

    def values(self) -> dict[str, object]:
        return {
            "dxvk_frame_rate": self.frame_rate.value(),
            "hide_nvidia_gpu": self.hide_nvidia.isChecked(),
            "vkd3d_config": self.vkd3d_text(),
            "vkd3d_feature_level": str(self.feature_level.currentData() or ""),
            "dxvk_conf": self.conf_text(),
        }

    # Settings from other tabs

    def set_wined3d(self, enabled: bool) -> None:
        self._use_wined3d = enabled
        self._apply_wined3d()
        self.update_warnings()

    def set_force_nvapi(self, enabled: bool) -> None:
        self._force_nvapi = enabled
        self.update_warnings()

    def set_gamescope_fps_limit(self, value: int) -> None:
        self._gamescope_fps_limit = value
        self.update_warnings()

    def _apply_wined3d(self) -> None:
        for widget in self._dxvk_widgets:
            widget.setEnabled(not self._use_wined3d)
        tooltip = WINED3D_TOOLTIP if self._use_wined3d else ""
        for group in self.findChildren(QGroupBox):
            if group.title() != "Frame rate and GPU":
                group.setToolTip(tooltip)

    def update_warnings(self, *_args) -> None:
        current = replace(
            self.profile,
            **self.values(),
            use_wined3d=self._use_wined3d,
            force_nvapi=self._force_nvapi,
            gamescope_fps_limit=self._gamescope_fps_limit,
        )
        messages = tuning_warnings(current)
        self.warnings.setText("\n".join(f"⚠ {message}" for message in messages))
        self.warnings.setVisible(bool(messages))
