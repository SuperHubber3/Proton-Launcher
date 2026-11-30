# SPDX-License-Identifier: GPL-3.0-only
"""Main-window actions that give a launch profile its own prefix.

``ProfilePrefixActions`` builds the toolbar's "Profile prefix" menu: use a
copy of the game's prefix, use a new empty prefix, choose an existing folder,
or go back to the game's prefix. Copies and deletions run on the global
thread pool with a progress dialog that can cancel them.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import QFileDialog, QMenu, QMessageBox, QProgressDialog

from .models import GameEntry, GameSource, LaunchProfile
from .prefix_copy import (
    CopyCancelled,
    CopyResult,
    PrefixCopyError,
    copy_prefix,
    delete_profile_copy,
    source_in_use,
)
from .profile_prefix import (
    check_existing_folder,
    create_empty_prefix,
    game_prefix,
    is_managed,
    managed_destination,
    other_users,
    profile_prefix_path,
    profile_prefix_root,
    recorded_proton,
)
from .util import expanded_path

if TYPE_CHECKING:
    from .ui import MainWindow

TITLE = "Profile prefix"
# Tasks stay referenced until the GUI thread has handled their result.
_ACTIVE_TASKS: set[_Task] = set()


class _TaskSignals(QObject):
    progress = Signal(int, int, str)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()


class _Task(QRunnable):
    def __init__(self, function: Callable[[Callable, Callable[[], bool]], Any]):
        super().__init__()
        self.function = function
        self.signals = _TaskSignals()
        self.cancel_event = threading.Event()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.function(self.signals.progress.emit, self.cancel_event.is_set)
        except CopyCancelled:
            self.signals.cancelled.emit()
        except (PrefixCopyError, OSError) as error:
            self.signals.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001 - never let a worker crash
            self.signals.failed.emit(f"Unexpected error: {error}")
        else:
            self.signals.finished.emit(result)


class ProfilePrefixActions(QObject):
    """The "Profile prefix" menu and its actions for the selected profile."""

    def __init__(self, window: MainWindow, root: Path | None = None):
        super().__init__(window)
        self.window = window
        self.root = root
        self.task: _Task | None = None
        self.progress_dialog: QProgressDialog | None = None

    @property
    def managed_root(self) -> Path:
        return self.root or profile_prefix_root()

    def build_menu(self, parent) -> QMenu:
        menu = QMenu(TITLE, parent)
        for label, callback in (
            ("Use a copy of the prefix…", self.use_copy),
            ("Use a new empty prefix…", self.use_empty),
            ("Choose existing prefix folder…", self.choose_existing),
            ("Use the game's prefix again…", self.use_game_prefix),
        ):
            action = menu.addAction(label)
            action.triggered.connect(lambda _checked=False, call=callback: call())
        return menu

    def is_busy(self) -> bool:
        return self.task is not None

    # Context ----------------------------------------------------------------

    def _context(self) -> tuple[GameEntry, LaunchProfile] | None:
        window = self.window
        game = window.current_game()
        profile = window.current_profile
        problem = ""
        if self.is_busy():
            problem = "A prefix copy is still running."
        elif game is None or profile is None or profile.game_key != game.key:
            problem = "Choose a game and profile first."
        elif window._native_runtime_selected():
            problem = "This profile runs natively on Linux and does not use a prefix."
        elif window.steam_launch_checkbox.isChecked():
            problem = (
                "Launch through Steam always uses Steam's own prefix for the "
                "game. Turn off Launch through Steam to give this profile its "
                "own prefix."
            )
        if problem:
            QMessageBox.information(window, TITLE, problem)
            return None
        return game, profile

    def _game_prefix(self, game: GameEntry) -> Path:
        return game_prefix(game, self.window.store.prefix_override(game.key))

    def _apply(self, game: GameEntry, profile: LaunchProfile, value: str) -> None:
        window = self.window
        window.store.set_profile_prefix(game.key, profile.id, value)
        current = window.current_profile
        if current is not None and (current.game_key, current.id) == (
            game.key,
            profile.id,
        ):
            current.profile_prefix = value
        window._update_prefix_badge()
        window._update_wemod_status()

    # Actions ----------------------------------------------------------------

    def use_copy(self) -> None:
        context = self._context()
        if context is None:
            return
        game, profile = context
        window = self.window
        source = self._game_prefix(game)
        if not (source / "pfx").is_dir():
            QMessageBox.information(
                window,
                TITLE,
                f"There is no prefix to copy yet at:\n{source}\n\nLaunch the "
                "game once so Proton creates it, or use a new empty prefix.",
            )
            return
        users = source_in_use(source, list(window.sessions.active()))
        if users:
            QMessageBox.warning(
                window,
                TITLE,
                "The game's prefix is in use, and Wine may be writing to it. "
                "Stop these first:\n\n" + "\n".join(users),
            )
            return
        destination = managed_destination(self.managed_root, game, profile)
        cloud = (
            "\n\nSteam Cloud only knows Steam's own prefix. Saves the game "
            "keeps in Steam Cloud can still be synced from or to the cloud, so "
            "they are not fully separated by the copy."
            if game.source == GameSource.STEAM
            else ""
        )
        answer = QMessageBox.question(
            window,
            "Use a copy of the prefix?",
            f"Copy the prefix of {game.name} and launch the profile "
            f"“{profile.name}” in the copy?\n\n"
            f"From: {source}\nTo: {destination}\n\n"
            "Saves, settings and installed components made while playing this "
            "profile stay in the copy; the game's own prefix is not changed. "
            "Shader caches are not copied." + cloud,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        previous = profile_prefix_path(profile)
        records = list(window.sessions.active())
        game_key, profile_id = game.key, profile.id

        def work(progress: Callable, cancelled: Callable[[], bool]) -> CopyResult:
            return copy_prefix(
                source,
                destination,
                game_key=game_key,
                profile_id=profile_id,
                records=records,
                progress=progress,
                cancelled=cancelled,
            )

        def done(result: CopyResult) -> None:
            self._apply(game, profile, str(result.destination))
            how = (
                f", {result.reflinked} shared with the original (reflink)"
                if result.reflinked
                else ""
            )
            message = (
                f"“{profile.name}” now uses a copy of the prefix: "
                f"{result.files} files copied{how}"
            )
            window._log(f"{message}: {result.destination}", game.key)
            window.status.setText(message)
            if previous is not None:
                self._offer_delete(game, profile, previous)

        self._start(
            work,
            done,
            f"Copying the prefix of {game.name}…",
            "Copy cancelled. Nothing was kept.",
            game.key,
        )

    def use_empty(self) -> None:
        context = self._context()
        if context is None:
            return
        game, profile = context
        window = self.window
        destination = managed_destination(self.managed_root, game, profile)
        answer = QMessageBox.question(
            window,
            "Use a new empty prefix?",
            f"Give the profile “{profile.name}” a new, empty prefix?\n\n"
            f"{destination}\n\nProton creates it on the next launch. Nothing "
            "from the game's prefix (saves, settings, installed components) "
            "is in it.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        previous = profile_prefix_path(profile)
        try:
            create_empty_prefix(destination, game.key, profile.id)
        except OSError as error:
            QMessageBox.warning(window, TITLE, f"Could not create the folder: {error}")
            return
        self._apply(game, profile, str(destination))
        window._log(f"“{profile.name}” uses a new prefix: {destination}", game.key)
        window.status.setText(f"“{profile.name}” uses a new empty prefix")
        if previous is not None:
            self._offer_delete(game, profile, previous)

    def choose_existing(self) -> None:
        context = self._context()
        if context is None:
            return
        game, profile = context
        window = self.window
        start = profile_prefix_path(profile) or self._game_prefix(game)
        chosen = QFileDialog.getExistingDirectory(
            window, "Choose a Proton prefix folder", str(start.parent)
        )
        if not chosen:
            return
        try:
            path = check_existing_folder(expanded_path(chosen))
        except ValueError as error:
            QMessageBox.warning(window, TITLE, str(error))
            return
        if path == self._game_prefix(game):
            self._apply(game, profile, "")
            window.status.setText(f"“{profile.name}” uses the game's prefix")
            return
        self._apply(game, profile, str(path))
        window._log(f"“{profile.name}” uses the prefix {path}", game.key)
        window.status.setText(f"“{profile.name}” uses its own prefix")
        self._offer_recorded_proton(path)

    def use_game_prefix(self) -> None:
        window = self.window
        game, profile = window.current_game(), window.current_profile
        if game is None or profile is None or self.is_busy():
            return
        previous = profile_prefix_path(profile)
        if previous is None:
            QMessageBox.information(
                window, TITLE, f"“{profile.name}” already uses the game's prefix."
            )
            return
        self._apply(game, profile, "")
        window._log(f"“{profile.name}” uses the game's prefix again", game.key)
        window.status.setText(f"“{profile.name}” uses the game's prefix")
        self._offer_delete(game, profile, previous)

    # Helpers ----------------------------------------------------------------

    def _offer_recorded_proton(self, path: Path) -> None:
        """Offer the Proton build that created the chosen prefix."""
        window = self.window
        proton = recorded_proton(path, window.protons)
        if proton is None:
            return
        try:
            selected = window._resolved_profile(window._profile_from_ui())
        except ValueError:
            selected = None
        if selected is not None and selected.proton_path:
            current = expanded_path(selected.proton_path).parent
            if current == proton.root.resolve(strict=False):
                return
        answer = QMessageBox.question(
            window,
            TITLE,
            f"This prefix was last used by {proton.display_name}. Switching "
            "a prefix to another Proton build upgrades it, and going back can "
            f"break it.\n\nUse {proton.display_name} for this profile?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        index = window.proton_combo.findData(str(proton.launcher))
        if index >= 0:
            window.proton_combo.setCurrentIndex(index)

    def _offer_delete(
        self, game: GameEntry, profile: LaunchProfile, previous: Path
    ) -> None:
        """Offer to delete a launcher-made folder the profile no longer uses."""
        window = self.window
        root = self.managed_root
        if not previous.is_dir() or not is_managed(previous, root):
            return
        names = {item.key: item.name for item in window.games}
        if other_users(
            window.store.data["games"], previous, game.key, profile.id, names
        ):
            return
        answer = QMessageBox.question(
            window,
            "Delete the old profile prefix?",
            f"“{profile.name}” no longer uses this prefix:\n\n{previous}\n\n"
            "Delete it? Saves and settings stored only in it are lost. Keep it "
            "if you may want to switch back; Tools > Prefix storage lists it.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        records = list(window.sessions.active())

        def work(_progress: Callable, _cancelled: Callable[[], bool]) -> Path:
            return delete_profile_copy(previous, root, records)

        def done(path: Path) -> None:
            window._log(f"Deleted the old profile prefix {path}", game.key)
            window.status.setText("Deleted the old profile prefix")

        self._start(work, done, "Deleting the old prefix…", "", game.key)

    def _start(
        self,
        function: Callable[[Callable, Callable[[], bool]], Any],
        on_done: Callable[[Any], None],
        label: str,
        cancelled_message: str,
        game_key: str,
    ) -> None:
        task = _Task(function)
        dialog = QProgressDialog(
            label, "Cancel" if cancelled_message else "", 0, 0, self.window
        )
        dialog.setWindowTitle(TITLE)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setMinimumDuration(0)
        if cancelled_message:
            dialog.canceled.connect(task.cancel_event.set)
        else:
            dialog.setCancelButton(None)

        def progress(done: int, total: int, current: str) -> None:
            if total > 0:
                dialog.setMaximum(total)
                dialog.setValue(min(done, total))
            if current:
                dialog.setLabelText(f"{label}\n{current[-80:]}")

        def finish() -> Callable[[Any], None]:
            QTimer.singleShot(0, lambda: _ACTIVE_TASKS.discard(task))
            self.task = None
            self.progress_dialog = None
            if cancelled_message:
                # Closing a progress dialog emits canceled.
                dialog.canceled.disconnect()
            dialog.close()
            dialog.deleteLater()
            return on_done

        def finished(result: Any) -> None:
            finish()(result)

        def failed(message: str) -> None:
            finish()
            self.window._log(f"Profile prefix: {message}", game_key)
            QMessageBox.warning(self.window, TITLE, message)

        def was_cancelled() -> None:
            finish()
            self.window.status.setText(cancelled_message)
            self.window._log(cancelled_message, game_key)

        task.signals.progress.connect(progress)
        task.signals.finished.connect(finished)
        task.signals.failed.connect(failed)
        task.signals.cancelled.connect(was_cancelled)
        self.task = task
        self.progress_dialog = dialog
        _ACTIVE_TASKS.add(task)
        dialog.show()
        QThreadPool.globalInstance().start(task)

    def cancel(self) -> None:
        if self.task is not None:
            self.task.cancel_event.set()
