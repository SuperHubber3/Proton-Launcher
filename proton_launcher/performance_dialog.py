# SPDX-License-Identifier: GPL-3.0-only
"""Qt side of performance recording: the option, the history and the worker."""

from __future__ import annotations

import html
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QPointF, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .models import LaunchProfile
from .performance import (
    add_history_entry,
    chart_points,
    cleanup_raw_logs,
    create_session_directory,
    format_fps,
    format_last_session,
    format_length,
    performance_history,
    performance_root,
    read_mangohud_log,
    records_performance,
    resolve_log,
    summarize_session,
    write_session_metadata,
)

RECORD_PERFORMANCE_TOOLTIP = (
    "MangoHud writes a frame-time log for each session, and Proton Launcher "
    "shows a summary when the game exits.\nLogging starts one second after the "
    "game opens its window. Close the game normally: a game stopped from "
    "Proton Launcher may not write its log."
)


def record_performance_checkbox(profile: LaunchProfile) -> QCheckBox:
    """The "Record performance" option, usable only with MangoHud on."""
    checkbox = QCheckBox("Record performance (MangoHud frame-time log)")
    checkbox.setChecked(profile.record_performance)
    tooltip = RECORD_PERFORMANCE_TOOLTIP
    if profile.enable_gamescope:
        tooltip += "\nWith Gamescope, mangoapp records the frames Gamescope shows."
    if not profile.enable_mangohud:
        # Keep a ticked box enabled so it can be turned off.
        checkbox.setEnabled(profile.record_performance)
        tooltip = "Turn on MangoHud in Launch options to record performance"
    checkbox.setToolTip(tooltip)
    return checkbox


def last_session_markup(game_data: dict[str, Any]) -> str:
    """Rich text for the main window's "Last session" line; empty if none."""
    history = performance_history(game_data)
    if not history:
        return ""
    return (
        html.escape(format_last_session(history[0]))
        + ' · <a href="history">History…</a>'
    )


# Background work.


class _SummarySignals(QObject):
    finished = Signal(str, str, object, str)  # session ID, game key, entry, error


class _SummaryJob(QRunnable):
    def __init__(
        self, session_id: str, game_key: str, root: Path, signals: _SummarySignals
    ):
        super().__init__()
        self.session_id = session_id
        self.game_key = game_key
        self.root = root
        self.signals = signals

    def run(self) -> None:
        entry: dict | None = None
        error = ""
        try:
            entry = summarize_session(self.session_id, self.root)
            cleanup_raw_logs(self.root)
        except Exception as exc:  # noqa: BLE001 - reported in the console
            error = str(exc) or type(exc).__name__
        try:
            self.signals.finished.emit(self.session_id, self.game_key, entry, error)
        except RuntimeError:
            pass  # the window was destroyed meanwhile


class PerformanceTracker(QObject):
    """Prepares log folders at launch and summarizes them after the session."""

    history_changed = Signal(str)  # game key
    message = Signal(str, str)  # text, game key

    def __init__(self, store, parent: QObject | None = None, root: Path | None = None):
        super().__init__(parent)
        self.store = store
        self.root = root or performance_root()
        self.pool = QThreadPool(self)
        # One job at a time, so a cleanup never races a summary.
        self.pool.setMaxThreadCount(1)
        self.signals = _SummarySignals(self)
        self.signals.finished.connect(self._summarized)

    def prepare(self, profile: LaunchProfile) -> Path | None:
        """Create the log folder for a launch that records performance."""
        if not records_performance(profile):
            return None
        return create_session_directory(self.root)

    def started(
        self,
        directory: Path | None,
        session_id: str,
        game_key: str,
        profile_name: str,
        started_at: float,
    ) -> None:
        if directory is None:
            return
        try:
            write_session_metadata(
                directory,
                session_id=session_id,
                game_key=game_key,
                profile_name=profile_name,
                started_at=started_at or time.time(),
            )
        except OSError as error:
            self.message.emit(
                f"Could not prepare the performance log: {error}", game_key
            )

    def session_finished(self, session_id: str, game_key: str) -> None:
        self.pool.start(_SummaryJob(session_id, game_key, self.root, self.signals))

    def _summarized(
        self, session_id: str, game_key: str, entry: dict | None, error: str
    ) -> None:
        if error:
            self.message.emit(f"Could not summarize performance: {error}", game_key)
            return
        if entry is None:
            return
        add_history_entry(self.store.game_data(game_key), entry)
        try:
            self.store.save()
        except (OSError, ValueError) as save_error:
            self.message.emit(
                f"Could not save the performance summary: {save_error}", game_key
            )
            return
        if entry["frames"]:
            self.message.emit(
                f"Performance: {format_fps(entry['avg_fps'])} FPS average, "
                f"1% low {format_fps(entry['low_1_fps'])}, "
                f"0.1% low {format_fps(entry['low_01_fps'])}, "
                f"{entry['spikes']} frame-time spikes",
                game_key,
            )
        else:
            self.message.emit(
                "Performance: MangoHud wrote no frame-time log for this session",
                game_key,
            )
        self.history_changed.emit(game_key)


class _ChartSignals(QObject):
    loaded = Signal(int, object)  # request number, points


class _ChartJob(QRunnable):
    def __init__(self, request: int, path: Path, signals: _ChartSignals):
        super().__init__()
        self.request = request
        self.path = path
        self.signals = signals

    def run(self) -> None:
        try:
            points = chart_points(read_mangohud_log(self.path))
        except OSError:
            points = []
        try:
            self.signals.loaded.emit(self.request, points)
        except RuntimeError:
            pass


# Widgets.


class FrameTimeChart(QWidget):
    """Frame time over the session, drawn with QPainter."""

    MARGIN_LEFT = 52
    MARGIN_BOTTOM = 22
    MARGIN = 8

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.points: list[tuple[float, float]] = []
        # Labelled runs drawn on top of each other (see set_series).
        self.series: list[tuple[str, list[tuple[float, float]]]] = []
        self.placeholder = "Select a session to see its frame times"
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_points(self, points: list[tuple[float, float]], placeholder: str = ""):
        self.points = points
        self.series = []
        self.placeholder = placeholder
        self.update()

    def set_series(
        self,
        series: list[tuple[str, list[tuple[float, float]]]],
        placeholder: str = "",
    ) -> None:
        """Overlay several runs: the first solid, the next dashed, with a legend."""
        self.series = [item for item in series if len(item[1]) >= 2]
        self.points = self.series[0][1] if self.series else []
        self.placeholder = placeholder
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        palette = self.palette()
        painter.fillRect(self.rect(), palette.base())
        text_pen = QPen(palette.text().color())
        lines = self.series or [("", self.points)]
        if len(lines[0][1]) < 2:
            painter.setPen(text_pen)
            painter.drawText(self.rect(), Qt.AlignCenter, self.placeholder)
            return
        left = self.MARGIN_LEFT
        top = self.MARGIN
        width = max(1, self.width() - left - self.MARGIN)
        height = max(1, self.height() - top - self.MARGIN_BOTTOM)
        end_time = max(max(points[-1][0] for _, points in lines), 1e-6)
        peak = max(value for _, points in lines for _, value in points)
        y_max = max(peak * 1.1, 1.0)

        grid = QPen(palette.mid().color())
        grid.setStyle(Qt.DashLine)
        for fraction in (0.0, 0.5, 1.0):
            y = top + height * (1 - fraction)
            painter.setPen(grid)
            painter.drawLine(QPointF(left, y), QPointF(left + width, y))
            painter.setPen(text_pen)
            painter.drawText(
                0,
                int(y) - 8,
                left - 6,
                16,
                Qt.AlignRight | Qt.AlignVCenter,
                f"{y_max * fraction:.0f} ms",
            )
        painter.drawText(
            left,
            top + height + 2,
            width,
            self.MARGIN_BOTTOM - 2,
            Qt.AlignRight | Qt.AlignVCenter,
            format_length(end_time),
        )
        pens = []
        for index, (_label, points) in enumerate(lines):
            polygon = QPolygonF(
                [
                    QPointF(
                        left + width * (seconds / end_time),
                        top + height * (1 - value / y_max),
                    )
                    for seconds, value in points
                ]
            )
            # Later runs are dashed, so the lines differ without colour too.
            line = QPen(
                palette.highlight().color() if index == 0 else QColor("#d97706")
            )
            line.setWidthF(1.2)
            if index:
                line.setStyle(Qt.DashLine)
            pens.append(line)
            painter.setPen(line)
            painter.drawPolyline(polygon)
        labels = [(label, pen) for (label, _), pen in zip(lines, pens) if label]
        if labels:
            # A legend on the plot background, below the top grid line.
            metrics = painter.fontMetrics()
            text_width = max(metrics.horizontalAdvance(text) for text, _ in labels)
            painter.fillRect(
                int(left + 4),
                int(top + 4),
                text_width + 44,
                16 * len(labels) + 6,
                palette.base(),
            )
            for index, (text, pen) in enumerate(labels):
                y = top + 15 + 16 * index
                painter.setPen(pen)
                painter.drawLine(QPointF(left + 10, y), QPointF(left + 34, y))
                painter.setPen(text_pen)
                painter.drawText(
                    int(left + 40), int(y) - 8, width, 16, Qt.AlignVCenter, text
                )


class PerformanceHistoryDialog(QDialog):
    COLUMNS = (
        ("Date", "When the session started"),
        ("Profile", "Profile used for the launch"),
        ("Duration", "Time covered by the frame-time log"),
        ("Average FPS", "Frames divided by the time they took"),
        ("1% low", "FPS of the 99th percentile frame time"),
        ("0.1% low", "FPS of the 99.9th percentile frame time"),
        ("Max frame", "Slowest frame, in milliseconds"),
        ("Spikes", "Frames slower than twice the median frame time"),
    )

    def __init__(
        self,
        game_name: str,
        entries: list[dict[str, Any]],
        parent: QWidget | None = None,
        root: Path | None = None,
        *,
        game_key: str = "",
        launch_history: Any = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Performance history: {game_name}")
        self.resize(820, 560)
        self.entries = entries
        self.root = root or performance_root()
        # A LaunchHistoryTracker: Compare also shows the runs' settings.
        self.game_key = game_key
        self.launch_history = launch_history
        self.comparison: QDialog | None = None
        self.chart_request = 0
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.chart_signals = _ChartSignals(self)
        self.chart_signals.loaded.connect(self._chart_loaded)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Sessions recorded with MangoHud, newest first. Raw logs, and with "
            "them the chart, are kept for two weeks."
            if entries
            else "No recorded sessions yet. Turn on Record performance under "
            "Launch options > Configure (MangoHud must be enabled)."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.table = QTableWidget(len(entries), len(self.COLUMNS))
        for column, (label, tooltip) in enumerate(self.COLUMNS):
            header = QTableWidgetItem(label)
            header.setToolTip(tooltip)
            self.table.setHorizontalHeaderItem(column, header)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # Two selected sessions can be compared.
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        header_view = self.table.horizontalHeader()
        header_view.setSectionResizeMode(QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(1, QHeaderView.Stretch)
        for row, entry in enumerate(entries):
            for column, text in enumerate(self._row_text(entry)):
                item = QTableWidgetItem(text)
                if column >= 2:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(row, column, item)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        layout.addWidget(self.table, 1)

        self.details = QLabel()
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.details)
        self.chart = FrameTimeChart()
        layout.addWidget(self.chart, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        self.compare_button = buttons.addButton(
            "Compare selected…", QDialogButtonBox.ActionRole
        )
        self.compare_button.setToolTip(
            "Select two sessions with a frame-time log (Ctrl+click) to compare them"
        )
        self.compare_button.setEnabled(False)
        self.compare_button.clicked.connect(self.compare_selected)
        layout.addWidget(buttons)
        if entries:
            self.table.selectRow(0)

    def selected_entries(self) -> list[dict[str, Any]]:
        indexes = self.table.selectionModel().selectedRows()
        return [self.entries[row] for row in sorted(index.row() for index in indexes)]

    def compare_selected(self) -> None:
        selected = self.selected_entries()
        if len(selected) != 2 or not all(entry["frames"] for entry in selected):
            return
        # Imported here: launch_history_dialog imports this module.
        from .launch_history_dialog import open_performance_comparison

        # Newest first in the table, so the older run is on the left.
        self.comparison = open_performance_comparison(
            selected[1],
            selected[0],
            self,
            root=self.root,
            game_key=self.game_key,
            tracker=self.launch_history,
        )

    @staticmethod
    def _row_text(entry: dict[str, Any]) -> list[str]:
        date = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry["started_at"]))
        if not entry["frames"]:
            return [date, entry["profile"], "No log", "", "", "", "", ""]
        return [
            date,
            entry["profile"],
            format_length(entry["duration"]),
            format_fps(entry["avg_fps"]),
            format_fps(entry["low_1_fps"]),
            format_fps(entry["low_01_fps"]),
            f"{entry['max_frame_time']:.1f} ms",
            str(entry["spikes"]),
        ]

    def selected_entry(self) -> dict[str, Any] | None:
        rows = [index.row() for index in self.table.selectionModel().selectedRows()]
        if not rows:
            return None
        # With two rows selected, the chart follows the one clicked last.
        current = self.table.currentRow()
        return self.entries[current if current in rows else rows[0]]

    def _selection_changed(self) -> None:
        selected = self.selected_entries()
        self.compare_button.setEnabled(
            len(selected) == 2 and all(entry["frames"] for entry in selected)
        )
        self.chart_request += 1
        entry = self.selected_entry()
        if entry is None:
            self.details.setText("")
            self.chart.set_points([], "Select a session to see its frame times")
            return
        hardware = (
            " · ".join(part for part in (entry["cpu"], entry["gpu"]) if part)
            or "Hardware not recorded"
        )
        frames = f"{entry['frames']:,} frames" if entry["frames"] else "No frames"
        self.details.setText(f"{hardware} · {frames}")
        if not entry["frames"]:
            self.chart.set_points(
                [],
                "MangoHud wrote no log. Close the game normally instead of "
                "stopping it from Proton Launcher.",
            )
            return
        path = resolve_log(entry, self.root)
        if path is None:
            self.chart.set_points([], "The raw log was deleted; no chart available")
            return
        self.chart.set_points([], "Loading frame times…")
        self.pool.start(_ChartJob(self.chart_request, path, self.chart_signals))

    def _chart_loaded(self, request: int, points: list[tuple[float, float]]) -> None:
        if request != self.chart_request:
            return
        self.chart.set_points(points, "The raw log could not be read")

    def done(self, result: int) -> None:
        self.chart_request += 1
        self.pool.clear()
        super().done(result)
