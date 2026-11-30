# SPDX-License-Identifier: GPL-3.0-only
"""Main-window side of the library: filters, the sidebar, tags and notes.

``LibraryController`` owns the Filter button, the optional library sidebar,
the Tags & notes dialog and the PCGamingWiki button. The order and filter
rules live in ``library_view`` so couch mode lists games the same way.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import (
    QAbstractListModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QRect,
    QRunnable,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QThreadPool,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QImage,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .artwork import game_artwork
from .library_view import (
    SOURCE_FILTERS,
    STATUS_FILTERS,
    LibraryFilter,
    all_tags,
    cached_protondb_tier,
    game_tags,
    has_notes,
    is_listed,
    library_order,
    matches_filter,
    matches_search,
    pcgamingwiki_url,
    playtime_badge,
    protondb_tier_label,
    tag_key,
)
from .models import GameEntry
from .sessions import SessionKind
from .tags_notes_dialog import TagsNotesDialog

if TYPE_CHECKING:
    from .ui import MainWindow

THUMBNAIL_SIZE = 40
ROW_HEIGHT = 48
TIER_COLOURS = {
    "native": "#2e9e55",
    "platinum": "#7d93ab",
    "gold": "#b8992a",
    "silver": "#8a8a8a",
    "bronze": "#b06a28",
    "borked": "#d64545",
}
RUNNING_COLOUR = QColor("#3ecf6e")

KeyRole = Qt.UserRole + 1
GameRole = Qt.UserRole + 2
OutsideRole = Qt.UserRole + 3


class _ThumbnailSignals(QObject):
    loaded = Signal(str, object)


class _ThumbnailLoad(QRunnable):
    """Find and shrink a game's icon or capsule off the GUI thread."""

    def __init__(self, game: GameEntry, signals: _ThumbnailSignals):
        super().__init__()
        self.game = game
        self.signals = signals

    def run(self) -> None:
        image = None
        try:
            for kind in ("icon", "capsule", "header"):
                path = game_artwork(self.game, kind)
                if path is None:
                    continue
                loaded = QImage(str(path))
                if not loaded.isNull():
                    image = loaded.scaled(
                        THUMBNAIL_SIZE,
                        THUMBNAIL_SIZE,
                        Qt.KeepAspectRatio,
                        Qt.SmoothTransformation,
                    )
                    break
        except Exception:  # noqa: BLE001 - a broken image only loses the thumbnail
            image = None
        try:
            self.signals.loaded.emit(self.game.key, image)
        except RuntimeError:
            pass  # the window closed while loading


class LibraryListModel(QAbstractListModel):
    """The listed games; thumbnails load when a row is first painted."""

    def __init__(
        self,
        metadata: Callable[[], dict],
        tier: Callable[[GameEntry], str],
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.metadata = metadata
        self.tier = tier
        self.games: list[GameEntry] = []
        self.rows: dict[str, int] = {}
        self.outside: set[str] = set()
        self.running: set[str] = set()
        self.thumbnails: dict[str, QPixmap | None] = {}
        self.pending: set[str] = set()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.signals = _ThumbnailSignals(self)
        self.signals.loaded.connect(self._thumbnail_loaded)

    def set_games(self, games: list[GameEntry], outside: Iterable[str] = ()) -> None:
        self.beginResetModel()
        self.games = list(games)
        self.rows = {game.key: row for row, game in enumerate(self.games)}
        self.outside = set(outside)
        self.endResetModel()

    def set_running(self, running: set[str]) -> None:
        changed = self.running ^ running
        self.running = set(running)
        for key in changed:
            self.refresh_key(key)

    def refresh_key(self, key: str) -> None:
        row = self.rows.get(key)
        if row is not None:
            index = self.index(row)
            self.dataChanged.emit(index, index)

    def refresh_all(self) -> None:
        if self.games:
            self.dataChanged.emit(self.index(0), self.index(len(self.games) - 1))

    def clear_thumbnails(self) -> None:
        self.thumbnails.clear()
        self.refresh_all()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008, N802
        return 0 if parent.isValid() else len(self.games)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self.games):
            return None
        game = self.games[index.row()]
        if role == Qt.DisplayRole:
            return game.name
        if role == KeyRole:
            return game.key
        if role == GameRole:
            return game
        if role == OutsideRole:
            return game.key in self.outside
        if role == Qt.ToolTipRole:
            meta = self.metadata().get(game.key, {})
            parts = [game.label]
            tags = game_tags(meta)
            if tags:
                parts.append("Tags: " + ", ".join(tags))
            if game.key in self.outside:
                parts.append("Selected, but outside the current filter")
            return "\n".join(parts)
        if role == Qt.DecorationRole:
            return self.thumbnail(game)
        return None

    def thumbnail(self, game: GameEntry) -> QPixmap | None:
        if game.key in self.thumbnails:
            return self.thumbnails[game.key]
        if game.key not in self.pending:
            self.pending.add(game.key)
            self.pool.start(_ThumbnailLoad(game, self.signals))
        return None

    def _thumbnail_loaded(self, key: str, image: QImage | None) -> None:
        self.pending.discard(key)
        self.thumbnails[key] = QPixmap.fromImage(image) if image is not None else None
        self.refresh_key(key)

    def shutdown(self) -> None:
        self.pool.clear()
        self.pool.waitForDone(2000)


class LibrarySearchProxy(QSortFilterProxyModel):
    """Rows whose name or tags contain every word of the search text."""

    def __init__(self, metadata: Callable[[], dict], parent: QObject | None = None):
        super().__init__(parent)
        self.metadata = metadata
        self.search = ""

    def set_search(self, text: str) -> None:
        # Qt 6.10 replaced invalidateFilter() with this pair.
        self.beginFilterChange()
        self.search = text
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:  # noqa: N802
        if not self.search.strip():
            return True
        game = self.sourceModel().index(row, 0, parent).data(GameRole)
        if game is None:
            return False
        return matches_search(game, self.metadata().get(game.key, {}), self.search)


class LibraryItemDelegate(QStyledItemDelegate):
    """Thumbnail, name, running dot, playtime and ProtonDB tier on one row."""

    def __init__(
        self,
        model: LibraryListModel,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.model = model

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt override
        return QSize(200, ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        game: GameEntry | None = index.data(GameRole)
        if game is None:
            return
        meta = self.model.metadata().get(game.key, {})
        view_option = QStyleOptionViewItem(option)
        self.initStyleOption(view_option, index)
        view_option.text = ""
        view_option.icon = QIcon()
        widget = option.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, view_option, painter, widget)

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(4, 4, -6, -4)
        selected = bool(option.state & QStyle.State_Selected)
        palette = option.palette
        text_colour = palette.highlightedText() if selected else palette.text()
        muted = QColor(text_colour.color())
        muted.setAlpha(160)

        thumb_rect = QRect(rect.left(), rect.top(), THUMBNAIL_SIZE, rect.height())
        pixmap = index.data(Qt.DecorationRole)
        if isinstance(pixmap, QPixmap) and not pixmap.isNull():
            x = thumb_rect.left() + (THUMBNAIL_SIZE - pixmap.width()) // 2
            y = thumb_rect.top() + (thumb_rect.height() - pixmap.height()) // 2
            painter.drawPixmap(x, y, pixmap)
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(128, 128, 128, 60))
            painter.drawRoundedRect(thumb_rect.adjusted(2, 2, -2, -2), 4, 4)

        left = thumb_rect.right() + 10
        right = rect.right()
        tier = protondb_tier_label(self.model.tier(game))
        font = QFont(option.font)
        small = QFont(option.font)
        small.setPointSizeF(max(6.0, small.pointSizeF() * 0.85))
        if tier:
            painter.setFont(small)
            metrics = painter.fontMetrics()
            width = metrics.horizontalAdvance(tier) + 12
            badge = QRect(right - width, rect.center().y() - 9, width, 18)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(TIER_COLOURS.get(tier.casefold(), "#777777")))
            painter.drawRoundedRect(badge, 9, 9)
            painter.setPen(QColor("white"))
            painter.drawText(badge, Qt.AlignCenter, tier)
            right = badge.left() - 6

        line_height = rect.height() // 2
        name_rect = QRect(left, rect.top(), right - left, line_height)
        if game.key in self.model.running:
            painter.setPen(Qt.NoPen)
            painter.setBrush(RUNNING_COLOUR)
            painter.drawEllipse(left, name_rect.center().y() - 4, 8, 8)
            name_rect.setLeft(left + 14)
        outside = game.key in self.model.outside
        font.setItalic(outside)
        painter.setFont(font)
        painter.setPen(muted if outside else text_colour.color())
        name = game.name
        if meta.get("favorite"):
            name += "  ★"
        if has_notes(meta):
            name += "  ✎"
        painter.drawText(
            name_rect,
            Qt.AlignLeft | Qt.AlignBottom,
            painter.fontMetrics().elidedText(name, Qt.ElideRight, name_rect.width()),
        )
        details = [game.source.display_name]
        playtime = playtime_badge(meta)
        if playtime:
            details.append(playtime)
        if outside:
            details.append("outside filter")
        painter.setFont(small)
        painter.setPen(muted)
        detail_rect = QRect(left, rect.top() + line_height, right - left, line_height)
        painter.drawText(
            detail_rect,
            Qt.AlignLeft | Qt.AlignTop,
            painter.fontMetrics().elidedText(
                " · ".join(details), Qt.ElideRight, detail_rect.width()
            ),
        )
        painter.restore()


class LibrarySidebar(QWidget):
    """A searchable list of the library; picking a row picks the game."""

    game_picked = Signal(str)

    def __init__(self, model: LibraryListModel, parent: QWidget | None = None):
        super().__init__(parent)
        self.model = model
        self.syncing = False
        # The game list's selection, kept while a search hides its row.
        self.current_key = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search library")
        self.search_edit.setClearButtonEnabled(True)
        layout.addWidget(self.search_edit)
        self.proxy = LibrarySearchProxy(model.metadata, self)
        self.proxy.setSourceModel(model)
        self.view = QListView()
        self.view.setModel(self.proxy)
        self.view.setUniformItemSizes(True)
        self.view.setSelectionMode(QAbstractItemView.SingleSelection)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setItemDelegate(LibraryItemDelegate(model, self.view))
        self.view.setIconSize(QSize(THUMBNAIL_SIZE, THUMBNAIL_SIZE))
        layout.addWidget(self.view, 1)
        self.search_edit.textChanged.connect(self._search_changed)
        self.view.selectionModel().selectionChanged.connect(self._selection_changed)
        self.setMinimumWidth(220)

    def _search_changed(self, text: str) -> None:
        self.syncing = True
        try:
            self.proxy.set_search(text)
        finally:
            self.syncing = False
        self.select_key(self.current_key)

    def _selection_changed(
        self, selected: QItemSelection, _deselected: QItemSelection
    ) -> None:
        # A click moves the current row first and selects it afterwards, and
        # focusing the list moves the current row without selecting it, so
        # only a completed selection picks a game.
        if self.syncing:
            return
        indexes = selected.indexes()
        if len(indexes) != 1:
            return
        key = indexes[0].data(KeyRole)
        if key and key != self.current_key:
            self.game_picked.emit(key)

    def selected_key(self) -> str:
        index = self.view.selectionModel().currentIndex()
        return str(index.data(KeyRole) or "") if index.isValid() else ""

    def visible_keys(self) -> list[str]:
        return [
            self.proxy.index(row, 0).data(KeyRole)
            for row in range(self.proxy.rowCount())
        ]

    def select_key(self, key: str | None) -> None:
        """Show ``key`` as selected without telling the window to switch."""
        self.current_key = key or ""
        row = self.model.rows.get(self.current_key)
        self.syncing = True
        try:
            selection = self.view.selectionModel()
            index = (
                self.proxy.mapFromSource(self.model.index(row))
                if row is not None
                else QModelIndex()
            )
            if index.isValid():
                selection.setCurrentIndex(index, QItemSelectionModel.ClearAndSelect)
                self.view.scrollTo(index)
            else:
                selection.clearSelection()
                selection.setCurrentIndex(QModelIndex(), QItemSelectionModel.Clear)
        finally:
            self.syncing = False


class LibraryController(QObject):
    """Filters, sidebar, tags and notes for the main window's game list."""

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self.window = window
        self.filter = LibraryFilter.from_setting(
            window.store.settings.get("library_filter")
        )
        self.running: set[str] = set()

        self.filter_button = QToolButton()
        self.filter_button.setPopupMode(QToolButton.InstantPopup)
        self.filter_button.setToolTip("Show only some games")
        self.filter_menu = QMenu(self.filter_button)
        self.filter_menu.aboutToShow.connect(self._build_filter_menu)
        self.filter_button.setMenu(self.filter_menu)

        self.notes_button = QToolButton()
        self.notes_button.setText("Tags && notes…")
        self.notes_button.setToolTip("Tag this game and keep notes about it")
        self.notes_button.clicked.connect(self.edit_tags_and_notes)

        self.info_label = QLabel()
        self.info_label.setStyleSheet("color: palette(mid);")
        self.info_label.setTextFormat(Qt.RichText)
        self.info_label.linkActivated.connect(lambda _link: self.edit_tags_and_notes())
        self.info_label.hide()

        self.pcgamingwiki_button = QPushButton("PCGamingWiki")
        self.pcgamingwiki_button.setEnabled(False)
        self.pcgamingwiki_button.clicked.connect(self.open_pcgamingwiki)

        self.model = LibraryListModel(
            lambda: self.window.store.data["games"], self.tier, self
        )
        self.sidebar = LibrarySidebar(self.model)
        self.sidebar.game_picked.connect(self.pick_game)
        # Shown by wrap_central once it has a parent; never as its own window.
        self.sidebar.hide()
        self.sidebar_action: QAction | None = None
        self._update_filter_button()

    # Window integration.

    def add_view_actions(self, menu: QMenu) -> None:
        self.sidebar_action = menu.addAction("Show library sidebar")
        self.sidebar_action.setCheckable(True)
        self.sidebar_action.setChecked(self.sidebar_wanted())
        self.sidebar_action.toggled.connect(self.set_sidebar_visible)

    def wrap_central(self, central: QWidget) -> QSplitter:
        """Put the sidebar left of the window's main area."""
        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self.sidebar)
        splitter.addWidget(central)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setCollapsible(1, False)
        splitter.setSizes([280, 700])
        self.sidebar.setVisible(self.sidebar_wanted())
        return splitter

    def sidebar_wanted(self) -> bool:
        return bool(self.window.store.settings.get("show_library_sidebar"))

    def set_sidebar_visible(self, visible: bool) -> None:
        self.sidebar.setVisible(visible)
        self.window.store.settings["show_library_sidebar"] = visible
        self._save()
        if visible:
            self.sidebar.select_key(self.window.game_combo.currentData())

    def tier(self, game: GameEntry) -> str:
        return cached_protondb_tier(
            game, self.window.protondb_cache, self.window.protondb_app_ids
        )

    def ordered_games(self, keep: str | None) -> list[GameEntry]:
        """The game list's games: library order and filters, keeping ``keep``."""
        window = self.window
        settings = window.store.settings
        return library_order(
            window.games,
            window.store.data["games"],
            settings["library_sort"],
            settings["show_hidden_games"],
            library_filter=self.filter,
            running=self.running,
            keep=keep,
        )

    def outside_filter(self, game: GameEntry) -> bool:
        """Whether ``game`` is listed only because it is selected."""
        meta = self.window.store.data["games"].get(game.key, {})
        return self.filter.active and not matches_filter(
            game, meta, self.filter, self.running
        )

    def games_listed(self, games: list[GameEntry], selected: str | None) -> None:
        """The game list was rebuilt; mirror it in the sidebar."""
        outside = {game.key for game in games if self.outside_filter(game)}
        self.model.set_games(games, outside)
        self.sidebar.select_key(selected)

    def count_text(self, listed: list[GameEntry], hidden_count: int) -> str:
        total = len(self.window.games)
        outside = sum(1 for game in listed if game.key in self.model.outside)
        if self.filter.active:
            metadata = self.window.store.data["games"]
            matching = sum(
                1
                for game in listed
                if is_listed(
                    game,
                    metadata.get(game.key, {}),
                    self.window.store.settings["show_hidden_games"],
                    self.filter,
                    self.running,
                )
            )
            text = f"{matching} of {total} games"
        else:
            text = f"{total} games"
        if hidden_count:
            text += f" ({hidden_count} hidden)"
        if outside:
            text += " · selected game is outside the filter"
        return text

    def game_selected(self, game: GameEntry | None) -> None:
        """Follow the game list's selection."""
        self.sidebar.select_key(game.key if game else None)
        self.notes_button.setEnabled(game is not None)
        self.pcgamingwiki_button.setEnabled(game is not None)
        if game is None:
            self.info_label.hide()
            self.pcgamingwiki_button.setToolTip("")
            return
        self.pcgamingwiki_button.setToolTip(
            "Open the game's PCGamingWiki page: fixes, settings and known issues"
        )
        meta = self.window.store.data["games"].get(game.key, {})
        parts = []
        tags = game_tags(meta)
        if tags:
            parts.append("Tags: " + ", ".join(_escape(tag) for tag in tags))
        if has_notes(meta):
            parts.append('<a href="notes">✎ Has notes</a>')
            preview = str(meta.get("notes", ""))
            self.info_label.setToolTip(
                preview[:500] + ("…" if len(preview) > 500 else "")
            )
        else:
            self.info_label.setToolTip("")
        self.notes_button.setText(
            "Tags && notes… ✎" if has_notes(meta) else "Tags && notes…"
        )
        self.info_label.setText(" · ".join(parts))
        self.info_label.setVisible(bool(parts))

    def pick_game(self, key: str) -> None:
        """The sidebar picked a game; the window may refuse (unsaved edits)."""
        combo = self.window.game_combo
        index = combo.findData(key)
        if index >= 0 and index != combo.currentIndex():
            combo.setCurrentIndex(index)
        # Cancelling the unsaved-profile question keeps the old game.
        self.sidebar.select_key(combo.currentData())

    def sessions_changed(self, records: Iterable[Any]) -> None:
        running = {
            record.game_key
            for record in records
            if record.kind == SessionKind.PRIMARY.value
        }
        if running == self.running:
            return
        self.running = running
        self.model.set_running(running)
        if "running" in self.filter.statuses:
            self.window._populate_game_combo(self.window.game_combo.currentData())

    def needs_refresh_after_play(self) -> bool:
        return self.filter.active or self.sidebar_wanted()

    def rating_changed(self) -> None:
        self.sidebar.view.viewport().update()

    def library_reloaded(self) -> None:
        """Steam or the launchers were rescanned; artwork may have changed."""
        self.model.clear_thumbnails()

    def shutdown(self) -> None:
        self.model.shutdown()

    # Filters.

    def set_filter(self, library_filter: LibraryFilter) -> None:
        self.filter = library_filter
        self.window.store.settings["library_filter"] = library_filter.to_setting()
        self._save()
        self._update_filter_button()
        # The selected game stays selected even if it no longer matches.
        self.window._populate_game_combo(self.window.game_combo.currentData())

    def toggle(self, group: str, item: str) -> None:
        self.set_filter(self.filter.toggled(group, item))

    def clear_filter(self) -> None:
        self.set_filter(LibraryFilter())

    def _update_filter_button(self) -> None:
        count = self.filter.count
        self.filter_button.setText(f"Filter ({count})" if count else "Filter")

    def _build_filter_menu(self) -> None:
        menu = self.filter_menu
        menu.clear()
        present = {game.source for game in self.window.games}

        def add(group: str, item: str, label: str) -> None:
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(item in getattr(self.filter, group))
            action.setData(f"{group}:{item}")
            action.triggered.connect(
                lambda _checked=False, group=group, item=item: self.toggle(group, item)
            )

        menu.addSection("Source")
        for key, (label, sources) in SOURCE_FILTERS.items():
            if sources & present or key in self.filter.sources:
                add("sources", key, label)
        menu.addSection("Status")
        for key, label in STATUS_FILTERS.items():
            add("statuses", key, label)
        tags = all_tags(self.window.store.data["games"])
        known = {tag_key(tag) for tag in tags}
        # A selected tag no game has any more still shows, so it can be cleared.
        tags.extend(sorted(self.filter.tags - known))
        menu.addSection("Tags")
        if tags:
            for tag in tags:
                add("tags", tag_key(tag), tag)
        else:
            empty = menu.addAction("No tags yet; use Tags && notes…")
            empty.setEnabled(False)
        menu.addSeparator()
        clear = menu.addAction("Clear filters")
        clear.setEnabled(self.filter.active)
        clear.triggered.connect(self.clear_filter)

    # Tags, notes and PCGamingWiki.

    def edit_tags_and_notes(self) -> None:
        window = self.window
        game = window.current_game()
        if game is None:
            return
        meta = window.store.data["games"].get(game.key, {})
        dialog = TagsNotesDialog(
            game.name,
            game_tags(meta),
            str(meta.get("notes", "")) if isinstance(meta.get("notes"), str) else "",
            all_tags(window.store.data["games"]),
            window,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        self.set_tags_and_notes(game, dialog.tags(), dialog.notes())

    def set_tags_and_notes(self, game: GameEntry, tags: list[str], notes: str) -> None:
        window = self.window
        # Selecting a game creates its entry with the detected executable.
        data = window.store.data["games"].get(game.key)
        if data is None:
            return
        for key, value in (("tags", tags), ("notes", notes)):
            if value:
                data[key] = value
            else:
                data.pop(key, None)
        self._save()
        window._populate_game_combo(window.game_combo.currentData())
        window._update_library_widgets(window.current_game())

    def open_pcgamingwiki(self) -> None:
        window = self.window
        game = window.current_game()
        if game is None:
            return
        url = pcgamingwiki_url(game, window.current_protondb_app_id)
        if not QDesktopServices.openUrl(QUrl(url)):
            window.status.setText("Could not open the PCGamingWiki page")

    def _save(self) -> None:
        try:
            self.window.store.save()
        except OSError as error:
            self.window._log(f"Could not save the configuration: {error}")


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
