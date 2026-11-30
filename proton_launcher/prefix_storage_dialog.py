# SPDX-License-Identifier: GPL-3.0-only
"""Dialog that lists Proton prefixes and shader caches and cleans them up."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .models import GameEntry, ProtonInstallation
from .prefix_storage import (
    PROC_ROOT,
    ScanCancelled,
    StorageEntry,
    StorageError,
    StorageTotals,
    check_prefix_deletion,
    check_shader_cache_clear,
    clear_shader_cache,
    collect_entries,
    delete_prefix,
    in_use,
    measure_entries,
    protected_paths,
    totals,
)
from .profile_prefix import ProfilePrefixOwner
from .save_backups import MANUAL_REASON, create_backup, format_size
from .sessions import SessionRecord

_SORT_ROLE = Qt.ItemDataRole.UserRole + 1
# Tasks stay referenced until the GUI thread has handled their result, so
# their signal objects are never destroyed from a worker thread.
_ACTIVE_TASKS: set[_Task] = set()

COLUMNS = (
    "Game",
    "Installed",
    "Prefix",
    "Shader cache",
    "Proton",
    "Last modified",
    "Location",
)
NAME, INSTALLED, PREFIX_SIZE, SHADER_SIZE, PROTON, MODIFIED, LOCATION = range(7)

SessionsProvider = Callable[[], Iterable[SessionRecord]]
BackupSettingsProvider = Callable[[str], dict[str, Any]]


class _TaskSignals(QObject):
    progress = Signal(object)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()


class _Task(QRunnable):
    """Run one blocking function on the global thread pool."""

    def __init__(self, function: Callable[[Callable, Callable[[], bool]], Any]):
        super().__init__()
        self.function = function
        self.signals = _TaskSignals()
        self.cancel_event = threading.Event()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.function(self.signals.progress.emit, self.cancel_event.is_set)
        except ScanCancelled:
            self.signals.cancelled.emit()
        except StorageError as error:
            self.signals.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001 - never let a worker crash
            self.signals.failed.emit(f"Unexpected error: {error}")
        else:
            self.signals.finished.emit(result)


class _Item(QTreeWidgetItem):
    """Sorts by the numeric key stored in ``_SORT_ROLE`` when present."""

    def __lt__(self, other: QTreeWidgetItem) -> bool:
        column = self.treeWidget().sortColumn() if self.treeWidget() else 0
        mine, theirs = self.data(column, _SORT_ROLE), other.data(column, _SORT_ROLE)
        if mine is not None and theirs is not None:
            return mine < theirs
        return self.text(column).casefold() < other.text(column).casefold()


def _count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number == 1 else plural}"


def _format_time(value: float) -> str:
    if value <= 0:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))


class PrefixStorageDialog(QDialog):
    """List every prefix and shader cache with sizes, and clean them up.

    Sizes are measured on the global thread pool. ``changed`` becomes True
    after a prefix or shader cache is deleted, and ``log`` collects one line
    per action for the caller's console.
    """

    def __init__(
        self,
        games: Iterable[GameEntry],
        overrides: dict[str, str],
        libraries: Iterable[Path],
        installations: Iterable[ProtonInstallation] = (),
        parent: QWidget | None = None,
        *,
        steam_roots: Iterable[Path] = (),
        sessions_provider: SessionsProvider | None = None,
        backup_settings: BackupSettingsProvider | None = None,
        proc_root: Path = PROC_ROOT,
        auto_scan: bool = True,
        profile_prefixes: Iterable[ProfilePrefixOwner] = (),
    ):
        super().__init__(parent)
        self.setWindowTitle("Prefix storage")
        self.resize(980, 560)
        self.games = list(games)
        self.overrides = dict(overrides)
        self.profile_prefixes = list(profile_prefixes)
        self.libraries = list(libraries)
        self.installations = list(installations)
        self.protected = protected_paths(self.games, self.libraries, steam_roots)
        self.sessions_provider = sessions_provider or (lambda: [])
        self.backup_settings = backup_settings
        self.proc_root = proc_root
        self.entries: list[StorageEntry] = []
        self.items: list[_Item] = []
        self.changed = False
        self.log: list[str] = []
        self.scan_complete = False
        self._task: _Task | None = None
        self._scanning = False
        self._on_task_done: Callable[[Any], None] | None = None
        self._pending_close: int | None = None

        intro = QLabel(
            "Proton prefixes and Steam shader caches found in your Steam "
            "libraries and launcher settings. Sizes count disk usage; files "
            "hard-linked several times are counted once."
        )
        intro.setWordWrap(True)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(NAME, Qt.SortOrder.AscendingOrder)
        header = self.tree.header()
        header.setSectionResizeMode(NAME, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(False)
        self.tree.itemSelectionChanged.connect(self._update_buttons)

        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.hide()
        self.totals_label = QLabel()
        self.totals_label.setWordWrap(True)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.allow_installed = QCheckBox("Allow deleting prefixes of installed games")
        self.allow_installed.setToolTip(
            "Saves, settings and installed components of an installed game are "
            "stored in its prefix and are lost when it is deleted"
        )
        self.allow_installed.toggled.connect(self._update_buttons)

        self.open_button = QPushButton("Open folder")
        self.open_button.clicked.connect(self.open_selected)
        self.clear_shader_button = QPushButton("Clear shader cache")
        self.clear_shader_button.clicked.connect(self.clear_selected_shader_cache)
        self.delete_button = QPushButton("Delete prefix…")
        self.delete_button.clicked.connect(self.delete_selected_prefix)
        self.rescan_button = QPushButton("Rescan")
        self.rescan_button.clicked.connect(self.scan)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.reject)

        actions = QHBoxLayout()
        for button in (self.open_button, self.clear_shader_button, self.delete_button):
            actions.addWidget(button)
        actions.addStretch(1)
        actions.addWidget(self.rescan_button)
        actions.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.progress)
        layout.addWidget(self.totals_label)
        layout.addWidget(self.status_label)
        layout.addWidget(self.allow_installed)
        layout.addLayout(actions)

        self._update_buttons()
        if auto_scan:
            QTimer.singleShot(0, self.scan)

    # Tasks ------------------------------------------------------------------

    def is_busy(self) -> bool:
        return self._task is not None

    def _start_task(
        self,
        function: Callable[[Callable, Callable[[], bool]], Any],
        on_done: Callable[[Any], None],
        on_progress: Callable[[Any], None] | None = None,
    ) -> None:
        task = _Task(function)
        if on_progress is not None:
            task.signals.progress.connect(on_progress)
        task.signals.finished.connect(self._task_finished)
        task.signals.failed.connect(self._task_failed)
        task.signals.cancelled.connect(self._task_cancelled)
        self._task = task
        self._on_task_done = on_done
        _ACTIVE_TASKS.add(task)
        self._update_buttons()
        QThreadPool.globalInstance().start(task)

    def _end_task(self) -> Callable[[Any], None] | None:
        callback = self._on_task_done
        task = self._task
        if task is not None:
            QTimer.singleShot(0, lambda: _ACTIVE_TASKS.discard(task))
        self._task = None
        self._scanning = False
        self._on_task_done = None
        self.progress.hide()
        self._update_buttons()
        return callback

    def _task_finished(self, result: Any) -> None:
        callback = self._end_task()
        if callback:
            callback(result)
        self._close_if_pending()

    def _task_failed(self, message: str) -> None:
        self._end_task()
        self.status_label.setText(message)
        if self.isVisible() and self._pending_close is None:
            QMessageBox.warning(self, "Prefix storage", message)
        self._close_if_pending()

    def _task_cancelled(self) -> None:
        self._end_task()
        self.status_label.setText("Measuring was cancelled.")
        self._close_if_pending()

    def done(self, result: int) -> None:
        """Close now, or once the running task has ended."""
        if self.is_busy():
            self._pending_close = result
            if self._scanning and self._task is not None:
                self._task.cancel_event.set()
            self.status_label.setText("Closing when the current task finishes…")
            return
        super().done(result)

    def _close_if_pending(self) -> None:
        if self._pending_close is not None:
            result, self._pending_close = self._pending_close, None
            super().done(result)

    # Scanning ---------------------------------------------------------------

    def scan(self) -> None:
        if self.is_busy():
            return
        games, overrides, libraries = self.games, self.overrides, self.libraries
        installations = self.installations

        def work(progress: Callable, cancelled: Callable[[], bool]) -> StorageTotals:
            entries = collect_entries(
                games, overrides, libraries, self.profile_prefixes
            )
            progress(("found", [replace(entry) for entry in entries]))
            return measure_entries(
                entries,
                installations,
                lambda index, entry: progress(("measured", index, replace(entry))),
                cancelled,
            )

        self.scan_complete = False
        self.status_label.setText("")
        self.totals_label.setText("Looking for prefixes…")
        self.progress.setRange(0, 0)
        self.progress.setFormat("Looking for prefixes…")
        self.progress.show()
        self._scanning = True
        self._start_task(work, self._scan_finished, self._scan_progress)

    def _scan_progress(self, message: tuple) -> None:
        if message[0] == "found":
            self._populate(message[1])
            count = len(self.entries)
            self.progress.setRange(0, max(count, 1))
            self.progress.setValue(0)
            self.progress.setFormat(f"Measuring 0 of {count}")
            return
        _, index, entry = message
        if not 0 <= index < len(self.entries):
            return
        self.entries[index] = entry
        self._fill_item(self.items[index], entry)
        self.progress.setValue(index + 1)
        self.progress.setFormat(f"Measuring {index + 1} of {len(self.entries)}")
        self._update_totals()
        self._update_buttons()

    def _scan_finished(self, _result: StorageTotals) -> None:
        self.scan_complete = True
        self._update_totals()
        if not self.entries:
            self.status_label.setText("No prefixes or shader caches were found.")

    def _populate(self, entries: list[StorageEntry]) -> None:
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        self.entries = entries
        self.items = []
        for index, entry in enumerate(entries):
            item = _Item()
            item.setData(NAME, Qt.ItemDataRole.UserRole, index)
            self._fill_item(item, entry)
            self.items.append(item)
        self.tree.addTopLevelItems(self.items)
        self.tree.setSortingEnabled(True)
        self._update_totals()
        self._update_buttons()

    def _fill_item(self, item: _Item, entry: StorageEntry) -> None:
        sorting = self.tree.isSortingEnabled()
        self.tree.setSortingEnabled(False)
        item.setText(NAME, entry.name)
        item.setToolTip(NAME, entry.name)
        if entry.tool:
            installed = "Steam tool"
        else:
            installed = "Yes" if entry.installed else "No"
        item.setText(INSTALLED, installed)
        for column, path, size in (
            (PREFIX_SIZE, entry.prefix, entry.prefix_size),
            (SHADER_SIZE, entry.shader_cache, entry.shader_size),
        ):
            if path is None:
                item.setText(column, "—")
                item.setData(column, _SORT_ROLE, -1)
            elif not entry.measured:
                item.setText(column, "…")
                item.setData(column, _SORT_ROLE, -1)
            else:
                item.setText(column, format_size(size))
                item.setData(column, _SORT_ROLE, size)
            item.setTextAlignment(
                column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
        item.setText(PROTON, entry.proton if entry.prefix is not None else "—")
        item.setText(MODIFIED, _format_time(entry.modified) if entry.measured else "…")
        item.setData(MODIFIED, _SORT_ROLE, entry.modified)
        location = entry.prefix or entry.shader_cache
        item.setText(LOCATION, str(location) if location else "")
        details = [f"Prefix: {entry.prefix}" if entry.prefix else "No prefix"]
        if entry.shader_cache:
            details.append(f"Shader cache: {entry.shader_cache}")
        if entry.app_id is not None:
            details.append(f"App ID: {entry.app_id}")
        for owner in entry.profiles:
            details.append(f"Own prefix of the profile {owner}")
        if entry.errors:
            details.append(f"{entry.errors} item(s) could not be read")
        item.setToolTip(LOCATION, "\n".join(details))
        self.tree.setSortingEnabled(sorting)

    def _update_totals(self) -> None:
        if not self.entries:
            if self.scan_complete:
                self.totals_label.setText("Nothing to show.")
            return
        result = totals(self.entries)
        prefixes = sum(1 for entry in self.entries if entry.prefix is not None)
        caches = sum(1 for entry in self.entries if entry.shader_cache is not None)
        text = (
            f"{_count(prefixes, 'prefix', 'prefixes')}: "
            f"{format_size(result.prefix_bytes)}. "
            f"{_count(caches, 'shader cache', 'shader caches')}: "
            f"{format_size(result.shader_bytes)}. "
            f"Together: {format_size(result.unique_bytes)} on disk."
        )
        if not self.scan_complete:
            text += " (still measuring)"
        self.totals_label.setText(text)

    # Selection and buttons --------------------------------------------------

    def selected_entry(self) -> StorageEntry | None:
        items = self.tree.selectedItems()
        if not items:
            return None
        index = items[0].data(NAME, Qt.ItemDataRole.UserRole)
        if isinstance(index, int) and 0 <= index < len(self.entries):
            return self.entries[index]
        return None

    def _selected_index(self) -> int | None:
        items = self.tree.selectedItems()
        if not items:
            return None
        index = items[0].data(NAME, Qt.ItemDataRole.UserRole)
        return index if isinstance(index, int) else None

    def delete_problem(self, entry: StorageEntry) -> str:
        """Why the entry's prefix cannot be deleted now, or an empty string."""
        try:
            check_prefix_deletion(entry, self.protected)
        except StorageError as error:
            return str(error)
        if entry.installed and not self.allow_installed.isChecked():
            return (
                "This game is installed. Turn on “Allow deleting prefixes of "
                "installed games” first."
            )
        return ""

    def _update_buttons(self) -> None:
        entry = self.selected_entry()
        busy = self.is_busy()
        self.rescan_button.setEnabled(not busy)
        if entry is None:
            for button in (
                self.open_button,
                self.clear_shader_button,
                self.delete_button,
            ):
                button.setEnabled(False)
                button.setToolTip("")
            return
        self.open_button.setEnabled(
            entry.prefix is not None or bool(entry.shader_cache)
        )
        try:
            check_shader_cache_clear(entry)
            shader_problem = ""
        except StorageError as error:
            shader_problem = str(error)
        self.clear_shader_button.setEnabled(not busy and not shader_problem)
        self.clear_shader_button.setToolTip(shader_problem)
        problem = self.delete_problem(entry)
        self.delete_button.setEnabled(not busy and not problem)
        self.delete_button.setToolTip(problem)

    # Actions ----------------------------------------------------------------

    def open_selected(self) -> None:
        entry = self.selected_entry()
        if entry is None:
            return
        path = entry.prefix if entry.prefix is not None else entry.shader_cache
        if path is None or not path.is_dir():
            QMessageBox.information(self, "Prefix storage", "The folder is gone.")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(
                self,
                "Prefix storage",
                f"The desktop file manager could not open:\n{path}",
            )

    def _refuse_if_in_use(self, entry: StorageEntry, action: str) -> bool:
        users = in_use(entry, list(self.sessions_provider()), self.proc_root)
        if not users:
            return False
        QMessageBox.warning(
            self,
            "Prefix storage",
            f"Cannot {action} for {entry.name} while it is in use:\n\n"
            + "\n".join(users),
        )
        return True

    def clear_selected_shader_cache(self) -> None:
        entry, index = self.selected_entry(), self._selected_index()
        if entry is None or index is None or self.is_busy():
            return
        try:
            check_shader_cache_clear(entry)
        except StorageError as error:
            QMessageBox.warning(self, "Prefix storage", str(error))
            return
        if self._refuse_if_in_use(entry, "clear the shader cache"):
            return
        answer = QMessageBox.question(
            self,
            "Clear shader cache?",
            f"Delete the Steam shader cache of {entry.name}?\n\n"
            f"{entry.shader_cache}\n\n"
            "Steam and the game rebuild it, so the next launches may stutter "
            "while shaders compile again.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        target = replace(entry)
        records = list(self.sessions_provider())
        proc_root = self.proc_root
        freed = entry.shader_size

        def work(_progress: Callable, _cancelled: Callable[[], bool]) -> Path:
            return clear_shader_cache(target, records, proc_root)

        def done(path: Path) -> None:
            self._replace_entry(index, target)
            message = f"Cleared the shader cache of {entry.name} ({format_size(freed)})"
            self.status_label.setText(message + ".")
            self.log.append(f"{message}: {path}")
            self.changed = True

        self._start_task(work, done)

    def _backup_keys(self, entry: StorageEntry) -> list[tuple[str, dict[str, Any]]]:
        if self.backup_settings is None:
            return []
        result = []
        for key in entry.game_keys:
            settings = self.backup_settings(key)
            if settings.get("paths"):
                result.append((key, settings))
        return result

    def confirm_delete(self, entry: StorageEntry, can_back_up: bool) -> str:
        """Ask before deleting; return "delete", "backup" or "" to cancel."""
        size = format_size(entry.prefix_size) if entry.measured else "unknown size"
        if not entry.installed:
            answer = QMessageBox.warning(
                self,
                "Delete prefix?",
                f"Permanently delete the prefix of {entry.name} ({size})?\n\n"
                f"{entry.prefix}\n\n"
                "This removes the Wine prefix, its installed components and "
                "settings, and any saves stored inside it. It cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            return "delete" if answer == QMessageBox.StandardButton.Yes else ""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Delete the prefix of an installed game?")
        box.setText(
            f"{entry.name} is installed. Deleting its prefix ({size}) "
            "permanently removes any save games, settings and mods stored "
            "inside it, unless the game keeps them in Steam Cloud or another "
            "folder."
        )
        info = f"{entry.prefix}\n\nThe prefix is created again on the next launch."
        if can_back_up:
            info += "\n\nA save backup is configured for this game. Run it first?"
        box.setInformativeText(info)
        backup_button = (
            box.addButton(
                "Back up saves, then delete", QMessageBox.ButtonRole.AcceptRole
            )
            if can_back_up
            else None
        )
        delete_button = box.addButton(
            "Delete without backup" if can_back_up else "Delete prefix",
            QMessageBox.ButtonRole.DestructiveRole,
        )
        cancel_button = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel_button)
        box.exec()
        clicked = box.clickedButton()
        if backup_button is not None and clicked == backup_button:
            return "backup"
        if clicked == delete_button:
            return "delete"
        return ""

    def delete_selected_prefix(self) -> None:
        entry, index = self.selected_entry(), self._selected_index()
        if entry is None or index is None or self.is_busy():
            return
        problem = self.delete_problem(entry)
        if problem:
            QMessageBox.warning(self, "Prefix storage", problem)
            return
        if self._refuse_if_in_use(entry, "delete the prefix"):
            return
        backups = self._backup_keys(entry) if entry.installed else []
        choice = self.confirm_delete(entry, bool(backups))
        if not choice:
            return
        if choice != "backup":
            backups = []
        target = replace(entry)
        prefix = entry.prefix
        records = list(self.sessions_provider())
        protected, proc_root = self.protected, self.proc_root
        freed = entry.prefix_size

        def work(_progress: Callable, _cancelled: Callable[[], bool]) -> list[str]:
            notes: list[str] = []
            for key, settings in backups:
                try:
                    backup = create_backup(key, settings, prefix, MANUAL_REASON)
                except (OSError, ValueError) as error:
                    raise StorageError(
                        f"The save backup failed, so the prefix was kept: {error}"
                    ) from error
                if backup is not None:
                    notes.append(f"Backed up {backup.file_count} save file(s)")
            delete_prefix(target, protected, records, proc_root)
            return notes

        def done(notes: list[str]) -> None:
            self._replace_entry(index, target)
            message = f"Deleted the prefix of {entry.name} ({format_size(freed)})"
            self.status_label.setText(". ".join([*notes, message]) + ".")
            self.log.extend(notes)
            self.log.append(f"{message}: {prefix}")
            self.changed = True

        self.status_label.setText(
            "Backing up saves…" if backups else "Deleting the prefix…"
        )
        self.progress.setRange(0, 0)
        self.progress.setFormat("Working…")
        self.progress.show()
        self._start_task(work, done)

    def _replace_entry(self, index: int, entry: StorageEntry) -> None:
        if not 0 <= index < len(self.entries):
            return
        self.entries[index] = entry
        item = self.items[index]
        if entry.is_empty:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(item))
        else:
            self._fill_item(item, entry)
        self._update_totals()
        self._update_buttons()
