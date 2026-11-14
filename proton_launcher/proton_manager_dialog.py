# SPDX-License-Identifier: GPL-3.0-only
"""Dialog for installing and removing community Proton builds."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .proton_builds import (
    SOURCES,
    SOURCES_BY_ID,
    AlreadyInstalledError,
    BuildSource,
    BuildUsage,
    CompatToolUsage,
    InstallCancelled,
    InstalledBuild,
    InstallResult,
    InstallTarget,
    ProtonBuildError,
    Release,
    ReleaseAsset,
    ReleaseClient,
    ReleaseFeed,
    UpdatePlan,
    build_usage,
    default_variant,
    discover_targets,
    format_size,
    install_release,
    installed_build_for,
    list_installed,
    newest_release,
    plan_updates,
    read_compat_tool_usage,
    read_cpu_flags,
    remove_build,
    select_asset,
    supports_x86_64_v3,
)

RELEASES_SHOWN = 10
RESTART_NOTE = "Restart Steam after installing or removing builds so it sees them."
_ROLE = Qt.ItemDataRole.UserRole
# Tasks stay referenced until the GUI thread has handled their result, so
# their signal objects are never destroyed from a worker thread.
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


class ProtonManagerDialog(QDialog):
    """List, install, update, and remove Proton builds for Steam.

    ``buildsChanged`` is emitted after every successful install or removal,
    and ``changed`` stays True afterwards, so the caller can rescan its
    Proton installations.
    """

    buildsChanged = Signal()

    def __init__(
        self,
        steam_roots: Iterable[Path] | None = None,
        parent: QWidget | None = None,
        client: ReleaseClient | None = None,
        cpu_flags: Iterable[str] | None = None,
        targets: list[InstallTarget] | None = None,
        auto_refresh: bool = True,
    ):
        super().__init__(parent)
        self.setWindowTitle("Proton builds")
        self.resize(780, 560)
        self.client = client or ReleaseClient()
        self.changed = False
        self.targets = targets if targets is not None else discover_targets(steam_roots)
        self.feeds: dict[str, ReleaseFeed] = {}
        self.feed_errors: dict[str, str] = {}
        self.builds: list[InstalledBuild] = []
        self.usage = CompatToolUsage()
        self._task: _Task | None = None
        self._task_label = ""
        self._on_task_done: Callable[[Any], None] | None = None

        flags = read_cpu_flags() if cpu_flags is None else frozenset(cpu_flags)
        self.has_x86_64_v3 = supports_x86_64_v3(flags)
        self.variants = {
            source.id: default_variant(source, flags).id
            for source in SOURCES
            if len(source.variants) > 1
        }

        self.target_combo = QComboBox()
        for target in self.targets:
            self.target_combo.addItem(target.label, str(target.steam_root))
        self.target_combo.currentIndexChanged.connect(self._rescan_installed)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setToolTip("Check GitHub for new releases")
        self.refresh_button.clicked.connect(lambda: self.refresh(force=True))
        target_row = QHBoxLayout()
        target_row.addWidget(QLabel("Steam install"))
        target_row.addWidget(self.target_combo, 1)
        target_row.addWidget(self.refresh_button)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._available_tab(), "Available")
        self.tabs.addTab(self._installed_tab(), "Installed")
        self.tabs.currentChanged.connect(self._update_buttons)

        self.install_button = QPushButton("Install")
        self.install_button.clicked.connect(self.install_selected)
        self.update_button = QPushButton("Update")
        self.update_button.setToolTip(
            "Install the newest release of every build type that is already "
            "installed"
        )
        self.update_button.clicked.connect(self.update_all)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self.remove_selected)
        action_row = QHBoxLayout()
        action_row.addStretch(1)
        for button in (self.install_button, self.update_button, self.remove_button):
            action_row.addWidget(button)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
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
        note = QLabel(RESTART_NOTE)
        note.setWordWrap(True)
        note.setEnabled(False)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(target_row)
        layout.addWidget(self.tabs, 1)
        layout.addLayout(action_row)
        layout.addWidget(self.status_label)
        layout.addWidget(self.progress_row)
        layout.addWidget(note)
        layout.addWidget(buttons)

        if not self.targets:
            self.status_label.setText(
                "No Steam installation was found, so builds cannot be installed."
            )
        self._rescan_installed()
        if auto_refresh:
            self.refresh(force=False)

    # ------------------------------------------------------------------ UI

    def _available_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.variant_combo = QComboBox()
        cachyos = SOURCES_BY_ID["proton-cachyos"]
        for variant in cachyos.variants:
            label = variant.label
            if variant.requires_x86_64_v3 and self.has_x86_64_v3:
                label += " (supported by this CPU)"
            elif variant.requires_x86_64_v3:
                label += " (not supported by this CPU)"
            self.variant_combo.addItem(label, variant.id)
        self.variant_combo.setCurrentIndex(
            max(0, self.variant_combo.findData(self.variants.get(cachyos.id)))
        )
        self.variant_combo.currentIndexChanged.connect(self._variant_changed)
        variant_row = QHBoxLayout()
        variant_row.addWidget(QLabel(f"{cachyos.name} variant"))
        variant_row.addWidget(self.variant_combo)
        variant_row.addStretch(1)
        layout.addLayout(variant_row)

        self.release_tree = QTreeWidget()
        self.release_tree.setHeaderLabels(["Version", "Published", "Size", "Status"])
        self.release_tree.setRootIsDecorated(True)
        self.release_tree.setUniformRowHeights(True)
        header = self.release_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.release_tree.itemSelectionChanged.connect(self._update_buttons)
        self.release_tree.itemDoubleClicked.connect(lambda *_: self.install_selected())
        layout.addWidget(self.release_tree)
        return tab

    def _installed_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.installed_tree = QTreeWidget()
        self.installed_tree.setHeaderLabels(["Name", "Type", "Version", "Usage"])
        self.installed_tree.setRootIsDecorated(False)
        self.installed_tree.setUniformRowHeights(True)
        header = self.installed_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.installed_tree.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.installed_tree)
        return tab

    def current_target(self) -> InstallTarget | None:
        index = self.target_combo.currentIndex()
        return self.targets[index] if 0 <= index < len(self.targets) else None

    def is_busy(self) -> bool:
        return self._task is not None

    @Slot()
    def _rescan_installed(self, *_args) -> None:
        target = self.current_target()
        self.builds = list_installed(target) if target else []
        self.usage = (
            read_compat_tool_usage(target.steam_root) if target else CompatToolUsage()
        )
        self._populate_installed()
        self._populate_available()

    def _usage(self, build: InstalledBuild) -> BuildUsage:
        return build_usage(build, self.usage)

    def _populate_installed(self) -> None:
        selected = self._selected_installed_path()
        self.installed_tree.clear()
        for build in self.builds:
            item = QTreeWidgetItem(
                [
                    build.display_name,
                    build.source_name,
                    build.version,
                    self._usage(build).label,
                ]
            )
            item.setData(0, _ROLE, str(build.path))
            item.setToolTip(0, str(build.path))
            self.installed_tree.addTopLevelItem(item)
            if selected == build.path:
                item.setSelected(True)
        if not self.builds:
            item = QTreeWidgetItem(["No builds are installed in this Steam install"])
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.installed_tree.addTopLevelItem(item)
        self._update_buttons()

    def _release_status(
        self, source: BuildSource, release: Release, newest: Release | None
    ) -> str:
        installed = installed_build_for(source, release, self.builds)
        parts = []
        if newest is not None and release.tag == newest.tag:
            parts.append("Newest")
        parts.append("Installed" if installed else "Not installed")
        if release.prerelease:
            parts.append("pre-release")
        return ", ".join(parts)

    def _source_summary(self, source: BuildSource, newest: Release | None) -> str:
        if source.id in self.feed_errors:
            return self.feed_errors[source.id]
        if source.id not in self.feeds:
            return "Loading…" if self.is_busy() else "Not loaded"
        if newest is None:
            return "No installable release"
        if installed_build_for(source, newest, self.builds):
            return "Newest installed"
        if any(build.source_id == source.id for build in self.builds):
            return f"Update available: {newest.tag}"
        return ""

    def _populate_available(self) -> None:
        selected = self._selected_release_key()
        self.release_tree.clear()
        for source in SOURCES:
            variant = self.variants.get(source.id)
            feed = self.feeds.get(source.id)
            releases = list(feed.releases if feed else ())[:RELEASES_SHOWN]
            newest = newest_release(source, releases, variant)
            top = QTreeWidgetItem(
                [source.name, "", "", self._source_summary(source, newest)]
            )
            top.setToolTip(0, f"{source.description}\ngithub.com/{source.repository}")
            if feed and feed.warning:
                top.setToolTip(3, feed.warning)
            top.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.release_tree.addTopLevelItem(top)
            for release in releases:
                asset = select_asset(source, release, variant)
                item = QTreeWidgetItem(
                    [
                        release.tag,
                        release.published_date,
                        format_size(asset.size) if asset else "",
                        (
                            self._release_status(source, release, newest)
                            if asset
                            else "No x86-64 download"
                        ),
                    ]
                )
                item.setData(0, _ROLE, (source.id, release.tag))
                if release.name and release.name != release.tag:
                    item.setToolTip(0, release.name)
                if asset:
                    item.setToolTip(2, asset.name)
                else:
                    item.setFlags(Qt.ItemFlag.NoItemFlags)
                top.addChild(item)
                if selected == (source.id, release.tag):
                    item.setSelected(True)
            top.setExpanded(True)
        self._update_buttons()

    @Slot()
    def _variant_changed(self, *_args) -> None:
        self.variants["proton-cachyos"] = self.variant_combo.currentData()
        self._populate_available()

    def _selected_release_key(self) -> tuple[str, str] | None:
        items = self.release_tree.selectedItems()
        value = items[0].data(0, _ROLE) if items else None
        return tuple(value) if isinstance(value, list | tuple) else None

    def _selected_release(
        self,
    ) -> tuple[BuildSource, Release, ReleaseAsset] | None:
        key = self._selected_release_key()
        if not key:
            return None
        source = SOURCES_BY_ID[key[0]]
        feed = self.feeds.get(source.id)
        release = next(
            (item for item in (feed.releases if feed else ()) if item.tag == key[1]),
            None,
        )
        if release is None:
            return None
        asset = select_asset(source, release, self.variants.get(source.id))
        return (source, release, asset) if asset else None

    def _selected_installed_path(self) -> Path | None:
        items = self.installed_tree.selectedItems()
        value = items[0].data(0, _ROLE) if items else None
        return Path(value) if value else None

    def _selected_build(self) -> InstalledBuild | None:
        if self.tabs.currentIndex() == 1:
            path = self._selected_installed_path()
            return next((item for item in self.builds if item.path == path), None)
        selection = self._selected_release()
        if selection is None:
            return None
        return installed_build_for(selection[0], selection[1], self.builds)

    def _update_plans(self) -> list[UpdatePlan]:
        return plan_updates(self.builds, self.feeds, self.variants)

    @Slot()
    def _update_buttons(self, *_args) -> None:
        idle = not self.is_busy()
        has_target = self.current_target() is not None
        selection = self._selected_release() if self.tabs.currentIndex() == 0 else None
        installable = bool(
            selection
            and not installed_build_for(selection[0], selection[1], self.builds)
        )
        build = self._selected_build()
        self.install_button.setEnabled(idle and has_target and installable)
        self.remove_button.setEnabled(idle and build is not None)
        self.update_button.setEnabled(
            idle and has_target and bool(self._update_plans())
        )
        self.refresh_button.setEnabled(idle)
        self.target_combo.setEnabled(idle)
        self.variant_combo.setEnabled(idle)

    # --------------------------------------------------------------- tasks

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
        self._update_buttons()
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
        self._update_buttons()
        return callback

    @Slot()
    def cancel_task(self) -> None:
        if self._task is not None:
            self._task.cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.progress.setFormat("Cancelling…")

    @Slot(str, object, object)
    def _task_progress(self, stage: str, done: int, total: int) -> None:
        verb = {
            "download": "Downloading",
            "verify": "Verifying",
            "extract": "Extracting",
        }.get(stage, stage)
        name = self._task_label.split(" ", 1)[-1]
        if total and total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(done * 1000 / total))
            if stage == "download":
                self.progress.setFormat(
                    f"{verb} {name}: {format_size(done) or '0 B'} of "
                    f"{format_size(total)}"
                )
            else:
                self.progress.setFormat(f"{verb} {name}: %p%")
        else:
            self.progress.setRange(0, 0)
            self.progress.setFormat(f"{verb} {name}")

    @Slot(object)
    def _task_finished(self, result: Any) -> None:
        callback = self._end_task()
        if callback:
            callback(result)

    @Slot(str)
    def _task_failed(self, message: str) -> None:
        self._end_task()
        self.status_label.setText(message)
        if self.isVisible():
            QMessageBox.warning(self, "Proton builds", message)

    @Slot()
    def _task_cancelled(self) -> None:
        self._end_task()
        self.status_label.setText("Cancelled.")
        self._rescan_installed()

    def done(self, result: int) -> None:
        self.cancel_task()
        super().done(result)

    def _mark_changed(self) -> None:
        self.changed = True
        self.buildsChanged.emit()

    # ------------------------------------------------------------- actions

    def refresh(self, force: bool = True) -> None:
        """Reload release lists in the background."""
        if self.is_busy():
            return
        client = self.client

        def fetch(_progress, cancelled):
            feeds: dict[str, ReleaseFeed] = {}
            errors: dict[str, str] = {}
            for source in SOURCES:
                if cancelled():
                    raise InstallCancelled("Cancelled")
                try:
                    feeds[source.id] = client.fetch_releases(source, force=force)
                except ProtonBuildError as error:
                    errors[source.id] = str(error)
            return feeds, errors

        self._start_task("Checking for releases", fetch, self._releases_loaded)
        self._populate_available()

    def _releases_loaded(self, result: tuple[dict, dict]) -> None:
        feeds, errors = result
        self.feeds.update(feeds)
        self.feed_errors = errors
        for source_id in feeds:
            self.feed_errors.pop(source_id, None)
        self._populate_available()
        warnings = [feed.warning for feed in feeds.values() if feed.warning]
        problems = list(dict.fromkeys([*errors.values(), *warnings]))
        if problems:
            self.status_label.setText(problems[0])
        else:
            plans = self._update_plans()
            self.status_label.setText(
                "Updates available: "
                + ", ".join(plan.release.tag for plan in plans)
                + ". Click Update to install them."
                if plans
                else "Release list loaded."
            )

    @Slot()
    def install_selected(self) -> None:
        target = self.current_target()
        selection = self._selected_release()
        if self.is_busy() or target is None or selection is None:
            return
        source, release, asset = selection
        if installed_build_for(source, release, self.builds):
            self.status_label.setText(f"{release.tag} is already installed.")
            return
        client = self.client

        def install(progress, cancelled):
            return install_release(
                target, source, release, asset, client, progress, cancelled
            )

        self._start_task(f"Installing {release.tag}", install, self._installed)

    def _installed(self, result: InstallResult) -> None:
        verified = (
            "verified by " + " and ".join(result.verified_by)
            if result.verified_by
            else "no checksum was published"
        )
        self.status_label.setText(
            f"Installed {result.path.name} ({verified}). Restart Steam to use it."
        )
        self._mark_changed()
        self._rescan_installed()

    @Slot()
    def update_all(self) -> None:
        target = self.current_target()
        plans = self._update_plans()
        if self.is_busy() or target is None:
            return
        if not plans:
            self.status_label.setText("Every installed build type is up to date.")
            return
        client = self.client

        def update(progress, cancelled):
            installed: list[InstallResult] = []
            problems: list[str] = []
            for plan in plans:
                if cancelled():
                    break
                try:
                    installed.append(
                        install_release(
                            target,
                            plan.source,
                            plan.release,
                            plan.asset,
                            client,
                            progress,
                            cancelled,
                        )
                    )
                except AlreadyInstalledError:
                    continue
                except InstallCancelled:
                    break
                except ProtonBuildError as error:
                    problems.append(f"{plan.release.tag}: {error}")
            return installed, problems

        names = ", ".join(plan.release.tag for plan in plans)
        self._start_task(f"Updating {names}", update, self._updated)

    def _updated(self, result: tuple[list[InstallResult], list[str]]) -> None:
        installed, problems = result
        messages = []
        if installed:
            names = ", ".join(item.path.name for item in installed)
            messages.append(f"Installed {names}. Restart Steam to use them.")
            self._mark_changed()
        if problems:
            messages.append("Some updates failed:\n" + "\n".join(problems))
        self.status_label.setText("\n".join(messages) or "Nothing was installed.")
        self._rescan_installed()
        if problems and self.isVisible():
            QMessageBox.warning(self, "Proton builds", "\n".join(problems))

    def _confirm_remove(self, build: InstalledBuild) -> bool:
        usage = self._usage(build)
        if usage.in_use:
            details = []
            if usage.is_default:
                details.append("it is Steam's default compatibility tool")
            if usage.app_count:
                noun = "game uses" if usage.app_count == 1 else "games use"
                details.append(f"{usage.app_count} {noun} it")
            text = (
                f"{build.display_name} is in use: {' and '.join(details)}. "
                "Steam falls back to another tool for those games after you "
                "remove it.\n\nRemove it anyway?"
            )
            icon = QMessageBox.Icon.Warning
        else:
            text = f"Remove {build.display_name}?\n\nThis deletes {build.path}."
            icon = QMessageBox.Icon.Question
        box = QMessageBox(
            icon,
            "Remove Proton build",
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Yes

    @Slot()
    def remove_selected(self) -> None:
        target = self.current_target()
        build = self._selected_build()
        if self.is_busy() or target is None or build is None:
            return
        if not self._confirm_remove(build):
            return

        def remove(_progress, _cancelled):
            remove_build(target, build.path)
            return build

        self._start_task(f"Removing {build.display_name}", remove, self._removed)

    def _removed(self, build: InstalledBuild) -> None:
        self.status_label.setText(
            f"Removed {build.display_name}. Restart Steam to update its tool list."
        )
        self._mark_changed()
        self._rescan_installed()
