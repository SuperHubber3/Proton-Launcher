# SPDX-License-Identifier: GPL-3.0-only
"""Dialog that installs a mod manager into a game's prefix and adds a profile."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .mod_managers import (
    MANAGERS,
    MANAGERS_BY_ID,
    DownloadedInstaller,
    InstallResult,
    ModManager,
    ModManagerError,
    add_manager_profile,
    build_installer_spec,
    cleanup_installer,
    detect_installed,
    download_installer,
    drive_c,
    fetch_latest,
    finish_installer,
    install_archive,
    make_client,
    plan_install,
    prefix_in_use,
    windows_path,
)
from .models import GameEntry, LaunchProfile, LaunchSpec
from .proton_builds import (
    InstallCancelled,
    ProtonBuildError,
    Release,
    ReleaseAsset,
    ReleaseClient,
    format_size,
)
from .sessions import SessionRecord

INSTALLER_POLL_SECONDS = 1.0
_ACTIVE_TASKS: set[_Task] = set()


class _TaskSignals(QObject):
    progress = Signal(str, object, object)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()


class _Task(QRunnable):
    """Run one blocking function on the global thread pool."""

    def __init__(self, function: Callable[[Callable, Callable[[], bool]], Any]):
        super().__init__()
        self.function = function
        self.signals = _TaskSignals()
        self.cancel_event = threading.Event()
        self.setAutoDelete(False)

    def _progress(self, stage: str, done: int, total: int) -> None:
        self.signals.progress.emit(stage, done, total)

    def run(self) -> None:
        try:
            result = self.function(self._progress, self.cancel_event.is_set)
        except InstallCancelled:
            self.signals.cancelled.emit()
        except ProtonBuildError as error:
            self.signals.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001 - never let a worker crash
            self.signals.failed.emit(f"Unexpected error: {error}")
        else:
            self.signals.finished.emit(result)


class ModManagerDialog(QDialog):
    """Install or update Mod Organizer 2 or Vortex and create its profile.

    ``existing_profiles`` returns the game's stored profiles and
    ``save_profile`` stores a new one. ``active_prefixes`` lists the prefixes
    of running sessions; it is called on a worker thread. ``start_installer``
    starts a launch spec as a tool session and returns its record;
    ``session_active`` and ``stop_session`` are called on a worker thread
    while the installer runs.

    After ``exec()``, ``profile`` holds the mod manager's profile (created or
    already present), or None.
    """

    def __init__(
        self,
        game: GameEntry,
        base_profile: LaunchProfile,
        proton_path: str,
        prefix: Path,
        parent: QWidget | None = None,
        *,
        existing_profiles: Callable[[], list[LaunchProfile]],
        save_profile: Callable[[LaunchProfile], None],
        active_prefixes: Callable[[], list[str]],
        start_installer: Callable[[LaunchSpec, str], SessionRecord],
        session_active: Callable[[SessionRecord], bool],
        stop_session: Callable[[SessionRecord], None],
        client: ReleaseClient | None = None,
        extractor: str | None = None,
        auto_refresh: bool = True,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Set up mod manager for {game.name}")
        self.resize(560, 0)
        self.game = game
        self.base_profile = base_profile
        self.proton_path = proton_path
        self.prefix = prefix
        self.existing_profiles = existing_profiles
        self.save_profile = save_profile
        self.active_prefixes = active_prefixes
        self.start_installer = start_installer
        self.session_active = session_active
        self.stop_session = stop_session
        self.client = client or make_client()
        self.extractor = extractor
        self.latest: dict[str, tuple[Release, ReleaseAsset]] = {}
        self.latest_errors: dict[str, str] = {}
        self.profile: LaunchProfile | None = None
        self._task: _Task | None = None
        self._task_label = ""
        self._on_task_done: Callable[[Any], None] | None = None
        self._pending_close: int | None = None

        self.manager_combo = QComboBox()
        for manager in MANAGERS:
            self.manager_combo.addItem(manager.name, manager.id)
        self.manager_combo.currentIndexChanged.connect(self._update_state)
        self.description_label = QLabel()
        self.description_label.setWordWrap(True)
        self.installed_label = QLabel()
        self.installed_label.setWordWrap(True)
        self.installed_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.latest_label = QLabel()
        self.latest_label.setWordWrap(True)
        form = QFormLayout()
        form.addRow("Mod manager", self.manager_combo)
        form.addRow("", self.description_label)
        form.addRow("Installed", self.installed_label)
        form.addRow("Latest release", self.latest_label)
        prefix_label = QLabel(str(prefix))
        prefix_label.setWordWrap(True)
        prefix_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form.addRow("Prefix", prefix_label)

        self.install_button = QPushButton("Install")
        self.install_button.clicked.connect(self.install)
        self.profile_button = QPushButton("Create profile")
        self.profile_button.setToolTip(
            "Add a launch profile for the installed mod manager without "
            "downloading anything"
        )
        self.profile_button.clicked.connect(self.create_profile_only)
        action_row = QHBoxLayout()
        action_row.addStretch(1)
        action_row.addWidget(self.profile_button)
        action_row.addWidget(self.install_button)

        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel_task)
        self.progress_row = QWidget()
        progress_layout = QHBoxLayout(self.progress_row)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.addWidget(self.progress, 1)
        progress_layout.addWidget(self.cancel_button)
        self.progress_row.hide()

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(action_row)
        layout.addWidget(self.progress_row)
        layout.addWidget(self.status_label)
        layout.addWidget(buttons)

        self._update_state()
        if auto_refresh:
            QTimer.singleShot(0, self.refresh)

    # ----------------------------------------------------------------- state

    def current_manager(self) -> ModManager:
        return MANAGERS_BY_ID[str(self.manager_combo.currentData())]

    def is_busy(self) -> bool:
        return self._task is not None

    @Slot()
    def _update_state(self, *_args) -> None:
        manager = self.current_manager()
        self.description_label.setText(manager.description)
        installed = detect_installed(manager, self.prefix)
        if installed:
            try:
                where = windows_path(drive_c(self.prefix), installed.directory)
            except ValueError:
                where = str(installed.directory)
            version = installed.version or "version unknown"
            self.installed_label.setText(f"{where} ({version})")
        else:
            self.installed_label.setText("Not installed in this prefix")
        latest = self.latest.get(manager.id)
        if latest:
            release, asset = latest
            size = format_size(asset.size)
            self.latest_label.setText(
                f"{release.tag} ({release.published_date})"
                + (f", {size}" if size else "")
            )
        elif manager.id in self.latest_errors:
            self.latest_label.setText(self.latest_errors[manager.id])
        else:
            self.latest_label.setText("Checking GitHub…" if self.is_busy() else "")
        if not installed:
            self.install_button.setText("Install")
        elif latest and latest[0].tag == installed.version:
            self.install_button.setText("Reinstall")
        else:
            self.install_button.setText("Update")
        idle = not self.is_busy()
        self.install_button.setEnabled(idle)
        self.profile_button.setEnabled(idle and installed is not None)
        self.manager_combo.setEnabled(idle)

    # ----------------------------------------------------------------- tasks

    def _start_task(
        self,
        label: str,
        function: Callable[[Callable, Callable[[], bool]], Any],
        on_done: Callable[[Any], None],
    ) -> None:
        task = _Task(function)
        task.signals.progress.connect(self._task_progress)
        task.signals.finished.connect(self._task_finished)
        task.signals.failed.connect(self._task_failed)
        task.signals.cancelled.connect(self._task_cancelled)
        self._task = task
        self._task_label = label
        self._on_task_done = on_done
        self.status_label.setText(label)
        self.progress.setRange(0, 0)
        self.progress.setFormat(label)
        self.cancel_button.setEnabled(True)
        self.progress_row.show()
        self._update_state()
        _ACTIVE_TASKS.add(task)
        QThreadPool.globalInstance().start(task)

    def _end_task(self) -> Callable[[Any], None] | None:
        callback = self._on_task_done
        task = self._task
        if task is not None:
            QTimer.singleShot(0, lambda: _ACTIVE_TASKS.discard(task))
        self._task = None
        self._on_task_done = None
        self.progress_row.hide()
        self._update_state()
        return callback

    @Slot()
    def cancel_task(self) -> None:
        if self._task is not None and self.cancel_button.isEnabled():
            self._task.cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.progress.setFormat("Cancelling…")

    @Slot(str, object, object)
    def _task_progress(self, stage: str, done: int, total: int) -> None:
        verb = {
            "download": "Downloading",
            "verify": "Verifying",
            "extract": "Extracting",
            "install": "Running the installer",
        }.get(stage, stage)
        if total and total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(done * 1000 / total))
            if stage == "download":
                self.progress.setFormat(
                    f"{verb}: {format_size(done) or '0 B'} of {format_size(total)}"
                )
            else:
                self.progress.setFormat(f"{verb}: %p%")
        else:
            self.progress.setRange(0, 0)
            self.progress.setFormat(f"{verb}…")

    @Slot(object)
    def _task_finished(self, result: Any) -> None:
        callback = self._end_task()
        if callback:
            callback(result)
        self._close_if_pending()

    @Slot(str)
    def _task_failed(self, message: str) -> None:
        self._end_task()
        self.status_label.setText(message)
        if self._can_show_messages():
            QMessageBox.warning(self, "Set up mod manager", message)
        self._close_if_pending()

    @Slot()
    def _task_cancelled(self) -> None:
        self._end_task()
        self.status_label.setText("Cancelled.")
        self._close_if_pending()

    def _can_show_messages(self) -> bool:
        return self.isVisible() and self._pending_close is None

    def done(self, result: int) -> None:
        """Close now, or once the running task has ended."""
        if self.is_busy():
            if self._pending_close is None:
                self._pending_close = result
                self.cancel_task()
                self.status_label.setText(
                    f"Closing when this stops: {self._task_label}"
                )
            return
        super().done(result)

    def _close_if_pending(self) -> None:
        if self._pending_close is not None and not self.is_busy():
            result, self._pending_close = self._pending_close, None
            super().done(result)

    # --------------------------------------------------------------- actions

    def refresh(self, force: bool = False) -> None:
        """Look up the newest release of every mod manager."""
        if self.is_busy():
            return
        client = self.client

        def fetch(_progress, cancelled):
            found: dict[str, tuple[Release, ReleaseAsset]] = {}
            errors: dict[str, str] = {}
            for manager in MANAGERS:
                if cancelled():
                    raise InstallCancelled("Cancelled")
                try:
                    found[manager.id] = fetch_latest(manager, client, force)
                except ProtonBuildError as error:
                    errors[manager.id] = str(error)
            return found, errors

        self._start_task("Checking GitHub for releases…", fetch, self._refreshed)

    def _refreshed(self, result: tuple[dict, dict]) -> None:
        found, errors = result
        self.latest.update(found)
        self.latest_errors = errors
        self.status_label.setText("")
        self._update_state()

    def _check_prefix_idle(self) -> None:
        if prefix_in_use(self.active_prefixes(), self.prefix):
            raise ModManagerError(
                "A game or tool is running in this prefix. Stop it before "
                "installing a mod manager."
            )

    def install(self) -> None:
        if self.is_busy():
            return
        manager = self.current_manager()
        latest = self.latest.get(manager.id)
        client = self.client
        prefix = self.prefix
        extractor = self.extractor

        def run(progress, cancelled):
            self._check_prefix_idle()
            release, asset = latest or fetch_latest(manager, client)
            installed = detect_installed(manager, prefix)
            plan = plan_install(manager, prefix, release, asset, installed)
            if manager.method == "archive":
                return install_archive(plan, client, progress, cancelled, extractor)
            return download_installer(plan, client, progress, cancelled)

        self._start_task(f"Installing {manager.name}…", run, self._installed_step)

    def _installed_step(self, result: InstallResult | DownloadedInstaller) -> None:
        if isinstance(result, DownloadedInstaller):
            self._run_installer(result)
        else:
            self._finish(result)

    def _run_installer(self, download: DownloadedInstaller) -> None:
        manager = download.plan.manager
        try:
            spec = build_installer_spec(self.game, self.proton_path, download)
            record = self.start_installer(spec, f"{manager.name} installer")
        except (ProtonBuildError, ValueError, OSError) as error:
            cleanup_installer(download)
            self._task_failed(f"Could not start the {manager.name} installer: {error}")
            return
        session_active = self.session_active
        stop_session = self.stop_session

        def wait(progress, cancelled):
            try:
                progress("install", 0, 0)
                while session_active(record):
                    if cancelled():
                        stop_session(record)
                        raise InstallCancelled("The installer was stopped")
                    time.sleep(INSTALLER_POLL_SECONDS)
                return finish_installer(download)
            finally:
                cleanup_installer(download)

        self._start_task(
            f"Running the {manager.name} installer. This can take several "
            "minutes; its output appears in the console.",
            wait,
            self._finish,
        )

    def _finish(self, result: InstallResult) -> None:
        manager = self.current_manager()
        verb = "Updated" if result.updated else "Installed"
        notes = [f"{verb} {manager.name}: {result.executable}"]
        if result.verified_by:
            notes.append("Verified by " + ", ".join(result.verified_by) + ".")
        else:
            notes.append("The release publishes no checksum, so it was not verified.")
        self._create_profile(manager, result.executable, notes)

    def create_profile_only(self) -> None:
        manager = self.current_manager()
        installed = detect_installed(manager, self.prefix)
        if installed is None:
            self.status_label.setText(f"{manager.name} is not installed")
            return
        self._create_profile(manager, installed.executable, [])

    def _create_profile(
        self, manager: ModManager, executable: Path, notes: list[str]
    ) -> None:
        try:
            outcome = add_manager_profile(
                self.existing_profiles(),
                self.game,
                self.base_profile,
                manager,
                executable,
            )
            if outcome.created:
                self.save_profile(outcome.profile)
        except (ProtonBuildError, ValueError, OSError) as error:
            message = f"Could not create the profile: {error}"
            self.status_label.setText("\n".join([*notes, message]))
            if self._can_show_messages():
                QMessageBox.warning(self, "Set up mod manager", message)
            return
        self.profile = outcome.profile
        text = "\n".join([*notes, *outcome.messages])
        self.status_label.setText(text)
        self._update_state()
        if self._can_show_messages():
            QMessageBox.information(self, "Set up mod manager", text)
