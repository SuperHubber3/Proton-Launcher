# SPDX-License-Identifier: GPL-3.0-only
"""Install Mod Organizer 2 or Vortex into a game's Proton prefix.

Mod Organizer 2 is installed from its portable ``.7z`` release, extracted
directly into ``drive_c/Modding/MO2``. That needs no Wine process, so it works
even when the prefix's Proton build cannot run an installer silently, and the
archive can be checked before anything is written into the prefix.

Vortex only publishes an NSIS installer. It runs silently (``/S``) through the
profile's Proton build with ``/D=C:\\Modding\\Vortex``; electron-builder's
installer honours ``/D`` for per-machine installs. The caller starts that
launch spec as a tool session and calls :func:`finish_installer` when it ends.

This module has no Qt dependency. Network access goes through
:class:`proton_builds.ReleaseClient`, so tests never touch the network.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .models import GameEntry, LaunchProfile, LaunchSpec
from .proton_builds import (
    TEMP_PREFIX,
    BuildSource,
    CancelCheck,
    InstallCancelled,
    ProgressCallback,
    ProtonBuildError,
    Release,
    ReleaseAsset,
    ReleaseClient,
    UnsafeArchiveError,
    _member_path,
    default_cache_dir,
    expected_hashes,
    sweep_stale_temp_files,
    verify_hashes,
)
from .runner import build_launch_spec

MODDING_DIRECTORY = "Modding"
MARKER_NAME = ".proton-launcher-mod-managers.json"
RELEASES_PER_PAGE = 50
EXTRACTORS = ("7z", "7zz", "7za", "bsdtar")
EXTRACT_POLL_SECONDS = 0.2
# Budgets for the MO2 archive, far above a real release; they only stop
# an archive that would fill the prefix's drive.
MAX_ARCHIVE_MEMBERS = 200_000
MAX_EXTRACTED_BYTES = 8 * 1024**3
# How often the extracted tree is measured while the extractor runs.
EXTRACT_BUDGET_SECONDS = 1.0
OUTPUT_TAIL = 4096
_PERCENT_RE = re.compile(rb"(\d{1,3})%")


class ModManagerError(ProtonBuildError):
    """A user-facing failure while setting up a mod manager."""


# --------------------------------------------------------------------------
# Catalog


@dataclass(frozen=True, slots=True)
class ModManager:
    id: str
    name: str
    owner: str
    repo: str
    # Full-match regular expression for the release asset to install.
    asset_pattern: str
    # "archive" (extract into the prefix) or "nsis" (run the installer).
    method: str
    # Install directory relative to drive_c.
    install_subdir: str
    executable: str
    # Other places, relative to drive_c, where an existing install may live.
    known_locations: tuple[str, ...] = ()
    description: str = ""

    @property
    def profile_name(self) -> str:
        return self.name

    def release_source(self) -> _ReleaseSource:
        """A source object ReleaseClient.fetch_releases() accepts."""
        return _ReleaseSource(
            f"mod-manager-{self.id}", self.name, self.owner, self.repo, (), ()
        )


class _ReleaseSource(BuildSource):
    """Ask GitHub for more releases per page than for Proton builds.

    Vortex publishes several betas between stable releases, so the default
    page of 20 can hold no stable release at all.
    """

    __slots__ = ()

    def api_url(self, per_page: int = RELEASES_PER_PAGE) -> str:
        return BuildSource.api_url(self, per_page)


MOD_ORGANIZER_2 = ModManager(
    "mo2",
    "Mod Organizer 2",
    "ModOrganizer2",
    "modorganizer",
    # Mod.Organizer-2.5.2.7z, but not -pdbs.7z, -src.7z, -uibase.7z, or rcN.
    r"Mod\.Organizer-v?\d+(?:\.\d+)*\.7z",
    "archive",
    f"{MODDING_DIRECTORY}/MO2",
    "ModOrganizer.exe",
    description=(
        "Portable instance extracted into the prefix. Mods, profiles, and "
        "downloads stay in its folder."
    ),
)
VORTEX = ModManager(
    "vortex",
    "Vortex",
    "Nexus-Mods",
    "Vortex",
    # vortex-setup-2.11.0.exe, but not -beta.N builds or .blockmap files.
    r"vortex-setup-\d+(?:\.\d+)*\.exe",
    "nsis",
    f"{MODDING_DIRECTORY}/Vortex",
    "Vortex.exe",
    known_locations=(
        "Program Files/Vortex",
        "Program Files/Black Tree Gaming Ltd/Vortex",
    ),
    description=(
        "Nexus Mods' installer runs silently through Proton. It also installs "
        "the Visual C++ and .NET desktop runtimes, which can take several "
        "minutes."
    ),
)
MANAGERS: tuple[ModManager, ...] = (MOD_ORGANIZER_2, VORTEX)
MANAGERS_BY_ID = {manager.id: manager for manager in MANAGERS}


def default_mod_manager_cache_dir() -> Path:
    return default_cache_dir().parent / "mod-managers"


def make_client(cache_dir: Path | None = None) -> ReleaseClient:
    return ReleaseClient(cache_dir=cache_dir or default_mod_manager_cache_dir())


# --------------------------------------------------------------------------
# Release selection


def select_manager_asset(manager: ModManager, release: Release) -> ReleaseAsset | None:
    pattern = re.compile(manager.asset_pattern, re.IGNORECASE)
    return next(
        (asset for asset in release.assets if pattern.fullmatch(asset.name)), None
    )


def latest_manager_release(
    manager: ModManager, releases: Iterable[Release]
) -> tuple[Release, ReleaseAsset] | None:
    """Return the newest stable release with an installable asset."""
    for release in releases:
        if release.prerelease or release.draft:
            continue
        asset = select_manager_asset(manager, release)
        if asset:
            return release, asset
    return None


def fetch_latest(
    manager: ModManager, client: ReleaseClient, force: bool = False
) -> tuple[Release, ReleaseAsset]:
    feed = client.fetch_releases(manager.release_source(), force=force)
    found = latest_manager_release(manager, feed.releases)
    if found is None:
        raise ModManagerError(
            f"No stable {manager.name} release with a "
            f"{'portable archive' if manager.method == 'archive' else 'installer'} "
            f"was found on GitHub ({manager.owner}/{manager.repo})"
        )
    return found


# --------------------------------------------------------------------------
# Prefix layout and installed state


def drive_c(prefix: Path) -> Path:
    return prefix / "pfx" / "drive_c"


def require_initialized_prefix(prefix: Path) -> Path:
    """Return drive_c, or explain that the prefix does not exist yet."""
    root = drive_c(prefix)
    if not (prefix / "pfx" / "system.reg").is_file() or not root.is_dir():
        raise ModManagerError(
            "The game's prefix has not been created yet. Launch the game once "
            f"with Proton first.\n\nPrefix: {prefix}"
        )
    return root


def windows_path(c_drive: Path, path: Path) -> str:
    """Translate a host path below drive_c into a ``C:\\`` path."""
    relative = path.relative_to(c_drive)
    return "C:\\" + "\\".join(relative.parts)


def prefix_in_use(active_prefixes: Iterable[str], prefix: Path) -> bool:
    wanted = prefix.resolve(strict=False)
    return any(
        value and Path(value).expanduser().resolve(strict=False) == wanted
        for value in active_prefixes
    )


@dataclass(frozen=True, slots=True)
class InstalledManager:
    manager_id: str
    directory: Path
    executable: Path
    version: str = ""


def _marker_path(prefix: Path) -> Path:
    return drive_c(prefix) / MODDING_DIRECTORY / MARKER_NAME


def read_markers(prefix: Path) -> dict[str, dict[str, str]]:
    try:
        value = json.loads(_marker_path(prefix).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(key): {str(k): str(v) for k, v in item.items() if isinstance(v, str)}
        for key, item in value.items()
        if isinstance(item, dict)
    }


def write_marker(prefix: Path, manager: ModManager, tag: str, directory: Path) -> None:
    """Record the installed release so the dialog can offer updates.

    The folder is stored relative to drive_c, so a copy of the prefix finds
    its own install rather than the original's.
    """
    path = _marker_path(prefix)
    markers = read_markers(prefix)
    try:
        recorded = directory.relative_to(drive_c(prefix)).as_posix()
    except ValueError:
        recorded = str(directory)
    markers[manager.id] = {"tag": tag, "path": recorded}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f"{path.name}-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(markers, handle, indent=2)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError:
        # The marker only drives the "up to date" hint.
        pass


def _marker_directory(root: Path, value: str) -> Path | None:
    """The install folder a marker records, inside ``root`` (drive_c), or None.

    New markers hold a path relative to drive_c. Older ones hold an absolute
    path, which in a copied prefix still names the original prefix; that is
    used only when it is inside this prefix, or else its part below a
    ``drive_c`` folder is looked up in this prefix.
    """
    if not value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute():
        absolute = Path(value)
        if absolute.is_relative_to(root):
            path = PurePosixPath(absolute.relative_to(root).as_posix())
        elif "drive_c" in path.parts:
            index = len(path.parts) - 1 - path.parts[::-1].index("drive_c")
            path = PurePosixPath(*path.parts[index + 1 :])
        else:
            return None
    if any(part in {"", ".", ".."} for part in path.parts):
        return None
    return root / path


def detect_installed(manager: ModManager, prefix: Path) -> InstalledManager | None:
    """Find an existing install of ``manager`` in the prefix."""
    root = drive_c(prefix)
    marker = read_markers(prefix).get(manager.id, {})
    recorded = _marker_directory(root, marker.get("path", ""))
    candidates: list[Path] = []
    if recorded is not None:
        candidates.append(recorded)
    candidates.extend(
        root / location
        for location in (manager.install_subdir, *manager.known_locations)
    )
    for directory in candidates:
        executable = directory / manager.executable
        if executable.is_file():
            version = marker.get("tag", "") if directory == recorded else ""
            return InstalledManager(manager.id, directory, executable, version)
    return None


# --------------------------------------------------------------------------
# Install plans


@dataclass(frozen=True, slots=True)
class InstallPlan:
    manager: ModManager
    prefix: Path
    release: Release
    asset: ReleaseAsset
    install_dir: Path
    update: bool

    @property
    def executable(self) -> Path:
        return self.install_dir / self.manager.executable

    @property
    def windows_install_dir(self) -> str:
        return windows_path(drive_c(self.prefix), self.install_dir)


def _check_not_link(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ModManagerError(
            f"{label} is a symbolic link; refusing to install through it: {path}"
        )


def plan_install(
    manager: ModManager,
    prefix: Path,
    release: Release,
    asset: ReleaseAsset,
    installed: InstalledManager | None = None,
) -> InstallPlan:
    root = require_initialized_prefix(prefix)
    if installed is not None:
        directory = installed.directory
    else:
        directory = root / manager.install_subdir
    try:
        directory.relative_to(root)
    except ValueError as error:
        raise ModManagerError(
            f"{directory} is not inside the prefix's drive C:"
        ) from error
    _check_not_link(root / MODDING_DIRECTORY, "The Modding folder")
    _check_not_link(directory, "The install folder")
    if installed is None and directory.exists():
        if not directory.is_dir():
            raise ModManagerError(f"{directory} exists and is not a folder")
        if any(directory.iterdir()):
            raise ModManagerError(
                f"{directory} already exists and does not contain "
                f"{manager.executable}. Move it away or empty it first."
            )
    return InstallPlan(
        manager, prefix, release, asset, directory, installed is not None
    )


# --------------------------------------------------------------------------
# Download


def _download(
    plan: InstallPlan,
    client: ReleaseClient,
    destination: Path,
    progress: ProgressCallback | None,
    cancel: CancelCheck | None,
) -> tuple[str, ...]:
    """Download the plan's asset to ``destination``; return what verified it."""
    expected = expected_hashes(plan.release, plan.asset, client)
    hashers = {item.algorithm: hashlib.new(item.algorithm) for item in expected}
    try:
        with open(destination, "wb") as handle:
            client.download(
                plan.asset.url,
                handle,
                plan.asset.size,
                progress,
                cancel,
                hashers.values(),
            )
    except (OSError, http.client.HTTPException) as error:
        # A body that ends early raises http.client.IncompleteRead, which is
        # not an OSError.
        raise ModManagerError(
            f"Could not download {plan.asset.name}: {error}"
        ) from error
    if progress:
        progress("verify", 0, 0)
    return tuple(verify_hashes(expected, hashers))


def _staging_parent(plan: InstallPlan) -> Path:
    """A folder on the same file system as the install folder."""
    parent = plan.install_dir.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ModManagerError(f"Could not create {parent}: {error}") from error
    sweep_stale_temp_files(parent)
    return parent


# --------------------------------------------------------------------------
# Safe 7z extraction


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    name: str
    kind: str  # "file", "dir", "symlink", "hardlink", or "special"
    # Expanded size from the listing; 0 when the listing does not say.
    size: int = 0


def _listed_size(value: str) -> int:
    value = value.strip()
    return int(value) if value.isdigit() else 0


def find_extractor(which: Callable[[str], str | None] = shutil.which) -> str:
    for name in EXTRACTORS:
        path = which(name)
        if path:
            return path
    raise ModManagerError(
        "Extracting Mod Organizer 2 needs 7-Zip (the 7z command) or bsdtar "
        "(libarchive). Install one of them and try again."
    )


def _is_bsdtar(tool: str) -> bool:
    return Path(tool).name.startswith("bsdtar")


def _tool_environment() -> dict[str, str]:
    environment = dict(os.environ)
    # Fixed English month names and mode strings in listings.
    environment["LC_ALL"] = "C.UTF-8"
    return environment


def _run_listing(command: list[str]) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=120,
            env=_tool_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ModManagerError(f"Could not read the archive: {error}") from error
    output = result.stdout.decode("utf-8", errors="surrogateescape")
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise UnsafeArchiveError(
            f"The archive is not readable: {detail or 'exit ' + str(result.returncode)}"
        )
    return output


def _kind_from_mode(mode: str, default: str) -> str:
    first = mode[:1]
    if first == "l":
        return "symlink"
    if first == "h":
        return "hardlink"
    if first == "d":
        return "dir"
    if first in {"c", "b", "p", "s"}:
        return "special"
    return default


def parse_7z_listing(text: str) -> list[ArchiveMember]:
    """Parse ``7z l -slt`` output into members."""
    _, separator, body = text.partition("\n----------\n")
    if not separator:
        if text.startswith("----------\n"):
            body = text[len("----------\n") :]
        else:
            raise UnsafeArchiveError("7-Zip printed an unexpected archive listing")
    members: list[ArchiveMember] = []
    for block in re.split(r"\n\s*\n", body):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition(" = ")
            if sep:
                fields[key.strip()] = value
            elif line.endswith(" ="):
                fields[line[:-2].strip()] = ""
        if "Path" not in fields:
            continue
        attributes = fields.get("Attributes", "").split()
        windows = attributes[0] if attributes else ""
        unix = next((item for item in attributes[1:] if len(item) == 10), "")
        if fields.get("Symbolic Link") or "L" in windows:
            kind = "symlink"
        elif fields.get("Hard Link"):
            kind = "hardlink"
        else:
            directory = fields.get("Folder") == "+" or "D" in windows
            kind = _kind_from_mode(unix, "dir" if directory else "file")
        members.append(
            ArchiveMember(fields["Path"], kind, _listed_size(fields.get("Size", "")))
        )
    return members


def parse_bsdtar_listing(names: str, verbose: str) -> list[ArchiveMember]:
    """Combine ``bsdtar -tf`` names with ``bsdtar -tvf`` mode strings."""
    name_lines = names.splitlines()
    mode_lines = verbose.splitlines()
    if len(name_lines) != len(mode_lines):
        raise UnsafeArchiveError("bsdtar printed inconsistent archive listings")
    members: list[ArchiveMember] = []
    for name, line in zip(name_lines, mode_lines, strict=True):
        # mode, links, owner, group, size, date..., name
        columns = line.split(maxsplit=5)
        mode = columns[0] if columns else ""
        size = _listed_size(columns[4]) if len(columns) > 4 else 0
        kind = _kind_from_mode(mode, "dir" if name.endswith("/") else "file")
        members.append(ArchiveMember(name, kind, size))
    return members


def list_archive(tool: str, archive: Path) -> list[ArchiveMember]:
    if _is_bsdtar(tool):
        names = _run_listing([tool, "-tf", str(archive)])
        verbose = _run_listing([tool, "-tvf", str(archive)])
        return parse_bsdtar_listing(names, verbose)
    return parse_7z_listing(
        _run_listing([tool, "l", "-slt", "-sccUTF-8", "--", str(archive)])
    )


def check_members(members: Iterable[ArchiveMember]) -> list[str]:
    """Reject unsafe members; return the normalized names.

    Absolute paths, drive letters, backslashes, and ``..`` components are
    refused, and so are links of any kind and special files: a mod manager
    archive never needs them, and refusing them means nothing can be written
    through a link to outside the target. So is an archive with more than
    :data:`MAX_ARCHIVE_MEMBERS` entries or :data:`MAX_EXTRACTED_BYTES` of
    listed content, which could fill the prefix's drive.
    """
    names: list[str] = []
    total = 0
    for count, member in enumerate(members, 1):
        total += member.size
        _check_budget(count, total)
        raw = member.name
        if "\\" in raw:
            raise UnsafeArchiveError(f"The archive contains a backslash path: {raw}")
        if re.match(r"^[A-Za-z]:", raw):
            raise UnsafeArchiveError(f"The archive contains a drive path: {raw}")
        relative = _member_path(raw)
        if member.kind in {"symlink", "hardlink"}:
            raise UnsafeArchiveError(f"The archive contains a link: {raw}")
        if member.kind == "special":
            raise UnsafeArchiveError(f"The archive contains a special file: {raw}")
        if relative:
            names.append(relative)
    if not names:
        raise UnsafeArchiveError("The archive is empty")
    return names


def _check_budget(count: int, size: int) -> None:
    if count > MAX_ARCHIVE_MEMBERS:
        raise UnsafeArchiveError(
            f"The archive has more than {MAX_ARCHIVE_MEMBERS} entries"
        )
    if size > MAX_EXTRACTED_BYTES:
        raise UnsafeArchiveError(
            f"The archive is larger than {MAX_EXTRACTED_BYTES} bytes when extracted"
        )


def _measure_tree(root: Path) -> None:
    """Fail when ``root`` holds more than the extraction budget allows."""
    count = size = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        count += len(dirnames) + len(filenames)
        for name in filenames:
            try:
                size += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                pass  # The extractor is still writing it.
        _check_budget(count, size)


def verify_extracted_tree(root: Path) -> None:
    """Fail when anything in ``root`` is a link, a special file, or too big."""
    count = size = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        for name in (*dirnames, *filenames):
            path = Path(directory, name)
            info = path.lstat()
            count += 1
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
            _check_budget(count, size)
            if stat.S_ISLNK(info.st_mode):
                raise UnsafeArchiveError(
                    f"The archive created a link: {path.relative_to(root)}"
                )
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise UnsafeArchiveError(
                    f"The archive created a special file: {path.relative_to(root)}"
                )


def _extract_command(tool: str, archive: Path, destination: Path) -> list[str]:
    if _is_bsdtar(tool):
        # Without -P, bsdtar refuses absolute paths, "..", and writing
        # through links.
        return [
            tool,
            "-x",
            "--no-same-owner",
            "-f",
            str(archive),
            "-C",
            str(destination),
        ]
    return [
        tool,
        "x",
        "-y",
        "-bso0",
        "-bsp1",
        "-sccUTF-8",
        f"-o{destination}",
        "--",
        str(archive),
    ]


def safe_extract_7z(
    archive: Path,
    destination: Path,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
    tool: str | None = None,
) -> None:
    """Extract ``archive`` into the empty ``destination`` after checking it.

    The listing is checked first (see :func:`check_members`), the extractor
    runs with its own path protections, and the result is walked again so a
    link the listing did not show still fails the install. The extracted
    tree is measured while the extractor runs, so an archive whose listing
    understates its size is stopped near the budget.
    """
    tool = tool or find_extractor()
    check_members(list_archive(tool, archive))
    if any(destination.iterdir()):
        raise ModManagerError(f"{destination} is not empty")
    command = _extract_command(tool, archive, destination)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_tool_environment(),
        )
    except OSError as error:
        raise ModManagerError(f"Could not start {Path(tool).name}: {error}") from error
    assert process.stdout is not None
    os.set_blocking(process.stdout.fileno(), False)
    tail = b""
    measured = time.monotonic()
    if progress:
        progress("extract", 0, 0)
    try:
        while True:
            if cancel and cancel():
                raise InstallCancelled("The installation was cancelled")
            if time.monotonic() - measured >= EXTRACT_BUDGET_SECONDS:
                _measure_tree(destination)
                measured = time.monotonic()
            chunk = process.stdout.read()
            if chunk:
                tail = (tail + chunk)[-OUTPUT_TAIL:]
                percents = _PERCENT_RE.findall(chunk)
                if percents and progress:
                    progress("extract", min(int(percents[-1]), 100), 100)
            if process.poll() is not None:
                rest = process.stdout.read() or b""
                tail = (tail + rest)[-OUTPUT_TAIL:]
                break
            time.sleep(EXTRACT_POLL_SECONDS)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
    if process.returncode:
        detail = tail.replace(b"\b", b"").decode("utf-8", errors="replace").strip()
        lines = [line.strip() for line in detail.splitlines() if line.strip()]
        raise UnsafeArchiveError(
            f"{Path(tool).name} could not extract the archive"
            + (f": {lines[-1]}" if lines else "")
        )
    verify_extracted_tree(destination)


def _program_root(extracted: Path, executable: str) -> Path:
    """The folder holding ``executable``: the top level or one folder down."""
    if (extracted / executable).is_file():
        return extracted
    children = list(extracted.iterdir())
    if len(children) == 1 and children[0].is_dir():
        if (children[0] / executable).is_file():
            return children[0]
    raise ModManagerError(f"The archive does not contain {executable}")


@dataclass(slots=True)
class MergeRollback:
    """What :func:`merge_tree` changed, to undo it until the update commits.

    Replaced files wait in ``backup`` (a folder next to the install, on the
    same file system) until :meth:`commit` deletes them.
    """

    target: Path
    backup: Path
    # Relative paths, in the order they were changed.
    created_dirs: list[Path] = field(default_factory=list)
    added: list[Path] = field(default_factory=list)
    replaced: list[Path] = field(default_factory=list)

    def restore(self) -> None:
        """Put the replaced files back and remove what the merge added."""
        for relative in reversed(self.added):
            (self.target / relative).unlink(missing_ok=True)
        for relative in reversed(self.replaced):
            os.replace(self.backup / relative, self.target / relative)
        for relative in reversed(self.created_dirs):
            try:
                (self.target / relative).rmdir()
            except OSError:
                pass
        shutil.rmtree(self.backup, ignore_errors=True)

    def commit(self) -> None:
        shutil.rmtree(self.backup, ignore_errors=True)


def _check_merge(source: Path, target: Path) -> None:
    """Find every type conflict between ``source`` and ``target`` first."""
    for directory, _dirnames, filenames in os.walk(source):
        destination = target / Path(directory).relative_to(source)
        info = _lstat(destination)
        if info is None:
            continue  # Created by the merge; nothing below it exists either.
        if stat.S_ISLNK(info.st_mode):
            raise ModManagerError(f"{destination} is a link; refusing to update it")
        if not stat.S_ISDIR(info.st_mode):
            raise ModManagerError(f"{destination} is a file, not a folder")
        for name in filenames:
            existing = _lstat(destination / name)
            if existing is not None and stat.S_ISDIR(existing.st_mode):
                raise ModManagerError(f"{destination / name} is a folder, not a file")


def merge_tree(source: Path, target: Path) -> MergeRollback:
    """Move every file of ``source`` into ``target``, replacing old files.

    Files only ``target`` has (mods, profiles, settings) are kept. Nothing is
    written through a link already inside ``target``. Every conflict is
    found before anything changes, and a failure part way restores the old
    files. On success the caller calls :meth:`MergeRollback.commit` once the
    update is recorded, or :meth:`MergeRollback.restore` to undo it.
    """
    _check_merge(source, target)
    rollback = MergeRollback(
        target,
        Path(tempfile.mkdtemp(prefix=TEMP_PREFIX + "rollback-", dir=target.parent)),
    )
    try:
        for directory, _dirnames, filenames in os.walk(source):
            relative = Path(directory).relative_to(source)
            destination = target / relative
            if _lstat(destination) is None:
                destination.mkdir()
                rollback.created_dirs.append(relative)
            for name in filenames:
                path = relative / name
                if _lstat(target / path) is not None:
                    (rollback.backup / relative).mkdir(parents=True, exist_ok=True)
                    # rename() moves a link itself, never what it points to.
                    os.replace(target / path, rollback.backup / path)
                    rollback.replaced.append(path)
                else:
                    rollback.added.append(path)
                os.replace(Path(directory, name), target / path)
    except BaseException:
        rollback.restore()
        raise
    return rollback


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


# --------------------------------------------------------------------------
# Mod Organizer 2


@dataclass(frozen=True, slots=True)
class InstallResult:
    executable: Path
    verified_by: tuple[str, ...] = ()
    updated: bool = False


def install_archive(
    plan: InstallPlan,
    client: ReleaseClient,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
    tool: str | None = None,
) -> InstallResult:
    """Download, check, and extract a portable release into the prefix."""
    if plan.manager.method != "archive":
        raise ModManagerError(f"{plan.manager.name} is not installed from an archive")
    tool = tool or find_extractor()
    parent = _staging_parent(plan)
    download_path: Path | None = None
    extract_dir: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=".part", dir=parent)
        os.close(fd)
        download_path = Path(name)
        verified = _download(plan, client, download_path, progress, cancel)
        extract_dir = Path(
            tempfile.mkdtemp(prefix=TEMP_PREFIX + "extract-", dir=parent)
        )
        safe_extract_7z(download_path, extract_dir, progress, cancel, tool)
        if cancel and cancel():
            raise InstallCancelled("The installation was cancelled")
        root = _program_root(extract_dir, plan.manager.executable)
        target = plan.install_dir
        _check_not_link(target, "The install folder")
        if not plan.update:
            if target.is_dir():
                target.rmdir()  # plan_install() checked that it is empty
            os.rename(root, target)
            # mkdtemp() made the staging folder private to the user.
            target.chmod(0o755)
            if plan.manager.id == MOD_ORGANIZER_2.id:
                # MO2 uses the portable instance next to the program when
                # this file exists, instead of asking for a global instance.
                (target / "portable.txt").touch()
            write_marker(plan.prefix, plan.manager, plan.release.tag, target)
            return InstallResult(plan.executable, verified, plan.update)
        # The replaced files stay recoverable until the update is recorded.
        rollback = merge_tree(root, target)
        try:
            write_marker(plan.prefix, plan.manager, plan.release.tag, target)
        except BaseException:
            rollback.restore()
            raise
        rollback.commit()
        return InstallResult(plan.executable, verified, plan.update)
    except ProtonBuildError:
        raise
    except (OSError, http.client.HTTPException) as error:
        raise ModManagerError(
            f"Could not install {plan.manager.name}: {error}"
        ) from error
    finally:
        if download_path is not None:
            download_path.unlink(missing_ok=True)
        if extract_dir is not None:
            shutil.rmtree(extract_dir, ignore_errors=True)


# --------------------------------------------------------------------------
# Vortex (NSIS installer)


@dataclass(frozen=True, slots=True)
class DownloadedInstaller:
    plan: InstallPlan
    path: Path
    verified_by: tuple[str, ...]
    # (inode, size, mtime) of the executable before the installer ran.
    previous_signature: tuple[int, int, int] | None = None

    @property
    def staging_dir(self) -> Path:
        return self.path.parent


def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def download_installer(
    plan: InstallPlan,
    client: ReleaseClient,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> DownloadedInstaller:
    """Download and verify the installer into a staging folder in the prefix.

    Call :func:`cleanup_installer` when the installer session has ended.
    """
    if plan.manager.method != "nsis":
        raise ModManagerError(f"{plan.manager.name} is not installed by an installer")
    name = PurePosixPath(plan.asset.name).name
    if name != plan.asset.name or name.startswith("."):
        raise ModManagerError(f"Unexpected installer name: {plan.asset.name}")
    parent = _staging_parent(plan)
    try:
        staging = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX + "extract-", dir=parent))
    except OSError as error:
        raise ModManagerError(f"Could not download {name}: {error}") from error
    finished = False
    try:
        path = staging / name
        verified = _download(plan, client, path, progress, cancel)
        if cancel and cancel():
            raise InstallCancelled("The installation was cancelled")
        finished = True
    except (OSError, http.client.HTTPException) as error:
        raise ModManagerError(f"Could not download {name}: {error}") from error
    finally:
        if not finished:
            shutil.rmtree(staging, ignore_errors=True)
    return DownloadedInstaller(plan, path, verified, _signature(plan.executable))


def cleanup_installer(download: DownloadedInstaller) -> None:
    shutil.rmtree(download.staging_dir, ignore_errors=True)


def installer_arguments(plan: InstallPlan) -> list[str]:
    """Silent NSIS install into the plan's folder; /D must come last."""
    return ["/S", f"/D={plan.windows_install_dir}"]


def installer_profile(
    game: GameEntry, proton_path: str, installer: Path, plan: InstallPlan
) -> LaunchProfile:
    """A bare profile for the installer: Proton only, no wrappers or tweaks."""
    if not proton_path:
        raise ModManagerError("Choose a Proton build for this game first")
    return LaunchProfile(
        id="mod-manager-installer",
        name=f"{plan.manager.name} installer",
        game_key=game.key,
        proton_path=proton_path,
        use_default_proton=False,
        mode="executable",
        executable=str(installer),
        # Quoted, so shlex.split() in the runner keeps the backslashes.
        arguments=shlex.join(installer_arguments(plan)),
        working_directory=str(installer.parent),
    )


def build_installer_spec(
    game: GameEntry, proton_path: str, download: DownloadedInstaller
) -> LaunchSpec:
    profile = installer_profile(game, proton_path, download.path, download.plan)
    try:
        return build_launch_spec(game, profile, download.plan.prefix)
    except ValueError as error:
        raise ModManagerError(str(error)) from error


def finish_installer(download: DownloadedInstaller) -> InstallResult:
    """Check the installer's result after its session ended."""
    plan = download.plan
    after = _signature(plan.executable)
    if after is None:
        raise ModManagerError(
            f"The {plan.manager.name} installer finished, but "
            f"{plan.executable} does not exist. Check the installer's output in "
            "the console."
        )
    if download.previous_signature is not None and after == download.previous_signature:
        raise ModManagerError(
            f"The {plan.manager.name} installer finished without replacing "
            f"{plan.manager.executable}. Check the installer's output in the "
            "console."
        )
    write_marker(plan.prefix, plan.manager, plan.release.tag, plan.install_dir)
    return InstallResult(plan.executable, download.verified_by, plan.update)


# --------------------------------------------------------------------------
# Profiles


def unique_profile_name(base: str, existing: Iterable[str]) -> str:
    taken = {name.casefold() for name in existing}
    if base.casefold() not in taken:
        return base
    number = 2
    while f"{base} ({number})".casefold() in taken:
        number += 1
    return f"{base} ({number})"


def manager_profile(
    game: GameEntry,
    base: LaunchProfile,
    manager: ModManager,
    executable: Path,
    name: str | None = None,
) -> LaunchProfile:
    """A profile that runs the mod manager with the game's Proton choice."""
    if base.use_native_runtime:
        raise ModManagerError(
            f"{manager.name} needs a Proton profile. Choose a Proton build for "
            "the game first."
        )
    return LaunchProfile(
        id=str(uuid.uuid4()),
        name=name or manager.profile_name,
        game_key=game.key,
        proton_path=base.proton_path,
        use_default_proton=base.use_default_proton,
        mode="executable",
        executable=str(executable),
        overlay_app_id=base.overlay_app_id,
        # The manager is installed in the base profile's prefix, which may
        # be that profile's own prefix rather than the game's.
        profile_prefix=base.profile_prefix,
    )


@dataclass(slots=True)
class ProfileOutcome:
    profile: LaunchProfile
    created: bool
    messages: list[str] = field(default_factory=list)


def add_manager_profile(
    existing: list[LaunchProfile],
    game: GameEntry,
    base: LaunchProfile,
    manager: ModManager,
    executable: Path,
) -> ProfileOutcome:
    """Plan the mod manager's profile without overwriting another profile.

    A profile that already runs this executable is reused. Otherwise a new
    profile is made, numbered when its name is taken. The caller stores
    ``profile`` when ``created`` is True.
    """
    wanted = executable.resolve(strict=False)
    for profile in existing:
        if (
            profile.mode == "executable"
            and profile.executable
            and Path(profile.executable).expanduser().resolve(strict=False) == wanted
        ):
            return ProfileOutcome(
                profile,
                False,
                [f"The profile “{profile.name}” already runs {manager.name}."],
            )
    name = unique_profile_name(manager.profile_name, (item.name for item in existing))
    profile = manager_profile(game, base, manager, executable, name)
    messages = [f"Created the profile “{name}”."]
    if name != manager.profile_name:
        messages.append(
            f"A different profile is already named “{manager.profile_name}”; "
            "it was left unchanged."
        )
    return ProfileOutcome(profile, True, messages)
