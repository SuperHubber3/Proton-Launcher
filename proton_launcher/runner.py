# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from urllib.parse import quote

from .dll_overrides import game_dll_overrides
from .dxvk_tuning import apply_dxvk_tuning
from .gpus import (
    GpuDevice,
    detect_gpus,
    find_gpu,
    gamescope_device_argument,
    gpu_environment,
)
from .launch_hooks import wrapper_arguments
from .models import (
    DEFAULT_WEMOD_WINEDLLOVERRIDES,
    GameEntry,
    LaunchProfile,
    LaunchSpec,
)
from .performance import (
    MANGOHUD_CONFIG_VARIABLE,
    apply_performance_logging,
    records_performance,
)
from .profile_prefix import profile_prefix_path, require_steam_compatible
from .resources import data_path
from .steam_accounts import steam_client_command
from .upscalers import (
    UPSCALER_FIELDS,
    apply_upscaler_environment,
    detect_lsfg,
    lsfg_environment,
)
from .util import expanded_path, unquote_path

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
WINDOWS_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$")
RUNAS_HELPER = data_path("helpers", "runas-helper.exe.so")
WEMOD_OVERRIDES_VARIABLE = "PL_WEMOD_WINEDLLOVERRIDES"
WEMOD_STEAM_LIBRARY_VARIABLE = "PL_WEMOD_STEAM_LIBRARY"
WEMOD_STEAM_APP_ID_VARIABLE = "PL_WEMOD_STEAM_APP_ID"
WEMOD_GAME_WRAPPER_VARIABLE = "PL_GAME_WRAPPER_ARGUMENTS"
WEMOD_GAME_ENVIRONMENT_VARIABLE = "PL_GAME_ONLY_ENVIRONMENT"
WEMOD_DISPLAY_NOTICE_VARIABLE = "PL_WEMOD_DISPLAY_NOTICE"
WEMOD_BRIDGE = Path(__file__).resolve().parent / "wemod_bridge.py"
SYSTEM_DATA_DIRS = ("/usr/local/share", "/usr/share")


def _runtime_environment(
    profile: LaunchProfile, environment: dict[str, str]
) -> set[str]:
    """Apply profile switches without clearing user-supplied environment values."""
    switches = {
        "PROTON_ENABLE_WAYLAND": profile.enable_wayland or profile.enable_hdr,
        "PROTON_ENABLE_HDR": profile.enable_hdr,
        "PROTON_FORCE_NVAPI": profile.force_nvapi,
        "PROTON_NO_ESYNC": profile.disable_esync,
        "PROTON_NO_FSYNC": profile.disable_fsync,
        "PROTON_USE_WINED3D": profile.use_wined3d,
        "PROTON_LOG": profile.enable_proton_log or bool(profile.wine_debug.strip()),
        "PROTON_FORCE_LARGE_ADDRESS_AWARE": profile.force_large_address_aware,
        "PROTON_PREFER_SDL": profile.prefer_sdl_input,
    }
    applied: set[str] = set()
    for name, enabled in switches.items():
        if enabled:
            environment[name] = "1"
            applied.add(name)
    if profile.enable_wayland_raw_input:
        environment["WAYLANDDRV_RAWINPUT"] = "1"
        applied.add("WAYLANDDRV_RAWINPUT")
    if profile.dxvk_hud != "off":
        environment["DXVK_HUD"] = profile.dxvk_hud
        applied.add("DXVK_HUD")
    if profile.wine_debug.strip():
        environment["WINEDEBUG"] = profile.wine_debug.strip()
        applied.add("WINEDEBUG")
    applied |= apply_upscaler_environment(
        {field: getattr(profile, field) for field in UPSCALER_FIELDS}, environment
    )
    return applied


def _selected_gpu(profile: LaunchProfile) -> tuple[GpuDevice, list[GpuDevice]] | None:
    slot = profile.gpu_device.strip()
    if not slot:
        return None
    gpus = detect_gpus()
    gpu = find_gpu(slot, gpus)
    if gpu is None:
        raise ValueError(
            f"The selected GPU ({slot}) was not found. Choose another GPU under "
            "Configure."
        )
    return gpu, gpus


def _apply_device_environment(
    profile: LaunchProfile, environment: dict[str, str]
) -> set[str]:
    """Apply GPU selection and lsfg-vk settings, which also affect native games."""
    values: dict[str, str] = {}
    selected = _selected_gpu(profile)
    if selected is not None:
        values.update(gpu_environment(*selected))
    if profile.lsfg_mode in {"profile", "custom"}:
        install = detect_lsfg()
        if install is None:
            raise ValueError("lsfg-vk frame generation is enabled but not installed")
        if install.legacy:
            raise ValueError(
                "lsfg-vk frame generation settings require lsfg-vk 2.0 or newer"
            )
    values.update(
        lsfg_environment(
            profile.lsfg_mode,
            profile.lsfg_profile,
            profile.lsfg_multiplier,
            profile.lsfg_flow_scale,
            profile.lsfg_performance_mode,
        )
    )
    environment.update(values)
    return set(values)


def _gamescope_arguments(profile: LaunchProfile) -> list[str]:
    arguments: list[str] = []
    mode_flags = {"fullscreen": "-f", "borderless": "-b", "windowed": None}
    if profile.gamescope_window_mode not in mode_flags:
        raise ValueError("Gamescope window mode is invalid")
    mode = mode_flags[profile.gamescope_window_mode]
    if mode:
        arguments.append(mode)
    dimensions = (
        ("-w", profile.gamescope_game_width),
        ("-h", profile.gamescope_game_height),
        ("-W", profile.gamescope_output_width),
        ("-H", profile.gamescope_output_height),
        ("-r", profile.gamescope_refresh_rate),
        ("--framerate-limit", profile.gamescope_fps_limit),
    )
    for flag, value in dimensions:
        if value:
            arguments.extend((flag, str(value)))
    if profile.gamescope_scaler != "auto":
        arguments.extend(("-S", profile.gamescope_scaler))
    if profile.gamescope_filter != "linear":
        arguments.extend(("-F", profile.gamescope_filter))
    if profile.gamescope_filter in {"fsr", "nis"}:
        arguments.extend(("--sharpness", str(profile.gamescope_sharpness)))
    if profile.gamescope_adaptive_sync:
        arguments.append("--adaptive-sync")
    if profile.enable_hdr:
        arguments.append("--hdr-enabled")
    if profile.enable_mangohud:
        arguments.append("--mangoapp")
    selected_gpu = _selected_gpu(profile)
    if selected_gpu:
        arguments.extend(gamescope_device_argument(selected_gpu[0]))
    arguments.extend(shlex.split(profile.gamescope_extra_arguments))
    return arguments


def _required_program(program: str, feature: str) -> str:
    path = shutil.which(program)
    if not path:
        raise ValueError(f"{feature} is enabled but {program} is not installed")
    return path


def _host_wrapper_arguments(
    profile: LaunchProfile, *, allow_gamescope: bool = True
) -> list[str]:
    """Return host-side command elements placed before Proton."""
    arguments: list[str] = []
    if profile.prefer_discrete_gpu and not profile.gpu_device.strip():
        switcherooctl = _required_program("switcherooctl", "Discrete GPU preference")
        arguments.extend((switcherooctl, "launch"))
    if profile.enable_gamescope and allow_gamescope:
        gamescope = _required_program("gamescope", "Gamescope")
        if profile.enable_mangohud:
            _required_program("mangoapp", "MangoHud with Gamescope")
        arguments.extend((gamescope, *_gamescope_arguments(profile), "--"))
    if profile.enable_gamemode:
        arguments.append(_required_program("gamemoderun", "GameMode"))
    # The profile's own wrapper (launch_hooks.py): inside Gamescope, after
    # GameMode, before MangoHud and Proton or the runtime's entry point.
    arguments.extend(wrapper_arguments(profile))
    if profile.enable_mangohud and not (profile.enable_gamescope and allow_gamescope):
        arguments.append(_required_program("mangohud", "MangoHud"))
    return arguments


def _wrap_launch_spec(
    program: str | Path,
    arguments: list[str],
    environment: dict[str, str],
    working: Path,
    profile: LaunchProfile,
) -> LaunchSpec:
    wrappers = _host_wrapper_arguments(profile)
    command = [*wrappers, str(program), *arguments]
    return LaunchSpec(command[0], command[1:], environment, str(working))


def _apply_overlay_environment(
    game: GameEntry, profile: LaunchProfile, environment: dict[str, str]
) -> None:
    if not profile.inject_steam_overlay:
        return
    if not game.source.is_steam:
        raise ValueError(
            "Steam overlay injection is only available for Steam games and shortcuts"
        )
    app_id = profile.overlay_app_id.strip() or str(game.app_id)
    if not app_id.isdigit() or int(app_id) < 1:
        raise ValueError("Overlay app ID must be a positive integer")
    renderer32 = game.steam_root / "ubuntu12_32" / "gameoverlayrenderer.so"
    renderer64 = game.steam_root / "ubuntu12_64" / "gameoverlayrenderer.so"
    missing = [str(path) for path in (renderer32, renderer64) if not path.is_file()]
    if missing:
        raise ValueError("Steam overlay renderer is missing: " + ", ".join(missing))
    preload = ":".join((str(renderer32), str(renderer64)))
    if environment.get("LD_PRELOAD"):
        preload += ":" + environment["LD_PRELOAD"]
    environment["LD_PRELOAD"] = preload
    environment["SteamAppId"] = app_id
    environment["SteamGameId"] = app_id
    environment["SteamOverlayGameId"] = app_id


def _build_native_launch_spec(
    game: GameEntry,
    profile: LaunchProfile,
    session_id: str = "",
    performance_dir: Path | None = None,
) -> LaunchSpec:
    if profile.enable_hdr and not profile.enable_gamescope:
        raise ValueError("Native HDR requires Gamescope")
    if profile.launch_wemod:
        raise ValueError("Launch with WeMod requires Proton")
    if profile.run_as_admin:
        raise ValueError("Run as administrator requires Proton")
    if profile.apply_online_fix:
        raise ValueError("Online-fix overrides require Proton")

    executable_path: Path | None = None
    if profile.mode == "executable":
        if not profile.executable.strip():
            raise ValueError("Choose an executable")
        executable_path = expanded_path(profile.executable)
        if not executable_path.is_file():
            raise ValueError(f"Executable does not exist: {executable_path}")
        if not os.access(executable_path, os.X_OK):
            raise ValueError(
                f"Native executable is not marked executable: {executable_path}"
            )
        program = str(executable_path)
        arguments = shlex.split(profile.arguments)
    else:
        command = shlex.split(profile.command)
        if not command:
            raise ValueError("Enter a command")
        program, *arguments = command
        arguments.extend(shlex.split(profile.arguments))

    environment = process_environment()
    environment.update(parse_environment_text(profile.environment_text))
    _apply_device_environment(profile, environment)
    if session_id:
        environment["PROTON_LAUNCHER_SESSION_ID"] = session_id
    if performance_dir is not None and records_performance(profile):
        apply_performance_logging(environment, performance_dir)
    _apply_overlay_environment(game, profile, environment)
    if profile.working_directory:
        working_value = unquote_path(profile.working_directory)
        if WINDOWS_PATH.match(working_value):
            raise ValueError("Windows working directories require Proton")
        working = expanded_path(working_value)
        if not working.is_dir():
            raise ValueError(f"Working directory does not exist: {working}")
    elif executable_path:
        working = executable_path.parent
    elif game.shortcut_start_dir and expanded_path(game.shortcut_start_dir).is_dir():
        working = expanded_path(game.shortcut_start_dir)
    else:
        working = Path.home()
    if game.linux_runtime:
        program, arguments = _linux_runtime_command(
            game, program, arguments, environment
        )
    return _wrap_launch_spec(program, arguments, environment, working, profile)


def _linux_runtime_command(
    game: GameEntry, program: str, arguments: list[str], environment: dict[str, str]
) -> tuple[str, list[str]]:
    """Run a native game inside the Steam Linux Runtime container Steam uses."""
    entry_point = (
        game.linux_runtime_dir / "_v2-entry-point" if game.linux_runtime_dir else None
    )
    if entry_point is None or not entry_point.is_file():
        raise ValueError(
            f"{game.name} must run inside {game.linux_runtime}, which is not "
            "installed. Launch the game once from Steam, which installs it, or "
            "install it from the Tools section of the Steam library"
        )
    # pressure-vessel reads these to decide which host directories to share
    # into the container; Steam sets them for its own native launches.
    if game.install_dir:
        environment.setdefault("STEAM_COMPAT_INSTALL_PATH", str(game.install_dir))
    environment.setdefault("STEAM_COMPAT_LIBRARY_PATHS", str(game.library_root))
    environment.setdefault("STEAM_COMPAT_CLIENT_INSTALL_PATH", str(game.steam_root))
    environment.setdefault("STEAM_COMPAT_APP_ID", str(game.app_id))
    return str(entry_point), [
        "--verb=waitforexitandrun",
        "--",
        program,
        *arguments,
    ]


def process_environment() -> dict[str, str]:
    """Copy the environment and keep system data files discoverable."""
    environment = dict(os.environ)
    data_dirs = [
        value for value in environment.get("XDG_DATA_DIRS", "").split(":") if value
    ]
    for directory in SYSTEM_DATA_DIRS:
        if directory not in data_dirs:
            data_dirs.append(directory)
    environment["XDG_DATA_DIRS"] = ":".join(data_dirs)
    return environment


def clean_process_output(text: str) -> str:
    """Hide expected, harmless loader warnings.

    That covers the Steam overlay's dual-architecture preload warnings, and
    the Vulkan loader's complaint when lsfg-vk declines to load into a program
    it has no profile for (it refuses the loader handshake on purpose).
    """
    kept: list[str] = []
    for line in text.splitlines():
        lowered = line.casefold()
        benign = (
            "gameoverlayrenderer.so" in lowered
            and "wrong elf class" in lowered
            and "ignored" in lowered
        ) or (
            "liblsfg-vk-layer" in lowered
            and "failed to find 'vkgetinstanceprocaddr'" in lowered
        )
        if not benign:
            kept.append(line)
    return "\n".join(kept)


def prepare_compatdata_directory(prefix: Path) -> bool:
    """Create Proton's base compatdata directory before it opens pfx.lock."""
    prefix = prefix.resolve(strict=False)
    if prefix.exists():
        if not prefix.is_dir():
            raise ValueError(f"Compatibility-data path is not a directory: {prefix}")
        return False
    prefix.mkdir(parents=True, exist_ok=True)
    return True


def unquote_environment_value(value: str) -> str:
    """Remove shell-style outer quotes without altering the value inside."""
    value = value.strip()
    if value[:1] in {"'", '"'}:
        if len(value) < 2 or value[-1] != value[0]:
            raise ValueError("Unclosed quote in environment value")
        return value[1:-1]
    return value


def parse_environment_text(value: str) -> dict[str, str]:
    """Parse the profile environment editor without invoking a shell."""
    result: dict[str, str] = {}
    for number, line in enumerate(value.splitlines(), 1):
        if not line.strip():
            continue
        if "=" not in line:
            raise ValueError(f"Environment line {number} must be NAME=value")
        name, raw = line.split("=", 1)
        name = name.strip()
        if not ENV_NAME.match(name):
            raise ValueError(
                f"Invalid environment variable name on line {number}: {name}"
            )
        result[name] = unquote_environment_value(raw)
    return result


def resolve_wemod_executable(launcher: Path) -> Path:
    """Locate WeMod.exe belonging to the configured wemod-launcher checkout."""
    resolved = launcher.resolve(strict=True)
    root = resolved.parent.parent if resolved.parent.name == "src" else resolved.parent
    executable = root / "wemod_data" / "wemod_bin" / "WeMod.exe"
    if not executable.is_file():
        raise ValueError(f"Could not find the installed WeMod executable: {executable}")
    return executable


def resolve_working_directory(value: str, prefix: Path) -> Path:
    """Resolve either a host path or a Wine drive path to a host directory."""
    raw = value.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        raw = raw[1:-1]
    match = WINDOWS_PATH.match(raw)
    if not match:
        return expanded_path(raw)
    drive, remainder = match.groups()
    drive_mapping = prefix / "pfx" / "dosdevices" / f"{drive.casefold()}:"
    if not drive_mapping.exists():
        raise ValueError(f"Wine drive {drive.upper()}: is not mapped in this prefix")
    # Backslashes are separators in Wine paths, not literal host characters.
    parts = [part for part in re.split(r"[\\/]+", remainder) if part not in {"", "."}]
    if ".." in parts:
        raise ValueError("Working directory cannot contain '..' path segments")
    return drive_mapping.resolve(strict=False).joinpath(*parts)


def to_wine_path(path: Path, prefix: Path) -> str:
    """Translate a host path through the prefix's Wine drive mappings."""
    host = path.resolve(strict=False)
    mappings: list[tuple[int, str, Path]] = []
    for mapping in (prefix / "pfx" / "dosdevices").glob("?:"):
        try:
            root = mapping.resolve(strict=False)
            host.relative_to(root)
        except OSError, ValueError:
            continue
        mappings.append((len(root.parts), mapping.name[0].upper(), root))
    if not mappings:
        raise ValueError(f"No Wine drive maps the executable path: {host}")
    _, drive, root = max(mappings)
    relative = host.relative_to(root)
    suffix = "\\".join(relative.parts)
    return f"{drive}:\\{suffix}" if suffix else f"{drive}:\\"


def build_launch_spec(
    game: GameEntry,
    profile: LaunchProfile,
    prefix: Path | None = None,
    wemod_path: str = "",
    session_id: str = "",
    performance_dir: Path | None = None,
) -> LaunchSpec:
    """Build a direct launch.

    ``performance_dir`` is the session's MangoHud log folder; it is used only
    when the profile records performance with MangoHud enabled.
    """
    if profile.use_native_runtime:
        return _build_native_launch_spec(game, profile, session_id, performance_dir)
    proton = expanded_path(profile.proton_path)
    if not proton.is_file():
        raise ValueError(f"Proton launcher does not exist: {proton}")
    prefix_path = prefix or profile_prefix_path(profile) or game.default_prefix
    arguments = ["run"]
    executable_path: Path | None = None
    if profile.mode == "executable":
        if not profile.executable.strip():
            raise ValueError("Choose an executable")
        executable_path = expanded_path(profile.executable)
        if not executable_path.is_file():
            raise ValueError(f"Executable does not exist: {executable_path}")
        executable_arguments = shlex.split(profile.arguments)
        if profile.run_as_admin:
            if not RUNAS_HELPER.is_file():
                raise ValueError(
                    f"Run as administrator helper is missing: {RUNAS_HELPER}"
                )
            windows_executable = to_wine_path(executable_path, prefix_path)
            arguments = [
                "runinprefix",
                str(RUNAS_HELPER),
                windows_executable,
                *executable_arguments,
            ]
        else:
            arguments.append(str(executable_path))
            arguments.extend(executable_arguments)
    else:
        command = shlex.split(profile.command)
        if not command:
            raise ValueError("Enter a command")
        # Proton's runinprefix verb already prepends its bundled Wine binary.
        # Accept "wine explorer" as a friendly spelling without passing a
        # second, invalid Wine executable as the Windows target.
        if command[0].casefold() in {"wine", "wine64"}:
            command = command[1:]
        if not command:
            raise ValueError("Enter a command after wine")
        # Unlike cmd, Explorer does not navigate to the process working
        # directory unless it receives an explicit target.
        if (
            len(command) == 1
            and not profile.arguments.strip()
            and command[0].casefold() in {"explorer", "explorer.exe"}
        ):
            command.append(".")
        arguments = ["runinprefix"]
        arguments.extend(command)
        arguments.extend(shlex.split(profile.arguments))
    environment = process_environment()
    profile_environment = parse_environment_text(profile.environment_text)
    protected_environment = {
        "STEAM_COMPAT_DATA_PATH",
        "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    }
    for name, value in profile_environment.items():
        if name not in protected_environment:
            environment[name] = value
    game_only_environment = _runtime_environment(profile, environment)
    game_only_environment |= _apply_device_environment(profile, environment)
    try:
        game_only_environment |= apply_dxvk_tuning(
            profile, environment, profile_environment
        )
    except OSError as error:
        raise ValueError(f"Could not write the profile's dxvk.conf: {error}") from error
    # Online-fix defaults < environment text < the profile's DLL overrides.
    dll_overrides = game_dll_overrides(
        profile.dll_overrides,
        environment.get("WINEDLLOVERRIDES"),
        profile.apply_online_fix,
    )
    if dll_overrides is not None:
        environment["WINEDLLOVERRIDES"] = dll_overrides
    environment["STEAM_COMPAT_DATA_PATH"] = str(prefix_path)
    environment["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(game.steam_root)
    if performance_dir is not None and records_performance(profile):
        # Gamescope passes the environment on to mangoapp, which logs too.
        apply_performance_logging(environment, performance_dir)
        game_only_environment.add(MANGOHUD_CONFIG_VARIABLE)
    _apply_overlay_environment(game, profile, environment)
    if profile.working_directory:
        working = resolve_working_directory(profile.working_directory, prefix_path)
        if not working.is_dir():
            raise ValueError(f"Working directory does not exist: {working}")
    elif executable_path:
        working = executable_path.parent
    elif game.shortcut_start_dir and expanded_path(game.shortcut_start_dir).is_dir():
        working = expanded_path(game.shortcut_start_dir)
    else:
        working = Path.home()
    if profile.launch_wemod:
        if profile.mode != "executable":
            raise ValueError("Launch with WeMod can only be used with an executable")
        if profile.run_as_admin:
            raise ValueError(
                "Launch with WeMod cannot be combined with Run as administrator"
            )
        shared_prefix_display = {
            "PROTON_ENABLE_HDR",
            "PROTON_ENABLE_WAYLAND",
            "PROTON_USE_WAYLAND",
            "WAYLANDDRV_RAWINPUT",
        }
        disabled_display = shared_prefix_display & environment.keys()
        if disabled_display:
            for name in disabled_display:
                environment.pop(name, None)
                game_only_environment.discard(name)
            environment[WEMOD_DISPLAY_NOTICE_VARIABLE] = "1"
        wemod = expanded_path(wemod_path)
        if not wemod.is_file():
            raise ValueError(f"WeMod launcher does not exist: {wemod}")
        game_overrides = environment.get("WINEDLLOVERRIDES", "")
        wemod_executable = resolve_wemod_executable(wemod)
        environment[WEMOD_OVERRIDES_VARIABLE] = DEFAULT_WEMOD_WINEDLLOVERRIDES
        if game.source.value == "steam":
            environment[WEMOD_STEAM_LIBRARY_VARIABLE] = str(game.library_root)
            environment[WEMOD_STEAM_APP_ID_VARIABLE] = str(game.app_id)
        if game_overrides:
            environment["WINEDLLOVERRIDES"] = game_overrides
        else:
            environment.pop("WINEDLLOVERRIDES", None)
        environment["STEAM_COMPAT_TOOL_PATHS"] = str(proton.parent)
        wrappers = _host_wrapper_arguments(profile, allow_gamescope=False)
        if wrappers:
            environment[WEMOD_GAME_WRAPPER_VARIABLE] = json.dumps(wrappers)
        if game_only_environment:
            environment[WEMOD_GAME_ENVIRONMENT_VARIABLE] = json.dumps(
                sorted(game_only_environment)
            )
        return LaunchSpec(
            sys.executable,
            [
                str(WEMOD_BRIDGE),
                str(proton),
                str(wemod_executable),
                json.dumps(arguments),
            ],
            environment,
            str(working),
        )
    return _wrap_launch_spec(proton, arguments, environment, working, profile)


def build_followup_launch_spec(
    game: GameEntry, profile: LaunchProfile, prefix: Path | None = None
) -> LaunchSpec:
    """Build the secondary launch using the primary profile's Proton context."""
    followup = LaunchProfile(
        id="follow-up",
        name="Follow-up",
        game_key=game.key,
        proton_path=profile.proton_path,
        use_native_runtime=profile.use_native_runtime,
        mode=profile.followup_mode,
        executable=profile.followup_executable,
        command=profile.followup_command,
        arguments=profile.followup_arguments,
        working_directory=profile.working_directory,
        environment_text=profile.environment_text,
        apply_online_fix=profile.apply_online_fix,
        dll_overrides=dict(profile.dll_overrides),
        run_as_admin=profile.followup_run_as_admin,
        profile_prefix=profile.profile_prefix,
    )
    return build_launch_spec(game, followup, prefix)


def build_wemod_launch_spec(
    game: GameEntry,
    profile: LaunchProfile,
    wemod_path: str,
    prefix: Path | None = None,
) -> LaunchSpec:
    """Build a standalone WeMod launch in the selected game's prefix."""
    proton = expanded_path(profile.proton_path)
    if not proton.is_file():
        raise ValueError(f"Proton launcher does not exist: {proton}")
    wemod = expanded_path(wemod_path)
    if not wemod.is_file():
        raise ValueError(f"WeMod launcher does not exist: {wemod}")

    prefix_path = prefix or profile_prefix_path(profile) or game.default_prefix
    wemod_executable = resolve_wemod_executable(wemod)
    environment = process_environment()
    environment["STEAM_COMPAT_DATA_PATH"] = str(prefix_path)
    environment["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(game.steam_root)
    environment["STEAM_COMPAT_TOOL_PATHS"] = str(proton.parent)
    environment[WEMOD_OVERRIDES_VARIABLE] = DEFAULT_WEMOD_WINEDLLOVERRIDES
    if game.source.value == "steam":
        environment[WEMOD_STEAM_LIBRARY_VARIABLE] = str(game.library_root)
        environment[WEMOD_STEAM_APP_ID_VARIABLE] = str(game.app_id)

    return LaunchSpec(
        sys.executable,
        [
            str(WEMOD_BRIDGE),
            str(proton),
            str(wemod_executable),
            "[]",
            "--wemod-only",
        ],
        environment,
        str(Path.home()),
    )


def _selected_steam_launch_type(game: GameEntry, profile: LaunchProfile | None) -> str:
    if profile is None or profile.mode != "executable" or not game.launch_options:
        return "default"
    executable = expanded_path(profile.executable)
    matches = [
        option
        for option in game.launch_options
        if expanded_path(option.executable) == executable
        and option.arguments.strip() == profile.arguments.strip()
        and (
            not option.working_directory
            or expanded_path(option.working_directory)
            == expanded_path(profile.working_directory)
        )
    ]
    if not matches:
        raise ValueError(
            "Launch through Steam requires one of the game's Steam launch options"
        )
    option = matches[0]
    if not option.available:
        raise ValueError(f"The Steam launch option “{option.label}” is unavailable")
    return option.launch_type or "default"


def build_steam_launch_spec(
    game: GameEntry, profile: LaunchProfile | None = None
) -> LaunchSpec:
    """Ask the Steam client to launch a registered Steam or shortcut app."""
    # Steam always uses its own compatdata folder for the game.
    require_steam_compatible(profile)
    if not game.source.is_steam:
        raise ValueError(
            f"{game.name} is not in Steam; turn off Launch through Steam to "
            "launch it directly"
        )
    # A Flatpak or Snap library must be handed to that client, not a native one.
    program, *client_arguments = steam_client_command(game.steam_root)
    found = shutil.which(program) or ("/" in program and Path(program).is_file())
    if not found:
        raise ValueError("Could not find the Steam client executable")
    working = (
        game.install_dir
        if game.install_dir and game.install_dir.is_dir()
        else Path.home()
    )
    if game.source.value == "shortcut":
        # Steam stores a signed/unsigned 32-bit shortcut app ID, but its
        # rungameid URI uses a 64-bit game ID with the shortcut type marker.
        game_id = ((game.app_id & 0xFFFFFFFF) << 32) | 0x02000000
        arguments = [f"steam://rungameid/{game_id}"]
    else:
        launch_type = _selected_steam_launch_type(game, profile)
        duplicate_type = (
            sum(
                option.launch_type.casefold() == launch_type.casefold()
                for option in game.launch_options
            )
            > 1
        )
        if len(game.launch_options) > 1 and (
            launch_type.casefold() == "config" or duplicate_type
        ):
            launch_type = "dialog"
        suffix = (
            f"/{quote(launch_type, safe='')}"
            if launch_type.casefold() != "default"
            else ""
        )
        # Unlike steam://run, this route can select an appinfo launch type and
        # reports an update requirement instead of immediately repairing files.
        # Steam's dialog route honors its saved choice when several entries
        # share a launch type, so it is the only safe external route then.
        arguments = [f"steam://launch/{game.app_id}{suffix}"]
    return LaunchSpec(
        program, [*client_arguments, *arguments], process_environment(), str(working)
    )
