# SPDX-License-Identifier: GPL-3.0-only
"""Tools > Set artwork: pick a game's images from files or SteamGridDB."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .artwork import game_artwork
from .custom_artwork import (
    KIND_LABELS,
    KINDS,
    ArtworkError,
    custom_artwork,
    remove_custom_artwork,
    store_artwork_bytes,
    store_artwork_file,
)
from .models import GameEntry, GameSource
from .steamgriddb import (
    SGDBGame,
    SGDBImage,
    SteamGridDBClient,
    SteamGridDBError,
    Transport,
    download_image,
    urllib_transport,
)

if TYPE_CHECKING:
    from .ui import MainWindow

PREVIEW_SIZES = {
    "header": QSize(230, 108),
    "capsule": QSize(72, 108),
    "hero": QSize(230, 74),
    "logo": QSize(160, 60),
    "icon": QSize(48, 48),
}
THUMBNAIL_SIZES = {
    "header": QSize(230, 108),
    "capsule": QSize(120, 180),
    "hero": QSize(300, 97),
    "logo": QSize(200, 80),
    "icon": QSize(64, 64),
}
# Thumbnails fetched per result page; SteamGridDB returns up to 50.
MAX_THUMBNAILS = 30
IMAGE_ROLE = Qt.UserRole + 1
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.ico *.gif *.bmp)"


class _Signals(QObject):
    finished = Signal(int, object)
    failed = Signal(int, str)


class _Task(QRunnable):
    """Run one blocking call off the GUI thread and report with its ticket."""

    def __init__(self, ticket: int, function: Callable[[], Any], signals: _Signals):
        super().__init__()
        self.ticket = ticket
        self.function = function
        self.signals = signals

    def run(self) -> None:
        try:
            result = self.function()
        except (SteamGridDBError, ArtworkError, OSError, ValueError) as error:
            message = str(error)
            try:
                self.signals.failed.emit(self.ticket, message)
            except RuntimeError:
                pass  # the dialog closed meanwhile
            return
        except Exception as error:  # noqa: BLE001 - never let a worker crash
            message = f"Unexpected error: {error}"
            try:
                self.signals.failed.emit(self.ticket, message)
            except RuntimeError:
                pass
            return
        try:
            self.signals.finished.emit(self.ticket, result)
        except RuntimeError:
            pass


def _thumbnail(data: bytes, size: QSize) -> QImage | None:
    image = QImage.fromData(data)
    if image.isNull():
        return None
    return image.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)


class SteamGridDBDialog(QDialog):
    """Search SteamGridDB and download one image of ``kind``."""

    def __init__(
        self,
        api_key: str,
        game: GameEntry,
        kind: str,
        parent: QWidget | None = None,
        transport: Transport = urllib_transport,
        pool: QThreadPool | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"SteamGridDB · {KIND_LABELS[kind]}")
        self.resize(760, 560)
        self.game = game
        self.kind = kind
        self.transport = transport
        self.client = SteamGridDBClient(api_key, transport)
        self.pool = pool or QThreadPool.globalInstance()
        self.image_data: bytes | None = None
        self._tickets: dict[str, int] = {}
        self._next_ticket = 0
        self._handlers: dict[int, tuple[Callable[[Any], None], str]] = {}
        self.signals = _Signals(self)
        self.signals.finished.connect(self._finished)
        self.signals.failed.connect(self._failed)

        layout = QVBoxLayout(self)
        search_row = QHBoxLayout()
        self.search_edit = QLineEdit(game.name)
        self.search_edit.returnPressed.connect(self.search)
        search_row.addWidget(self.search_edit, 1)
        self.search_button = QPushButton("Search")
        self.search_button.clicked.connect(self.search)
        search_row.addWidget(self.search_button)
        layout.addLayout(search_row)
        game_row = QHBoxLayout()
        game_row.addWidget(QLabel("Game"))
        self.game_combo = QComboBox()
        self.game_combo.currentIndexChanged.connect(self._game_selected)
        game_row.addWidget(self.game_combo, 1)
        layout.addLayout(game_row)
        self.images = QListWidget()
        self.images.setViewMode(QListView.IconMode)
        self.images.setResizeMode(QListView.Adjust)
        self.images.setMovement(QListView.Static)
        self.images.setIconSize(THUMBNAIL_SIZES[kind])
        self.images.setSpacing(6)
        self.images.itemSelectionChanged.connect(self._update_buttons)
        self.images.itemDoubleClicked.connect(lambda _item: self.use_selected())
        layout.addWidget(self.images, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        note = QLabel(
            "Only the game's name or Steam app ID and your API key are sent to "
            "SteamGridDB."
        )
        note.setStyleSheet("color: palette(mid);")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.use_button = self.buttons.addButton(
            "Use this image", QDialogButtonBox.AcceptRole
        )
        self.use_button.setEnabled(False)
        self.use_button.clicked.connect(self.use_selected)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    # Background work -------------------------------------------------------

    def _start(
        self,
        channel: str,
        function: Callable[[], Any],
        done: Callable[[Any], None],
    ) -> int:
        """Run ``function``; a newer call on the same channel wins."""
        self._next_ticket += 1
        ticket = self._next_ticket
        self._tickets[channel] = ticket
        self._handlers[ticket] = (done, channel)
        self.pool.start(_Task(ticket, function, self.signals))
        return ticket

    def _cancel(self, *channels: str) -> None:
        """Ignore the outstanding results of ``channels``."""
        for channel in channels:
            self._tickets.pop(channel, None)

    def _finished(self, ticket: int, result: Any) -> None:
        handler = self._handlers.pop(ticket, None)
        if handler is None:
            return
        done, channel = handler
        if channel.startswith("thumb:") or self._tickets.get(channel) == ticket:
            done(result)

    def _failed(self, ticket: int, message: str) -> None:
        handler = self._handlers.pop(ticket, None)
        if handler is None:
            return
        _done, channel = handler
        if channel.startswith("thumb:"):
            return  # a missing thumbnail just stays blank
        if self._tickets.get(channel) != ticket:
            return
        self.status.setText(message)
        self.search_button.setEnabled(True)
        self._update_buttons()

    def start(self) -> None:
        """Look the game up: by Steam app ID for Steam games, else by name."""
        if self.game.source == GameSource.STEAM:
            app_id = self.game.app_id
            self.status.setText("Looking up the Steam app on SteamGridDB…")
            self._start(
                "search",
                lambda: self.client.game_for_steam_app(app_id),
                self._steam_game_found,
            )
        else:
            self.search()

    def _steam_game_found(self, game: SGDBGame | None) -> None:
        if game is None:
            self.search()
            return
        self._show_games([game])

    def search(self) -> None:
        term = self.search_edit.text().strip()
        if not term:
            self.status.setText("Enter a game name to search for")
            return
        self.search_button.setEnabled(False)
        self.status.setText(f"Searching SteamGridDB for “{term}”…")
        self._start("search", lambda: self.client.search(term), self._show_games)

    def _show_games(self, games: list[SGDBGame]) -> None:
        # Images and a download asked for under the old game list no longer
        # belong to what the dialog shows.
        self._cancel("images", "download")
        self.search_button.setEnabled(True)
        self.game_combo.blockSignals(True)
        self.game_combo.clear()
        for game in games:
            label = game.label + ("  ✓" if game.verified else "")
            self.game_combo.addItem(label, game.id)
        self.game_combo.blockSignals(False)
        if not games:
            self.images.clear()
            self.status.setText("SteamGridDB found no matching game")
            self._update_buttons()
            return
        self.game_combo.setCurrentIndex(0)
        self._game_selected()

    def _game_selected(self, *_args) -> None:
        game_id = self.game_combo.currentData()
        self._cancel("images", "download")
        self.images.clear()
        self._update_buttons()
        if game_id is None:
            return
        self.status.setText("Loading images…")
        kind = self.kind
        self._start(
            "images",
            lambda: self.client.images(int(game_id), kind),
            self._show_images,
        )

    def _show_images(self, images: list[SGDBImage]) -> None:
        self.images.clear()
        if not images:
            self.status.setText("SteamGridDB has no images of this kind for the game")
            return
        self.status.setText(f"{len(images)} images")
        size = THUMBNAIL_SIZES[self.kind]
        placeholder = QPixmap(size)
        placeholder.fill(Qt.transparent)
        for index, image in enumerate(images):
            item = QListWidgetItem(QIcon(placeholder), image.label)
            item.setData(IMAGE_ROLE, image)
            item.setToolTip(image.url)
            self.images.addItem(item)
            if index < MAX_THUMBNAILS:
                self._load_thumbnail(item, image, size)

    def _load_thumbnail(self, item: QListWidgetItem, image: SGDBImage, size) -> None:
        transport = self.transport

        def fetch() -> QImage | None:
            return _thumbnail(download_image(image.thumb, transport), size)

        def show(result: QImage | None) -> None:
            if result is None:
                return
            try:
                item.setIcon(QIcon(QPixmap.fromImage(result)))
            except RuntimeError:
                pass  # the list was cleared meanwhile

        self._start(f"thumb:{image.id}:{id(item)}", fetch, show)

    def _update_buttons(self) -> None:
        self.use_button.setEnabled(bool(self.images.selectedItems()))

    def selected_image(self) -> SGDBImage | None:
        items = self.images.selectedItems()
        return items[0].data(IMAGE_ROLE) if items else None

    def use_selected(self) -> None:
        image = self.selected_image()
        if image is None:
            return
        self.use_button.setEnabled(False)
        self.status.setText("Downloading the image…")
        transport = self.transport
        self._start(
            "download", lambda: download_image(image.url, transport), self._downloaded
        )

    def _downloaded(self, data: bytes) -> None:
        if QImage.fromData(data).isNull():
            self.status.setText("The downloaded file is not an image this app reads")
            self._update_buttons()
            return
        self.image_data = data
        self.accept()

    def exec(self) -> int:  # noqa: A003 - Qt name
        self.start()
        return super().exec()


class ArtworkDialog(QDialog):
    """Show each kind of artwork for a game and let the user replace it."""

    def __init__(
        self,
        game: GameEntry,
        api_key: str = "",
        parent: QWidget | None = None,
        changed: Callable[[GameEntry], None] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Artwork · {game.name}")
        self.game = game
        self.api_key = api_key
        self.changed_callback = changed
        self.previews: dict[str, QLabel] = {}
        self.sources: dict[str, QLabel] = {}
        self.remove_buttons: dict[str, QPushButton] = {}
        self.sgdb_buttons: dict[str, QPushButton] = {}

        layout = QVBoxLayout(self)
        grid = QGridLayout()
        for row, kind in enumerate(KINDS):
            name = QLabel(KIND_LABELS[kind])
            grid.addWidget(name, row, 0)
            preview = QLabel()
            preview.setFixedSize(PREVIEW_SIZES[kind])
            preview.setAlignment(Qt.AlignCenter)
            preview.setStyleSheet("border: 1px solid palette(mid);")
            grid.addWidget(preview, row, 1)
            source = QLabel()
            source.setStyleSheet("color: palette(mid);")
            grid.addWidget(source, row, 2)
            choose = QPushButton("Choose file…")
            choose.clicked.connect(lambda _checked=False, k=kind: self.choose_file(k))
            grid.addWidget(choose, row, 3)
            sgdb = QPushButton("SteamGridDB…")
            sgdb.clicked.connect(lambda _checked=False, k=kind: self.search_sgdb(k))
            grid.addWidget(sgdb, row, 4)
            remove = QPushButton("Remove")
            remove.clicked.connect(lambda _checked=False, k=kind: self.remove(k))
            grid.addWidget(remove, row, 5)
            self.previews[kind] = preview
            self.sources[kind] = source
            self.remove_buttons[kind] = remove
            self.sgdb_buttons[kind] = sgdb
        layout.addLayout(grid)
        note = QLabel(
            "Chosen images are copied into Proton Launcher's own folder and "
            "replace Steam's, Heroic's and Lutris's artwork for this game."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    def refresh(self) -> None:
        for kind in KINDS:
            custom = custom_artwork(self.game.key, kind)
            path = custom or game_artwork(self.game, kind)
            pixmap = QPixmap(str(path)) if path else QPixmap()
            preview = self.previews[kind]
            if pixmap.isNull():
                preview.setPixmap(QPixmap())
                preview.setText("None")
            else:
                preview.setText("")
                preview.setPixmap(
                    pixmap.scaled(
                        PREVIEW_SIZES[kind], Qt.KeepAspectRatio, Qt.SmoothTransformation
                    )
                )
            if custom:
                origin = "Custom"
            elif path:
                origin = _origin(self.game)
            else:
                origin = ""
            self.sources[kind].setText(origin)
            self.remove_buttons[kind].setEnabled(custom is not None)
            self.sgdb_buttons[kind].setToolTip(
                ""
                if self.api_key
                else "Enter a SteamGridDB API key in Settings > Integrations"
            )

    def _changed(self) -> None:
        self.refresh()
        if self.changed_callback is not None:
            self.changed_callback(self.game)

    def choose_file(self, kind: str) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, f"Choose {KIND_LABELS[kind].lower()}", str(Path.home()), IMAGE_FILTER
        )
        if not path:
            return
        try:
            store_artwork_file(self.game.key, kind, Path(path))
        except (ArtworkError, OSError) as error:
            QMessageBox.warning(self, "Could not use the image", str(error))
            return
        self._changed()

    def search_sgdb(self, kind: str) -> None:
        if not self.api_key:
            QMessageBox.information(
                self,
                "SteamGridDB",
                "Enter your SteamGridDB API key in Settings > Integrations first. "
                "You can create one in your SteamGridDB profile preferences.",
            )
            return
        dialog = self.make_sgdb_dialog(kind)
        if dialog.exec() != QDialog.Accepted or dialog.image_data is None:
            return
        try:
            store_artwork_bytes(self.game.key, kind, dialog.image_data)
        except (ArtworkError, OSError) as error:
            QMessageBox.warning(self, "Could not use the image", str(error))
            return
        self._changed()

    def make_sgdb_dialog(self, kind: str) -> SteamGridDBDialog:
        return SteamGridDBDialog(self.api_key, self.game, kind, self)

    def remove(self, kind: str) -> None:
        try:
            removed = remove_custom_artwork(self.game.key, kind)
        except OSError as error:
            QMessageBox.warning(self, "Could not remove the image", str(error))
            return
        if removed:
            self._changed()


def _origin(game: GameEntry) -> str:
    if game.source.is_steam:
        return "From Steam"
    if game.source in {
        GameSource.HEROIC_EPIC,
        GameSource.HEROIC_GOG,
        GameSource.HEROIC_AMAZON,
    }:
        return "From Heroic"
    if game.source == GameSource.LUTRIS:
        return "From Lutris"
    return ""


def refresh_window_artwork(window: MainWindow, game: GameEntry) -> None:
    """Show changed artwork in the game list and header right away."""
    window.icon_cache.pop(game.key, None)
    # The library sidebar (library_panel.py) caches its own thumbnails.
    model = getattr(getattr(window, "library", None), "model", None)
    thumbnails = getattr(model, "thumbnails", None)
    if isinstance(thumbnails, dict):
        thumbnails.pop(game.key, None)
        model.refresh_key(game.key)
    window._populate_game_combo()
    window._update_library_widgets(window.current_game())


def open_artwork_dialog(window: MainWindow) -> None:
    game = window.current_game()
    if game is None:
        QMessageBox.information(window, "Set artwork", "Choose a game first")
        return
    dialog = ArtworkDialog(
        game,
        str(window.store.settings.get("steamgriddb_api_key", "")),
        window,
        lambda changed: refresh_window_artwork(window, changed),
    )
    dialog.exec()
