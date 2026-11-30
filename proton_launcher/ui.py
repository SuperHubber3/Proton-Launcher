# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QDesktopServices,
    QFontDatabase,
    QIcon,
    QPixmap,
)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QSystemTrayIcon,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .artwork import game_artwork
from .artwork_dialog import open_artwork_dialog
from .cli import resolve_game, resolve_profile, short_reference
from .cli_commands import STOP_COMMANDS, answer_stop_request
from .desktop_entries import install_entry, remove_entries
from .diagnostics import DiagnosticContext, profile_executable
from .diagnostics_dialog import DiagnosticsDialog, select_tab
from .exit_backup_controller import ExitBackupController
from .external_library import ExternalLibrary
from .game_mods_dialog import GameModsDialog
from .launch_history_dialog import LaunchHistoryController
from .launch_hooks import HOOK_FIELDS
from .launch_hooks_controller import LaunchHooks
from .launch_hooks_ui import ask_import_commands
from .library_panel import LibraryController
from .missing_games_dialog import MissingGamesChecker
from .mod_manager_dialog import ModManagerDialog
from .models import GameEntry, GameSource, LaunchProfile, ProtonInstallation
from .new_game_defaults import apply_new_game_defaults
from .performance import performance_history
from .performance_dialog import (
    PerformanceHistoryDialog,
    PerformanceTracker,
    last_session_markup,
)
from .prefix_storage_dialog import PrefixStorageDialog
from .prefix_tools import (
    COMMON_VERBS,
    build_protontricks_spec,
    build_wineserver_kill_spec,
    build_winetricks_spec,
    parse_verbs,
)
from .process_watcher import find_matching_pids, primary_executable_name
from .profile_prefix import (
    badge as profile_prefix_badge,
)
from .profile_prefix import (
    launch_prefix,
    profile_prefix_owners,
    protontricks_problem,
    steam_launch_problem,
)
from .profile_prefix_ui import ProfilePrefixActions
from .profile_transfer import (
    DROPPED_COMMANDS_NOTE,
    export_profile,
    exported_commands,
    import_profile,
)
from .profiles import DEFAULT_PROFILE_ID, ConfigStore
from .proton import (
    discover_protons,
    discover_steam_default_tool,
    read_prefix_metadata,
    resolve_proton_choice,
)
from .proton_manager_dialog import ProtonManagerDialog
from .proton_update_notice import ProtonUpdateNotifier
from .protondb import (
    ProtonDBCache,
    game_url,
    parse_rating,
    protondb_app_id,
    summary_url,
)
from .protondb_reports import (
    profile_from_report,
    report_base_profile,
    unique_profile_name,
)
from .protondb_tips_dialog import ProtonDBTipsDialog
from .resources import data_path
from .runner import (
    build_followup_launch_spec,
    build_launch_spec,
    build_steam_launch_spec,
    build_wemod_launch_spec,
    clean_process_output,
    parse_environment_text,
    prepare_compatdata_directory,
)
from .runtime_options_dialog import RuntimeOptionsDialog
from .save_backup_dialog import SaveBackupDialog
from .save_backups import (
    BackupLocationUnavailable,
    backup_before_launch,
    normalize_backup_settings,
    with_backup_location,
)
from .sessions import SessionKind, SessionManager, SessionRecord
from .settings_dialog import SettingsDialog
from .steam import (
    appmanifest_path,
    discover_games,
    discover_libraries,
    discover_steam_roots,
    set_manifest_state_flags,
)
from .steam_account_dialog import SteamAccountDialog
from .steam_accounts import (
    load_account_state,
    steam_client_command,
    steam_is_running,
    switch_account,
)
from .steam_shortcut_ui import SteamShortcutActions
from .wemod_bridge import reset_wemod_prefix

ARTWORK_HEIGHT = 64
APP_ICON = data_path("assets", "proton-launcher.svg")
RUNTIME_OPTION_FIELDS = (
    "prefer_discrete_gpu",
    "gpu_device",
    "dlss_upgrade",
    "dlss_indicator",
    "streamline_upgrade",
    "fsr4_upgrade",
    "fsr4_indicator",
    "xess_upgrade",
    "use_optiscaler",
    "vulkan_reflex",
    "lsfg_mode",
    "lsfg_profile",
    "lsfg_multiplier",
    "lsfg_flow_scale",
    "lsfg_performance_mode",
    "enable_hdr",
    "force_nvapi",
    "enable_wayland_raw_input",
    "prefer_sdl_input",
    "dxvk_hud",
    "dxvk_frame_rate",
    "hide_nvidia_gpu",
    "vkd3d_config",
    "vkd3d_feature_level",
    "dxvk_conf",
    "dll_overrides",
    "record_performance",
    "gamescope_window_mode",
    "gamescope_game_width",
    "gamescope_game_height",
    "gamescope_output_width",
    "gamescope_output_height",
    "gamescope_refresh_rate",
    "gamescope_fps_limit",
    "gamescope_scaler",
    "gamescope_filter",
    "gamescope_sharpness",
    "gamescope_adaptive_sync",
    "gamescope_extra_arguments",
    "disable_esync",
    "disable_fsync",
    "use_wined3d",
    "enable_proton_log",
    "force_large_address_aware",
    "wine_debug",
    # Configure → Commands (launch_hooks.py).
    *HOOK_FIELDS,
)


class _SessionPollSignals(QObject):
    polled = Signal(int, object)


class _SessionPoll(QRunnable):
    """Query session state off the GUI thread; systemctl can stall for seconds."""

    def __init__(self, sessions: SessionManager, signals: _SessionPollSignals):
        super().__init__()
        self.sessions = sessions
        self.signals = signals

    def run(self) -> None:
        # Read the revision first: a start or stop after this point makes the
        # snapshot stale, and the GUI drops it.
        revision = self.sessions.revision
        try:
            active = self.sessions.active()
        except Exception:  # noqa: BLE001 - a failed poll retries on the next tick
            active = None
        try:
            self.signals.polled.emit(revision, active)
        except RuntimeError:
            pass  # the window was destroyed while polling


def format_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{minutes} min" if minutes else "under a minute"


def format_last_played(timestamp: float, now: float | None = None) -> str:
    elapsed = max(0.0, (now or time.time()) - timestamp)
    days = int(elapsed // 86400)
    if days == 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 30:
        return f"{days} days ago"
    return time.strftime("%Y-%m-%d", time.localtime(timestamp))


class MainWindow(QMainWindow):
    def __init__(self, store: ConfigStore | None = None):
        super().__init__()
        self.setWindowTitle("Proton Launcher")
        self.resize(980, 760)
        icon = QIcon(str(APP_ICON))
        self.setWindowIcon(
            icon if not icon.isNull() else QIcon.fromTheme("applications-games")
        )
        self.store = store or ConfigStore()
        self.sessions = SessionManager()
        self.games: list[GameEntry] = []
        self.protons: list[ProtonInstallation] = []
        self.steam_roots: list[Path] = []
        self.libraries: list[Path] = []
        self.steam_default_tool = ""
        self.default_proton: ProtonInstallation | None = None
        self.current_profile: LaunchProfile | None = None
        self.loading_profile = False
        self.named_profile_dirty = False
        self.session_records: dict[str, SessionRecord] = {}
        self.log_offsets: dict[str, int] = {}
        self.console_lines: dict[str, list[str]] = {}
        self.active_sessions: list[SessionRecord] = []
        self.active_session_signature: (
            tuple[str, tuple[tuple[str, str, str], ...]] | None
        ) = None
        self.protondb_cache = ProtonDBCache()
        self.protondb_app_ids: dict[str, int | None] = {}
        self.protondb_pending: set[int] = set()
        self.current_protondb_app_id: int | None = None
        self.selecting_launch_option = False
        blank_profile = LaunchProfile("", "", "")
        self.runtime_option_values = {
            field: getattr(blank_profile, field) for field in RUNTIME_OPTION_FIELDS
        }
        self._force_quit = False
        self.last_launch_record_id = ""
        self.last_launch_error = ""
        # Set for the whole of launch(): its pre-launch command and dialogs
        # process events, which may deliver another launch request.
        self.launch_in_progress = False
        self.request_session_ids: set[str] = set()
        self.unsaved_playtime_records: list[SessionRecord] = []
        self.playtime_save_failed = False
        self.exit_when_request_sessions_end = False
        # Created on first use by enter_couch_mode().
        self.couch_mode = None

        self.protondb_network = QNetworkAccessManager(self)

        self.autosave_timer = QTimer(self)
        self.autosave_timer.setSingleShot(True)
        self.autosave_timer.setInterval(500)
        self.autosave_timer.timeout.connect(self._autosave_default)
        self.session_timer = QTimer(self)
        self.session_timer.setInterval(750)
        self.session_timer.timeout.connect(self._poll_sessions_async)
        self.session_poll_pool = QThreadPool(self)
        self.session_poll_pool.setMaxThreadCount(1)
        self.session_poll_signals = _SessionPollSignals(self)
        self.session_poll_signals.polled.connect(self._sessions_polled)
        self.session_poll_pending = False
        # Save backups after a game exits that its session worker left.
        self.exit_backups = ExitBackupController(
            self,
            settings_for=lambda key: with_backup_location(
                self.store.data["games"].get(key, {}).get("save_backups", {}),
                self.store.settings.get("save_backup_location", ""),
            ),
            log=self._log,
            notify=lambda text: (
                self.tray.showMessage("Proton Launcher", text, QSystemTrayIcon.Warning)
                if self.tray.isVisible()
                else None
            ),
            mark=self.sessions.mark_exit_backup,
        )
        # Pre-launch commands, and post-exit commands the worker left.
        self.launch_hooks = LaunchHooks(
            self,
            records_dir=self.sessions.records_dir,
            log=self._log,
            notify=lambda text: (
                self.tray.showMessage("Proton Launcher", text, QSystemTrayIcon.Warning)
                if self.tray.isVisible()
                else None
            ),
            backup_busy=lambda key: key in self.exit_backups.running,
        )
        self.icon_cache: dict[str, QIcon | None] = {}
        self.performance = PerformanceTracker(self.store, self)
        self.performance.message.connect(self._log)
        self.performance.history_changed.connect(self._performance_history_changed)
        # Launch records, the "Did it work?" bar and Tools > Launch history.
        self.launch_history = LaunchHistoryController(self)
        self.performance.history_changed.connect(
            self.launch_history.performance_changed
        )

        # Filters, sidebar, tags and notes (library_panel.py); used by _build_ui.
        self.library = LibraryController(self)
        self._build_ui()
        # Heroic, Lutris, Bottles and "Add game…" entries (refresh uses it).
        self.external_library = ExternalLibrary(self)
        self._build_tray()
        self._connect_profile_signals()
        if self.store.read_only:
            self._log(
                "Configuration recovery mode: changes are temporary and read-only"
            )
        for issue in self.store.validation_issues:
            self._log(f"Configuration repair: {issue.path}: {issue.message}")
        self.refresh()
        self.session_timer.start()
        # Startup notice for new Proton builds (background, once a day).
        self.proton_update_notifier = ProtonUpdateNotifier(
            self.store, lambda: list(self.steam_roots), self
        )
        self.addToolBarBreak(Qt.TopToolBarArea)
        self.addToolBar(Qt.TopToolBarArea, self.proton_update_notifier.banner)
        self.proton_update_notifier.updatesFound.connect(self._proton_updates_found)
        self.proton_update_notifier.showRequested.connect(self.open_proton_builds)
        self.proton_update_notifier.schedule()
        self.addToolBarBreak(Qt.TopToolBarArea)
        self.addToolBar(Qt.TopToolBarArea, self.launch_history.bar)
        # Startup check for games whose executable is gone; it waits for the
        # Heroic, Lutris and Bottles scan and runs off the GUI thread.
        self.missing_games = MissingGamesChecker(self)
        self.addToolBarBreak(Qt.TopToolBarArea)
        self.addToolBar(Qt.TopToolBarArea, self.missing_games.banner)
        self.missing_games.schedule()
        if not self.sessions.systemd_available:
            self._log(
                "Warning: user systemd is unavailable; using degraded process-group supervision"
            )

    def _build_ui(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        settings_action = file_menu.addAction("Settings…")
        settings_action.triggered.connect(self.open_settings)
        switch_account_action = file_menu.addAction("Switch Steam account…")
        switch_account_action.triggered.connect(self.switch_steam_account)
        file_menu.addSeparator()
        add_game_action = file_menu.addAction("Add game…")
        add_game_action.triggered.connect(lambda: self.external_library.add_game())
        self.remove_game_action = file_menu.addAction("Remove from library")
        self.remove_game_action.setEnabled(False)
        self.remove_game_action.setToolTip("Only for games added with Add game…")
        self.remove_game_action.triggered.connect(
            lambda: self.external_library.remove_current()
        )
        file_menu.addSeparator()
        export_action = file_menu.addAction("Export profile…")
        export_action.triggered.connect(self.export_current_profile)
        import_action = file_menu.addAction("Import profile…")
        import_action.triggered.connect(self.import_profile_file)
        file_menu.addSeparator()
        quit_action = file_menu.addAction("Quit")
        quit_action.triggered.connect(self._quit_from_menu)
        view_menu = self.menuBar().addMenu("View")
        sort_group = QActionGroup(self)
        self.sort_actions: dict[str, QAction] = {}
        for label, value in (
            ("Sort by name", "name"),
            ("Sort by recently played", "recent"),
            ("Sort by most played", "playtime"),
        ):
            action = view_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.store.settings["library_sort"] == value)
            action.triggered.connect(
                lambda _checked=False, value=value: self._set_library_sort(value)
            )
            sort_group.addAction(action)
            self.sort_actions[value] = action
        view_menu.addSeparator()
        self.show_hidden_action = view_menu.addAction("Show hidden games")
        self.show_hidden_action.setCheckable(True)
        self.show_hidden_action.setChecked(self.store.settings["show_hidden_games"])
        self.show_hidden_action.toggled.connect(self._set_show_hidden)
        self.hide_game_action = view_menu.addAction("Hide this game")
        self.hide_game_action.setCheckable(True)
        self.hide_game_action.toggled.connect(self._set_current_game_hidden)
        self.library.add_view_actions(view_menu)
        view_menu.addSeparator()
        couch_action = view_menu.addAction("Couch mode")
        couch_action.triggered.connect(self.enter_couch_mode)
        tools_menu = self.menuBar().addMenu("Tools")
        self.diagnose_action = tools_menu.addAction("Diagnose game…")
        self.diagnose_action.triggered.connect(self.diagnose_game)
        builds_action = tools_menu.addAction("Proton builds…")
        builds_action.triggered.connect(self.open_proton_builds)
        backups_action = tools_menu.addAction("Save backups…")
        backups_action.triggered.connect(self.open_save_backups)
        self.protondb_tips_action = tools_menu.addAction("ProtonDB tips…")
        self.protondb_tips_action.setEnabled(False)
        self.protondb_tips_action.triggered.connect(self.open_protondb_tips)
        performance_action = tools_menu.addAction("Performance history…")
        performance_action.triggered.connect(self.open_performance_history)
        launch_history_action = tools_menu.addAction("Launch history…")
        launch_history_action.triggered.connect(
            lambda _checked=False: self.launch_history.open_history()
        )
        self.mod_manager_action = tools_menu.addAction("Set up mod manager…")
        self.mod_manager_action.triggered.connect(self.open_mod_manager_setup)
        self.game_mods_action = tools_menu.addAction("Install ReShade / BepInEx…")
        self.game_mods_action.triggered.connect(self.open_game_mods)
        storage_action = tools_menu.addAction("Prefix storage…")
        storage_action.triggered.connect(self.open_prefix_storage)
        missing_games_action = tools_menu.addAction("Check for missing games…")
        missing_games_action.triggered.connect(lambda: self.missing_games.check_now())
        prefix_menu = tools_menu.addMenu("Prefix tools")
        for label, callback in (
            ("Winetricks…", self.open_winetricks),
            ("Install components…", self.install_winetricks_verbs),
            ("Protontricks…", self.open_protontricks),
            ("Stop all Wine processes in the prefix…", self.kill_wineserver),
        ):
            action = prefix_menu.addAction(label)
            action.triggered.connect(callback)
        tools_menu.addSeparator()
        copy_options = tools_menu.addAction("Copy Steam Launch Options")
        copy_options.triggered.connect(self.copy_steam_launch_options)
        self.copy_steam_options_action = copy_options
        shortcut_action = tools_menu.addAction("Create desktop shortcut…")
        shortcut_action.triggered.connect(self.create_desktop_shortcut)
        remove_shortcut_action = tools_menu.addAction("Remove desktop shortcuts")
        remove_shortcut_action.triggered.connect(self.remove_desktop_shortcuts)
        # Custom artwork and non-Steam shortcuts (artwork_dialog.py,
        # steam_shortcut_ui.py).
        self.artwork_action = tools_menu.addAction("Set artwork…")
        self.artwork_action.triggered.connect(
            lambda _checked=False: open_artwork_dialog(self)
        )
        self.steam_shortcuts = SteamShortcutActions(self)
        self.add_to_steam_action = tools_menu.addAction("Add to Steam…")
        self.add_to_steam_action.triggered.connect(
            lambda _checked=False: self.steam_shortcuts.add_current()
        )
        remove_from_steam = tools_menu.addAction("Remove from Steam…")
        remove_from_steam.triggered.connect(
            lambda _checked=False: self.steam_shortcuts.remove_dialog()
        )
        tools_menu.addSeparator()
        stop_everything = tools_menu.addAction("Stop all running sessions")
        stop_everything.triggered.connect(self.stop_all_sessions)
        skip_everything = tools_menu.addAction("Skip all updates")
        skip_everything.triggered.connect(self.skip_all_updates)

        toolbar = QToolBar("Actions", self)
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        self.addToolBar(toolbar)
        for text, callback in (
            ("Refresh", self.refresh),
            ("Settings…", self.open_settings),
            ("Switch account…", self.switch_steam_account),
            ("Set prefix…", self.set_prefix),
            ("Open prefix", self.open_prefix),
            ("Delete prefix…", self.delete_prefix),
        ):
            action = QAction(text, self)
            action.triggered.connect(callback)
            toolbar.addAction(action)
            if text == "Delete prefix…":
                self.delete_prefix_action = action
            elif text == "Open prefix":
                self.open_prefix_action = action
        # A prefix for the selected profile only (profile_prefix_ui.py).
        self.profile_prefix_actions = ProfilePrefixActions(self)
        self.profile_prefix_menu = self.profile_prefix_actions.build_menu(self)
        self.profile_prefix_button = QToolButton()
        self.profile_prefix_button.setText("Profile prefix")
        self.profile_prefix_button.setToolTip(
            "Test the selected profile in a copy of the prefix, or give it its own"
        )
        self.profile_prefix_button.setMenu(self.profile_prefix_menu)
        self.profile_prefix_button.setPopupMode(QToolButton.InstantPopup)
        toolbar.addWidget(self.profile_prefix_button)

        top = QWidget()
        form = QFormLayout(top)
        self.game_combo = QComboBox()
        self.game_combo.setEditable(True)
        self.game_combo.setInsertPolicy(QComboBox.NoInsert)
        self.game_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.game_combo.currentIndexChanged.connect(self.game_changed)
        game_row = QHBoxLayout()
        game_row.addWidget(self.game_combo, 1)
        self.favorite_button = QToolButton()
        self.favorite_button.setCheckable(True)
        self.favorite_button.setText("☆")
        self.favorite_button.setToolTip("Favourite: keep this game at the top")
        self.favorite_button.toggled.connect(self._set_current_game_favorite)
        game_row.addWidget(self.favorite_button)
        game_row.addWidget(self.library.notes_button)
        self.game_count_label = QLabel()
        self.game_count_label.setStyleSheet("color: palette(mid);")
        game_row.addWidget(self.game_count_label)
        game_row.addWidget(self.library.filter_button)
        form.addRow("Game", game_row)

        game_details_row = QHBoxLayout()
        self.protondb_button = QPushButton("ProtonDB")
        self.protondb_button.setEnabled(False)
        self.protondb_button.clicked.connect(self.open_protondb)
        game_details_row.addWidget(self.protondb_button)
        game_details_row.addWidget(self.library.pcgamingwiki_button)
        self.protondb_tips_button = QPushButton("Tips…")
        self.protondb_tips_button.setToolTip(
            "Proton builds and launch options other players report working"
        )
        self.protondb_tips_button.setEnabled(False)
        self.protondb_tips_button.clicked.connect(self.open_protondb_tips)
        game_details_row.addWidget(self.protondb_tips_button)
        self.skip_update_button = QPushButton("Skip update")
        self.skip_update_button.setEnabled(False)
        self.skip_update_button.clicked.connect(self.skip_update)
        game_details_row.addWidget(self.skip_update_button)
        self.prefix_badge = QLabel("Prefix: not selected")
        self.prefix_badge.setStyleSheet(
            "padding: 3px 7px; border: 1px solid palette(mid); border-radius: 5px;"
        )
        self.prefix_badge.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        game_details_row.addWidget(self.prefix_badge, 1)
        form.addRow("", game_details_row)
        library_widget = QWidget()
        library_row = QHBoxLayout(library_widget)
        library_row.setContentsMargins(0, 0, 0, 0)
        self.artwork_label = QLabel()
        self.artwork_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.artwork_label.hide()
        library_row.addWidget(self.artwork_label)
        self.playtime_label = QLabel()
        self.playtime_label.setStyleSheet("color: palette(mid);")
        library_text = QVBoxLayout()
        playtime_row = QHBoxLayout()
        playtime_row.addWidget(self.playtime_label)
        self.launch_history_link = QLabel('<a href="history">Launch history…</a>')
        self.launch_history_link.setToolTip(
            "Past launches with their settings; compare them with a run that worked"
        )
        self.launch_history_link.linkActivated.connect(
            lambda _link: self.launch_history.open_history()
        )
        playtime_row.addWidget(self.launch_history_link)
        playtime_row.addStretch()
        library_text.addLayout(playtime_row)
        self.performance_label = QLabel()
        self.performance_label.setStyleSheet("color: palette(mid);")
        self.performance_label.linkActivated.connect(
            lambda _link: self.open_performance_history()
        )
        self.performance_label.hide()
        library_text.addWidget(self.performance_label)
        library_text.addWidget(self.library.info_label)
        library_row.addLayout(library_text, 1)
        form.addRow("", library_widget)

        self.proton_combo = QComboBox()
        self.proton_combo.currentIndexChanged.connect(self._proton_mode_changed)
        proton_row = QHBoxLayout()
        proton_row.addWidget(self.proton_combo, 1)
        self.proton_count_label = QLabel()
        self.proton_count_label.setStyleSheet("color: palette(mid);")
        proton_row.addWidget(self.proton_count_label)
        form.addRow("Proton", proton_row)

        self.profile_combo = QComboBox()
        self.profile_combo.currentIndexChanged.connect(self.profile_changed)
        profile_row = QHBoxLayout()
        profile_row.addWidget(self.profile_combo, 1)
        for label, callback in (
            ("New", self.new_profile),
            ("Save", self.save_profile),
            ("Duplicate", self.duplicate_profile),
            ("Delete", self.delete_profile),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            profile_row.addWidget(button)
            if label == "Save":
                self.save_button = button
            elif label == "Delete":
                self.delete_button = button
        form.addRow("Profile", profile_row)

        self.steam_launch_checkbox = QCheckBox(
            "Launch through Steam (enables Steam overlay/context)"
        )
        self.steam_launch_checkbox.toggled.connect(self._steam_launch_mode_changed)
        form.addRow("", self.steam_launch_checkbox)
        overlay_row = QHBoxLayout()
        self.overlay_checkbox = QCheckBox("Inject Steam overlay into direct launch")
        self.overlay_checkbox.toggled.connect(self._overlay_mode_changed)
        overlay_row.addWidget(self.overlay_checkbox)
        overlay_row.addWidget(QLabel("App ID"))
        self.overlay_app_id_edit = QLineEdit()
        self.overlay_app_id_edit.setMaximumWidth(100)
        overlay_row.addWidget(self.overlay_app_id_edit)
        overlay_row.addStretch()
        form.addRow("", overlay_row)

        runtime_row = QHBoxLayout()
        self.gamemode_checkbox = QCheckBox("GameMode")
        self.mangohud_checkbox = QCheckBox("MangoHud")
        self.gamescope_checkbox = QCheckBox("Gamescope")
        self.wayland_checkbox = QCheckBox("Native Wayland")
        for widget, program in (
            (self.gamemode_checkbox, "gamemoderun"),
            (self.mangohud_checkbox, "mangohud"),
            (self.gamescope_checkbox, "gamescope"),
        ):
            available = shutil.which(program)
            widget.setEnabled(bool(available))
            if not available:
                widget.setToolTip(f"{program} is not installed")
            runtime_row.addWidget(widget)
        self.wayland_checkbox.setToolTip(
            "Experimental Proton/GE-Proton Wine-Wayland driver; Steam overlay may not work"
        )
        runtime_row.addWidget(self.wayland_checkbox)
        self.runtime_options_button = QPushButton("Configure…")
        self.runtime_options_button.clicked.connect(self.configure_runtime_options)
        runtime_row.addWidget(self.runtime_options_button)
        runtime_row.addStretch()
        form.addRow("Launch options", runtime_row)

        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self._mode_changed)
        executable_tab = QWidget()
        executable_form = QFormLayout(executable_tab)
        self.launch_option_combo = QComboBox()
        self.launch_option_combo.currentIndexChanged.connect(
            self._launch_option_changed
        )
        self.launch_option_label = QLabel("Steam launch option")
        executable_form.addRow(self.launch_option_label, self.launch_option_combo)
        self.exe_edit = QLineEdit()
        self.exe_edit.textChanged.connect(self._update_wait_target)
        self.exe_edit.textChanged.connect(self._sync_launch_option)
        exe_row = QHBoxLayout()
        exe_row.addWidget(self.exe_edit, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self.browse_executable)
        exe_row.addWidget(browse)
        executable_form.addRow("Executable", exe_row)
        self.admin_checkbox = QCheckBox("Run as administrator")
        executable_form.addRow("", self.admin_checkbox)
        self.tabs.addTab(executable_tab, "Executable")

        command_tab = QWidget()
        command_layout = QVBoxLayout(command_tab)
        preset_row = QHBoxLayout()
        self.command_edit = QLineEdit()
        for name, command in (
            ("Explorer", "wine explorer ."),
            ("Winecfg", "winecfg"),
            ("Regedit", "regedit"),
            ("CMD", "wineconsole cmd"),
        ):
            button = QPushButton(name)
            button.clicked.connect(
                lambda _checked=False, value=command: self.command_edit.setText(value)
            )
            preset_row.addWidget(button)
        self.command_edit.setPlaceholderText("wine explorer")
        self.command_edit.textChanged.connect(self._update_wait_target)
        command_layout.addLayout(preset_row)
        command_layout.addWidget(self.command_edit)
        self.tabs.addTab(command_tab, "Command")

        details = QWidget()
        details_form = QFormLayout(details)
        self.arguments_edit = QLineEdit()
        self.arguments_edit.textChanged.connect(self._sync_launch_option)
        self.arguments_edit.setPlaceholderText(
            'Arguments, e.g. --flag "value with spaces"'
        )
        self.working_edit = QLineEdit()
        self.working_edit.textChanged.connect(self._sync_launch_option)
        work_row = QHBoxLayout()
        work_row.addWidget(self.working_edit, 1)
        work_browse = QPushButton("Browse…")
        work_browse.clicked.connect(self.browse_working)
        work_row.addWidget(work_browse)
        self.online_fix_checkbox = QCheckBox("Apply online-fix overrides")
        self.online_fix_checkbox.toggled.connect(self._online_fix_toggled)
        self.wemod_checkbox = QCheckBox("Launch with WeMod")
        self.wemod_checkbox.toggled.connect(self._wemod_mode_changed)
        self.wemod_status = QLabel()
        self.wemod_status.setStyleSheet("color: palette(mid);")
        wemod_row = QHBoxLayout()
        wemod_row.addWidget(self.wemod_checkbox)
        wemod_row.addWidget(self.wemod_status, 1)
        self.configure_wemod_button = QPushButton("Configure…")
        self.configure_wemod_button.clicked.connect(
            lambda _checked=False: self.open_settings("integrations")
        )
        wemod_row.addWidget(self.configure_wemod_button)
        self.launch_wemod_button = QPushButton("Launch WeMod")
        self.launch_wemod_button.clicked.connect(self.launch_wemod)
        wemod_row.addWidget(self.launch_wemod_button)
        self.delete_wemod_button = QPushButton("Delete WeMod…")
        self.delete_wemod_button.clicked.connect(self.delete_wemod)
        wemod_row.addWidget(self.delete_wemod_button)
        self.environment_edit = QPlainTextEdit()
        self.environment_edit.setPlaceholderText("One NAME=value per line")
        self.environment_edit.setMaximumHeight(100)
        details_form.addRow("Arguments", self.arguments_edit)
        details_form.addRow("Working directory", work_row)
        details_form.addRow("", self.online_fix_checkbox)
        details_form.addRow("", wemod_row)
        details_form.addRow("Environment", self.environment_edit)

        self.followup_group = QGroupBox("Follow-up launch")
        self.followup_group.setCheckable(True)
        self.followup_group.setChecked(False)
        self.followup_group.toggled.connect(self._update_followup_launch_button)
        followup_form = QFormLayout(self.followup_group)
        self.wait_exe_edit = QLineEdit()
        self.wait_exe_edit.setPlaceholderText("Process name, e.g. Game.exe")
        wait_row = QHBoxLayout()
        wait_row.addWidget(self.wait_exe_edit, 1)
        self.wait_primary_checkbox = QCheckBox("Use first executable")
        self.wait_primary_checkbox.toggled.connect(self._update_wait_target)
        wait_row.addWidget(self.wait_primary_checkbox)
        self.followup_delay_spin = QDoubleSpinBox()
        self.followup_delay_spin.setRange(0, 86400)
        self.followup_delay_spin.setDecimals(1)
        self.followup_delay_spin.setSuffix(" seconds")
        self.followup_mode_combo = QComboBox()
        self.followup_mode_combo.addItem("Executable", "executable")
        self.followup_mode_combo.addItem("Command", "command")
        self.followup_mode_combo.currentIndexChanged.connect(
            self._followup_mode_changed
        )
        self.followup_target_edit = QLineEdit()
        target_row = QHBoxLayout()
        target_row.addWidget(self.followup_target_edit, 1)
        self.followup_browse_button = QPushButton("Browse…")
        self.followup_browse_button.clicked.connect(self.browse_followup)
        target_row.addWidget(self.followup_browse_button)
        self.followup_arguments_edit = QLineEdit()
        self.followup_admin_checkbox = QCheckBox("Run follow-up as administrator")
        self.followup_launch_now_button = QPushButton("Launch follow-up now")
        self.followup_launch_now_button.clicked.connect(self.launch_followup_now)
        followup_form.addRow("Wait for", wait_row)
        followup_form.addRow("Then wait", self.followup_delay_spin)
        followup_form.addRow("Launch type", self.followup_mode_combo)
        followup_form.addRow("Executable / command", target_row)
        followup_form.addRow("Arguments", self.followup_arguments_edit)
        actions = QHBoxLayout()
        actions.addWidget(self.followup_admin_checkbox)
        actions.addStretch()
        actions.addWidget(self.followup_launch_now_button)
        followup_form.addRow("", actions)

        editor = QWidget()
        editor_layout = QVBoxLayout(editor)
        editor_layout.addWidget(top)
        editor_layout.addWidget(self.tabs)
        editor_layout.addWidget(details)
        editor_layout.addWidget(self.followup_group)
        editor_layout.addStretch()
        editor_scroll = QScrollArea()
        editor_scroll.setWidgetResizable(True)
        editor_scroll.setWidget(editor)

        log_widget = QWidget()
        log_layout = QVBoxLayout(log_widget)
        log_controls = QHBoxLayout()
        self.status = QLabel("Ready")
        log_controls.addWidget(self.status, 1)
        self.launch_button = QPushButton("Launch")
        self.launch_button.setDefault(True)
        self.launch_button.clicked.connect(self.launch)
        log_controls.addWidget(self.launch_button)
        self.stop_game_button = QPushButton("Stop Game")
        self.stop_game_button.setToolTip(
            "Stop the primary session for the selected game"
        )
        self.stop_game_button.clicked.connect(self.stop_game)
        log_controls.addWidget(self.stop_game_button)
        self.stop_followup_button = QPushButton("Stop Follow-up")
        self.stop_followup_button.setToolTip(
            "Stop follow-up sessions for the selected game"
        )
        self.stop_followup_button.clicked.connect(self.stop_followup)
        log_controls.addWidget(self.stop_followup_button)
        self.stop_all_button = QPushButton("Stop All for Game")
        self.stop_all_button.setToolTip("Stop every session for the selected game")
        self.stop_all_button.clicked.connect(self.stop_all)
        log_controls.addWidget(self.stop_all_button)
        self.clear_log_button = QPushButton("Clear")
        self.clear_log_button.setToolTip("Clear the selected game's console")
        self.clear_log_button.clicked.connect(self.clear_console)
        log_controls.addWidget(self.clear_log_button)
        self.copy_log_button = QPushButton("Copy")
        self.copy_log_button.setToolTip("Copy the selected game's console")
        self.copy_log_button.clicked.connect(self.copy_console)
        log_controls.addWidget(self.copy_log_button)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        log_layout.addLayout(log_controls)
        log_layout.addWidget(self.log)

        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(editor_scroll)
        splitter.addWidget(log_widget)
        splitter.setSizes([535, 225])
        self.setCentralWidget(self.library.wrap_central(splitter))
        self._followup_mode_changed()
        self._update_session_buttons([])

    def _account_steam_root(self) -> Path | None:
        return next(
            (
                root
                for root in self.steam_roots
                if (root / "config" / "loginusers.vdf").is_file()
                and (root / "config" / "config.vdf").is_file()
            ),
            None,
        )

    @staticmethod
    def _steam_executable(steam_root: Path) -> list[str] | None:
        """Command that runs the Steam client owning ``steam_root``."""
        command = steam_client_command(steam_root)
        program = command[0]
        if "/" in program:
            return command if Path(program).is_file() else None
        return command if shutil.which(program) else None

    @staticmethod
    def _start_steam(command: list[str]) -> None:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def switch_steam_account(self) -> None:
        if getattr(self, "_switching_steam_account", False):
            return
        if self.sessions.active():
            QMessageBox.warning(
                self,
                "Sessions are running",
                "Stop all Proton Launcher sessions before switching Steam accounts.",
            )
            return
        steam_root = self._account_steam_root()
        if steam_root is None:
            QMessageBox.warning(
                self,
                "Steam accounts unavailable",
                "No Steam installation with saved account data was found.",
            )
            return
        try:
            state = load_account_state(steam_root)
        except ValueError as error:
            QMessageBox.warning(self, "Steam accounts unavailable", str(error))
            return

        dialog = SteamAccountDialog(state, self)
        if dialog.exec() != QDialog.Accepted:
            return
        steam_id = dialog.selected_steam_id()
        disable_shaders = dialog.disable_shader_cache.isChecked()
        # Steam rewrites these files while it runs, so re-read before deciding
        # that nothing changed.
        try:
            state = load_account_state(steam_root)
        except ValueError as error:
            QMessageBox.warning(self, "Steam accounts unavailable", str(error))
            return
        target = next(
            (account for account in state.accounts if account.steam_id == steam_id),
            None,
        )
        if target is None:
            QMessageBox.warning(
                self,
                "Steam accounts unavailable",
                "The selected account is no longer saved by Steam.",
            )
            return
        if (
            steam_id == state.current_steam_id
            and disable_shaders == state.shader_cache_disabled
        ):
            self.status.setText("Steam account settings are unchanged")
            return

        warning = (
            f"Switch Steam to {target.label}?\n\n"
            "Steam and any games it manages will close. Proton Launcher will update "
            "only Steam's saved-account selector and shader pre-caching setting, "
            "then restart Steam."
        )
        if not target.remember_password:
            warning += "\n\nSteam may ask you to sign in to this account."
        answer = QMessageBox.warning(
            self,
            "Switch Steam account?",
            warning,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        executable = self._steam_executable(steam_root)
        if not executable:
            QMessageBox.warning(
                self, "Steam unavailable", "The Steam executable could not be found."
            )
            return
        was_running = steam_is_running(steam_root)
        progress = QProgressDialog("Closing Steam…", "", 0, 0, self)
        progress.setWindowTitle("Switch Steam account")
        progress.setWindowModality(Qt.ApplicationModal)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        # Without an explicit show the dialog waits Qt's 4 s delay, and the
        # processEvents() loop below would leave the main window clickable.
        progress.show()
        QApplication.processEvents()
        self._switching_steam_account = True
        try:
            if was_running:
                shutdown = subprocess.Popen(
                    [*executable, "-shutdown"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 30
                while steam_is_running(steam_root) and time.monotonic() < deadline:
                    shutdown.poll()
                    QApplication.processEvents()
                    time.sleep(0.1)
                if shutdown.poll() is None:
                    shutdown.terminate()
                    try:
                        shutdown.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        shutdown.kill()
                        shutdown.wait()
                if steam_is_running(steam_root):
                    raise ValueError(
                        "Steam did not close within 30 seconds. No settings were changed."
                    )
            progress.setLabelText("Updating Steam account settings…")
            QApplication.processEvents()
            switch_account(steam_root, steam_id, disable_shaders)
            progress.setLabelText("Restarting Steam…")
            QApplication.processEvents()
            self._start_steam(executable)
        except (OSError, ValueError) as error:
            if was_running and not steam_is_running(steam_root):
                try:
                    self._start_steam(executable)
                except OSError:
                    pass
            QMessageBox.critical(self, "Could not switch Steam account", str(error))
            self._log(f"Steam account switch failed: {error}")
            return
        finally:
            self._switching_steam_account = False
            progress.close()

        shader_status = "disabled" if disable_shaders else "enabled"
        self.status.setText(f"Steam is restarting as {target.label}")
        self._log(
            f"Switched Steam account to {target.label}; shader pre-caching {shader_status}"
        )

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        menu = self.tray.contextMenu() or None
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        show_action = menu.addAction("Show Proton Launcher")
        show_action.triggered.connect(self._show_from_tray)
        menu.addSeparator()
        self.tray_stop_game = menu.addAction("Stop Game")
        self.tray_stop_game.triggered.connect(self.stop_game)
        self.tray_stop_followup = menu.addAction("Stop Follow-up")
        self.tray_stop_followup.triggered.connect(self.stop_followup)
        self.tray_stop_all = menu.addAction("Stop All for Selected Game")
        self.tray_stop_all.triggered.connect(self.stop_all)
        menu.addSeparator()
        keep = menu.addAction("Quit and keep sessions")
        keep.triggered.connect(self._quit_keep_sessions)
        stop = menu.addAction("Stop all and quit")
        stop.triggered.connect(self._stop_and_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: (
                self._show_from_tray() if reason == QSystemTrayIcon.Trigger else None
            )
        )
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def _connect_profile_signals(self) -> None:
        for widget in (
            self.exe_edit,
            self.command_edit,
            self.arguments_edit,
            self.working_edit,
            self.overlay_app_id_edit,
            self.wait_exe_edit,
            self.followup_target_edit,
            self.followup_arguments_edit,
        ):
            widget.textChanged.connect(self._field_changed)
        self.environment_edit.textChanged.connect(self._field_changed)
        for widget in (
            self.admin_checkbox,
            self.steam_launch_checkbox,
            self.overlay_checkbox,
            self.online_fix_checkbox,
            self.wemod_checkbox,
            self.gamemode_checkbox,
            self.mangohud_checkbox,
            self.gamescope_checkbox,
            self.wayland_checkbox,
            self.followup_group,
            self.wait_primary_checkbox,
            self.followup_admin_checkbox,
        ):
            widget.toggled.connect(self._field_changed)
        self.proton_combo.currentIndexChanged.connect(self._field_changed)
        self.tabs.currentChanged.connect(self._field_changed)
        self.followup_mode_combo.currentIndexChanged.connect(self._field_changed)
        self.followup_delay_spin.valueChanged.connect(self._field_changed)

    def refresh(self) -> None:
        self.protondb_app_ids.clear()
        selected = (
            self.game_combo.currentData()
            if self.game_combo.count()
            else self.store.data["last_game"]
        )
        settings = self.store.settings
        self.games, issues = discover_games(
            settings["custom_steam_roots"], settings["custom_libraries"]
        )
        self.steam_roots = discover_steam_roots(settings["custom_steam_roots"])
        self.libraries = []
        for root in self.steam_roots:
            self.libraries.extend(
                discover_libraries(root, settings["custom_libraries"])
            )
        # "Add game…" entries now; Heroic, Lutris and Bottles games arrive from
        # a background scan.
        self.games.extend(
            self.external_library.games(self.steam_roots, str(selected or ""))
        )
        self.protons, proton_issues = discover_protons(
            settings["custom_proton_locations"], self.steam_roots, self.libraries
        )
        self.steam_default_tool = discover_steam_default_tool(self.steam_roots)
        self.default_proton, warning = resolve_proton_choice(
            self.protons, settings["default_proton"], self.steam_default_tool
        )
        self.icon_cache.clear()
        self.library.library_reloaded()
        self._populate_game_combo(selected)
        self.proton_count_label.setText(f"{len(self.protons)} Proton versions")
        for issue in [*issues, *proton_issues]:
            self._log(f"Discovery warning: {issue.path}: {issue.message}")
        if warning:
            self._log(f"Proton default warning: {warning}")
        self.game_changed()
        self._update_wemod_status()

    def current_game(self) -> GameEntry | None:
        key = self.game_combo.currentData()
        return next((game for game in self.games if game.key == key), None)

    def _update_protondb_rating(self, game: GameEntry | None) -> None:
        app_id = None
        if game:
            if game.key not in self.protondb_app_ids:
                self.protondb_app_ids[game.key] = protondb_app_id(game)
            app_id = self.protondb_app_ids[game.key]
        self.current_protondb_app_id = app_id
        self.protondb_tips_action.setEnabled(bool(app_id))
        self.protondb_tips_button.setEnabled(bool(app_id))
        if not app_id:
            self.protondb_button.setText("ProtonDB")
            tooltip = (
                "No Steam App ID was found for this non-Steam game."
                if game
                else "Select a game to view its ProtonDB rating."
            )
            self.protondb_button.setToolTip(tooltip)
            self.protondb_button.setEnabled(False)
            return

        self.protondb_button.setEnabled(True)
        cached, rating, fresh = self.protondb_cache.lookup(app_id)
        if cached:
            self.protondb_button.setText(f"ProtonDB: {rating or 'Unrated'}")
            self.protondb_button.setToolTip(
                "Click to open this game's ProtonDB page."
                if fresh
                else "Showing a cached rating while ProtonDB is refreshed."
            )
            if fresh:
                return

        if not cached:
            self.protondb_button.setText("ProtonDB: Loading…")
            self.protondb_button.setToolTip(
                "Loading the ProtonDB rating. Click to open the game page."
            )
        if app_id in self.protondb_pending:
            return
        self.protondb_pending.add(app_id)
        request = QNetworkRequest(QUrl(summary_url(app_id)))
        request.setTransferTimeout(10_000)
        request.setHeader(QNetworkRequest.UserAgentHeader, "Proton Launcher/1.0")
        reply = self.protondb_network.get(request)
        reply.finished.connect(
            lambda app_id=app_id, current_reply=reply: self._protondb_finished(
                app_id, current_reply
            )
        )

    def _protondb_finished(self, app_id: int, reply: QNetworkReply) -> None:
        self.protondb_pending.discard(app_id)
        error = reply.error()
        status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
        if error == QNetworkReply.NoError:
            self.protondb_cache.put(app_id, parse_rating(bytes(reply.readAll())))
        elif status == 404:
            self.protondb_cache.put(app_id, None)
        reply.deleteLater()
        self.library.rating_changed()

        game = self.current_game()
        if not game or self.current_protondb_app_id != app_id:
            return
        if error != QNetworkReply.NoError and status != 404:
            cached, rating, _fresh = self.protondb_cache.lookup(app_id)
            if cached:
                self.protondb_button.setText(f"ProtonDB: {rating or 'Unrated'}")
                self.protondb_button.setToolTip(
                    "Showing a cached rating because ProtonDB could not be reached."
                )
            else:
                self.protondb_button.setText("ProtonDB: Offline")
                self.protondb_button.setToolTip(
                    "The rating could not be loaded. Click to open the game page."
                )
            return
        self._update_protondb_rating(game)

    def open_protondb(self) -> None:
        if not self.current_game() or not self.current_protondb_app_id:
            return
        if not QDesktopServices.openUrl(QUrl(game_url(self.current_protondb_app_id))):
            self.status.setText("Could not open the ProtonDB page")

    def open_protondb_tips(self) -> None:
        game = self.current_game()
        app_id = self.current_protondb_app_id
        if not game or not app_id:
            return
        dialog = ProtonDBTipsDialog(game.name, app_id, self.protons, self)
        try:
            accepted = dialog.exec() == QDialog.Accepted
            report = dialog.chosen_report
            name = dialog.profile_name
            names = dialog.names
        finally:
            dialog.deleteLater()
        if not accepted or report is None or not self._resolve_profile_switch():
            return
        existing = [profile.name for profile in self.store.profiles(game.key)]
        name = unique_profile_name(name, existing)
        base = report_base_profile(game, name, self.current_profile)
        result = profile_from_report(base, report, self.protons, names)
        # A new ID: never overwrites an existing profile.
        self.store.put_profile(result.profile)
        self.game_changed()
        self.profile_combo.setCurrentIndex(
            self.profile_combo.findData(result.profile.id)
        )
        self.status.setText(f"Created {name} from a ProtonDB report")
        QMessageBox.information(
            self, "Profile created", f"Created “{name}”.\n\n{result.summary_text()}"
        )

    def _update_skip_update_button(self, game: GameEntry | None) -> None:
        available = bool(
            game
            and game.source == GameSource.STEAM
            and appmanifest_path(game).is_file()
        )
        self.skip_update_button.setEnabled(available)
        self.skip_update_button.setToolTip(
            "Set this game's Steam appmanifest StateFlags value to 4"
            if available
            else "Only available for installed Steam games"
        )

    def skip_update(self) -> None:
        game = self.current_game()
        if not game or game.source != GameSource.STEAM:
            return
        manifest = appmanifest_path(game)
        answer = QMessageBox.warning(
            self,
            "Skip Steam update?",
            f"Set StateFlags to 4 for “{game.name}”?\n\n"
            f"This edits:\n{manifest}\n\n"
            "Completely exit Steam first. If Steam is running, it may overwrite "
            "the change.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            set_manifest_state_flags(game)
        except ValueError as error:
            QMessageBox.critical(self, "Could not skip update", str(error))
            self._log(f"Skip update failed: {error}")
            return
        self.status.setText(f"Set StateFlags to 4 for {game.name}")
        self._log(f"Set StateFlags to 4 in {manifest}")

    def skip_all_updates(self) -> None:
        games = [
            game
            for game in self.games
            if game.source == GameSource.STEAM and appmanifest_path(game).is_file()
        ]
        if not games:
            QMessageBox.information(
                self, "No Steam games", "No installed Steam appmanifests were found."
            )
            return
        answer = QMessageBox.warning(
            self,
            "Skip updates for all Steam games?",
            f"Set StateFlags to 4 in {len(games)} installed game manifests?\n\n"
            "Completely exit Steam first. Steam can overwrite these changes while "
            "it is running.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        updated: list[Path] = []
        failures: list[str] = []
        progress = QProgressDialog(
            "Updating Steam appmanifests…", "Cancel", 0, len(games), self
        )
        progress.setWindowTitle("Skip all updates")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        cancelled = False
        try:
            for index, game in enumerate(games):
                progress.setLabelText(f"Updating {game.name}")
                progress.setValue(index)
                QApplication.processEvents()
                if progress.wasCanceled():
                    cancelled = True
                    break
                try:
                    updated.append(set_manifest_state_flags(game))
                except ValueError as error:
                    failures.append(f"{game.name}: {error}")
        finally:
            progress.close()
        self._log(f"Set StateFlags to 4 in {len(updated)} Steam appmanifests")
        if failures:
            QMessageBox.warning(
                self,
                "Some manifests could not be changed",
                "\n".join(failures),
            )
            self._log("Skip all updates failures:\n" + "\n".join(failures))
        self.status.setText(
            f"Changed {len(updated)} Steam appmanifests"
            + (f"; {len(failures)} failed" if failures else "")
            + ("; canceled" if cancelled else "")
        )

    def game_changed(self, *_args) -> None:
        if self.autosave_timer.isActive() and self.current_profile:
            self._autosave_default()
        game = self.current_game()
        self._update_library_widgets(game)
        if not game:
            self.game_combo.setToolTip("")
            self._render_console()
            self._update_protondb_rating(None)
            self._update_skip_update_button(None)
            self._update_wemod_status()
            self.active_session_signature = None
            self._update_session_view(self.active_sessions)
            return
        if self.named_profile_dirty and self.current_profile:
            # Also fires when the game is unchanged: Refresh and "New profile"
            # re-enter here and would otherwise reload over unsaved edits.
            old_game = self._profile_game()
            answer = QMessageBox.question(
                self,
                "Unsaved profile",
                f"Save changes to “{self.current_profile.name}”?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
                QMessageBox.Save,
            )
            old_index = self.game_combo.findData(self.current_profile.game_key)
            if answer == QMessageBox.Cancel and old_index >= 0:
                self.game_combo.blockSignals(True)
                self.game_combo.setCurrentIndex(old_index)
                self.game_combo.blockSignals(False)
                # The favourite star and the sidebar follow the old game again.
                self._update_library_widgets(self.current_game())
                return
            if answer in (QMessageBox.Save, QMessageBox.Cancel):
                # Cancel cannot keep editing a game that is no longer listed,
                # so it saves rather than dropping the edits.
                self._save_current_profile(
                    old_game, game_key=self.current_profile.game_key
                )
            self.named_profile_dirty = False
        self.store.data["last_game"] = game.key
        self.game_combo.setToolTip(game.label)
        self._render_console()
        self._update_protondb_rating(game)
        self._update_skip_update_button(game)
        template = LaunchProfile(
            DEFAULT_PROFILE_ID,
            "Default",
            game.key,
            executable=game.shortcut_exe or game.default_executable,
            arguments=game.default_arguments,
            working_directory=game.shortcut_start_dir,
            overlay_app_id=game.default_overlay_app_id,
            use_default_proton=not game.default_uses_native_runtime,
            use_native_runtime=game.default_uses_native_runtime,
        )
        # Prefixes not created by Steam (shortcuts, other launchers' games)
        # keep the Proton that created them.
        if game.source != GameSource.STEAM:
            existing = self.store.data["games"].get(game.key, {})
            override = str(existing.get("prefix_override", ""))
            prefix = (
                Path(override).expanduser() if override else game.default_prefix
            ).resolve(strict=False)
            metadata = read_prefix_metadata(prefix, self.protons)
            if metadata.state == "known" and metadata.proton_root:
                initialized_proton = next(
                    (
                        proton
                        for proton in self.protons
                        if proton.root.resolve(strict=False)
                        == metadata.proton_root.resolve(strict=False)
                    ),
                    None,
                )
                if initialized_proton:
                    template.proton_path = str(initialized_proton.launcher)
                    template.use_default_proton = False
        self.store.ensure_game(game.key, template)
        game_data = self.store.game_data(game.key)
        profiles = self.store.profiles(game.key)
        profiles.sort(
            key=lambda item: (item.id != DEFAULT_PROFILE_ID, item.name.casefold())
        )
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        for profile in profiles:
            self.profile_combo.addItem(profile.name, profile.id)
        wanted = game_data.get("last_profile_id", DEFAULT_PROFILE_ID)
        self.profile_combo.setCurrentIndex(max(0, self.profile_combo.findData(wanted)))
        self.profile_combo.blockSignals(False)
        selected = next(
            (item for item in profiles if item.id == self.profile_combo.currentData()),
            profiles[0],
        )
        self.load_profile(selected)
        self._update_prefix_badge()
        self._update_wemod_status()
        self.active_session_signature = None
        self._update_session_view(self.active_sessions)

    def profile_changed(self, *_args) -> None:
        game = self.current_game()
        if not game or self.loading_profile:
            return
        if (
            self.autosave_timer.isActive()
            and self.current_profile
            and self.current_profile.id == DEFAULT_PROFILE_ID
        ):
            self._autosave_default()
        if (
            self.named_profile_dirty
            and self.current_profile
            and self.current_profile.id != DEFAULT_PROFILE_ID
        ):
            answer = QMessageBox.question(
                self,
                "Unsaved profile",
                f"Save changes to “{self.current_profile.name}”?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
                QMessageBox.Save,
            )
            if answer == QMessageBox.Cancel:
                self.profile_combo.blockSignals(True)
                self.profile_combo.setCurrentIndex(
                    self.profile_combo.findData(self.current_profile.id)
                )
                self.profile_combo.blockSignals(False)
                return
            if answer == QMessageBox.Save:
                self._save_current_profile()
        profile_id = self.profile_combo.currentData()
        profile = next(
            (item for item in self.store.profiles(game.key) if item.id == profile_id),
            None,
        )
        if profile:
            self.store.game_data(game.key)["last_profile_id"] = profile.id
            self.store.save()
            self.load_profile(profile)

    def load_profile(self, profile: LaunchProfile) -> None:
        self.loading_profile = True
        self.current_profile = profile
        self.tabs.setCurrentIndex(0 if profile.mode == "executable" else 1)
        self.exe_edit.setText(profile.executable)
        self.command_edit.setText(profile.command)
        self.arguments_edit.setText(profile.arguments)
        self.working_edit.setText(profile.working_directory)
        self.environment_edit.setPlainText(profile.environment_text)
        self.admin_checkbox.setChecked(profile.run_as_admin)
        self.steam_launch_checkbox.setChecked(profile.launch_through_steam)
        self.overlay_checkbox.setChecked(profile.inject_steam_overlay)
        self.overlay_app_id_edit.setText(profile.overlay_app_id)
        self.online_fix_checkbox.setChecked(profile.apply_online_fix)
        self.wemod_checkbox.setChecked(profile.launch_wemod)
        self.gamemode_checkbox.setChecked(profile.enable_gamemode)
        self.mangohud_checkbox.setChecked(profile.enable_mangohud)
        self.gamescope_checkbox.setChecked(profile.enable_gamescope)
        self.wayland_checkbox.setChecked(profile.enable_wayland or profile.enable_hdr)
        self.runtime_option_values = {
            field: getattr(profile, field) for field in RUNTIME_OPTION_FIELDS
        }
        self.followup_group.setChecked(profile.followup_enabled)
        self.wait_exe_edit.setText(profile.wait_for_executable)
        self.wait_primary_checkbox.setChecked(profile.wait_for_primary_executable)
        self.followup_delay_spin.setValue(profile.followup_delay)
        self.followup_mode_combo.setCurrentIndex(
            max(0, self.followup_mode_combo.findData(profile.followup_mode))
        )
        self.followup_target_edit.setText(
            profile.followup_executable
            if profile.followup_mode == "executable"
            else profile.followup_command
        )
        self.followup_arguments_edit.setText(profile.followup_arguments)
        self.followup_admin_checkbox.setChecked(profile.followup_run_as_admin)
        self._populate_launch_options(profile)
        self._populate_proton_combo(profile)
        self.loading_profile = False
        self.named_profile_dirty = False
        self._update_profile_buttons()
        self._steam_launch_mode_changed()
        self._followup_mode_changed()
        self._proton_mode_changed()

    def _populate_launch_options(self, profile: LaunchProfile) -> None:
        game = self.current_game()
        options = game.launch_options if game else ()
        self.launch_option_combo.blockSignals(True)
        self.launch_option_combo.clear()
        for index, option in enumerate(options):
            label = (
                option.label if option.available else f"{option.label} (unavailable)"
            )
            self.launch_option_combo.addItem(label, index)
            tooltip = "\n".join(
                value for value in (option.executable, option.arguments) if value
            )
            if not option.available:
                tooltip = f"Executable not found\n{tooltip}"
            self.launch_option_combo.setItemData(index, tooltip, Qt.ToolTipRole)
            item = self.launch_option_combo.model().item(index)
            if item is not None:
                item.setEnabled(option.available)
        if options:
            self.launch_option_combo.addItem("Custom executable", None)
        visible = len(options) > 1
        self.launch_option_label.setVisible(visible)
        self.launch_option_combo.setVisible(visible)

        selected = self._matching_launch_option(
            profile.executable,
            profile.arguments,
            profile.working_directory,
        )
        if selected is None and not profile.executable.strip() and options:
            selected = next(
                (index for index, option in enumerate(options) if option.available),
                None,
            )
            if selected is not None:
                option = options[selected]
                self.exe_edit.setText(option.executable)
                self.arguments_edit.setText(option.arguments)
                self.working_edit.setText(option.working_directory)
        self.launch_option_combo.setCurrentIndex(
            selected if selected is not None else self.launch_option_combo.count() - 1
        )
        self.launch_option_combo.blockSignals(False)

    def _matching_launch_option(
        self, executable: str, arguments: str, working_directory: str
    ) -> int | None:
        game = self.current_game()
        if not game or not executable.strip():
            return None
        executable_path = Path(executable).expanduser().resolve(strict=False)
        for index, option in enumerate(game.launch_options):
            if Path(option.executable).resolve(strict=False) != executable_path:
                continue
            if option.arguments.strip() != arguments.strip():
                continue
            if option.working_directory and (
                Path(option.working_directory).resolve(strict=False)
                != Path(working_directory).expanduser().resolve(strict=False)
            ):
                continue
            return index
        return None

    def _sync_launch_option(self, *_args) -> None:
        if self.loading_profile or self.selecting_launch_option:
            return
        game = self.current_game()
        if not game or not game.launch_options:
            return
        selected = self._matching_launch_option(
            self.exe_edit.text(),
            self.arguments_edit.text(),
            self.working_edit.text(),
        )
        self.launch_option_combo.blockSignals(True)
        self.launch_option_combo.setCurrentIndex(
            selected if selected is not None else self.launch_option_combo.count() - 1
        )
        self.launch_option_combo.blockSignals(False)

    def _launch_option_changed(self, index: int) -> None:
        game = self.current_game()
        option_index = self.launch_option_combo.itemData(index)
        if self.loading_profile or not game or option_index is None:
            return
        if not 0 <= option_index < len(game.launch_options):
            return
        option = game.launch_options[option_index]
        if not option.available:
            return
        self.selecting_launch_option = True
        try:
            self.exe_edit.setText(option.executable)
            self.arguments_edit.setText(option.arguments)
            self.working_edit.setText(option.working_directory)
        finally:
            self.selecting_launch_option = False

    def _populate_proton_combo(self, profile: LaunchProfile) -> None:
        self.proton_combo.blockSignals(True)
        self.proton_combo.clear()
        default_name = (
            self.default_proton.display_name if self.default_proton else "Unavailable"
        )
        self.proton_combo.addItem(f"Launcher default: {default_name}", "__default__")
        self.proton_combo.addItem("No Proton (native Linux)", "__native__")
        for proton in self.protons:
            self.proton_combo.addItem(proton.display_name, str(proton.launcher))
        wanted = (
            "__native__"
            if profile.use_native_runtime
            else "__default__" if profile.use_default_proton else profile.proton_path
        )
        index = self.proton_combo.findData(wanted)
        if index < 0 and wanted not in ("__default__", "__native__", ""):
            # Keep a Proton path that is not currently discovered (for example
            # on an unmounted drive) so an autosave cannot erase the choice.
            self.proton_combo.addItem(f"{wanted} (not found)", wanted)
            index = self.proton_combo.count() - 1
        self.proton_combo.setCurrentIndex(max(0, index))
        self.proton_combo.blockSignals(False)
        self._update_proton_tooltip()

    def _profile_from_ui(
        self,
        name: str | None = None,
        new_id: bool = False,
        game_override: GameEntry | None = None,
        game_key: str = "",
    ) -> LaunchProfile:
        game = game_override or self.current_game()
        if not game and not game_key:
            raise ValueError("Choose a game")
        current = self.current_profile
        followup_mode = str(self.followup_mode_combo.currentData())
        proton_data = str(self.proton_combo.currentData() or "__default__")
        return LaunchProfile(
            id=str(uuid.uuid4()) if new_id or not current else current.id,
            name=name or (current.name if current else "Profile"),
            game_key=game_key or game.key,
            proton_path=(
                "" if proton_data in {"__default__", "__native__"} else proton_data
            ),
            use_default_proton=proton_data == "__default__",
            use_native_runtime=proton_data == "__native__",
            mode="executable" if self.tabs.currentIndex() == 0 else "command",
            executable=self.exe_edit.text(),
            command=self.command_edit.text(),
            arguments=self.arguments_edit.text(),
            working_directory=self.working_edit.text(),
            environment_text=self.environment_edit.toPlainText(),
            run_as_admin=self.admin_checkbox.isChecked(),
            launch_through_steam=self.steam_launch_checkbox.isChecked(),
            inject_steam_overlay=self.overlay_checkbox.isChecked(),
            overlay_app_id=self.overlay_app_id_edit.text().strip(),
            apply_online_fix=self.online_fix_checkbox.isChecked(),
            launch_wemod=self.wemod_checkbox.isChecked(),
            enable_gamemode=self.gamemode_checkbox.isChecked(),
            enable_mangohud=self.mangohud_checkbox.isChecked(),
            enable_gamescope=self.gamescope_checkbox.isChecked(),
            enable_wayland=self.wayland_checkbox.isChecked(),
            **self.runtime_option_values,
            followup_enabled=self.followup_group.isChecked(),
            wait_for_executable=self.wait_exe_edit.text().strip(),
            wait_for_primary_executable=self.wait_primary_checkbox.isChecked(),
            followup_delay=self.followup_delay_spin.value(),
            followup_mode=followup_mode,
            followup_executable=(
                self.followup_target_edit.text()
                if followup_mode == "executable"
                else ""
            ),
            followup_command=(
                self.followup_target_edit.text() if followup_mode == "command" else ""
            ),
            followup_arguments=self.followup_arguments_edit.text(),
            followup_run_as_admin=self.followup_admin_checkbox.isChecked(),
            # No editor field: set by the Profile prefix menu.
            profile_prefix=current.profile_prefix if current else "",
        )

    def _resolved_profile(self, profile: LaunchProfile) -> LaunchProfile:
        if profile.use_native_runtime or profile.launch_through_steam:
            # Steam picks its own compatibility tool for a Steam launch.
            return replace(profile, proton_path="")
        if not profile.use_default_proton:
            return profile
        if not self.default_proton:
            raise ValueError("No default Proton installation is available")
        return replace(profile, proton_path=str(self.default_proton.launcher))

    def _field_changed(self, *_args) -> None:
        if self.loading_profile or not self.current_profile:
            return
        if self.current_profile.id == DEFAULT_PROFILE_ID:
            self.autosave_timer.start()
            self.status.setText("Default profile changed…")
        else:
            self.named_profile_dirty = True
            index = self.profile_combo.currentIndex()
            if index >= 0 and not self.profile_combo.itemText(index).endswith(" *"):
                self.profile_combo.setItemText(index, f"{self.current_profile.name} *")
            self._update_profile_buttons()

    def _autosave_default(self) -> None:
        if not self.current_profile or self.current_profile.id != DEFAULT_PROFILE_ID:
            return
        game = next(
            (item for item in self.games if item.key == self.current_profile.game_key),
            None,
        )
        if not game:
            return
        self.autosave_timer.stop()
        profile = self._profile_from_ui(name="Default", game_override=game)
        profile.id = DEFAULT_PROFILE_ID
        self.store.put_profile(profile)
        self.current_profile = profile
        self.status.setText("Default profile saved")

    def new_profile(self) -> None:
        game = self.current_game()
        if not game:
            return
        if not self._resolve_profile_switch():
            return
        name, ok = QInputDialog.getText(self, "New profile", "Name")
        if not ok or not name.strip():
            return
        profile = LaunchProfile(
            str(uuid.uuid4()),
            name.strip(),
            game.key,
            executable=game.shortcut_exe or game.default_executable,
            arguments=game.default_arguments,
            working_directory=game.shortcut_start_dir,
            overlay_app_id=game.default_overlay_app_id,
            use_default_proton=not game.default_uses_native_runtime,
            use_native_runtime=game.default_uses_native_runtime,
        )
        # Settings → New game defaults also apply to a new, blank profile.
        profile = apply_new_game_defaults(
            profile, self.store.settings.get("new_game_defaults")
        )
        self.store.put_profile(profile)
        self.game_changed()
        self.profile_combo.setCurrentIndex(self.profile_combo.findData(profile.id))

    def _save_current_profile(
        self, game_override: GameEntry | None = None, game_key: str = ""
    ) -> None:
        # Without the game (e.g. its library was removed), the key keeps the
        # edits in that game's stored profiles.
        profile = self._profile_from_ui(
            game_override=game_override,
            game_key="" if game_override else game_key,
        )
        self.store.put_profile(profile)
        self.current_profile = profile
        self.named_profile_dirty = False
        index = self.profile_combo.findData(profile.id)
        if index >= 0:
            self.profile_combo.setItemText(index, profile.name)
        self._update_profile_buttons()
        self.status.setText(f"Saved {profile.name}")

    def _resolve_profile_switch(self) -> bool:
        """Save or discard unsaved named-profile edits before switching."""
        if self.autosave_timer.isActive():
            self._autosave_default()
        if not (
            self.named_profile_dirty
            and self.current_profile
            and self.current_profile.id != DEFAULT_PROFILE_ID
        ):
            return True
        answer = QMessageBox.question(
            self,
            "Unsaved profile",
            f"Save changes to “{self.current_profile.name}”?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Cancel:
            return False
        if answer == QMessageBox.Save:
            self._save_current_profile(
                self._profile_game(), game_key=self.current_profile.game_key
            )
        self.named_profile_dirty = False
        return True

    def save_profile(self) -> None:
        if not self.current_profile or self.current_profile.id == DEFAULT_PROFILE_ID:
            self._autosave_default()
            return
        self._save_current_profile()

    def duplicate_profile(self) -> None:
        if not self.current_profile:
            return
        name, ok = QInputDialog.getText(
            self,
            "Duplicate profile",
            "New name",
            text=f"{self.current_profile.name} copy",
        )
        if not ok or not name.strip():
            return
        profile = self._profile_from_ui(name.strip(), True)
        # The copy carries the unsaved edits; settle the original first so
        # game_changed() does not ask again (or get cancelled half-way).
        if not self._resolve_profile_switch():
            return
        self.store.put_profile(profile)
        self.game_changed()
        self.profile_combo.setCurrentIndex(self.profile_combo.findData(profile.id))

    def delete_profile(self) -> None:
        if not self.current_profile or self.current_profile.id == DEFAULT_PROFILE_ID:
            return
        if (
            QMessageBox.question(
                self, "Delete profile", f"Delete “{self.current_profile.name}”?"
            )
            == QMessageBox.Yes
        ):
            self.store.delete_profile(self.current_profile)
            # The deleted profile's edits must not trigger a "Save changes?"
            # prompt, which would write it back.
            self.named_profile_dirty = False
            self.current_profile = None
            self.game_changed()

    def _update_profile_buttons(self) -> None:
        is_default = bool(
            self.current_profile and self.current_profile.id == DEFAULT_PROFILE_ID
        )
        self.save_button.setEnabled(not is_default and self.named_profile_dirty)
        self.delete_button.setEnabled(not is_default)

    def launch(self, interactive: bool = True) -> bool:
        """Launch the selected profile.

        ``interactive=False`` is for requests forwarded from another process:
        it never opens a modal dialog, so the caller gets an answer, and it
        leaves the reason in ``last_launch_error``. A launch requested while
        another one is still starting is refused.
        """
        if self.launch_in_progress:
            self._refuse_concurrent_launch(interactive)
            return False
        self.launch_in_progress = True
        try:
            return self._launch(interactive)
        finally:
            self.launch_in_progress = False

    def _refuse_concurrent_launch(self, interactive: bool) -> str:
        message = "Another launch is already in progress; try again when it finished"
        self.last_launch_error = message
        self._log(f"Launch rejected: {message}")
        if interactive:
            QMessageBox.warning(self, "Cannot launch", message)
        return message

    def _launch(self, interactive: bool) -> bool:
        self.last_launch_error = ""
        followup_record = None
        try:
            game = self.current_game()
            if not game:
                raise ValueError("Choose a game")
            profile = self._resolved_profile(self._profile_from_ui())
            if profile.launch_through_steam and profile.launch_wemod:
                raise ValueError(
                    "Launch with WeMod cannot be combined with Launch through Steam"
                )
            if profile.launch_through_steam and profile.use_native_runtime:
                raise ValueError(
                    "Launch through Steam cannot be combined with "
                    "the native Linux runtime"
                )
            if profile.launch_wemod and not self.store.settings["wemod_launcher_path"]:
                if not interactive:
                    raise ValueError("Configure the WeMod Launcher path first")
                wemod, _ = QFileDialog.getOpenFileName(
                    self, "Choose WeMod Launcher", str(Path.home())
                )
                if not wemod:
                    raise ValueError("Choose the WeMod Launcher executable")
                self.store.settings["wemod_launcher_path"] = wemod
                self.store.save()
                self._update_wemod_status()
            # Steam always uses its own compatdata folder, whatever override
            # this launcher has for direct launches, so it cannot honour a
            # profile prefix.
            steam_problem = steam_launch_problem(profile)
            if steam_problem:
                raise ValueError(steam_problem)
            prefix = (
                game.default_prefix
                if profile.launch_through_steam
                else self._prefix_for_game(game, profile)
            )
            # Runs the profile's pre-launch command; raises to abort.
            self.launch_hooks.before_launch(game, profile, prefix)
            if not profile.use_native_runtime and prepare_compatdata_directory(prefix):
                self._log(f"Created compatibility-data directory: {prefix}", game.key)
            if not profile.use_native_runtime and not self._backup_saves_before_launch(
                game, prefix, interactive
            ):
                return False
            if profile.followup_enabled:
                native_session_id = (
                    uuid.uuid4().hex if profile.use_native_runtime else ""
                )
                target = (
                    primary_executable_name(
                        profile.mode, profile.executable, profile.command
                    )
                    if profile.wait_for_primary_executable
                    else profile.wait_for_executable
                )
                if not target:
                    raise ValueError("Enter the executable name to wait for")
                followup_spec = build_followup_launch_spec(game, profile, prefix)
                watch_prefix = None if profile.use_native_runtime else prefix
                baseline = find_matching_pids(
                    target, watch_prefix, session_id=native_session_id
                )
                followup_record = self.sessions.start(
                    SessionKind.FOLLOWUP,
                    followup_spec,
                    game.key,
                    game.name,
                    prefix,
                    watch_target=target,
                    watch_baseline=baseline,
                    delay_seconds=profile.followup_delay,
                    watch_any_prefix=profile.use_native_runtime,
                    watch_session_id=native_session_id,
                )
                self._register_session(followup_record)
            else:
                native_session_id = ""
            # A failed launch leaves an empty folder; log cleanup removes it.
            performance_dir = self.performance.prepare(profile)
            spec = (
                build_steam_launch_spec(game, profile)
                if profile.launch_through_steam
                else build_launch_spec(
                    game,
                    profile,
                    prefix,
                    self.store.settings["wemod_launcher_path"],
                    session_id=native_session_id,
                    performance_dir=performance_dir,
                )
            )
            record = self.sessions.start(
                SessionKind.PRIMARY,
                spec,
                game.key,
                game.name,
                prefix,
                steam_managed=profile.launch_through_steam,
                # Saves live in the prefix only for Proton launches, as for
                # the before-launch backup.
                exit_backup_config=(
                    ""
                    if profile.use_native_runtime or self.store.read_only
                    else str(self.store.path)
                ),
                post_exit_hook=self.launch_hooks.post_exit_hook(game, profile, prefix),
            )
            self.performance.started(
                performance_dir, record.id, game.key, profile.name, record.started_at
            )
            if followup_record is not None:
                self.sessions.link_parent(followup_record, record.id)
            self._register_session(record)
            self.launch_history.record_launch(
                game, profile, spec, record, performance_dir
            )
            self._log("$ " + shlex.join([spec.program, *spec.arguments]), game.key)
            self.status.setText(f"Launched {game.name}")
            self.last_launch_record_id = record.id
            self._refresh_sessions()
            # Couch mode stays open behind the game.
            if (
                self.store.settings["auto_hide_after_launch"]
                and not self.couch_mode_active()
            ):
                if QSystemTrayIcon.isSystemTrayAvailable():
                    self.hide()
                    self.tray.showMessage("Proton Launcher", f"Launched {game.name}")
                else:
                    self._log(
                        "Auto-hide skipped because no system tray is available",
                        game.key,
                    )
        except (ValueError, OSError) as exc:
            if followup_record:
                self.sessions.stop(followup_record)
            self.last_launch_error = str(exc)
            if interactive:
                QMessageBox.warning(self, "Cannot launch", str(exc))
            self._log(f"Launch rejected: {exc}")
            return False
        return True

    def select_game_and_profile(self, game_reference: str, profile_reference: str):
        """Select a game and profile by command-line style references."""
        # The game may come from the Heroic/Lutris/Bottles scan still running.
        self.external_library.wait_for_scan()
        game = resolve_game(self.games, game_reference)
        index = self.game_combo.findData(game.key)
        if index < 0:
            # Hidden games are filtered from the list but stay launchable; the
            # list keeps whichever game is selected, so rebuild it around this one.
            self._populate_game_combo(game.key)
            self.game_changed()
        elif self.game_combo.currentIndex() != index:
            self.game_combo.setCurrentIndex(index)
        else:
            self.game_changed()
        current = self.current_game()
        if not current or current.key != game.key:
            raise ValueError("Selecting the game was cancelled")
        profile = resolve_profile(
            self.store.profiles(game.key),
            profile_reference,
            str(self.store.game_data(game.key).get("last_profile_id", "")),
        )
        profile_index = self.profile_combo.findData(profile.id)
        if self.profile_combo.currentIndex() != profile_index:
            self.profile_combo.setCurrentIndex(profile_index)
        if not self.current_profile or self.current_profile.id != profile.id:
            raise ValueError("Selecting the profile was cancelled")
        return game, profile

    def launch_from_request(
        self,
        game_reference: str,
        profile_reference: str = "",
        *,
        interactive: bool = True,
    ) -> tuple[bool, str]:
        """Launch for the command line or a forwarded instance request."""
        if self.launch_in_progress:
            # Checked before selecting: that would switch the window to
            # another game under the launch that is starting.
            return False, self._refuse_concurrent_launch(interactive)
        try:
            game, profile = self.select_game_and_profile(
                game_reference, profile_reference
            )
        except ValueError as error:
            if interactive:
                QMessageBox.warning(self, "Cannot launch", str(error))
            self._log(f"Launch request rejected: {error}")
            return False, str(error)
        running = any(
            record.game_key == game.key and record.kind == SessionKind.PRIMARY.value
            for record in self.sessions.active()
        )
        if running:
            message = f"{game.name} is already running"
            self._log(message, game.key)
            if not self.isVisible() and QSystemTrayIcon.isSystemTrayAvailable():
                self.tray.showMessage("Proton Launcher", message)
            return True, message
        self.last_launch_record_id = ""
        if not self.launch(interactive=interactive):
            return False, self.last_launch_error or f"Could not launch {game.name}"
        if self.last_launch_record_id:
            self.request_session_ids.add(self.last_launch_record_id)
        return True, f"Launched {game.name} ({profile.name})"

    def handle_instance_request(self, request: dict, reply) -> None:
        """Answer a forwarded request with the real launch result."""
        if request.get("command") in STOP_COMMANDS:
            # --stop / --stop-all: stop here so the session list updates.
            if request.get("command") == "stop":
                self.external_library.wait_for_scan()
            answer = answer_stop_request(request, self.games, self.sessions)
            reply(answer)
            self._log(f"Command line: {answer['message']}")
            QTimer.singleShot(0, self._refresh_sessions)
            return
        game_reference = str(request.get("launch") or "")
        if request.get("couch") and not game_reference:
            reply({"ok": True, "message": "Couch mode"})
            QTimer.singleShot(0, self.enter_couch_mode)
            return
        if not game_reference:
            reply({"ok": True, "message": "Shown"})
            if request.get("show", True):
                QTimer.singleShot(0, self._show_from_tray)
            return
        ok, message = self.launch_from_request(
            game_reference, str(request.get("profile") or ""), interactive=False
        )
        reply({"ok": ok, "message": message})
        if not ok:

            def explain() -> None:
                self._show_from_tray()
                box = QMessageBox(
                    QMessageBox.Warning, "Cannot launch", message, parent=self
                )
                box.setAttribute(Qt.WA_DeleteOnClose)
                box.open()

            QTimer.singleShot(0, explain)

    def exit_after_request_sessions(self) -> None:
        """Quit once sessions started from the command line end, if never shown."""
        self.exit_when_request_sessions_end = True
        if not QSystemTrayIcon.isSystemTrayAvailable():
            # Nothing would let the user reach a hidden window; sessions keep
            # running under their own service units.
            QTimer.singleShot(0, self._quit_keep_sessions)

    def _check_request_exit(self, active: list[SessionRecord]) -> None:
        if self.launch_hooks.pre_launch_running:
            return
        if not self.exit_when_request_sessions_end or self.isVisible():
            self.exit_when_request_sessions_end = False
            return
        active_ids = {record.id for record in active}
        if not self.request_session_ids & active_ids:
            self._quit_keep_sessions()

    def launch_followup_now(self) -> None:
        try:
            game = self.current_game()
            if not game:
                raise ValueError("Choose a game")
            profile = self._resolved_profile(self._profile_from_ui())
            if not profile.followup_enabled:
                raise ValueError("Enable Follow-up launch first")
            self.stop_followup()
            prefix = self._prefix_for_game(game)
            if not profile.use_native_runtime:
                prepare_compatdata_directory(prefix)
            spec = build_followup_launch_spec(game, profile, prefix)
            record = self.sessions.start(
                SessionKind.FOLLOWUP, spec, game.key, game.name, prefix
            )
            self._register_session(record)
            self._log(
                "Follow-up: $ " + shlex.join([spec.program, *spec.arguments]),
                game.key,
            )
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Cannot launch follow-up", str(exc))

    def launch_wemod(self) -> None:
        try:
            game = self.current_game()
            if not game:
                raise ValueError("Choose a game")
            wemod_path = self.store.settings["wemod_launcher_path"]
            if not wemod_path:
                raise ValueError("Configure the WeMod Launcher path first")
            profile = self._resolved_profile(self._profile_from_ui())
            prefix = self._prefix_for_game(game)
            if prepare_compatdata_directory(prefix):
                self._log(f"Created compatibility-data directory: {prefix}", game.key)
            spec = build_wemod_launch_spec(game, profile, wemod_path, prefix)
            record = self.sessions.start(
                SessionKind.WEMOD,
                spec,
                game.key,
                game.name,
                prefix,
            )
            self._register_session(record)
            self._log(
                "WeMod: $ " + shlex.join([spec.program, *spec.arguments]), game.key
            )
            self.status.setText(f"Launched WeMod for {game.name}")
            self._refresh_sessions()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Cannot launch WeMod", str(exc))
            self._log(f"WeMod launch rejected: {exc}")

    def _register_session(self, record: SessionRecord) -> None:
        self.session_records[record.id] = record
        self.log_offsets.setdefault(record.id, 0)

    def _poll_sessions_async(self) -> None:
        if self.session_poll_pending:
            return
        self.session_poll_pending = True
        self.session_poll_pool.start(
            _SessionPoll(self.sessions, self.session_poll_signals)
        )

    def _sessions_polled(
        self, revision: int, active: list[SessionRecord] | None
    ) -> None:
        self.session_poll_pending = False
        # A session started or stopped after the snapshot was taken.
        if active is not None and revision == self.sessions.revision:
            self._apply_sessions(active)

    def _record_finished_sessions(self) -> None:
        if self.store.read_only:
            # Leave the records uncounted for a run that can save them.
            return
        finished = self.sessions.take_finished()
        self.exit_backups.sessions_finished(finished)
        self.launch_hooks.sessions_finished(finished)
        for record in finished:
            self.performance.session_finished(record.id, record.game_key)
            self.launch_history.session_finished(record)
            if record.started_at and record.ended_at >= record.started_at:
                self.store.record_playtime(
                    record.game_key,
                    record.ended_at - record.started_at,
                    record.ended_at,
                    record.id,
                )
            self.unsaved_playtime_records.append(record)
        if not self.unsaved_playtime_records:
            return
        try:
            self.store.save()
        except OSError as error:
            # Retried on the next poll; counted_sessions prevents double counts.
            if not self.playtime_save_failed:
                self._log(f"Could not save playtime: {error}")
            self.playtime_save_failed = True
            return
        self.playtime_save_failed = False
        for record in self.unsaved_playtime_records:
            self.sessions.mark_playtime_counted(record)
        self.unsaved_playtime_records = []
        self._update_library_widgets(self.current_game())
        if (
            self.store.settings["library_sort"] != "name"
            or self.library.needs_refresh_after_play()
        ):
            self._populate_game_combo(self.game_combo.currentData())

    def _refresh_sessions(self) -> None:
        self._apply_sessions(self.sessions.active())

    def _apply_sessions(self, active: list[SessionRecord]) -> None:
        self._record_finished_sessions()
        # Before a command-line launch quits: quitting waits for started ones.
        self.exit_backups.sessions_polled(active)
        # After the backup the launcher may have just started for a game.
        self.launch_hooks.sessions_polled(active)
        self._check_request_exit(active)
        previous_selected_active = bool(self._selected_sessions(self.active_sessions))
        self.active_sessions = active
        self.library.sessions_changed(active)
        for record in active:
            self._register_session(record)
        active_ids = {record.id for record in active}
        self._tail_session_logs(active_ids)
        self.session_records = {
            record_id: record
            for record_id, record in self.session_records.items()
            if record_id in active_ids
        }
        self.log_offsets = {
            record_id: offset
            for record_id, offset in self.log_offsets.items()
            if record_id in active_ids
        }
        game = self.current_game()
        signature = (
            game.key if game else "",
            tuple((record.id, record.kind, record.phase) for record in active),
        )
        if signature == self.active_session_signature:
            return
        self.active_session_signature = signature
        self._update_session_view(active, sessions_finished=previous_selected_active)

    def _update_session_view(
        self, active: list[SessionRecord], *, sessions_finished: bool = False
    ) -> None:
        self._update_session_buttons(active)
        selected = self._selected_sessions(active)
        other_count = len(active) - len(selected)
        if selected:
            labels = [f"{item.kind}: {item.phase}" for item in selected]
            if other_count:
                labels.append(f"{other_count} other game session(s)")
            self.status.setText(" • ".join(labels))
        elif other_count:
            self.status.setText(f"{other_count} session(s) running for other games")
        elif sessions_finished:
            self.status.setText("Sessions finished")
            self._update_prefix_badge()
        else:
            self.status.setText("Ready")

    def _tail_session_logs(self, active_ids: set[str] | None = None) -> None:
        for record in self.session_records.values():
            path = Path(record.log_path)
            try:
                with path.open("rb") as handle:
                    offset = self.log_offsets.get(record.id, 0)
                    handle.seek(offset)
                    data = handle.read()
                still_running = active_ids is None or record.id in active_ids
                if still_running and len(data) < 65536:
                    # Hold back a line (or UTF-8 sequence) still being written
                    # until its newline arrives; flush everything once it ends.
                    data = data[: data.rfind(b"\n") + 1]
                self.log_offsets[record.id] = offset + len(data)
                if data:
                    prefix = {
                        SessionKind.FOLLOWUP.value: "[follow-up] ",
                        SessionKind.WEMOD.value: "[wemod] ",
                        SessionKind.TOOL.value: "[tool] ",
                    }.get(record.kind, "")
                    cleaned = clean_process_output(data.decode(errors="replace"))
                    for line in cleaned.splitlines():
                        self._log(prefix + line, record.game_key)
            except OSError:
                continue

    def _selected_sessions(self, records: list[SessionRecord]) -> list[SessionRecord]:
        game = self.current_game()
        if not game:
            return []
        return [record for record in records if record.game_key == game.key]

    def _update_session_buttons(self, active: list[SessionRecord]) -> None:
        selected = self._selected_sessions(active)
        has_game = self.current_game() is not None
        primary = any(item.kind == SessionKind.PRIMARY.value for item in selected)
        followup = any(item.kind == SessionKind.FOLLOWUP.value for item in selected)
        wemod = any(item.kind == SessionKind.WEMOD.value for item in selected)
        self.launch_button.setEnabled(has_game and not primary)
        self.launch_wemod_button.setEnabled(self._wemod_is_configured() and not wemod)
        self.stop_game_button.setEnabled(primary)
        self.stop_followup_button.setEnabled(followup)
        self.stop_all_button.setEnabled(primary or followup or wemod)
        (
            self.tray_stop_game.setEnabled(primary)
            if hasattr(self, "tray_stop_game")
            else None
        )
        (
            self.tray_stop_followup.setEnabled(followup)
            if hasattr(self, "tray_stop_followup")
            else None
        )
        (
            self.tray_stop_all.setEnabled(primary or followup or wemod)
            if hasattr(self, "tray_stop_all")
            else None
        )
        self.followup_launch_now_button.setEnabled(
            has_game and self.followup_group.isChecked() and not followup
        )

    def _update_followup_launch_button(self, checked: bool) -> None:
        followup = any(
            record.kind == SessionKind.FOLLOWUP.value
            for record in self._selected_sessions(self.active_sessions)
        )
        self.followup_launch_now_button.setEnabled(
            self.current_game() is not None and checked and not followup
        )

    def stop_game(self) -> None:
        game = self.current_game()
        if not game:
            return
        self.stop_game_sessions(game.key)

    def stop_game_sessions(self, game_key: str) -> None:
        """Stop a game's primary session and follow-ups still waiting for it."""
        active = self.sessions.active()
        for record in active:
            if record.game_key != game_key:
                continue
            if record.kind == SessionKind.PRIMARY.value:
                self.sessions.stop(record)
            elif record.kind == SessionKind.FOLLOWUP.value and record.phase in {
                "starting",
                "waiting",
            }:
                self.sessions.stop(record)
        self._log("Stop Game requested", game_key)
        self._refresh_sessions()

    def stop_followup(self) -> None:
        game = self.current_game()
        if not game:
            return
        for record in self.sessions.active():
            if (
                record.game_key == game.key
                and record.kind == SessionKind.FOLLOWUP.value
            ):
                self.sessions.stop(record)
        self._log("Stop Follow-up requested", game.key)
        self._refresh_sessions()

    def stop_all(self) -> None:
        game = self.current_game()
        if not game:
            return
        for record in self.sessions.active():
            if record.game_key == game.key:
                self.sessions.stop(record)
        self._log("Stop All for Game requested", game.key)
        self._refresh_sessions()

    def stop_all_sessions(self) -> None:
        self.sessions.stop_all()
        self._log("Stop all running sessions requested")
        self._refresh_sessions()

    def _prefix_for_game(
        self, game: GameEntry, profile: LaunchProfile | None = None
    ) -> Path:
        """The prefix a direct launch uses: the profile's own, else the game's.

        Without ``profile``, the selected profile counts when it belongs to
        ``game``.
        """
        if profile is None and self.current_profile is not None:
            if self.current_profile.game_key == game.key:
                profile = self.current_profile
        return launch_prefix(game, profile, self.store.prefix_override(game.key))

    def _update_prefix_badge(self) -> None:
        game = self.current_game()
        if not game:
            self.prefix_badge.setText("Prefix: not selected")
            return
        if self._native_runtime_selected():
            self.prefix_badge.setText("Prefix: Not used by native launch")
            self.prefix_badge.setToolTip(
                "The selected profile runs its target directly on Linux"
            )
            return
        prefix = self._prefix_for_game(game)
        metadata = read_prefix_metadata(prefix, self.protons)
        profile = self.current_profile
        if profile is not None and profile.game_key != game.key:
            profile = None
        elif profile is not None:
            profile = replace(
                profile, launch_through_steam=self.steam_launch_checkbox.isChecked()
            )
        text, profile_details = profile_prefix_badge(profile, prefix, metadata.badge)
        self.prefix_badge.setText(text)
        details = [f"Prefix: {prefix}", *profile_details]
        if metadata.version:
            details.append(f"Recorded version: {metadata.version}")
        if metadata.proton_root:
            details.append(f"Proton root: {metadata.proton_root}")
        if self.store.prefix_override(game.key):
            details.append("Custom prefix override")
        self.prefix_badge.setToolTip("\n".join(details))

    def open_settings(self, initial_tab: str = "general") -> None:
        # QAction.triggered supplies a bool; only named callers select a tab.
        if not isinstance(initial_tab, str):
            initial_tab = "general"
        dialog = SettingsDialog(
            self.store,
            self.protons,
            self.steam_default_tool,
            self.steam_roots,
            self.libraries,
            self.sessions.backend_name,
            self.refresh,
            self,
            initial_tab=initial_tab,
        )
        dialog.exec()
        self._update_wemod_status()

    def _update_wemod_status(self) -> None:
        path = self.store.settings["wemod_launcher_path"]
        game = self.current_game()
        initialized = bool(
            game
            and (self._prefix_for_game(game) / "pfx" / ".wemod_installer").is_file()
        )
        self.delete_wemod_button.setEnabled(initialized)
        wemod_running = any(
            record.kind == SessionKind.WEMOD.value
            for record in self._selected_sessions(self.active_sessions)
        )
        self.launch_wemod_button.setEnabled(
            self._wemod_is_configured() and not wemod_running
        )
        if not path:
            self.wemod_status.setText("Not configured")
            return
        self.wemod_status.setText(f"Using {Path(path).name}")
        self.wemod_status.setToolTip(path)

    def _wemod_is_configured(self) -> bool:
        path = self.store.settings["wemod_launcher_path"]
        return bool(
            self.current_game()
            and not self._native_runtime_selected()
            and path
            and Path(path).expanduser().is_file()
        )

    def delete_wemod(self) -> None:
        game = self.current_game()
        if not game:
            return
        prefix = self._prefix_for_game(game)
        marker = prefix / "pfx" / ".wemod_installer"
        if not marker.is_file():
            QMessageBox.information(
                self,
                "WeMod is not initialized",
                f"There is no WeMod setup to remove from:\n{prefix}",
            )
            self._update_wemod_status()
            return

        answer = QMessageBox.warning(
            self,
            "Delete WeMod setup?",
            f"Remove WeMod setup from the prefix for {game.name}?\n\n"
            f"{prefix}\n\n"
            "The game prefix, saves, and shared WeMod login data are kept. "
            "The managed retry helper in this Steam library is removed. "
            "The next Launch with WeMod will run setup again and may offer to "
            "copy a compatible initialized prefix.\n\n"
            "Installed .NET files and registry changes are shared with Wine and "
            "cannot be removed safely on their own.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        for record in self.sessions.active():
            if Path(record.prefix).resolve(strict=False) == prefix:
                self.sessions.stop(record)

        try:
            removed = reset_wemod_prefix(prefix, game.library_root)
        except OSError as error:
            QMessageBox.critical(self, "Could not delete WeMod setup", str(error))
            self._log(f"WeMod setup deletion failed for {prefix}: {error}")
            return

        self._log("Removed WeMod setup: " + ", ".join(map(str, removed)))
        self.status.setText(f"WeMod setup deleted for {game.name}")
        self._update_wemod_status()

    def set_prefix(self) -> None:
        game = self.current_game()
        if not game:
            return
        choice = QMessageBox(self)
        choice.setWindowTitle("Compatibility-data prefix")
        choice.setText(f"Manage the prefix for {game.name}")
        profile = self.current_profile
        if profile is not None and profile.profile_prefix.strip():
            choice.setInformativeText(
                f"The profile “{profile.name}” uses its own prefix, so this "
                "changes the prefix of the game's other profiles only. Use "
                "Profile prefix to change this profile's."
            )
        choose_button = choice.addButton(
            "Choose custom prefix…", QMessageBox.AcceptRole
        )
        reset_button = choice.addButton("Use default prefix", QMessageBox.ActionRole)
        choice.addButton(QMessageBox.Cancel)
        choice.exec()
        if choice.clickedButton() == reset_button:
            self.store.set_prefix_override(game.key, "")
            self._update_prefix_badge()
            return
        if choice.clickedButton() != choose_button:
            return
        current = self.store.prefix_override(game.key) or str(game.default_prefix)
        path = QFileDialog.getExistingDirectory(
            self, "Choose compatibility-data prefix", current
        )
        if path:
            self.store.set_prefix_override(game.key, path)
            self._update_prefix_badge()

    def delete_prefix(self) -> None:
        game = self.current_game()
        if not game:
            return
        prefix = self._prefix_for_game(game)
        if not prefix.exists():
            QMessageBox.information(
                self,
                "Prefix does not exist",
                f"There is no prefix to delete at:\n{prefix}",
            )
            return

        protected = {
            Path.home().resolve(strict=False),
            game.steam_root.resolve(strict=False),
            game.library_root.resolve(strict=False),
        }
        if game.install_dir:
            protected.add(game.install_dir.resolve(strict=False))
        if prefix == Path("/") or prefix in protected or len(prefix.parts) < 4:
            QMessageBox.critical(
                self,
                "Unsafe prefix path",
                f"Refusing to delete a protected or overly broad path:\n{prefix}",
            )
            return

        answer = QMessageBox.warning(
            self,
            "Delete compatibility prefix?",
            f"Delete the entire compatibility prefix for {game.name}?\n\n"
            f"{prefix}\n\n"
            "This removes the Wine prefix, installed dependencies, settings, "
            "and any game saves stored inside it. Cloud or externally stored "
            "saves are not affected. Running sessions for this prefix will be "
            "stopped first.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        for record in self.sessions.active():
            if Path(record.prefix).resolve(strict=False) == prefix:
                self.sessions.stop(record)

        try:
            gio = shutil.which("gio")
            if gio:
                result = subprocess.run(
                    [gio, "trash", str(prefix)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                if result.returncode:
                    raise OSError(result.stderr.strip() or "gio trash failed")
                destination = "Trash"
            else:
                shutil.rmtree(prefix)
                destination = "permanently"
        except (OSError, subprocess.TimeoutExpired) as error:
            QMessageBox.critical(self, "Could not delete prefix", str(error))
            self._log(f"Prefix deletion failed for {prefix}: {error}")
            return

        self._log(f"Deleted prefix {prefix} ({destination})")
        self.status.setText(f"Prefix deleted for {game.name}")
        self._update_prefix_badge()

    def open_prefix(self) -> None:
        game = self.current_game()
        if not game:
            return
        prefix = self._prefix_for_game(game)
        if not prefix.is_dir():
            QMessageBox.information(
                self,
                "Prefix does not exist",
                f"There is no prefix folder to open at:\n{prefix}",
            )
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(prefix))):
            QMessageBox.warning(
                self,
                "Could not open prefix",
                f"The desktop file manager could not open:\n{prefix}",
            )

    def browse_executable(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose Windows executable",
            self.exe_edit.text() or str(Path.home()),
            "Windows executables (*.exe);;All files (*)",
        )
        if path:
            self.exe_edit.setText(path)

    def browse_working(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self,
            "Choose working directory",
            self.working_edit.text() or str(Path.home()),
        )
        if path:
            self.working_edit.setText(path)

    def browse_followup(self) -> None:
        if self.followup_mode_combo.currentData() != "executable":
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose follow-up executable",
            self.followup_target_edit.text() or str(Path.home()),
            "Windows executables (*.exe);;All files (*)",
        )
        if path:
            self.followup_target_edit.setText(path)

    def configure_runtime_options(self, initial_tab: str = "") -> bool:
        """Edit the launch options; ``initial_tab`` names the tab to show
        (diagnostics fixes). Returns whether the options were saved."""
        # QPushButton.clicked supplies a bool.
        if not isinstance(initial_tab, str):
            initial_tab = ""
        try:
            profile = self._profile_from_ui()
        except ValueError as error:
            QMessageBox.warning(self, "Cannot configure launch options", str(error))
            return False
        try:
            proton_path = self._resolved_profile(profile).proton_path
        except ValueError:
            proton_path = ""
        game = self.current_game()
        dialog = RuntimeOptionsDialog(
            profile,
            self,
            proton_path=proton_path,
            install_dir=game.install_dir if game else None,
        )
        if initial_tab:
            select_tab(dialog.tabs, initial_tab)
        if dialog.exec() != QDialog.Accepted:
            return False
        values = dialog.values()
        self.runtime_option_values.update(
            {field: values[field] for field in RUNTIME_OPTION_FIELDS if field in values}
        )
        if self.runtime_option_values["enable_hdr"]:
            self.wayland_checkbox.setChecked(True)
        self._field_changed()
        return True

    def _steam_features(self) -> bool:
        """Whether Steam launch and overlay apply; not to other launchers' games."""
        game = self.current_game()
        return game is None or game.source.is_steam

    def _online_fix_toggled(self, checked: bool) -> None:
        if self.loading_profile:
            return
        if checked and self._steam_features() and not self.overlay_checkbox.isChecked():
            self.overlay_checkbox.setChecked(True)

    def _steam_launch_mode_changed(self, *_args) -> None:
        direct = not self.steam_launch_checkbox.isChecked()
        # A ticked box stays enabled so a copied Steam profile can be fixed.
        self.overlay_checkbox.setEnabled(
            direct and (self._steam_features() or self.overlay_checkbox.isChecked())
        )
        for widget, program in (
            (self.gamemode_checkbox, "gamemoderun"),
            (self.mangohud_checkbox, "mangohud"),
            (self.gamescope_checkbox, "gamescope"),
        ):
            widget.setEnabled(
                direct and (bool(shutil.which(program)) or widget.isChecked())
            )
        self._update_gamescope_availability()
        self._update_wayland_availability()
        self.runtime_options_button.setEnabled(direct)
        self._overlay_mode_changed()
        self._wemod_mode_changed()

    def _overlay_mode_changed(self, *_args) -> None:
        self.overlay_app_id_edit.setEnabled(
            self.overlay_checkbox.isChecked()
            and not self.steam_launch_checkbox.isChecked()
        )

    def _wemod_mode_changed(self, *_args) -> None:
        if not hasattr(self, "wemod_checkbox"):
            return
        compatible = (
            self.tabs.currentIndex() == 0
            and not self.steam_launch_checkbox.isChecked()
            and not self._native_runtime_selected()
        )
        # Keep a ticked box enabled so an incompatible choice can be undone.
        self.wemod_checkbox.setEnabled(compatible or self.wemod_checkbox.isChecked())
        self._update_gamescope_availability()
        self._update_wayland_availability()

    def _update_gamescope_availability(self) -> None:
        if not hasattr(self, "gamescope_checkbox"):
            return
        if self.wemod_checkbox.isChecked():
            self.gamescope_checkbox.setEnabled(False)
            self.gamescope_checkbox.setToolTip(
                "Unavailable because Gamescope is incompatible with WeMod"
            )
            return
        direct = not self.steam_launch_checkbox.isChecked()
        installed = bool(shutil.which("gamescope"))
        self.gamescope_checkbox.setEnabled(
            direct and (installed or self.gamescope_checkbox.isChecked())
        )
        self.gamescope_checkbox.setToolTip(
            "" if installed else "gamescope is not installed"
        )

    def _update_wayland_availability(self) -> None:
        if not hasattr(self, "wayland_checkbox"):
            return
        if self.wemod_checkbox.isChecked():
            self.wayland_checkbox.setEnabled(False)
            self.wayland_checkbox.setToolTip(
                "Unavailable with WeMod because WeMod and the game share one Wine "
                "display driver"
            )
            return
        if self._native_runtime_selected():
            self.wayland_checkbox.setEnabled(False)
            self.wayland_checkbox.setToolTip(
                "Native Linux programs already use their host display backend"
            )
            return
        direct = not self.steam_launch_checkbox.isChecked()
        self.wayland_checkbox.setEnabled(direct)
        self.wayland_checkbox.setToolTip(
            "Experimental Proton/GE-Proton Wine-Wayland driver; Steam overlay may "
            "not work"
        )

    def _mode_changed(self, *_args) -> None:
        self._update_wait_target()
        self._wemod_mode_changed()

    def _followup_mode_changed(self, *_args) -> None:
        executable = self.followup_mode_combo.currentData() == "executable"
        self.followup_browse_button.setEnabled(executable)
        self.followup_admin_checkbox.setEnabled(
            executable and not self._native_runtime_selected()
        )
        self.followup_target_edit.setPlaceholderText(
            "/path/to/tool.exe" if executable else "wine explorer ."
        )

    def _update_wait_target(self, *_args) -> None:
        if not hasattr(self, "wait_primary_checkbox"):
            return
        automatic = self.wait_primary_checkbox.isChecked()
        self.wait_exe_edit.setEnabled(not automatic)
        if automatic:
            mode = "executable" if self.tabs.currentIndex() == 0 else "command"
            try:
                target = primary_executable_name(
                    mode, self.exe_edit.text(), self.command_edit.text()
                )
            except ValueError:
                target = ""
            self.wait_exe_edit.setText(target)

    def _update_proton_tooltip(self, *_args) -> None:
        data = str(self.proton_combo.currentData() or "")
        if data == "__default__" and self.default_proton:
            data = str(self.default_proton.launcher)
        self.proton_combo.setToolTip(
            "Runs the executable directly without Proton"
            if data == "__native__"
            else data
        )

    def _native_runtime_selected(self) -> bool:
        return self.proton_combo.currentData() == "__native__"

    def _proton_mode_changed(self, *_args) -> None:
        self._update_proton_tooltip()
        if not hasattr(self, "admin_checkbox"):
            return
        native = self._native_runtime_selected()
        # Games from other launchers cannot launch through Steam; a ticked box
        # stays enabled so a copied Steam profile can be fixed.
        steam = self._steam_features()
        self.steam_launch_checkbox.setEnabled(
            not native and (steam or self.steam_launch_checkbox.isChecked())
        )
        self.steam_launch_checkbox.setToolTip(
            "" if steam else "Only for Steam games and non-Steam shortcuts"
        )
        self.admin_checkbox.setEnabled(not native)
        self.followup_admin_checkbox.setEnabled(
            not native and self.followup_mode_combo.currentData() == "executable"
        )
        self.online_fix_checkbox.setEnabled(not native)
        if native:
            self.steam_launch_checkbox.setChecked(False)
            self.admin_checkbox.setChecked(False)
            self.followup_admin_checkbox.setChecked(False)
            self.online_fix_checkbox.setChecked(False)
            self.wemod_checkbox.setChecked(False)
        self._wemod_mode_changed()
        self._update_wayland_availability()
        self._update_prefix_badge()

    # Library: ordering, favourites, hidden games, artwork and playtime.

    def _game_metadata(self, game: GameEntry) -> dict:
        return self.store.data["games"].get(game.key, {})

    def _populate_game_combo(self, selected: str | None = None) -> None:
        current = selected if selected is not None else self.game_combo.currentData()
        hidden_count = sum(
            1 for game in self.games if self._game_metadata(game).get("hidden")
        )
        # library_view's order and filters, shared with couch mode. The
        # selected game stays listed when hidden or filtered out, so unsaved
        # profile edits are never dropped by a silent switch.
        visible = self.library.ordered_games(current)
        self.game_combo.blockSignals(True)
        self.game_combo.clear()
        for game in visible:
            meta = self._game_metadata(game)
            label = game.label
            if meta.get("favorite"):
                label += "  ★"
            if meta.get("notes"):
                label += "  ✎"
            if meta.get("hidden"):
                label += "  (hidden)"
            if self.library.outside_filter(game):
                label += "  (outside filter)"
            icon = self._game_icon(game)
            if icon is not None:
                self.game_combo.addItem(icon, label, game.key)
            else:
                self.game_combo.addItem(label, game.key)
        index = self.game_combo.findData(current)
        self.game_combo.setCurrentIndex(index if index >= 0 else (0 if visible else -1))
        self.game_combo.blockSignals(False)
        self.library.games_listed(visible, self.game_combo.currentData())
        self.game_count_label.setText(self.library.count_text(visible, hidden_count))

    def _game_icon(self, game: GameEntry) -> QIcon | None:
        if game.key not in self.icon_cache:
            path = game_artwork(game, "icon")
            self.icon_cache[game.key] = QIcon(str(path)) if path else None
        return self.icon_cache[game.key]

    def _update_library_widgets(self, game: GameEntry | None) -> None:
        meta = self._game_metadata(game) if game else {}
        for widget, value in (
            (self.favorite_button, bool(meta.get("favorite"))),
            (self.hide_game_action, bool(meta.get("hidden"))),
        ):
            widget.blockSignals(True)
            widget.setChecked(value)
            widget.setEnabled(game is not None)
            widget.blockSignals(False)
        self.favorite_button.setText("★" if meta.get("favorite") else "☆")
        if hasattr(self, "external_library"):
            self.external_library.update_actions(game)
        self._update_performance_label(meta)
        self.library.game_selected(game)
        if not game:
            self.playtime_label.setText("")
            self.artwork_label.hide()
            return
        playtime = float(meta.get("playtime_seconds", 0))
        last_played = float(meta.get("last_played", 0))
        if last_played:
            launches = int(meta.get("launch_count", 0))
            parts = [
                f"Played {format_duration(playtime)}",
                f"last played {format_last_played(last_played)}",
            ]
            if launches:
                parts.append(f"{launches} session{'s' if launches != 1 else ''}")
            self.playtime_label.setText(" · ".join(parts))
        else:
            self.playtime_label.setText("Not played through Proton Launcher yet")
        artwork = game_artwork(game, "header") or game_artwork(game, "capsule")
        pixmap = QPixmap(str(artwork)) if artwork else QPixmap()
        if pixmap.isNull():
            self.artwork_label.hide()
        else:
            scaled = pixmap.scaledToHeight(ARTWORK_HEIGHT, Qt.SmoothTransformation)
            self.artwork_label.setPixmap(scaled)
            self.artwork_label.setFixedSize(scaled.size())
            self.artwork_label.show()

    def _update_performance_label(self, meta: dict) -> None:
        markup = last_session_markup(meta)
        self.performance_label.setText(markup)
        self.performance_label.setVisible(bool(markup))

    def _performance_history_changed(self, game_key: str) -> None:
        game = self.current_game()
        if game and game.key == game_key:
            self._update_performance_label(self._game_metadata(game))

    def open_performance_history(self) -> None:
        game = self.current_game()
        if not game:
            QMessageBox.information(self, "Performance history", "Choose a game")
            return
        PerformanceHistoryDialog(
            game.name,
            performance_history(self._game_metadata(game)),
            self,
            game_key=game.key,
            launch_history=self.launch_history.tracker,
        ).exec()

    def _set_game_flag(self, key: str, value: bool) -> None:
        game = self.current_game()
        if not game:
            return
        self.store.game_data(game.key)[key] = value
        self.store.save()
        self._populate_game_combo(game.key)
        self._update_library_widgets(self.current_game())

    def _set_current_game_favorite(self, checked: bool) -> None:
        self._set_game_flag("favorite", checked)

    def _set_current_game_hidden(self, checked: bool) -> None:
        self._set_game_flag("hidden", checked)
        if checked:
            self.status.setText("Hidden; View → Show hidden games lists it again")

    def _set_library_sort(self, value: str) -> None:
        self.store.settings["library_sort"] = value
        self.store.save()
        self._populate_game_combo()

    def _set_show_hidden(self, checked: bool) -> None:
        self.store.settings["show_hidden_games"] = checked
        self.store.save()
        self._populate_game_combo()

    def enter_couch_mode(self, *_args) -> None:
        """Show the full-screen library for keyboard and gamepad use."""
        from .couch_mode import CouchModeController

        if self.couch_mode is None:
            self.couch_mode = CouchModeController(self)
        self.couch_mode.enter()

    def couch_mode_active(self) -> bool:
        return self.couch_mode is not None and self.couch_mode.active

    # Proton builds and save backups.

    def open_proton_builds(self, highlight=None) -> None:
        # QAction.triggered supplies a bool; the update notice passes updates.
        dialog = ProtonManagerDialog(
            self.steam_roots,
            self,
            usage_provider=self._proton_build_usage,
            running_provider=self._proton_build_processes,
            highlight=highlight if isinstance(highlight, list) else None,
        )
        changed = False

        def mark_changed() -> None:
            nonlocal changed
            changed = True

        dialog.buildsChanged.connect(mark_changed)
        dialog.exec()
        if changed or dialog.changed:
            self.refresh()

    def _proton_updates_found(self, updates: list) -> None:
        message = self.proton_update_notifier.banner.label.text()
        self._log(message)
        if self.tray.isVisible():
            self.tray.showMessage("Proton Launcher", message)

    def _proton_build_usage(self, build: Path) -> list[str]:
        """Launcher profiles and settings that run Proton from ``build``."""
        root = build.resolve(strict=False)

        def inside(path: str) -> bool:
            if not path:
                return False
            resolved = Path(path).expanduser().resolve(strict=False)
            return resolved == root or resolved.is_relative_to(root)

        default_path = str(self.default_proton.launcher) if self.default_proton else ""
        names = {game.key: game.name for game in self.games}
        uses: list[str] = []
        configured = self.store.settings["default_proton"]
        if configured.get("mode") == "explicit" and inside(configured.get("path", "")):
            uses.append("The launcher's default Proton")
        for key, data in self.store.data["games"].items():
            for item in data.get("profiles", {}).values():
                profile = LaunchProfile.from_dict(item)
                if profile.use_native_runtime or profile.launch_through_steam:
                    continue
                path = (
                    default_path if profile.use_default_proton else profile.proton_path
                )
                if inside(path):
                    uses.append(
                        f"Profile “{profile.name}” of "
                        + names.get(
                            key,
                            f"a game no longer listed (ID {key.rsplit(':', 1)[-1]})",
                        )
                        + (" (via the default)" if profile.use_default_proton else "")
                    )
        return uses

    @staticmethod
    def _proton_build_processes(build: Path) -> list[str]:
        """Running processes started from ``build`` (Proton, Wine, tools)."""
        root = str(build.resolve(strict=False))
        prefixes = {root + "/", str(build).rstrip("/") + "/"}
        found: list[str] = []
        for process in Path("/proc").iterdir():
            if not process.name.isdigit():
                continue
            try:
                arguments = (process / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            for raw in arguments[:2]:
                value = raw.decode(errors="replace")
                if any(value.startswith(prefix) for prefix in prefixes):
                    found.append(f"Process {process.name}: {Path(value).name}")
                    break
        return found

    def open_prefix_storage(self) -> None:
        games = self.store.data["games"]
        overrides = {
            key: str(data["prefix_override"])
            for key, data in games.items()
            if isinstance(data, dict) and data.get("prefix_override")
        }
        dialog = PrefixStorageDialog(
            self.games,
            overrides,
            self.libraries,
            self.protons,
            self,
            steam_roots=self.steam_roots,
            sessions_provider=self.sessions.active,
            # The effective folder, as the Save Backups dialog uses.
            backup_settings=lambda key: with_backup_location(
                games.get(key, {}).get("save_backups", {}),
                self.store.settings.get("save_backup_location", ""),
            ),
            profile_prefixes=profile_prefix_owners(
                games,
                {game.key: game.name for game in self.games},
                self.profile_prefix_actions.managed_root,
            ),
        )
        dialog.exec()
        for line in dialog.log:
            self._log(line)
        if dialog.changed:
            self._update_prefix_badge()

    def _save_backup_settings(self, game: GameEntry) -> dict:
        return normalize_backup_settings(
            self._game_metadata(game).get("save_backups", {})
        )

    def open_save_backups(self) -> None:
        game = self.current_game()
        if not game:
            QMessageBox.information(self, "Save backups", "Choose a game first")
            return
        running = any(
            record.game_key == game.key
            and record.kind in {SessionKind.PRIMARY.value, SessionKind.TOOL.value}
            for record in self.sessions.active()
        )
        dialog = SaveBackupDialog(
            game,
            self._prefix_for_game(game),
            self._save_backup_settings(game),
            self,
            restore_disabled_reason=(
                "Stop the game before restoring saves" if running else ""
            ),
            # A forwarded launch request can start the game while it is open.
            is_game_running=lambda: any(
                record.game_key == game.key
                and record.kind in {SessionKind.PRIMARY.value, SessionKind.TOOL.value}
                for record in self.sessions.active()
            ),
            global_location=self.store.settings.get("save_backup_location", ""),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        self.store.game_data(game.key)["save_backups"] = dialog.settings()
        self.store.save()

    def _backup_saves_before_launch(
        self, game: GameEntry, prefix: Path, interactive: bool = True
    ) -> bool:
        """Return False when the user cancels the launch after a failed backup."""
        settings = self._save_backup_settings(game)
        if not settings["backup_before_launch"]:
            return True
        self.status.setText(f"Backing up saves for {game.name}…")
        settings = with_backup_location(
            settings, self.store.settings.get("save_backup_location", "")
        )
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            backup = backup_before_launch(game.key, settings, prefix)
        except BackupLocationUnavailable as error:
            # The backup folder is gone (unmounted drive), not the saves:
            # warn without blocking the launch.
            QApplication.restoreOverrideCursor()
            self._log(f"Save backup skipped: {error}", game.key)
            self.status.setText(f"Save backup skipped for {game.name}")
            return True
        except (ValueError, OSError) as error:
            QApplication.restoreOverrideCursor()
            if not interactive:
                raise ValueError(
                    f"The saves could not be backed up: {error}"
                ) from error
            answer = QMessageBox.warning(
                self,
                "Save backup failed",
                f"The saves could not be backed up:\n{error}\n\nLaunch anyway?",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            self._log(f"Save backup failed: {error}", game.key)
            return answer == QMessageBox.Yes
        QApplication.restoreOverrideCursor()
        if backup is not None:
            self._log(
                f"Backed up {backup.file_count} save file(s) to {backup.path}",
                game.key,
            )
        return True

    def diagnose_game(self) -> None:
        """Check the selected game and profile; the checks run off this thread."""
        if not self.current_game():
            QMessageBox.information(self, "Diagnose game", "Choose a game first")
            return
        try:
            context = self.diagnostics_context()
        except ValueError as error:
            QMessageBox.warning(self, "Diagnose game", str(error))
            return
        previous = getattr(self, "diagnostics_dialog", None)
        if previous is not None:
            # Its checks keep running safely; only the window goes away.
            previous.close()
            previous.deleteLater()
        self.diagnostics_dialog = DiagnosticsDialog(context, self, host=self)
        self.diagnostics_dialog.show()

    # Diagnostics fixes (diagnostics_dialog.DiagnosticsFixHost). Fixes edit the
    # profile in the editor like the user would; ``game_key`` and
    # ``profile_id`` make sure the editor still shows the diagnosed profile.

    def _diagnosed_game(self, game_key: str, profile_id: str) -> GameEntry:
        game = self.current_game()
        if not game:
            raise ValueError("Choose a game")
        if game_key and (
            game.key != game_key
            or not self.current_profile
            or self.current_profile.id != profile_id
        ):
            raise ValueError(
                "The main window shows another game or profile now. Select the "
                "diagnosed one again and run the checks again."
            )
        return game

    def diagnostics_context(
        self, game_key: str = "", profile_id: str = ""
    ) -> DiagnosticContext:
        game = self._diagnosed_game(game_key, profile_id)
        profile = self._profile_from_ui()
        proton_error = ""
        try:
            profile = self._resolved_profile(profile)
        except ValueError as error:
            proton_error = str(error)
        return DiagnosticContext(
            game,
            profile,
            self._prefix_for_game(game, profile),
            list(self.protons),
            proton_error,
            self.sessions.records_dir,
            self._launched_profile,
        )

    def _launched_profile(
        self, game_key: str, session_id: str
    ) -> tuple[str, str] | None:
        """The (ID, name) of the profile a session was launched with, from the
        launch history. Runs on the diagnostics worker; the history locks."""
        history = self.launch_history.tracker.history
        record = next(
            (item for item in history.load(game_key) if item.session_id == session_id),
            None,
        )
        return (record.profile_id, record.profile_name) if record else None

    def diagnostics_apply_profile_values(
        self, game_key: str, profile_id: str, values: dict[str, object]
    ) -> None:
        self._diagnosed_game(game_key, profile_id)
        checkboxes = {
            "enable_gamescope": self.gamescope_checkbox,
            "enable_gamemode": self.gamemode_checkbox,
            "enable_mangohud": self.mangohud_checkbox,
        }
        unknown = set(values) - set(RUNTIME_OPTION_FIELDS) - set(checkboxes)
        if unknown:
            raise ValueError(f"Cannot change {', '.join(sorted(unknown))} here")
        for field, value in values.items():
            if field in checkboxes:
                checkboxes[field].setChecked(bool(value))
            else:
                self.runtime_option_values[field] = value
        self._field_changed()

    def diagnostics_open_runtime_options(
        self, game_key: str, profile_id: str, tab: str
    ) -> bool:
        self._diagnosed_game(game_key, profile_id)
        return self.configure_runtime_options(tab)

    def diagnostics_run_winetricks(
        self, game_key: str, profile_id: str, verbs: list[str], prefix: str = ""
    ) -> None:
        self._diagnosed_game(game_key, profile_id)
        game, profile, target = self._tool_context()
        if prefix and Path(prefix).resolve(strict=False) != target.resolve(
            strict=False
        ):
            raise ValueError(
                f"The fix was found for the prefix {prefix}, but the profile uses "
                f"{target} now. Run the checks again."
            )
        spec = build_winetricks_spec(profile.proton_path, target, list(verbs))
        self._start_tool_session(game, spec, "Winetricks " + " ".join(verbs))

    # Mod managers.

    def open_mod_manager_setup(self) -> None:
        try:
            game, profile, prefix = self._tool_context()
        except ValueError as error:
            QMessageBox.warning(self, "Set up mod manager", str(error))
            return
        proton_path = profile.proton_path or (
            str(self.default_proton.launcher) if self.default_proton else ""
        )
        dialog = ModManagerDialog(
            game,
            self._profile_from_ui(),
            proton_path,
            prefix,
            self,
            existing_profiles=lambda: self.store.profiles(game.key),
            save_profile=self.store.put_profile,
            # Called on the dialog's worker thread; SessionManager locks.
            active_prefixes=lambda: [item.prefix for item in self.sessions.active()],
            start_installer=lambda spec, label: self._start_tool_session(
                game, spec, label
            ),
            session_active=self.sessions.is_active,
            stop_session=self.sessions.stop,
        )
        dialog.exec()
        created = dialog.profile
        if created is None or self.current_game() is not game:
            return
        if not self._resolve_profile_switch():
            return
        self.store.game_data(game.key)["last_profile_id"] = created.id
        self.game_changed()

    # ReShade and BepInEx (game_mods.py).

    def open_game_mods(self) -> None:
        try:
            game, profile, prefix = self._tool_context()
        except ValueError as error:
            QMessageBox.warning(self, "ReShade and BepInEx", str(error))
            return
        current = self.current_profile
        if current is None or current.game_key != game.key:
            QMessageBox.warning(self, "ReShade and BepInEx", "Choose a profile first")
            return
        executable = profile_executable(profile, game)
        if executable and not Path(executable).is_absolute() and game.install_dir:
            executable = str(game.install_dir / executable)

        def install_components(verbs: list[str]) -> None:
            spec = build_winetricks_spec(profile.proton_path, prefix, verbs)
            self._start_tool_session(game, spec, "Winetricks " + " ".join(verbs))

        dialog = GameModsDialog(
            game,
            current.id,
            prefix,
            executable,
            self,
            # Called on the dialog's worker thread; SessionManager locks.
            game_running=lambda path: self._game_files_in_use(game, prefix, path),
            update_overrides=lambda profile_id, transform: (
                self._update_dll_overrides(game.key, profile_id, transform)
            ),
            install_components=install_components,
        )
        dialog.exec()

    def _game_files_in_use(
        self, game: GameEntry, prefix: Path, executable: Path
    ) -> bool:
        if any(item.game_key == game.key for item in self.sessions.active()):
            return True
        try:
            return bool(find_matching_pids(executable.name, prefix))
        except OSError, ValueError:
            return False

    def _update_dll_overrides(self, game_key: str, profile_id: str, transform) -> bool:
        """Change a profile's structured DLL overrides, stored and on screen."""
        found = False
        stored = self.store.game_data(game_key)["profiles"].get(profile_id)
        if isinstance(stored, dict):
            stored["dll_overrides"] = transform(dict(stored.get("dll_overrides") or {}))
            self.store.save()
            found = True
        current = self.current_profile
        if current is not None and (current.game_key, current.id) == (
            game_key,
            profile_id,
        ):
            # Last, so the dialog records the change against what is shown.
            overrides = transform(
                dict(self.runtime_option_values.get("dll_overrides") or {})
            )
            self.runtime_option_values["dll_overrides"] = overrides
            current.dll_overrides = dict(overrides)
            found = True
        return found

    # Prefix tools.

    def _tool_context(self) -> tuple[GameEntry, LaunchProfile, Path]:
        game = self.current_game()
        if not game:
            raise ValueError("Choose a game")
        profile = self._resolved_profile(self._profile_from_ui())
        if profile.use_native_runtime:
            raise ValueError("Prefix tools need a Proton profile")
        return game, profile, self._prefix_for_game(game, profile)

    def _start_tool_session(self, game: GameEntry, spec, label: str) -> SessionRecord:
        record = self.sessions.start(
            SessionKind.TOOL, spec, game.key, game.name, self._prefix_for_game(game)
        )
        self._register_session(record)
        self._log(
            f"{label}: $ " + shlex.join([spec.program, *spec.arguments]), game.key
        )
        self._refresh_sessions()
        return record

    def open_winetricks(self) -> None:
        try:
            game, profile, prefix = self._tool_context()
            spec = build_winetricks_spec(profile.proton_path, prefix)
            self._start_tool_session(game, spec, "Winetricks")
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Cannot open Winetricks", str(error))

    def install_winetricks_verbs(self) -> None:
        try:
            game, profile, prefix = self._tool_context()
        except ValueError as error:
            QMessageBox.warning(self, "Cannot install components", str(error))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Install components into {game.name}")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("Winetricks installs these into the game's prefix:"))
        checks: list[tuple[str, QCheckBox]] = []
        for verb, description in COMMON_VERBS:
            checkbox = QCheckBox(f"{description} ({verb})")
            checks.append((verb, checkbox))
            layout.addWidget(checkbox)
        extra = QLineEdit()
        extra.setPlaceholderText("Other verbs, separated by spaces")
        layout.addWidget(extra)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            verbs = [verb for verb, checkbox in checks if checkbox.isChecked()]
            verbs.extend(parse_verbs(extra.text()))
            if not verbs:
                raise ValueError("Choose at least one component")
            spec = build_winetricks_spec(profile.proton_path, prefix, verbs)
            self._start_tool_session(game, spec, "Winetricks " + " ".join(verbs))
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Cannot install components", str(error))

    def open_protontricks(self) -> None:
        try:
            game = self.current_game()
            if not game:
                raise ValueError("Choose a game")
            # Protontricks only knows Steam's prefix for the game.
            problem = protontricks_problem(self.current_profile)
            if problem:
                raise ValueError(problem)
            self._start_tool_session(
                game, build_protontricks_spec(game), "Protontricks"
            )
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Cannot open Protontricks", str(error))

    def kill_wineserver(self) -> None:
        try:
            game, profile, prefix = self._tool_context()
            spec = build_wineserver_kill_spec(profile.proton_path, prefix)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Cannot stop Wine processes", str(error))
            return
        answer = QMessageBox.question(
            self,
            "Stop Wine processes",
            f"Stop every Windows program running in {game.name}'s prefix? "
            "Unsaved game progress is lost.",
        )
        if answer != QMessageBox.Yes:
            return
        try:
            self._start_tool_session(game, spec, "wineserver -k")
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Cannot stop Wine processes", str(error))

    # Profile export and import.

    def export_current_profile(self) -> None:
        game = self.current_game()
        if not game:
            QMessageBox.information(self, "Export profile", "Choose a game first")
            return
        try:
            profile = self._profile_from_ui()
        except ValueError as error:
            QMessageBox.warning(self, "Cannot export the profile", str(error))
            return
        default_name = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{game.name}-{profile.name}")
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export profile",
            str(Path.home() / f"{default_name.strip('-')}.json"),
            "Profile exports (*.json)",
        )
        if not path:
            return
        try:
            document = export_profile(profile, game, self.protons)
            Path(path).write_text(
                json.dumps(document, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as error:
            QMessageBox.warning(self, "Cannot export the profile", str(error))
            return
        self.status.setText(f"Exported “{profile.name}” to {path}")

    def import_profile_file(self) -> None:
        game = self.current_game()
        if not game:
            QMessageBox.information(self, "Import profile", "Choose a game first")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Import profile", str(Path.home()), "Profile exports (*.json)"
        )
        if not path:
            return
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            # Host commands run code: show them and import only on request.
            commands = exported_commands(document)
            keep_commands = ask_import_commands(self, commands)
            if keep_commands is None:
                return
            profile, notes = import_profile(
                document,
                game,
                {item.name for item in self.store.profiles(game.key)},
                self.protons,
                keep_commands=keep_commands,
            )
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Cannot import the profile", str(error))
            return
        if commands:
            notes = [n for n in notes if not n.startswith(DROPPED_COMMANDS_NOTE)]
        if notes:
            answer = QMessageBox.question(
                self,
                "Import profile",
                "\n".join(notes) + "\n\nImport it anyway?",
            )
            if answer != QMessageBox.Yes:
                return
        if self.named_profile_dirty and self.current_profile:
            self._save_current_profile()
        self.store.put_profile(profile)
        self.store.game_data(game.key)["last_profile_id"] = profile.id
        self.store.save()
        self.game_changed()
        self.status.setText(f"Imported “{profile.name}”")

    def create_desktop_shortcut(self) -> None:
        game = self.current_game()
        if not game or not self.current_profile:
            QMessageBox.information(self, "Desktop shortcut", "Choose a game first")
            return
        if self.named_profile_dirty:
            QMessageBox.information(
                self,
                "Desktop shortcut",
                "Save the profile first; the shortcut uses the saved profile.",
            )
            return
        box = QMessageBox(self)
        box.setWindowTitle("Desktop shortcut")
        box.setText(
            f"Create a shortcut that launches {game.name} with the "
            f"“{self.current_profile.name}” profile?"
        )
        menu_button = box.addButton("Applications menu", QMessageBox.AcceptRole)
        both_button = box.addButton("Menu and desktop", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked not in {menu_button, both_button}:
            return
        try:
            paths = install_entry(
                game,
                short_reference(game, self.games),
                self.current_profile.id,
                self.current_profile.name,
                on_desktop=clicked == both_button,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            QMessageBox.warning(self, "Could not create the shortcut", str(error))
            return
        self._log("Created " + ", ".join(str(path) for path in paths), game.key)
        self.status.setText(f"Created a shortcut for {game.name}")

    def remove_desktop_shortcuts(self) -> None:
        game = self.current_game()
        if not game:
            return
        try:
            removed = remove_entries(game)
        except OSError as error:
            QMessageBox.warning(self, "Could not remove shortcuts", str(error))
            return
        if not removed:
            self.status.setText(f"{game.name} has no shortcuts")
            return
        self._log("Removed " + ", ".join(str(path) for path in removed), game.key)
        self.status.setText(f"Removed shortcuts for {game.name}")

    def copy_steam_launch_options(self) -> None:
        try:
            profile = self._profile_from_ui()
            environment = parse_environment_text(profile.environment_text)
            from .dll_overrides import game_dll_overrides

            overrides = game_dll_overrides(
                profile.dll_overrides,
                environment.get("WINEDLLOVERRIDES"),
                profile.apply_online_fix,
            )
            if overrides is not None:
                environment["WINEDLLOVERRIDES"] = overrides
            assignments = [
                f"{name}={shlex.quote(value)}" for name, value in environment.items()
            ]
            arguments = shlex.split(profile.arguments)
            result = " ".join(
                [*assignments, "%command%", *(shlex.quote(item) for item in arguments)]
            )
            QApplication.clipboard().setText(result)
            self.status.setText("Steam Launch Options copied")
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot generate Steam Launch Options", str(exc))

    def _console_key(self) -> str:
        return str(self.game_combo.currentData() or "__application__")

    def _log(self, text: str, game_key: str | None = None) -> None:
        key = game_key or self._console_key()
        lines = self.console_lines.setdefault(key, [])
        lines.extend(text.splitlines() or [""])
        if len(lines) > 5000:
            del lines[:-5000]
        if key == self._console_key():
            self.log.appendPlainText(text)

    def _render_console(self) -> None:
        self.log.setPlainText(
            "\n".join(self.console_lines.get(self._console_key(), []))
        )
        scrollbar = self.log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def clear_console(self) -> None:
        self.console_lines.pop(self._console_key(), None)
        self.log.clear()

    def copy_console(self) -> None:
        QApplication.clipboard().setText(self.log.toPlainText())

    def _show_from_tray(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _resolve_unsaved_profile(self) -> bool:
        """Ask about unsaved named-profile edits; False means stay open."""
        if not (
            self.named_profile_dirty
            and self.current_profile
            and self.current_profile.id != DEFAULT_PROFILE_ID
        ):
            return True
        answer = QMessageBox.question(
            self,
            "Unsaved profile",
            f"Save changes to “{self.current_profile.name}” before quitting?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Cancel:
            return False
        if answer == QMessageBox.Save:
            try:
                self._save_current_profile(
                    self._profile_game(), game_key=self.current_profile.game_key
                )
            except ValueError as error:
                QMessageBox.warning(self, "Cannot save profile", str(error))
                return False
        self.named_profile_dirty = False
        return True

    def _profile_game(self) -> GameEntry | None:
        """The game the loaded profile belongs to, even if no longer listed."""
        if not self.current_profile:
            return None
        return next(
            (item for item in self.games if item.key == self.current_profile.game_key),
            None,
        )

    def _flush_pending_state(self) -> None:
        if self.autosave_timer.isActive():
            self._autosave_default()
        # Finish pending launch history writes before the window goes away.
        self.launch_history.wait()
        try:
            self.store.save()
        except OSError as error:
            self._log(f"Could not save the configuration: {error}")

    def _quit_from_menu(self) -> None:
        self._quitting_from_menu = True
        try:
            self.close()
        finally:
            self._quitting_from_menu = False

    def _quit_keep_sessions(self) -> None:
        if not self._resolve_unsaved_profile():
            return
        self._flush_pending_state()
        self._force_quit = True
        QApplication.quit()

    def _stop_and_quit(self) -> None:
        if not self._resolve_unsaved_profile():
            return
        self._flush_pending_state()
        self.sessions.stop_all()
        self._force_quit = True
        QApplication.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._flush_pending_state()
        if self._force_quit:
            event.accept()
            return
        active = self.sessions.active()
        if not active:
            if not self._resolve_unsaved_profile():
                event.ignore()
                return
            self._flush_pending_state()
            event.accept()
            QTimer.singleShot(0, QApplication.quit)
            return
        behavior = self.store.settings["close_behavior"]
        if behavior == "tray" and getattr(self, "_quitting_from_menu", False):
            # An explicit File → Quit must never end up merely hiding to tray.
            behavior = "ask"
        if behavior == "ask":
            box = QMessageBox(self)
            box.setWindowTitle("Sessions are still running")
            box.setText("What should Proton Launcher do with the running sessions?")
            hide_button = box.addButton("Hide to tray", QMessageBox.AcceptRole)
            keep_button = box.addButton(
                "Exit and keep running", QMessageBox.DestructiveRole
            )
            box.addButton("Stop all and exit", QMessageBox.DestructiveRole)
            cancel_button = box.addButton(QMessageBox.Cancel)
            remember = QCheckBox("Remember my choice")
            box.setCheckBox(remember)
            box.exec()
            clicked = box.clickedButton()
            if clicked == cancel_button:
                event.ignore()
                return
            behavior = (
                "tray"
                if clicked == hide_button
                else "keep-running" if clicked == keep_button else "stop-and-exit"
            )
            if remember.isChecked():
                self.store.settings["close_behavior"] = behavior
                self.store.save()
        if behavior == "tray":
            if not QSystemTrayIcon.isSystemTrayAvailable():
                QMessageBox.warning(
                    self,
                    "System tray unavailable",
                    "The window cannot be hidden because no system tray is available.",
                )
                event.ignore()
                return
            self.hide()
            event.ignore()
            return
        if not self._resolve_unsaved_profile():
            event.ignore()
            return
        self._flush_pending_state()
        if behavior == "stop-and-exit":
            self.sessions.stop_all()
        event.accept()
        self._force_quit = True
        QTimer.singleShot(0, QApplication.quit)
