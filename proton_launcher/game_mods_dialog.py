# SPDX-License-Identifier: GPL-3.0-only
"""Dialog that installs or removes ReShade and BepInEx in a game's folder."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QThreadPool, QTimer, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .dll_overrides import describe_overrides
from .game_mods import (
    APIS_BY_ID,
    BEPINEX,
    COMPONENT_NAMES,
    D3DCOMPILER_VERB,
    GRAPHICS_APIS,
    RESHADE,
    VULKAN_UNSUPPORTED,
    ComponentInstall,
    GameModError,
    InstallOutcome,
    ManifestStore,
    OverrideChange,
    ReShadeTarget,
    UninstallResult,
    UnityGame,
    add_overrides,
    default_game_mods_cache_dir,
    describe_install,
    describe_machine,
    detect_reshade_target,
    detect_unity,
    install_bepinex,
    install_reshade,
    native_d3dcompiler_installed,
    remove_overrides,
    summarize_uninstall,
    uninstall_component,
)
from .mod_manager_dialog import _ACTIVE_TASKS, _Task
from .models import GameEntry
from .proton_builds import ReleaseClient, format_size

TITLE = "ReShade and BepInEx"
UPDATE_WARNING = (
    "These files go into the game's install folder. Steam's “Verify integrity "
    "of game files” does not remove them, but a game update can replace or "
    "break them; install again after an update if the mod stops working."
)
# (profile ID, transform of the profile's DLL overrides) → whether the
# profile was found.
OverrideUpdater = Callable[[str, Callable[[dict[str, str]], dict[str, str]]], bool]


class _Detection:
    __slots__ = ("reshade", "reshade_error", "unity", "unity_error", "d3dcompiler")

    def __init__(self) -> None:
        self.reshade: ReShadeTarget | None = None
        self.reshade_error = ""
        self.unity: UnityGame | None = None
        self.unity_error = ""
        self.d3dcompiler = False


class GameModsDialog(QDialog):
    """Install, reinstall, or uninstall ReShade and BepInEx for one game.

    ``game_running(executable)`` is called on a worker thread and returns
    whether the game (or anything in its prefix that runs that executable)
    is running. ``update_overrides(profile_id, transform)`` changes a
    profile's structured DLL overrides on the GUI thread.
    ``install_components(verbs)`` installs Winetricks verbs into the prefix.
    """

    def __init__(
        self,
        game: GameEntry,
        profile_id: str,
        prefix: Path,
        executable: str,
        parent: QWidget | None = None,
        *,
        game_running: Callable[[Path], bool],
        update_overrides: OverrideUpdater,
        install_components: Callable[[list[str]], None],
        client: ReleaseClient | None = None,
        store: ManifestStore | None = None,
        cache_dir: Path | None = None,
        auto_detect: bool = True,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"ReShade and BepInEx for {game.name}")
        self.resize(620, 0)
        self.game = game
        self.profile_id = profile_id
        self.prefix = prefix
        self.game_running = game_running
        self.update_overrides = update_overrides
        self.install_components = install_components
        self.client = client or ReleaseClient(cache_dir=default_game_mods_cache_dir())
        self.store = store or ManifestStore()
        self.cache_dir = cache_dir or default_game_mods_cache_dir()
        self.detection: _Detection | None = None
        self._task: _Task | None = None
        self._task_label = ""
        self._on_task_done: Callable[[Any], None] | None = None
        self._pending_close: int | None = None

        self.exe_edit = QLineEdit(executable)
        self.exe_edit.setReadOnly(True)
        browse = QPushButton("Choose…")
        browse.clicked.connect(self.choose_executable)
        self.browse_button = browse
        exe_row = QHBoxLayout()
        exe_row.addWidget(self.exe_edit, 1)
        exe_row.addWidget(browse)
        top = QFormLayout()
        top.addRow("Game executable", exe_row)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_reshade_tab(), "ReShade")
        self.tabs.addTab(self._build_bepinex_tab(), "BepInEx")

        warning = QLabel(UPDATE_WARNING)
        warning.setWordWrap(True)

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
        layout.addLayout(top)
        layout.addWidget(self.tabs)
        layout.addWidget(warning)
        layout.addWidget(self.progress_row)
        layout.addWidget(self.status_label)
        layout.addWidget(buttons)

        self._update_state()
        if auto_detect:
            QTimer.singleShot(0, self.detect)

    def _build_reshade_tab(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        self.reshade_detected_label = QLabel()
        self.reshade_detected_label.setWordWrap(True)
        self.api_combo = QComboBox()
        for api in GRAPHICS_APIS:
            suffix = f" ({api.proxy}.dll)" if api.proxy else " (not supported)"
            self.api_combo.addItem(api.label + suffix, api.id)
        self.api_combo.currentIndexChanged.connect(self._update_state)
        self.addon_checkbox = QCheckBox("Build with full add-on support")
        self.addon_checkbox.setToolTip(
            "ReShade's add-on build is meant for single-player games: online "
            "games' anti-cheat may flag it."
        )
        self.shaders_checkbox = QCheckBox(
            "Download the standard shaders (crosire/reshade-shaders, slim)"
        )
        self.shaders_checkbox.setChecked(True)
        self.shaders_checkbox.setToolTip(
            "Kept in one shared folder that every game's ReShade.ini points at"
        )
        self.d3dcompiler_checkbox = QCheckBox(
            f"Install {D3DCOMPILER_VERB} into the prefix with Winetricks"
        )
        self.d3dcompiler_checkbox.setToolTip(
            "ReShade compiles its Direct3D shaders with Microsoft's compiler; "
            "Wine's own cannot build many of them. OpenGL does not need it."
        )
        self.reshade_installed_label = QLabel()
        self.reshade_installed_label.setWordWrap(True)
        self.reshade_install_button = QPushButton("Install")
        self.reshade_install_button.clicked.connect(self.install_reshade)
        self.reshade_uninstall_button = QPushButton("Uninstall")
        self.reshade_uninstall_button.clicked.connect(lambda: self.uninstall(RESHADE))
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.reshade_uninstall_button)
        row.addWidget(self.reshade_install_button)
        form.addRow("Detected", self.reshade_detected_label)
        form.addRow("Graphics API", self.api_combo)
        form.addRow("", self.addon_checkbox)
        form.addRow("", self.shaders_checkbox)
        form.addRow("", self.d3dcompiler_checkbox)
        form.addRow("Installed", self.reshade_installed_label)
        form.addRow(row)
        return page

    def _build_bepinex_tab(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        self.bepinex_detected_label = QLabel()
        self.bepinex_detected_label.setWordWrap(True)
        self.bepinex_installed_label = QLabel()
        self.bepinex_installed_label.setWordWrap(True)
        note = QLabel(
            "BepInEx loads through Doorstop's winhttp.dll, so the profile gets "
            "a winhttp=n,b DLL override. Mono games get BepInEx 5 from GitHub; "
            "IL2CPP games get the newest BepInEx 6 bleeding-edge build."
        )
        note.setWordWrap(True)
        self.bepinex_install_button = QPushButton("Install")
        self.bepinex_install_button.clicked.connect(self.install_bepinex)
        self.bepinex_uninstall_button = QPushButton("Uninstall")
        self.bepinex_uninstall_button.clicked.connect(lambda: self.uninstall(BEPINEX))
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.bepinex_uninstall_button)
        row.addWidget(self.bepinex_install_button)
        form.addRow("Detected", self.bepinex_detected_label)
        form.addRow("", note)
        form.addRow("Installed", self.bepinex_installed_label)
        form.addRow(row)
        return page

    # ----------------------------------------------------------------- state

    def executable(self) -> Path:
        return Path(self.exe_edit.text().strip())

    def selected_api(self):
        return APIS_BY_ID[str(self.api_combo.currentData())]

    def is_busy(self) -> bool:
        return self._task is not None

    def installed(self, component: str) -> ComponentInstall | None:
        return self.store.get(self.game.key, component)

    @Slot()
    def _update_state(self, *_args) -> None:
        idle = not self.is_busy()
        detection = self.detection
        target = detection.reshade if detection else None
        unity = detection.unity if detection else None
        if detection is None:
            text = "Checking the executable…" if not idle else ""
            self.reshade_detected_label.setText(text)
            self.bepinex_detected_label.setText(text)
        else:
            if target is not None:
                apis = ", ".join(api.label for api in target.apis) or "no graphics API"
                where = (
                    f" (from {target.detected_from})" if target.detected_from else ""
                )
                self.reshade_detected_label.setText(
                    f"{describe_machine(target.info)}, {apis}{where}"
                )
            else:
                self.reshade_detected_label.setText(detection.reshade_error)
            if unity is not None:
                self.bepinex_detected_label.setText(
                    f"Unity ({unity.runtime_label}), {unity.bits}-bit: "
                    f"BepInEx {unity.bepinex_major}"
                )
            else:
                self.bepinex_detected_label.setText(detection.unity_error)
        api = self.selected_api()
        reshade = self.installed(RESHADE)
        bepinex = self.installed(BEPINEX)
        self.reshade_installed_label.setText(
            describe_install(reshade) if reshade else "Not installed"
        )
        self.bepinex_installed_label.setText(
            describe_install(bepinex) if bepinex else "Not installed"
        )
        self.reshade_install_button.setText("Reinstall" if reshade else "Install")
        self.bepinex_install_button.setText("Reinstall" if bepinex else "Install")
        self.reshade_install_button.setEnabled(
            idle and target is not None and bool(api.proxy)
        )
        self.reshade_install_button.setToolTip("" if api.proxy else VULKAN_UNSUPPORTED)
        self.bepinex_install_button.setEnabled(idle and unity is not None)
        self.reshade_uninstall_button.setEnabled(idle and reshade is not None)
        self.bepinex_uninstall_button.setEnabled(idle and bepinex is not None)
        self.d3dcompiler_checkbox.setEnabled(idle and api.needs_d3dcompiler)
        for widget in (
            self.api_combo,
            self.addon_checkbox,
            self.shaders_checkbox,
            self.browse_button,
        ):
            widget.setEnabled(idle)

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
            "install": "Copying files into the game folder",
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
            QMessageBox.warning(self, TITLE, message)
        self._close_if_pending()

    @Slot()
    def _task_cancelled(self) -> None:
        self._end_task()
        self.status_label.setText("Cancelled. Nothing was changed in the game folder.")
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

    # ------------------------------------------------------------- detection

    def choose_executable(self) -> None:
        start = str(self.executable().parent) if self.exe_edit.text() else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose the game executable", start, "Windows programs (*.exe)"
        )
        if path:
            self.exe_edit.setText(path)
            self.detect()

    def detect(self) -> None:
        """Read the executable's headers and the game folder off this thread."""
        if self.is_busy():
            return
        executable = self.executable()
        prefix = self.prefix

        def run(_progress, _cancelled) -> _Detection:
            result = _Detection()
            if not executable.is_file():
                message = (
                    f"{executable} does not exist. Choose the game's executable."
                    if str(executable) not in {"", "."}
                    else "Choose the game's executable."
                )
                result.reshade_error = result.unity_error = message
                return result
            try:
                result.reshade = detect_reshade_target(executable)
            except GameModError as error:
                result.reshade_error = str(error)
            try:
                result.unity = detect_unity(executable)
            except GameModError as error:
                result.unity_error = str(error)
            bits = result.reshade.info.bits if result.reshade else 64
            result.d3dcompiler = native_d3dcompiler_installed(prefix, bits)
            return result

        self.detection = None
        self._start_task("Checking the executable…", run, self._detected)

    def _detected(self, detection: _Detection) -> None:
        self.detection = detection
        self.status_label.setText("")
        target = detection.reshade
        installed = self.installed(RESHADE)
        wanted = installed.variant if installed else ""
        if not wanted and target is not None and target.suggested is not None:
            wanted = target.suggested.id
        if wanted:
            index = self.api_combo.findData(wanted)
            if index >= 0:
                self.api_combo.setCurrentIndex(index)
        self.d3dcompiler_checkbox.setChecked(not detection.d3dcompiler)
        if detection.d3dcompiler:
            self.d3dcompiler_checkbox.setText(
                f"Install {D3DCOMPILER_VERB} into the prefix with Winetricks "
                "(already installed)"
            )
        self._update_state()

    # --------------------------------------------------------------- install

    def _check_idle(self, executable: Path) -> None:
        if self.game_running(executable):
            raise GameModError(
                f"{self.game.name} is running. Quit the game before changing its "
                "files."
            )

    def install_reshade(self) -> None:
        detection = self.detection
        if self.is_busy() or detection is None or detection.reshade is None:
            return
        api = self.selected_api()
        if not api.proxy:
            self.status_label.setText(VULKAN_UNSUPPORTED)
            return
        target = detection.reshade
        addon = self.addon_checkbox.isChecked()
        shaders = self.shaders_checkbox.isChecked()
        wants_compiler = (
            api.needs_d3dcompiler
            and self.d3dcompiler_checkbox.isEnabled()
            and self.d3dcompiler_checkbox.isChecked()
        )
        store, client, cache_dir = self.store, self.client, self.cache_dir
        game_key, profile_id = self.game.key, self.profile_id

        def run(progress, cancelled) -> InstallOutcome:
            self._check_idle(target.executable)
            return install_reshade(
                store,
                game_key,
                profile_id,
                target,
                api,
                client,
                cache_dir,
                addon,
                shaders,
                progress,
                cancelled,
            )

        self._start_task(
            "Installing ReShade…",
            run,
            lambda outcome: self._installed(outcome, wants_compiler),
        )

    def install_bepinex(self) -> None:
        detection = self.detection
        if self.is_busy() or detection is None or detection.unity is None:
            return
        unity = detection.unity
        store, client, cache_dir = self.store, self.client, self.cache_dir
        game_key, profile_id = self.game.key, self.profile_id

        def run(progress, cancelled) -> InstallOutcome:
            self._check_idle(unity.executable)
            return install_bepinex(
                store,
                game_key,
                profile_id,
                unity,
                client,
                cache_dir,
                progress,
                cancelled,
            )

        self._start_task(
            f"Installing BepInEx {unity.bepinex_major}…",
            run,
            lambda outcome: self._installed(outcome, False),
        )

    def _apply_overrides(
        self,
        profile_id: str,
        remove: dict[str, OverrideChange],
        add: dict[str, str],
    ) -> tuple[bool, dict[str, OverrideChange]]:
        """Change the profile's overrides; return (found, changes made)."""
        changes: dict[str, OverrideChange] = {}

        def transform(current: dict[str, str]) -> dict[str, str]:
            nonlocal changes
            result, changes = add_overrides(remove_overrides(current, remove), add)
            return result

        if not remove and not add:
            return True, {}
        found = self.update_overrides(profile_id, transform)
        return found, changes

    def _installed(self, outcome: InstallOutcome, wants_compiler: bool) -> None:
        install = outcome.install
        notes = list(outcome.notes)
        found, changes = self._apply_overrides(
            install.profile_id, outcome.replaced_overrides, outcome.wanted_overrides
        )
        if found:
            install.overrides = changes
            try:
                self.store.put(self.game.key, install)
            except GameModError as error:
                notes.append(str(error))
            wanted = describe_overrides(outcome.wanted_overrides)
            notes.append(f"Added the DLL override {wanted} to the profile.")
        else:
            notes.append(
                "The profile was not found, so add this DLL override yourself: "
                + describe_overrides(outcome.wanted_overrides)
            )
        if outcome.needs_d3dcompiler and wants_compiler:
            try:
                self.install_components([D3DCOMPILER_VERB])
                notes.append(
                    f"Winetricks is installing {D3DCOMPILER_VERB} into the prefix; "
                    "its output appears in the console."
                )
            except (ValueError, OSError) as error:
                notes.append(f"Could not start Winetricks: {error}")
        notes.append(UPDATE_WARNING)
        self._report("\n".join(notes))

    def _report(self, text: str) -> None:
        self.status_label.setText(text)
        self._update_state()
        if self._can_show_messages():
            QMessageBox.information(self, TITLE, text)

    # ------------------------------------------------------------- uninstall

    def confirm_remove_modified(self, component: str, files: list[str]) -> bool:
        """Ask whether to delete installed files that changed since."""
        if not self._can_show_messages():
            return False
        answer = QMessageBox.question(
            self,
            TITLE,
            f"These {COMPONENT_NAMES[component]} files changed since they were "
            "installed (the mod or you edited them):\n\n"
            + "\n".join(files[:20])
            + ("\n…" if len(files) > 20 else "")
            + "\n\nDelete them too? Choose No to leave them in place.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def uninstall(self, component: str, remove_modified: bool = False) -> None:
        install = self.installed(component)
        if self.is_busy() or install is None:
            return
        store, game_key = self.store, self.game.key
        executable = self.executable()

        def run(_progress, _cancelled) -> UninstallResult:
            self._check_idle(executable)
            return uninstall_component(store, game_key, component, remove_modified)

        self._start_task(
            f"Uninstalling {COMPONENT_NAMES[component]}…", run, self._uninstalled
        )

    def _uninstalled(self, result: UninstallResult) -> None:
        notes = [summarize_uninstall(result)]
        if result.overrides:
            found, _changes = self._apply_overrides(
                result.profile_id, result.overrides, {}
            )
            if found:
                notes.append(
                    "Removed the DLL override "
                    + describe_overrides(
                        {name: item.mode for name, item in result.overrides.items()}
                    )
                    + " from the profile."
                )
        if not result.finished and self.confirm_remove_modified(
            result.component, result.modified
        ):
            self.status_label.setText("\n".join(notes))
            self.uninstall(result.component, remove_modified=True)
            return
        self._report("\n".join(notes))
