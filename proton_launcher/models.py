# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

DEFAULT_NON_STEAM_WINEDLLOVERRIDES = (
    "OnlineFix64=n;SteamOverlay64=n;winmm=n,b;dnet=n;steam_api64=n;winhttp=n,b"
)
DEFAULT_WEMOD_WINEDLLOVERRIDES = "version=n,b"


class GameSource(StrEnum):
    STEAM = "steam"
    SHORTCUT = "shortcut"
    # Installed Windows games imported read-only from other launchers, and
    # executables added by hand ("Add game…").
    HEROIC_EPIC = "heroic-epic"
    HEROIC_GOG = "heroic-gog"
    HEROIC_AMAZON = "heroic-amazon"
    LUTRIS = "lutris"
    BOTTLES = "bottles"
    CUSTOM = "custom"

    @property
    def is_steam(self) -> bool:
        """Whether Steam knows the game (Steam app or non-Steam shortcut)."""
        return self in {GameSource.STEAM, GameSource.SHORTCUT}

    @property
    def display_name(self) -> str:
        return _SOURCE_NAMES[self]


_SOURCE_NAMES = {
    GameSource.STEAM: "Steam",
    GameSource.SHORTCUT: "non-Steam",
    GameSource.HEROIC_EPIC: "Heroic · Epic",
    GameSource.HEROIC_GOG: "Heroic · GOG",
    GameSource.HEROIC_AMAZON: "Heroic · Amazon",
    GameSource.LUTRIS: "Lutris",
    GameSource.BOTTLES: "Bottles",
    GameSource.CUSTOM: "Custom",
}


@dataclass(frozen=True, slots=True)
class SteamLaunchOption:
    label: str
    executable: str
    arguments: str = ""
    working_directory: str = ""
    launch_index: int = -1
    available: bool = True
    platform: str = "windows"
    launch_type: str = "default"


@dataclass(slots=True)
class GameEntry:
    source: GameSource
    app_id: int
    name: str
    steam_root: Path
    library_root: Path
    install_dir: Path | None = None
    shortcut_exe: str = ""
    shortcut_start_dir: str = ""
    default_executable: str = ""
    launch_options: tuple[SteamLaunchOption, ...] = ()
    default_uses_native_runtime: bool = False
    # Steam Linux Runtime container a native launch must run inside, such as
    # "SteamLinuxRuntime_sniper", and its install directory when installed.
    linux_runtime: str = ""
    linux_runtime_dir: Path | None = None
    # Games from other launchers: the launcher's own stable ID for the game
    # (Epic/GOG/Amazon app name, Lutris config name, Bottles program, or the
    # ID "Add game…" generated). It replaces the Steam root and app ID in
    # ``key``. ``app_id`` is then only a derived local number.
    external_id: str = ""
    # Compatibility-data directory (the folder that holds ``pfx/``) to use
    # instead of Steam's compatdata/<app ID>.
    prefix_dir: Path | None = None
    default_arguments: str = ""

    @property
    def key(self) -> str:
        if not self.source.is_steam:
            return f"{self.source.value}:{self.external_id}"
        return f"{self.source.value}:{self.steam_root}:{self.app_id}"

    @property
    def default_prefix(self) -> Path:
        if self.prefix_dir is not None:
            return self.prefix_dir
        return self.library_root / "steamapps" / "compatdata" / str(self.app_id)

    @property
    def default_overlay_app_id(self) -> str:
        """The app ID a new profile gives the Steam overlay; shortcuts use 480."""
        if self.source == GameSource.SHORTCUT:
            return "480"
        return str(self.app_id) if self.source == GameSource.STEAM else ""

    @property
    def label(self) -> str:
        if not self.source.is_steam:
            return f"{self.name} ({self.source.display_name})"
        suffix = "non-Steam" if self.source == GameSource.SHORTCUT else "Steam"
        return f"{self.name} - {self.app_id} ({suffix})"


@dataclass(slots=True)
class ProtonInstallation:
    display_name: str
    launcher: Path
    root: Path
    source: str
    steam_tool_id: str = ""


@dataclass(slots=True)
class PrefixMetadata:
    prefix: Path
    state: str
    display_name: str
    version: str = ""
    proton_root: Path | None = None

    @property
    def badge(self) -> str:
        if self.state == "uninitialized":
            return "Prefix: Uninitialized"
        if self.state == "known":
            return f"Prefix: {self.display_name}"
        return f"Prefix: Unknown ({self.version or 'unrecognized'})"


@dataclass(slots=True)
class LaunchProfile:
    id: str
    name: str
    game_key: str
    proton_path: str = ""
    mode: str = "executable"
    executable: str = ""
    command: str = ""
    arguments: str = ""
    working_directory: str = ""
    environment_text: str = ""
    run_as_admin: bool = False
    launch_through_steam: bool = False
    inject_steam_overlay: bool = False
    overlay_app_id: str = ""
    apply_online_fix: bool = False
    launch_wemod: bool = False
    enable_gamemode: bool = False
    enable_mangohud: bool = False
    # Write a MangoHud frame-time log and summarize it after the session.
    record_performance: bool = False
    enable_gamescope: bool = False
    enable_wayland: bool = False
    prefer_discrete_gpu: bool = False
    gpu_device: str = ""
    dlss_upgrade: bool = False
    dlss_indicator: bool = False
    streamline_upgrade: bool = False
    fsr4_upgrade: bool = False
    fsr4_indicator: bool = False
    xess_upgrade: bool = False
    use_optiscaler: bool = False
    vulkan_reflex: bool = False
    lsfg_mode: str = "auto"
    lsfg_profile: str = ""
    lsfg_multiplier: int = 2
    lsfg_flow_scale: int = 100
    lsfg_performance_mode: bool = False
    enable_hdr: bool = False
    force_nvapi: bool = False
    disable_esync: bool = False
    disable_fsync: bool = False
    use_wined3d: bool = False
    enable_proton_log: bool = False
    force_large_address_aware: bool = False
    prefer_sdl_input: bool = False
    enable_wayland_raw_input: bool = False
    dxvk_hud: str = "off"
    # DXVK/VKD3D-Proton tuning (dxvk_tuning.py): FPS cap (0 = off),
    # comma-separated VKD3D_CONFIG flags, VKD3D_FEATURE_LEVEL ("" = default)
    # and the managed dxvk.conf text.
    dxvk_frame_rate: int = 0
    hide_nvidia_gpu: bool = False
    vkd3d_config: str = ""
    vkd3d_feature_level: str = ""
    dxvk_conf: str = ""
    # DLL name → Wine load order ("n,b", "b,n", "n", "b", "" = disabled),
    # merged into WINEDLLOVERRIDES by dll_overrides.game_dll_overrides.
    dll_overrides: dict[str, str] = field(default_factory=dict)
    wine_debug: str = ""
    gamescope_window_mode: str = "borderless"
    gamescope_game_width: int = 0
    gamescope_game_height: int = 0
    gamescope_output_width: int = 0
    gamescope_output_height: int = 0
    gamescope_refresh_rate: int = 0
    gamescope_fps_limit: int = 0
    gamescope_scaler: str = "auto"
    gamescope_filter: str = "linear"
    gamescope_sharpness: int = 10
    gamescope_adaptive_sync: bool = False
    gamescope_extra_arguments: str = ""
    use_default_proton: bool = True
    use_native_runtime: bool = False
    # Compatibility folder this profile launches in instead of the game's
    # prefix (profile_prefix.py); empty means the game's prefix.
    profile_prefix: str = ""
    # Host commands around the launch (launch_hooks.py): shell commands run
    # before the launch and after the session ends, and a wrapper program
    # placed in front of the game command.
    pre_launch_command: str = ""
    pre_launch_abort_on_failure: bool = True
    pre_launch_timeout: int = 60
    post_exit_command: str = ""
    post_exit_timeout: int = 60
    wrapper_command: str = ""
    followup_enabled: bool = False
    wait_for_executable: str = ""
    wait_for_primary_executable: bool = False
    followup_delay: float = 0.0
    followup_mode: str = "executable"
    followup_executable: str = ""
    followup_command: str = ""
    followup_arguments: str = ""
    followup_run_as_admin: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> LaunchProfile:
        fields = cls.__dataclass_fields__
        return cls(**{key: item for key, item in value.items() if key in fields})


@dataclass(slots=True)
class LaunchSpec:
    program: str
    arguments: list[str]
    environment: dict[str, str]
    working_directory: str


@dataclass(slots=True)
class DiscoveryIssue:
    path: Path
    message: str
    severity: str = "warning"
