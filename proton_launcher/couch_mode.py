# SPDX-License-Identifier: GPL-3.0-only
"""Couch mode: a full-screen library driven by keyboard or gamepad.

Couch mode replaces the main window's central widget and goes full screen
instead of opening a second top-level window. Dialogs the launch path raises
are parented to the main window, so window managers keep them above it, and
the profile editor's widgets stay alive for ``MainWindow.launch``.
"""

from __future__ import annotations

import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QRectF,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .artwork import game_artwork
from .gamepad import GamepadMonitor, NavAction
from .library_view import (
    LibraryTab,
    cached_protondb_tier,
    library_order,
    library_tabs,
    playtime_badge,
    protondb_tier_label,
    step_tab,
)
from .models import GameEntry
from .profiles import DEFAULT_PROFILE_ID
from .sessions import SessionKind

if TYPE_CHECKING:
    from .ui import MainWindow

SPACING = 32
MIN_TILE_WIDTH = 360
MAX_COLUMNS = 6
# Steam's header capsule is 460x215.
TILE_ASPECT = 215 / 460
FOCUS_SCALE = 1.08
ARTWORK_WIDTH = 720
BACKGROUND = QColor("#0f1216")
TEXT = QColor("#e8ecf1")
MUTED = QColor("#9aa4b2")
ACCENT = QColor("#4c9aff")
RUNNING = QColor("#3ecf6e")
# A keyboard press and a gamepad press (or a pad and Steam's virtual copy of
# it) closer together than this are one press reported twice.
DUPLICATE_WINDOW = 0.06
MESSAGE_TIMEOUT_MS = 5000
SESSION_SYNC_MS = 500

KEY_ACTIONS = {
    Qt.Key_Up: NavAction.UP,
    Qt.Key_Down: NavAction.DOWN,
    Qt.Key_Left: NavAction.LEFT,
    Qt.Key_Right: NavAction.RIGHT,
    Qt.Key_Return: NavAction.ACCEPT,
    Qt.Key_Enter: NavAction.ACCEPT,
    Qt.Key_Space: NavAction.ACCEPT,
    Qt.Key_Escape: NavAction.BACK,
    Qt.Key_Backspace: NavAction.BACK,
    Qt.Key_Y: NavAction.PROFILE,
    Qt.Key_Tab: NavAction.PROFILE,
    Qt.Key_Menu: NavAction.MENU,
    Qt.Key_F10: NavAction.MENU,
    Qt.Key_PageUp: NavAction.PREVIOUS_TAB,
    Qt.Key_PageDown: NavAction.NEXT_TAB,
}
TAB_ACTIONS = {NavAction.PREVIOUS_TAB: -1, NavAction.NEXT_TAB: 1}
# ProtonDB tier colours, as on protondb.com.
TIER_COLOURS = {
    "native": QColor("#3ecf6e"),
    "platinum": QColor("#b4c7dc"),
    "gold": QColor("#cfb53b"),
    "silver": QColor("#a6a6a6"),
    "bronze": QColor("#cd7f32"),
    "borked": QColor("#ff4d4d"),
}


def grid_move(index: int, count: int, columns: int, action: NavAction) -> int:
    """The tile reached from ``index`` by one step in a grid of ``count``."""
    if count <= 0:
        return -1
    index = max(0, min(index, count - 1))
    columns = max(1, columns)
    if action == NavAction.LEFT:
        return max(0, index - 1)
    if action == NavAction.RIGHT:
        return min(count - 1, index + 1)
    if action == NavAction.UP:
        return index - columns if index >= columns else index
    if action == NavAction.DOWN:
        if index + columns < count:
            return index + columns
        # From above a short last row, land on its final tile.
        if index // columns < (count - 1) // columns:
            return count - 1
    return index


class _ArtworkSignals(QObject):
    loaded = Signal(str, object)


class _ArtworkLoad(QRunnable):
    """Find and decode a tile image off the GUI thread."""

    def __init__(self, game: GameEntry, signals: _ArtworkSignals):
        super().__init__()
        self.game = game
        self.signals = signals

    def run(self) -> None:
        image = None
        try:
            path = game_artwork(self.game, "header") or game_artwork(self.game, "hero")
            if path is not None:
                loaded = QImage(str(path))
                if not loaded.isNull():
                    image = loaded.scaledToWidth(ARTWORK_WIDTH, Qt.SmoothTransformation)
        except Exception:  # noqa: BLE001 - a broken image falls back to a name tile
            image = None
        try:
            self.signals.loaded.emit(self.game.key, image)
        except RuntimeError:
            pass  # couch mode closed while loading


def _name_colour(name: str) -> QColor:
    return QColor.fromHsv(zlib.crc32(name.encode()) % 360, 110, 120)


class TileGrid(QWidget):
    """Paints the library as tiles; the focused one is enlarged and outlined."""

    clicked = Signal(int)
    activated = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.NoFocus)
        self.games: list[GameEntry] = []
        self.focus_index = -1
        self.images: dict[str, QPixmap | None] = {}
        self.running: dict[str, str] = {}
        self.favourites: set[str] = set()
        # Game key -> (cached ProtonDB tier, playtime text); either may be "".
        self.badges: dict[str, tuple[str, str]] = {}

    def layout_for(self, width: int) -> tuple[int, float, float]:
        columns = (width - SPACING) // (MIN_TILE_WIDTH + SPACING)
        columns = max(1, min(MAX_COLUMNS, columns))
        tile_width = max(1.0, (width - (columns + 1) * SPACING) / columns)
        return columns, tile_width, tile_width * TILE_ASPECT

    @property
    def columns(self) -> int:
        return self.layout_for(self.width())[0]

    def tile_rect(self, index: int) -> QRectF:
        columns, width, height = self.layout_for(self.width())
        row, column = divmod(index, columns)
        return QRectF(
            SPACING + column * (width + SPACING),
            SPACING + row * (height + SPACING),
            width,
            height,
        )

    def index_at(self, point: QPoint) -> int:
        for index in range(len(self.games)):
            if self.tile_rect(index).contains(point):
                return index
        return -1

    def set_games(self, games: list[GameEntry], focus_index: int) -> None:
        self.games = games
        self.focus_index = focus_index if games else -1
        self._update_height()
        self.update()

    def _update_height(self) -> None:
        columns, _width, height = self.layout_for(self.width())
        rows = max(1, -(-len(self.games) // columns))
        wanted = int(rows * (height + SPACING) + SPACING)
        if self.minimumHeight() != wanted:
            self.setMinimumHeight(wanted)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._update_height()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        index = self.index_at(event.position().toPoint())
        if index >= 0:
            self.clicked.emit(index)

    @staticmethod
    def _paint_badge(
        painter: QPainter, rect: QRectF, text: str, colour: QColor, right: bool
    ) -> None:
        """A pill in a bottom corner of the tile."""
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 24
        height = metrics.height() + 10
        left = rect.right() - 12 - width if right else rect.left() + 12
        badge = QRectF(left, rect.bottom() - 12 - height, width, height)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 190))
        painter.drawRoundedRect(badge, height / 2, height / 2)
        painter.setPen(colour)
        painter.drawText(badge, Qt.AlignCenter, text)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt override
        index = self.index_at(event.position().toPoint())
        if index >= 0:
            self.activated.emit(index)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.Antialiasing
            | QPainter.SmoothPixmapTransform
            | QPainter.TextAntialiasing
        )
        if not self.games:
            painter.setPen(MUTED)
            font = QFont(self.font())
            font.setPointSizeF(font.pointSizeF() * 1.8)
            painter.setFont(font)
            painter.drawText(self.rect(), Qt.AlignCenter, "No games found")
            return
        visible = QRectF(self.visibleRegion().boundingRect()).adjusted(
            -SPACING, -SPACING, SPACING, SPACING
        )
        for index, game in enumerate(self.games):
            rect = self.tile_rect(index)
            if index != self.focus_index and rect.intersects(visible):
                self._paint_tile(painter, rect, game, focused=False)
        if 0 <= self.focus_index < len(self.games):
            rect = self.tile_rect(self.focus_index)
            grown = QRectF(rect)
            dx = rect.width() * (FOCUS_SCALE - 1) / 2
            dy = rect.height() * (FOCUS_SCALE - 1) / 2
            grown.adjust(-dx, -dy, dx, dy)
            self._paint_tile(painter, grown, self.games[self.focus_index], focused=True)

    def _paint_tile(
        self, painter: QPainter, rect: QRectF, game: GameEntry, *, focused: bool
    ) -> None:
        radius = 14.0
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(path)
        pixmap = self.images.get(game.key)
        if pixmap is not None and not pixmap.isNull():
            # Cover the tile, cropping whichever side is too long.
            source = QRectF(pixmap.rect())
            wanted = rect.width() / rect.height()
            if source.width() / source.height() > wanted:
                width = source.height() * wanted
                source.adjust((source.width() - width) / 2, 0, 0, 0)
                source.setWidth(width)
            else:
                height = source.width() / wanted
                source.adjust(0, (source.height() - height) / 2, 0, 0)
                source.setHeight(height)
            painter.drawPixmap(rect, pixmap, source)
        else:
            base = _name_colour(game.name)
            gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
            gradient.setColorAt(0, base.lighter(130))
            gradient.setColorAt(1, base.darker(160))
            painter.fillRect(rect, gradient)
            font = QFont(self.font())
            font.setBold(True)
            font.setPixelSize(max(12, int(rect.height() * 0.14)))
            painter.setFont(font)
            painter.setPen(TEXT)
            painter.drawText(
                rect.adjusted(18, 12, -18, -12),
                Qt.AlignCenter | Qt.TextWordWrap,
                game.name,
            )
        if not focused:
            painter.fillRect(rect, QColor(0, 0, 0, 80))
        badge_font = QFont(self.font())
        badge_font.setBold(True)
        badge_font.setPixelSize(max(11, int(rect.height() * 0.085)))
        painter.setFont(badge_font)
        phase = self.running.get(game.key)
        if phase is not None:
            text = "STARTING" if phase == "starting" else "● RUNNING"
            metrics = painter.fontMetrics()
            badge = QRectF(
                rect.left() + 12,
                rect.top() + 12,
                metrics.horizontalAdvance(text) + 24,
                metrics.height() + 10,
            )
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 190))
            painter.drawRoundedRect(badge, badge.height() / 2, badge.height() / 2)
            painter.setPen(RUNNING)
            painter.drawText(badge, Qt.AlignCenter, text)
        if game.key in self.favourites:
            painter.setPen(QColor("#ffd34d"))
            painter.drawText(
                rect.adjusted(0, 10, -14, 0), Qt.AlignRight | Qt.AlignTop, "★"
            )
        tier, playtime = self.badges.get(game.key, ("", ""))
        if tier:
            colour = TIER_COLOURS.get(tier.casefold(), MUTED)
            self._paint_badge(painter, rect, protondb_tier_label(tier), colour, False)
        if playtime:
            self._paint_badge(painter, rect, playtime, TEXT, True)
        painter.restore()
        if focused:
            painter.setPen(QPen(ACCENT, 5))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), radius + 3, radius + 3)


class CouchTabBar(QWidget):
    """Filter tabs across the top; LB/RB or PageUp/PageDown switch them."""

    clicked = Signal(int)

    HINT_WIDTH = 64
    PADDING = 22
    GAP = 10

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.NoFocus)
        self.labels: list[str] = []
        self.current = -1
        font = QFont(self.font())
        font.setPointSizeF(font.pointSizeF() * 1.3)
        font.setBold(True)
        self.setFont(font)
        self.setFixedHeight(self.fontMetrics().height() + 24)

    def set_tabs(self, labels: list[str], current: int) -> None:
        self.labels = labels
        self.current = current
        self.update()

    def tab_rects(self) -> list[QRectF]:
        """Tab rectangles, shifted so the current tab is always on screen."""
        metrics = self.fontMetrics()
        height = self.height() - 4
        rects = []
        x = 0.0
        for label in self.labels:
            width = metrics.horizontalAdvance(label) + 2 * self.PADDING
            rects.append(QRectF(x, 2, width, height))
            x += width + self.GAP
        room = self.width() - 2 * self.HINT_WIDTH
        shift = float(self.HINT_WIDTH)
        if rects and 0 <= self.current < len(rects) and x - self.GAP > room:
            target = rects[self.current]
            # Centre the current tab, without scrolling past either end.
            wanted = room / 2 - target.center().x()
            shift += max(min(0.0, wanted), room - (x - self.GAP))
        return [rect.translated(shift, 0) for rect in rects]

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        point = event.position()
        for index, rect in enumerate(self.tab_rects()):
            if rect.contains(point):
                self.clicked.emit(index)
                return

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        if not self.labels:
            return
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        inner = QRectF(
            self.HINT_WIDTH, 0, self.width() - 2 * self.HINT_WIDTH, self.height()
        )
        painter.save()
        painter.setClipRect(inner)
        for index, (label, rect) in enumerate(zip(self.labels, self.tab_rects())):
            if index == self.current:
                painter.setPen(Qt.NoPen)
                painter.setBrush(ACCENT)
                painter.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
                painter.setPen(QColor("white"))
            else:
                painter.setPen(MUTED)
            painter.drawText(rect, Qt.AlignCenter, label)
        painter.restore()
        painter.setPen(MUTED)
        painter.drawText(
            QRectF(0, 0, self.HINT_WIDTH, self.height()), Qt.AlignCenter, "LB"
        )
        painter.drawText(
            QRectF(self.width() - self.HINT_WIDTH, 0, self.HINT_WIDTH, self.height()),
            Qt.AlignCenter,
            "RB",
        )


class CouchMenu(QWidget):
    """A centred list overlay used for the profile picker and the Start menu."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setFocusPolicy(Qt.NoFocus)
        self.items: list[tuple[str, Callable[[], None]]] = []
        self.labels: list[QLabel] = []
        self.current = 0
        self.opened = False
        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignCenter)
        self.panel = QFrame()
        self.panel.setObjectName("couchMenuPanel")
        self.panel.setStyleSheet(
            "#couchMenuPanel { background: #1b212a; border-radius: 18px; }"
            f" QLabel {{ color: {TEXT.name()}; }}"
        )
        self.panel.setMinimumWidth(560)
        self.panel_layout = QVBoxLayout(self.panel)
        self.panel_layout.setContentsMargins(28, 24, 28, 28)
        self.panel_layout.setSpacing(8)
        self.title = QLabel()
        title_font = QFont(self.font())
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() * 1.8)
        self.title.setFont(title_font)
        self.panel_layout.addWidget(self.title)
        outer.addWidget(self.panel, 0, Qt.AlignCenter)
        self.hide()

    def open_menu(
        self, title: str, items: list[tuple[str, Callable[[], None]]], current: int = 0
    ) -> None:
        for label in self.labels:
            self.panel_layout.removeWidget(label)
            label.deleteLater()
        self.labels = []
        self.items = items
        self.title.setText(title)
        font = QFont(self.font())
        font.setPointSizeF(font.pointSizeF() * 1.5)
        for text, _callback in items:
            label = QLabel(text)
            label.setFont(font)
            self.panel_layout.addWidget(label)
            self.labels.append(label)
        self.current = max(0, min(current, len(items) - 1))
        self._restyle()
        self.opened = True
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()

    def close_menu(self) -> None:
        self.opened = False
        self.hide()

    def _restyle(self) -> None:
        for index, label in enumerate(self.labels):
            if index == self.current:
                label.setStyleSheet(
                    "background: #4c9aff; color: white; border-radius: 10px;"
                    " padding: 12px 24px;"
                )
            else:
                label.setStyleSheet("color: #e8ecf1; padding: 12px 24px;")

    def handle(self, action: NavAction) -> None:
        if not self.items:
            self.close_menu()
            return
        if action in (NavAction.UP, NavAction.LEFT):
            self.current = (self.current - 1) % len(self.items)
            self._restyle()
        elif action in (NavAction.DOWN, NavAction.RIGHT):
            self.current = (self.current + 1) % len(self.items)
            self._restyle()
        elif action == NavAction.ACCEPT:
            _text, callback = self.items[self.current]
            self.close_menu()
            callback()
        else:
            self.close_menu()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        point = event.position().toPoint()
        for index, label in enumerate(self.labels):
            if label.geometry().contains(self.panel.mapFrom(self, point)):
                self.current = index
                self.handle(NavAction.ACCEPT)
                return
        if not self.panel.geometry().contains(point):
            self.close_menu()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        QPainter(self).fillRect(self.rect(), QColor(0, 0, 0, 170))


class CouchView(QWidget):
    """The couch-mode page: tile grid, details strip and overlay menus."""

    exit_requested = Signal()
    game_finished = Signal(str)

    def __init__(self, window: MainWindow, parent: QWidget | None = None):
        super().__init__(parent)
        self.main_window = window
        self.games: list[GameEntry] = []
        self.picked_profiles: dict[str, str] = {}
        self.running: dict[str, str] = {}
        self.launched_key = ""
        self.library_keys: tuple[str, ...] = ()
        # Filter tabs (library_view.library_tabs); kept by ID across reloads.
        self.tabs: list[LibraryTab] = []
        self.tab_id = "all"
        self.requested_artwork: set[str] = set()
        self.accept_input: Callable[[NavAction, str], bool] = lambda *_args: True
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAutoFillBackground(True)
        palette = self.palette()
        for role, colour in (
            (QPalette.Window, BACKGROUND),
            (QPalette.Base, BACKGROUND),
            (QPalette.WindowText, TEXT),
            (QPalette.Text, TEXT),
        ):
            palette.setColor(role, colour)
        self.setPalette(palette)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(48, 32, 48, 24)
        layout.setSpacing(12)
        header = QHBoxLayout()
        self.title_label = QLabel("Proton Launcher")
        self.title_label.setFont(self._font(2.0, bold=True))
        header.addWidget(self.title_label)
        header.addStretch()
        self.message_label = QLabel()
        self.message_label.setFont(self._font(1.3))
        self.message_label.setStyleSheet(f"color: {ACCENT.name()};")
        header.addWidget(self.message_label)
        layout.addLayout(header)
        self.tab_bar = CouchTabBar()
        self.tab_bar.clicked.connect(self._tab_clicked)
        layout.addWidget(self.tab_bar)

        self.grid = TileGrid()
        self.grid.clicked.connect(self._tile_clicked)
        self.grid.activated.connect(self._tile_activated)
        self.scroll = QScrollArea()
        self.scroll.setFocusPolicy(Qt.NoFocus)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.grid)
        layout.addWidget(self.scroll, 1)

        details = QFrame()
        details.setObjectName("couchDetails")
        details.setStyleSheet(
            "#couchDetails { background: #171c23; border-radius: 16px; }"
            f" QLabel {{ color: {TEXT.name()}; }}"
        )
        details_layout = QHBoxLayout(details)
        details_layout.setContentsMargins(28, 18, 28, 18)
        text_column = QVBoxLayout()
        self.name_label = QLabel()
        self.name_label.setFont(self._font(2.0, bold=True))
        self.playtime_label = QLabel()
        self.playtime_label.setFont(self._font(1.3))
        self.playtime_label.setStyleSheet(f"color: {MUTED.name()};")
        text_column.addWidget(self.name_label)
        text_column.addWidget(self.playtime_label)
        details_layout.addLayout(text_column, 1)
        state_column = QVBoxLayout()
        self.state_label = QLabel()
        self.state_label.setFont(self._font(1.5, bold=True))
        self.state_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.profile_label = QLabel()
        self.profile_label.setFont(self._font(1.3))
        self.profile_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        state_column.addWidget(self.state_label)
        state_column.addWidget(self.profile_label)
        details_layout.addLayout(state_column)
        layout.addWidget(details)

        self.hint_label = QLabel(
            "A / Enter  Launch     Y / Tab  Profile     LB / RB  Filter"
            "     Start  Menu     B / Esc  Back"
        )
        self.hint_label.setFont(self._font(1.1))
        self.hint_label.setStyleSheet(f"color: {MUTED.name()};")
        self.hint_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.hint_label)

        self.menu = CouchMenu(self)
        self.message_timer = QTimer(self)
        self.message_timer.setSingleShot(True)
        self.message_timer.setInterval(MESSAGE_TIMEOUT_MS)
        self.message_timer.timeout.connect(self.message_label.clear)
        self.session_timer = QTimer(self)
        self.session_timer.setInterval(SESSION_SYNC_MS)
        self.session_timer.timeout.connect(self.sync)
        self.artwork_pool = QThreadPool(self)
        self.artwork_pool.setMaxThreadCount(2)
        self.artwork_signals = _ArtworkSignals(self)
        self.artwork_signals.loaded.connect(self._artwork_loaded)

    def _font(self, scale: float, *, bold: bool = False) -> QFont:
        font = QFont(self.font())
        font.setPointSizeF(font.pointSizeF() * scale)
        font.setBold(bold)
        return font

    # Library state.

    def start(self) -> None:
        self.reload()
        self.session_timer.start()

    def shutdown(self) -> None:
        self.session_timer.stop()
        self.message_timer.stop()
        self.artwork_pool.clear()
        self.artwork_pool.waitForDone(2000)

    def focused_game(self) -> GameEntry | None:
        index = self.grid.focus_index
        return self.games[index] if 0 <= index < len(self.games) else None

    def reload(self, focus_key: str | None = None) -> None:
        window = self.main_window
        if focus_key is None:
            focused = self.focused_game()
            focus_key = focused.key if focused else window.game_combo.currentData()
        metadata = window.store.data["games"]
        settings = window.store.settings
        self.tabs = library_tabs(window.games, metadata, settings["show_hidden_games"])
        tab = self.current_tab()
        self.tab_id = tab.id
        self.running = self._running_games()
        # The same order and filters as the main window's game list.
        self.games = library_order(
            window.games,
            metadata,
            tab.sort or settings["library_sort"],
            settings["show_hidden_games"],
            library_filter=tab.library_filter,
            running=set(self.running),
        )
        self.library_keys = tuple(game.key for game in window.games)
        keys = [game.key for game in self.games]
        index = keys.index(focus_key) if focus_key in keys else 0
        self.grid.favourites = {
            key for key in keys if metadata.get(key, {}).get("favorite")
        }
        self.grid.badges = {
            game.key: (
                cached_protondb_tier(
                    game, window.protondb_cache, window.protondb_app_ids
                ),
                playtime_badge(metadata.get(game.key, {})),
            )
            for game in self.games
        }
        self.grid.running = self.running
        self.grid.set_games(self.games, index)
        self.tab_bar.set_tabs([item.label for item in self.tabs], self.tabs.index(tab))
        self.title_label.setText(f"Proton Launcher · {len(self.games)} games")
        for game in self.games:
            if game.key not in self.requested_artwork:
                self.requested_artwork.add(game.key)
                self.artwork_pool.start(_ArtworkLoad(game, self.artwork_signals))
        self._focus_changed()

    def current_tab(self) -> LibraryTab:
        return next(
            (tab for tab in self.tabs if tab.id == self.tab_id),
            self.tabs[0] if self.tabs else LibraryTab("all", "All"),
        )

    def switch_tab(self, step: int) -> None:
        if not self.tabs:
            return
        index = step_tab(self.tabs.index(self.current_tab()), len(self.tabs), step)
        self.select_tab(index)

    def select_tab(self, index: int) -> None:
        if not 0 <= index < len(self.tabs) or self.tabs[index].id == self.tab_id:
            return
        self.tab_id = self.tabs[index].id
        # The focused game stays focused when the new tab lists it.
        self.reload()

    def _tab_clicked(self, index: int) -> None:
        self.select_tab(index)

    def _artwork_loaded(self, key: str, image: QImage | None) -> None:
        self.grid.images[key] = QPixmap.fromImage(image) if image is not None else None
        self.grid.update()

    def _running_games(self) -> dict[str, str]:
        return {
            record.game_key: record.phase
            for record in self.main_window.active_sessions
            if record.kind == SessionKind.PRIMARY.value
        }

    def sync(self) -> None:
        """Follow session and library changes made by the main window."""
        if tuple(game.key for game in self.main_window.games) != self.library_keys:
            self.reload()
            return
        running = self._running_games()
        if running == self.running:
            return
        ended = set(self.running) - set(running)
        self.running = running
        self.grid.running = running
        if self.launched_key and self.launched_key in ended:
            key, self.launched_key = self.launched_key, ""
            # Playtime and the recent/most-played order changed.
            self.reload(focus_key=key)
            self.game_finished.emit(key)
            return
        self.grid.update()
        self._update_details()

    def selected_profile(self, game: GameEntry) -> tuple[str, str]:
        """The (id, name) of the profile a launch of ``game`` would use."""
        profiles = self.profiles(game)
        data = self.main_window.store.data["games"].get(game.key, {})
        wanted = self.picked_profiles.get(game.key) or str(
            data.get("last_profile_id") or DEFAULT_PROFILE_ID
        )
        return next((item for item in profiles if item[0] == wanted), profiles[0])

    def profiles(self, game: GameEntry) -> list[tuple[str, str]]:
        # Read the stored data directly: ConfigStore.profiles() would create
        # a Default profile without the game's detected executable.
        data = self.main_window.store.data["games"].get(game.key)
        if not data or not data.get("profiles"):
            return [(DEFAULT_PROFILE_ID, "Default")]
        items = [
            (str(profile_id), str(profile.get("name") or profile_id))
            for profile_id, profile in data["profiles"].items()
        ]
        items.sort(key=lambda item: (item[0] != DEFAULT_PROFILE_ID, item[1].casefold()))
        return items

    # Display.

    def show_message(self, text: str) -> None:
        self.message_label.setText(text)
        self.message_timer.start()

    def _focus_changed(self) -> None:
        self._update_details()
        self.grid.update()
        QTimer.singleShot(0, self._ensure_focus_visible)

    def _ensure_focus_visible(self) -> None:
        if self.grid.focus_index < 0:
            return
        rect = self.grid.tile_rect(self.grid.focus_index).toRect()
        self.scroll.ensureVisible(
            rect.center().x(), rect.center().y(), 0, rect.height() // 2 + SPACING
        )

    def _update_details(self) -> None:
        from .ui import format_duration, format_last_played

        game = self.focused_game()
        if game is None:
            for label in (
                self.name_label,
                self.playtime_label,
                self.state_label,
                self.profile_label,
            ):
                label.clear()
            return
        meta = self.main_window.store.data["games"].get(game.key, {})
        favourite = "  ★" if meta.get("favorite") else ""
        self.name_label.setText(game.name + favourite)
        last_played = float(meta.get("last_played", 0))
        if last_played:
            self.playtime_label.setText(
                f"Played {format_duration(float(meta.get('playtime_seconds', 0)))}"
                f" · last played {format_last_played(last_played)}"
            )
        else:
            self.playtime_label.setText("Not played through Proton Launcher yet")
        _profile_id, profile_name = self.selected_profile(game)
        self.profile_label.setText(f"Profile: {profile_name}")
        phase = self.running.get(game.key)
        if phase is None:
            self.state_label.setText("Ready")
            self.state_label.setStyleSheet(f"color: {MUTED.name()};")
        else:
            self.state_label.setText(
                "● Starting…" if phase == "starting" else "● Running"
            )
            self.state_label.setStyleSheet(f"color: {RUNNING.name()};")

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if self.menu.opened:
            self.menu.setGeometry(self.rect())
        QTimer.singleShot(0, self._ensure_focus_visible)

    # Input.

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        action = KEY_ACTIONS.get(event.key())
        if action is None or event.modifiers() & (Qt.ControlModifier | Qt.AltModifier):
            super().keyPressEvent(event)
            return
        if event.isAutoRepeat() and action not in (
            NavAction.UP,
            NavAction.DOWN,
            NavAction.LEFT,
            NavAction.RIGHT,
        ):
            return
        if self.accept_input(action, "keyboard"):
            self.handle_action(action)

    def focusNextPrevChild(self, _next: bool) -> bool:  # noqa: N802 - Qt override
        # Tab opens the profile picker instead of moving keyboard focus.
        return False

    def handle_action(self, action: NavAction, *, from_gamepad: bool = False) -> None:
        if action in TAB_ACTIONS:
            # Shoulder buttons do nothing while a menu is open.
            if not self.menu.opened:
                self.switch_tab(TAB_ACTIONS[action])
            return
        if self.menu.opened:
            self.menu.handle(action)
            return
        if action in (NavAction.UP, NavAction.DOWN, NavAction.LEFT, NavAction.RIGHT):
            index = grid_move(
                self.grid.focus_index, len(self.games), self.grid.columns, action
            )
            if index != self.grid.focus_index:
                self.grid.focus_index = index
                self._focus_changed()
        elif action == NavAction.ACCEPT:
            self.launch_focused()
        elif action == NavAction.PROFILE:
            self.open_profile_picker()
        elif action == NavAction.MENU:
            self.open_menu()
        elif action == NavAction.BACK:
            # A stray B press must not strand a controller-only user outside
            # couch mode, so the pad's Back opens the menu with Exit in it.
            if from_gamepad:
                self.open_menu()
            else:
                self.exit_requested.emit()

    def _tile_clicked(self, index: int) -> None:
        self.grid.focus_index = index
        self._focus_changed()

    def _tile_activated(self, index: int) -> None:
        self._tile_clicked(index)
        self.launch_focused()

    # Commands.

    def launch_focused(self) -> None:
        game = self.focused_game()
        if game is None:
            return
        if game.key in self._running_games():
            self.show_message(f"{game.name} is already running; Start opens Stop")
            return
        profile_id, profile_name = self.selected_profile(game)
        try:
            self.main_window.select_game_and_profile(game.key, profile_id)
        except ValueError as error:
            self.show_message(str(error))
            return
        if self.main_window.launch():
            self.launched_key = game.key
            self.show_message(f"Launched {game.name} ({profile_name})")
        self.sync()
        self._update_details()

    def open_profile_picker(self) -> None:
        game = self.focused_game()
        if game is None:
            return
        profiles = self.profiles(game)
        selected, _name = self.selected_profile(game)
        items = [
            (
                ("✓  " if profile_id == selected else "     ") + name,
                lambda profile_id=profile_id: self._pick_profile(game, profile_id),
            )
            for profile_id, name in profiles
        ]
        current = next(
            (index for index, item in enumerate(profiles) if item[0] == selected), 0
        )
        self.menu.open_menu(f"Profile for {game.name}", items, current)

    def _pick_profile(self, game: GameEntry, profile_id: str) -> None:
        # Kept until launch, which stores it as the game's last profile.
        self.picked_profiles[game.key] = profile_id
        self._update_details()

    def open_menu(self) -> None:
        names = {game.key: game.name for game in self.main_window.games}
        items: list[tuple[str, Callable[[], None]]] = [("Resume", lambda: None)]
        for key in self._running_games():
            name = names.get(key, "game")
            items.append((f"Stop {name}", lambda key=key: self._stop_game(key)))
        items.append(("Exit couch mode", self.exit_requested.emit))
        items.append(("Quit Proton Launcher", self._quit))
        self.menu.open_menu("Menu", items)

    def _stop_game(self, key: str) -> None:
        self.main_window.stop_game_sessions(key)
        self.show_message("Stopping…")
        self.sync()

    def _quit(self) -> None:
        # The same path as File → Quit, including its running-sessions prompt.
        QTimer.singleShot(0, self.main_window._quit_from_menu)


def _send_key(target: QWidget, key: Qt.Key, modifiers=Qt.NoModifier) -> None:
    for event_type in (QEvent.KeyPress, QEvent.KeyRelease):
        QApplication.sendEvent(target, QKeyEvent(event_type, key, modifiers))


def drive_dialog(dialog: QWidget, action: NavAction) -> bool:
    """Operate a modal dialog with gamepad actions through synthetic keys."""
    focus = QApplication.focusWidget()
    target = focus if focus is not None and dialog.isAncestorOf(focus) else dialog
    on_button = isinstance(target, QAbstractButton)
    if action == NavAction.BACK:
        _send_key(target, Qt.Key_Escape)
    elif action == NavAction.ACCEPT:
        _send_key(target, Qt.Key_Return)
    elif action == NavAction.RIGHT or (on_button and action == NavAction.DOWN):
        _send_key(target, Qt.Key_Tab)
    elif action == NavAction.LEFT or (on_button and action == NavAction.UP):
        _send_key(target, Qt.Key_Backtab, Qt.ShiftModifier)
    elif action == NavAction.UP:
        _send_key(target, Qt.Key_Up)
    elif action == NavAction.DOWN:
        _send_key(target, Qt.Key_Down)
    else:
        return False
    return True


@dataclass(slots=True)
class _SavedWindow:
    central: QWidget | None
    maximized: bool
    fullscreen: bool
    menu_bar_visible: bool
    toolbars: list[tuple[QToolBar, bool]] = field(default_factory=list)


class CouchModeController(QObject):
    """Switch the main window in and out of couch mode and route input."""

    def __init__(self, window: MainWindow, monitor: GamepadMonitor | None = None):
        super().__init__(window)
        self.window = window
        self.view: CouchView | None = None
        self.saved: _SavedWindow | None = None
        self.monitor = monitor if monitor is not None else GamepadMonitor(self)
        self.monitor.action.connect(self.gamepad_action)
        # Presses while another application (such as the game) has focus
        # belong to that application.
        self.input_allowed: Callable[[], bool] = (
            lambda: QApplication.activeWindow() is not None
        )
        self.clock: Callable[[], float] = time.monotonic
        self._last_input: tuple[str, str, float] = ("", "", 0.0)

    @property
    def active(self) -> bool:
        return self.view is not None

    def enter(self) -> None:
        window = self.window
        if self.view is not None:
            self.view.reload()
        else:
            self.saved = _SavedWindow(
                central=window.takeCentralWidget(),
                maximized=window.isMaximized(),
                fullscreen=window.isFullScreen(),
                menu_bar_visible=not window.menuBar().isHidden(),
                toolbars=[
                    (toolbar, not toolbar.isHidden())
                    for toolbar in window.findChildren(QToolBar)
                ],
            )
            window.menuBar().hide()
            for toolbar, _visible in self.saved.toolbars:
                toolbar.hide()
            self.view = CouchView(window)
            self.view.accept_input = self._accept_input
            self.view.exit_requested.connect(self.exit)
            self.view.game_finished.connect(self._game_finished)
            window.setCentralWidget(self.view)
            self.view.start()
            self.monitor.start()
        window.showFullScreen()
        window.raise_()
        window.activateWindow()
        self.view.setFocus()

    def exit(self) -> None:
        if self.view is None or self.saved is None:
            return
        window = self.window
        saved, self.saved = self.saved, None
        view, self.view = self.view, None
        self.monitor.stop()
        view.shutdown()
        window.takeCentralWidget()
        view.deleteLater()
        if saved.central is not None:
            window.setCentralWidget(saved.central)
        window.menuBar().setVisible(saved.menu_bar_visible)
        for toolbar, visible in saved.toolbars:
            toolbar.setVisible(visible)
        if saved.fullscreen:
            window.showFullScreen()
        elif saved.maximized:
            window.showMaximized()
        else:
            window.showNormal()
        window.raise_()
        window.activateWindow()

    def _game_finished(self, _key: str) -> None:
        window = self.window
        if self.view is None:
            return
        if not window.isVisible():
            window.showFullScreen()
        window.raise_()
        window.activateWindow()
        self.view.setFocus()

    def _accept_input(self, action: NavAction, source: str) -> bool:
        now = self.clock()
        last_action, last_source, last_time = self._last_input
        self._last_input = (action.value, source, now)
        return not (
            action.value == last_action
            and source != last_source
            and now - last_time < DUPLICATE_WINDOW
        )

    def gamepad_action(self, name: str, source: str) -> None:
        if self.view is None:
            return
        try:
            action = NavAction(name)
        except ValueError:
            return
        if not self.input_allowed() or not self._accept_input(action, source):
            return
        modal = QApplication.activeModalWidget()
        if modal is not None:
            drive_dialog(modal, action)
            return
        popup = QApplication.activePopupWidget()
        if popup is not None:
            drive_dialog(popup, action)
            return
        self.view.handle_action(action, from_gamepad=True)
