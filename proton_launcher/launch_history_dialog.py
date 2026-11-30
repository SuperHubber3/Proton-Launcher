# SPDX-License-Identifier: GPL-3.0-only
"""Qt side of the launch history (see :mod:`launch_history`).

``LaunchHistoryController`` connects the main window to the history: it
records launches, finishes them when their sessions end, shows the
"Did it work?" bar after short sessions, and opens the history dialog.
File work runs on one worker thread, so writes happen in order.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import (
    QItemSelectionModel,
    QObject,
    QRunnable,
    Qt,
    QThreadPool,
    QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from .launch_history import (
    METHOD_NATIVE,
    METHOD_STEAM,
    RESULT_FAILED,
    RESULT_WORKED,
    LaunchHistory,
    LaunchRecord,
    build_launch_record,
    complete_launch_record,
    diff_records,
    format_delta,
    format_exit,
    format_metric,
    last_working_run,
    performance_deltas,
    performance_entry,
    profile_from_record,
    result_question,
    run_label,
    should_ask_result,
)
from .performance import (
    chart_points,
    format_fps,
    format_length,
    performance_history,
    performance_root,
    read_mangohud_log,
    resolve_log,
)
from .performance_dialog import FrameTimeChart
from .runner import process_environment
from .sessions import SessionKind

if TYPE_CHECKING:
    from .models import GameEntry, LaunchProfile, LaunchSpec
    from .sessions import SessionRecord
    from .ui import MainWindow


# --- Background work -----------------------------------------------------


class _JobSignals(QObject):
    done = Signal(int, object, str)  # job number, result, error


class _Job(QRunnable):
    def __init__(self, number: int, function: Callable[[], Any], signals):
        super().__init__()
        self.number = number
        self.function = function
        self.signals = signals

    def run(self) -> None:
        result: Any = None
        error = ""
        try:
            result = self.function()
        except Exception as exc:  # noqa: BLE001 - reported in the console
            error = str(exc) or type(exc).__name__
        try:
            self.signals.done.emit(self.number, result, error)
        except RuntimeError:
            pass  # the window was destroyed meanwhile


class LaunchHistoryTracker(QObject):
    """Runs history reads and writes in order on one worker thread."""

    changed = Signal(str)  # game key
    record_finished = Signal(object)  # LaunchRecord whose session just ended
    message = Signal(str, str)  # text, game key

    def __init__(
        self, parent: QObject | None = None, history: LaunchHistory | None = None
    ):
        super().__init__(parent)
        self.history = history or LaunchHistory()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.signals = _JobSignals(self)
        self.signals.done.connect(self._done)
        self._callbacks: dict[int, tuple[Callable[[Any], None] | None, str]] = {}
        self._number = 0

    def _submit(
        self,
        function: Callable[[], Any],
        callback: Callable[[Any], None] | None = None,
        game_key: str = "",
    ) -> None:
        self._number += 1
        self._callbacks[self._number] = (callback, game_key)
        self.pool.start(_Job(self._number, function, self.signals))

    def _done(self, number: int, result: Any, error: str) -> None:
        callback, game_key = self._callbacks.pop(number, (None, ""))
        if error:
            self.message.emit(f"Launch history: {error}", game_key)
        elif callback is not None:
            callback(result)

    def wait(self, msecs: int = 5000) -> bool:
        return self.pool.waitForDone(msecs)

    def record_launch(self, record: LaunchRecord, gpus=None) -> None:
        def run() -> LaunchRecord:
            complete_launch_record(record, gpus=gpus)
            self.history.add(record)
            return record

        self._submit(
            run, lambda _record: self.changed.emit(record.game_key), record.game_key
        )

    def session_finished(self, session: SessionRecord) -> None:
        exit_code = getattr(session, "exit_code", None)

        def run() -> LaunchRecord | None:
            return self.history.finish(
                session.game_key,
                session.id,
                session.started_at,
                session.ended_at or time.time(),
                exit_code if isinstance(exit_code, int) else None,
            )

        def done(record: LaunchRecord | None) -> None:
            if record is not None:
                self.changed.emit(record.game_key)
                self.record_finished.emit(record)

        self._submit(run, done, session.game_key)

    def set_result(self, game_key: str, session_id: str, result: str) -> None:
        self._submit(
            lambda: self.history.set_result(game_key, session_id, result),
            lambda _record: self.changed.emit(game_key),
            game_key,
        )

    def attach_performance(self, game_key: str, entries: list[dict]) -> None:
        self._submit(
            lambda: self.history.attach_performance(game_key, entries),
            lambda changed: changed and self.changed.emit(game_key),
            game_key,
        )

    def load(self, game_key: str, callback: Callable[[list[LaunchRecord]], None]):
        self._submit(lambda: self.history.load(game_key), callback, game_key)


class _ChartSignals(QObject):
    loaded = Signal(object)  # [(label, points), ...]


class _ChartPairJob(QRunnable):
    def __init__(self, logs: list[tuple[str, Path]], signals: _ChartSignals):
        super().__init__()
        self.logs = logs
        self.signals = signals

    def run(self) -> None:
        series = []
        for label, path in self.logs:
            try:
                series.append((label, chart_points(read_mangohud_log(path))))
            except OSError:
                series.append((label, []))
        try:
            self.signals.loaded.emit(series)
        except RuntimeError:
            pass


# --- Formatting ------------------------------------------------------------


def proton_text(record: LaunchRecord) -> str:
    if record.method == METHOD_STEAM:
        return "Through Steam"
    if record.method == METHOD_NATIVE:
        return "Native Linux"
    name = record.proton_name or record.proton_path or "Unknown"
    if record.proton_version and record.proton_version != name:
        return f"{name} ({record.proton_version})"
    return name


def duration_text(record: LaunchRecord) -> str:
    return format_length(record.duration) if record.finished else "Running"


def performance_text(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return ""
    if not entry.get("frames"):
        return "No log"
    return (
        f"{format_fps(entry['avg_fps'])} FPS · "
        f"1% low {format_fps(entry['low_1_fps'])}"
    )


def _entry_title(entry: dict[str, Any]) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry["started_at"]))
    return f"{when} · {entry.get('profile') or 'Profile'}"


def _title(record: LaunchRecord | None, entry: dict[str, Any] | None) -> str:
    if record is not None:
        text = run_label(record)
        if record.method == METHOD_STEAM:
            text += " (Launch through Steam)"
        if record.result_label:
            text += f" · {record.result_label}"
        return text
    return _entry_title(entry) if entry else "Unknown run"


# --- "Did it work?" bar ------------------------------------------------------


class LaunchResultBar(QToolBar):
    """A one-line question after a short session; never modal."""

    answered = Signal(object, str)  # LaunchRecord, result
    history_requested = Signal(str)  # game key

    def __init__(self, parent: QWidget | None = None):
        super().__init__("Launch result", parent)
        self.setObjectName("launchResultBar")
        self.setMovable(False)
        self.setFloatable(False)
        self.toggleViewAction().setVisible(False)
        self.record: LaunchRecord | None = None
        icon = QLabel()
        icon.setPixmap(
            self.style().standardIcon(QStyle.SP_MessageBoxQuestion).pixmap(16, 16)
        )
        self.label = QLabel()
        self.label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.addWidget(icon)
        self.addWidget(self.label)
        self.worked_action = self.addAction("Worked")
        self.worked_action.triggered.connect(lambda: self._answer(RESULT_WORKED))
        self.failed_action = self.addAction("Didn't work")
        self.failed_action.triggered.connect(lambda: self._answer(RESULT_FAILED))
        self.history_action = self.addAction("Show history")
        self.history_action.triggered.connect(self._show_history)
        self.dismiss_action = self.addAction("Dismiss")
        self.dismiss_action.setToolTip("Do not mark this run")
        self.dismiss_action.triggered.connect(self.dismiss)
        self.hide()

    def ask(self, record: LaunchRecord) -> None:
        self.record = record
        self.label.setText(result_question(record))
        self.show()

    def dismiss(self) -> None:
        self.record = None
        self.hide()

    def _answer(self, result: str) -> None:
        record = self.record
        self.dismiss()
        if record is not None:
            self.answered.emit(record, result)

    def _show_history(self) -> None:
        record = self.record
        self.dismiss()
        if record is not None:
            self.history_requested.emit(record.game_key)


# --- Comparison ------------------------------------------------------------


def _delta_colour(widget: QWidget, improved: bool) -> QColor:
    dark = widget.palette().base().color().lightness() < 128
    if improved:
        return QColor("#7ee2a8" if dark else "#1a7f37")
    return QColor("#ff9b9b" if dark else "#b42318")


class RunComparisonDialog(QDialog):
    """Two runs side by side: performance (when both have it) and settings."""

    def __init__(
        self,
        left: LaunchRecord | None,
        right: LaunchRecord | None,
        *,
        left_performance: dict[str, Any] | None = None,
        right_performance: dict[str, Any] | None = None,
        parent: QWidget | None = None,
        root: Path | None = None,
        settings_note: str = "",
    ):
        super().__init__(parent)
        self.setWindowTitle("Compare runs")
        self.resize(860, 720)
        self.left = left
        self.right = right
        self.left_performance = left_performance
        self.right_performance = right_performance
        self.root = root or performance_root()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.chart_signals = _ChartSignals(self)
        self.chart_signals.loaded.connect(self._chart_loaded)
        self.chart: FrameTimeChart | None = None
        self.metrics_table: QTableWidget | None = None

        layout = QVBoxLayout(self)
        self.header = QLabel()
        self.header.setWordWrap(True)
        self.header.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.header)

        if self._has_performance():
            group = QGroupBox("Performance (B compared with A)")
            group_layout = QVBoxLayout(group)
            self.metrics_table = self._metrics_table()
            group_layout.addWidget(self.metrics_table)
            self.chart = FrameTimeChart()
            group_layout.addWidget(self.chart, 1)
            layout.addWidget(group, 1)
            self._load_charts()

        settings = QGroupBox("Settings")
        settings_layout = QVBoxLayout(settings)
        self.show_all = QCheckBox("Show all settings")
        self.show_all.toggled.connect(self._fill_settings)
        settings_layout.addWidget(self.show_all)
        self.settings_note = QLabel()
        self.settings_note.setWordWrap(True)
        settings_layout.addWidget(self.settings_note)
        self._set_note(settings_note)
        self.settings_table = QTableWidget(0, 3)
        self.settings_table.setHorizontalHeaderLabels(["Setting", "A", "B"])
        self.settings_table.verticalHeader().hide()
        self.settings_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.settings_table.setWordWrap(True)
        header_view = self.settings_table.horizontalHeader()
        header_view.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(1, QHeaderView.Stretch)
        header_view.setSectionResizeMode(2, QHeaderView.Stretch)
        settings_layout.addWidget(self.settings_table, 1)
        layout.addWidget(settings, 2)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._update_header()
        self._fill_settings()

    def _set_note(self, text: str) -> None:
        self.settings_note.setText(text)
        self.settings_note.setVisible(bool(text))

    def _has_performance(self) -> bool:
        return bool(
            self.left_performance
            and self.right_performance
            and self.left_performance.get("frames")
            and self.right_performance.get("frames")
        )

    def _update_header(self) -> None:
        self.header.setText(
            f"A: {_title(self.left, self.left_performance)}\n"
            f"B: {_title(self.right, self.right_performance)}"
        )

    def set_records(
        self, left: LaunchRecord | None, right: LaunchRecord | None, note: str = ""
    ) -> None:
        self.left = left
        self.right = right
        self._set_note(note)
        self._update_header()
        self._fill_settings()

    def _metrics_table(self) -> QTableWidget:
        assert self.left_performance and self.right_performance
        metrics = performance_deltas(self.left_performance, self.right_performance)
        table = QTableWidget(len(metrics), 4)
        table.setHorizontalHeaderLabels(["Metric", "A", "B", "Change"])
        table.verticalHeader().hide()
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        for row, metric in enumerate(metrics):
            cells = [
                metric.label,
                format_metric(metric.key, metric.left),
                format_metric(metric.key, metric.right),
                format_delta(metric),
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                table.setItem(row, column, item)
            improved = metric.improved
            if improved is not None:
                # The text already says better or worse; colour only adds to it.
                table.item(row, 3).setForeground(_delta_colour(self, improved))
        table.resizeRowsToContents()
        table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.setFixedHeight(
            table.horizontalHeader().sizeHint().height()
            + table.verticalHeader().length()
            + 2 * table.frameWidth()
            + 2
        )
        return table

    def _load_charts(self) -> None:
        assert self.chart is not None
        logs = []
        for label, entry in (
            ("A", self.left_performance),
            ("B", self.right_performance),
        ):
            path = resolve_log(entry or {}, self.root)
            if path is None:
                self.chart.set_points(
                    [], "A raw log was deleted; no overlaid chart available"
                )
                return
            logs.append((f"{label}: {_entry_title(entry or {})}", path))
        self.chart.set_points([], "Loading frame times…")
        self.pool.start(_ChartPairJob(logs, self.chart_signals))

    def _chart_loaded(self, series: list) -> None:
        if self.chart is not None:
            self.chart.set_series(series, "The raw logs could not be read")

    def _fill_settings(self, *_args) -> None:
        table = self.settings_table
        table.clearSpans()
        table.setRowCount(0)
        if self.left is None or self.right is None:
            if not self.settings_note.text():
                self._set_note(
                    "The launch history has no settings for "
                    + ("these runs" if self.left is self.right else "one of the runs")
                )
            return
        show_all = self.show_all.isChecked()
        rows = diff_records(self.left, self.right, include_unchanged=show_all)
        if not rows:
            table.setRowCount(1)
            table.setSpan(0, 0, 1, 3)
            table.setItem(0, 0, QTableWidgetItem("No settings differ"))
            return
        bold = QFont(table.font())
        bold.setBold(True)
        group = None
        for row in rows:
            if row.group != group:
                group = row.group
                index = table.rowCount()
                table.insertRow(index)
                table.setSpan(index, 0, 1, 3)
                heading = QTableWidgetItem(group)
                heading.setFont(bold)
                table.setItem(index, 0, heading)
            index = table.rowCount()
            table.insertRow(index)
            label = row.label + (" (changed)" if show_all and row.changed else "")
            for column, text in enumerate((label, row.left, row.right)):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if show_all and row.changed:
                    item.setFont(bold)
                table.setItem(index, column, item)
        table.resizeRowsToContents()

    def setting_rows(self) -> list[tuple[str, str, str]]:
        """The table as text, for tests and copying."""
        rows = []
        for row in range(self.settings_table.rowCount()):
            cells = [
                self.settings_table.item(row, column)
                for column in range(self.settings_table.columnCount())
            ]
            rows.append(tuple(cell.text() if cell else "" for cell in cells))
        return rows

    def done(self, result: int) -> None:
        self.pool.clear()
        super().done(result)


def open_performance_comparison(
    left_entry: dict[str, Any],
    right_entry: dict[str, Any],
    parent: QWidget | None = None,
    *,
    root: Path | None = None,
    game_key: str = "",
    tracker: LaunchHistoryTracker | None = None,
) -> RunComparisonDialog:
    """Compare two performance summaries; settings load from the history."""
    dialog = RunComparisonDialog(
        None,
        None,
        left_performance=left_entry,
        right_performance=right_entry,
        parent=parent,
        root=root,
        settings_note=(
            "Loading settings from the launch history…"
            if tracker is not None and game_key
            else "Settings are not available here; compare from Tools > Launch "
            "history."
        ),
    )
    if tracker is not None and game_key:

        def loaded(records: list[LaunchRecord]) -> None:
            if not isValid(dialog):
                return
            by_session = {record.performance_session_id: record for record in records}
            left = by_session.get(left_entry["session_id"])
            right = by_session.get(right_entry["session_id"])
            note = (
                ""
                if left and right
                else "The launch history has no record of "
                + ("these sessions" if not (left or right) else "one session")
                + " (older than the launch history, or removed after 50 launches)."
            )
            dialog.set_records(left, right, note)

        tracker.load(game_key, loaded)
    dialog.show()
    return dialog


# --- History dialog ----------------------------------------------------------

FILTERS = (
    ("All runs", ""),
    ("Worked", RESULT_WORKED),
    ("Didn't work", RESULT_FAILED),
    ("Not marked", "unmarked"),
    ("With performance", "performance"),
)


class LaunchHistoryDialog(QDialog):
    COLUMNS = (
        ("Date", "When the launch started"),
        ("Profile", "Profile name at launch time"),
        ("Proton", "Proton build and the version in its version file"),
        ("GPU", "GPU chosen for the launch"),
        ("Duration", "How long the session ran"),
        ("Result", "Your mark: Worked or Didn't work"),
        ("Performance", "Average FPS and 1% low when Record performance was on"),
    )

    create_profile_requested = Signal(object)  # LaunchRecord

    def __init__(
        self,
        game_name: str,
        game_key: str,
        records: Sequence[LaunchRecord],
        *,
        performance_entries: Iterable[dict[str, Any]] = (),
        tracker: LaunchHistoryTracker | None = None,
        parent: QWidget | None = None,
        root: Path | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Launch history: {game_name}")
        self.resize(980, 600)
        self.game_key = game_key
        self.records = sorted(records, key=lambda item: item.started_at, reverse=True)
        self.performance_entries = list(performance_entries)
        self.tracker = tracker
        self.root = root
        self.visible: list[LaunchRecord] = []
        self.comparison: RunComparisonDialog | None = None

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Each launch from Proton Launcher, newest first, with the settings it "
            "actually used. The last 50 launches are kept."
            if self.records
            else "No launches recorded yet. Launches from Proton Launcher appear "
            "here with the settings they used."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        filters = QHBoxLayout()
        filters.addWidget(QLabel("Show"))
        self.filter_combo = QComboBox()
        for label, value in FILTERS:
            self.filter_combo.addItem(label, value)
        self.filter_combo.currentIndexChanged.connect(self._populate)
        filters.addWidget(self.filter_combo)
        filters.addWidget(QLabel("Profile"))
        self.profile_filter = QComboBox()
        self.profile_filter.addItem("All profiles", "")
        for name in sorted({record.profile_name for record in self.records}):
            self.profile_filter.addItem(name or "(unnamed)", name)
        self.profile_filter.currentIndexChanged.connect(self._populate)
        filters.addWidget(self.profile_filter)
        filters.addStretch()
        layout.addLayout(filters)

        self.table = QTableWidget(0, len(self.COLUMNS))
        for column, (label, tooltip) in enumerate(self.COLUMNS):
            header = QTableWidgetItem(label)
            header.setToolTip(tooltip)
            self.table.setHorizontalHeaderItem(column, header)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        header_view = self.table.horizontalHeader()
        header_view.setSectionResizeMode(QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        layout.addWidget(self.table, 1)

        self.details = QLabel()
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.details)

        marks = QHBoxLayout()
        self.worked_button = QPushButton("Worked")
        self.worked_button.clicked.connect(lambda: self.mark_selected(RESULT_WORKED))
        self.failed_button = QPushButton("Didn't work")
        self.failed_button.clicked.connect(lambda: self.mark_selected(RESULT_FAILED))
        self.clear_button = QPushButton("Clear mark")
        self.clear_button.clicked.connect(lambda: self.mark_selected(""))
        self.log_button = QPushButton("Open log")
        self.log_button.clicked.connect(self.open_log)
        for button in (
            self.worked_button,
            self.failed_button,
            self.clear_button,
            self.log_button,
        ):
            marks.addWidget(button)
        marks.addStretch()
        layout.addLayout(marks)

        actions = QHBoxLayout()
        self.compare_working_button = QPushButton("Compare to last working run")
        self.compare_working_button.setToolTip(
            "Show what changed since the newest run marked Worked"
        )
        self.compare_working_button.clicked.connect(self.compare_to_last_working)
        self.compare_button = QPushButton("Compare selected")
        self.compare_button.setToolTip(
            "Select two runs (Ctrl+click) to compare their settings and performance"
        )
        self.compare_button.clicked.connect(self.compare_selected)
        self.create_button = QPushButton("Create profile from this run…")
        self.create_button.clicked.connect(self.create_profile)
        for button in (
            self.compare_working_button,
            self.compare_button,
            self.create_button,
        ):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._populate()
        if self.visible:
            self.table.selectRow(0)

    # Table.

    def performance_for(self, record: LaunchRecord) -> dict[str, Any] | None:
        return performance_entry(record, self.performance_entries)

    def _matches(self, record: LaunchRecord) -> bool:
        wanted = self.filter_combo.currentData()
        if wanted in {RESULT_WORKED, RESULT_FAILED} and record.result != wanted:
            return False
        if wanted == "unmarked" and record.result:
            return False
        if wanted == "performance" and not self.performance_for(record):
            return False
        profile = self.profile_filter.currentData()
        return not profile or record.profile_name == profile

    def _row_text(self, record: LaunchRecord) -> list[str]:
        profile = record.profile_name or "(unnamed)"
        if record.method == METHOD_STEAM:
            profile += " · Launch through Steam"
        return [
            time.strftime("%Y-%m-%d %H:%M", time.localtime(record.started_at)),
            profile,
            proton_text(record),
            record.gpu_name or "—",
            duration_text(record),
            record.result_label,
            performance_text(self.performance_for(record)),
        ]

    def _populate(self, *_args) -> None:
        selected = {record.session_id for record in self.selected_records()}
        self.visible = [record for record in self.records if self._matches(record)]
        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(self.visible))
        for row, record in enumerate(self.visible):
            for column, text in enumerate(self._row_text(record)):
                item = QTableWidgetItem(text)
                if column == 4:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(row, column, item)
        for row, record in enumerate(self.visible):
            if record.session_id in selected:
                self.table.selectionModel().select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )
        self.table.blockSignals(False)
        self._selection_changed()

    def selected_records(self) -> list[LaunchRecord]:
        if not hasattr(self, "table"):
            return []
        rows = sorted(
            index.row() for index in self.table.selectionModel().selectedRows()
        )
        return [self.visible[row] for row in rows if row < len(self.visible)]

    def select_records(self, records: Sequence[LaunchRecord]) -> None:
        wanted = {record.session_id for record in records}
        self.table.clearSelection()
        model = self.table.selectionModel()
        for row, record in enumerate(self.visible):
            if record.session_id in wanted:
                model.select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

    def _selection_changed(self) -> None:
        selected = self.selected_records()
        one = len(selected) == 1
        for button in (
            self.worked_button,
            self.failed_button,
            self.clear_button,
        ):
            button.setEnabled(bool(selected))
        self.log_button.setEnabled(one and bool(selected[0].log_path))
        self.compare_working_button.setEnabled(one)
        self.create_button.setEnabled(one)
        self.compare_button.setEnabled(len(selected) == 2)
        if not one:
            self.details.setText(f"{len(selected)} runs selected" if selected else "")
            return
        record = selected[0]
        parts = [
            record.method_label,
            format_exit(record),
            f"Prefix: {record.prefix}" if record.prefix else "No prefix",
        ]
        if record.method == METHOD_STEAM:
            parts.append(
                "Steam chose the Proton build; the launcher's GPU, environment "
                "and runtime options do not apply"
            )
        self.details.setText(" · ".join(parts))

    # Actions.

    def mark_selected(self, result: str) -> None:
        for record in self.selected_records():
            record.result = result
            record.result_marked_at = time.time() if result else 0.0
            if self.tracker is not None:
                self.tracker.set_result(self.game_key, record.session_id, result)
        self._populate()

    def open_log(self) -> None:
        selected = self.selected_records()
        if len(selected) != 1:
            return
        path = Path(selected[0].log_path) if selected[0].log_path else None
        if path is None or not path.is_file():
            QMessageBox.information(
                self,
                "Open log",
                "This session's log no longer exists. Session logs are removed "
                "30 days after the session.",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _open_comparison(self, left: LaunchRecord, right: LaunchRecord) -> None:
        if self.comparison is not None and isValid(self.comparison):
            self.comparison.close()
        self.comparison = RunComparisonDialog(
            left,
            right,
            left_performance=self.performance_for(left),
            right_performance=self.performance_for(right),
            parent=self,
            root=self.root,
        )
        self.comparison.show()

    def compare_to_last_working(self) -> None:
        selected = self.selected_records()
        if len(selected) != 1:
            return
        working = last_working_run(self.records, selected[0])
        if working is None:
            QMessageBox.information(
                self,
                "Compare to last working run",
                "No other run is marked Worked yet. Mark a run that worked with "
                "the Worked button first.",
            )
            return
        self._open_comparison(working, selected[0])

    def compare_selected(self) -> None:
        selected = self.selected_records()
        if len(selected) != 2:
            return
        older, newer = sorted(selected, key=lambda item: item.started_at)
        self._open_comparison(older, newer)

    def create_profile(self) -> None:
        selected = self.selected_records()
        if len(selected) == 1:
            self.create_profile_requested.emit(selected[0])

    def done(self, result: int) -> None:
        if self.comparison is not None and isValid(self.comparison):
            self.comparison.close()
        super().done(result)


# --- Main window glue --------------------------------------------------------


class LaunchHistoryController(QObject):
    """Records launches for ``MainWindow`` and opens the history."""

    def __init__(self, window: MainWindow, history: LaunchHistory | None = None):
        super().__init__(window)
        self.window = window
        self.tracker = LaunchHistoryTracker(self, history)
        self.tracker.message.connect(window._log)
        self.tracker.record_finished.connect(self._session_ended)
        self.bar = LaunchResultBar(window)
        self.bar.answered.connect(self.mark)
        self.bar.history_requested.connect(self.open_history)
        self.dialog: LaunchHistoryDialog | None = None

    def record_launch(
        self,
        game: GameEntry,
        profile: LaunchProfile,
        spec: LaunchSpec,
        session: SessionRecord,
        performance_dir: Path | None,
    ) -> None:
        """Called after a launch started; never blocks or fails the launch."""
        try:
            record = build_launch_record(
                game_key=game.key,
                game_name=game.name,
                profile=profile,
                spec=spec,
                session_id=session.id,
                started_at=session.started_at,
                log_path=session.log_path,
                session_prefix=session.prefix,
                protons=self.window.protons,
                base_environment=process_environment(),
                performance_session_id=(
                    session.id if performance_dir is not None else ""
                ),
            )
        except Exception as error:  # noqa: BLE001 - the game is already running
            self.window._log(
                f"Could not add the launch to the history: {error}", game.key
            )
            return
        self.tracker.record_launch(record)

    def session_finished(self, session: SessionRecord) -> None:
        if session.kind == SessionKind.PRIMARY.value:
            self.tracker.session_finished(session)

    def performance_changed(self, game_key: str) -> None:
        entries = performance_history(self.window.store.game_data(game_key))
        if entries:
            self.tracker.attach_performance(game_key, entries)

    def _session_ended(self, record: LaunchRecord) -> None:
        if should_ask_result(record):
            self.bar.ask(record)

    def mark(self, record: LaunchRecord, result: str) -> None:
        self.tracker.set_result(record.game_key, record.session_id, result)
        self.window.status.setText(
            f"Marked the {record.game_name or 'game'} run as "
            f"“{'Worked' if result == RESULT_WORKED else 'Did not work'}”"
        )

    def wait(self) -> None:
        self.tracker.wait()

    def open_history(self, game_key: str = "") -> None:
        if not game_key:
            game = self.window.current_game()
            if game is None:
                QMessageBox.information(self.window, "Launch history", "Choose a game")
                return
            game_key = game.key
        self.tracker.load(game_key, lambda records: self._show(game_key, records))

    def _show(self, game_key: str, records: list[LaunchRecord]) -> None:
        game = next((item for item in self.window.games if item.key == game_key), None)
        name = game.name if game else (records[0].game_name if records else game_key)
        if self.dialog is not None and isValid(self.dialog):
            self.dialog.close()
        entries = (
            performance_history(self.window.store.game_data(game_key))
            if game is not None
            else []
        )
        self.dialog = LaunchHistoryDialog(
            name,
            game_key,
            records,
            performance_entries=entries,
            tracker=self.tracker,
            parent=self.window,
        )
        self.dialog.create_profile_requested.connect(self.create_profile_from_run)
        self.dialog.show()

    def create_profile_from_run(self, record: LaunchRecord) -> None:
        window = self.window
        parent = (
            self.dialog if self.dialog is not None and isValid(self.dialog) else window
        )
        if not window._resolve_profile_switch():
            return
        existing = [profile.name for profile in window.store.profiles(record.game_key)]
        try:
            profile, notes = profile_from_record(
                record, record.game_key, existing, window.protons
            )
        except ValueError as error:
            QMessageBox.warning(parent, "Cannot create the profile", str(error))
            return
        # A new ID and name: never overwrites an existing profile.
        window.store.put_profile(profile)
        index = window.game_combo.findData(record.game_key)
        if index >= 0 and index != window.game_combo.currentIndex():
            window.game_combo.setCurrentIndex(index)
        else:
            window.game_changed()
        window.profile_combo.setCurrentIndex(window.profile_combo.findData(profile.id))
        window.status.setText(f"Created “{profile.name}” from a past run")
        if notes:
            missing = any("not installed" in note for note in notes)
            (QMessageBox.warning if missing else QMessageBox.information)(
                parent,
                "Profile created",
                f"Created “{profile.name}”.\n\n" + "\n".join(notes),
            )
