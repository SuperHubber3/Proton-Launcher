# SPDX-License-Identifier: GPL-3.0-only
"""Main-window side of games from outside Steam.

``ExternalLibrary`` adds "Add game…" entries to the library at once and reads
Heroic, Lutris and Bottles on a worker thread, merging their games into the
list when the scan finishes.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QWidget,
)

from .desktop_entries import remove_entries
from .external_games import (
    LauncherLocations,
    check_custom_game,
    custom_games,
    default_steam_root,
    discover_launcher_games,
    launcher_locations,
    new_custom_game,
)
from .models import DiscoveryIssue, GameEntry, GameSource

if TYPE_CHECKING:
    from .ui import MainWindow

LAUNCHER_SOURCES = frozenset(
    {
        GameSource.HEROIC_EPIC,
        GameSource.HEROIC_GOG,
        GameSource.HEROIC_AMAZON,
        GameSource.LUTRIS,
        GameSource.BOTTLES,
    }
)
# A command-line launch waits this long for the launcher scan it may need.
SCAN_WAIT_MS = 15_000

ScanResult = tuple[list[GameEntry], list[DiscoveryIssue]]


class AddGameDialog(QDialog):
    """Name a Windows executable and optionally choose its prefix folder."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Add game")
        self.setMinimumWidth(520)
        self.result_values: tuple[str, str, str] | None = None
        form = QFormLayout(self)
        self.executable_edit = QLineEdit()
        self.executable_edit.setPlaceholderText("/path/to/Game.exe")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self.browse_executable)
        row = QHBoxLayout()
        row.addWidget(self.executable_edit, 1)
        row.addWidget(browse)
        form.addRow("Executable", row)
        self.name_edit = QLineEdit()
        form.addRow("Name", self.name_edit)
        self.prefix_edit = QLineEdit()
        self.prefix_edit.setPlaceholderText("Default: a new prefix for this game")
        browse_prefix = QPushButton("Browse…")
        browse_prefix.clicked.connect(self.browse_prefix)
        prefix_row = QHBoxLayout()
        prefix_row.addWidget(self.prefix_edit, 1)
        prefix_row.addWidget(browse_prefix)
        form.addRow("Prefix folder", prefix_row)
        note = QLabel(
            "The prefix folder is Proton compatibility data (it holds pfx). Leave "
            "it empty to let Proton Launcher create one."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        form.addRow("", note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def browse_executable(self) -> None:
        current = self.executable_edit.text().strip()
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose Windows executable",
            str(Path(current).parent) if current else str(Path.home()),
            "Windows executables (*.exe *.EXE);;All files (*)",
        )
        if path:
            self.executable_edit.setText(path)
            if not self.name_edit.text().strip():
                self.name_edit.setText(Path(path).stem)

    def browse_prefix(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self,
            "Choose compatibility-data folder",
            self.prefix_edit.text().strip() or str(Path.home()),
        )
        if path:
            self.prefix_edit.setText(path)

    def accept(self) -> None:
        try:
            self.result_values = check_custom_game(
                self.name_edit.text(),
                self.executable_edit.text(),
                self.prefix_edit.text(),
            )
        except ValueError as error:
            QMessageBox.warning(self, "Cannot add the game", str(error))
            return
        super().accept()


class _ScanSignals(QObject):
    finished = Signal(int, object)


class _LauncherScan(QRunnable):
    """Read other launchers' files off the GUI thread."""

    def __init__(
        self,
        generation: int,
        locations: LauncherLocations,
        steam_root: Path,
        signals: _ScanSignals,
    ):
        super().__init__()
        # Kept alive by ExternalLibrary so a waiting caller can read the result.
        self.setAutoDelete(False)
        self.generation = generation
        self.locations = locations
        self.steam_root = steam_root
        self.signals = signals
        self.result: ScanResult | None = None

    def run(self) -> None:
        try:
            result = discover_launcher_games(self.locations, self.steam_root)
        except Exception as error:  # noqa: BLE001 - report instead of losing it
            result = ([], [DiscoveryIssue(Path(), f"Game import failed: {error}")])
        self.result = result
        self.signals.finished.emit(self.generation, result)


class ExternalLibrary(QObject):
    # Emitted with the scan's discovery issues once its games are listed.
    scanApplied = Signal(object)

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self.window = window
        self.launcher_games: list[GameEntry] = []
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        # Not parented: a scan finishing after the window closed emits on an
        # object that still exists, and Qt drops the call to the gone receiver.
        self.signals = _ScanSignals()
        self.signals.finished.connect(self._scan_finished)
        self.generation = 0
        self.applied_generation = 0
        self.scan: _LauncherScan | None = None
        self.wanted_key = ""
        self.selection_touched = False
        window.game_combo.currentIndexChanged.connect(self._selection_changed)

    # Library ---------------------------------------------------------------

    def games(self, steam_roots: list[Path], wanted_key: str = "") -> list[GameEntry]:
        """Custom games now and the last scan's games; starts a new scan.

        ``wanted_key`` is the game the window wants selected. If it comes from
        the scan, it is selected when the scan finishes unless the user picked
        another game in the meantime.
        """
        locations = launcher_locations()
        steam_root = default_steam_root(steam_roots)
        self.wanted_key = wanted_key
        self.selection_touched = False
        self.generation += 1
        self.scan = _LauncherScan(self.generation, locations, steam_root, self.signals)
        self.pool.start(self.scan)
        custom = custom_games(
            self.window.store.settings["custom_games"],
            steam_root,
            locations.managed_prefixes,
        )
        return [*custom, *self.launcher_games]

    def wait_for_scan(self, timeout_ms: int = SCAN_WAIT_MS) -> None:
        """Finish a pending scan now, for callers that look games up by name."""
        scan = self.scan
        if scan is None or self.applied_generation >= scan.generation:
            return
        self.pool.waitForDone(timeout_ms)
        if scan.result is not None:
            self._scan_finished(scan.generation, scan.result)

    def scan_pending(self) -> bool:
        """Whether the latest scan's games are not listed yet."""
        scan = self.scan
        return scan is not None and self.applied_generation < scan.generation

    def _selection_changed(self, *_args) -> None:
        self.selection_touched = True

    def _scan_finished(self, generation: int, result: ScanResult) -> None:
        if generation != self.generation or generation <= self.applied_generation:
            return
        self.applied_generation = generation
        games, issues = result
        window = self.window
        for issue in issues:
            window._log(f"Discovery warning: {issue.path}: {issue.message}")
        if games == self.launcher_games:
            self.scanApplied.emit(issues)
            return
        self.launcher_games = games
        window.games = [
            game for game in window.games if game.source not in LAUNCHER_SOURCES
        ] + games
        current = window.game_combo.currentData()
        target = current
        if not self.selection_touched and any(
            game.key == self.wanted_key for game in games
        ):
            target = self.wanted_key
        window._populate_game_combo(target)
        if window.game_combo.currentData() != current:
            window.game_changed()
        self.scanApplied.emit(issues)

    # Actions ---------------------------------------------------------------

    def update_actions(self, game: GameEntry | None) -> None:
        window = self.window
        removable = game is not None and game.source == GameSource.CUSTOM
        window.remove_game_action.setEnabled(removable)
        steam = game is None or game.source.is_steam
        window.copy_steam_options_action.setEnabled(steam)

    def add_game(self) -> GameEntry | None:
        window = self.window
        dialog = AddGameDialog(window)
        if dialog.exec() != QDialog.Accepted or dialog.result_values is None:
            return None
        name, executable, prefix = dialog.result_values
        record = new_custom_game(name, executable, prefix)
        settings = window.store.settings
        settings["custom_games"] = [*settings["custom_games"], record]
        window.store.save()
        locations = launcher_locations()
        game = custom_games(
            [record],
            default_steam_root(window.steam_roots),
            locations.managed_prefixes,
        )[0]
        window.games.append(game)
        window._populate_game_combo(game.key)
        window.game_changed()
        window._log(f"Added {game.name} to the library", game.key)
        return game

    def remove_current(self) -> bool:
        window = self.window
        game = window.current_game()
        if game is None or game.source != GameSource.CUSTOM:
            return False
        if any(record.game_key == game.key for record in window.active_sessions):
            QMessageBox.information(
                window,
                "Game is running",
                f"Stop {game.name} before removing it from the library.",
            )
            return False
        answer = QMessageBox.question(
            window,
            "Remove from library?",
            f"Remove “{game.name}” from the library?\n\n"
            "Its profiles, playtime and desktop shortcuts are removed. The game "
            f"files and its prefix are kept:\n{window._prefix_for_game(game)}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return False
        # Leaving the game must not save its profile again (that would put
        # the removed game back into the configuration).
        window.autosave_timer.stop()
        window.named_profile_dirty = False
        window.current_profile = None
        store = window.store
        store.settings["custom_games"] = [
            record
            for record in store.settings["custom_games"]
            if record.get("id") != game.external_id
        ]
        store.data["games"].pop(game.key, None)
        if store.data.get("last_game") == game.key:
            store.data["last_game"] = ""
        store.save()
        try:
            remove_entries(game)
        except OSError as error:
            window._log(f"Could not remove desktop shortcuts: {error}")
        window.games = [item for item in window.games if item.key != game.key]
        window._populate_game_combo("")
        window.game_changed()
        window._log(f"Removed {game.name} from the library")
        window.status.setText(f"Removed {game.name} from the library")
        return True
