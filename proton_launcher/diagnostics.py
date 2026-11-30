# SPDX-License-Identifier: GPL-3.0-only
"""Checks that explain why a game does not start or renders on the wrong GPU.

Every check is a plain function over data (parsed command output, paths, the
profile) so it can be tested with canned input. ``run_diagnostics`` gathers
that data from the host and must run off the GUI thread: it starts
``vulkaninfo``, ``journalctl`` and possibly a Steam Linux Runtime container.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

# Re-exported: callers import the result types from this module.
from .diagnostics_model import CheckResult, FixAction, FixKind, Status  # noqa: F401
from .diagnostics_system import (
    ProtonBuildInfo,
    SystemFacts,
    check_32bit_drivers,
    check_filesystems,
    check_map_count,
    check_nvidia_versions,
    check_open_file_limit,
    check_sync,
    executable_bits,
    gather_system_facts,
    inspect_proton_build,
    plan_sync,
    wow64_active,
)
from .gpus import GpuDevice, detect_gpus, find_gpu, gpu_environment
from .models import GameEntry, LaunchProfile, ProtonInstallation
from .proton import read_prefix_metadata
from .runner import (
    _linux_runtime_command,
    clean_process_output,
    parse_environment_text,
    process_environment,
)
from .upscalers import LsfgInstall, detect_lsfg, lsfg_config_path
from .util import expanded_path

VULKANINFO_TIMEOUT = 20.0
# The first container start can copy the runtime; later ones take ~5 s.
CONTAINER_TIMEOUT = 90.0
KERNEL_LOG_TIMEOUT = 20.0
LSFG_HEALTHCHECK_TIMEOUT = 15.0
LOG_TAIL_BYTES = 512_000
MAX_DETAIL_LINES = 8

# Variables that narrow which GPUs Vulkan reports; removed for the unfiltered
# host listing so it shows every device the drivers expose.
GPU_SELECTION_VARIABLES = (
    "DRI_PRIME",
    "MESA_VK_DEVICE_SELECT",
    "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE",
    "VK_LOADER_DRIVERS_SELECT",
    "VK_ICD_FILENAMES",
    "VK_DRIVER_FILES",
    "__VK_LAYER_NV_optimus",
    "__NV_PRIME_RENDER_OFFLOAD",
    "__GLX_VENDOR_LIBRARY_NAME",
)
# Drivers whose GPUs always have a Vulkan driver on a working system.
VULKAN_REQUIRED_DRIVERS = {"nvidia", "amdgpu"}
LSFG_HARMLESS_NOTE = (
    "The Vulkan loader message \"Failed to find 'vkGetInstanceProcAddr' in "
    'liblsfg-vk-layer.so" is harmless: lsfg-vk declines to load into programs '
    "it has no profile for."
)


@dataclass(frozen=True, slots=True)
class CommandOutput:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    # Set when the command could not run or timed out.
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.returncode == 0


CommandRunner = Callable[[list[str], float, dict[str, str] | None], CommandOutput]


def run_command(
    arguments: list[str], timeout: float, environment: dict[str, str] | None = None
) -> CommandOutput:
    """Run a command with a timeout, killing its whole process group on expiry."""
    try:
        process = subprocess.Popen(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=environment,
            start_new_session=True,
        )
    except OSError as error:
        return CommandOutput(-1, error=f"{arguments[0]}: {error.strerror or error}")
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        stdout = stderr = ""
        # A descendant outside the group can keep the pipes open; give up
        # on its output rather than wait for it.
        with suppress(subprocess.TimeoutExpired):
            stdout, stderr = process.communicate(timeout=5)
        return CommandOutput(
            -1, stdout or "", stderr or "", f"timed out after {timeout:g} s"
        )
    return CommandOutput(process.returncode, stdout, stderr)


@dataclass(slots=True)
class DiagnosticContext:
    game: GameEntry
    # The profile as shown in the editor, with the launcher default Proton
    # already substituted when that succeeded.
    profile: LaunchProfile
    prefix: Path
    protons: list[ProtonInstallation] = field(default_factory=list)
    # Why the Proton build could not be resolved, such as no default Proton.
    proton_error: str = ""
    # SessionManager.records_dir; None skips the last-launch check.
    records_dir: Path | None = None
    # (game key, session ID) -> (profile ID, profile name) the session was
    # launched with, from the launch history; None when unknown. Called on
    # the checks' worker thread.
    launch_profile: Callable[[str, str], tuple[str, str] | None] | None = None


def launch_kind(profile: LaunchProfile) -> str:
    if profile.launch_through_steam:
        return "steam"
    if profile.use_native_runtime:
        return "native"
    return "proton"


# GPUs and Vulkan.


@dataclass(frozen=True, slots=True)
class VulkanDevice:
    vendor_id: str
    device_id: str
    name: str
    device_type: str = ""
    driver: str = ""

    @property
    def is_cpu(self) -> bool:
        return "CPU" in self.device_type

    def matches(self, gpu: GpuDevice) -> bool:
        return (self.vendor_id, self.device_id) == (gpu.vendor_id, gpu.device_id)


@dataclass(frozen=True, slots=True)
class VulkanQuery:
    devices: tuple[VulkanDevice, ...] = ()
    # Why the device list could not be read; empty on success.
    error: str = ""


def _hex_id(value: str) -> str:
    value = value.strip().lower()
    try:
        return f"{int(value, 16 if value.startswith('0x') else 10):04x}"
    except ValueError:
        return value


def parse_vulkaninfo_summary(text: str) -> list[VulkanDevice]:
    """Read the device blocks of ``vulkaninfo --summary``."""
    devices: list[VulkanDevice] = []
    current: dict[str, str] | None = None
    in_devices = False

    def flush() -> None:
        if current and "vendorID" in current and "deviceID" in current:
            devices.append(
                VulkanDevice(
                    _hex_id(current["vendorID"]),
                    _hex_id(current["deviceID"]),
                    current.get("deviceName", "Unknown device"),
                    current.get("deviceType", ""),
                    current.get("driverName", ""),
                )
            )

    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "Devices:":
            in_devices = True
            continue
        if not in_devices:
            continue
        if re.fullmatch(r"GPU\d+:", stripped):
            flush()
            current = {}
            continue
        match = re.match(r"(\w+)\s*=\s*(.*)$", stripped)
        if match and current is not None:
            current[match.group(1)] = match.group(2).strip()
    flush()
    return devices


def query_vulkan(
    runner: CommandRunner, environment: dict[str, str], prefix: Iterable[str] = ()
) -> VulkanQuery:
    """Run ``vulkaninfo --summary``, optionally behind a wrapper command."""
    output = runner([*prefix, "vulkaninfo", "--summary"], _timeout(prefix), environment)
    devices = parse_vulkaninfo_summary(output.stdout)
    if devices:
        return VulkanQuery(tuple(devices))
    if output.error:
        return VulkanQuery(error=output.error)
    reason = _last_lines(output.stderr, 3) or f"exit code {output.returncode}"
    return VulkanQuery(error=f"vulkaninfo listed no devices ({reason})")


def _timeout(prefix: Iterable[str]) -> float:
    return CONTAINER_TIMEOUT if tuple(prefix) else VULKANINFO_TIMEOUT


def _last_lines(text: str, count: int) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "; ".join(lines[-count:])


def _device_names(devices: Iterable[VulkanDevice]) -> str:
    return ", ".join(device.name for device in devices) or "none"


def unfiltered_vulkan_environment(base: dict[str, str]) -> dict[str, str]:
    environment = {
        name: value
        for name, value in base.items()
        if name not in GPU_SELECTION_VARIABLES
    }
    # vulkaninfo should not match an lsfg-vk profile by accident.
    environment["DISABLE_LSFGVK"] = "1"
    return environment


def check_vulkan_devices(
    query: VulkanQuery | None, gpus: list[GpuDevice], where: str = "host"
) -> CheckResult:
    """Compare the GPUs on the PCI bus with the ones Vulkan reports."""
    title = f"Vulkan devices ({where})"
    if query is None:
        return CheckResult(
            "GPU",
            title,
            Status.WARNING,
            "vulkaninfo is not installed, so the Vulkan device list could not "
            "be read.",
            "Install the vulkan-tools package.",
        )
    if query.error:
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM,
            f"Vulkan did not list any device: {query.error}.",
            "Install the Vulkan driver for your GPU (and its 32-bit variant for "
            "older games), then check the NVIDIA driver result below.",
        )
    visible = [device for device in query.devices if not device.is_cpu]
    details = tuple(
        f"{device.name} [{device.vendor_id}:{device.device_id}"
        f"{', ' + device.driver if device.driver else ''}]"
        for device in query.devices
    )
    missing = [
        gpu for gpu in gpus if not any(device.matches(gpu) for device in visible)
    ]
    if not visible:
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM,
            "Vulkan only offers a software renderer "
            f"({_device_names(query.devices)}); games will be extremely slow.",
            "Install the Vulkan driver for your GPU (Mesa's vulkan-radeon or "
            "vulkan-intel, or the NVIDIA driver's Vulkan ICD).",
            details,
        )
    serious = [gpu for gpu in missing if gpu.driver in VULKAN_REQUIRED_DRIVERS]
    if missing:
        names = ", ".join(gpu.name for gpu in missing)
        nvidia = any(gpu.driver == "nvidia" for gpu in missing)
        fix = (
            "Check the NVIDIA driver result: after a GPU fault the NVIDIA GPU "
            "stays unusable until a reboot. Otherwise make sure the matching "
            "Vulkan driver package is installed."
            if nvidia
            else "Install the Vulkan driver for that GPU, or ignore this if "
            "it is too old for Vulkan."
        )
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM if serious else Status.WARNING,
            f"{names} is on the PCI bus but Vulkan does not list it. Vulkan "
            f"sees: {_device_names(visible)}.",
            fix,
            details,
        )
    return CheckResult(
        "GPU",
        title,
        Status.OK,
        f"Vulkan sees {_device_names(visible)}.",
        details=details,
    )


def check_gpu_choice(
    profile: LaunchProfile,
    gpus: list[GpuDevice],
    host: VulkanQuery | None,
    filtered: VulkanQuery | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> CheckResult:
    """Check that the profile's GPU choice exists and steers Vulkan to it."""
    title = "Profile GPU"
    slot = profile.gpu_device.strip()
    if not slot and not profile.prefer_discrete_gpu:
        return CheckResult(
            "GPU",
            title,
            Status.OK,
            "The profile uses the system default GPU. DXVK and VKD3D prefer a "
            "discrete GPU when Vulkan lists one.",
        )
    if not slot:
        if not which("switcherooctl"):
            return CheckResult(
                "GPU",
                title,
                Status.PROBLEM,
                "Discrete GPU preference is enabled but switcherooctl is not "
                "installed.",
                "Install switcheroo-control and enable switcheroo-control.service, "
                "or choose a GPU under Configure instead.",
                actions=(NO_DISCRETE_PREFERENCE,),
            )
        discrete = [
            device
            for device in (host.devices if host else ())
            if "DISCRETE" in device.device_type
        ]
        if host and not host.error and not discrete:
            return CheckResult(
                "GPU",
                title,
                Status.WARNING,
                "Discrete GPU preference is enabled, but Vulkan lists no "
                "discrete GPU.",
                "Check the NVIDIA driver result; a GPU fault hides the GPU "
                "until a reboot.",
                actions=(NO_DISCRETE_PREFERENCE,),
            )
        return CheckResult(
            "GPU",
            title,
            Status.OK,
            "switcheroo-control picks the system's first discrete GPU"
            + (f" ({discrete[0].name})." if discrete else "."),
        )
    gpu = find_gpu(slot, gpus)
    if gpu is None:
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM,
            f"The selected GPU ({slot}) was not found, so launches stop with an "
            "error.",
            "Choose another GPU under Configure.",
            actions=(SYSTEM_DEFAULT_GPU,),
        )
    try:
        gpu_environment(gpu, gpus)
    except ValueError as error:
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM,
            str(error) + ".",
            actions=(SYSTEM_DEFAULT_GPU,),
        )
    if host is None or host.error:
        return CheckResult(
            "GPU",
            title,
            Status.WARNING,
            f"The profile selects {gpu.name}; without a Vulkan device list it "
            "could not be verified.",
        )
    if not any(device.matches(gpu) for device in host.devices):
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM,
            f"The profile selects {gpu.name}, but Vulkan does not list it, so "
            "Vulkan games will fail or fall back to another GPU.",
            "Check the NVIDIA driver result; after a GPU fault only a reboot "
            "brings the GPU back.",
            actions=_visible_gpu_actions(host, gpus, gpu),
        )
    if filtered is None:
        return CheckResult("GPU", title, Status.OK, f"The profile selects {gpu.name}.")
    first = next((device for device in filtered.devices if not device.is_cpu), None)
    if filtered.error or first is None:
        return CheckResult(
            "GPU",
            title,
            Status.PROBLEM,
            f"With the profile's GPU settings Vulkan lists no device: "
            f"{filtered.error or 'no GPU'}.",
            "Choose System default under Configure and report the GPU " "combination.",
        )
    if not first.matches(gpu):
        return CheckResult(
            "GPU",
            title,
            Status.WARNING,
            f"The profile selects {gpu.name}, but with its settings Vulkan "
            f"lists {first.name} first, so the game may render there.",
            "Install Mesa's device-select layer (vulkan-mesa-layers or "
            "mesa-vulkan-drivers).",
            tuple(device.name for device in filtered.devices),
        )
    return CheckResult(
        "GPU",
        title,
        Status.OK,
        f"The profile selects {gpu.name}, and Vulkan lists it first with the "
        "profile's settings.",
    )


SYSTEM_DEFAULT_GPU = FixAction.profile("Use the system default GPU", gpu_device="")
NO_DISCRETE_PREFERENCE = FixAction.profile(
    "Turn off discrete GPU preference", prefer_discrete_gpu=False
)


def _visible_gpu_actions(
    host: VulkanQuery, gpus: list[GpuDevice], selected: GpuDevice
) -> tuple[FixAction, ...]:
    """Switch the profile to a GPU Vulkan lists, preferring a discrete one."""
    devices = sorted(
        (device for device in host.devices if not device.is_cpu),
        key=lambda device: "DISCRETE" not in device.device_type,
    )
    for device in devices:
        gpu = next((gpu for gpu in gpus if device.matches(gpu)), None)
        if gpu is not None and gpu.slot != selected.slot:
            return (FixAction.profile(f"Use {gpu.name}", gpu_device=gpu.slot),)
    return (SYSTEM_DEFAULT_GPU,)


def container_vulkan_command(runtime_dir: Path) -> list[str] | None:
    """Command prefix that runs a program inside a Steam Linux Runtime."""
    for name, arguments in (
        ("run", ["--"]),
        ("_v2-entry-point", ["--verb=waitforexitandrun", "--"]),
    ):
        script = runtime_dir / name
        if script.is_file() and os.access(script, os.X_OK):
            return [str(script), *arguments]
    return None


def runtime_ships_vulkaninfo(runtime_dir: Path) -> bool:
    try:
        return any(runtime_dir.glob("*_platform_*/files/bin/vulkaninfo"))
    except OSError:
        return False


# NVIDIA driver faults.


@dataclass(frozen=True, slots=True)
class XidInfo:
    meaning: str
    status: Status


# https://docs.nvidia.com/deploy/xid-errors/ (abridged). Codes not listed
# here are reported as warnings with the raw line.
XID_CODES: dict[int, XidInfo] = {
    13: XidInfo(
        "graphics engine exception, usually a game or shader bug", Status.WARNING
    ),
    31: XidInfo("GPU memory page fault, usually a game or driver bug", Status.WARNING),
    43: XidInfo("GPU stopped processing after an application fault", Status.WARNING),
    45: XidInfo("preemptive cleanup after an earlier fault", Status.WARNING),
    48: XidInfo("double-bit ECC memory error", Status.PROBLEM),
    61: XidInfo("internal micro-controller breakpoint", Status.PROBLEM),
    62: XidInfo("internal micro-controller halt", Status.PROBLEM),
    63: XidInfo("ECC page retirement or row remapping", Status.WARNING),
    64: XidInfo("ECC page retirement or row remapping failure", Status.PROBLEM),
    69: XidInfo("graphics engine class error", Status.WARNING),
    79: XidInfo("GPU has fallen off the bus", Status.PROBLEM),
    109: XidInfo("context switch timeout", Status.WARNING),
    119: XidInfo(
        "GSP RPC timeout: the GPU's firmware processor stopped responding",
        Status.PROBLEM,
    ),
    120: XidInfo("GSP firmware error", Status.PROBLEM),
    143: XidInfo("GPU initialization failure", Status.PROBLEM),
    154: XidInfo("GPU recovery action required (reset or reboot)", Status.PROBLEM),
}
XID_LINE = re.compile(r"NVRM: Xid \((?P<device>[^)]*)\): (?P<code>\d+)")
# Driver failures without an Xid code that leave the GPU unusable.
NVIDIA_FAILURE_LINES = (
    (re.compile(r"NVRM:.*fallen off the bus", re.I), "GPU has fallen off the bus"),
    (
        re.compile(r"NVRM:.*(?:RmInitAdapter|rm_init_adapter) failed", re.I),
        "the driver could not initialize the GPU",
    ),
    (
        re.compile(
            r"NVRM:.*\b(?:GSP|kgsp\w*)\b.*(?:timeout|timed out|failed|error)", re.I
        ),
        "GSP firmware failure",
    ),
)


@dataclass(frozen=True, slots=True)
class KernelFault:
    code: int | None
    meaning: str
    status: Status
    line: str


def parse_nvidia_faults(text: str) -> list[KernelFault]:
    faults: list[KernelFault] = []
    for line in text.splitlines():
        match = XID_LINE.search(line)
        if match:
            code = int(match.group("code"))
            info = XID_CODES.get(code, XidInfo("unlisted Xid error", Status.WARNING))
            faults.append(KernelFault(code, info.meaning, info.status, line.strip()))
            continue
        for pattern, meaning in NVIDIA_FAILURE_LINES:
            if pattern.search(line):
                faults.append(KernelFault(None, meaning, Status.PROBLEM, line.strip()))
                break
    return faults


def kernel_log_lines(output: CommandOutput) -> str | None:
    """Kernel log text, or None when the command could not read it."""
    if output.error or output.returncode != 0:
        return None
    lines = [
        line
        for line in output.stdout.splitlines()
        if line.strip() and not line.startswith(("Hint:", "-- "))
    ]
    return "\n".join(lines) if lines else None


def check_nvidia_faults(kernel_log: str | None, read_error: str = "") -> CheckResult:
    title = "Driver faults since boot"
    if kernel_log is None:
        return CheckResult(
            "NVIDIA driver",
            title,
            Status.WARNING,
            "Could not read the kernel log"
            + (f" ({read_error})" if read_error else "")
            + ", so NVIDIA Xid errors could not be checked.",
            "Run `sudo journalctl -k -b | grep -E 'Xid|NVRM'` yourself, or add "
            "your user to the systemd-journal group.",
        )
    faults = parse_nvidia_faults(kernel_log)
    if not faults:
        return CheckResult(
            "NVIDIA driver",
            title,
            Status.OK,
            "No NVIDIA Xid errors or GPU failures since boot.",
        )
    status = (
        Status.PROBLEM
        if any(f.status == Status.PROBLEM for f in faults)
        else (Status.WARNING)
    )
    summary: dict[str, int] = {}
    for fault in faults:
        label = (
            f"Xid {fault.code} ({fault.meaning})"
            if fault.code is not None
            else fault.meaning
        )
        summary[label] = summary.get(label, 0) + 1
    described = "; ".join(
        f"{label} ×{count}" if count > 1 else label for label, count in summary.items()
    )
    fix = (
        "Reboot to reset the GPU; until then Vulkan may only see the integrated "
        "GPU. If it happens again, try another NVIDIA driver version and attach "
        "nvidia-bug-report.sh output to a report to NVIDIA."
        if status == Status.PROBLEM
        else "These usually come from a crashing game. If they repeat in "
        "several games, try another driver or Proton version."
    )
    details = tuple(fault.line for fault in faults[-MAX_DETAIL_LINES:])
    return CheckResult(
        "NVIDIA driver",
        title,
        status,
        f"The kernel log reports: {described}.",
        fix,
        details,
    )


def read_kernel_log(runner: CommandRunner) -> tuple[str | None, str]:
    """Return the kernel log since boot, or None and why it was unreadable."""
    errors: list[str] = []
    for command in (
        ["journalctl", "-k", "-b", "--no-pager", "-q", "-o", "short-monotonic"],
        ["dmesg"],
    ):
        output = runner(command, KERNEL_LOG_TIMEOUT, None)
        text = kernel_log_lines(output)
        if text is not None:
            return text, ""
        reason = output.error or _last_lines(output.stderr, 1) or "no entries"
        errors.append(f"{command[0]}: {reason}")
    return None, "; ".join(errors)


# Steam Linux Runtime.


def check_linux_runtime(game: GameEntry, profile: LaunchProfile) -> CheckResult | None:
    if launch_kind(profile) != "native" or not game.linux_runtime:
        return None
    try:
        _linux_runtime_command(game, "true", [], {})
    except ValueError as error:
        return CheckResult(
            "Steam Linux Runtime",
            game.linux_runtime,
            Status.PROBLEM,
            str(error) + ".",
            "Launch the game once from Steam, then refresh the library.",
        )
    return CheckResult(
        "Steam Linux Runtime",
        game.linux_runtime,
        Status.OK,
        f"{game.linux_runtime} is installed at {game.linux_runtime_dir}.",
    )


# Proton and the prefix.


def check_proton_build(
    profile: LaunchProfile, proton_error: str = "", have_protons: bool = True
) -> CheckResult:
    title = "Proton build"
    builds = (FixAction.proton_builds(),)
    if proton_error:
        return CheckResult(
            "Proton",
            title,
            Status.PROBLEM,
            proton_error + ".",
            "Install a Proton build (Tools > Proton builds) or choose one in the "
            "profile.",
            actions=(
                (FixAction.settings("Choose the default Proton"),)
                if have_protons
                else builds
            ),
        )
    if not profile.proton_path.strip():
        return CheckResult(
            "Proton",
            title,
            Status.PROBLEM,
            "The profile has no Proton build.",
            "Choose a Proton build in the profile.",
            actions=builds,
        )
    launcher = expanded_path(profile.proton_path)
    if not launcher.is_file():
        return CheckResult(
            "Proton",
            title,
            Status.PROBLEM,
            f"Proton launcher does not exist: {launcher}.",
            "Choose another Proton build, or reinstall this one.",
            actions=builds,
        )
    if not os.access(launcher, os.X_OK):
        command = f"chmod +x {shlex.quote(str(launcher))}"
        return CheckResult(
            "Proton",
            title,
            Status.PROBLEM,
            f"{launcher} is not executable.",
            f"Run: {command}",
            actions=(FixAction.copy("Copy chmod command", command),),
        )
    root = launcher.parent
    if not any((root / name).exists() for name in ("files", "dist", "proton_dist.tar")):
        return CheckResult(
            "Proton",
            title,
            Status.WARNING,
            f"{root} has no files, dist or proton_dist.tar; the build looks "
            "incomplete.",
            "Reinstall this Proton build.",
            actions=builds,
        )
    return CheckResult("Proton", title, Status.OK, f"Using {root.name} ({launcher}).")


def check_prefix(
    prefix: Path, protons: list[ProtonInstallation], profile: LaunchProfile
) -> CheckResult:
    # ``prefix`` is the profile's own prefix when it has one.
    title = "Prefix" if not profile.profile_prefix.strip() else "Profile prefix"
    if prefix.exists() and not prefix.is_dir():
        return CheckResult(
            "Proton",
            title,
            Status.PROBLEM,
            f"The prefix path is not a directory: {prefix}.",
            "Choose another prefix from the toolbar.",
        )
    metadata = read_prefix_metadata(prefix, protons)
    if metadata.state == "uninitialized":
        return CheckResult(
            "Proton",
            title,
            Status.OK,
            f"{prefix} has not been created yet; Proton creates it on the first "
            "launch.",
        )
    if not (prefix / "pfx").is_dir():
        return CheckResult(
            "Proton",
            title,
            Status.PROBLEM,
            f"{prefix} has Proton metadata but no pfx directory.",
            "Back up any saves, then delete the prefix so Proton recreates it.",
        )
    version = f" (version {metadata.version})" if metadata.version else ""
    if metadata.state == "unknown":
        return CheckResult(
            "Proton",
            title,
            Status.WARNING,
            f"The prefix was last used by a Proton build that is not installed"
            f"{version}.",
            "If the game fails to start, select a build close to that version "
            "or recreate the prefix after backing up saves.",
        )
    selected_root = (
        expanded_path(profile.proton_path).parent.resolve(strict=False)
        if profile.proton_path.strip()
        else None
    )
    if (
        selected_root is not None
        and metadata.proton_root is not None
        and metadata.proton_root.resolve(strict=False) != selected_root
    ):
        return CheckResult(
            "Proton",
            title,
            Status.WARNING,
            f"The prefix was last used by {metadata.display_name}{version}, but "
            f"the profile selects {selected_root.name}. Proton upgrades a prefix "
            "automatically; going back to an older build can break it.",
            "Keep using one build per prefix, or back up saves before switching.",
        )
    return CheckResult(
        "Proton",
        title,
        Status.OK,
        f"Created by {metadata.display_name}{version}.",
    )


# Optional host tools.


def check_optional_tools(
    profile: LaunchProfile, which: Callable[[str], str | None] = shutil.which
) -> list[CheckResult]:
    if launch_kind(profile) == "steam":
        return []
    wanted: list[tuple[str, str, str, str]] = []
    if profile.enable_gamescope:
        wanted.append(("Gamescope", "gamescope", "gamescope", "enable_gamescope"))
    if profile.enable_gamemode:
        wanted.append(("GameMode", "gamemoderun", "gamemode", "enable_gamemode"))
    if profile.enable_mangohud:
        if profile.enable_gamescope:
            wanted.append(
                ("MangoHud with Gamescope", "mangoapp", "mangohud", "enable_mangohud")
            )
        else:
            wanted.append(("MangoHud", "mangohud", "mangohud", "enable_mangohud"))
    if not wanted:
        return [
            CheckResult(
                "Tools",
                "Optional tools",
                Status.OK,
                "The profile does not use GameMode, MangoHud or Gamescope.",
            )
        ]
    results: list[CheckResult] = []
    for feature, program, package, option in wanted:
        path = which(program)
        if path:
            results.append(
                CheckResult("Tools", feature, Status.OK, f"{program} is at {path}.")
            )
        else:
            results.append(
                CheckResult(
                    "Tools",
                    feature,
                    Status.PROBLEM,
                    f"{feature} is enabled but {program} is not installed, so the "
                    "launch stops with an error.",
                    f"Install the {package} package, or turn {feature} off in "
                    "the profile.",
                    actions=(
                        FixAction.profile(
                            f"Turn off {feature.split()[0]}", **{option: False}
                        ),
                    ),
                )
            )
    return results


# lsfg-vk.


@dataclass(frozen=True, slots=True)
class LsfgProfile:
    name: str
    active_in: tuple[str, ...] = ()


def read_lsfg_profiles(path: Path) -> tuple[list[LsfgProfile], str]:
    """Profiles from lsfg-vk 2.x's conf.toml, and a parse error if any."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], ""
    except OSError as error:
        return [], str(error)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [], f"invalid TOML: {error}"
    profiles: list[LsfgProfile] = []
    raw_profiles = data.get("profile", [])
    for item in raw_profiles if isinstance(raw_profiles, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        active = item.get("active_in", ())
        if isinstance(active, str):
            active = (active,)
        elif not isinstance(active, (list, tuple)):
            # lsfg-vk rejects such a file too; report it instead of crashing.
            return [], (
                f"profile “{item['name']}”: active_in must be a string or a list "
                f"of strings, not {type(active).__name__}"
            )
        profiles.append(
            LsfgProfile(
                item["name"],
                tuple(str(entry) for entry in active if isinstance(entry, str)),
            )
        )
    return profiles, ""


def lsfg_profile_for(
    profiles: list[LsfgProfile], executable: str, app_id: int = 0
) -> LsfgProfile | None:
    """The first profile whose ``active_in`` names this executable.

    lsfg-vk identifies a program by executable path, Wine executable, process
    name or Steam App ID; this compares the executable's name and path tail,
    ignoring case, and the App ID.
    """
    path = executable.replace("\\", "/").casefold()
    name = path.rsplit("/", 1)[-1]
    # A native launch script such as cs2.sh usually starts a binary of the
    # same name, which is what lsfg-vk sees.
    names = {name, name.removesuffix(".sh")} - {""}
    for profile in profiles:
        for entry in profile.active_in:
            wanted = entry.replace("\\", "/").casefold().strip()
            if not wanted:
                continue
            if (
                wanted in names
                or (name and path.endswith("/" + wanted.lstrip("/")))
                or (app_id and wanted == str(app_id))
            ):
                return profile
    return None


def lsfg_cli(install: LsfgInstall, which: Callable[[str], str | None]) -> str | None:
    found = which("lsfg-vk-cli")
    if found:
        return found
    # <prefix>/share/vulkan/implicit_layer.d/<manifest> -> <prefix>/bin
    with suppress(IndexError):
        candidate = install.manifest.parents[3] / "bin" / "lsfg-vk-cli"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def check_lsfg(
    profile: LaunchProfile,
    install: LsfgInstall | None,
    profiles: list[LsfgProfile],
    executable: str,
    app_id: int = 0,
    config_error: str = "",
    config_path: Path | None = None,
    healthcheck: CommandOutput | None = None,
) -> CheckResult | None:
    """Check lsfg-vk when the profile or its config would enable it."""
    category = "lsfg-vk"
    mode = profile.lsfg_mode
    if mode == "off":
        return CheckResult(
            category, "Frame generation", Status.OK, "Disabled for this profile."
        )
    if install is None:
        if mode == "auto":
            return None
        return CheckResult(
            category,
            "Frame generation",
            Status.PROBLEM,
            "lsfg-vk frame generation is enabled but not installed.",
            "Install lsfg-vk 2.x (https://lsfg-vk.dev), or choose Use lsfg-vk "
            "configuration.",
            actions=(FixAction.profile("Turn off frame generation", lsfg_mode="off"),),
        )
    if install.legacy:
        if mode == "auto":
            return CheckResult(
                category,
                "Frame generation",
                Status.OK,
                "lsfg-vk 1.x is installed; its own configuration applies.",
            )
        return CheckResult(
            category,
            "Frame generation",
            Status.PROBLEM,
            "lsfg-vk frame generation settings require lsfg-vk 2.0 or newer.",
            "Update lsfg-vk to 2.x.",
            actions=(
                FixAction.profile("Use lsfg-vk's own configuration", lsfg_mode="auto"),
            ),
        )
    details = (LSFG_HARMLESS_NOTE,)
    where = str(config_path) if config_path else "conf.toml"
    if config_error:
        return CheckResult(
            category,
            "Configuration",
            Status.PROBLEM,
            f"{where} could not be read: {config_error}.",
            "Fix the file, or check it with: lsfg-vk-cli validate",
            details,
        )
    if healthcheck is not None and not healthcheck.ok:
        return CheckResult(
            category,
            "Installation",
            Status.WARNING,
            "lsfg-vk-cli healthcheck reported a problem: "
            + (
                healthcheck.error
                or _last_lines(healthcheck.stdout + "\n" + healthcheck.stderr, 2)
            ),
            "Follow lsfg-vk's setup guide; it needs Lossless Scaling's DLL from "
            "Steam.",
            details,
        )
    name = executable.replace("\\", "/").rsplit("/", 1)[-1] or "the game"
    if mode == "custom":
        return CheckResult(
            category,
            "Frame generation",
            Status.OK,
            "Custom settings: the launcher passes the multiplier and flow scale "
            "through LSFGVK_ENV.",
            details=details,
        )
    if mode == "profile":
        names = [item.name for item in profiles]
        if profile.lsfg_profile not in names:
            return CheckResult(
                category,
                "Frame generation",
                Status.PROBLEM,
                f"The profile uses lsfg-vk profile “{profile.lsfg_profile}”, which "
                f"is not in {where}.",
                "Choose an existing profile under Configure > Upscaling, or add "
                "it with lsfg-vk-ui.",
                tuple(f"Available: {item}" for item in names) + details,
                (FixAction.runtime_options("Open Upscaling options", "upscaling"),),
            )
        return CheckResult(
            category,
            "Frame generation",
            Status.OK,
            f"Uses lsfg-vk profile “{profile.lsfg_profile}”.",
            details=details,
        )
    match = lsfg_profile_for(profiles, executable, app_id)
    if match is None:
        return CheckResult(
            category,
            "Frame generation",
            Status.OK,
            f"No lsfg-vk profile in {where} names {name}, so frame generation "
            "stays off for it.",
            "To enable it, add the executable name to a profile's active_in, or "
            "pick a profile under Configure > Upscaling.",
            details,
        )
    return CheckResult(
        category,
        "Frame generation",
        Status.OK,
        f"lsfg-vk profile “{match.name}” applies to {name}.",
        details=details,
    )


def profile_executable(profile: LaunchProfile, game: GameEntry) -> str:
    if profile.mode == "executable" and profile.executable.strip():
        return profile.executable.strip()
    if profile.mode == "command":
        with suppress(ValueError):
            command = shlex.split(profile.command)
            if command:
                return command[0]
    return game.default_executable or game.shortcut_exe


# Last launch log.


@dataclass(frozen=True, slots=True)
class LogPattern:
    """One known failure signature. ``cause`` and ``fix`` may use the regex's
    named groups as ``{name}`` placeholders."""

    key: str
    pattern: re.Pattern[str]
    status: Status
    cause: str
    fix: str
    # Reported only when no specific pattern matched the log.
    fallback: bool = False
    actions: tuple[FixAction, ...] = ()


def _pattern(regex: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(regex, flags | re.MULTILINE)


# Ordered from most to least specific; each pattern is reported once.
LOG_PATTERNS: tuple[LogPattern, ...] = (
    LogPattern(
        "outside-runtime",
        _pattern(
            r"was not launched within the Steam for Linux (?P<runtime>\w+) runtime"
        ),
        Status.PROBLEM,
        "The game refuses to run outside the Steam Linux Runtime "
        "({runtime}) container.",
        "Make sure SteamLinuxRuntime_{runtime} is installed (launch the game "
        "once from Steam), refresh the library, and launch with No Proton "
        "(native Linux) so Proton Launcher starts the game inside it.",
    ),
    LogPattern(
        "runtime-missing",
        _pattern(r"_v2-entry-point.*(?:No such file|not found)"),
        Status.PROBLEM,
        "The Steam Linux Runtime container the game needs is missing.",
        "Launch the game once from Steam, which installs the runtime, then "
        "refresh the library.",
    ),
    LogPattern(
        "pressure-vessel",
        _pattern(r"pressure-vessel[\w-]*\[\d+\]: [EC]: .*|pressure-vessel.*\bFATAL\b"),
        Status.PROBLEM,
        "The Steam Linux Runtime container (pressure-vessel) failed to start.",
        "Verify the runtime in Steam (Library > Tools > SteamLinuxRuntime > "
        "Properties > Installed Files > Verify), check free disk space, and "
        "retry with STEAM_LINUX_RUNTIME_VERBOSE=1 in the environment.",
    ),
    LogPattern(
        "wineserver-mismatch",
        _pattern(r"version mismatch \d+/\d+|wrong wineserver is still running"),
        Status.PROBLEM,
        "A wineserver from a different Proton build is still running in this "
        "prefix.",
        "Use Tools > Prefix tools > Stop all Wine processes in the prefix, then "
        "launch again.",
    ),
    LogPattern(
        "prefix-newer",
        _pattern(r"Prefix has an invalid version"),
        Status.PROBLEM,
        "The prefix was created by a newer Proton build than the one selected.",
        "Select the build that created the prefix, or back up saves and delete "
        "the prefix.",
    ),
    LogPattern(
        "prefix-owner",
        _pattern(r"wine: '?(?P<path>[^']*)'? is not owned by you"),
        Status.PROBLEM,
        "The prefix belongs to another user: {path}.",
        "Fix the ownership with chown, or use a new prefix.",
    ),
    LogPattern(
        "prefix-broken",
        _pattern(r"could not load kernel32\.dll"),
        Status.PROBLEM,
        "Wine could not load kernel32.dll; the prefix is damaged or from an "
        "incompatible build.",
        "Back up saves, then delete the prefix so Proton recreates it.",
    ),
    LogPattern(
        "esync-files",
        _pattern(r"eventfd: Too many open files|esync.*Too many open files", re.I),
        Status.PROBLEM,
        "Esync ran out of file descriptors: the open-file limit is too low.",
        "Raise the open-file limit (see the System results) or turn off Esync "
        "for this profile.",
        actions=(FixAction.profile("Turn off Esync", disable_esync=True),),
    ),
    LogPattern(
        "fsync-failed",
        _pattern(r"can't use __NR_futex_waitv|Failed to open fsync shared memory file"),
        Status.PROBLEM,
        "Fsync could not start in this session.",
        "Stop leftover Wine processes (Tools > Prefix tools), or turn off Fsync "
        "for this profile.",
        actions=(FixAction.profile("Turn off Fsync", disable_fsync=True),),
    ),
    LogPattern(
        "missing-dll",
        _pattern(r"err:module:import_dll (?:Library|Loading library) (?P<dll>\S+)"),
        Status.PROBLEM,
        "A DLL the game needs is missing: {dll}.",
        "Install the runtime that provides it with Tools > Prefix tools > Install "
        "components (vcrun2022 for msvcp/vcruntime DLLs, d3dx9 or "
        "d3dcompiler_47 for Direct3D helpers, dotnet48 for mscoree.dll).",
    ),
    LogPattern(
        "dll-init",
        _pattern(
            r"err:module:LdrInitializeThunk.*failed, status (?P<status>[0-9a-fx]+)",
            re.I,
        ),
        Status.PROBLEM,
        "Windows DLL loading failed (status {status}).",
        "Look for a missing DLL above it, then install it with Tools > Prefix "
        "tools > Install components.",
    ),
    LogPattern(
        "device-lost",
        _pattern(r"VK_ERROR_DEVICE_LOST|\bdevice lost\b", re.I),
        Status.PROBLEM,
        "The GPU driver reset the Vulkan device (GPU crash or hang).",
        "Check the NVIDIA driver result for Xid errors, remove overclocks, and "
        "try another Proton or driver version.",
    ),
    LogPattern(
        "no-vulkan",
        _pattern(
            r"VK_ERROR_INCOMPATIBLE_DRIVER|VK_ERROR_INITIALIZATION_FAILED|"
            r"No adapters found|Failed to create Vulkan instance",
            re.I,
        ),
        Status.PROBLEM,
        "Vulkan found no usable GPU for the game.",
        "Install the Vulkan driver and its 32-bit variant, and check the GPU "
        "results above.",
    ),
    LogPattern(
        "vulkan-extension",
        _pattern(r"Required Vulkan extension (?P<extension>\S+) not supported"),
        Status.PROBLEM,
        "The GPU driver lacks {extension}, which DXVK or VKD3D needs.",
        "Update the GPU driver, or set PROTON_USE_WINED3D=1 for old GPUs.",
    ),
    LogPattern(
        "missing-shared-library",
        _pattern(
            r"error while loading shared libraries: (?P<library>\S+): cannot open"
        ),
        Status.PROBLEM,
        "A Linux library is missing: {library}.",
        "Install the package that provides it, or run the game inside its "
        "Steam Linux Runtime.",
    ),
    LogPattern(
        "exe-missing",
        _pattern(r"wine: cannot find '?(?P<path>[^'\n]*)'?"),
        Status.PROBLEM,
        "Wine could not find the executable: {path}.",
        "Check the profile's executable path.",
    ),
    LogPattern(
        "gamescope",
        _pattern(r"\[gamescope\].*\[Error\].*|gamescope: .*(?:failed|error).*", re.I),
        Status.WARNING,
        "Gamescope reported an error.",
        "Try the launch without Gamescope, or check its GPU and resolution "
        "settings.",
    ),
    LogPattern(
        "session-worker",
        _pattern(r"Session worker failed: (?P<reason>.*)"),
        Status.PROBLEM,
        "Proton Launcher could not start the game: {reason}.",
        "Check the executable, working directory and wrapper settings.",
    ),
    LogPattern(
        "python-traceback",
        _pattern(r"Traceback \(most recent call last\)"),
        Status.WARNING,
        "A Python script (Proton or a helper) crashed.",
        "Read the traceback in the console; a different Proton build often "
        "avoids it.",
    ),
    LogPattern(
        "fatal",
        _pattern(r"^.*\bFATAL\b.*$"),
        Status.WARNING,
        "The game or a runtime component reported a fatal error.",
        "Read the line in the details; the game may need its Steam Linux "
        "Runtime or a specific launch option.",
        fallback=True,
    ),
)


@dataclass(frozen=True, slots=True)
class LogMatch:
    pattern: LogPattern
    line: str
    count: int
    values: dict[str, str]


def scan_log(
    text: str, patterns: Iterable[LogPattern] = LOG_PATTERNS
) -> list[LogMatch]:
    """Match known failure signatures; harmless loader noise is ignored."""
    # "$ command" lines echo the launch command, whose paths are not output.
    cleaned = "\n".join(
        line
        for line in clean_process_output(text).splitlines()
        if not line.startswith("$ ")
    )
    matches: list[LogMatch] = []
    claimed: set[int] = set()
    for pattern in patterns:
        if pattern.fallback and matches:
            continue
        found = [
            match
            for match in pattern.pattern.finditer(cleaned)
            if _line_start(cleaned, match.start()) not in claimed
        ]
        if not found:
            continue
        for match in found:
            claimed.add(_line_start(cleaned, match.start()))
        first = found[0]
        values = {key: value or "" for key, value in first.groupdict().items()}
        matches.append(
            LogMatch(pattern, _line_at(cleaned, first.start()), len(found), values)
        )
    return matches


def _line_start(text: str, index: int) -> int:
    return text.rfind("\n", 0, index) + 1


def _line_at(text: str, index: int) -> str:
    start = _line_start(text, index)
    end = text.find("\n", index)
    return text[start : end if end >= 0 else len(text)].strip()


@dataclass(frozen=True, slots=True)
class SessionLog:
    path: Path
    started_at: float
    kind: str
    # The session record's prefix and ID; empty when the record lacks them.
    prefix: str = ""
    session_id: str = ""


def latest_session_log(records_dir: Path, game_key: str) -> SessionLog | None:
    """The newest game session log, preferring primary over helper sessions."""
    best: tuple[int, float, SessionLog] | None = None
    try:
        paths = list(records_dir.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if not isinstance(value, dict) or value.get("game_key") != game_key:
            continue
        kind = str(value.get("kind", ""))
        log_path = str(value.get("log_path", ""))
        if kind == "tool" or not log_path:
            continue
        try:
            started = float(value.get("started_at") or 0.0)
        except TypeError, ValueError:
            started = 0.0
        rank = 1 if kind == "primary" else 0
        if not started:
            with suppress(OSError):
                started = Path(log_path).stat().st_mtime
        log = SessionLog(
            Path(log_path),
            started,
            kind,
            str(value.get("prefix") or ""),
            str(value.get("id") or ""),
        )
        candidate = (rank, started, log)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best else None


def read_log_tail(path: Path, max_bytes: int = LOG_TAIL_BYTES) -> str | None:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read().decode(errors="replace")
    except OSError:
        return None


# Fix kinds that change the diagnosed profile or its prefix.
TARGETED_FIX_KINDS = frozenset(
    {FixKind.PROFILE, FixKind.RUNTIME_OPTIONS, FixKind.WINETRICKS}
)


def _same_path(first: str | Path, second: str | Path) -> bool:
    return Path(first).resolve(strict=False) == Path(second).resolve(strict=False)


def launch_target_note(
    log: SessionLog,
    profile: LaunchProfile,
    prefix: Path,
    launched_profile: tuple[str, str] | None = None,
) -> str:
    """Why fixes read from ``log`` would not apply to ``profile`` and
    ``prefix``, the diagnosed target; "" when the log came from them.

    ``launched_profile`` is the (ID, name) the launch history recorded for
    the session, if any; old records only tell the prefix apart."""
    if launched_profile and launched_profile[0] and launched_profile[0] != profile.id:
        name = launched_profile[1] or launched_profile[0]
        return (
            f"This launch used profile “{name}”; select that profile and run the "
            "checks again to apply a fix."
        )
    if log.prefix and not _same_path(log.prefix, prefix):
        return (
            f"This launch used another prefix ({log.prefix}); fixes here would "
            "change the selected profile's prefix instead."
        )
    return ""


def check_last_launch(
    log: SessionLog | None,
    text: str | None,
    winetricks: bool = True,
    other_target: str = "",
) -> list[CheckResult]:
    """``winetricks`` offers to install missing DLLs into a Proton prefix,
    the session's. ``other_target`` (from ``launch_target_note``) says the
    log came from another profile or prefix: fixes that change the diagnosed
    one are left out and the note is added to the suggested fix."""
    category = "Last launch"
    if log is None:
        return [
            CheckResult(
                category,
                "Launch log",
                Status.OK,
                "No launch log for this game yet.",
            )
        ]
    when = (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(log.started_at))
        if log.started_at
        else "an unknown time"
    )
    if text is None:
        return [
            CheckResult(
                category,
                "Launch log",
                Status.WARNING,
                f"The log of the launch at {when} could not be read: {log.path}.",
            )
        ]
    matches = scan_log(text)
    if not matches:
        return [
            CheckResult(
                category,
                "Launch log",
                Status.OK,
                f"No known error patterns in the launch at {when}.",
                details=(str(log.path),),
            )
        ]
    results: list[CheckResult] = []
    for match in matches:
        values = _FormatValues(match.values)
        repeated = f" (×{match.count})" if match.count > 1 else ""
        actions = match.pattern.actions
        if match.pattern.key == "missing-dll" and winetricks:
            verbs = missing_dll_verbs(text)
            if verbs:
                actions = (FixAction.winetricks(verbs, log.prefix),)
        fix = match.pattern.fix.format_map(values)
        if other_target:
            actions = tuple(
                action for action in actions if action.kind not in TARGETED_FIX_KINDS
            )
            fix = f"{fix} {other_target}"
        results.append(
            CheckResult(
                category,
                f"Launch at {when}",
                match.pattern.status,
                match.pattern.cause.format_map(values) + repeated,
                fix,
                (match.line,),
                actions,
            )
        )
    return results


# Winetricks verbs that install a missing Windows DLL.
DLL_WINETRICKS_VERBS: dict[str, str] = {
    **dict.fromkeys(
        (
            "msvcp140.dll",
            "msvcp140_1.dll",
            "msvcp140_2.dll",
            "msvcp140_atomic_wait.dll",
            "msvcp140_codecvt_ids.dll",
            "vcruntime140.dll",
            "vcruntime140_1.dll",
            "concrt140.dll",
            "vccorlib140.dll",
            "vcomp140.dll",
        ),
        "vcrun2022",
    ),
    **dict.fromkeys(("mfc140.dll", "mfc140u.dll"), "mfc140"),
    **dict.fromkeys(
        ("msvcp120.dll", "msvcr120.dll", "vcomp120.dll", "mfc120.dll", "mfc120u.dll"),
        "vcrun2013",
    ),
    **dict.fromkeys(
        ("msvcp110.dll", "msvcr110.dll", "vcomp110.dll", "mfc110.dll", "mfc110u.dll"),
        "vcrun2012",
    ),
    **dict.fromkeys(
        (
            "msvcp100.dll",
            "msvcr100.dll",
            "vcomp100.dll",
            "mfc100.dll",
            "mfc100u.dll",
            "atl100.dll",
        ),
        "vcrun2010",
    ),
    **dict.fromkeys(
        ("msvcp90.dll", "msvcr90.dll", "mfc90.dll", "mfc90u.dll", "atl90.dll"),
        "vcrun2008",
    ),
    **dict.fromkeys(
        ("msvcp80.dll", "msvcr80.dll", "mfc80.dll", "mfc80u.dll", "atl80.dll"),
        "vcrun2005",
    ),
    **dict.fromkeys(("msvcp71.dll", "msvcr71.dll"), "vcrun2003"),
    **dict.fromkeys(("mfc42.dll", "mfc42u.dll"), "mfc42"),
    "d3dcompiler_42.dll": "d3dcompiler_42",
    "d3dcompiler_43.dll": "d3dcompiler_43",
    "d3dcompiler_46.dll": "d3dcompiler_46",
    "d3dcompiler_47.dll": "d3dcompiler_47",
    "d3dx11_42.dll": "d3dx11_42",
    "d3dx11_43.dll": "d3dx11_43",
    **dict.fromkeys(
        ("xinput1_1.dll", "xinput1_2.dll", "xinput1_3.dll", "xinput9_1_0.dll"),
        "xinput",
    ),
    **dict.fromkeys(
        ("physxloader.dll", "physxcore.dll", "physxcooking.dll", "physxcudart_20.dll"),
        "physx",
    ),
    "mscoree.dll": "dotnet48",
    "msxml3.dll": "msxml3",
    "msxml4.dll": "msxml4",
    "msxml6.dll": "msxml6",
    "gdiplus.dll": "gdiplus",
    "msvbvm60.dll": "vb6run",
    "quartz.dll": "quartz",
    "devenum.dll": "devenum",
}
# DLL families one verb installs completely.
DLL_WINETRICKS_FAMILIES = (
    (re.compile(r"d3dx9_\d+\.dll"), "d3dx9"),
    (re.compile(r"d3dx10(?:_\d+)?\.dll"), "d3dx10"),
    (
        re.compile(
            r"(?:xaudio2_[0-7]|xactengine[23]_\d+|x3daudio1_\d+|xapofx1_\d+)\.dll"
        ),
        "xact",
    ),
)
MISSING_DLL_LINE = re.compile(
    r"err:module:import_dll (?:Library|Loading library) (?P<dll>[^\s(]+)"
)


def dll_winetricks_verb(dll: str) -> str | None:
    """The Winetricks verb that installs ``dll``; Windows names ignore case."""
    name = dll.strip().strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not name.endswith(".dll"):
        name += ".dll"
    verb = DLL_WINETRICKS_VERBS.get(name)
    if verb:
        return verb
    return next(
        (verb for pattern, verb in DLL_WINETRICKS_FAMILIES if pattern.fullmatch(name)),
        None,
    )


def missing_dll_verbs(text: str) -> list[str]:
    """Verbs for every DLL the log reports missing, in order of appearance."""
    verbs: list[str] = []
    for match in MISSING_DLL_LINE.finditer(clean_process_output(text)):
        verb = dll_winetricks_verb(match.group("dll"))
        if verb and verb not in verbs:
            verbs.append(verb)
    return verbs


class _FormatValues(dict):
    def __missing__(self, key: str) -> str:
        return "?"


# Orchestration.

ProgressCallback = Callable[[str], None]


def run_diagnostics(
    context: DiagnosticContext,
    *,
    runner: CommandRunner = run_command,
    which: Callable[[str], str | None] = shutil.which,
    gpus: list[GpuDevice] | None = None,
    lsfg_install: LsfgInstall | None | bool = True,
    progress: ProgressCallback | None = None,
    system: SystemFacts | None = None,
) -> list[CheckResult]:
    """Run every check that applies to the game's launch type.

    ``lsfg_install=True`` detects lsfg-vk; tests pass an install or None.
    ``system`` replaces the mounts, limits and drivers read from the host.
    """
    report = progress or (lambda _stage: None)
    game, profile = context.game, context.profile
    kind = launch_kind(profile)
    results: list[CheckResult] = []

    report("Checking GPUs…")
    gpus = detect_gpus() if gpus is None else gpus
    base = process_environment()
    host: VulkanQuery | None = None
    if which("vulkaninfo"):
        host = query_vulkan(runner, unfiltered_vulkan_environment(base))
    results.append(check_vulkan_devices(host, gpus, "host"))
    selected_env = _profile_gpu_environment(profile, gpus)
    filtered: VulkanQuery | None = None
    if selected_env and host is not None and not host.error:
        environment = dict(base)
        environment.update(selected_env)
        environment["DISABLE_LSFGVK"] = "1"
        filtered = query_vulkan(runner, environment)
    results.append(check_gpu_choice(profile, gpus, host, filtered, which))

    runtime_result = check_linux_runtime(game, profile)
    if runtime_result is not None:
        results.append(runtime_result)
        if runtime_result.status == Status.OK and game.linux_runtime_dir:
            report(f"Checking GPUs inside {game.linux_runtime}…")
            results.append(
                _container_gpu_check(
                    game, profile, gpus, base, selected_env, runner, host
                )
            )

    report("Checking drivers, filesystems and limits…")
    facts = gather_system_facts() if system is None else system
    environment = _profile_environment(profile)
    build: ProtonBuildInfo | None = None
    if kind == "proton" and profile.proton_path.strip() and not context.proton_error:
        build = inspect_proton_build(expanded_path(profile.proton_path).parent)
    wow64 = kind == "proton" and wow64_active(build, environment)
    executable = _executable_path(profile, game)
    drivers = check_32bit_drivers(
        profile,
        gpus,
        kind,
        facts.drivers,
        build,
        wow64,
        executable_bits(executable) if executable else None,
    )
    if drivers is not None:
        results.append(drivers)

    if any(gpu.driver == "nvidia" or gpu.vendor_id == "10de" for gpu in gpus):
        report("Reading the kernel log…")
        kernel_log, error = read_kernel_log(runner)
        results.append(check_nvidia_faults(kernel_log, error))
        versions = check_nvidia_versions(facts.drivers, needs_32bit=not wow64)
        if versions is not None:
            results.append(versions)

    if kind == "proton":
        report("Checking Proton and the prefix…")
        results.append(
            check_proton_build(profile, context.proton_error, bool(context.protons))
        )
        results.append(check_prefix(context.prefix, context.protons, profile))
    elif kind == "steam":
        results.append(
            CheckResult(
                "Proton",
                "Proton build",
                Status.OK,
                "Launch through Steam: Steam chooses the compatibility tool.",
            )
        )
        if profile.profile_prefix.strip():
            results.append(
                CheckResult(
                    "Proton",
                    "Profile prefix",
                    Status.PROBLEM,
                    "The profile has its own prefix, but Launch through Steam "
                    "always uses Steam's prefix for the game.",
                    "Turn off Launch through Steam, or choose Profile prefix > "
                    "Use the game's prefix again.",
                )
            )

    results.extend(
        check_filesystems(
            _filesystem_targets(context, build, executable), facts.mounts, kind
        )
    )
    results.append(check_map_count(facts.max_map_count))
    if build is not None:
        plan = plan_sync(
            build, profile, environment, facts.ntsync_device, facts.kernel_release
        )
        results.append(check_sync(plan, build, profile, facts.ntsync_device))
        limit = check_open_file_limit(facts.open_files, plan)
        if limit is not None:
            results.append(limit)

    results.extend(check_optional_tools(profile, which))

    report("Checking lsfg-vk…")
    install = detect_lsfg() if lsfg_install is True else lsfg_install or None
    if isinstance(install, LsfgInstall) or profile.lsfg_mode != "auto":
        config = lsfg_config_path()
        profiles, config_error = read_lsfg_profiles(config)
        health: CommandOutput | None = None
        if isinstance(install, LsfgInstall) and not install.legacy:
            cli = lsfg_cli(install, which)
            if cli:
                health = runner([cli, "healthcheck"], LSFG_HEALTHCHECK_TIMEOUT, None)
        lsfg_result = check_lsfg(
            profile,
            install if isinstance(install, LsfgInstall) else None,
            profiles,
            profile_executable(profile, game),
            game.app_id if game.source.value == "steam" else 0,
            config_error,
            config,
            health,
        )
        if lsfg_result is not None:
            results.append(lsfg_result)

    if context.records_dir is not None:
        report("Reading the last launch log…")
        log = latest_session_log(context.records_dir, game.key)
        text = read_log_tail(log.path) if log else None
        note = ""
        if log is not None:
            launched = None
            if context.launch_profile is not None and log.session_id:
                launched = context.launch_profile(game.key, log.session_id)
            # Launch through Steam always uses the game's own prefix.
            prefix = game.default_prefix if kind == "steam" else context.prefix
            note = launch_target_note(log, profile, prefix, launched)
        results.extend(
            check_last_launch(log, text, winetricks=kind == "proton", other_target=note)
        )
    return results


def _profile_environment(profile: LaunchProfile) -> dict[str, str]:
    try:
        return parse_environment_text(profile.environment_text)
    except ValueError:
        return {}


def _executable_path(profile: LaunchProfile, game: GameEntry) -> Path | None:
    executable = profile_executable(profile, game)
    if not executable or "\\" in executable:
        return None
    path = expanded_path(executable)
    if not path.is_absolute():
        if game.install_dir is None:
            return None
        path = game.install_dir / path
    return path


def _filesystem_targets(
    context: DiagnosticContext,
    build: ProtonBuildInfo | None,
    executable: Path | None,
) -> list[tuple[str, Path]]:
    game, profile = context.game, context.profile
    targets: list[tuple[str, Path]] = []
    if launch_kind(profile) != "native":
        targets.append(("prefix", context.prefix))
    install = game.install_dir or (executable.parent if executable else None)
    if install is not None:
        targets.append(("game", install))
    if game.source.value == "steam":
        targets.append(("library", game.library_root))
    if build is not None:
        targets.append(("proton", build.root))
    return targets


def _profile_gpu_environment(
    profile: LaunchProfile, gpus: list[GpuDevice]
) -> dict[str, str]:
    gpu = find_gpu(profile.gpu_device, gpus) if profile.gpu_device.strip() else None
    if gpu is None:
        return {}
    try:
        return gpu_environment(gpu, gpus)
    except ValueError:
        return {}


def _container_gpu_check(
    game: GameEntry,
    profile: LaunchProfile,
    gpus: list[GpuDevice],
    base: dict[str, str],
    selected_env: dict[str, str],
    runner: CommandRunner,
    host: VulkanQuery | None,
) -> CheckResult:
    where = f"inside {game.linux_runtime}"
    runtime_dir = game.linux_runtime_dir
    assert runtime_dir is not None
    command = container_vulkan_command(runtime_dir)
    if command is None or not runtime_ships_vulkaninfo(runtime_dir):
        missing = "a run script" if command is None else "vulkaninfo"
        return CheckResult(
            "GPU",
            f"Vulkan devices ({where})",
            Status.WARNING,
            f"{game.linux_runtime} does not ship {missing}, so the GPUs inside "
            "the container could not be checked.",
        )
    environment = unfiltered_vulkan_environment(base)
    if selected_env:
        environment.update(selected_env)
    query = query_vulkan(runner, environment, command)
    if selected_env:
        # The profile's selection applies inside the container too.
        return _relabel(check_gpu_choice(profile, gpus, host or query, query), where)
    # Compare with what the host sees rather than the PCI bus.
    expected = [
        gpu
        for gpu in gpus
        if host is None or any(device.matches(gpu) for device in host.devices)
    ]
    return check_vulkan_devices(query, expected, where)


def _relabel(result: CheckResult, where: str) -> CheckResult:
    return CheckResult(
        result.category,
        f"{result.title} ({where})",
        result.status,
        result.explanation,
        result.fix,
        result.details,
        result.actions,
    )


# Report.


def overall_status(results: Iterable[CheckResult]) -> Status:
    statuses = {result.status for result in results}
    if Status.PROBLEM in statuses:
        return Status.PROBLEM
    if Status.WARNING in statuses:
        return Status.WARNING
    return Status.OK


def describe_launch(profile: LaunchProfile) -> str:
    kind = launch_kind(profile)
    if kind == "steam":
        return "through Steam"
    if kind == "native":
        return "native Linux"
    if profile.proton_path.strip():
        return f"Proton ({expanded_path(profile.proton_path).parent.name})"
    return "Proton"


def format_report(
    game: GameEntry,
    profile: LaunchProfile,
    results: list[CheckResult],
    generated_at: float | None = None,
) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(generated_at or time.time()))
    lines = [
        "Proton Launcher diagnostics",
        f"Game: {game.label}",
        f"Profile: {profile.name}",
        f"Launch: {describe_launch(profile)}",
        f"Generated: {stamp}",
        f"Overall: {overall_status(results).label}",
        "",
    ]
    for result in results:
        lines.append(
            f"[{result.status.label}] {result.category} — {result.title}: "
            f"{result.explanation}"
        )
        if result.fix:
            lines.append(f"    Fix: {result.fix}")
        for detail in result.details:
            lines.append(f"    {detail}")
    return "\n".join(lines) + "\n"
