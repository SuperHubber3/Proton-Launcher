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
    list_system_builds,
    newest_release,
    plan_updates,
    read_compat_tool_usage,
    read_cpu_flags,
    remove_build,
    select_asset,
    supports_x86_64_v3,
    sweep_stale_temp_files,
)
from .proton_updates import BuildUpdate

RELEASES_SHOWN = 10
RESTART_NOTE = "Restart Steam after installing or removing builds so it sees them."
_ROLE = Qt.ItemDataRole.UserRole
SYSTEM_BUILD_NOTE = (
    "Installed by your system's package manager. Update or remove it there "
    "(for example with pacman); Proton Launcher leaves it alone."
)
# Tasks stay referenced until the GUI thread has handled their result, so
# their signal objects are never destroyed from a worker thread.
_ACTIVE_TASKS: set[_Task] = set()

UsageProvider = Callable[[Path], list[str]]
"""Called with an installed build's directory, such as
``~/.steam/root/compatibilitytools.d/GE-Proton10-1`` (as listed, not resolved).
Returns human-readable descriptions, one per use."""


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
    Proton installations. Closing the dialog while a task runs cancels it if
    it can be cancelled and closes once the task has ended, so ``exec()``
    returns only after every change has finished and ``changed`` is final.

    ``usage_provider`` lists Proton Launcher's own uses of a build, such as
    "Profile 'Default' of Elden Ring"; they are shown when removing it.
    ``running_provider`` lists running games or tools that use a build, such
    as "Elden Ring is running"; a build with any is not removed. Both take the
    build's directory (see ``UsageProvider``).

    ``highlight`` lists new releases to point out, from the startup update
    notice: the Available tab opens on them, Proton-CachyOS switches to the
    update's variant, and the first one is selected once releases load.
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
        *,
        usage_provider: UsageProvider | None = None,
        running_provider: UsageProvider | None = None,
        highlight: Iterable[BuildUpdate] | None = None,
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
        self._pending_close: int | None = None
        self.usage_provider = usage_provider
        self.running_provider = running_provider

        flags = read_cpu_flags() if cpu_flags is None else frozenset(cpu_flags)
        self.has_x86_64_v3 = supports_x86_64_v3(flags)
        self.variants = {
            source.id: default_variant(source, flags).id
            for source in SOURCES
            if len(source.variants) > 1
        }
        self.highlight: list[BuildUpdate] = list(highlight or ())
        for update in self.highlight:
            source = SOURCES_BY_ID.get(update.source_id)
            if (
                source is not None
                and source.id in self.variants
                and any(variant.id == update.variant_id for variant in source.variants)
            ):
                self.variants[source.id] = update.variant_id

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
        self.builds = [
            *(list_installed(target) if target else []),
            *list_system_builds(),
        ]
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
                    (
                        f"{build.source_name} (system package)"
                        if build.system
                        else build.source_name
                    ),
                    build.version,
                    self._usage(build).label,
                ]
            )
            item.setData(0, _ROLE, str(build.path))
            tooltip = str(build.path)
            if build.system:
                tooltip += "\n" + SYSTEM_BUILD_NOTE
            for column in range(item.columnCount()):
                item.setToolTip(column, tooltip)
            self.installed_tree.addTopLevelItem(item)
            if selected == build.path:
                item.setSelected(True)
        if not self.builds:
            item = QTreeWidgetItem(["No builds are installed in this Steam install"])
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.installed_tree.addTopLevelItem(item)
        self._update_buttons()

    def _release_status(
        self,
        source: BuildSource,
        release: Release,
        newest: Release | None,
        asset: ReleaseAsset,
    ) -> str:
        installed = installed_build_for(source, release, self.builds, asset)
        parts = []
        if newest is not None and release.tag == newest.tag:
            parts.append("Newest")
        if installed is None:
            parts.append("Not installed")
        else:
            parts.append(
                "Installed (system package)" if installed.system else "Installed"
            )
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
        asset = select_asset(source, newest, self.variants.get(source.id))
        if installed_build_for(source, newest, self.builds, asset):
            return "Newest installed"
        if any(
            build.source_id == source.id and not build.system for build in self.builds
        ):
            return f"Update available: {newest.tag}"
        if any(build.source_id == source.id and build.system for build in self.builds):
            return "System package installed; update it with your package manager"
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
                            self._release_status(source, release, newest, asset)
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
        return installed_build_for(*selection[:2], self.builds, selection[2])

    def _update_plans(self) -> list[UpdatePlan]:
        return plan_updates(self.builds, self.feeds, self.variants)

    @Slot()
    def _update_buttons(self, *_args) -> None:
        idle = not self.is_busy()
        has_target = self.current_target() is not None
        selection = self._selected_release() if self.tabs.currentIndex() == 0 else None
        installable = bool(
            selection
            and not installed_build_for(*selection[:2], self.builds, selection[2])
        )
        build = self._selected_build()
        self.install_button.setEnabled(idle and has_target and installable)
        self.remove_button.setEnabled(idle and build is not None and not build.system)
        self.remove_button.setToolTip(
            SYSTEM_BUILD_NOTE if build is not None and build.system else ""
        )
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
        cancellable: bool = True,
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
        self.cancel_button.setEnabled(cancellable)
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
        self._close_if_pending()

    @Slot(str)
    def _task_failed(self, message: str) -> None:
        self._end_task()
        self.status_label.setText(message)
        if self._can_show_messages():
            QMessageBox.warning(self, "Proton builds", message)
        self._close_if_pending()

    @Slot()
    def _task_cancelled(self) -> None:
        self._end_task()
        self.status_label.setText("Cancelled.")
        self._rescan_installed()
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
                    f"Closing when this finishes: {self._task_label}…"
                )
            return
        super().done(result)

    def _close_if_pending(self) -> None:
        if self._pending_close is not None and not self.is_busy():
            result, self._pending_close = self._pending_close, None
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

        tools_dirs = [target.tools_dir for target in self.targets]

        def fetch(_progress, cancelled):
            for tools_dir in tools_dirs:
                sweep_stale_temp_files(tools_dir)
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
        self._select_highlight()

    def _select_highlight(self) -> None:
        """Select the first highlighted release that is listed, once."""
        for update in self.highlight:
            for index in range(self.release_tree.topLevelItemCount()):
                top = self.release_tree.topLevelItem(index)
                for child in range(top.childCount()):
                    item = top.child(child)
                    value = item.data(0, _ROLE)
                    key = tuple(value) if isinstance(value, list | tuple) else None
                    if key != (update.source_id, update.tag) or not (
                        item.flags() & Qt.ItemFlag.ItemIsEnabled
                    ):
                        continue
                    self.highlight = []
                    self.tabs.setCurrentIndex(0)
                    self.release_tree.setCurrentItem(item)
                    self.release_tree.scrollToItem(item)
                    return

    @Slot()
    def install_selected(self) -> None:
        target = self.current_target()
        selection = self._selected_release()
        if self.is_busy() or target is None or selection is None:
            return
        source, release, asset = selection
        if installed_build_for(source, release, self.builds, asset):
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
                except Exception as error:  # noqa: BLE001 - keep the other updates
                    problems.append(f"{plan.release.tag}: Unexpected error: {error}")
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
        if problems and self._can_show_messages():
            QMessageBox.warning(self, "Proton builds", "\n".join(problems))

    def _launcher_uses(
        self, provider: UsageProvider | None, build: InstalledBuild
    ) -> list[str]:
        if provider is None:
            return []
        return [str(item) for item in provider(build.path) if str(item).strip()]

    def _refuse_if_running(self, build: InstalledBuild) -> bool:
        """Warn and return True when a running game or tool uses ``build``."""
        try:
            running = self._launcher_uses(self.running_provider, build)
        except Exception as error:  # noqa: BLE001 - refuse when unsure
            running = [f"Could not check running games: {error}"]
        if not running:
            return False
        message = (
            f"{build.display_name} is in use and cannot be removed now:\n\n"
            + "\n".join(f"• {item}" for item in running)
            + "\n\nStop it first."
        )
        self.status_label.setText(message)
        QMessageBox.warning(self, "Remove Proton build", message)
        return True

    def _confirm_remove(self, build: InstalledBuild) -> bool:
        usage = self._usage(build)
        details = []
        if usage.is_default:
            details.append("It is Steam's default compatibility tool.")
        if usage.app_count:
            noun = "Steam game uses" if usage.app_count == 1 else "Steam games use"
            details.append(f"{usage.app_count} {noun} it.")
        if usage.in_use:
            details.append(
                "Steam falls back to another tool for those games after you "
                "remove it."
            )
        try:
            launcher = self._launcher_uses(self.usage_provider, build)
        except Exception as error:  # noqa: BLE001 - still let the user decide
            launcher = [f"Could not check Proton Launcher profiles: {error}"]
        if launcher:
            details.append(
                "Proton Launcher uses it:\n"
                + "\n".join(f"• {item}" for item in launcher)
            )
        if details:
            text = (
                f"{build.display_name} is in use.\n\n"
                + "\n\n".join(details)
                + f"\n\nRemove it anyway? This deletes {build.path}."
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
        if self.is_busy() or target is None or build is None or build.system:
            return
        if self._refuse_if_running(build) or not self._confirm_remove(build):
            return
        # A game may have started while the question was open.
        if self.is_busy() or self._refuse_if_running(build):
            return

        def remove(_progress, _cancelled):
            remove_build(target, build.path)
            return build

        self._start_task(
            f"Removing {build.display_name}", remove, self._removed, cancellable=False
        )

    def _removed(self, build: InstalledBuild) -> None:
        self.status_label.setText(
            f"Removed {build.display_name}. Restart Steam to update its tool list."
        )
        self._mark_changed()
        self._rescan_installed()
