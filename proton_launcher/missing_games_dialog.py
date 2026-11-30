# SPDX-License-Identifier: GPL-3.0-only
"""Startup notice and review dialog for games that can't be found.

:class:`MissingGamesChecker` waits until the main window's library is
complete (Steam games from ``refresh`` and the background Heroic, Lutris and
Bottles scan), runs :func:`missing_games.run_check` on the global thread
pool, and shows a one-line notice when anything is missing.
:class:`MissingGamesDialog` lists the games with their prefixes and sizes and
offers "Find new executable…", "Delete leftovers…" and "Ignore" per game.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .external_games import (
    custom_games,
    default_steam_root,
    launcher_locations,
    managed_prefix_root,
)
from .missing_games import (
    ENABLED_KEY,
    CheckInput,
    DeletePlan,
    DeleteResult,
    MissingGame,
    MissingKind,
    adopt_as_custom_game,
    build_delete_plan,
    describe,
    dismiss,
    execute_delete_plan,
    forget_game,
    own_prefix,
    prune_dismissals,
    relink_custom_game,
    relink_profiles,
    remember_names,
    run_check,
    undismissed,
    unreliable_sources,
)
from .models import GameSource
from .prefix_storage import (
    ScanCancelled,
    StorageError,
    measure_tree,
    protected_paths,
)
from .save_backups import format_size, normalize_backup_settings, with_backup_location

if TYPE_CHECKING:
    from .ui import MainWindow

STARTUP_DELAY_MS = 1500

log = logging.getLogger(__name__)
# Tasks stay referenced until the GUI thread has handled their result, so
# their signal objects are never destroyed from a worker thread.
_ACTIVE_RUNNERS: set[_Runner] = set()

COLUMNS = ("Game", "Problem", "Missing", "Last played", "Prefix", "Size", "")
NAME, PROBLEM, MISSING, LAST_PLAYED, PREFIX, SIZE, ACTIONS = range(7)


class _Signals(QObject):
    progress = Signal(object)
    finished = Signal(object)
    failed = Signal(str)


class _Task(QRunnable):
    """Run one blocking function on the global thread pool."""

    def __init__(self, function: Callable[[Callable[[Any], None]], Any]):
        super().__init__()
        self.function = function
        self.signals = _Signals()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.function(self.signals.progress.emit)
        except StorageError as error:
            self.signals.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001 - never let a worker crash
            log.info("Missing-games task failed", exc_info=True)
            self.signals.failed.emit(f"Unexpected error: {error}")
        else:
            self.signals.finished.emit(result)


class _Runner(QObject):
    """Receive a task's signals on the GUI thread and call the callbacks."""

    def __init__(
        self,
        function: Callable[[Callable[[Any], None]], Any],
        finished: Callable[[Any], None],
        failed: Callable[[str], None],
        progress: Callable[[Any], None] | None = None,
    ):
        super().__init__()
        self.on_finished: Callable[[Any], None] | None = finished
        self.on_failed: Callable[[str], None] | None = failed
        self.on_progress = progress
        self.task = _Task(function)
        self.task.signals.finished.connect(self._finished)
        self.task.signals.failed.connect(self._failed)
        self.task.signals.progress.connect(self._progress)

    def cancel_callbacks(self) -> None:
        """Let the task finish without calling back (its receiver is gone)."""
        self.on_finished = self.on_failed = self.on_progress = None

    def _release(self) -> None:
        QTimer.singleShot(0, lambda: _ACTIVE_RUNNERS.discard(self))

    @Slot(object)
    def _progress(self, value: Any) -> None:
        if self.on_progress is not None:
            self.on_progress(value)

    @Slot(object)
    def _finished(self, result: Any) -> None:
        self._release()
        if self.on_finished is not None:
            self.on_finished(result)

    @Slot(str)
    def _failed(self, message: str) -> None:
        self._release()
        if self.on_failed is not None:
            self.on_failed(message)


def _start(
    function: Callable[[Callable[[Any], None]], Any],
    finished: Callable[[Any], None],
    failed: Callable[[str], None],
    progress: Callable[[Any], None] | None = None,
) -> _Runner:
    runner = _Runner(function, finished, failed, progress)
    _ACTIVE_RUNNERS.add(runner)
    QThreadPool.globalInstance().start(runner.task)
    return runner


def format_played(timestamp: float) -> str:
    if timestamp <= 0:
        return "Never"
    return time.strftime("%Y-%m-%d", time.localtime(timestamp))


def _start_folder(path: str, fallback: Path | None) -> str:
    """The nearest folder that still exists above ``path``."""
    current = Path(path) if path else (fallback or Path.home())
    while not current.is_dir() and current != current.parent:
        current = current.parent
    return str(current if current.is_dir() else Path.home())


class MissingGamesBanner(QToolBar):
    """A one-line strip: "2 games can't be found. Review  Dismiss"."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("Missing games", parent)
        self.setObjectName("missingGamesBanner")
        self.setMovable(False)
        self.setFloatable(False)
        self.toggleViewAction().setVisible(False)
        icon = QLabel()
        icon.setPixmap(
            self.style().standardIcon(QStyle.SP_MessageBoxWarning).pixmap(16, 16)
        )
        self.label = QLabel()
        self.label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.addWidget(icon)
        self.addWidget(self.label)
        self.review_action = self.addAction("Review")
        self.review_action.setToolTip(
            "Find the new executables or delete the leftover prefixes"
        )
        self.dismiss_action = self.addAction("Dismiss")
        self.dismiss_action.setToolTip(
            "Hide this notice until the next start. Use Review > Ignore to stop "
            "reporting a game."
        )
        self.hide()


class MissingGamesChecker(QObject):
    """Run the check after discovery and drive the notice and dialog.

    ``mounts`` is passed to :func:`missing_games.run_check`; tests replace it.
    """

    checkFinished = Signal(object)

    def __init__(self, window: MainWindow, mounts: Any = None):
        super().__init__(window)
        self.window = window
        self.mounts = mounts
        self.found: list[MissingGame] = []
        self.notice: list[MissingGame] = []
        self.scan_issues: list[Any] = []
        self.waiting_for_scan = False
        self.show_dialog = False
        self.task: _Runner | None = None
        self.dialog: MissingGamesDialog | None = None
        self.banner = MissingGamesBanner(window)
        self.banner.review_action.triggered.connect(self.review)
        self.banner.dismiss_action.triggered.connect(self.banner.hide)
        window.external_library.scanApplied.connect(self._scan_applied)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.start(False))

    def schedule(self, delay_ms: int = STARTUP_DELAY_MS) -> None:
        """The startup check, unless it is turned off in Settings."""
        if self.window.store.settings.get(ENABLED_KEY, True):
            self.timer.start(max(0, delay_ms))

    @Slot()
    def check_now(self) -> None:
        """Tools > Check for missing games: lists every game, ignored or not."""
        self.start(True)

    def is_busy(self) -> bool:
        return self.task is not None or self.waiting_for_scan

    def start(self, interactive: bool) -> None:
        self.timer.stop()
        if interactive:
            self.show_dialog = True
            self.window.status.setText("Checking for missing games…")
        if self.is_busy():
            return
        if self.window.external_library.scan_pending():
            # A game from Heroic, Lutris or Bottles is not missing just
            # because its scan has not finished.
            self.waiting_for_scan = True
            return
        self._run()

    @Slot(object)
    def _scan_applied(self, issues: Any) -> None:
        self.scan_issues = list(issues or [])
        if self.waiting_for_scan:
            self.waiting_for_scan = False
            self._run()

    def _run(self) -> None:
        window = self.window
        store = window.store
        check = CheckInput(
            games=list(window.games),
            stored=deepcopy(store.data["games"]),
            custom_libraries=list(store.settings.get("custom_libraries", [])),
            managed_root=managed_prefix_root(),
            unreliable_sources=unreliable_sources(
                self.scan_issues, launcher_locations()
            ),
        )
        mounts = self.mounts
        self.task = _start(
            lambda _progress: run_check(check, mounts),
            self._finished,
            self._failed,
        )

    @Slot(str)
    def _failed(self, message: str) -> None:
        self.task = None
        self.window._log(f"Missing games check failed: {message}")
        if self.show_dialog:
            self.show_dialog = False
            self.window.status.setText("The missing games check failed")

    @Slot(object)
    def _finished(self, found: list[MissingGame]) -> None:
        self.task = None
        window = self.window
        store = window.store
        self.found = found
        changed = remember_names(store.data["games"], window.games)
        changed = prune_dismissals(store.settings, found) or changed
        if changed:
            self._save()
        self._update_notice(found)
        self.checkFinished.emit(found)
        if self.show_dialog:
            self.show_dialog = False
            if not found:
                window.status.setText("All games were found")
                QMessageBox.information(
                    window,
                    "Check for missing games",
                    "Every game Proton Launcher has used is where it was.",
                )
                return
            window.status.setText(describe(found))
            self.open_dialog(found)

    def _update_notice(self, found: list[MissingGame]) -> None:
        self.notice = undismissed(self.window.store.settings, found)
        if not self.notice:
            self.banner.hide()
            return
        self.banner.label.setText(describe(self.notice))
        self.banner.show()

    def _save(self) -> None:
        try:
            self.window.store.save(create_backup=False)
        except Exception as error:  # noqa: BLE001 - the notice still works
            self.window._log(f"Could not save the configuration: {error}")

    @Slot()
    def review(self) -> None:
        self.banner.hide()
        if self.notice:
            self.open_dialog(list(self.notice))

    def open_dialog(self, items: list[MissingGame]) -> MissingGamesDialog:
        dialog = MissingGamesDialog(self, items, self.window)
        self.dialog = dialog
        dialog.exec()
        self.dialog = None
        remaining = [item for item in self.found if item.key in dialog.items]
        self._update_notice(remaining)
        return dialog


class DeleteLeftoversDialog(QDialog):
    """Show exactly what "Delete leftovers…" removes and let the user choose."""

    def __init__(
        self,
        plan: DeletePlan,
        sizes: dict[Path, int],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        missing = plan.missing
        self.plan = plan
        self.sizes = sizes
        self.setWindowTitle(f"Delete leftovers of {missing.name}")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        intro = QLabel(
            f"{missing.name} is gone. These folders are left behind. Deleting "
            "a prefix removes everything inside it, including save games that "
            "are not backed up or in Steam Cloud. It cannot be undone."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.prefix_boxes: list[tuple[QCheckBox, Path]] = []
        for item in plan.prefixes:
            size = sizes.get(item.path)
            size_text = format_size(size) if size is not None else "size unknown"
            box = QCheckBox(f"{item.label}: {item.path} ({size_text})")
            box.setChecked(item.deletable)
            box.setEnabled(item.deletable)
            box.toggled.connect(self._update)
            layout.addWidget(box)
            if not item.deletable:
                box.setToolTip(item.problem)
                kept = QLabel(f"Kept: {item.problem}")
                kept.setWordWrap(True)
                kept.setStyleSheet("color: palette(mid); margin-left: 24px;")
                layout.addWidget(kept)
            self.prefix_boxes.append((box, item.path))
        if not plan.prefixes:
            layout.addWidget(QLabel("No prefix folders are left."))
        self.backup_box = QCheckBox("Back up saves before deleting")
        self.backup_box.setToolTip(
            "Uses the save folders set up in Tools > Save backups"
        )
        self.backup_box.setChecked(plan.backup_settings is not None)
        self.backup_box.setVisible(plan.backup_settings is not None)
        layout.addWidget(self.backup_box)
        forget_text = "Also forget this game's profiles, playtime and settings"
        if missing.source == GameSource.CUSTOM:
            forget_text += ", and remove it from the library"
        self.forget_box = QCheckBox(forget_text)
        self.forget_box.toggled.connect(self._update)
        layout.addWidget(self.forget_box)
        self.total_label = QLabel()
        layout.addWidget(self.total_label)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.delete_button = buttons.addButton(
            "Delete", QDialogButtonBox.DestructiveRole
        )
        self.delete_button.clicked.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._update()

    def selected_paths(self) -> list[Path]:
        return [path for box, path in self.prefix_boxes if box.isChecked()]

    def back_up_requested(self) -> bool:
        return self.plan.backup_settings is not None and self.backup_box.isChecked()

    def forget(self) -> bool:
        return self.forget_box.isChecked()

    def _update(self, *_args) -> None:
        selected = self.selected_paths()
        total = sum(self.sizes.get(path, 0) for path in selected)
        unknown = any(path not in self.sizes for path in selected)
        text = f"{len(selected)} folder(s), {format_size(total)}"
        if unknown:
            text += " (sizes still being measured)"
        self.total_label.setText(f"To delete: {text}")
        self.delete_button.setEnabled(bool(selected) or self.forget())


class MissingGamesDialog(QDialog):
    """List missing games with "Find new executable…", "Delete leftovers…"
    and "Ignore" for each.

    ``items`` maps game keys to the rows still shown; handled rows leave it.
    Prefix sizes are measured on the global thread pool.
    """

    def __init__(
        self,
        checker: MissingGamesChecker,
        found: list[MissingGame],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.checker = checker
        self.window_ = checker.window
        self.items: dict[str, MissingGame] = {item.key: item for item in found}
        self.rows: dict[str, QTreeWidgetItem] = {}
        self.buttons: dict[str, tuple[QPushButton, QPushButton, QPushButton]] = {}
        self.sizes: dict[Path, int] = {}
        self.busy = False
        self.measure_cancelled = threading.Event()
        self.task: _Runner | None = None
        self.setWindowTitle("Games that can't be found")
        self.resize(1000, 420)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Proton Launcher could not find these games. If a game was moved, "
            "point it to its new executable. If it was uninstalled, you can "
            "delete the prefix it left behind. Games on a drive that is not "
            "connected are left alone."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(COLUMNS))
        self.tree.setHeaderLabels(list(COLUMNS))
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QTreeWidget.SingleSelection)
        header = self.tree.header()
        header.setSectionResizeMode(MISSING, QHeaderView.Stretch)
        header.setSectionResizeMode(ACTIONS, QHeaderView.ResizeToContents)
        layout.addWidget(self.tree, 1)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for item in found:
            self._add_row(item)
        self._measure()

    # Rows -------------------------------------------------------------------

    def _add_row(self, missing: MissingGame) -> None:
        row = QTreeWidgetItem(self.tree)
        self.rows[missing.key] = row
        self._fill_row(missing)
        actions = QWidget()
        box = QHBoxLayout(actions)
        box.setContentsMargins(2, 0, 2, 0)
        find = QPushButton("Find new executable…")
        delete = QPushButton("Delete leftovers…")
        ignore = QPushButton("Ignore")
        find.clicked.connect(lambda: self.find_executable(missing.key))
        delete.clicked.connect(lambda: self.delete_leftovers(missing.key))
        ignore.clicked.connect(lambda: self.ignore(missing.key))
        for button in (find, delete, ignore):
            box.addWidget(button)
        if not missing.can_delete:
            delete.setEnabled(False)
            delete.setToolTip(
                "The drive is not connected; nothing is deleted."
                if missing.kind == MissingKind.UNAVAILABLE
                else "The game is still installed, so its prefix is kept."
            )
        if missing.kind == MissingKind.UNAVAILABLE:
            ignore.setEnabled(False)
            ignore.setToolTip("Games on a missing drive are not reported at startup")
        self.buttons[missing.key] = (find, delete, ignore)
        self.tree.setItemWidget(row, ACTIONS, actions)

    def _fill_row(self, missing: MissingGame) -> None:
        row = self.rows[missing.key]
        row.setText(NAME, missing.name)
        row.setToolTip(NAME, missing.key)
        row.setText(PROBLEM, missing.problem)
        row.setToolTip(PROBLEM, missing.detail)
        missing_text = "\n".join(missing.paths) or missing.detail
        row.setText(MISSING, missing_text)
        row.setToolTip(MISSING, f"{missing.detail}\n\n{missing_text}")
        row.setText(LAST_PLAYED, format_played(missing.last_played))
        prefixes = "\n".join(str(path) for path in missing.prefixes) or "None"
        row.setText(PREFIX, prefixes)
        row.setToolTip(PREFIX, prefixes)
        self._fill_size(missing)

    def _fill_size(self, missing: MissingGame) -> None:
        row = self.rows.get(missing.key)
        if row is None:
            return
        if not missing.prefixes:
            row.setText(SIZE, "—")
            return
        if any(path not in self.sizes for path in missing.prefixes):
            row.setText(SIZE, "Measuring…")
            return
        row.setText(SIZE, format_size(sum(self.sizes[p] for p in missing.prefixes)))

    def _remove_row(self, key: str, message: str) -> None:
        self.items.pop(key, None)
        row = self.rows.pop(key, None)
        self.buttons.pop(key, None)
        if row is not None:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(row))
        self.status_label.setText(message)
        self.window_._log(message)

    # Sizes ------------------------------------------------------------------

    def _measure(self) -> None:
        paths = list(
            dict.fromkeys(
                path for item in self.items.values() for path in item.prefixes
            )
        )
        if not paths:
            return

        cancelled = self.measure_cancelled.is_set

        def work(progress: Callable[[Any], None]) -> None:
            try:
                for path in paths:
                    progress((path, measure_tree(path, cancelled=cancelled).bytes))
            except ScanCancelled:
                pass

        self.task = _start(
            work, self._measured_all, self._measure_failed, self._measured
        )

    def _measured(self, value: tuple[Path, int]) -> None:
        path, size = value
        self.sizes[path] = size
        for missing in self.items.values():
            if path in missing.prefixes:
                self._fill_size(missing)

    def _measured_all(self, _result: Any) -> None:
        self.task = None

    def _measure_failed(self, message: str) -> None:
        self.task = None
        self.status_label.setText(f"Could not measure the prefixes: {message}")

    # Actions ----------------------------------------------------------------

    def _settle_main_window(self) -> None:
        """Save the open Default profile first so it cannot overwrite a fix."""
        window = self.window_
        if window.autosave_timer.isActive():
            window._autosave_default()

    def _reload_if_current(self, key: str) -> None:
        window = self.window_
        if window.game_combo.currentData() == key and not window.named_profile_dirty:
            window.game_changed()

    def find_executable(self, key: str) -> bool:
        missing = self.items.get(key)
        if missing is None:
            return False
        old = missing.paths[0] if missing.paths else ""
        path, _ = QFileDialog.getOpenFileName(
            self,
            f"Find the executable of {missing.name}",
            _start_folder(os.path.dirname(old) if old else "", missing.install_dir),
            "Executables (*.exe *.EXE *.sh *.x86_64 *.AppImage);;All files (*)",
        )
        if not path:
            return False
        new = Path(path)
        if not new.is_file():
            QMessageBox.warning(self, "Find new executable", f"{new} is not a file.")
            return False
        if not missing.listed:
            return self._offer_custom_game(missing, new)
        window = self.window_
        store = window.store
        self._settle_main_window()
        data = store.data["games"].get(key)
        changed = (
            relink_profiles(data, old, new, missing.install_dir)
            if isinstance(data, dict) and old
            else []
        )
        relinked_record = False
        if missing.source == GameSource.CUSTOM and old:
            relinked_record = relink_custom_game(
                store.settings["custom_games"], missing.external_id, old, new
            )
            for game in window.games:
                if game.key == key:
                    game.default_executable = str(new)
        if not changed and not relinked_record:
            QMessageBox.information(
                self,
                "Find new executable",
                f"No profile of {missing.name} uses {old} any more.",
            )
            return False
        store.save()
        self._reload_if_current(key)
        remaining = missing.paths[1:]
        message = (
            f"{missing.name}: pointed {len(changed)} profile(s) at {new}"
            if changed
            else f"{missing.name}: now uses {new}"
        )
        if remaining:
            updated = replace(missing, paths=remaining)
            self.items[key] = updated
            self._fill_row(updated)
            self.status_label.setText(message)
            window._log(message)
        else:
            self._remove_row(key, message)
        return True

    def _offer_custom_game(self, missing: MissingGame, executable: Path) -> bool:
        source = missing.source
        launcher = (
            "Steam"
            if source is None or source.is_steam
            else f"{source.display_name.split(' · ')[0]}"
        )
        window = self.window_
        store = window.store
        prefix = own_prefix(missing, store.data["games"])
        if executable.suffix.casefold() != ".exe":
            QMessageBox.information(
                self,
                "Find new executable",
                f"{launcher} no longer lists {missing.name}, so Proton Launcher "
                "cannot point it at a new executable. Games that no launcher "
                "lists can be added with File > Add game…, which takes a "
                "Windows .exe file.",
            )
            return False
        text = (
            f"{launcher} no longer lists {missing.name}, so Proton Launcher cannot "
            "point it at a new executable. You can add the file as a custom "
            "game instead (the same as File > Add game…).\n\n"
            f"Add {executable} as “{missing.name}” and move this game's profiles, "
            "playtime and save backup settings to it?"
        )
        if prefix is not None:
            text += f"\n\nIt keeps using the prefix {prefix}."
        if missing.source == GameSource.STEAM:
            text += (
                "\n\nIf you install the game in Steam again later, it starts "
                "with new profiles."
            )
        answer = QMessageBox.question(
            self,
            "Add as a custom game?",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return False
        new_key, record = adopt_as_custom_game(
            store.data["games"], store.settings, missing, executable, prefix
        )
        store.save()
        game = custom_games(
            [record],
            default_steam_root(window.steam_roots),
            launcher_locations().managed_prefixes,
        )[0]
        window.games.append(game)
        window._populate_game_combo(window.game_combo.currentData())
        self._remove_row(
            missing.key, f"Added {missing.name} as a custom game ({new_key})"
        )
        return True

    def delete_leftovers(self, key: str) -> bool:
        missing = self.items.get(key)
        if missing is None or self.busy:
            return False
        if not missing.can_delete:
            QMessageBox.information(
                self,
                "Delete leftovers",
                f"{missing.name} is still installed or its drive is not "
                "connected, so its prefix is kept.",
            )
            return False
        window = self.window_
        store = window.store
        records = list(window.sessions.active())
        games = list(window.games)
        libraries = list(window.libraries)
        protected = protected_paths(games, libraries, window.steam_roots)
        stored = deepcopy(store.data["games"])
        data = stored.get(key, {})
        backup = with_backup_location(
            normalize_backup_settings(
                data.get("save_backups", {}) if isinstance(data, dict) else {}
            ),
            store.settings.get("save_backup_location", ""),
        )
        self._set_busy(True, "Checking what can be deleted…")
        _start(
            lambda _progress: build_delete_plan(
                missing,
                games=games,
                stored=stored,
                libraries=libraries,
                protected=protected,
                records=records,
                backup_settings=backup,
            ),
            lambda plan: self._confirm_delete(plan, protected, records),
            self._task_failed,
        )
        return True

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self.busy = busy
        self.tree.setEnabled(not busy)
        if message:
            self.status_label.setText(message)

    def _task_failed(self, message: str) -> None:
        self._set_busy(False, message)
        QMessageBox.warning(self, "Delete leftovers", message)

    def ask_delete(self, plan: DeletePlan) -> DeleteLeftoversDialog | None:
        dialog = DeleteLeftoversDialog(plan, self.sizes, self)
        return dialog if dialog.exec() == QDialog.Accepted else None

    def _confirm_delete(
        self, plan: DeletePlan, protected: frozenset[Path], records: list
    ) -> None:
        self._set_busy(False, "")
        choice = self.ask_delete(plan)
        if choice is None:
            return
        selected = choice.selected_paths()
        forget = choice.forget()
        back_up = choice.back_up_requested()
        missing = plan.missing
        self._set_busy(
            True, "Backing up saves…" if back_up and selected else "Deleting…"
        )
        _start(
            lambda _progress: execute_delete_plan(
                plan,
                selected,
                protected=protected,
                records=records,
                back_up=back_up,
            ),
            lambda result: self._deleted(missing, result, forget),
            self._task_failed,
        )

    def _deleted(self, missing: MissingGame, result: DeleteResult, forget: bool):
        self._set_busy(False)
        window = self.window_
        store = window.store
        for note in result.notes:
            window._log(note, missing.key)
        sizes = {path.resolve(strict=False): size for path, size in self.sizes.items()}
        for path in result.deleted:
            size = sizes.get(path)
            suffix = f" ({format_size(size)})" if size is not None else ""
            window._log(f"Deleted the prefix of {missing.name}{suffix}: {path}")
        if result.errors:
            QMessageBox.warning(self, "Delete leftovers", "\n\n".join(result.errors))
        if forget:
            self._forget(missing)
        else:
            # Its data stays; do not report the same problem again.
            dismiss(store.settings, missing)
            try:
                store.save()
            except Exception as error:  # noqa: BLE001 - keep the dialog usable
                window._log(f"Could not save the configuration: {error}")
        deleted = len(result.deleted)
        message = f"{missing.name}: deleted {deleted} prefix folder(s)"
        if forget:
            message += " and forgot its settings"
        if result.errors and not forget:
            gone = set(result.deleted)
            remaining = tuple(
                path
                for path in missing.prefixes
                if path.resolve(strict=False) not in gone
            )
            updated = replace(missing, prefixes=remaining)
            self.items[missing.key] = updated
            self._fill_row(updated)
            self.status_label.setText(message)
            return
        self._remove_row(missing.key, message)

    def _forget(self, missing: MissingGame) -> None:
        window = self.window_
        store = window.store
        listed = any(game.key == missing.key for game in window.games)
        if window.current_profile and window.current_profile.game_key == missing.key:
            # Leaving the game must not save its profile back.
            window.autosave_timer.stop()
            window.named_profile_dirty = False
            window.current_profile = None
        forget_game(store.data["games"], store.settings, missing.key)
        if store.data.get("last_game") == missing.key:
            store.data["last_game"] = ""
        store.save()
        if listed and missing.source == GameSource.CUSTOM:
            was_current = window.game_combo.currentData() == missing.key
            window.games = [game for game in window.games if game.key != missing.key]
            window._populate_game_combo("" if was_current else None)
            if was_current:
                window.game_changed()

    def ignore(self, key: str) -> bool:
        missing = self.items.get(key)
        if missing is None or missing.kind == MissingKind.UNAVAILABLE:
            return False
        store = self.window_.store
        dismiss(store.settings, missing)
        try:
            store.save(create_backup=False)
        except Exception as error:  # noqa: BLE001 - the row still goes
            self.window_._log(f"Could not save the configuration: {error}")
        self._remove_row(
            key, f"{missing.name} is not reported again until something changes"
        )
        return True

    def done(self, result: int) -> None:
        self.measure_cancelled.set()
        if self.task is not None:
            self.task.cancel_callbacks()
            self.task = None
        super().done(result)
