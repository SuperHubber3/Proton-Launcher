# SPDX-License-Identifier: GPL-3.0-only
"""Copy a Proton compatibility folder safely, and delete profile copies.

The copy keeps symbolic links as links (``dosdevices/z:`` points at ``/`` and
``dosdevices/c:`` at ``../drive_c``; neither is ever followed). An absolute
link to somewhere inside the source folder is pointed at the same place in
the copy, so the copy never writes into the original. It also keeps hard links
between files inside the folder, permissions and modification times. Files
are cloned with the ``FICLONE`` ioctl when the filesystem supports reflinks
(btrfs, XFS, bcachefs): the copy is then almost instant and shares disk space
until either side changes. Otherwise file data is copied with
``copy_file_range``, or read and written as a last resort.

Everything is written into a hidden folder next to the destination and renamed
into place at the end, so a cancelled or failed copy leaves nothing half-made.
Shader caches are skipped; they are rebuilt on demand.
"""

from __future__ import annotations

import errno
import fcntl
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .prefix_storage import (
    PROC_ROOT,
    ScanCancelled,
    StorageEntry,
    in_use,
    measure_tree,
)
from .profile_prefix import KIND_COPY, MARKER_NAME, write_marker
from .save_backups import format_size
from .sessions import SessionRecord

# Shader caches inside a compatibility folder, relative to it. Steam keeps its
# own cache in steamapps/shadercache, outside the folder; umu-launcher and
# some other launchers put STEAM_COMPAT_SHADER_PATH inside it.
SHADER_CACHE_PATHS = frozenset(
    {
        "shadercache",
        "pfx/drive_c/users/steamuser/AppData/Local/D3DSCache",
        "pfx/drive_c/users/steamuser/AppData/Local/NVIDIA/DXCache",
        "pfx/drive_c/users/steamuser/AppData/Local/NVIDIA/GLCache",
        "pfx/drive_c/users/steamuser/AppData/Local/AMD/DxCache",
        "pfx/drive_c/users/steamuser/AppData/Local/AMD/VkCache",
        "pfx/drive_c/users/steamuser/AppData/Local/AMD/DxcCache",
    }
)
TEMP_PREFIX = ".proton-launcher-copy-"
# Free space kept back beyond the estimate for a full (non-reflink) copy.
SPACE_MARGIN = 64 * 1024 * 1024
CHUNK = 64 * 1024 * 1024
PROGRESS_INTERVAL = 0.1
# copy_file_range cannot be used here; fall back to read() and write().
_FALLBACK_ERRORS = {
    errno.EXDEV,
    errno.ENOSYS,
    errno.EINVAL,
    errno.EOPNOTSUPP,
    errno.EBADF,
    errno.EPERM,
}

ProgressCallback = Callable[[int, int, str], None]


class PrefixCopyError(ValueError):
    """The copy was refused or failed; the message explains why."""


class CopyCancelled(Exception):
    pass


@dataclass(slots=True)
class CopyPlan:
    """What a copy needs, measured before anything is written."""

    source: Path
    destination: Path
    files: int
    bytes: int
    free: int
    reflink: bool

    @property
    def fits(self) -> bool:
        return self.reflink or self.bytes + SPACE_MARGIN <= self.free


@dataclass(slots=True)
class CopyResult:
    destination: Path
    files: int = 0
    bytes: int = 0
    reflinked: int = 0
    hard_links: int = 0
    symlinks: int = 0
    skipped: list[str] = field(default_factory=list)


# Reflinks -------------------------------------------------------------------


def clone_file(source_fd: int, destination_fd: int) -> None:
    """Make ``destination_fd`` share ``source_fd``'s data (FICLONE)."""
    fcntl.ioctl(destination_fd, fcntl.FICLONE, source_fd)


def _first_regular_file(root: Path) -> Path | None:
    for directory, _dirs, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size:
                return path
    return None


def reflink_supported(source: Path, destination_dir: Path) -> bool:
    """Whether a file under ``source`` can be cloned into ``destination_dir``."""
    sample = _first_regular_file(source)
    if sample is None:
        return False
    try:
        fd, probe = tempfile.mkstemp(prefix=TEMP_PREFIX + "probe-", dir=destination_dir)
    except OSError:
        return False
    try:
        with open(sample, "rb") as handle:
            clone_file(handle.fileno(), fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
        os.unlink(probe)


# Planning -------------------------------------------------------------------


def _excluded(source: Path) -> list[Path]:
    return [source / item for item in sorted(SHADER_CACHE_PATHS)]


def plan_copy(
    source: Path,
    destination: Path,
    cancelled: Callable[[], bool] = lambda: False,
    disk_free: Callable[[Path], int] | None = None,
) -> CopyPlan:
    """Measure the source and check the destination's filesystem.

    Sizes come from ``prefix_storage.measure_tree``, so links are not
    followed and hard-linked files count once. Shader caches are left out.
    """
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        size = measure_tree(source, cancelled=cancelled)
        for path in _excluded(source):
            if path.is_dir() and not path.is_symlink():
                skipped = measure_tree(path, cancelled=cancelled)
                size.bytes -= skipped.bytes
                size.files -= skipped.files
    except ScanCancelled as error:
        raise CopyCancelled from error
    free = (
        disk_free(parent) if disk_free is not None else shutil.disk_usage(parent).free
    )
    return CopyPlan(
        source,
        destination,
        max(size.files, 0),
        max(size.bytes, 0),
        free,
        reflink_supported(source, parent),
    )


def space_problem(plan: CopyPlan) -> str:
    if plan.fits:
        return ""
    return (
        f"The copy needs about {format_size(plan.bytes)}, but only "
        f"{format_size(plan.free)} is free in {plan.destination.parent}. This "
        "filesystem cannot share file data between copies (no reflink "
        "support), so the whole prefix has to be copied. Free up space, or "
        "choose an existing folder on another drive instead."
    )


def source_in_use(
    source: Path,
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
) -> list[str]:
    """Sessions and processes using ``source``, as prefix storage sees them."""
    return in_use(StorageEntry(["prefix"], prefix=source), records, proc_root)


# Copying --------------------------------------------------------------------


class _Copier:
    def __init__(
        self,
        source: Path,
        target: Path,
        reflink: bool,
        total: int,
        progress: ProgressCallback | None,
        cancelled: Callable[[], bool],
        destination: Path | None = None,
        source_aliases: Iterable[Path] = (),
    ):
        self.source = source
        self.target = target
        # Where ``target`` ends up; absolute links into the source are
        # rewritten to point there.
        self.destination = Path(os.path.abspath(destination or target))
        # Other absolute names of the source folder that links may use.
        self.source_names = {
            Path(os.path.abspath(path)) for path in (source, *source_aliases)
        }
        self.reflink = reflink
        self.total = total
        self.progress = progress
        self.cancelled = cancelled
        self.links: dict[tuple[int, int], Path] = {}
        self.result = CopyResult(target)
        self.done = 0
        self.last_report = 0.0
        self.excluded = {source / item for item in SHADER_CACHE_PATHS}

    def check_cancel(self) -> None:
        if self.cancelled():
            raise CopyCancelled

    def report(self, relative: str, force: bool = False) -> None:
        if self.progress is None:
            return
        now = time.monotonic()
        if force or now - self.last_report >= PROGRESS_INTERVAL:
            self.last_report = now
            self.progress(min(self.done, self.total), self.total, relative)

    def copy_tree(self) -> CopyResult:
        info = os.stat(self.source)
        self._copy_directory(self.source, self.target)
        self._finish_directory(self.target, info)
        self.report("", force=True)
        return self.result

    def _copy_directory(self, source: Path, target: Path) -> None:
        with os.scandir(source) as iterator:
            items = sorted(iterator, key=lambda item: item.name)
        for item in items:
            self.check_cancel()
            src = Path(item.path)
            dst = target / item.name
            relative = src.relative_to(self.source).as_posix()
            info = item.stat(follow_symlinks=False)
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                os.symlink(self._link_target(os.readlink(src)), dst)
                self._set_times(dst, info)
                self.result.symlinks += 1
                self.done += 1
            elif stat.S_ISDIR(mode):
                if src in self.excluded:
                    self.result.skipped.append(relative)
                    continue
                os.mkdir(dst, 0o700)
                self._copy_directory(src, dst)
                self._finish_directory(dst, info)
            elif stat.S_ISREG(mode):
                self._copy_regular(src, dst, info)
                self.done += 1
            elif stat.S_ISFIFO(mode):
                os.mkfifo(dst, stat.S_IMODE(mode))
                self._set_times(dst, info)
            else:
                # Sockets and device nodes do not belong in a prefix.
                self.result.skipped.append(relative)
            self.report(relative)

    def _link_target(self, target: str) -> str:
        """``target``, rebased onto the copy when it is absolute and points
        inside the source; relative and outside links are kept as they are."""
        if not os.path.isabs(target):
            return target
        candidates = [Path(os.path.normpath(target))]
        real = Path(os.path.realpath(target))
        if real != candidates[0]:
            candidates.append(real)
        for candidate in candidates:
            for name in self.source_names:
                if candidate == name or candidate.is_relative_to(name):
                    rebased = self.destination / candidate.relative_to(name)
                    return os.fspath(rebased)
        return target

    def _finish_directory(self, path: Path, info: os.stat_result) -> None:
        os.chmod(path, stat.S_IMODE(info.st_mode))
        self._set_times(path, info)

    @staticmethod
    def _set_times(path: Path, info: os.stat_result) -> None:
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)

    def _copy_regular(self, src: Path, dst: Path, info: os.stat_result) -> None:
        key = (info.st_dev, info.st_ino)
        if info.st_nlink > 1 and key in self.links:
            os.link(self.links[key], dst)
            self.result.hard_links += 1
            return
        with open(src, "rb") as reader:
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                cloned = False
                if self.reflink and info.st_size:
                    try:
                        clone_file(reader.fileno(), fd)
                        cloned = True
                    except OSError:
                        cloned = False
                if not cloned:
                    self._copy_data(reader.fileno(), fd, info.st_size, src)
                else:
                    self.result.reflinked += 1
            finally:
                os.close(fd)
        os.chmod(dst, stat.S_IMODE(info.st_mode))
        self._set_times(dst, info)
        self.result.files += 1
        self.result.bytes += info.st_size
        if info.st_nlink > 1:
            self.links[key] = dst

    def _copy_data(self, source_fd: int, target_fd: int, size: int, name: Path) -> None:
        copied = 0
        use_range = True
        while True:
            self.check_cancel()
            if use_range:
                try:
                    count = os.copy_file_range(source_fd, target_fd, CHUNK)
                except OSError as error:
                    if error.errno not in _FALLBACK_ERRORS or copied:
                        raise
                    use_range = False
                    continue
            else:
                block = os.read(source_fd, 1024 * 1024)
                count = len(block)
                view = memoryview(block)
                while view:
                    written = os.write(target_fd, view)
                    view = view[written:]
            if count == 0:
                break
            copied += count
        if copied != size:
            # The file changed while it was copied.
            raise OSError(errno.EIO, "the file changed during the copy", str(name))


def remove_tree(path: Path) -> None:
    """Delete ``path`` even when folders inside it are read-only.

    Links are removed, never followed.
    """

    def retry(function, failed: str, error: BaseException) -> None:
        if isinstance(error, FileNotFoundError):
            return
        if not isinstance(error, PermissionError):
            raise error
        os.chmod(os.path.dirname(failed), 0o700)
        if function in (os.unlink, os.rmdir):
            function(failed)
            return
        # A folder that could not be opened or listed.
        os.chmod(failed, 0o700)
        shutil.rmtree(failed, onexc=retry)

    shutil.rmtree(path, onexc=retry)


def _discard(path: Path) -> None:
    try:
        remove_tree(path)
    except OSError:
        pass


def copy_prefix(
    source: Path,
    destination: Path,
    *,
    game_key: str = "",
    profile_id: str = "",
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
    progress: ProgressCallback | None = None,
    cancelled: Callable[[], bool] = lambda: False,
    disk_free: Callable[[Path], int] | None = None,
) -> CopyResult:
    """Copy the compatibility folder ``source`` to the new folder ``destination``.

    Raises ``PrefixCopyError`` when the source is missing or in use, the copy
    will not fit, or it fails, and ``CopyCancelled`` when ``cancelled``
    returns True. In every one of those cases nothing is left at
    ``destination`` or next to it.
    """
    named_source = source
    source = source.resolve(strict=False)
    if not (source / "pfx").is_dir():
        raise PrefixCopyError(
            f"There is no prefix to copy at {source}. Launch the game once so "
            "Proton creates it, or use a new empty prefix instead."
        )
    if destination.exists() or destination.is_symlink():
        raise PrefixCopyError(f"{destination} already exists.")
    if destination.resolve(strict=False).is_relative_to(source):
        raise PrefixCopyError("The copy cannot be placed inside the prefix itself.")
    records = list(records)
    users = source_in_use(source, records, proc_root)
    if users:
        raise PrefixCopyError(
            "The prefix is in use, and Wine may be writing to it. Stop these "
            "first:\n" + "\n".join(users)
        )
    plan = plan_copy(source, destination, cancelled, disk_free)
    problem = space_problem(plan)
    if problem:
        raise PrefixCopyError(problem)
    if progress is not None:
        progress(0, plan.files, "")
    temporary = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=destination.parent))
    try:
        copier = _Copier(
            source,
            temporary,
            plan.reflink,
            plan.files,
            progress,
            cancelled,
            destination,
            (named_source,),
        )
        result = copier.copy_tree()
        # The source may itself be a profile copy with its own marker.
        (temporary / MARKER_NAME).unlink(missing_ok=True)
        write_marker(temporary, KIND_COPY, game_key, profile_id, source)
        root_info = os.stat(source)
        os.utime(temporary, ns=(root_info.st_atime_ns, root_info.st_mtime_ns))
        if cancelled():
            raise CopyCancelled
        if destination.exists() or destination.is_symlink():
            raise PrefixCopyError(f"{destination} appeared during the copy.")
        os.rename(temporary, destination)
    except OSError as error:
        _discard(temporary)
        where = f" ({error.filename})" if error.filename else ""
        raise PrefixCopyError(
            f"Copying the prefix failed{where}: {error.strerror or error}. "
            "Nothing was kept."
        ) from error
    except BaseException:
        # Cancelled, refused, or interrupted: leave nothing behind.
        _discard(temporary)
        raise
    result.destination = destination
    return result


def delete_profile_copy(
    path: Path,
    root: Path,
    records: Iterable[SessionRecord] = (),
    proc_root: Path = PROC_ROOT,
) -> Path:
    """Delete a launcher-made profile prefix folder under ``root``.

    Folders outside ``root``, links, folders without the launcher's marker,
    and folders in use are refused with ``PrefixCopyError``.
    """
    if path.is_symlink():
        raise PrefixCopyError(f"{path} is a symbolic link; it is not deleted.")
    resolved = path.resolve(strict=False)
    if resolved.parent != root.resolve(strict=False):
        raise PrefixCopyError(
            f"{resolved} is not a folder Proton Launcher created for a profile."
        )
    if not (resolved / MARKER_NAME).is_file():
        raise PrefixCopyError(
            f"{resolved} has no Proton Launcher marker; it is not deleted."
        )
    users = source_in_use(resolved, records, proc_root)
    if users:
        raise PrefixCopyError(
            "The prefix is in use. Stop these first:\n" + "\n".join(users)
        )
    try:
        remove_tree(resolved)
    except OSError as error:
        raise PrefixCopyError(f"Could not delete {resolved}: {error}") from error
    return resolved
