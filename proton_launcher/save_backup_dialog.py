# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QBrush, QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .models import GameEntry
from .save_backups import (
    MAX_KEEP,
    BackupInfo,
    backup_directory,
    check_save_path,
    create_backup,
    delete_backup,
    format_size,
    has_save_data,
    list_backups,
    normalize_backup_settings,
    portable_save_path,
    resolve_save_path,
    restore_backup,
    suggest_save_paths,
    user_dir,
)

REASON_LABELS = {
    "before-launch": "Before launch",
    "manual": "Manual",
    "before-restore": "Before restore",
}


class SaveBackupTask(QThread):
    """Run one backup operation off the GUI thread.

    ``completed`` carries the function's result and an empty string, or ``None``
    and a user-facing error message.
    """

    completed = Signal(object, str)

    def __init__(self, function: Callable[[], Any], parent=None):
        super().__init__(parent)
        self._function = function

    def run(self) -> None:
        try:
            result = self._function()
        except Exception as error:
            self.completed.emit(None, str(error) or error.__class__.__name__)
        else:
            self.completed.emit(result, "")


def describe_save_path(entry: str, prefix: Path) -> tuple[str, bool]:
    """Return a tooltip for a save path and whether it is usable right now."""
    try:
        path = resolve_save_path(entry, prefix)
        check_save_path(path, prefix)
    except ValueError as error:
        return str(error), False
    if path.exists():
        return str(path), True
    return f"{path}\nNot found", False


class _SuggestionDialog(QDialog):
    def __init__(self, suggestions: list[str], prefix: Path, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Suggested save folders")
        self.resize(560, 320)
        self.list = QListWidget()
        for index, entry in enumerate(suggestions):
            item = QListWidgetItem(entry)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if index == 0 else Qt.Unchecked)
            item.setToolTip(describe_save_path(entry, prefix)[0])
            self.list.addItem(item)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Add")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        note = QLabel(
            "These folders look like save data. Check that each one belongs to "
            "this game before adding it."
        )
        note.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(note)
        layout.addWidget(self.list)
        layout.addWidget(buttons)

    def selected(self) -> list[str]:
        return [
            self.list.item(row).text()
            for row in range(self.list.count())
            if self.list.item(row).checkState() == Qt.Checked
        ]


class SaveBackupDialog(QDialog):
    def __init__(
        self,
        game: GameEntry,
        prefix: Path,
        settings: dict[str, Any],
        parent=None,
        *,
        restore_disabled_reason: str = "",
    ):
        super().__init__(parent)
        self.game = game
        self.prefix = Path(prefix)
        self._initial = normalize_backup_settings(settings)
        self._restore_disabled_reason = restore_disabled_reason
        self._task: SaveBackupTask | None = None
        self.setWindowTitle(f"Save backups - {game.name}")
        self.resize(720, 600)

        self.path_list = QListWidget()
        self.path_list.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.path_list.itemChanged.connect(self._path_item_changed)
        self.path_list.currentRowChanged.connect(self._update_buttons)
        self.add_folder_button = QPushButton("Add folder…")
        self.add_folder_button.clicked.connect(self._add_folder)
        self.add_suggested_button = QPushButton("Add suggested…")
        self.add_suggested_button.clicked.connect(self._add_suggested)
        self.remove_path_button = QPushButton("Remove")
        self.remove_path_button.clicked.connect(self._remove_path)
        path_buttons = QVBoxLayout()
        for button in (
            self.add_folder_button,
            self.add_suggested_button,
            self.remove_path_button,
        ):
            path_buttons.addWidget(button)
        path_buttons.addStretch()
        path_row = QHBoxLayout()
        path_row.addWidget(self.path_list)
        path_row.addLayout(path_buttons)
        path_hint = QLabel(
            "Double-click a location to edit it. Paths inside the prefix can use "
            "%USERPROFILE%, %APPDATA%, %LOCALAPPDATA%, %LOCALAPPDATA%Low, or C:\\."
        )
        path_hint.setWordWrap(True)
        path_hint.setForegroundRole(QPalette.PlaceholderText)
        paths_group = QGroupBox("Save locations")
        paths_layout = QVBoxLayout(paths_group)
        paths_layout.addLayout(path_row)
        paths_layout.addWidget(path_hint)

        self.before_launch = QCheckBox("Back up before every launch")
        self.before_launch.setChecked(self._initial["backup_before_launch"])
        self.keep = QSpinBox()
        self.keep.setRange(1, MAX_KEEP)
        self.keep.setSuffix(" backups")
        self.keep.setValue(self._initial["keep"])
        self.keep.setToolTip(
            "Older automatic backups are removed first. Manual backups are removed "
            "only when they alone exceed this number."
        )
        options = QFormLayout()
        options.addRow(self.before_launch)
        options.addRow("Keep", self.keep)

        self.backup_table = QTableWidget(0, 4)
        self.backup_table.setHorizontalHeaderLabels(
            ["Created", "Reason", "Files", "Size"]
        )
        self.backup_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.backup_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.backup_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.backup_table.verticalHeader().setVisible(False)
        header = self.backup_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.backup_table.itemSelectionChanged.connect(self._update_buttons)
        self.backup_now_button = QPushButton("Back up now")
        self.backup_now_button.clicked.connect(self._back_up_now)
        self.restore_button = QPushButton("Restore…")
        self.restore_button.clicked.connect(self._restore)
        self.delete_button = QPushButton("Delete…")
        self.delete_button.clicked.connect(self._delete)
        self.open_folder_button = QPushButton("Open folder")
        self.open_folder_button.clicked.connect(self._open_folder)
        backup_buttons = QHBoxLayout()
        for button in (
            self.backup_now_button,
            self.restore_button,
            self.delete_button,
        ):
            backup_buttons.addWidget(button)
        backup_buttons.addStretch()
        backup_buttons.addWidget(self.open_folder_button)
        backups_group = QGroupBox("Backups")
        backups_layout = QVBoxLayout(backups_group)
        backups_layout.addWidget(self.backup_table)
        backups_layout.addLayout(backup_buttons)

        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.setTextVisible(False)
        self.busy.setMaximumHeight(8)
        self.busy.hide()
        self.status = QLabel()
        self.status.setWordWrap(True)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(paths_group)
        layout.addLayout(options)
        layout.addWidget(backups_group, 1)
        layout.addWidget(self.busy)
        layout.addWidget(self.status)
        layout.addWidget(self.buttons)

        for entry in self._initial["paths"]:
            self._add_path_item(entry)
        self._refresh_backups()
        self._update_buttons()

    # Settings --------------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        return normalize_backup_settings(
            {
                "paths": self._paths(),
                "backup_before_launch": self.before_launch.isChecked(),
                "keep": self.keep.value(),
            }
        )

    def _paths(self) -> list[str]:
        return [
            self.path_list.item(row).text().strip()
            for row in range(self.path_list.count())
            if self.path_list.item(row).text().strip()
        ]

    # Save locations --------------------------------------------------------

    def _add_path_item(self, entry: str) -> None:
        entry = entry.strip()
        if not entry or entry in self._paths():
            return
        item = QListWidgetItem(entry)
        item.setFlags(item.flags() | Qt.ItemIsEditable)
        self.path_list.blockSignals(True)
        self.path_list.addItem(item)
        self.path_list.blockSignals(False)
        self._decorate(item)

    def _decorate(self, item: QListWidgetItem) -> None:
        tooltip, usable = describe_save_path(item.text().strip(), self.prefix)
        style = self.style()
        self.path_list.blockSignals(True)
        try:
            item.setToolTip(tooltip)
            if usable:
                item.setIcon(style.standardIcon(QStyle.SP_DirIcon))
                item.setForeground(QBrush())
            else:
                item.setIcon(style.standardIcon(QStyle.SP_MessageBoxWarning))
                item.setForeground(self.palette().brush(QPalette.PlaceholderText))
        finally:
            self.path_list.blockSignals(False)

    def _path_item_changed(self, item: QListWidgetItem) -> None:
        if not item.text().strip():
            self.path_list.takeItem(self.path_list.row(item))
            return
        self._decorate(item)

    def _add_folder(self) -> None:
        start = user_dir(self.prefix)
        if not start.is_dir():
            start = self.prefix if self.prefix.is_dir() else Path.home()
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose a save folder", str(start)
        )
        if chosen:
            self._add_path_item(portable_save_path(Path(chosen), self.prefix))

    def _add_suggested(self) -> None:
        present = set(self._paths())
        suggestions = [
            entry
            for entry in suggest_save_paths(
                self.prefix, self.game.name, self.game.install_dir
            )
            if entry not in present
        ]
        if not suggestions:
            QMessageBox.information(
                self,
                "Save backups",
                "No likely save folders were found in this prefix. Run the game "
                "once, then try again, or add the folder yourself.",
            )
            return
        dialog = _SuggestionDialog(suggestions, self.prefix, self)
        if dialog.exec() == QDialog.Accepted:
            for entry in dialog.selected():
                self._add_path_item(entry)

    def _remove_path(self) -> None:
        row = self.path_list.currentRow()
        if row >= 0:
            self.path_list.takeItem(row)
        self._update_buttons()

    # Backups ---------------------------------------------------------------

    def _refresh_backups(self) -> None:
        backups = list_backups(self.game.key)
        self.backup_table.setRowCount(len(backups))
        for row, info in enumerate(backups):
            created = QTableWidgetItem(
                info.created.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            )
            created.setData(Qt.UserRole, info)
            created.setToolTip("\n".join(info.entries) or info.name)
            reason = QTableWidgetItem(REASON_LABELS.get(info.reason, info.reason))
            files = QTableWidgetItem(str(info.file_count))
            files.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            size = QTableWidgetItem(format_size(info.total_bytes))
            size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            size.setToolTip(f"{format_size(info.archive_bytes)} compressed")
            for column, item in enumerate((created, reason, files, size)):
                self.backup_table.setItem(row, column, item)
        self._update_buttons()

    def _selected_backup(self) -> BackupInfo | None:
        rows = self.backup_table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.backup_table.item(rows[0].row(), 0)
        return item.data(Qt.UserRole) if item else None

    def _backup_label(self, info: BackupInfo) -> str:
        created = info.created.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        return f"{created} ({REASON_LABELS.get(info.reason, info.reason).lower()})"

    def _back_up_now(self) -> None:
        settings = self.settings()
        if not settings["paths"]:
            self.status.setText("Add a save location first.")
            return
        key, prefix = self.game.key, self.prefix

        def run() -> tuple[BackupInfo | None, bool]:
            info = create_backup(key, settings, prefix, "manual")
            return info, info is None and has_save_data(settings, prefix)

        def finished(result: tuple[BackupInfo | None, bool]) -> None:
            info, unchanged = result
            if info is not None:
                noun = "file" if info.file_count == 1 else "files"
                self.status.setText(
                    f"Backed up {info.file_count} {noun} "
                    f"({format_size(info.total_bytes)})."
                )
            elif unchanged:
                self.status.setText("The saves have not changed since the last backup.")
            else:
                self.status.setText("No save files were found to back up.")

        self._start_task("Backing up saves…", run, finished)

    def _restore(self) -> None:
        info = self._selected_backup()
        if info is None:
            return
        answer = QMessageBox.question(
            self,
            "Restore saves",
            f"Replace the current saves with the backup from "
            f"{self._backup_label(info)}?\n\nThe current saves are backed up "
            "first, so you can undo this.",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        key, prefix, settings = self.game.key, self.prefix, self.settings()

        def finished(_snapshot: BackupInfo | None) -> None:
            self.status.setText(
                f"Restored the backup from {self._backup_label(info)}. "
                "The previous saves were backed up first."
            )

        self._start_task(
            "Restoring saves…",
            lambda: restore_backup(key, info, settings, prefix),
            finished,
        )

    def _delete(self) -> None:
        info = self._selected_backup()
        if info is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete backup",
            f"Delete the backup from {self._backup_label(info)}? This cannot be "
            "undone.",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            delete_backup(self.game.key, info)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Delete backup", str(error))
        else:
            self.status.setText("Deleted the backup.")
        self._refresh_backups()

    def _open_folder(self) -> None:
        directory = backup_directory(self.game.key)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            QMessageBox.warning(self, "Save backups", str(error))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    # Background work -------------------------------------------------------

    def _start_task(
        self,
        message: str,
        function: Callable[[], Any],
        on_success: Callable[[Any], None],
    ) -> None:
        if self._task is not None:
            return
        task = SaveBackupTask(function, self)
        task.completed.connect(
            lambda result, error: self._task_finished(result, error, on_success)
        )
        self._task = task
        self.status.setText(message)
        self.busy.show()
        self._update_buttons()
        task.start()

    def _task_finished(
        self, result: Any, error: str, on_success: Callable[[Any], None]
    ) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.wait()
            task.deleteLater()
        self.busy.hide()
        if error:
            self.status.setText(error)
            QMessageBox.warning(self, "Save backups", error)
        else:
            on_success(result)
        self._refresh_backups()

    def is_busy(self) -> bool:
        return self._task is not None

    def done(self, result: int) -> None:
        if self._task is not None:
            self.status.setText("Wait for the current backup operation to finish.")
            return
        super().done(result)

    def _update_buttons(self, *_args) -> None:
        busy = self._task is not None
        selected = self._selected_backup() is not None
        self.remove_path_button.setEnabled(self.path_list.currentRow() >= 0)
        self.backup_now_button.setEnabled(not busy)
        self.restore_button.setEnabled(
            not busy and selected and not self._restore_disabled_reason
        )
        self.restore_button.setToolTip(self._restore_disabled_reason)
        self.delete_button.setEnabled(not busy and selected)
        self.buttons.setEnabled(not busy)
