# SPDX-License-Identifier: GPL-3.0-only
"""Tools > Add to Steam / Remove from Steam (steam_shortcuts.py)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressDialog,
    QVBoxLayout,
    QWidget,
)

from .artwork import game_artwork
from .cli import refers_to
from .custom_artwork import KINDS
from .steam_accounts import steam_is_running
from .steam_shortcuts import (
    LauncherShortcut,
    ShortcutError,
    SteamUser,
    add_or_update_shortcut,
    build_spec,
    close_steam,
    launcher_shortcuts,
    remove_shortcuts,
    shortcut_name,
    steam_users,
)

if TYPE_CHECKING:
    from .ui import MainWindow

TITLE_ADD = "Add to Steam"
TITLE_REMOVE = "Remove from Steam"
APP_ID_ROLE = Qt.UserRole + 1


class _CloseSignals(QObject):
    done = Signal(bool, str)


class _CloseTask(QRunnable):
    def __init__(self, function: Callable[[], bool], signals: _CloseSignals):
        super().__init__()
        self.function = function
        self.signals = signals

    def run(self) -> None:
        try:
            closed, message = self.function(), ""
        except (OSError, ValueError) as error:
            closed, message = False, str(error)
        try:
            self.signals.done.emit(closed, message)
        except RuntimeError:
            pass


class RemoveShortcutsDialog(QDialog):
    """Pick which launcher-created shortcuts to remove."""

    def __init__(
        self,
        shortcuts: list[LauncherShortcut],
        preselected: set[int],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(TITLE_REMOVE)
        layout = QVBoxLayout(self)
        label = QLabel(
            "Shortcuts Proton Launcher added to Steam. Other shortcuts are not "
            "listed and are never changed."
        )
        label.setWordWrap(True)
        layout.addWidget(label)
        self.list = QListWidget()
        for shortcut in shortcuts:
            item = QListWidgetItem(f"{shortcut.name}  ({shortcut.reference})")
            item.setData(APP_ID_ROLE, shortcut.app_id)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(
                Qt.Checked if shortcut.app_id in preselected else Qt.Unchecked
            )
            self.list.addItem(item)
        layout.addWidget(self.list)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.remove_button = buttons.addButton("Remove", QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def checked_ids(self) -> set[int]:
        return {
            int(self.list.item(row).data(APP_ID_ROLE))
            for row in range(self.list.count())
            if self.list.item(row).checkState() == Qt.Checked
        }


class SteamShortcutActions(QObject):
    """Add the selected game to Steam, or remove launcher shortcuts again."""

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self.window = window
        # Replaced in tests.
        self.is_running: Callable[[Path], bool] = steam_is_running
        self.close_steam: Callable[[Path, list[str]], bool] = (
            lambda root, executable: close_steam(
                root, executable, is_running=self.is_running
            )
        )
        self.start_steam: Callable[[list[str]], None] = window._start_steam
        self.pool = QThreadPool.globalInstance()
        self._busy = False

    # Accounts --------------------------------------------------------------

    def users(self) -> list[SteamUser]:
        result: list[SteamUser] = []
        seen: set[tuple[Path, str]] = set()
        for root in self.window.steam_roots:
            for user in steam_users(root):
                key = (user.steam_root.resolve(), user.account_id)
                if key not in seen:
                    seen.add(key)
                    result.append(user)
        return result

    def choose_user(self, title: str) -> SteamUser | None:
        users = self.users()
        if not users:
            QMessageBox.warning(
                self.window,
                title,
                "No Steam account was found. Sign in to Steam once, then try again.",
            )
            return None
        if len(users) == 1:
            return users[0]
        roots = {user.steam_root for user in users}
        labels = [
            user.label + (f" — {user.steam_root}" if len(roots) > 1 else "")
            for user in users
        ]
        label, accepted = QInputDialog.getItem(
            self.window, title, "Steam account", labels, 0, False
        )
        if not accepted or label not in labels:
            return None
        return users[labels.index(label)]

    # Steam must be closed ----------------------------------------------------

    def with_steam_closed(
        self, steam_root: Path, title: str, action: Callable[[], None]
    ) -> None:
        """Run ``action`` once Steam is closed; offer to close and restart it."""
        if self._busy:
            return
        if not self.is_running(steam_root):
            action()
            return
        executable = self.window._steam_executable(steam_root)
        answer = QMessageBox.question(
            self.window,
            title,
            "Steam is running. It keeps its shortcuts in memory and writes them "
            "back while it runs, so changes made now would be lost.\n\n"
            + (
                "Close Steam (and any game it runs), make the change, and start "
                "Steam again?"
                if executable
                else "Close Steam, then try again."
            ),
            (QMessageBox.Yes | QMessageBox.No) if executable else QMessageBox.Ok,
        )
        if not executable or answer != QMessageBox.Yes:
            return
        progress = QProgressDialog("Closing Steam…", "", 0, 0, self.window)
        progress.setWindowTitle(title)
        progress.setWindowModality(Qt.ApplicationModal)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.show()
        self._busy = True
        signals = _CloseSignals(self)

        def done(closed: bool, message: str) -> None:
            self._busy = False
            progress.close()
            if not closed:
                QMessageBox.warning(
                    self.window,
                    title,
                    message
                    or "Steam did not close within 30 seconds. Nothing was changed.",
                )
                return
            try:
                action()
            finally:
                try:
                    self.start_steam(executable)
                except OSError as error:
                    self.window._log(f"Could not start Steam again: {error}")

        signals.done.connect(done)
        self.pool.start(
            _CloseTask(lambda: self.close_steam(steam_root, executable), signals)
        )

    # Actions -----------------------------------------------------------------

    def add_current(self) -> None:
        window = self.window
        game = window.current_game()
        profile = window.current_profile
        if game is None or profile is None:
            QMessageBox.information(window, TITLE_ADD, "Choose a game first")
            return
        if window.named_profile_dirty:
            QMessageBox.information(
                window,
                TITLE_ADD,
                "Save the profile first; the Steam shortcut uses the saved profile.",
            )
            return
        user = self.choose_user(TITLE_ADD)
        if user is None:
            return
        # The full key stays unambiguous when another Steam root gets the same
        # app; a short "steam:APPID" from older versions is updated in place.
        spec = build_spec(shortcut_name(game.name, profile.name), game.key, profile.id)
        games = list(window.games)
        images = {kind: path for kind in KINDS if (path := game_artwork(game, kind))}

        def add() -> None:
            try:
                result = add_or_update_shortcut(
                    user,
                    spec,
                    images,
                    is_running=self.is_running,
                    same_game=lambda reference: refers_to(reference, game, games),
                )
            except (ShortcutError, OSError, ValueError) as error:
                QMessageBox.warning(window, TITLE_ADD, str(error))
                return
            verb = "Added" if result.created else "Updated"
            window._log(
                f"{verb} Steam shortcut “{spec.app_name}” ({result.app_id}) in "
                f"{result.path}",
                game.key,
            )
            if result.cleared_compat_tool:
                window._log(
                    f"Removed the forced compatibility tool "
                    f"{result.cleared_compat_tool} from the shortcut",
                    game.key,
                )
            window.status.setText(f"{verb} “{spec.app_name}” in Steam")

        self.with_steam_closed(user.steam_root, TITLE_ADD, add)

    def remove_dialog(self) -> None:
        window = self.window
        user = self.choose_user(TITLE_REMOVE)
        if user is None:
            return
        try:
            shortcuts = launcher_shortcuts(user)
        except ShortcutError as error:
            QMessageBox.warning(window, TITLE_REMOVE, str(error))
            return
        if not shortcuts:
            QMessageBox.information(
                window, TITLE_REMOVE, f"{user.label} has no Proton Launcher shortcuts."
            )
            return
        game = window.current_game()
        preselected = {
            shortcut.app_id
            for shortcut in shortcuts
            if game is not None and refers_to(shortcut.reference, game, window.games)
        }
        dialog = RemoveShortcutsDialog(shortcuts, preselected, window)
        if dialog.exec() != QDialog.Accepted:
            return
        wanted = dialog.checked_ids()
        if not wanted:
            return

        def remove() -> None:
            try:
                removed = remove_shortcuts(user, wanted, is_running=self.is_running)
            except (ShortcutError, OSError, ValueError) as error:
                QMessageBox.warning(window, TITLE_REMOVE, str(error))
                return
            names = ", ".join(f"“{item.name}”" for item in removed)
            window._log(f"Removed Steam shortcuts {names} from {user.shortcuts_path}")
            window.status.setText(f"Removed {len(removed)} Steam shortcut(s)")

        self.with_steam_closed(user.steam_root, TITLE_REMOVE, remove)
