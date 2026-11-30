# SPDX-License-Identifier: GPL-3.0-only
"""Host checks for diagnostics: filesystems, kernel limits, Wine
synchronization and 32-bit graphics drivers.

The checks are plain functions over gathered facts (parsed mountinfo, limit
values, ICD manifests found under a root directory) so tests can feed canned
input. ``gather_system_facts`` reads the host and belongs off the GUI thread.
"""

from __future__ import annotations

import json
import os
import re
import resource
import shlex
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from .diagnostics_model import CheckResult, FixAction, Status
from .gpus import GpuDevice, find_gpu
from .models import LaunchProfile

# Filesystems.

PROTON_NTFS_WIKI = (
    "https://github.com/ValveSoftware/Proton/wiki/"
    "Using-a-NTFS-disk-with-Linux-and-Windows"
)
# Filesystems without Unix permissions, symlinks Wine can rely on, or
# case-sensitivity handling Proton expects. ntfs-3g mounts show as fuseblk.
WINDOWS_FILESYSTEMS = {
    "ntfs": "NTFS",
    "ntfs3": "NTFS (ntfs3)",
    "fuseblk": "fuseblk (usually NTFS through ntfs-3g)",
    "exfat": "exFAT",
    "vfat": "FAT32 (vfat)",
    "msdos": "FAT (msdos)",
}
NETWORK_FILESYSTEMS = {"nfs", "nfs4", "cifs", "smb3", "fuse.sshfs", "9p"}
FILESYSTEM_ROLES = {
    "prefix": "Prefix",
    "game": "Game files",
    "library": "Steam library",
    "proton": "Proton build",
}


@dataclass(frozen=True, slots=True)
class MountEntry:
    mount_id: int
    parent_id: int
    # Directory of the filesystem that is mounted; not "/" for bind mounts
    # and btrfs subvolumes.
    root: str
    mount_point: str
    options: frozenset[str]
    fs_type: str
    source: str
    super_options: tuple[str, ...] = ()

    def super_option(self, name: str) -> str | None:
        prefix = name + "="
        for option in self.super_options:
            if option.startswith(prefix):
                return option[len(prefix) :]
        return None


_MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape_mount(value: str) -> str:
    return _MOUNT_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


def parse_mountinfo(text: str) -> list[MountEntry]:
    """Parse /proc/<pid>/mountinfo (see proc_pid_mountinfo(5))."""
    entries: list[MountEntry] = []
    for line in text.splitlines():
        fields = line.split(" ")
        try:
            separator = fields.index("-", 6)
            mount_id, parent_id = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        if len(fields) < separator + 3:
            continue
        entries.append(
            MountEntry(
                mount_id,
                parent_id,
                _unescape_mount(fields[3]),
                _unescape_mount(fields[4]),
                frozenset(fields[5].split(",")),
                fields[separator + 1],
                _unescape_mount(fields[separator + 2]),
                (
                    tuple(fields[separator + 3].split(","))
                    if len(fields) > separator + 3
                    else ()
                ),
            )
        )
    return entries


def visible_mounts(entries: list[MountEntry]) -> list[MountEntry]:
    """Mounts that are not hidden by a later mount on the same or a parent
    directory. Later lines of mountinfo were mounted later."""
    by_id = {entry.mount_id: entry for entry in entries}
    top: dict[str, MountEntry] = {}
    for entry in entries:
        top[entry.mount_point] = entry

    def visible(entry: MountEntry) -> bool:
        current = entry
        for _ in range(256):
            if top.get(current.mount_point) is not current:
                return False
            parent = by_id.get(current.parent_id)
            # A mount stacked on the same directory has the covered mount as
            # its parent; what matters is where that one hangs.
            for _ in range(256):
                if parent is None or parent.mount_point != current.mount_point:
                    break
                if parent is current:
                    parent = None
                    break
                parent = by_id.get(parent.parent_id)
            if parent is None or parent is current:
                return True
            current = parent
        return True

    return [entry for entry in entries if visible(entry)]


def _inside(mount_point: str, path: str) -> bool:
    return (
        mount_point == "/"
        or path == mount_point
        or path.startswith(mount_point.rstrip("/") + "/")
    )


def mount_for_path(path: str, mounts: list[MountEntry]) -> MountEntry | None:
    """The visible mount holding an absolute, symlink-free ``path``."""
    candidates = [
        entry for entry in visible_mounts(mounts) if _inside(entry.mount_point, path)
    ]
    return max(candidates, key=lambda entry: len(entry.mount_point), default=None)


def filesystem_label(fs_type: str) -> str:
    return WINDOWS_FILESYSTEMS.get(fs_type, fs_type)


def describe_mount(entry: MountEntry) -> str:
    text = f"{filesystem_label(entry.fs_type)} on {entry.source}"
    subvolume = entry.super_option("subvol") if entry.fs_type == "btrfs" else None
    if subvolume:
        base = subvolume.rstrip("/")
        if entry.root == subvolume or entry.root == base:
            text += f", subvolume {subvolume}"
        elif entry.root.startswith(base + "/"):
            text += f", subvolume {subvolume}, bind mount of {entry.root[len(base):]}"
        else:
            text += f", bind mount of {entry.root}"
    elif entry.root != "/":
        text += f", bind mount of {entry.root}"
    return f"{text}, mounted at {entry.mount_point}"


def resolve_mount_path(path: Path) -> str:
    """The real path of ``path``, or of its nearest existing parent."""
    current = Path(os.path.abspath(path))
    while not current.exists() and current != current.parent:
        current = current.parent
    return os.path.realpath(current)


def remount_exec_command(mount_point: str) -> str:
    return shlex.join(["sudo", "mount", "-o", "remount,exec", mount_point])


def _filesystem_result(
    role: str, path: Path, entry: MountEntry, kind: str
) -> CheckResult | None:
    """The issues of one path, merged into one result; None when fine."""
    statuses: list[Status] = []
    sentences: list[str] = []
    fixes: list[str] = []
    actions: list[FixAction] = []
    name = FILESYSTEM_ROLES[role]
    label = filesystem_label(entry.fs_type)
    if entry.fs_type in WINDOWS_FILESYSTEMS:
        if role == "prefix":
            statuses.append(Status.PROBLEM)
            sentences.append(
                f"The prefix is on {label}. A Wine prefix needs symlinks, Unix "
                "permissions and file names that differ only in case, which this "
                "filesystem cannot store reliably, so Proton fails to create or "
                "update the prefix."
            )
            fixes.append(
                "Keep prefixes on a Linux filesystem (ext4, btrfs, xfs): move the "
                "game's Steam library there or use a prefix on another drive. "
                f"Valve explains it at {PROTON_NTFS_WIKI}."
            )
        else:
            statuses.append(Status.WARNING)
            if kind == "native" and role == "game":
                problem = "has no Unix execute permissions unless mounted with them"
            else:
                problem = "only works when it is mounted with your user as owner"
            subject = {
                "game": "Game files are",
                "library": "The Steam library is",
                "proton": "The Proton build is",
            }[role]
            sentences.append(
                f"{subject} on {label}, which {problem}, ignores file name case "
                "and is slower under Linux."
            )
            fixes.append(
                "A Linux filesystem is more reliable. If you keep it, mount it with "
                f"your uid/gid (see {PROTON_NTFS_WIKI})."
            )
    elif entry.fs_type in NETWORK_FILESYSTEMS and role == "prefix":
        statuses.append(Status.WARNING)
        sentences.append(
            f"The prefix is on a network filesystem ({entry.fs_type}); file "
            "locking and memory-mapped files are unreliable there."
        )
        fixes.append("Keep the prefix on a local disk.")
    if "noexec" in entry.options:
        if role == "proton" or (role == "game" and kind == "native"):
            statuses.append(Status.PROBLEM)
            sentences.append(
                f"{entry.mount_point} is mounted noexec, so programs on it cannot "
                "start."
            )
        else:
            statuses.append(Status.WARNING)
            sentences.append(
                f"{entry.mount_point} is mounted noexec; Wine then fails to map "
                "DLLs from it (“noexec filesystem?” errors)."
            )
        fixes.append(
            "Remove noexec (and user or users, which imply it) from the mount "
            "options in /etc/fstab, or remount it with exec."
        )
        actions.append(
            FixAction.copy(
                "Copy remount command", remount_exec_command(entry.mount_point)
            )
        )
    if not statuses:
        return None
    return CheckResult(
        "Filesystem",
        name,
        Status.PROBLEM if Status.PROBLEM in statuses else Status.WARNING,
        " ".join(sentences),
        " ".join(fixes),
        (f"{path} — {describe_mount(entry)}",),
        tuple(actions),
    )


def check_filesystems(
    targets: Iterable[tuple[str, Path]],
    mounts: list[MountEntry] | None,
    kind: str,
    resolve: Callable[[Path], str] = resolve_mount_path,
) -> list[CheckResult]:
    """Check the filesystem under each (role, path); roles are the keys of
    ``FILESYSTEM_ROLES``. Game files and the library are checked once when
    they share a mount."""
    if mounts is None:
        return [
            CheckResult(
                "Filesystem",
                "Filesystems",
                Status.WARNING,
                "Could not read /proc/self/mountinfo, so the filesystems were not "
                "checked.",
            )
        ]
    visible = visible_mounts(mounts)
    issues: list[CheckResult] = []
    details: list[str] = []
    game_mounts: set[int] = set()
    for role, path in targets:
        entry = mount_for_path(resolve(path), visible)
        if entry is None:
            details.append(f"{FILESYSTEM_ROLES[role]}: {path} (mount not found)")
            continue
        if role in {"game", "library"}:
            if entry.mount_id in game_mounts:
                continue
            game_mounts.add(entry.mount_id)
        details.append(f"{FILESYSTEM_ROLES[role]}: {path} — {describe_mount(entry)}")
        result = _filesystem_result(role, path, entry, kind)
        if result is not None:
            issues.append(result)
    if issues:
        return issues
    return [
        CheckResult(
            "Filesystem",
            "Filesystems",
            Status.OK,
            "Every checked folder is on a filesystem that suits it.",
            details=tuple(details),
        )
    ]


# Kernel limits.

MAP_COUNT_MINIMUM = 1_048_576
# SteamOS's value; Fedora, Ubuntu and Arch ship 1048576.
MAP_COUNT_RECOMMENDED = 2_147_483_642
# Drop-ins named after the launcher, so the copyable commands below never
# replace a file that some other package or the user wrote.
SYSCTL_FILE = "/etc/sysctl.d/80-proton-launcher.conf"
NOFILE_ESYNC_MINIMUM = 524_288
NOFILE_CONFIG_FILES = (
    "/etc/systemd/system.conf.d/proton-launcher-nofile.conf",
    "/etc/systemd/user.conf.d/proton-launcher-nofile.conf",
)


def _root_script(script: str) -> str:
    # One sh -c argument, so the command also works when pasted into fish.
    return "sudo sh -c " + shlex.quote(script)


def map_count_command(
    value: int = MAP_COUNT_RECOMMENDED, path: str = SYSCTL_FILE
) -> str:
    """Write ``path`` and apply it; an existing file is left alone and the
    command prints the line to add to it instead."""
    setting = f"vm.max_map_count = {value}"
    return _root_script(
        f"f={shlex.quote(path)}; "
        'if [ -e "$f" ]; then '
        f'echo "$f already exists; add this line to it, then run sysctl -p $f: '
        f'{setting}" >&2; exit 1; fi; '
        f'echo "{setting}" > "$f" && sysctl -p "$f"'
    )


def nofile_command(
    limit: int = NOFILE_ESYNC_MINIMUM, paths: Iterable[str] = NOFILE_CONFIG_FILES
) -> str:
    """Write each systemd drop-in in ``paths``; existing files are left alone
    and the command prints the setting to add to them instead."""
    setting = f"DefaultLimitNOFILE=1024:{limit}"
    files = " ".join(shlex.quote(path) for path in paths)
    return _root_script(
        f"status=0; for f in {files}; do "
        'if [ -e "$f" ]; then '
        f'echo "$f already exists; add under [Manager]: {setting}" >&2; status=1; '
        'else mkdir -p "${f%/*}" && '
        f'printf "[Manager]\\n{setting}\\n" > "$f" || status=1; fi; '
        "done; exit $status"
    )


def read_int_file(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").split()[0])
    except OSError, ValueError, IndexError:
        return None


def check_map_count(value: int | None) -> CheckResult:
    title = "Memory map limit"
    if value is None:
        return CheckResult(
            "System",
            title,
            Status.WARNING,
            "Could not read /proc/sys/vm/max_map_count.",
        )
    if value < MAP_COUNT_MINIMUM:
        return CheckResult(
            "System",
            title,
            Status.WARNING,
            f"vm.max_map_count is {value}. Some games crash or fail to load when "
            f"they need more memory mappings; Fedora, Ubuntu and Arch use "
            f"{MAP_COUNT_MINIMUM} and SteamOS {MAP_COUNT_RECOMMENDED}.",
            f"Raise it in {SYSCTL_FILE}: {map_count_command()}",
            actions=(FixAction.copy("Copy sysctl command", map_count_command()),),
        )
    return CheckResult("System", title, Status.OK, f"vm.max_map_count is {value}.")


def _limit_text(value: int) -> str:
    return "unlimited" if value == resource.RLIM_INFINITY else str(value)


def check_open_file_limit(
    limits: tuple[int, int] | None, plan: SyncPlan | None
) -> CheckResult | None:
    """Esync needs one descriptor per synchronization object. Wine raises its
    soft limit to the hard limit itself, so the hard limit is what counts."""
    if plan is None:
        return None
    title = "Open-file limit"
    if limits is None:
        return CheckResult(
            "System", title, Status.WARNING, "Could not read the open-file limit."
        )
    soft, hard = limits
    effective = NOFILE_ESYNC_MINIMUM if hard == resource.RLIM_INFINITY else hard
    text = f"soft {_limit_text(soft)}, hard {_limit_text(hard)}"
    if plan.mode == "esync" and effective < NOFILE_ESYNC_MINIMUM:
        return CheckResult(
            "System",
            title,
            Status.WARNING,
            f"Wine will use esync, which needs about {NOFILE_ESYNC_MINIMUM} open "
            f"files, but the limit is {text}. Games can then crash with “Too "
            "many open files” or eventfd errors.",
            "Raise the hard limit (then log out and back in): "
            + nofile_command()
            + ". Or turn off Esync for this profile.",
            actions=(
                FixAction.copy("Copy limit command", nofile_command()),
                FixAction.profile("Turn off Esync", disable_esync=True),
            ),
        )
    note = "esync is not used" if plan.mode != "esync" else "high enough for esync"
    return CheckResult(
        "System", title, Status.OK, f"The open-file limit is {text} ({note})."
    )


def open_file_limits() -> tuple[int, int] | None:
    try:
        return resource.getrlimit(resource.RLIMIT_NOFILE)
    except OSError, ValueError:
        return None


# Proton builds and Wine synchronization.

NTSYNC_DEVICE = Path("/dev/ntsync")
NTSYNC_COMMAND = (
    "echo ntsync | sudo tee /etc/modules-load.d/ntsync.conf && sudo modprobe ntsync"
)


@dataclass(frozen=True, slots=True)
class ProtonBuildInfo:
    root: Path
    # Only 64-bit Unix libraries: 32-bit programs always run through WoW64.
    wow64_only: bool = False
    # The proton script understands PROTON_USE_WOW64=1.
    wow64_option: bool = False
    # Whether the wineserver could be read; the sync flags guess otherwise.
    inspected: bool = False
    esync: bool = True
    fsync: bool = True
    ntsync: bool = False
    # ntsync needs PROTON_USE_NTSYNC=1 rather than being the default.
    ntsync_opt_in: bool = False

    @property
    def name(self) -> str:
        return self.root.name


def _wine_directories(root: Path) -> list[Path]:
    return [
        root / base / lib / "wine"
        for base in ("files", "dist")
        for lib in ("lib", "lib64")
        if (root / base / lib / "wine").is_dir()
    ]


def _has_libraries(directory: Path) -> bool:
    try:
        return any(directory.glob("*.so"))
    except OSError:
        return False


def inspect_proton_build(root: Path) -> ProtonBuildInfo:
    """Read a Proton build's layout. A new-WoW64 build ships x86_64-unix and
    i386-windows but no i386-unix libraries; builds that still ship i386-unix
    can opt in with PROTON_USE_WOW64=1 when their script supports it."""
    wine = _wine_directories(root)
    has_64_unix = any((path / "x86_64-unix").is_dir() for path in wine)
    has_32_unix = any(_has_libraries(path / "i386-unix") for path in wine)
    has_32_windows = any((path / "i386-windows").is_dir() for path in wine)
    script = ""
    with suppress(OSError):
        script = (root / "proton").read_text(encoding="utf-8", errors="replace")
    server = b""
    for base in ("files", "dist"):
        with suppress(OSError):
            server = (root / base / "bin" / "wineserver").read_bytes()
            break
    common = dict(
        root=root,
        wow64_only=has_64_unix and has_32_windows and not has_32_unix,
        wow64_option="PROTON_USE_WOW64" in script,
    )
    if not server:
        return ProtonBuildInfo(**common)
    return ProtonBuildInfo(
        **common,
        inspected=True,
        esync=b"WINEESYNC" in server,
        fsync=b"WINEFSYNC" in server,
        ntsync=b"/dev/ntsync" in server,
        ntsync_opt_in="PROTON_USE_NTSYNC" in script or b"PROTON_USE_NTSYNC" in server,
    )


def _enabled(environment: dict[str, str], name: str) -> bool:
    return environment.get(name, "0") not in {"", "0"}


def wow64_active(build: ProtonBuildInfo | None, environment: dict[str, str]) -> bool:
    if build is None:
        return False
    return build.wow64_only or (
        build.wow64_option and environment.get("PROTON_USE_WOW64") == "1"
    )


@dataclass(frozen=True, slots=True)
class SyncPlan:
    # "ntsync", "fsync", "esync" or "wineserver".
    mode: str
    reasons: tuple[str, ...] = ()


def kernel_version(release: str) -> tuple[int, int]:
    match = re.match(r"(\d+)\.(\d+)", release)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def plan_sync(
    build: ProtonBuildInfo,
    profile: LaunchProfile,
    environment: dict[str, str],
    ntsync_device: bool,
    kernel_release: str,
) -> SyncPlan:
    """Which synchronization Wine will pick, in Proton's order."""
    reasons: list[str] = []
    if build.ntsync:
        if _enabled(environment, "PROTON_NO_NTSYNC"):
            reasons.append("ntsync is turned off with PROTON_NO_NTSYNC")
        elif build.ntsync_opt_in and environment.get("PROTON_USE_NTSYNC") != "1":
            reasons.append("this build uses ntsync only with PROTON_USE_NTSYNC=1")
        elif not ntsync_device:
            reasons.append("/dev/ntsync is missing")
        else:
            return SyncPlan("ntsync")
    if build.fsync:
        if profile.disable_fsync or _enabled(environment, "PROTON_NO_FSYNC"):
            reasons.append("Fsync is turned off in the profile")
        elif kernel_version(kernel_release) < (5, 16):
            reasons.append("the kernel is older than 5.16 (no futex_waitv)")
        else:
            return SyncPlan("fsync", tuple(reasons))
    if build.esync:
        if profile.disable_esync or _enabled(environment, "PROTON_NO_ESYNC"):
            reasons.append("Esync is turned off in the profile")
        else:
            return SyncPlan("esync", tuple(reasons))
    return SyncPlan("wineserver", tuple(reasons))


def check_sync(
    plan: SyncPlan,
    build: ProtonBuildInfo,
    profile: LaunchProfile,
    ntsync_device: bool,
) -> CheckResult:
    title = "Synchronization"
    why = f" ({'; '.join(plan.reasons)})" if plan.reasons else ""
    guessed = (
        ""
        if build.inspected
        else " The build's wineserver was not found, so this "
        "assumes an older Proton."
    )
    if plan.mode == "ntsync":
        return CheckResult(
            "System",
            title,
            Status.OK,
            f"{build.name} uses ntsync, the kernel's NT synchronization driver.",
        )
    if plan.mode in {"fsync", "esync"}:
        actions: tuple[FixAction, ...] = ()
        fix = ""
        if build.ntsync and not ntsync_device and not build.ntsync_opt_in:
            fix = (
                "This build supports ntsync, which /dev/ntsync provides on kernel "
                f"6.14 or newer: {NTSYNC_COMMAND}"
            )
            actions = (FixAction.copy("Copy ntsync command", NTSYNC_COMMAND),)
        return CheckResult(
            "System",
            title,
            Status.OK,
            f"{build.name} uses {plan.mode}{why}.{guessed}",
            fix,
            actions=actions,
        )
    turn_on: list[FixAction] = []
    if build.fsync and profile.disable_fsync:
        turn_on.append(FixAction.profile("Turn Fsync on", disable_fsync=False))
    if build.esync and profile.disable_esync:
        turn_on.append(FixAction.profile("Turn Esync on", disable_esync=False))
    return CheckResult(
        "System",
        title,
        Status.WARNING,
        f"{build.name} falls back to wineserver synchronization{why}, which is "
        f"noticeably slower in many games.{guessed}",
        "Turn Fsync or Esync back on under Configure > Troubleshooting unless a "
        "game needs them off.",
        actions=tuple(turn_on),
    )


def ntsync_available(device: Path = NTSYNC_DEVICE) -> bool:
    return os.access(device, os.R_OK | os.W_OK)


# 32-bit graphics drivers.

# Directories searched for libraries, 32-bit ones first. Which holds which
# word size differs between distributions, so the ELF header decides.
LIBRARY_DIRECTORIES = (
    "usr/lib32",
    "usr/lib/i386-linux-gnu",
    "lib/i386-linux-gnu",
    "usr/lib/x86_64-linux-gnu",
    "lib/x86_64-linux-gnu",
    "usr/lib64",
    "lib64",
    "usr/lib",
    "lib",
    "usr/local/lib",
)
ICD_DIRECTORIES = (
    "etc/vulkan/icd.d",
    "usr/local/share/vulkan/icd.d",
    "usr/share/vulkan/icd.d",
)
DRIVER_VENDORS = {
    "amdgpu": "amd",
    "radeon": "amd",
    "i915": "intel",
    "xe": "intel",
    "nvidia": "nvidia",
    "nouveau": "nouveau",
}
VENDOR_NAMES = {
    "amd": "AMD (RADV)",
    "intel": "Intel (ANV)",
    "nvidia": "NVIDIA",
    "nouveau": "NVIDIA (NVK)",
}
VENDOR_PACKAGES = {
    "amd": "Arch: lib32-vulkan-radeon and lib32-mesa; Debian/Ubuntu: "
    "mesa-vulkan-drivers:i386; Fedora: mesa-vulkan-drivers.i686",
    "intel": "Arch: lib32-vulkan-intel and lib32-mesa; Debian/Ubuntu: "
    "mesa-vulkan-drivers:i386; Fedora: mesa-vulkan-drivers.i686",
    "nvidia": "Arch: lib32-nvidia-utils; Debian/Ubuntu: libnvidia-gl-<version>:i386; "
    "Fedora (RPM Fusion): xorg-x11-drv-nvidia-libs.i686",
    "nouveau": "Arch: lib32-vulkan-nouveau and lib32-mesa; Debian/Ubuntu: "
    "mesa-vulkan-drivers:i386; Fedora: mesa-vulkan-drivers.i686",
}
# The GLVND vendor library that provides OpenGL for each driver.
GL_LIBRARIES = {
    "amd": "libGLX_mesa.so.0",
    "intel": "libGLX_mesa.so.0",
    "nouveau": "libGLX_mesa.so.0",
    "nvidia": "libGLX_nvidia.so.0",
}
_ICD_VENDOR_HINTS = (
    ("radeon", "amd"),
    ("amdvlk", "amd"),
    ("intel", "intel"),
    ("nvidia", "nvidia"),
    ("nouveau", "nouveau"),
    ("lvp", "cpu"),
)
_NVIDIA_GLCORE = re.compile(r"libnvidia-glcore\.so\.(\d+(?:\.\d+)+)$")


def elf_bits(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(5)
    except OSError:
        return None
    if len(header) < 5 or header[:4] != b"\x7fELF":
        return None
    return {1: 32, 2: 64}.get(header[4])


def pe_bits(path: Path) -> int | None:
    """32 or 64 for a Windows executable, from its PE header."""
    try:
        with path.open("rb") as handle:
            dos = handle.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            handle.seek(int.from_bytes(dos[0x3C:0x40], "little"))
            header = handle.read(6)
    except OSError, ValueError:
        return None
    if len(header) < 6 or header[:4] != b"PE\0\0":
        return None
    machine = int.from_bytes(header[4:6], "little")
    return {0x14C: 32, 0x8664: 64, 0xAA64: 64}.get(machine)


def executable_bits(path: Path) -> int | None:
    return elf_bits(path) or pe_bits(path)


def library_bits(name: str, root: Path = Path("/")) -> dict[int, Path]:
    """Where a library of each word size is found, by ELF header."""
    found: dict[int, Path] = {}
    for directory in LIBRARY_DIRECTORIES:
        candidate = root / directory / name
        bits = elf_bits(candidate)
        if bits and bits not in found:
            found[bits] = candidate
    return found


@dataclass(frozen=True, slots=True)
class VulkanIcd:
    manifest: Path
    library_path: str
    vendor: str
    # Word sizes of the library files the manifest points to; empty when the
    # library is missing.
    bits: frozenset[int]


def icd_vendor(library_path: str) -> str:
    name = library_path.rsplit("/", 1)[-1].lower()
    return next((vendor for hint, vendor in _ICD_VENDOR_HINTS if hint in name), "")


def _icd_bits(library: str, manifest: Path, root: Path) -> frozenset[int]:
    if library.startswith("/"):
        bits = elf_bits(root / library.lstrip("/"))
        return frozenset({bits} if bits else ())
    if "/" in library:
        bits = elf_bits(manifest.parent / library)
        return frozenset({bits} if bits else ())
    # A bare name is found by the dynamic loader in each word size's paths.
    return frozenset(library_bits(library, root))


def find_vulkan_icds(root: Path = Path("/")) -> list[VulkanIcd]:
    icds: list[VulkanIcd] = []
    for directory in ICD_DIRECTORIES:
        try:
            manifests = sorted((root / directory).glob("*.json"))
        except OSError:
            continue
        for manifest in manifests:
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except OSError, ValueError:
                continue
            icd = data.get("ICD") if isinstance(data, dict) else None
            library = icd.get("library_path") if isinstance(icd, dict) else None
            if not isinstance(library, str) or not library:
                continue
            icds.append(
                VulkanIcd(
                    manifest,
                    library,
                    icd_vendor(library),
                    _icd_bits(library, manifest, root),
                )
            )
    return icds


def nvidia_library_versions(root: Path = Path("/")) -> dict[int, str]:
    """The NVIDIA userspace driver version for each word size."""
    versions: dict[int, str] = {}
    for directory in LIBRARY_DIRECTORIES:
        try:
            candidates = sorted((root / directory).glob("libnvidia-glcore.so.*"))
        except OSError:
            continue
        for candidate in candidates:
            match = _NVIDIA_GLCORE.search(candidate.name)
            bits = elf_bits(candidate) if match else None
            if match and bits and bits not in versions:
                versions[bits] = match.group(1)
    return versions


def nvidia_kernel_version(root: Path = Path("/")) -> str:
    with suppress(OSError):
        return (root / "sys/module/nvidia/version").read_text().strip()
    with suppress(OSError):
        text = (root / "proc/driver/nvidia/version").read_text()
        match = re.search(r"Kernel Module(?: for \S+)?\s+(\d+(?:\.\d+)+)", text)
        if match:
            return match.group(1)
    return ""


@dataclass(slots=True)
class DriverFacts:
    icds: list[VulkanIcd] = field(default_factory=list)
    # GLVND vendor library name -> word sizes found.
    gl_bits: dict[str, frozenset[int]] = field(default_factory=dict)
    nvidia_kernel: str = ""
    nvidia_libraries: dict[int, str] = field(default_factory=dict)


def gather_driver_facts(root: Path = Path("/")) -> DriverFacts:
    return DriverFacts(
        find_vulkan_icds(root),
        {
            name: frozenset(library_bits(name, root))
            for name in sorted(set(GL_LIBRARIES.values()))
        },
        nvidia_kernel_version(root),
        nvidia_library_versions(root),
    )


def _gpu_vendors(profile: LaunchProfile, gpus: list[GpuDevice]) -> list[str]:
    selected = find_gpu(profile.gpu_device, gpus) if profile.gpu_device else None
    vendors: list[str] = []
    for gpu in [selected] if selected else gpus:
        vendor = DRIVER_VENDORS.get(gpu.driver)
        if vendor and vendor not in vendors:
            vendors.append(vendor)
    return vendors


def check_32bit_drivers(
    profile: LaunchProfile,
    gpus: list[GpuDevice],
    kind: str,
    facts: DriverFacts,
    build: ProtonBuildInfo | None = None,
    wow64: bool = False,
    exe_bits: int | None = None,
) -> CheckResult | None:
    """Whether the GPUs in use have 32-bit Vulkan and OpenGL drivers, and
    whether this launch needs them."""
    vendors = _gpu_vendors(profile, gpus)
    # A GPU without any Vulkan driver is the Vulkan device check's business.
    vendors = [
        vendor
        for vendor in vendors
        if any(icd.vendor == vendor and icd.bits for icd in facts.icds)
    ]
    if not vendors:
        return None
    title = "32-bit graphics drivers"
    missing_vulkan = [
        vendor
        for vendor in vendors
        if not any(icd.vendor == vendor and 32 in icd.bits for icd in facts.icds)
    ]
    missing_gl = [
        vendor
        for vendor in vendors
        if 32 not in facts.gl_bits.get(GL_LIBRARIES[vendor], frozenset())
    ]
    details = tuple(
        f"{icd.manifest}: {icd.library_path} "
        f"({', '.join(f'{bits}-bit' for bits in sorted(icd.bits)) or 'missing'})"
        for icd in facts.icds
        if icd.vendor in vendors
    )
    names = ", ".join(VENDOR_NAMES[vendor] for vendor in vendors)
    if not missing_vulkan and not missing_gl:
        return CheckResult(
            "Drivers",
            title,
            Status.OK,
            f"32-bit Vulkan and OpenGL drivers are installed for {names}.",
            details=details,
        )
    parts = []
    if missing_vulkan:
        parts.append(
            "32-bit Vulkan driver for "
            + ", ".join(VENDOR_NAMES[vendor] for vendor in missing_vulkan)
        )
    if missing_gl:
        parts.append(
            "32-bit OpenGL driver for "
            + ", ".join(VENDOR_NAMES[vendor] for vendor in missing_gl)
        )
    missing = " and the ".join(parts)
    packages = "; ".join(
        f"{VENDOR_NAMES[vendor]} — {VENDOR_PACKAGES[vendor]}"
        for vendor in dict.fromkeys(missing_vulkan + missing_gl)
    )
    fix = f"Install the 32-bit driver packages ({packages})."
    if kind == "proton" and wow64:
        how = (
            "is a new WoW64 build without 32-bit Unix libraries"
            if build and build.wow64_only
            else "runs in WoW64 mode (PROTON_USE_WOW64=1)"
        )
        return CheckResult(
            "Drivers",
            title,
            Status.OK,
            f"The {missing} is not installed, but {build.name if build else 'Proton'} "
            f"{how}, so 32-bit games use the 64-bit drivers.",
            f"Only needed for other launchers or native 32-bit games. {fix}",
            details,
        )
    if exe_bits == 32:
        status = Status.PROBLEM if missing_vulkan else Status.WARNING
        why = "The game's executable is 32-bit, so it cannot render without it."
    elif kind == "native" and exe_bits == 64:
        status = Status.OK
        why = "The game's executable is 64-bit and does not need it."
    else:
        status = Status.WARNING
        why = (
            "32-bit games, launchers and anti-cheat helpers fail to render "
            "without it."
        )
    if kind == "proton" and build and build.wow64_option and status != Status.OK:
        fix += (
            f" Or add PROTON_USE_WOW64=1 to the profile's environment; "
            f"{build.name} then runs 32-bit games on the 64-bit drivers."
        )
    return CheckResult(
        "Drivers",
        title,
        status,
        f"The {missing} is not installed. {why}",
        fix,
        details,
    )


def check_nvidia_versions(
    facts: DriverFacts, needs_32bit: bool = True
) -> CheckResult | None:
    """The NVIDIA kernel module and its 64- and 32-bit libraries must match."""
    library = facts.nvidia_libraries.get(64)
    if not library:
        return None
    kernel = facts.nvidia_kernel
    library32 = facts.nvidia_libraries.get(32)
    title = "Driver versions"
    details = tuple(
        line
        for line in (
            f"Kernel module: {kernel}" if kernel else "",
            f"64-bit libraries: {library}",
            f"32-bit libraries: {library32}" if library32 else "",
        )
        if line
    )
    if kernel and kernel != library:
        return CheckResult(
            "NVIDIA driver",
            title,
            Status.PROBLEM,
            f"The loaded kernel module is {kernel} but the libraries are "
            f"{library}; Vulkan and OpenGL fail until they match.",
            "Reboot after a driver update. If it persists, reinstall the driver "
            "so its kernel module is rebuilt for the running kernel.",
            details,
        )
    if library32 and library32 != library:
        return CheckResult(
            "NVIDIA driver",
            title,
            Status.PROBLEM if needs_32bit else Status.WARNING,
            f"The 32-bit libraries are {library32} but the 64-bit ones are "
            f"{library}; 32-bit programs cannot use the GPU.",
            "Update the 32-bit NVIDIA package (lib32-nvidia-utils, or your "
            "distribution's i386/i686 driver libraries) to the same version.",
            details,
        )
    matched = "kernel module and libraries" if kernel else "64- and 32-bit libraries"
    return CheckResult(
        "NVIDIA driver",
        title,
        Status.OK,
        f"NVIDIA {library}: the {matched} match.",
        details=details,
    )


# Gathering.


@dataclass(slots=True)
class SystemFacts:
    mounts: list[MountEntry] | None = None
    max_map_count: int | None = None
    open_files: tuple[int, int] | None = None
    ntsync_device: bool = False
    kernel_release: str = ""
    drivers: DriverFacts = field(default_factory=DriverFacts)


def gather_system_facts(root: Path = Path("/")) -> SystemFacts:
    mounts: list[MountEntry] | None = None
    with suppress(OSError):
        mounts = parse_mountinfo(
            (root / "proc/self/mountinfo").read_text(encoding="utf-8")
        )
    return SystemFacts(
        mounts,
        read_int_file(root / "proc/sys/vm/max_map_count"),
        open_file_limits(),
        ntsync_available(root / "dev/ntsync"),
        os.uname().release,
        gather_driver_facts(root),
    )
