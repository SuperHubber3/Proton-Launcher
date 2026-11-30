# SPDX-License-Identifier: GPL-3.0-only
"""The "DLL overrides" tab of the Launch options dialog."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .dll_overrides import MODES, game_dll_overrides, normalize_name
from .dropin_dlls import DropInFinding, scan_game_folder
from .models import LaunchProfile
from .util import expanded_path


class _ScanSignals(QObject):
    finished = Signal(int, object)


class _ScanTask(QRunnable):
    """List the game folders off the GUI thread."""

    def __init__(
        self,
        generation: int,
        executable: Path | None,
        install_dir: Path | None,
        signals: _ScanSignals,
    ):
        super().__init__()
        self.generation = generation
        self.executable = executable
        self.install_dir = install_dir
        self.signals = signals

    def run(self) -> None:
        try:
            findings = scan_game_folder(self.executable, self.install_dir)
        except Exception:  # noqa: BLE001 - a failed scan shows no findings
            findings = []
        try:
            self.signals.finished.emit(self.generation, findings)
        except RuntimeError:
            pass  # The dialog closed during the scan.


def _parse_environment(text: str) -> dict[str, str]:
    from .runner import parse_environment_text

    try:
        return parse_environment_text(text)
    except ValueError:
        return {}


class DllOverridesTab(QWidget):
    """Edit ``LaunchProfile.dll_overrides`` and suggest overrides for mods."""

    def __init__(
        self,
        profile: LaunchProfile,
        install_dir: Path | None = None,
        parent: QWidget | None = None,
        scan: bool = True,
    ):
        super().__init__(parent)
        self.profile = profile
        self.install_dir = install_dir
        self.executable = (
            expanded_path(profile.executable)
            if profile.mode == "executable" and profile.executable.strip()
            else None
        )
        self.findings: list[DropInFinding] = []
        self._generation = 0
        self._signals = _ScanSignals(self)
        self._signals.finished.connect(self._scan_finished)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Load order for single DLLs, merged into WINEDLLOVERRIDES. An entry "
            "here wins over WINEDLLOVERRIDES in the profile environment, which "
            "wins over the online-fix defaults."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["DLL", "Load order"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeToContents
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.itemChanged.connect(self._update_result)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.add_button = QPushButton("Add")
        self.add_button.clicked.connect(self._add_clicked)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self.remove_selected)
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.remove_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.result = QLabel()
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.result)

        group = QGroupBox("Drop-in DLLs in the game folder")
        group_layout = QVBoxLayout(group)
        status_row = QHBoxLayout()
        self.scan_status = QLabel()
        self.scan_status.setWordWrap(True)
        self.rescan_button = QPushButton("Scan again")
        self.rescan_button.clicked.connect(self.start_scan)
        status_row.addWidget(self.scan_status, 1)
        status_row.addWidget(self.rescan_button)
        group_layout.addLayout(status_row)
        self.findings_table = QTableWidget(0, 2)
        self.findings_table.setHorizontalHeaderLabels(["Finding", ""])
        self.findings_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.Stretch
        )
        self.findings_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeToContents
        )
        self.findings_table.verticalHeader().setVisible(False)
        self.findings_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.findings_table.setWordWrap(True)
        group_layout.addWidget(self.findings_table)
        layout.addWidget(group)

        for name, mode in profile.dll_overrides.items():
            self.add_row(name, mode)
        self._update_result()
        if scan:
            self.start_scan()
        else:
            self.scan_status.setText("Not scanned")

    # Override table

    def add_row(self, name: str = "", mode: str = "n,b") -> int:
        row = self.table.rowCount()
        self.table.blockSignals(True)
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(name))
        self.table.blockSignals(False)
        combo = QComboBox()
        for value, label in MODES:
            combo.addItem(label, value)
        index = combo.findData(mode)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.currentIndexChanged.connect(self._mode_changed)
        self.table.setCellWidget(row, 1, combo)
        return row

    def _add_clicked(self) -> None:
        row = self.add_row()
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))

    def remove_selected(self) -> None:
        rows = sorted(
            {index.row() for index in self.table.selectedIndexes()}, reverse=True
        )
        if not rows and self.table.currentRow() >= 0:
            rows = [self.table.currentRow()]
        for row in rows:
            self.table.removeRow(row)
        self._update_result()

    def overrides(self) -> dict[str, str]:
        """The table as normalised DLL → load order; later rows win."""
        result: dict[str, str] = {}
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            name = normalize_name(item.text() if item else "")
            combo = self.table.cellWidget(row, 1)
            if not name or not isinstance(combo, QComboBox):
                continue
            result.pop(name, None)
            result[name] = str(combo.currentData())
        return result

    def set_override(self, name: str, mode: str) -> None:
        """Add an entry, or change the load order of an existing one."""
        name = normalize_name(name)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item and normalize_name(item.text()) == name:
                combo = self.table.cellWidget(row, 1)
                if isinstance(combo, QComboBox):
                    combo.setCurrentIndex(max(0, combo.findData(mode)))
                break
        else:
            self.add_row(name, mode)
        self._update_result()

    def _mode_changed(self, *_args) -> None:
        self._update_result()

    def _update_result(self, *_args) -> None:
        environment = _parse_environment(self.profile.environment_text)
        value = game_dll_overrides(
            self.overrides(),
            environment.get("WINEDLLOVERRIDES"),
            self.profile.apply_online_fix,
        )
        self.result.setText(
            f"The game gets WINEDLLOVERRIDES={value}"
            if value
            else "The game gets no WINEDLLOVERRIDES from this profile"
        )
        self._refresh_finding_buttons()

    # Drop-in scan

    def start_scan(self) -> None:
        if self.executable is None and self.install_dir is None:
            self.scan_status.setText("This profile has no game folder to scan")
            self.rescan_button.setEnabled(False)
            return
        self._generation += 1
        self.rescan_button.setEnabled(False)
        self.scan_status.setText("Scanning the game folder…")
        QThreadPool.globalInstance().start(
            _ScanTask(
                self._generation, self.executable, self.install_dir, self._signals
            )
        )

    def _scan_finished(self, generation: int, findings: object) -> None:
        if generation != self._generation:
            return
        self.rescan_button.setEnabled(True)
        self.show_findings(list(findings) if isinstance(findings, list) else [])

    def show_findings(self, findings: list[DropInFinding]) -> None:
        self.findings = findings
        self.findings_table.setRowCount(0)
        if not findings:
            self.scan_status.setText("No drop-in DLLs or mod loaders found")
            return
        self.scan_status.setText(
            f"{len(findings)} finding{'s' if len(findings) != 1 else ''}"
        )
        for finding in findings:
            row = self.findings_table.rowCount()
            self.findings_table.insertRow(row)
            item = QTableWidgetItem(finding.reason)
            item.setToolTip(f"{finding.reason}\n{finding.folder}")
            self.findings_table.setItem(row, 0, item)
            if finding.actionable:
                button = QPushButton(f"Add override {finding.mode}")
                button.setToolTip(f"{finding.dll}={finding.mode}")
                button.clicked.connect(
                    lambda _checked=False, item=finding: self._apply_finding(item)
                )
                self.findings_table.setCellWidget(row, 1, button)
        self.findings_table.resizeRowsToContents()
        self._refresh_finding_buttons()

    def _apply_finding(self, finding: DropInFinding) -> None:
        self.set_override(finding.dll, finding.mode)

    def _refresh_finding_buttons(self) -> None:
        current = self.overrides()
        for row, finding in enumerate(self.findings):
            button = self.findings_table.cellWidget(row, 1)
            if not isinstance(button, QPushButton):
                continue
            added = current.get(finding.dll) == finding.mode
            button.setEnabled(not added)
            button.setText("Added" if added else f"Add override {finding.mode}")

    def values(self) -> dict[str, object]:
        return {"dll_overrides": self.overrides()}
