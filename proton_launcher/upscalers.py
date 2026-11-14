# SPDX-License-Identifier: GPL-3.0-only
"""Upscaler upgrades provided by community Proton builds, and lsfg-vk."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    tomllib = None


@dataclass(frozen=True, slots=True)
class ProtonSwitch:
    field: str
    variable: str
    label: str
    tooltip: str


# GE-Proton, Proton-CachyOS, DW-Proton and Proton-EM read these through
# protonfixes. "1" selects the build's default version; a version string in the
# profile environment pins one, and the toggle keeps that pin.
UPSCALER_SWITCHES = (
    ProtonSwitch(
        "dlss_upgrade",
        "PROTON_DLSS_UPGRADE",
        "Upgrade DLSS to the latest version",
        "Downloads current nvngx_dlss DLLs into the prefix (NVIDIA GPUs)",
    ),
    ProtonSwitch(
        "dlss_indicator",
        "PROTON_DLSS_INDICATOR",
        "Show the DLSS indicator",
        "Draws NVIDIA's on-screen DLSS version and preset overlay",
    ),
    ProtonSwitch(
        "streamline_upgrade",
        "PROTON_STREAMLINE_UPGRADE",
        "Upgrade NVIDIA Streamline",
        "Replaces old sl.*.dll files so driver DLSS overrides and frame "
        "generation work",
    ),
    ProtonSwitch(
        "fsr4_upgrade",
        "PROTON_FSR4_UPGRADE",
        "Upgrade FSR 3.1 to FSR 4",
        "Downloads AMD's FSR 4 provider DLL (AMD RDNA 3 and RDNA 4 GPUs)",
    ),
    ProtonSwitch(
        "fsr4_indicator",
        "PROTON_FSR4_INDICATOR",
        "Show the FSR 4 indicator",
        "Draws AMD's on-screen FSR 4 overlay",
    ),
    ProtonSwitch(
        "xess_upgrade",
        "PROTON_XESS_UPGRADE",
        "Upgrade XeSS to the latest version",
        "Downloads current Intel XeSS DLLs into the prefix",
    ),
    ProtonSwitch(
        "use_optiscaler",
        "PROTON_USE_OPTISCALER",
        "Use OptiScaler",
        "Installs OptiScaler so games with one upscaler can use DLSS, FSR or "
        "XeSS. Press Insert in game for its menu",
    ),
    ProtonSwitch(
        "vulkan_reflex",
        "DXVK_NVAPI_VKREFLEX",
        "NVIDIA Reflex for Vulkan and DXVK games",
        "Loads DXVK-NVAPI's Vulkan Reflex layer (NVIDIA GPUs)",
    ),
)
UPSCALER_FIELDS = tuple(switch.field for switch in UPSCALER_SWITCHES)

LSFG_MODES = ("auto", "off", "profile", "custom")
LSFG_LAYER_NAME = "VK_LAYER_LSFGVK_frame_generation"
LEGACY_LSFG_LAYER_NAME = "VK_LAYER_LS_frame_generation"


@lru_cache(maxsize=64)
def _proton_script_text(path: str, mtime_ns: int) -> str:
    del mtime_ns  # cache key only
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def supported_switches(proton_path: str | Path) -> set[str]:
    """Variables from UPSCALER_SWITCHES the Proton script reads."""
    path = Path(proton_path).expanduser()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return set()
    text = _proton_script_text(str(path), mtime)
    return {
        switch.variable
        for switch in UPSCALER_SWITCHES
        if re.search(rf"[\"']{switch.variable}[\"']", text)
    }


def apply_upscaler_environment(
    values: dict[str, bool], environment: dict[str, str]
) -> set[str]:
    applied: set[str] = set()
    for switch in UPSCALER_SWITCHES:
        if values.get(switch.field):
            current = environment.get(switch.variable, "")
            if current in {"", "0"}:
                environment[switch.variable] = "1"
            applied.add(switch.variable)
    return applied


def _layer_directories() -> list[Path]:
    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    data_dirs = [
        Path(item)
        for item in (
            os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        ).split(":")
        if item
    ]
    roots = [config_home, data_home, Path("/etc/xdg"), Path("/etc"), *data_dirs]
    return [root / "vulkan" / "implicit_layer.d" for root in roots]


@dataclass(frozen=True, slots=True)
class LsfgInstall:
    manifest: Path
    legacy: bool
    version: str = ""


def detect_lsfg(directories: list[Path] | None = None) -> LsfgInstall | None:
    """Find the lsfg-vk Vulkan layer manifest, preferring the 2.x layer."""
    legacy: LsfgInstall | None = None
    for directory in directories if directories is not None else _layer_directories():
        try:
            manifests = sorted(directory.glob("*.json"))
        except OSError:
            continue
        for manifest in manifests:
            try:
                layer = json.loads(manifest.read_text(encoding="utf-8"))["layer"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            name = layer.get("name", "") if isinstance(layer, dict) else ""
            version = str(layer.get("implementation_version", ""))
            if name == LSFG_LAYER_NAME:
                return LsfgInstall(manifest, False, version)
            if name == LEGACY_LSFG_LAYER_NAME and legacy is None:
                legacy = LsfgInstall(manifest, True, version)
    return legacy


def lsfg_config_path() -> Path:
    configured = os.environ.get("LSFGVK_CONFIG")
    if configured:
        return Path(configured).expanduser()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    user = config_home / "lsfg-vk" / "conf.toml"
    system = Path("/etc/lsfg-vk/conf.toml")
    return user if user.is_file() or not system.is_file() else system


def lsfg_profile_names(path: Path | None = None) -> list[str]:
    """Profile names from lsfg-vk's conf.toml, in file order."""
    path = path or lsfg_config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if tomllib is not None:
        try:
            profiles = tomllib.loads(text).get("profile", [])
        except tomllib.TOMLDecodeError:
            return []
        if not isinstance(profiles, list):
            return []
        return [
            str(item["name"])
            for item in profiles
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]
    names: list[str] = []
    in_profile = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_profile = stripped == "[[profile]]"
            continue
        match = re.match(r'name\s*=\s*"((?:[^"\\]|\\.)*)"', stripped)
        if in_profile and match:
            names.append(match.group(1).replace('\\"', '"'))
    return names


def lsfg_environment(
    mode: str,
    profile_name: str = "",
    multiplier: int = 2,
    flow_scale_percent: int = 100,
    performance_mode: bool = False,
) -> dict[str, str]:
    """Environment for lsfg-vk 2.x. ``auto`` leaves the config file in charge."""
    if mode == "auto":
        return {}
    if mode == "off":
        return {"DISABLE_LSFGVK": "1"}
    if mode == "profile":
        if not profile_name.strip():
            raise ValueError("Choose an lsfg-vk profile")
        return {"LSFGVK_PROFILE": profile_name}
    if mode == "custom":
        if multiplier < 2:
            raise ValueError("The lsfg-vk multiplier must be at least 2")
        if not 25 <= flow_scale_percent <= 100:
            raise ValueError("The lsfg-vk flow scale must be between 25% and 100%")
        environment = {
            "LSFGVK_ENV": "1",
            "LSFGVK_MULTIPLIER": str(multiplier),
            "LSFGVK_FLOW_SCALE": f"{flow_scale_percent / 100:.2f}",
        }
        if performance_mode:
            environment["LSFGVK_PERFORMANCE_MODE"] = "1"
        return environment
    raise ValueError(f"Unknown lsfg-vk mode: {mode}")
