# SPDX-License-Identifier: GPL-3.0-only
"""DXVK and VKD3D-Proton tuning: environment variables and a managed dxvk.conf.

Checked against the DXVK and VKD3D-Proton DLLs in GE-Proton11-12,
Proton Experimental 11.0 (2026-11-12), DW-Proton 11.0-17 and
Proton-CachyOS 11.0 (2026-10-15):

- DXVK reads ``DXVK_CONFIG_FILE`` and ``DXVK_CONFIG`` (inline ``key=value``
  pairs separated by ``;``, applied over the file) but not ``DXVK_FRAME_RATE``.
  GE-Proton, Proton-CachyOS and DW-Proton translate ``DXVK_FRAME_RATE`` into
  ``DXVK_CONFIG`` through protonfixes; Valve's Proton does not. The FPS cap
  therefore also adds ``dxgi.maxFrameRate`` and ``d3d9.maxFrameRate`` to
  ``DXVK_CONFIG`` so it works with every build.
- VKD3D-Proton reads ``VKD3D_FRAME_RATE``, ``VKD3D_FEATURE_LEVEL`` (11_0 to
  12_2) and ``VKD3D_CONFIG``; ``VKD3D_FLAGS`` below lists only flags present in
  all four builds (``dxr11`` no longer exists; ``dxr12`` replaced it).
- ``PROTON_HIDE_NVIDIA_GPU`` is a Proton switch; Proton ignores it while
  ``PROTON_FORCE_NVAPI`` is set.
- With ``PROTON_USE_WINED3D`` Proton installs neither DXVK nor VKD3D-Proton,
  so their settings are skipped.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .models import LaunchProfile

FEATURE_LEVELS = ("12_0", "12_1", "12_2")
MAX_FRAME_RATE = 1000
CONFIG_FILE_VARIABLE = "DXVK_CONFIG_FILE"
TUNING_FIELDS = (
    "dxvk_frame_rate",
    "hide_nvidia_gpu",
    "vkd3d_config",
    "vkd3d_feature_level",
    "dxvk_conf",
)


@dataclass(frozen=True, slots=True)
class Vkd3dFlag:
    flag: str
    label: str
    tooltip: str


VKD3D_FLAGS: tuple[Vkd3dFlag, ...] = (
    Vkd3dFlag(
        "dxr",
        "Enable ray tracing (DXR)",
        "Expose DirectX Raytracing where VKD3D-Proton leaves it off by default",
    ),
    Vkd3dFlag(
        "dxr12",
        "Enable DXR 1.2 (experimental)",
        "Expose the experimental DXR 1.2 feature set",
    ),
    Vkd3dFlag(
        "nodxr",
        "Disable ray tracing",
        "Hide DXR so the game uses its non-ray-traced renderer",
    ),
    Vkd3dFlag(
        "force_static_cbv",
        "Force static constant buffer views",
        "Works around slow constant buffer handling in some games on NVIDIA",
    ),
    Vkd3dFlag(
        "no_upload_hvv",
        "Don't use ReBAR memory for upload heaps",
        "Keeps upload heaps out of host-visible VRAM; can help when VRAM runs out",
    ),
    Vkd3dFlag(
        "small_vram_rebar",
        "Small-VRAM ReBAR mode",
        "Uses host-visible VRAM more sparingly on GPUs with little VRAM",
    ),
    Vkd3dFlag(
        "no_gpu_upload_heap",
        "Hide GPU upload heaps",
        "Hides the D3D12 GPU upload heap feature from the game",
    ),
    Vkd3dFlag(
        "single_queue",
        "Use a single queue",
        "Submits all work to one Vulkan queue; a workaround for driver issues",
    ),
    Vkd3dFlag(
        "no_staggered_submit",
        "Disable staggered submission",
        "A workaround for stutter or hangs in some games",
    ),
    Vkd3dFlag(
        "force_host_cached",
        "Force host-cached memory",
        "Puts CPU-visible resources in cached memory; mainly for debugging",
    ),
    Vkd3dFlag(
        "skip_application_workarounds",
        "Skip built-in game workarounds",
        "Turns off VKD3D-Proton's own per-game fixes",
    ),
)
VKD3D_FLAG_NAMES = frozenset(flag.flag for flag in VKD3D_FLAGS)


@dataclass(frozen=True, slots=True)
class ConfKey:
    """A dxvk.conf option with a typed editor.

    ``kind`` is "int" (0 means unset, up to ``maximum``), "choice" (values in
    ``choices``; "" means unset) or "hex4" (four hex digits).
    """

    key: str
    label: str
    kind: str
    tooltip: str
    choices: tuple[tuple[str, str], ...] = ()
    maximum: int = 0


_INTERVALS = (
    ("", "Application default"),
    ("0", "Off (0)"),
    ("1", "Every refresh (1)"),
    ("2", "Every 2nd refresh (2)"),
    ("3", "Every 3rd refresh (3)"),
    ("4", "Every 4th refresh (4)"),
)
_ANISOTROPY = (
    ("", "Application default"),
    ("0", "Off (0)"),
    ("2", "2×"),
    ("4", "4×"),
    ("8", "8×"),
    ("16", "16×"),
)
_BOOLEAN = (("", "Default"), ("True", "True"), ("False", "False"))

DXVK_CONF_KEYS: tuple[ConfKey, ...] = (
    ConfKey(
        "dxgi.maxFrameLatency",
        "Max frame latency (D3D10/11)",
        "int",
        "Frames the CPU may queue ahead of the GPU; 1 lowers input latency",
        maximum=16,
    ),
    ConfKey(
        "d3d9.maxFrameLatency",
        "Max frame latency (D3D9)",
        "int",
        "Frames the CPU may queue ahead of the GPU; 1 lowers input latency",
        maximum=16,
    ),
    ConfKey(
        "dxgi.syncInterval",
        "Vsync (D3D10/11)",
        "choice",
        "Overrides the game's sync interval; 0 turns vsync off",
        _INTERVALS,
    ),
    ConfKey(
        "d3d9.presentInterval",
        "Vsync (D3D9)",
        "choice",
        "Overrides the game's present interval; 0 turns vsync off",
        _INTERVALS,
    ),
    ConfKey(
        "dxgi.maxFrameRate",
        "Frame rate limit (D3D10/11)",
        "int",
        "DXVK's frame limiter for DXGI swap chains",
        maximum=MAX_FRAME_RATE,
    ),
    ConfKey(
        "d3d9.maxFrameRate",
        "Frame rate limit (D3D9)",
        "int",
        "DXVK's frame limiter for D3D9 games",
        maximum=MAX_FRAME_RATE,
    ),
    ConfKey(
        "dxgi.customVendorId",
        "Report GPU vendor ID",
        "hex4",
        "Four hex digits, such as 10de (NVIDIA), 1002 (AMD) or 8086 (Intel)",
    ),
    ConfKey(
        "d3d11.samplerAnisotropy",
        "Anisotropic filtering (D3D11)",
        "choice",
        "Forces anisotropic filtering for D3D10/11 games",
        _ANISOTROPY,
    ),
    ConfKey(
        "d3d9.samplerAnisotropy",
        "Anisotropic filtering (D3D9)",
        "choice",
        "Forces anisotropic filtering for D3D9 games",
        _ANISOTROPY,
    ),
    ConfKey(
        "dxgi.hideNvidiaGpu",
        "Hide NVIDIA GPU (DXVK)",
        "choice",
        "Report an NVIDIA GPU as AMD to the game; DXVK's default depends on NVAPI",
        _BOOLEAN,
    ),
)
_KEYS = {item.key: item for item in DXVK_CONF_KEYS}
_ASSIGNMENT = re.compile(r"^\s*([A-Za-z0-9_.]+)\s*=\s*(.*?)\s*$")
_SECTION = re.compile(r"^\s*\[.*\]\s*$")
_HEX4 = re.compile(r"^[0-9A-Fa-f]{4}$")
_FRAME_RATE_KEYS = ("dxgi.maxFrameRate", "d3d9.maxFrameRate")


def conf_value_valid(key: ConfKey, value: str) -> bool:
    if key.kind == "int":
        return value.isdigit() and 0 < int(value) <= key.maximum
    if key.kind == "hex4":
        return bool(_HEX4.match(value))
    return value in {choice for choice, _label in key.choices if choice}


def parse_dxvk_conf(text: str) -> tuple[dict[str, str], str]:
    """Split dxvk.conf text into typed values and the remaining free text.

    Typed keys are taken only before the first ``[section]`` line, because a
    section limits the options under it to one executable. A typed key with a
    value its editor cannot show stays in the free text.
    """
    values: dict[str, str] = {}
    extra: list[str] = []
    in_section = False
    for line in text.splitlines():
        if _SECTION.match(line):
            in_section = True
        match = _ASSIGNMENT.match(line) if not in_section else None
        if match and match.group(1) in _KEYS:
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            if conf_value_valid(_KEYS[match.group(1)], value):
                values[match.group(1)] = value
                continue
        extra.append(line.rstrip())
    return values, "\n".join(extra).strip("\n")


def render_dxvk_conf(values: dict[str, str], extra: str = "") -> str:
    """dxvk.conf text: typed keys in a fixed order, then the free text."""
    lines = [
        f"{item.key} = {values[item.key]}"
        for item in DXVK_CONF_KEYS
        if values.get(item.key, "")
    ]
    extra = extra.strip("\n")
    if extra.strip():
        if lines:
            lines.append("")
        lines.append(extra)
    return "\n".join(lines) + "\n" if lines else ""


def dxvk_conf_problems(text: str) -> list[str]:
    """Lines DXVK would ignore."""
    problems = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or _SECTION.match(line):
            continue
        if not _ASSIGNMENT.match(line):
            problems.append(f"dxvk.conf line {number} is not “key = value”")
    return problems


def vkd3d_flags(value: str) -> list[str]:
    """Flags from a comma-separated ``VKD3D_CONFIG`` value, without repeats."""
    result: list[str] = []
    for item in value.split(","):
        flag = item.strip().lower()
        if flag and flag not in result:
            result.append(flag)
    return result


def dxvk_config_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "proton-launcher" / "dxvk"


def dxvk_config_path(
    game_key: str, profile_id: str, directory: Path | None = None
) -> Path:
    """The managed dxvk.conf of one profile."""
    digest = hashlib.sha256(f"{game_key}\0{profile_id}".encode()).hexdigest()
    return (directory or dxvk_config_dir()) / f"{digest[:20]}.conf"


def write_dxvk_config(path: Path, text: str) -> None:
    """Write the file atomically; a running game keeps reading the old one."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".dxvk-", suffix=".conf", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def tuning_applies(profile: LaunchProfile) -> bool:
    """Whether DXVK and VKD3D-Proton settings take effect for the profile."""
    return not profile.use_native_runtime and not profile.use_wined3d


def has_tuning(profile: LaunchProfile) -> bool:
    """Whether any DXVK or VKD3D-Proton field differs from its default."""
    return bool(
        profile.dxvk_frame_rate
        or profile.vkd3d_config.strip()
        or profile.vkd3d_feature_level
        or profile.dxvk_conf.strip()
    )


def _sets_variable(environment_text: str, name: str) -> bool:
    return any(
        line.split("=", 1)[0].strip() == name
        for line in environment_text.splitlines()
        if "=" in line
    )


def apply_dxvk_tuning(
    profile: LaunchProfile,
    environment: dict[str, str],
    custom_environment: dict[str, str],
    config_dir: Path | None = None,
) -> set[str]:
    """Apply the profile's DXVK/VKD3D-Proton settings to a Proton launch.

    ``custom_environment`` is the parsed profile environment text: a
    ``DXVK_CONFIG_FILE`` set there is kept and the managed dxvk.conf is not
    written. Returns the variables this set, which apply to the game only.

    Raises OSError when the managed dxvk.conf cannot be written.
    """
    applied: set[str] = set()
    if profile.use_native_runtime:
        return applied
    if profile.hide_nvidia_gpu:
        environment["PROTON_HIDE_NVIDIA_GPU"] = "1"
        applied.add("PROTON_HIDE_NVIDIA_GPU")
    if profile.use_wined3d:
        return applied
    rate = profile.dxvk_frame_rate
    if rate > 0:
        environment["DXVK_FRAME_RATE"] = str(rate)
        environment["VKD3D_FRAME_RATE"] = str(rate)
        applied |= {"DXVK_FRAME_RATE", "VKD3D_FRAME_RATE"}
        limit = ";".join(f"{key}={rate}" for key in _FRAME_RATE_KEYS)
        existing = environment.get("DXVK_CONFIG", "").strip().strip(";")
        environment["DXVK_CONFIG"] = f"{existing};{limit}" if existing else limit
        if not existing:
            applied.add("DXVK_CONFIG")
    flags = vkd3d_flags(profile.vkd3d_config)
    if flags:
        existing_flags = vkd3d_flags(environment.get("VKD3D_CONFIG", ""))
        merged = existing_flags + [flag for flag in flags if flag not in existing_flags]
        environment["VKD3D_CONFIG"] = ",".join(merged)
        applied.add("VKD3D_CONFIG")
    if profile.vkd3d_feature_level:
        environment["VKD3D_FEATURE_LEVEL"] = profile.vkd3d_feature_level
        applied.add("VKD3D_FEATURE_LEVEL")
    text = profile.dxvk_conf
    if text.strip() and CONFIG_FILE_VARIABLE not in custom_environment:
        path = dxvk_config_path(profile.game_key, profile.id, config_dir)
        write_dxvk_config(path, text if text.endswith("\n") else text + "\n")
        environment[CONFIG_FILE_VARIABLE] = str(path)
        applied.add(CONFIG_FILE_VARIABLE)
    return applied


def tuning_warnings(profile: LaunchProfile) -> list[str]:
    """Conflicts worth showing next to the DXVK/VKD3D-Proton settings."""
    warnings: list[str] = []
    if profile.use_native_runtime:
        return warnings
    if profile.use_wined3d and has_tuning(profile):
        warnings.append(
            "WineD3D is on, so the DXVK and VKD3D-Proton settings are not used"
        )
    if profile.hide_nvidia_gpu and profile.force_nvapi:
        warnings.append("Proton ignores Hide NVIDIA GPU while Force NVAPI is on")
    if profile.use_wined3d:
        return warnings
    conf_values, _extra = parse_dxvk_conf(profile.dxvk_conf)
    if profile.dxvk_frame_rate:
        if profile.enable_gamescope and profile.gamescope_fps_limit:
            warnings.append(
                f"Both the Gamescope FPS limit ({profile.gamescope_fps_limit}) and "
                f"the DXVK FPS cap ({profile.dxvk_frame_rate}) are set; the lower "
                "one wins"
            )
        if any(key in conf_values for key in _FRAME_RATE_KEYS):
            warnings.append("The FPS cap replaces maxFrameRate from dxvk.conf")
    if profile.dxvk_conf.strip() and _sets_variable(
        profile.environment_text, CONFIG_FILE_VARIABLE
    ):
        warnings.append(
            "The profile environment sets DXVK_CONFIG_FILE, so the managed "
            "dxvk.conf is not used"
        )
    warnings.extend(dxvk_conf_problems(profile.dxvk_conf))
    unknown = [
        flag
        for flag in vkd3d_flags(profile.vkd3d_config)
        if flag not in VKD3D_FLAG_NAMES
    ]
    if unknown:
        warnings.append(
            "VKD3D_CONFIG flags the launcher does not know: " + ", ".join(unknown)
        )
    return warnings
