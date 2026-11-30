# SPDX-License-Identifier: GPL-3.0-only
"""Dialog that runs the game diagnostics off the GUI thread and lists them.

A selected result's fix actions appear as buttons. The dialog never writes the
configuration itself: profile changes, dialogs and Winetricks go through the
main window (``DiagnosticsFixHost``), and the checks run again afterwards.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStyle,
    QTabWidget,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .diagnostics import (
    CheckResult,
    DiagnosticContext,
    FixAction,
    FixKind,
    Status,
    describe_launch,
    format_report,
    overall_status,
    run_diagnostics,
)

STATUS_ICONS = {
    Status.OK: QStyle.StandardPixmap.SP_DialogApplyButton,
    Status.WARNING: QStyle.StandardPixmap.SP_MessageBoxWarning,
    Status.PROBLEM: QStyle.StandardPixmap.SP_MessageBoxCritical,
}
STATUS_COLORS = {
    Status.WARNING: QColor(176, 112, 0),
    Status.PROBLEM: QColor(190, 30, 30),
}


class DiagnosticsFixHost(Protocol):
    """What fixes may ask of the main window. Methods taking ``game_key`` and
    ``profile_id`` raise ValueError when the window no longer shows that game
    and profile."""

    def diagnostics_context(
        self, game_key: str = "", profile_id: str = ""
    ) -> DiagnosticContext: ...

    def diagnostics_apply_profile_values(
        self, game_key: str, profile_id: str, values: dict[str, object]
    ) -> None: ...

    def diagnostics_open_runtime_options(
        self, game_key: str, profile_id: str, tab: str
    ) -> bool: ...

    def diagnostics_run_winetricks(
        self, game_key: str, profile_id: str, verbs: list[str], prefix: str = ""
    ) -> None:
        """``prefix``, when set, is the prefix the fix was found for; raises
        ValueError when the profile uses another one now."""

    def open_settings(self, initial_tab: str = "general") -> None: ...

    def open_proton_builds(self, highlight=None) -> None: ...


def select_tab(tabs: QTabWidget, name: str) -> bool:
    """Show the enabled tab whose title matches ``name``, ignoring case."""
    wanted = name.strip().casefold()
    for index in range(tabs.count()):
        title = tabs.tabText(index).replace("&", "").casefold()
        if title == wanted and tabs.isTabEnabled(index):
            tabs.setCurrentIndex(index)
            return True
    return False


# Tasks still running. A closed dialog can be destroyed before its checks
# finish; the worker thread must not lose its task object then.
_RUNNING_TASKS: set[_DiagnosticsTask] = set()


class _TaskReaper(QObject):
    """Drops finished tasks from _RUNNING_TASKS on the GUI thread, whether or
    not the dialog that started them still exists."""

    @Slot(object)
    def release(self, task: _DiagnosticsTask) -> None:
        _RUNNING_TASKS.discard(task)


_reaper: _TaskReaper | None = None


def _task_reaper() -> _TaskReaper:
    # Created on first use, on the GUI thread, which it then lives in.
    global _reaper
    if _reaper is None:
        _reaper = _TaskReaper()
    return _reaper


class _DiagnosticsSignals(QObject):
    progress = Signal(str)
    finished = Signal(object)
    failed = Signal(str)
    # The task, once run() is done; see _TaskReaper.
    done = Signal(object)


class _DiagnosticsTask(QRunnable):
    def __init__(self, context: DiagnosticContext, function: Callable[..., list]):
        super().__init__()
        self.context = context
        self.function = function
        self.signals = _DiagnosticsSignals()
        # _RUNNING_TASKS keeps the task, and with it the signals, alive.
        self.setAutoDelete(False)

    def _emit(self, signal, *values) -> None:
        try:
            signal.emit(*values)
        except RuntimeError:
            pass  # the dialog was closed while checks ran

    def run(self) -> None:
        try:
            results = self.function(
                self.context,
                progress=lambda stage: self._emit(self.signals.progress, stage),
            )
        except Exception as error:  # noqa: BLE001 - never let a worker crash
            self._emit(self.signals.failed, f"{type(error).__name__}: {error}")
        else:
            self._emit(self.signals.finished, results)
        finally:
            self._emit(self.signals.done, self)


class DiagnosticsDialog(QDialog):
    def __init__(
        self,
        context: DiagnosticContext,
        parent=None,
        run_checks: Callable[..., list[CheckResult]] | None = None,
        host: DiagnosticsFixHost | None = None,
    ):
        super().__init__(parent)
        self.context = context
        self.run_checks = run_checks or run_diagnostics
        self.host = host
        self.fix_buttons: list[QPushButton] = []
        self.results: list[CheckResult] = []
        self.tree_results: list[CheckResult] = []
        self.task: _DiagnosticsTask | None = None
        self.setWindowTitle(f"Diagnose {context.game.name}")
        self.resize(820, 520)

        layout = QVBoxLayout(self)
        heading = QLabel(
            f"<b>{_escape(context.game.name)}</b> — profile "
            f"“{_escape(context.profile.name)}”, "
            f"{_escape(describe_launch(context.profile))}"
        )
        heading.setTextFormat(Qt.RichText)
        layout.addWidget(heading)

        progress_row = QHBoxLayout()
        self.status_label = QLabel("Starting checks…")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setMaximumWidth(160)
        progress_row.addWidget(self.status_label, 1)
        progress_row.addWidget(self.progress)
        layout.addLayout(progress_row)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["Status", "Check", "Result"])
        self.tree.setWordWrap(True)
        self.tree.setUniformRowHeights(False)
        self.tree.setAlternatingRowColors(True)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setStretchLastSection(True)
        self.tree.currentItemChanged.connect(self._show_details)
        # Long explanations are elided in the tree; the pane shows them whole.
        self.details = QTextBrowser()
        self.details.setOpenExternalLinks(False)
        self.details.setPlaceholderText("Select a check to see its full result.")
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.tree)
        splitter.addWidget(self.details)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        self.fix_row = QWidget()
        self.fix_layout = QHBoxLayout(self.fix_row)
        self.fix_layout.setContentsMargins(0, 0, 0, 0)
        self.fix_layout.addWidget(QLabel("Fix:"))
        self.fix_layout.addStretch(1)
        self.fix_row.hide()
        layout.addWidget(self.fix_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.rerun_button = QPushButton("Run again")
        self.copy_button = QPushButton("Copy report")
        buttons.addButton(self.rerun_button, QDialogButtonBox.ActionRole)
        buttons.addButton(self.copy_button, QDialogButtonBox.ActionRole)
        buttons.rejected.connect(self.reject)
        self.rerun_button.clicked.connect(self.run_again)
        self.copy_button.clicked.connect(self.copy_report)
        layout.addWidget(buttons)
        self.start()

    def start(self) -> None:
        if self.task is not None:
            return
        self.results = []
        self.tree.clear()
        self.details.clear()
        self._show_fixes(None)
        self.rerun_button.setEnabled(False)
        self.copy_button.setEnabled(False)
        self.progress.show()
        self.status_label.setText("Starting checks…")
        task = _DiagnosticsTask(self.context, self.run_checks)
        task.signals.progress.connect(self.status_label.setText)
        task.signals.finished.connect(self._finished)
        task.signals.failed.connect(self._failed)
        task.signals.done.connect(_task_reaper().release)
        self.task = task
        _RUNNING_TASKS.add(task)
        QThreadPool.globalInstance().start(task)

    def run_again(self) -> None:
        """Check again with the profile as the main window shows it now."""
        if self.host is None:
            self.start()
        else:
            self._refresh_context()

    @property
    def running(self) -> bool:
        return self.task is not None

    def _release_task(self) -> None:
        # _TaskReaper drops it from _RUNNING_TASKS.
        self.task = None

    def _finished(self, results: list[CheckResult]) -> None:
        self._release_task()
        self.results = list(results)
        self._show_results()
        self.progress.hide()
        counts = {
            status: sum(result.status == status for result in self.results)
            for status in Status
        }
        overall = overall_status(self.results)
        summary = (
            f"{counts[Status.PROBLEM]} problem(s), {counts[Status.WARNING]} "
            f"warning(s), {counts[Status.OK]} OK"
        )
        self.status_label.setText(
            "Everything looks fine — " + summary if overall == Status.OK else summary
        )
        self.rerun_button.setEnabled(True)
        self.copy_button.setEnabled(True)

    def _failed(self, message: str) -> None:
        self._release_task()
        self.progress.hide()
        self.status_label.setText(f"The checks failed: {message}")
        self.rerun_button.setEnabled(True)

    def _show_results(self) -> None:
        style = self.style()
        self.tree.clear()
        self.tree_results = []
        for result in self.results:
            item = QTreeWidgetItem(
                [
                    result.status.label,
                    f"{result.category}: {result.title}",
                    result.explanation,
                ]
            )
            item.setIcon(0, style.standardIcon(STATUS_ICONS[result.status]))
            item.setData(0, Qt.UserRole, len(self.tree_results))
            self.tree_results.append(result)
            item.setToolTip(2, result.explanation)
            color = STATUS_COLORS.get(result.status)
            if color is not None:
                item.setForeground(0, QBrush(color))
            if result.fix:
                fix = QTreeWidgetItem(["", "Suggested fix", result.fix])
                fix.setToolTip(2, result.fix)
                item.addChild(fix)
            for detail in result.details:
                child = QTreeWidgetItem(["", "", detail])
                child.setToolTip(2, detail)
                item.addChild(child)
            self.tree.addTopLevelItem(item)
            item.setExpanded(result.status != Status.OK and bool(result.fix))
        worst = next(
            (
                index
                for status in (Status.PROBLEM, Status.WARNING, Status.OK)
                for index, result in enumerate(self.results)
                if result.status == status
            ),
            None,
        )
        if worst is not None:
            self.tree.setCurrentItem(self.tree.topLevelItem(worst))

    def _show_details(self, item: QTreeWidgetItem | None, _previous=None) -> None:
        while item is not None and item.parent() is not None:
            item = item.parent()
        if item is None:
            self.details.clear()
            self._show_fixes(None)
            return
        result = self.tree_results[item.data(0, Qt.UserRole)]
        self._show_fixes(result)
        parts = [
            f"<p><b>{result.status.label}</b> — {_escape(result.category)}: "
            f"{_escape(result.title)}</p>",
            f"<p>{_escape(result.explanation)}</p>",
        ]
        if result.fix:
            parts.append(f"<p><b>Suggested fix:</b> {_escape(result.fix)}</p>")
        if result.details:
            parts.append(
                "<pre>" + "\n".join(_escape(line) for line in result.details) + "</pre>"
            )
        self.details.setHtml("".join(parts))

    # Fixes.

    def available_actions(self, result: CheckResult | None) -> list[FixAction]:
        """Actions this dialog can carry out; all but copying need the host."""
        if result is None:
            return []
        return [
            action
            for action in result.actions
            if action.kind == FixKind.COPY or self.host is not None
        ]

    def _show_fixes(self, result: CheckResult | None) -> None:
        for button in self.fix_buttons:
            self.fix_layout.removeWidget(button)
            button.deleteLater()
        self.fix_buttons = []
        actions = self.available_actions(result)
        for action in actions:
            button = QPushButton(action.label)
            # Enter must not apply a fix by accident.
            button.setAutoDefault(False)
            button.setToolTip(_action_tooltip(action))
            button.clicked.connect(
                lambda _checked=False, action=action: self.apply_fix(action)
            )
            # Before the stretch that keeps the buttons on the left.
            self.fix_layout.insertWidget(self.fix_layout.count() - 1, button)
            self.fix_buttons.append(button)
        self.fix_row.setVisible(bool(actions))

    def apply_fix(self, action: FixAction) -> None:
        if self.running:
            return
        try:
            rerun = self._apply(action)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Cannot apply the fix", str(error))
            return
        if rerun:
            self._refresh_context()

    def _apply(self, action: FixAction) -> bool:
        """Carry out ``action``; returns whether the checks should run again."""
        if action.kind == FixKind.COPY:
            QApplication.clipboard().setText(action.text)
            self.status_label.setText(
                "Copied to the clipboard; run it in a terminal: " + action.text
            )
            return False
        host = self.host
        if host is None:
            raise ValueError("This window cannot apply fixes")
        game_key, profile_id = self.context.game.key, self.context.profile.id
        match action.kind:
            case FixKind.PROFILE:
                host.diagnostics_apply_profile_values(
                    game_key, profile_id, dict(action.values)
                )
                return True
            case FixKind.RUNTIME_OPTIONS:
                return host.diagnostics_open_runtime_options(
                    game_key, profile_id, action.target
                )
            case FixKind.SETTINGS:
                host.open_settings(action.target or "general")
                return True
            case FixKind.PROTON_BUILDS:
                host.open_proton_builds()
                return True
            case FixKind.WINETRICKS:
                host.diagnostics_run_winetricks(
                    game_key, profile_id, list(action.verbs), action.target
                )
                self.status_label.setText(
                    f"Winetricks is installing {' '.join(action.verbs)}; run the "
                    "checks again after the next launch."
                )
                return False
        raise ValueError(f"Unknown fix: {action.kind}")

    def _refresh_context(self) -> None:
        """Pick up the edited profile from the main window and check again."""
        assert self.host is not None
        try:
            self.context = self.host.diagnostics_context(
                self.context.game.key, self.context.profile.id
            )
        except ValueError as error:
            QMessageBox.warning(self, "Cannot check again", str(error))
            return
        self.start()

    def report_text(self) -> str:
        return format_report(self.context.game, self.context.profile, self.results)

    def copy_report(self) -> None:
        QApplication.clipboard().setText(self.report_text())
        self.status_label.setText("Report copied to the clipboard")


def _action_tooltip(action: FixAction) -> str:
    match action.kind:
        case FixKind.PROFILE:
            changes = ", ".join(f"{name} = {value!r}" for name, value in action.values)
            return f"Changes the profile ({changes}); save it to keep the change."
        case FixKind.COPY:
            return "Copies this command; run it yourself:\n" + action.text
        case FixKind.WINETRICKS:
            return "Installs into the profile's prefix: " + " ".join(action.verbs)
    return ""


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
