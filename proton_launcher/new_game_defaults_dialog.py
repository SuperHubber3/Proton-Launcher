# SPDX-License-Identifier: GPL-3.0-only
"""Settings → New game defaults (see new_game_defaults.py)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .launch_history import PROFILE_FIELDS, format_value
from .models import LaunchProfile
from .new_game_defaults import (
    template_fields,
    template_from_profile,
    template_profile,
)
from .runner import parse_environment_text
from .runtime_options_dialog import RuntimeOptionsDialog

# Options the main window shows as checkboxes rather than in Configure.
MAIN_WINDOW_SWITCHES = (
    ("enable_gamemode", "GameMode"),
    ("enable_mangohud", "MangoHud"),
    ("enable_gamescope", "Gamescope"),
    ("enable_wayland", "Native Wayland"),
)


def summary_lines(template: dict[str, Any]) -> list[str]:
    """``Label: value`` for each field the template sets."""
    lines = []
    for name, value in template.items():
        label = PROFILE_FIELDS.get(name, ("", ""))[1] or name.replace("_", " ")
        if name == "environment_text":
            count = len([line for line in str(value).splitlines() if line.strip()])
            lines.append(f"{label}: {count} line{'s' if count != 1 else ''}")
            continue
        lines.append(f"{label}: {format_value(name, value)}")
    return lines


class NewGameDefaultsTab(QWidget):
    """Edit the profile template a newly found game's Default profile uses."""

    def __init__(self, template: dict[str, Any], parent=None):
        super().__init__(parent)
        self.profile: LaunchProfile = template_profile(template)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "A game's first profile starts with these options. Games you "
            "already have keep their profiles. Executables, arguments, the "
            "Proton build, DLL overrides, follow-up launches and "
            "pre-launch/post-exit commands are set for each game."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.switches: dict[str, QCheckBox] = {}
        row = QHBoxLayout()
        for name, label in MAIN_WINDOW_SWITCHES:
            checkbox = QCheckBox(label)
            checkbox.setChecked(bool(getattr(self.profile, name)))
            self.switches[name] = checkbox
            row.addWidget(checkbox)
        row.addStretch()
        form.addRow("Start with", row)
        self.environment = QPlainTextEdit(self.profile.environment_text)
        self.environment.setPlaceholderText("NAME=value, one per line")
        self.environment.setFixedHeight(
            self.environment.fontMetrics().lineSpacing() * 4 + 12
        )
        form.addRow("Environment", self.environment)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        self.options_button = QPushButton("Launch options…")
        self.options_button.setToolTip(
            "GPU, HDR, DXVK HUD, Gamescope size and refresh rate, upscaling, "
            "troubleshooting switches and the wrapper command"
        )
        self.options_button.clicked.connect(self.edit_options)
        self.reset_button = QPushButton("Reset to built-in defaults")
        self.reset_button.clicked.connect(self.reset)
        buttons.addWidget(self.options_button)
        buttons.addWidget(self.reset_button)
        buttons.addStretch()
        layout.addLayout(buttons)

        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        layout.addStretch()
        for checkbox in self.switches.values():
            checkbox.toggled.connect(self._update_summary)
        self.environment.textChanged.connect(self._update_summary)
        self._update_summary()

    def _current(self) -> LaunchProfile:
        return replace(
            self.profile,
            environment_text=self.environment.toPlainText().strip(),
            **{name: box.isChecked() for name, box in self.switches.items()},
        )

    def options_dialog(self) -> QDialog:
        return RuntimeOptionsDialog(self._current(), self, template=True)

    def edit_options(self) -> None:
        dialog = self.options_dialog()
        if dialog.exec() != QDialog.Accepted:
            return
        self.apply_options(dialog.values())

    def apply_options(self, values: dict[str, Any]) -> None:
        allowed = set(template_fields())
        self.profile = replace(
            self._current(),
            **{name: value for name, value in values.items() if name in allowed},
        )
        if self.profile.enable_hdr:
            # As in the main window: HDR runs through native Wayland.
            self.switches["enable_wayland"].setChecked(True)
        self._update_summary()

    def reset(self) -> None:
        self.profile = LaunchProfile("", "New game defaults", "")
        for name, checkbox in self.switches.items():
            checkbox.setChecked(bool(getattr(self.profile, name)))
        self.environment.setPlainText("")
        self._update_summary()

    def _update_summary(self, *_args) -> None:
        template = template_from_profile(self._current())
        lines = summary_lines(template)
        self.summary.setText(
            "New games start with:\n" + "\n".join(f"  • {line}" for line in lines)
            if lines
            else "New games start with the built-in defaults."
        )

    def values(self) -> dict[str, Any]:
        """The template to store; raises ValueError for invalid environment."""
        current = self._current()
        parse_environment_text(current.environment_text)
        return template_from_profile(current)
