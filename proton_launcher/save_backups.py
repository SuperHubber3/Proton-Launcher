# SPDX-License-Identifier: GPL-3.0-only
"""Save-game backups for games that run in Proton prefixes.

Per-game settings are a plain JSON-serialisable dict::

    {"paths": [str, ...], "backup_before_launch": bool, "keep": int}

Each path is either a host path (absolute or starting with ``~``) or a Windows
path inside the prefix: ``%USERPROFILE%\\...``, ``%APPDATA%\\...``,
``%LOCALAPPDATA%\\...``, ``%LOCALAPPDATA%Low\\...``, ``%PUBLIC%\\...``,
``%PROGRAMDATA%\\...`` or ``C:\\...``. The Windows user is always ``steamuser``.

Backups are zip files in ``$XDG_DATA_HOME/proton-launcher/save-backups/<game>/``.
Every archive stores each saved path under its own top-level folder and a
``manifest.json`` describing the entries, so a restore never depends on the
current settings to find out where the data belongs.

Pruning keeps the ``keep`` newest backups. Automatic backups (``before-launch``
and ``before-restore``) are removed oldest first. Manual backups are removed
only when the manual backups alone exceed ``keep``, and then oldest first. The
backup that was just written is never pruned, so a game can briefly hold one
more than ``keep`` backups when manual ones fill the quota.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import unicodedata
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from . import __version__

DEFAULT_KEEP = 10
MAX_KEEP = 999
DEFAULT_SIZE_LIMIT = 2 * 1024**3
REASONS = ("before-launch", "manual", "before-restore")
MANUAL_REASON = "manual"
MANIFEST_NAME = "manifest.json"
FORMAT_VERSION = 1

_CHUNK = 1024 * 1024
_NAME_PATTERN = re.compile(
    r"^(?P<stamp>\d{8}T\d{6}\.\d{6}Z)-(?P<reason>[a-z]+(?:-[a-z]+)*)"
    r"(?:-(?P<serial>\d+))?\.zip$"
)
_STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"
_FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_VARIABLE_PATTERN = re.compile(
    r"^%(?P<name>[A-Za-z_]+)%(?P<low>Low)?(?=$|[\\/])", re.IGNORECASE
)
_DRIVE_PATTERN = re.compile(r"^(?P<letter>[A-Za-z]):(?=$|[\\/])")
_USER_PARTS = ("users", "steamuser")
# Paths relative to drive_c. "LOCALAPPDATALOW" is written "%LOCALAPPDATA%Low".
_VARIABLES: dict[str, tuple[str, ...]] = {
    "USERPROFILE": _USER_PARTS,
    "APPDATA": (*_USER_PARTS, "AppData", "Roaming"),
    "LOCALAPPDATA": (*_USER_PARTS, "AppData", "Local"),
    "LOCALAPPDATALOW": (*_USER_PARTS, "AppData", "LocalLow"),
    "PUBLIC": ("users", "Public"),
    "PROGRAMDATA": ("ProgramData",),
}
# Older prefixes use "My Documents" where newer ones use "Documents".
_ALIASES = {"documents": "My Documents", "my documents": "Documents"}

_SKIP_NAMES = frozenset(
    {
        "amd",
        "application data",
        "cache",
        "caches",
        "comms",
        "connecteddevicesplatform",
        "crashdumps",
        "crashpad",
        "d3dscache",
        "desktop",
        "downloads",
        "dxvk",
        "epicgameslauncher",
        "fontcache",
        "google",
        "gstreamer",
        "history",
        "intel",
        "mesa_shader_cache",
        "mozilla",
        "music",
        "my games",
        "my music",
        "my pictures",
        "my videos",
        "nvidia corporation",
        "openal",
        "packages",
        "pictures",
        "programs",
        "protonlauncher",
        "squirreltemp",
        "steam",
        "templates",
        "temporary internet files",
        "unity",
        "unrealengine",
        "videos",
        "vkd3d",
        "wemod",
    }
)
_SKIP_PREFIXES = ("wine", "microsoft", "cef", "nvidia", "temp", "tmp", ".", "{")
_SKIP_SUFFIXES = ("cache", "caches", "logs", "crashes")
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "complete",
        "definitive",
        "deluxe",
        "edition",
        "enhanced",
        "game",
        "goty",
        "of",
        "remastered",
        "the",
        "year",
    }
)


@dataclass(frozen=True, slots=True)
class BackupInfo:
    path: Path
    created: datetime
    reason: str
    file_count: int
    total_bytes: int
    archive_bytes: int
    entries: tuple[str, ...] = ()
    content_hash: str = ""
    stat_hash: str = ""

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def is_manual(self) -> bool:
        return self.reason == MANUAL_REASON


@dataclass(slots=True)
class _Source:
    entry: str
    folder: str
    path: Path
    kind: str
    files: list[tuple[str, Path, int, int]] = field(default_factory=list)
    directories: list[tuple[str, Path]] = field(default_factory=list)
    total_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _RestoreItem:
    entry: str
    folder: str
    kind: str
    target: Path
    members: tuple[tuple[zipfile.ZipInfo, PurePosixPath], ...]


# Settings ------------------------------------------------------------------


def default_backup_settings() -> dict[str, Any]:
    return {"paths": [], "backup_before_launch": False, "keep": DEFAULT_KEEP}


def normalize_backup_settings(value: Any) -> dict[str, Any]:
    """Return a valid settings dict, repairing or dropping bad fields."""
    result = default_backup_settings()
    if not isinstance(value, dict):
        return result
    paths = value.get("paths")
    if isinstance(paths, str):
        paths = [paths]
    if isinstance(paths, list | tuple):
        cleaned: list[str] = []
        for item in paths:
            if isinstance(item, str) and item.strip() and item.strip() not in cleaned:
                cleaned.append(item.strip())
        result["paths"] = cleaned
    flag = value.get("backup_before_launch")
    if isinstance(flag, bool):
        result["backup_before_launch"] = flag
    elif isinstance(flag, int):
        result["backup_before_launch"] = flag != 0
    keep = value.get("keep")
    if not isinstance(keep, bool):
        try:
            number = int(keep)
        except (TypeError, ValueError, OverflowError):
            number = DEFAULT_KEEP
        result["keep"] = min(MAX_KEEP, max(1, number))
    return result


# Path resolution -----------------------------------------------------------


def drive_c(prefix: Path) -> Path:
    return Path(prefix) / "pfx" / "drive_c"


def user_dir(prefix: Path) -> Path:
    """Return the prefix's ``steamuser`` profile directory."""
    return _case_path(drive_c(prefix), _USER_PARTS)


def _match_child(parent: Path, name: str) -> Path:
    direct = parent / name
    if direct.exists() or direct.is_symlink():
        return direct
    try:
        children = sorted(parent.iterdir())
    except OSError:
        return direct
    folded = name.casefold()
    for wanted in (folded, _ALIASES.get(folded, "").casefold()):
        if not wanted:
            continue
        for child in children:
            if child.name.casefold() == wanted:
                return child
    return direct


def _case_path(root: Path, parts: Iterable[str]) -> Path:
    current = root
    for part in parts:
        if part and part != ".":
            current = _match_child(current, part)
    return current


def _windows_parts(rest: str, entry: str) -> list[str]:
    parts = [part for part in re.split(r"[\\/]+", rest) if part and part != "."]
    if ".." in parts:
        raise ValueError(f"Save paths cannot contain '..': {entry}")
    return parts


def resolve_save_path(entry: str, prefix: Path) -> Path:
    """Map a configured save path to a host path.

    Windows-style paths resolve inside ``prefix/pfx/drive_c`` and match existing
    directory names case-insensitively, since Wine preserves case but Windows
    programs do not care about it.
    """
    text = entry.strip() if isinstance(entry, str) else ""
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1].strip()
    if not text:
        raise ValueError("The save path is empty.")
    match = _VARIABLE_PATTERN.match(text)
    if match:
        name = match["name"].upper()
        if match["low"]:
            if name != "LOCALAPPDATA":
                raise ValueError(f"Unsupported save path variable: {entry}")
            name = "LOCALAPPDATALOW"
        base = _VARIABLES.get(name)
        if base is None:
            raise ValueError(
                f"Unsupported variable %{match['name']}% in save path: {entry}"
            )
        rest = _windows_parts(text[match.end() :], entry)
        return _case_path(drive_c(prefix), (*base, *rest))
    match = _DRIVE_PATTERN.match(text)
    if match:
        rest = _windows_parts(text[match.end() :], entry)
        letter = match["letter"].lower()
        if letter == "c":
            return _case_path(drive_c(prefix), rest)
        mapping = Path(prefix) / "pfx" / "dosdevices" / f"{letter}:"
        if not mapping.exists():
            raise ValueError(
                f"Drive {letter.upper()}: is not mapped in this prefix: {entry}"
            )
        return _case_path(mapping.resolve(), rest)
    if text.startswith("~"):
        return Path(text).expanduser()
    path = Path(text)
    if path.is_absolute():
        return path
    raise ValueError(
        "Use a full host path or a Windows path such as %APPDATA%\\Game: " f"{entry}"
    )


def portable_save_path(path: Path, prefix: Path) -> str:
    """Return the %VAR% form of a host path inside the prefix, else the host path."""
    host = Path(path).expanduser()
    resolved = host.resolve(strict=False)
    drive = drive_c(prefix).resolve(strict=False)
    try:
        parts = resolved.relative_to(drive).parts
    except ValueError:
        return str(host)
    folded = tuple(part.casefold() for part in parts)
    for name, base in sorted(_VARIABLES.items(), key=lambda item: -len(item[1])):
        if folded[: len(base)] == tuple(part.casefold() for part in base):
            label = "%LOCALAPPDATA%Low" if name == "LOCALAPPDATALOW" else f"%{name}%"
            return "\\".join((label, *parts[len(base) :]))
    return "C:\\" + "\\".join(parts)


def check_save_path(path: Path, prefix: Path) -> None:
    """Refuse paths that would back up far more than a game's saves.

    Rejects ``/``, the user's home, the prefix, ``pfx``, ``drive_c``,
    ``drive_c/users``, the ``steamuser`` profile, any directory containing one of
    those, and anything overlapping the backup storage itself.
    """
    real = Path(path).expanduser().resolve(strict=False)
    prefix_real = Path(prefix).expanduser().resolve(strict=False)
    drive = drive_c(prefix).resolve(strict=False)
    protected = (
        (Path("/"), "the root directory"),
        (Path.home().resolve(strict=False), "your home directory"),
        (prefix_real, "the whole prefix"),
        (prefix_real / "pfx", "the whole Wine prefix"),
        (drive, "the whole C: drive"),
        (drive / "users", "the Windows users directory"),
        (user_dir(prefix).resolve(strict=False), "the whole Windows user profile"),
    )
    for protected_path, description in protected:
        if real == protected_path or protected_path.is_relative_to(real):
            raise ValueError(
                f"Refusing to back up {real}: it contains {description}. "
                "Choose the game's save folder instead."
            )
    storage = backup_root().resolve(strict=False)
    if real.is_relative_to(storage) or storage.is_relative_to(real):
        raise ValueError(
            f"Refusing to back up {real}: it overlaps the save backup storage."
        )


# Suggestions ---------------------------------------------------------------


def _name_key(value: str) -> tuple[str, frozenset[str]]:
    text = unicodedata.normalize("NFKD", value)
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("&", " and ")
    tokens = re.findall(r"[a-z0-9]+", text)
    meaningful = [token for token in tokens if token not in _STOP_WORDS] or tokens
    return "".join(meaningful), frozenset(meaningful)


def _name_score(names: Iterable[str], hints: list[tuple[str, frozenset[str]]]) -> float:
    best = 0.0
    for name in names:
        compact, tokens = _name_key(name)
        if not compact:
            continue
        for hint_compact, hint_tokens in hints:
            if compact == hint_compact:
                score = 1.0
            elif min(len(compact), len(hint_compact)) >= 4 and (
                compact in hint_compact or hint_compact in compact
            ):
                score = 0.75
            else:
                overlap = tokens & hint_tokens
                score = (
                    0.6 * len(overlap) / len(tokens | hint_tokens) if overlap else 0.0
                )
            best = max(best, score)
    return best


def _is_noise(name: str) -> bool:
    folded = name.casefold()
    return (
        folded in _SKIP_NAMES
        or folded.startswith(_SKIP_PREFIXES)
        or folded.endswith(_SKIP_SUFFIXES)
    )


def _scan_summary(path: Path, limit: int = 2000) -> tuple[bool, float]:
    """Return whether a directory holds files and its newest mtime (bounded)."""
    newest = 0.0
    has_files = False
    seen = 0
    for root, directories, files in os.walk(path):
        directories[:] = [name for name in directories if not _is_noise(name)]
        for name in files:
            seen += 1
            try:
                info = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                has_files = True
                newest = max(newest, info.st_mtime)
            if seen >= limit:
                return has_files, newest
    return has_files, newest


def _child_directories(path: Path) -> list[Path]:
    try:
        return sorted(
            child
            for child in path.iterdir()
            if child.is_dir() and not child.is_symlink() and not _is_noise(child.name)
        )
    except OSError:
        return []


def suggest_save_paths(
    prefix: Path, game_name: str, install_dir: Path | None = None, limit: int = 5
) -> list[str]:
    """Suggest likely save folders inside the prefix as portable %VAR% strings.

    Folders whose names match the game rank first; other folders that hold files
    fill the remaining places, newest first. Wine, Microsoft, cache, and media
    folders are skipped.
    """
    user = user_dir(prefix)
    if not user.is_dir():
        return []
    hints = [
        _name_key(name)
        for name in (game_name, install_dir.name if install_dir else "")
        if name and _name_key(name)[0]
    ]
    documents = _match_child(user, "Documents")
    my_games = _match_child(documents, "My Games")
    appdata = _match_child(user, "AppData")
    candidates: list[tuple[Path, tuple[str, ...]]] = []
    for root in (
        my_games,
        documents,
        _match_child(user, "Saved Games"),
        _match_child(appdata, "Roaming"),
        _match_child(appdata, "Local"),
    ):
        candidates.extend((child, (child.name,)) for child in _child_directories(root))
    for publisher in _child_directories(_match_child(appdata, "LocalLow")):
        for child in _child_directories(publisher):
            candidates.append((child, (child.name, f"{publisher.name} {child.name}")))
    now = time.time()
    ranked: list[tuple[bool, float, str]] = []
    seen: set[Path] = set()
    for path, names in candidates:
        if path in seen:
            continue
        seen.add(path)
        has_files, newest = _scan_summary(path)
        if not has_files:
            continue
        name_score = _name_score(names, hints) if hints else 0.0
        age_days = max(0.0, now - newest) / 86400
        recency = 1 / (1 + age_days / 7)
        ranked.append(
            (
                name_score > 0,
                name_score + 0.25 * recency,
                portable_save_path(path, prefix),
            )
        )
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [entry for _, _, entry in ranked[: max(0, limit)]]


# Storage -------------------------------------------------------------------


def backup_root() -> Path:
    value = os.environ.get("XDG_DATA_HOME", "")
    if value and Path(value).is_absolute():
        data_home = Path(value)
    else:
        data_home = Path.home() / ".local" / "share"
    return data_home / "proton-launcher" / "save-backups"


def game_backup_key(game_key: str) -> str:
    """Return a filesystem-safe, stable directory name for a game key."""
    digest = hashlib.sha256(game_key.encode("utf-8")).hexdigest()[:12]
    parts = game_key.split(":")
    label = f"{parts[0]}-{parts[-1]}" if len(parts) > 1 else parts[0]
    slug = re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-").lower()[:40]
    return f"{slug}-{digest}" if slug else digest


def backup_directory(game_key: str) -> Path:
    return backup_root() / game_backup_key(game_key)


def format_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def _folder_name(entry: str) -> str:
    digest = hashlib.sha256(entry.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", entry).strip("-.")[-48:].strip("-.")
    return f"{slug}-{digest}" if slug else digest


def _collect_sources(
    paths: Iterable[str], prefix: Path, size_limit: int
) -> list[_Source]:
    sources: list[_Source] = []
    total = 0

    def add_bytes(source: _Source, amount: int) -> None:
        nonlocal total
        source.total_bytes += amount
        total += amount
        if total > size_limit:
            raise ValueError(
                f"The save paths hold more than {format_size(size_limit)}, the "
                f"backup size limit. Check that {source.entry} points to the "
                "game's save folder and not a whole drive or profile."
            )

    for entry in paths:
        real = resolve_save_path(entry, prefix).resolve(strict=False)
        check_save_path(real, prefix)
        if not real.exists():
            continue
        if any(source.path == real for source in sources):
            continue
        for source in sources:
            if real.is_relative_to(source.path) or source.path.is_relative_to(real):
                raise ValueError(
                    f"Save paths overlap: {source.entry} and {entry}. Remove one."
                )
        folder = _folder_name(entry)
        if real.is_file():
            source = _Source(entry, folder, real, "file")
            info = real.stat()
            source.files.append(
                (f"{folder}/{real.name}", real, info.st_size, info.st_mtime_ns)
            )
            add_bytes(source, info.st_size)
            sources.append(source)
            continue
        if not real.is_dir():
            continue
        source = _Source(entry, folder, real, "dir")
        source.directories.append((f"{folder}/", real))
        for root, directories, files in os.walk(real):
            root_path = Path(root)
            relative_root = root_path.relative_to(real).as_posix()
            base = folder if relative_root == "." else f"{folder}/{relative_root}"
            kept: list[str] = []
            for name in sorted(directories):
                child = root_path / name
                if child.is_symlink():
                    continue
                kept.append(name)
                source.directories.append((f"{base}/{name}/", child))
            directories[:] = kept
            for name in sorted(files):
                child = root_path / name
                try:
                    info = child.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                source.files.append(
                    (f"{base}/{name}", child, info.st_size, info.st_mtime_ns)
                )
                add_bytes(source, info.st_size)
        sources.append(source)
    return sources


def _stat_hash(sources: list[_Source]) -> str:
    digest = hashlib.sha256()
    for source in sources:
        digest.update(f"{source.kind}\0{source.folder}\n".encode())
        for name, _ in source.directories:
            digest.update(f"d\0{name}\n".encode())
        for name, _, size, mtime in source.files:
            digest.update(f"f\0{name}\0{size}\0{mtime}\n".encode())
    return digest.hexdigest()


def _write_sources(
    archive: zipfile.ZipFile, sources: list[_Source]
) -> tuple[str, int, int, list[dict[str, Any]]]:
    content = hashlib.sha256()
    file_count = 0
    total_bytes = 0
    entries: list[dict[str, Any]] = []
    for source in sources:
        content.update(f"{source.kind}\0{source.folder}\n".encode())
        source_files = 0
        source_bytes = 0
        for name, path in source.directories:
            try:
                info = zipfile.ZipInfo.from_file(path, name, strict_timestamps=False)
            except OSError:
                continue
            archive.writestr(info, b"")
            content.update(f"d\0{name}\n".encode())
        for name, path, _, _ in source.files:
            try:
                info = zipfile.ZipInfo.from_file(path, name, strict_timestamps=False)
                handle = path.open("rb")
            except FileNotFoundError:
                continue
            info.compress_type = zipfile.ZIP_DEFLATED
            file_digest = hashlib.sha256()
            size = 0
            with handle, archive.open(info, "w", force_zip64=True) as output:
                while chunk := handle.read(_CHUNK):
                    file_digest.update(chunk)
                    output.write(chunk)
                    size += len(chunk)
            content.update(f"f\0{name}\0{size}\0{file_digest.hexdigest()}\n".encode())
            source_files += 1
            source_bytes += size
        file_count += source_files
        total_bytes += source_bytes
        entries.append(
            {
                "entry": source.entry,
                "folder": source.folder,
                "kind": source.kind,
                "source": str(source.path),
                "file_count": source_files,
                "total_bytes": source_bytes,
            }
        )
    return content.hexdigest(), file_count, total_bytes, entries


def _backup_path(directory: Path, created: datetime, reason: str) -> Path:
    stamp = created.strftime(_STAMP_FORMAT)
    candidate = directory / f"{stamp}-{reason}.zip"
    serial = 2
    while candidate.exists():
        candidate = directory / f"{stamp}-{reason}-{serial}.zip"
        serial += 1
    return candidate


def _read_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"The backup has no readable manifest: {error}") from error
    if not isinstance(manifest, dict) or not isinstance(manifest.get("entries"), list):
        raise ValueError("The backup manifest is not valid.")
    return manifest


def _read_info(path: Path) -> BackupInfo | None:
    match = _NAME_PATTERN.match(path.name)
    if not match:
        return None
    try:
        created = datetime.strptime(match["stamp"], _STAMP_FORMAT).replace(
            tzinfo=timezone.utc
        )
        archive_bytes = path.stat().st_size
    except (OSError, ValueError):
        return None
    manifest: dict[str, Any] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = _read_manifest(archive)
    except (OSError, ValueError, zipfile.BadZipFile):
        pass

    def number(key: str) -> int:
        value = manifest.get(key, 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    entries = tuple(
        item["entry"]
        for item in manifest.get("entries", [])
        if isinstance(item, dict) and isinstance(item.get("entry"), str)
    )
    return BackupInfo(
        path,
        created,
        match["reason"],
        number("file_count"),
        number("total_bytes"),
        archive_bytes,
        entries,
        str(manifest.get("content_hash", "")),
        str(manifest.get("stat_hash", "")),
    )


def list_backups(game_key: str) -> list[BackupInfo]:
    """Return the game's backups, newest first."""
    directory = backup_directory(game_key)
    try:
        paths = list(directory.glob("*.zip"))
    except OSError:
        return []
    backups = [info for path in paths if (info := _read_info(path)) is not None]
    backups.sort(key=lambda info: (info.created, info.name), reverse=True)
    return backups


def prune_backups(game_key: str, keep: int, protect: Iterable[Path] = ()) -> list[Path]:
    """Delete old backups beyond ``keep`` and return the deleted paths.

    Automatic backups go first. Manual backups are deleted only while the manual
    backups alone exceed ``keep``. Paths in ``protect`` are never deleted.
    """
    keep = max(1, keep)
    backups = list_backups(game_key)
    excess = len(backups) - keep
    if excess <= 0:
        return []
    protected = {Path(path) for path in protect}
    oldest_first = [info for info in reversed(backups) if info.path not in protected]
    automatic = [info for info in oldest_first if not info.is_manual]
    manual = [info for info in oldest_first if info.is_manual]
    manual_excess = max(0, sum(info.is_manual for info in backups) - keep)
    victims = automatic[:excess]
    remaining = excess - len(victims)
    if remaining > 0:
        victims.extend(manual[: min(remaining, manual_excess)])
    deleted: list[Path] = []
    for info in victims:
        try:
            info.path.unlink()
        except FileNotFoundError:
            continue
        deleted.append(info.path)
    return deleted


def has_save_data(settings: dict[str, Any], prefix: Path) -> bool:
    """Return whether any configured save path currently exists."""
    for entry in normalize_backup_settings(settings)["paths"]:
        try:
            if resolve_save_path(entry, prefix).exists():
                return True
        except ValueError:
            continue
    return False


def _create_backup(
    game_key: str,
    paths: list[str],
    prefix: Path,
    reason: str,
    keep: int,
    size_limit: int,
    protect: Iterable[Path] = (),
) -> BackupInfo | None:
    if reason not in REASONS:
        raise ValueError(f"Unknown backup reason: {reason}")
    sources = _collect_sources(paths, prefix, size_limit)
    if not any(source.files for source in sources):
        return None
    directory = backup_directory(game_key)
    directory.mkdir(parents=True, exist_ok=True)
    existing = list_backups(game_key)
    latest = existing[0] if existing else None
    stat_hash = _stat_hash(sources)
    if latest is not None and latest.stat_hash == stat_hash:
        return None
    created = datetime.now(timezone.utc)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".backup-", suffix=".tmp", dir=directory
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            with zipfile.ZipFile(
                handle, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False
            ) as archive:
                content_hash, file_count, total_bytes, entries = _write_sources(
                    archive, sources
                )
                manifest = {
                    "format": FORMAT_VERSION,
                    "app_version": __version__,
                    "game_key": game_key,
                    "created": created.isoformat(),
                    "reason": reason,
                    "entries": entries,
                    "file_count": file_count,
                    "total_bytes": total_bytes,
                    "content_hash": content_hash,
                    "stat_hash": stat_hash,
                }
                archive.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        if file_count == 0 or (
            latest is not None and latest.content_hash == content_hash
        ):
            temp_path.unlink(missing_ok=True)
            return None
        target = _backup_path(directory, created, reason)
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    info = _read_info(target)
    prune_backups(game_key, keep, (target, *protect))
    return info


def create_backup(
    game_key: str,
    settings: dict[str, Any],
    prefix: Path,
    reason: str,
    *,
    size_limit: int = DEFAULT_SIZE_LIMIT,
) -> BackupInfo | None:
    """Back up the configured save paths.

    Returns ``None`` without writing anything when no configured path holds
    files or when the saves match the latest backup. Raises ``ValueError`` for
    bad, dangerous, overlapping, or oversized paths and ``OSError`` for I/O
    failures.
    """
    settings = normalize_backup_settings(settings)
    return _create_backup(
        game_key, settings["paths"], prefix, reason, settings["keep"], size_limit
    )


def backup_before_launch(
    game_key: str,
    settings: dict[str, Any],
    prefix: Path,
    *,
    size_limit: int = DEFAULT_SIZE_LIMIT,
) -> BackupInfo | None:
    """Run the before-launch backup if the settings enable it."""
    settings = normalize_backup_settings(settings)
    if not settings["backup_before_launch"] or not settings["paths"]:
        return None
    return create_backup(
        game_key, settings, prefix, "before-launch", size_limit=size_limit
    )


def _owned_backup(game_key: str, backup: BackupInfo | Path) -> Path:
    path = backup.path if isinstance(backup, BackupInfo) else Path(backup)
    directory = backup_directory(game_key).resolve(strict=False)
    if path.resolve(strict=False).parent != directory or not _NAME_PATTERN.match(
        path.name
    ):
        raise ValueError(f"{path.name} is not a save backup of this game.")
    if not path.is_file():
        raise ValueError(f"The backup {path.name} no longer exists.")
    return path


def delete_backup(game_key: str, backup: BackupInfo | Path) -> None:
    _owned_backup(game_key, backup).unlink()


# Restore -------------------------------------------------------------------


def _member_path(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    trimmed = name.rstrip("/")
    parts = trimmed.split("/")
    if (
        not trimmed
        or name.startswith("/")
        or "\0" in name
        or re.match(r"^[A-Za-z]:", name)
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ValueError(f"The backup contains an unsafe file name: {name!r}")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise ValueError(f"The backup contains a symbolic link: {name!r}")
    if info.flag_bits & 0x1:
        raise ValueError(f"The backup contains an encrypted file: {name!r}")
    return PurePosixPath(trimmed)


def _restore_plan(
    archive: zipfile.ZipFile, prefix: Path, size_limit: int
) -> list[_RestoreItem]:
    manifest = _read_manifest(archive)
    entries: dict[str, tuple[str, str]] = {}
    for item in manifest["entries"]:
        if not isinstance(item, dict):
            raise ValueError("The backup manifest is not valid.")
        entry, folder, kind = item.get("entry"), item.get("folder"), item.get("kind")
        if (
            not isinstance(entry, str)
            or not isinstance(folder, str)
            or not _FOLDER_PATTERN.match(folder)
            or folder in (".", "..")
            or folder == MANIFEST_NAME
            or kind not in ("dir", "file")
            or folder in entries
        ):
            raise ValueError("The backup manifest is not valid.")
        entries[folder] = (entry, kind)
    members: dict[str, list[tuple[zipfile.ZipInfo, PurePosixPath]]] = {
        folder: [] for folder in entries
    }
    total = 0
    for info in archive.infolist():
        if info.filename == MANIFEST_NAME:
            continue
        path = _member_path(info)
        folder = path.parts[0]
        if folder not in entries:
            raise ValueError(f"The backup contains an unexpected file: {path}")
        relative = PurePosixPath(*path.parts[1:]) if len(path.parts) > 1 else None
        entry, kind = entries[folder]
        if (
            kind == "file"
            and relative is not None
            and (len(relative.parts) != 1 or info.is_dir())
        ):
            raise ValueError(f"The backup contains an unexpected file: {path}")
        total += info.file_size
        if total > size_limit:
            raise ValueError(
                f"The backup expands to more than {format_size(size_limit)}, the "
                "backup size limit."
            )
        if relative is not None:
            members[folder].append((info, relative))
    plan: list[_RestoreItem] = []
    for folder, (entry, kind) in entries.items():
        if kind == "file" and len(members[folder]) != 1:
            raise ValueError(f"The backup of {entry} is incomplete.")
        target = resolve_save_path(entry, prefix).resolve(strict=False)
        check_save_path(target, prefix)
        plan.append(_RestoreItem(entry, folder, kind, target, tuple(members[folder])))
    for index, item in enumerate(plan):
        for other in plan[index + 1 :]:
            if item.target.is_relative_to(other.target) or other.target.is_relative_to(
                item.target
            ):
                raise ValueError(
                    f"The backup entries {item.entry} and {other.entry} overlap."
                )
    return plan


def _extract(archive: zipfile.ZipFile, info: zipfile.ZipInfo, destination: Path):
    if info.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(info) as source, destination.open("wb") as output:
        shutil.copyfileobj(source, output, _CHUNK)
    try:
        mtime = time.mktime((*info.date_time, 0, 0, -1))
        os.utime(destination, (mtime, mtime))
    except (OverflowError, ValueError, OSError):
        pass


# Indirection so tests can simulate a failed swap.
_rename = os.rename


def _apply_restore(archive: zipfile.ZipFile, plan: list[_RestoreItem]) -> None:
    staged: list[tuple[_RestoreItem, Path]] = []
    keep_staging = False
    try:
        for item in plan:
            parent = item.target.parent
            parent.mkdir(parents=True, exist_ok=True)
            staging = Path(
                tempfile.mkdtemp(
                    prefix=f".{item.target.name[:40]}.restore-", dir=parent
                )
            )
            staged.append((item, staging))
            new = staging / "new"
            if item.kind == "dir":
                new.mkdir()
                for info, relative in item.members:
                    _extract(archive, info, new.joinpath(*relative.parts))
            else:
                info, _ = item.members[0]
                _extract(archive, info, new)
        moves: list[tuple[Path, Path]] = []
        try:
            for item, staging in staged:
                if item.target.exists() or item.target.is_symlink():
                    _rename(item.target, staging / "old")
                    moves.append((item.target, staging / "old"))
                _rename(staging / "new", item.target)
                moves.append((staging / "new", item.target))
        except BaseException as error:
            failed: list[str] = []
            for source, destination in reversed(moves):
                try:
                    _rename(destination, source)
                except OSError:
                    failed.append(str(source))
            if failed:
                keep_staging = True
                raise OSError(
                    f"Restoring the saves failed ({error}) and these paths could "
                    "not be put back: " + ", ".join(failed) + ". The previous "
                    "saves are kept in the hidden .restore- folders next to them."
                ) from error
            raise
    finally:
        if not keep_staging:
            for _, staging in staged:
                shutil.rmtree(staging, ignore_errors=True)


def restore_backup(
    game_key: str,
    backup: BackupInfo | Path,
    settings: dict[str, Any],
    prefix: Path,
    *,
    size_limit: int = DEFAULT_SIZE_LIMIT,
) -> BackupInfo | None:
    """Replace the saved paths with the backup's contents.

    The archive is validated first. Then the current contents of the paths the
    backup covers are saved as a ``before-restore`` backup, which is returned
    (``None`` when there was nothing to save or it matched the latest backup).
    Each path is extracted next to its target and swapped in. If any swap fails,
    every path already swapped is put back.
    """
    path = _owned_backup(game_key, backup)
    settings = normalize_backup_settings(settings)
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as error:
        raise ValueError(f"The backup {path.name} is damaged: {error}") from error
    with archive:
        plan = _restore_plan(archive, prefix, size_limit)
        if not plan:
            raise ValueError(f"The backup {path.name} contains no saves.")
        snapshot = _create_backup(
            game_key,
            [item.entry for item in plan],
            prefix,
            "before-restore",
            settings["keep"],
            size_limit,
            protect=(path,),
        )
        try:
            _apply_restore(archive, plan)
        except zipfile.BadZipFile as error:
            raise ValueError(f"The backup {path.name} is damaged: {error}") from error
    return snapshot
