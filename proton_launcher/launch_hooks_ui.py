# SPDX-License-Identifier: GPL-3.0-only
"""The Commands tab of the launch options dialog (see launch_hooks.py)."""

from __future__ import annotations

import shlex
from collections.abc import Mapping

from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .launch_hooks import (
    MAX_TIMEOUT,
    MIN_TIMEOUT,
    describe_commands,
    wrapper_arguments,
)
from .models import LaunchProfile

VARIABLES = (
    "PL_GAME_NAME",
    "PL_GAME_KEY",
    "PL_STEAM_APP_ID",
    "PL_PROFILE",
    "PL_PREFIX",
    "PL_INSTALL_DIR",
    "PL_EXE",
    "PL_LAUNCH_METHOD",
)


def _command_editor(text: str, placeholder: str) -> QPlainTextEdit:
    editor = QPlainTextEdit(text)
    editor.setPlaceholderText(placeholder)
    editor.setTabChangesFocus(True)
    line = editor.fontMetrics().lineSpacing()
    editor.setFixedHeight(line * 4 + 12)
    return editor


def _timeout_spin(value: int) -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(MIN_TIMEOUT, MAX_TIMEOUT)
    spin.setSuffix(" s")
    spin.setValue(max(MIN_TIMEOUT, min(MAX_TIMEOUT, value)))
    return spin


def _note(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: palette(mid);")
    return label


class CommandsTab(QWidget):
    """Pre-launch and post-exit commands and the wrapper.

    ``template=True`` is for Settings → New game defaults, which can hold a
    wrapper but no pre-launch or post-exit commands.
    """

    def __init__(self, profile: LaunchProfile, template: bool = False, parent=None):
        super().__init__(parent)
        self.template = template
        layout = QVBoxLayout(self)
        layout.addWidget(
            _note(
                "These run on this computer with your permissions, outside the "
                "Wine prefix and any container. Only enter commands you trust."
            )
        )

        self.before_group = QGroupBox("Before launch")
        before = QFormLayout(self.before_group)
        self.pre_launch = _command_editor(
            profile.pre_launch_command, 'For example: notify-send "$PL_GAME_NAME"'
        )
        self.pre_launch_abort = QCheckBox("Abort the launch if it fails")
        self.pre_launch_abort.setChecked(profile.pre_launch_abort_on_failure)
        self.pre_launch_abort.setToolTip(
            "A non-zero exit code or the timeout stops the launch. When off, the "
            "failure is logged and the game starts anyway."
        )
        self.pre_launch_timeout = _timeout_spin(profile.pre_launch_timeout)
        before.addRow("Command", self.pre_launch)
        before.addRow("", self.pre_launch_abort)
        before.addRow("Timeout", self.pre_launch_timeout)
        layout.addWidget(self.before_group)

        self.after_group = QGroupBox("After the game exits")
        after = QFormLayout(self.after_group)
        self.post_exit = _command_editor(
            profile.post_exit_command, "Runs after the save backup, if one is made"
        )
        self.post_exit_timeout = _timeout_spin(profile.post_exit_timeout)
        after.addRow("Command", self.post_exit)
        after.addRow("Timeout", self.post_exit_timeout)
        layout.addWidget(self.after_group)
        variables = _note(
            "Both run with /bin/sh -c, so shell syntax works. The launch is "
            "described in environment variables; quote them: "
            + ", ".join(VARIABLES)
            + ". The post-exit command also gets PL_EXIT_CODE and PL_SESSION_ID."
        )
        layout.addWidget(variables)

        wrapper_group = QGroupBox("Wrapper")
        wrapper = QFormLayout(wrapper_group)
        self.wrapper = QLineEdit(profile.wrapper_command)
        self.wrapper.setPlaceholderText("For example: obs-gamecapture")
        self.wrapper_status = QLabel()
        self.wrapper_status.setWordWrap(True)
        wrapper.addRow("Command", self.wrapper)
        wrapper.addRow("", self.wrapper_status)
        order = (
            "A program and its arguments, not a shell command. Order: "
            "[Gamescope …] [gamemoderun] WRAPPER [mangohud] Proton (or the "
            "Steam Linux Runtime). Follow-up programs and WeMod itself do not "
            "use it."
        )
        if profile.launch_through_steam:
            order += " It does not apply to Launch through Steam."
        wrapper.addRow("", _note(order))
        layout.addWidget(wrapper_group)
        self.wrapper.textChanged.connect(self._update_wrapper_status)
        self._update_wrapper_status()

        if template:
            self.before_group.hide()
            self.after_group.hide()
            variables.hide()
            layout.insertWidget(
                1,
                _note(
                    "Pre-launch and post-exit commands are set for each game, "
                    "not as defaults. A wrapper set here is used by every new "
                    "game."
                ),
            )
        layout.addStretch()

    def _update_wrapper_status(self, *_args) -> None:
        text = self.wrapper.text().strip()
        if not text:
            self.wrapper_status.setText("No wrapper")
            self.wrapper_status.setStyleSheet("color: palette(mid);")
            return
        try:
            arguments = wrapper_arguments(
                LaunchProfile("", "", "", wrapper_command=text)
            )
        except ValueError as error:
            self.wrapper_status.setText(str(error))
            self.wrapper_status.setStyleSheet("color: #c0392b;")
            return
        self.wrapper_status.setText("Runs: " + shlex.join(arguments) + " …")
        self.wrapper_status.setStyleSheet("color: palette(mid);")

    def values(self) -> dict[str, object]:
        values: dict[str, object] = {"wrapper_command": self.wrapper.text().strip()}
        if not self.template:
            values.update(
                pre_launch_command=self.pre_launch.toPlainText().strip(),
                pre_launch_abort_on_failure=self.pre_launch_abort.isChecked(),
                pre_launch_timeout=self.pre_launch_timeout.value(),
                post_exit_command=self.post_exit.toPlainText().strip(),
                post_exit_timeout=self.post_exit_timeout.value(),
            )
        return values


def ask_import_commands(parent, commands: Mapping[str, str]) -> bool | None:
    """Ask whether to import a profile file's host commands.

    Returns True to import them, False to leave them out (the default
    button), None to cancel the import. Without commands, returns False.
    """
    if not commands:
        return False
    box = QMessageBox(
        QMessageBox.Warning,
        "Import profile",
        "This profile runs commands on your computer:\n\n"
        + "\n".join(describe_commands(commands))
        + "\n\nImport them only if you wrote them or trust whoever did. "
        "Without them, the rest of the profile is imported.",
        QMessageBox.Cancel,
        parent,
    )
    without = box.addButton("Import without commands", QMessageBox.AcceptRole)
    with_commands = box.addButton("Import with commands", QMessageBox.DestructiveRole)
    box.setDefaultButton(without)
    box.setEscapeButton(QMessageBox.Cancel)
    box.exec()
    clicked = box.clickedButton()
    if clicked is with_commands:
        return True
    if clicked is without:
        return False
    return None
