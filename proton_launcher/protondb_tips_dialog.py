# SPDX-License-Identifier: GPL-3.0-only
"""ProtonDB tips: what other players report working, as a new profile."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .launch_options import parse_launch_options
from .models import ProtonInstallation
from .protondb import game_url
from .protondb_reports import (
    ProtonDBHints,
    Report,
    installation_names,
    load_hints,
    match_proton,
    report_date,
    report_launch_text,
    suggested_profile_name,
)

HintsLoader = Callable[..., ProtonDBHints]
REPORT_ROLE = Qt.UserRole + 1


class _HintsSignals(QObject):
    loaded = Signal(object, object)


class _HintsTask(QRunnable):
    """Fetch reports and read installed build names off the GUI thread."""

    def __init__(
        self,
        app_id: int,
        installations: Sequence[ProtonInstallation],
        loader: HintsLoader,
        refresh: bool,
        signals: _HintsSignals,
    ):
        super().__init__()
        self.app_id = app_id
        self.installations = list(installations)
        self.loader = loader
        self.refresh = refresh
        self.signals = signals

    def run(self) -> None:
        try:
            hints = self.loader(self.app_id, refresh=self.refresh)
        except Exception as exc:  # noqa: BLE001 - shown in the dialog instead
            hints = ProtonDBHints(
                self.app_id,
                None,
                fetched_at=time.time(),
                reports_error=f"Reports could not be loaded: {exc}",
            )
        names = {item.launcher: installation_names(item) for item in self.installations}
        try:
            self.signals.loaded.emit(hints, names)
        except RuntimeError:
            pass  # the dialog was closed while loading


def _works_label(report: Report) -> str:
    if report.works is None:
        return "Unknown"
    return "Works" if report.works else "Did not work"


class ProtonDBTipsDialog(QDialog):
    """Show ProtonDB's summary and newest reports for one game.

    Accepting the dialog means "create a profile": ``chosen_report`` and
    ``profile_name`` are then set, and ``names`` holds installed build names
    for :func:`protondb_reports.profile_from_report`.
    """

    def __init__(
        self,
        game_name: str,
        app_id: int,
        installations: Sequence[ProtonInstallation],
        parent: QWidget | None = None,
        loader: HintsLoader = load_hints,
        pool: QThreadPool | None = None,
    ):
        super().__init__(parent)
        self.app_id = app_id
        self.installations = list(installations)
        self.loader = loader
        self.pool = pool or QThreadPool.globalInstance()
        self.hints: ProtonDBHints | None = None
        self.names: dict[Path, list[str]] = {}
        self.chosen_report: Report | None = None
        self.profile_name = ""
        self.loading = False
        self.setWindowTitle(f"ProtonDB tips — {game_name}")
        self.resize(940, 620)

        layout = QVBoxLayout(self)
        self.summary_label = QLabel("Loading the ProtonDB summary…")
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.summary_label)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        controls = QHBoxLayout()
        self.settings_only = QCheckBox("Only reports with launch options")
        self.settings_only.toggled.connect(self._populate_reports)
        controls.addWidget(self.settings_only)
        controls.addStretch(1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(lambda: self.load(refresh=True))
        controls.addWidget(self.refresh_button)
        self.open_button = QPushButton("Open on ProtonDB")
        self.open_button.clicked.connect(self.open_game_page)
        controls.addWidget(self.open_button)
        layout.addLayout(controls)

        splitter = QSplitter(Qt.Horizontal)
        self.report_list = QTreeWidget()
        self.report_list.setRootIsDecorated(False)
        self.report_list.setUniformRowHeights(True)
        self.report_list.setHeaderLabels(
            ["Date", "Result", "Proton", "Device", "Launch options"]
        )
        self.report_list.currentItemChanged.connect(self._report_changed)
        splitter.addWidget(self.report_list)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("Select a report to see its details.")
        splitter.addWidget(self.details)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        attribution = QLabel(
            "Reports are written by ProtonDB contributors and are not checked by "
            "Proton Launcher. Data from protondb.com."
        )
        attribution.setWordWrap(True)
        attribution.setStyleSheet("color: palette(mid);")
        layout.addWidget(attribution)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.create_button = buttons.addButton(
            "Create profile from this report…", QDialogButtonBox.ActionRole
        )
        self.create_button.setEnabled(False)
        self.create_button.clicked.connect(self.create_profile)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.signals = _HintsSignals(self)
        self.signals.loaded.connect(self._loaded)
        self.load()

    def load(self, refresh: bool = False) -> None:
        if self.loading:
            return
        self.loading = True
        self.refresh_button.setEnabled(False)
        self.status_label.setText("Loading reports from ProtonDB…")
        self.pool.start(
            _HintsTask(
                self.app_id, self.installations, self.loader, refresh, self.signals
            )
        )

    def _loaded(self, hints: ProtonDBHints, names: dict[Path, list[str]]) -> None:
        self.loading = False
        self.refresh_button.setEnabled(True)
        self.hints = hints
        self.names = names
        self.summary_label.setText(self._summary_text(hints))
        self.status_label.setText(self._status_text(hints))
        self._populate_reports()

    @staticmethod
    def _summary_text(hints: ProtonDBHints) -> str:
        summary = hints.summary
        if summary is None:
            return "ProtonDB has no rating for this game, or it could not be loaded."
        parts = [f"Rating: {summary.tier or 'Pending'}"]
        if summary.trending_tier:
            parts.append(f"Trending: {summary.trending_tier}")
        if summary.best_reported_tier:
            parts.append(f"Best reported: {summary.best_reported_tier}")
        if summary.confidence:
            parts.append(f"Confidence: {summary.confidence}")
        if summary.score is not None:
            parts.append(f"Score: {summary.score:.2f}")
        parts.append(f"{summary.total:,} reports")
        return " · ".join(parts)

    @staticmethod
    def _status_text(hints: ProtonDBHints) -> str:
        if hints.reports_error and not hints.reports:
            return (
                f"{hints.reports_error} Use “Open on ProtonDB” to read the "
                "reports in a browser."
            )
        if hints.reports_error:
            return hints.reports_error
        if not hints.reports:
            return "ProtonDB has no reports for this game yet."
        loaded = time.strftime("%Y-%m-%d %H:%M", time.localtime(hints.fetched_at))
        return (
            f"Showing the {len(hints.reports)} newest of {hints.total_reports:,} "
            f"reports (loaded {loaded})."
        )

    def _populate_reports(self, *_args) -> None:
        self.report_list.clear()
        reports = self.hints.reports if self.hints else ()
        only_settings = self.settings_only.isChecked()
        for report in reports:
            if only_settings and not report.has_settings:
                continue
            item = QTreeWidgetItem(
                [
                    report_date(report),
                    _works_label(report),
                    report.proton,
                    report.device,
                    report_launch_text(report),
                ]
            )
            item.setData(0, REPORT_ROLE, report)
            item.setToolTip(4, report_launch_text(report))
            self.report_list.addTopLevelItem(item)
        for column in range(4):
            self.report_list.resizeColumnToContents(column)
        if self.report_list.topLevelItemCount():
            self.report_list.setCurrentItem(self.report_list.topLevelItem(0))
        else:
            self.details.clear()
            self.create_button.setEnabled(False)

    def selected_report(self) -> Report | None:
        item = self.report_list.currentItem()
        return item.data(0, REPORT_ROLE) if item else None

    def _report_changed(self, *_args) -> None:
        report = self.selected_report()
        self.create_button.setEnabled(report is not None)
        self.details.setPlainText(self.report_details(report) if report else "")

    def report_details(self, report: Report) -> str:
        lines = [
            f"{report_date(report)} · {_works_label(report)} · "
            f"{report.proton or 'Proton version not given'}",
        ]
        hardware = " · ".join(
            part for part in (report.device, report.gpu, report.os) if part
        )
        if hardware:
            lines.append(hardware)
        launch_text = report_launch_text(report)
        lines.extend(["", f"Launch options: {launch_text or 'none'}"])
        match = match_proton(report.proton, self.installations, self.names)
        lines.append("")
        lines.append("A profile from this report would get:")
        if match:
            closest = "" if match.exact else " (closest installed build)"
            lines.append(f"  • Proton: {match.installation.display_name}{closest}")
        elif report.proton:
            lines.append(
                f"  • Proton: launcher default ({report.proton} is not installed)"
            )
        parsed = parse_launch_options(launch_text)
        lines.extend(f"  • {item}" for item in parsed.applied)
        if parsed.not_applied or report.customizations:
            lines.append("")
            lines.append("Not applied:")
            lines.extend(f"  • {item}" for item in parsed.not_applied)
            lines.extend(
                f"  • The reporter also used {item}" for item in report.customizations
            )
        if report.notes:
            lines.extend(["", "Notes:", report.notes])
        return "\n".join(lines)

    def open_game_page(self) -> None:
        if not QDesktopServices.openUrl(QUrl(game_url(self.app_id))):
            self.status_label.setText("Could not open the ProtonDB page.")

    def create_profile(self) -> None:
        report = self.selected_report()
        if report is None:
            return
        name, ok = QInputDialog.getText(
            self,
            "New profile from report",
            "Profile name",
            text=suggested_profile_name(report),
        )
        if not ok or not name.strip():
            return
        self.chosen_report = report
        self.profile_name = name.strip()
        self.accept()
