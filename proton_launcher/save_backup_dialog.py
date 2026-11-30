# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEventLoop, Qt, QThread, QUrl, Signal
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
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QSpinBox,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .models import GameEntry
from .save_backups import (
    MAX_KEEP,
    BackupInfo,
    BackupLocation,
    MoveReport,
    check_save_path,
    create_backup,
    delete_backup,
    format_size,
    has_save_data,
    list_backups,
    location_for,
    mark_location,
    movable_backups,
    move_backups,
    normalize_backup_settings,
    portable_save_path,
    resolve_save_path,
    restore_backup,
    same_location,
    suggest_save_paths,
    unconfigured_restore_targets,
    user_dir,
)

REASON_LABELS = {
    "before-launch": "Before launch",
    "after-exit": "After exit",
    "manual": "Manual",
    "before-restore": "Before restore",
}
THIS_COMPUTER = "This computer"
MACHINE_COLUMN = 4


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


def _as_location(value: BackupLocation | str) -> BackupLocation:
    return (
        value if isinstance(value, BackupLocation) else BackupLocation.from_text(value)
    )


def games_using_global_location(games: dict[str, Any]) -> list[str]:
    """Game keys whose save backups follow the global folder setting."""
    keys: list[str] = []
    for key, data in games.items():
        settings = data.get("save_backups") if isinstance(data, dict) else None
        if not normalize_backup_settings(settings).get("location"):
            keys.append(key)
    return keys


class BackupFolderField(QWidget):
    """A backup folder chooser; an empty value means the fallback folder."""

    changed = Signal()

    def __init__(
        self,
        value: str,
        fallback: str,
        parent=None,
        *,
        reset_label: str = "Use default",
    ):
        super().__init__(parent)
        self.edit = QLineEdit()
        self.edit.setReadOnly(True)
        self.edit.setPlaceholderText(fallback)
        self.edit.setToolTip(
            "Point this at a Syncthing, Nextcloud, or Dropbox folder to get your "
            "save backups on other computers."
        )
        self.choose_button = QPushButton("Choose…")
        self.choose_button.clicked.connect(self._choose)
        self.reset_button = QPushButton(reset_label)
        self.reset_button.clicked.connect(lambda: self.set_value(""))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.edit, 1)
        layout.addWidget(self.choose_button)
        layout.addWidget(self.reset_button)
        self.set_value(value)

    def value(self) -> str:
        return self.edit.text().strip()

    def set_value(self, value: str) -> None:
        changed = value.strip() != self.edit.text().strip()
        self.edit.setText(value.strip())
        self.reset_button.setEnabled(bool(value.strip()))
        if changed:
            self.changed.emit()

    def _choose(self) -> None:
        start = self.value() or self.edit.placeholderText() or str(Path.home())
        start_path = Path(start).expanduser()
        if not start_path.is_dir():
            start_path = Path.home()
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose a folder for save backups", str(start_path)
        )
        if chosen:
            self.set_value(chosen)


class _MoveTask(QThread):
    progressed = Signal(int, int)
    completed = Signal(object, str)

    def __init__(
        self,
        game_keys: list[str],
        source: BackupLocation,
        destination: BackupLocation,
        parent=None,
    ):
        super().__init__(parent)
        self._arguments = (game_keys, source, destination)
        self.cancel_event = threading.Event()

    def run(self) -> None:
        try:
            report = move_backups(
                *self._arguments,
                progress=lambda done, total: self.progressed.emit(done, total),
                cancelled=self.cancel_event.is_set,
            )
        except Exception as error:  # noqa: BLE001 - reported to the user
            self.completed.emit(None, str(error) or error.__class__.__name__)
        else:
            self.completed.emit(report, "")


def run_backup_move(
    parent: QWidget | None,
    game_keys: Iterable[str],
    source: BackupLocation,
    destination: BackupLocation,
) -> MoveReport | None:
    """Move backups off the GUI thread behind a modal progress dialog.

    Returns the report, or None after showing why the move failed (the
    originals are then untouched).
    """
    task = _MoveTask(list(game_keys), source, destination, parent)
    progress = QProgressDialog("Moving save backups…", "Cancel", 0, 0, parent)
    progress.setWindowTitle("Save backups")
    progress.setWindowModality(Qt.WindowModal)
    progress.setMinimumDuration(0)
    progress.setAutoClose(False)
    progress.setAutoReset(False)
    progress.canceled.connect(task.cancel_event.set)
    outcome: list[tuple[Any, str]] = []
    loop = QEventLoop()

    def update(done: int, total: int) -> None:
        progress.setRange(0, max(total, 1))
        progress.setValue(done)

    def finished(result: Any, error: str) -> None:
        outcome.append((result, error))
        loop.quit()

    task.progressed.connect(update)
    task.completed.connect(finished)
    task.start()
    if not outcome:
        loop.exec()
    task.wait()
    progress.close()
    progress.deleteLater()
    task.deleteLater()
    report, error = outcome[0]
    if error:
        QMessageBox.warning(parent, "Move save backups", error)
        return None
    if report.left_behind:
        QMessageBox.information(
            parent,
            "Move save backups",
            "The backups were copied, but these originals could not be deleted:\n"
            + "\n".join(str(path) for path in report.left_behind),
        )
    return report


def confirm_backup_location_change(
    parent: QWidget | None,
    game_keys: Iterable[str],
    old: BackupLocation | str,
    new: BackupLocation | str,
) -> bool:
    """Prepare a new backup folder and offer to move this computer's backups.

    Returns False when the change should not be saved: the new folder is not
    usable, the user cancelled, or moving failed (nothing is lost then).
    """
    source, destination = _as_location(old), _as_location(new)
    if same_location(source, destination):
        return True
    if destination.custom:
        mark_location(destination.root)
        problem = destination.problem()
        if problem:
            QMessageBox.warning(parent, "Save backup folder", problem)
            return False
    keys = list(game_keys)
    count = len(movable_backups(keys, source))
    if not count:
        return True
    noun = "backup" if count == 1 else "backups"
    answer = QMessageBox.question(
        parent,
        "Move save backups",
        f"Move {count} save {noun} made on this computer from\n{source.root}\nto\n"
        f"{destination.root}?\n\nEach one is copied and checked before the "
        "original is deleted. If you choose No, they stay in the old folder and "
        "are no longer listed.",
        QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
        QMessageBox.Yes,
    )
    if answer == QMessageBox.Cancel:
        return False
    if answer != QMessageBox.Yes:
        return True
    return run_backup_move(parent, keys, source, destination) is not None


def confirm_outside_restore(
    parent: QWidget | None, label: str, paths: list[Path]
) -> bool | None:
    """Ask about restored paths outside the save locations.

    Returns True to restore them too, False to skip them, None to cancel.
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Restore saves")
    box.setText(
        f"The backup from {label} also contains saves outside this game's save "
        "locations on this computer. Restoring them replaces:\n\n"
        + "\n".join(str(path) for path in paths)
        + "\n\nThe current saves are backed up first, so you can undo this."
    )
    skip = box.addButton("Restore Without These", QMessageBox.AcceptRole)
    everything = box.addButton("Restore All", QMessageBox.DestructiveRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(QMessageBox.Cancel)
    box.exec()
    clicked = box.clickedButton()
    if clicked is everything:
        return True
    if clicked is skip:
        return False
    return None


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
        is_game_running: Callable[[], bool] | None = None,
        global_location: str = "",
    ):
        """``settings`` are the saved settings. Backups made from the dialog
        prune with their ``keep`` value, never with unsaved edits, and use the
        saved backup folder: the game's ``location`` or ``global_location``.
        A changed folder takes effect on Save, which offers to move the
        existing backups first.

        ``is_game_running`` is called right before a restore starts; when it
        returns True the restore is refused, which covers a game launched
        while the dialog is open.
        """
        super().__init__(parent)
        self.game = game
        self.prefix = Path(prefix)
        self._initial = normalize_backup_settings(settings)
        self._restore_disabled_reason = restore_disabled_reason
        self._is_game_running = is_game_running
        self._global_location = global_location.strip()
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
        self.after_exit = QCheckBox("Back up when the game exits")
        self.after_exit.setChecked(bool(self._initial.get("backup_after_exit")))
        self.after_exit.setToolTip(
            "Runs a few seconds after the game ends, even when the launcher "
            "window is closed. Skipped when nothing changed."
        )
        automatic = QHBoxLayout()
        automatic.addWidget(self.before_launch)
        automatic.addWidget(self.after_exit)
        automatic.addStretch()
        self.keep = QSpinBox()
        self.keep.setRange(1, MAX_KEEP)
        self.keep.setSuffix(" backups")
        self.keep.setValue(self._initial["keep"])
        self.keep.setToolTip(
            "Older automatic backups are removed first. Manual backups are removed "
            "only when they alone exceed this number."
        )
        fallback = BackupLocation.from_text(self._global_location).root
        self.location_field = BackupFolderField(
            self._initial.get("location", ""),
            f"Same as Settings: {fallback}",
            reset_label="Use Settings folder",
        )
        self.location_field.changed.connect(self._location_edited)
        self.location_note = QLabel()
        self.location_note.setWordWrap(True)
        self.location_note.setForegroundRole(QPalette.PlaceholderText)
        self.location_note.hide()
        options = QFormLayout()
        options.addRow(automatic)
        options.addRow("Keep", self.keep)
        options.addRow("Backup folder", self.location_field)
        options.addRow("", self.location_note)

        self.backup_table = QTableWidget(0, 5)
        self.backup_table.setHorizontalHeaderLabels(
            ["Created", "Reason", "Files", "Size", "Computer"]
        )
        self.backup_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.backup_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.backup_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.backup_table.verticalHeader().setVisible(False)
        header = self.backup_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in (1, 2, 3, MACHINE_COLUMN):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.backup_table.setColumnHidden(MACHINE_COLUMN, True)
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
                "backup_after_exit": self.after_exit.isChecked(),
                "keep": self.keep.value(),
                "location": self.location_field.value(),
            }
        )

    def location(self) -> BackupLocation:
        """The saved backup folder, which every operation in the dialog uses."""
        return location_for(self._initial, self._global_location)

    def _location_edited(self) -> None:
        pending = location_for(
            {"location": self.location_field.value()}, self._global_location
        )
        changed = not same_location(pending, self.location())
        self.location_note.setText(
            f"Backups go to {pending.root} after you click Save."
        )
        self.location_note.setVisible(changed)

    def accept(self) -> None:
        if self._task is not None:
            return
        new = location_for(
            {"location": self.location_field.value()}, self._global_location
        )
        if not confirm_backup_location_change(
            self, [self.game.key], self.location(), new
        ):
            return
        super().accept()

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
        location = self.location()
        backups = list_backups(self.game.key, location=location)
        self.backup_table.setColumnHidden(MACHINE_COLUMN, not location.custom)
        problem = location.problem()
        if problem and self._task is None:
            self.status.setText(problem)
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
            machine = QTableWidgetItem(
                THIS_COMPUTER if info.local else info.machine or "Unknown"
            )
            if info.machine:
                machine.setToolTip(info.machine)
            for column, item in enumerate((created, reason, files, size, machine)):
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
        label = f"{created} ({REASON_LABELS.get(info.reason, info.reason).lower()})"
        return label if info.local else f"{label} made on {info.machine}"

    def _committed_keep(self) -> int:
        """The saved ``keep`` value; unsaved edits must not delete backups."""
        return self._initial["keep"]

    def _game_running(self) -> bool:
        if self._is_game_running is None:
            return False
        try:
            return bool(self._is_game_running())
        except Exception:  # noqa: BLE001 - refuse to restore when unsure
            return True

    def _refuse_restore_while_running(self) -> bool:
        if not self._game_running():
            return False
        message = f"Stop {self.game.name} before restoring saves."
        self.status.setText(message)
        QMessageBox.warning(self, "Restore saves", message)
        return True

    def _back_up_now(self) -> None:
        # Back up the locations shown, but prune with the saved Keep value.
        settings = {**self.settings(), "keep": self._committed_keep()}
        if not settings["paths"]:
            self.status.setText("Add a save location first.")
            return
        key, prefix, location = self.game.key, self.prefix, self.location()

        def run() -> tuple[BackupInfo | None, bool]:
            info = create_backup(key, settings, prefix, "manual", location=location)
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
        if info is None or self._refuse_restore_while_running():
            return
        key, prefix, location = self.game.key, self.prefix, self.location()
        settings = {**self.settings(), "keep": self._committed_keep()}
        try:
            outside = unconfigured_restore_targets(
                key, info, settings, prefix, location=location
            )
        except OSError, ValueError:
            outside = []  # the restore itself reports the problem
        if outside:
            include = confirm_outside_restore(self, self._backup_label(info), outside)
            if include is None:
                return
        else:
            include = False
            answer = QMessageBox.question(
                self,
                "Restore saves",
                f"Replace the current saves with the backup from "
                f"{self._backup_label(info)}?\n\nThe current saves are backed "
                "up first, so you can undo this.",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return
        if self._refuse_restore_while_running():
            return

        def finished(_snapshot: BackupInfo | None) -> None:
            self.status.setText(
                f"Restored the backup from {self._backup_label(info)}. "
                "The previous saves were backed up first."
            )

        self._start_task(
            "Restoring saves…",
            lambda: restore_backup(
                key,
                info,
                settings,
                prefix,
                location=location,
                include_unconfigured=include,
            ),
            finished,
        )

    def _delete(self) -> None:
        info = self._selected_backup()
        if info is None:
            return
        shared = (
            ""
            if info.local
            else " It is deleted on every computer that syncs this folder."
        )
        answer = QMessageBox.question(
            self,
            "Delete backup",
            f"Delete the backup from {self._backup_label(info)}? This cannot be "
            f"undone.{shared}",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            delete_backup(self.game.key, info, location=self.location())
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Delete backup", str(error))
        else:
            self.status.setText("Deleted the backup.")
        self._refresh_backups()

    def _open_folder(self) -> None:
        try:
            directory = self.location().prepare_game_directory(self.game.key)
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
