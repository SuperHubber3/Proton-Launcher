# SPDX-License-Identifier: GPL-3.0-only
"""Startup notice for new Proton build releases (see :mod:`proton_updates`)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import QLabel, QSizePolicy, QStyle, QToolBar, QWidget

from .proton_builds import ReleaseClient
from .proton_updates import (
    LAST_CHECK_KEY,
    BuildUpdate,
    UpdateCheckResult,
    check_for_updates,
    describe_updates,
    dismiss,
    is_check_due,
    undismissed,
)

STARTUP_DELAY_MS = 4000

log = logging.getLogger(__name__)
# Tasks stay referenced until the GUI thread has handled their result, so
# their signal objects are never destroyed from a worker thread.
_ACTIVE_TASKS: set[_CheckTask] = set()


class _CheckSignals(QObject):
    finished = Signal(object)


class _CheckTask(QRunnable):
    def __init__(self, function: Callable[[], UpdateCheckResult]):
        super().__init__()
        self.function = function
        self.signals = _CheckSignals()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.function()
        except Exception as error:  # noqa: BLE001 - a notice must never crash
            log.info("Proton build update check failed: %s", error)
            result = UpdateCheckResult(completed=False, errors=[str(error)])
        self.signals.finished.emit(result)


class ProtonUpdateBanner(QToolBar):
    """A one-line strip naming new builds, with Show and Dismiss."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("Proton build updates", parent)
        self.setObjectName("protonUpdateBanner")
        self.setMovable(False)
        self.setFloatable(False)
        self.toggleViewAction().setVisible(False)
        icon = QLabel()
        icon.setPixmap(
            self.style().standardIcon(QStyle.SP_MessageBoxInformation).pixmap(16, 16)
        )
        self.label = QLabel()
        self.label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.addWidget(icon)
        self.addWidget(self.label)
        self.show_action = self.addAction("Show")
        self.show_action.setToolTip("Open Proton builds with the new release selected")
        self.dismiss_action = self.addAction("Dismiss")
        self.dismiss_action.setToolTip("Do not mention these versions again")
        self.hide()


class ProtonUpdateNotifier(QObject):
    """Run the throttled startup check and drive the banner.

    ``store`` is a :class:`~proton_launcher.profiles.ConfigStore` (anything
    with a ``settings`` dict and ``save(create_backup=...)``). ``steam_roots``
    returns the Steam roots to scan when the check starts.

    ``updatesFound`` carries the undismissed updates after a check that
    found some; ``showRequested`` carries them when the user clicks Show.
    """

    updatesFound = Signal(object)
    showRequested = Signal(object)

    def __init__(
        self,
        store: Any,
        steam_roots: Callable[[], list[Path]],
        parent: QObject | None = None,
        *,
        client_factory: Callable[[], ReleaseClient] = ReleaseClient,
        clock: Callable[[], float] = time.time,
        cpu_flags: frozenset[str] | None = None,
    ):
        super().__init__(parent)
        self.store = store
        self.steam_roots = steam_roots
        self.client_factory = client_factory
        self.clock = clock
        self.cpu_flags = cpu_flags
        self.updates: list[BuildUpdate] = []
        self._task: _CheckTask | None = None
        self.banner = ProtonUpdateBanner(
            parent if isinstance(parent, QWidget) else None
        )
        self.banner.show_action.triggered.connect(self.show_updates)
        self.banner.dismiss_action.triggered.connect(self.dismiss_updates)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.check_if_due)

    def schedule(self, delay_ms: int = STARTUP_DELAY_MS) -> None:
        """Run :meth:`check_if_due` once the window has settled."""
        self._timer.start(max(0, delay_ms))

    def is_busy(self) -> bool:
        return self._task is not None

    @Slot()
    def check_if_due(self) -> bool:
        """Start a background check when enabled and a day has passed."""
        if self._task is not None or not is_check_due(
            self.store.settings, self.clock()
        ):
            return False
        try:
            roots = list(self.steam_roots())
        except Exception as error:  # noqa: BLE001 - skip this check quietly
            log.info("Could not list Steam roots for the update check: %s", error)
            return False
        client_factory, flags = self.client_factory, self.cpu_flags

        def run() -> UpdateCheckResult:
            return check_for_updates(roots, client_factory(), flags)

        task = _CheckTask(run)
        task.signals.finished.connect(self._finished)
        self._task = task
        _ACTIVE_TASKS.add(task)
        QThreadPool.globalInstance().start(task)
        return True

    @Slot(object)
    def _finished(self, result: UpdateCheckResult) -> None:
        task, self._task = self._task, None
        if task is not None:
            QTimer.singleShot(0, lambda: _ACTIVE_TASKS.discard(task))
        for error in result.errors:
            log.info("Proton build update check: %s", error)
        if result.completed:
            self.store.settings[LAST_CHECK_KEY] = self.clock()
            self._save()
        updates = undismissed(result.updates, self.store.settings)
        self.updates = updates
        if not updates:
            self.banner.hide()
            return
        self.banner.label.setText(describe_updates(updates))
        self.banner.show()
        self.updatesFound.emit(updates)

    def _save(self) -> None:
        try:
            self.store.save(create_backup=False)
        except Exception as error:  # noqa: BLE001 - the notice still shows
            log.info("Could not save the update check settings: %s", error)

    @Slot()
    def show_updates(self) -> None:
        updates = list(self.updates)
        self.banner.hide()
        if updates:
            self.showRequested.emit(updates)

    @Slot()
    def dismiss_updates(self) -> None:
        if self.updates:
            dismiss(self.store.settings, self.updates)
            self._save()
        self.updates = []
        self.banner.hide()
