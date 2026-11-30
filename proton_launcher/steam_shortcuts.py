# SPDX-License-Identifier: GPL-3.0-only
"""Add games to Steam as non-Steam shortcuts that run Proton Launcher.

Each Steam user keeps its shortcuts in the binary KeyValues file
``userdata/<account ID>/config/shortcuts.vdf``. Steam loads it at start and
writes it back while running, so every change here refuses to run while
Steam is up. Before a write the old file is copied next to it (the newest
``BACKUPS_KEPT`` copies are kept); the new file is written to a temporary
file, synced and renamed into place, then read back and compared.

Shortcuts this module writes carry the ``Proton Launcher`` tag and run the
launcher with ``--launch <game> --profile <profile ID>``. Steam discovery
(steam.py) skips them so they do not show up as separate games, and Remove
from Steam only ever removes them. The shortcut ID is Steam's own scheme for
shortcuts: ``crc32(exe + name) | 0x80000000``; artwork goes into the user's
``config/grid`` folder under that ID.

Steam's Proton compatibility tool must not be forced on these shortcuts, as
the launcher is a Linux program; a leftover mapping for the ID in
``config/config.vdf`` is removed.
"""

from __future__ import annotations

import io
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import vdf

from . import resources
from .custom_artwork import image_type
from .steam_accounts import _get, _load_vdf, _nested, steam_is_running
from .vdf_edit import VDF_TOKEN, atomic_write_group

LAUNCHER_TAG = "Proton Launcher"
BACKUPS_KEPT = 5
BACKUP_PREFIX = "shortcuts.vdf.proton-launcher-"
STEAM_ID64_BASE = 76561197960265728
# Steam's grid file name for each artwork kind; Steam reads .png and .jpg.
GRID_NAMES = {
    "capsule": "{id}p",
    "header": "{id}",
    "hero": "{id}_hero",
    "logo": "{id}_logo",
    "icon": "{id}_icon",
}
SAFE_ARGUMENT = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")


class ShortcutError(ValueError):
    pass


class SteamRunningError(ShortcutError):
    pass


@dataclass(frozen=True, slots=True)
class SteamUser:
    steam_root: Path
    account_id: str
    persona_name: str = ""
    account_name: str = ""

    @property
    def config_dir(self) -> Path:
        return self.steam_root / "userdata" / self.account_id / "config"

    @property
    def shortcuts_path(self) -> Path:
        return self.config_dir / "shortcuts.vdf"

    @property
    def grid_dir(self) -> Path:
        return self.config_dir / "grid"

    @property
    def label(self) -> str:
        name = self.persona_name or self.account_name or f"Account {self.account_id}"
        if self.account_name and self.account_name != name:
            name += f" ({self.account_name})"
        return name


@dataclass(frozen=True, slots=True)
class ShortcutSpec:
    app_name: str
    exe: str
    start_dir: str
    launch_options: str
    reference: str
    profile_id: str


@dataclass(frozen=True, slots=True)
class LauncherShortcut:
    app_id: int
    name: str
    reference: str
    profile_id: str


@dataclass(frozen=True, slots=True)
class ShortcutResult:
    app_id: int
    created: bool
    path: Path
    backup: Path | None
    images: dict[str, Path]
    cleared_compat_tool: str = ""


# Steam IDs and users ---------------------------------------------------------


def shortcut_app_id(exe: str, app_name: str) -> int:
    """The 32-bit ID Steam gives a shortcut: CRC-32 of exe + name, top bit set."""
    return (zlib.crc32((exe + app_name).encode("utf-8")) | 0x80000000) & 0xFFFFFFFF


def rungameid(app_id: int) -> int:
    """The 64-bit ID ``steam://rungameid/`` takes for a shortcut."""
    return ((app_id & 0xFFFFFFFF) << 32) | 0x02000000


def _signed(value: int) -> int:
    return struct.unpack("<i", struct.pack("<I", value & 0xFFFFFFFF))[0]


def steam_users(steam_root: Path) -> list[SteamUser]:
    """Steam accounts that have a ``userdata`` folder under ``steam_root``."""
    names: dict[str, tuple[str, str]] = {}
    try:
        users = _nested(_load_vdf(steam_root / "config" / "loginusers.vdf"), "users")
    except ValueError:
        users = None
    if isinstance(users, dict):
        for steam_id, value in users.items():
            if str(steam_id).isdigit() and isinstance(value, dict):
                account = int(steam_id) - STEAM_ID64_BASE
                names[str(account)] = (
                    str(_get(value, "PersonaName", "")),
                    str(_get(value, "AccountName", "")),
                )
    try:
        folders = sorted((steam_root / "userdata").iterdir())
    except OSError:
        return []
    result: list[SteamUser] = []
    for folder in folders:
        if not folder.name.isdigit() or folder.name == "0":
            continue
        if not (folder / "config").is_dir():
            continue
        persona, account = names.get(folder.name, ("", ""))
        result.append(SteamUser(steam_root, folder.name, persona, account))
    return result


# The launcher command ----------------------------------------------------------


def launcher_command() -> list[str]:
    """How Steam should start Proton Launcher.

    A ``proton-launcher`` console script next to the running interpreter (a
    virtual environment's ``bin`` with the package installed) comes first: its
    absolute path works without activating the environment, because the
    script's shebang names the interpreter. Otherwise this copy's own command
    is used: ``run.sh`` in a source checkout, the installed console script, or
    ``python -m proton_launcher`` (resources.launcher_command).
    """
    script = Path(sys.executable).parent / resources.CONSOLE_SCRIPT
    if script.is_file() and os.access(script, os.X_OK):
        return [str(script.absolute())]
    return resources.launcher_command()


def _quote_option(value: str) -> str:
    if SAFE_ARGUMENT.match(value):
        return value
    escaped = value
    for character in ("\\", '"', "$", "`"):
        escaped = escaped.replace(character, "\\" + character)
    return f'"{escaped}"'


def build_spec(
    app_name: str,
    reference: str,
    profile_id: str,
    command: list[str] | None = None,
) -> ShortcutSpec:
    command = command or launcher_command()
    exe = command[0]
    arguments = [*command[1:], "--launch", reference, "--profile", profile_id]
    # run.sh and "python -m proton_launcher" in a checkout start there.
    start_dir = (
        resources.CHECKOUT_ROOT
        if Path(exe).name == "run.sh"
        or (len(command) > 1 and resources.running_from_checkout())
        else Path(exe).parent
    )
    return ShortcutSpec(
        app_name=app_name,
        exe=exe,
        start_dir=str(start_dir.absolute()),
        launch_options=" ".join(_quote_option(item) for item in arguments),
        reference=reference,
        profile_id=profile_id,
    )


def shortcut_name(game_name: str, profile_name: str) -> str:
    if not profile_name or profile_name == "Default":
        return game_name
    return f"{game_name} ({profile_name})"


# Reading shortcuts -------------------------------------------------------------


def _field(entry: Mapping[str, Any], name: str, default: Any = "") -> Any:
    """Steam reads KeyValues keys without regard to case."""
    return _get(entry, name, default)


def _set_field(entry: dict[str, Any], name: str, value: Any) -> None:
    existing = next(
        (key for key in entry if str(key).casefold() == name.casefold()), name
    )
    entry[existing] = value


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value


def _launch_arguments(options: str) -> tuple[str, str]:
    """The ``--launch`` and ``--profile`` values in a LaunchOptions string."""
    try:
        tokens = shlex.split(options)
    except ValueError:
        tokens = options.split()
    values = {"--launch": "", "--profile": ""}
    for index, token in enumerate(tokens):
        for flag in values:
            if token == flag and index + 1 < len(tokens):
                values[flag] = tokens[index + 1]
            elif token.startswith(flag + "="):
                values[flag] = token.split("=", 1)[1]
    return values["--launch"], values["--profile"]


def _tags(entry: Mapping[str, Any]) -> list[str]:
    tags = _field(entry, "tags", {})
    if not isinstance(tags, Mapping):
        return []
    return [str(value) for value in tags.values()]


def is_launcher_shortcut(entry: Any) -> bool:
    """Whether a shortcuts.vdf entry runs Proton Launcher to launch a game."""
    if not isinstance(entry, Mapping):
        return False
    if LAUNCHER_TAG in _tags(entry):
        return True
    options = str(_field(entry, "LaunchOptions", ""))
    if "--launch" not in options:
        return False
    exe = _unquote(str(_field(entry, "Exe", "")))
    if Path(exe).name == "proton-launcher" or "proton_launcher" in options:
        return True
    try:
        current = launcher_command()[0]
    except Exception:  # noqa: BLE001 - discovery must not fail here
        current = ""
    if exe and exe == current:
        return True
    return (
        Path(exe).name == "run.sh" and (Path(exe).parent / "proton_launcher").is_dir()
    )


def load_shortcuts(path: Path) -> dict[str, Any]:
    """Parse a shortcuts.vdf; a missing file is an empty document."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {"shortcuts": {}}
    except OSError as error:
        raise ShortcutError(f"Could not read {path}: {error}") from error
    if not data:
        return {"shortcuts": {}}
    try:
        document = vdf.binary_load(io.BytesIO(data))
    except (SyntaxError, TypeError, ValueError, struct.error) as error:
        raise ShortcutError(f"{path} is not a valid shortcuts file: {error}") from error
    if not isinstance(document, dict):
        raise ShortcutError(f"{path} is not a valid shortcuts file")
    shortcuts = _field(document, "shortcuts", None)
    if shortcuts is None:
        document["shortcuts"] = {}
    elif not isinstance(shortcuts, dict):
        raise ShortcutError(f"{path} has no list of shortcuts")
    return document


def _shortcut_map(document: dict[str, Any]) -> dict[str, Any]:
    key = next(
        (name for name in document if str(name).casefold() == "shortcuts"),
        "shortcuts",
    )
    return document.setdefault(key, {})


def _entry_app_id(entry: Mapping[str, Any]) -> int | None:
    try:
        return int(_field(entry, "appid", None)) & 0xFFFFFFFF
    except TypeError, ValueError:
        return None


def launcher_shortcuts(user: SteamUser) -> list[LauncherShortcut]:
    document = load_shortcuts(user.shortcuts_path)
    result: list[LauncherShortcut] = []
    for entry in _shortcut_map(document).values():
        if not is_launcher_shortcut(entry):
            continue
        app_id = _entry_app_id(entry)
        if app_id is None:
            continue
        reference, profile = _launch_arguments(str(_field(entry, "LaunchOptions")))
        result.append(
            LauncherShortcut(app_id, str(_field(entry, "AppName")), reference, profile)
        )
    return result


# Writing -----------------------------------------------------------------------


def _renumbered(entries: Iterable[Any]) -> dict[str, Any]:
    return {str(index): entry for index, entry in enumerate(entries)}


def _fsync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write ``data`` to a synced temporary file and rename it over ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o7777
    except OSError:
        pass
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise
    _fsync_directory(path.parent)


def backups(path: Path) -> list[Path]:
    """Backups made before earlier writes, oldest first."""
    try:
        return sorted(path.parent.glob(f"{BACKUP_PREFIX}*.bak"))
    except OSError:
        return []


def _back_up(path: Path, keep: int = BACKUPS_KEPT) -> Path | None:
    if not path.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target = path.with_name(f"{BACKUP_PREFIX}{stamp}-{time.time_ns() % 10**9:09d}.bak")
    shutil.copy2(path, target)
    for old in backups(path)[:-keep]:
        old.unlink(missing_ok=True)
    return target


def save_shortcuts(path: Path, document: dict[str, Any]) -> Path | None:
    """Back up, atomically write and verify a shortcuts document."""
    try:
        data = vdf.binary_dumps(document)
    except (TypeError, ValueError, struct.error) as error:
        raise ShortcutError(f"Could not encode the shortcuts: {error}") from error
    if vdf.binary_load(io.BytesIO(data)) != document:
        raise ShortcutError("The shortcuts did not survive encoding; nothing changed")
    try:
        backup = _back_up(path)
        write_atomic(path, data)
        written = path.read_bytes()
    except OSError as error:
        raise ShortcutError(f"Could not write {path}: {error}") from error
    if written != data or vdf.binary_load(io.BytesIO(written)) != document:
        if backup is not None:
            write_atomic(path, backup.read_bytes())
        raise ShortcutError(f"{path} did not read back correctly; it was restored")
    return backup


def _ensure_stopped(steam_root: Path, is_running: Callable[[Path], bool]) -> None:
    if is_running(steam_root):
        raise SteamRunningError(
            "Steam is running. It rewrites its shortcuts while it runs, so it has "
            "to be closed before shortcuts can be added or removed."
        )


def _png_from(path: Path) -> bytes | None:
    """Convert an image Steam's grid may not read into PNG bytes."""
    try:
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QImage
    except ImportError:
        return None
    image = QImage(str(path))
    if image.isNull():
        return None
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, "PNG"):
        return None
    return bytes(buffer.data())


def write_grid_images(
    grid_dir: Path, app_id: int, images: Mapping[str, Path]
) -> dict[str, Path]:
    """Copy artwork into Steam's grid folder under the shortcut's ID."""
    written: dict[str, Path] = {}
    for kind, source in images.items():
        pattern = GRID_NAMES.get(kind)
        if pattern is None or source is None:
            continue
        try:
            data = source.read_bytes()
        except OSError:
            continue
        extension = image_type(data[:16])
        if extension not in {"png", "jpg"}:
            converted = _png_from(source)
            if converted is None:
                continue
            data, extension = converted, "png"
        base = pattern.format(id=app_id & 0xFFFFFFFF)
        target = grid_dir / f"{base}.{extension}"
        write_atomic(target, data)
        for other in ("png", "jpg"):
            if other != extension:
                (grid_dir / f"{base}.{other}").unlink(missing_ok=True)
        written[kind] = target
    return written


def remove_grid_images(grid_dir: Path, app_id: int) -> list[Path]:
    removed: list[Path] = []
    for pattern in GRID_NAMES.values():
        base = pattern.format(id=app_id & 0xFFFFFFFF)
        for extension in ("png", "jpg"):
            path = grid_dir / f"{base}.{extension}"
            if path.is_file():
                path.unlink()
                removed.append(path)
    return removed


# Compatibility tool ------------------------------------------------------------

COMPAT_PATH = ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping")


def compat_tool(steam_root: Path, app_id: int) -> str:
    """The compatibility tool Steam forces on ``app_id``, or ""."""
    path = steam_root / "config" / "config.vdf"
    if not path.is_file():
        return ""
    try:
        mapping = _nested(_load_vdf(path), *COMPAT_PATH)
    except ValueError:
        return ""
    entry = _get(mapping, str(app_id & 0xFFFFFFFF))
    if not isinstance(entry, dict):
        return ""
    return str(_get(entry, "name", "")) or "(unnamed)"


def _token_text(token: bytes) -> str:
    value = token[1:-1] if token.startswith(b'"') else token
    return value.decode("utf-8", errors="replace")


def _compat_block_spans(data: bytes, key: str) -> list[tuple[int, int]]:
    """Byte spans of every ``"<key>" { ... }`` block directly in CompatToolMapping."""
    target = tuple(part.casefold() for part in COMPAT_PATH)
    spans: list[tuple[int, int]] = []
    stack: list[tuple[str, int]] = []
    pending: tuple[str, int] | None = None
    position = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    for match in VDF_TOKEN.finditer(data, position):
        token = match.group()
        if token.startswith(b"//") or (token.startswith(b"[") and token.endswith(b"]")):
            continue  # Comments and platform conditions carry no key or value.
        if token == b"{":
            if pending is None:
                raise ValueError("an object has no key")
            stack.append(pending)
            pending = None
        elif token == b"}":
            if pending is not None or not stack:
                raise ValueError("unbalanced braces")
            name, start = stack.pop()
            path = tuple(item.casefold() for item, _ in stack)
            if path == target and name == key:
                spans.append((start, match.end()))
        elif pending is None:
            pending = (_token_text(token), match.start())
        else:
            pending = None
    if stack or pending is not None:
        raise ValueError("the document ends inside an object")
    return spans


def _whole_lines(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a span to its full lines when nothing else shares them."""
    line_start = data.rfind(b"\n", 0, start) + 1
    if not data[line_start:start].strip(b" \t"):
        start = line_start
    line_end = data.find(b"\n", end)
    line_end = len(data) if line_end == -1 else line_end + 1
    if not data[end:line_end].strip():
        end = line_end
    return start, end


def _ordered_pairs(data: bytes) -> list[tuple[str, Any]]:
    """Parse VDF keeping every duplicate key in file order."""
    document = vdf.loads(
        data.decode("utf-8", errors="replace"),
        mapper=vdf.VDFDict,
        merge_duplicate_keys=False,
    )

    def pairs(node: Mapping[str, Any]) -> list[tuple[str, Any]]:
        return [
            (str(name), pairs(value) if isinstance(value, Mapping) else value)
            for name, value in node.items()
        ]

    return pairs(document)


def _without_compat_entry(
    pairs: list[tuple[str, Any]], key: str, path: tuple[str, ...] = ()
) -> tuple[list[tuple[str, Any]], int]:
    target = tuple(part.casefold() for part in COMPAT_PATH)
    kept: list[tuple[str, Any]] = []
    removed = 0
    for name, value in pairs:
        if not isinstance(value, list):
            kept.append((name, value))
            continue
        if path == target and name == key:
            removed += 1
            continue
        value, count = _without_compat_entry(value, key, (*path, name.casefold()))
        kept.append((name, value))
        removed += count
    return kept, removed


def remove_compat_entry(data: bytes, app_id: int) -> tuple[bytes, int]:
    """Cut ``app_id``'s CompatToolMapping blocks out of config.vdf bytes.

    Every other byte is kept, so repeated keys, comments and formatting
    elsewhere survive. The result is checked against a duplicate-preserving
    parse; a ValueError means the edit could not be proven lossless.
    """
    key = str(app_id & 0xFFFFFFFF)
    try:
        before = _ordered_pairs(data)
        spans = _compat_block_spans(data, key)
    except (ValueError, SyntaxError, TypeError) as error:
        raise ValueError(f"could not parse it: {error}") from error
    edited = data
    for start, end in sorted(spans, reverse=True):
        start, end = _whole_lines(edited, start, end)
        edited = edited[:start] + edited[end:]
    expected, removed = _without_compat_entry(before, key)
    if removed != len(spans):
        raise ValueError(
            f"found {len(spans)} mapping blocks but the parser sees {removed}"
        )
    try:
        after = _ordered_pairs(edited)
    except (ValueError, SyntaxError, TypeError) as error:
        raise ValueError(f"the edited file would not parse: {error}") from error
    if after != expected:
        raise ValueError("the edit would change other settings")
    return edited, removed


def clear_compat_tool(steam_root: Path, app_id: int) -> str:
    """Remove a compatibility tool mapping for ``app_id``; return its name."""
    name = compat_tool(steam_root, app_id)
    if not name:
        return ""
    path = steam_root / "config" / "config.vdf"
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ShortcutError(f"Could not read {path}: {error}") from error
    try:
        edited, removed = remove_compat_entry(data, app_id)
    except ValueError as error:
        raise ShortcutError(
            f"Left the {name} compatibility tool forced in {path}: {error}"
        ) from error
    if not removed:
        return ""
    try:
        atomic_write_group({path: edited})
    except OSError as error:
        raise ShortcutError(f"Could not update {path}: {error}") from error
    return name


# Add, update, remove -----------------------------------------------------------


def _new_entry(app_id: int) -> dict[str, Any]:
    # The fields and order a current Steam client writes for a new shortcut.
    return {
        "appid": _signed(app_id),
        "AppName": "",
        "Exe": "",
        "StartDir": "",
        "icon": "",
        "ShortcutPath": "",
        "LaunchOptions": "",
        "IsHidden": 0,
        "AllowDesktopConfig": 1,
        "AllowOverlay": 1,
        "OpenVR": 0,
        "Devkit": 0,
        "DevkitGameID": "",
        "DevkitOverrideAppID": 0,
        "LastPlayTime": 0,
        "FlatpakAppID": "",
        "tags": {},
    }


def add_or_update_shortcut(
    user: SteamUser,
    spec: ShortcutSpec,
    images: Mapping[str, Path] | None = None,
    is_running: Callable[[Path], bool] = steam_is_running,
    same_game: Callable[[str], bool] | None = None,
) -> ShortcutResult:
    """Add the shortcut, or update the one that launches the same game+profile.

    A shortcut with exactly ``spec.reference`` is the same one. Failing that,
    ``same_game`` can accept other references to the game, such as the short
    ``steam:APPID`` that older versions stored, so updating rewrites that
    shortcut with the new reference instead of adding a second one.
    """
    _ensure_stopped(user.steam_root, is_running)
    document = load_shortcuts(user.shortcuts_path)
    shortcuts = _shortcut_map(document)
    entries = list(shortcuts.values())
    launches = [
        (entry, _launch_arguments(str(_field(entry, "LaunchOptions"))))
        for entry in entries
        if is_launcher_shortcut(entry)
    ]
    same_profile = [
        (entry, reference)
        for entry, (reference, profile) in launches
        if profile == spec.profile_id
    ]
    existing = next(
        (entry for entry, reference in same_profile if reference == spec.reference),
        None,
    )
    if existing is None and same_game is not None:
        existing = next(
            (entry for entry, reference in same_profile if same_game(reference)),
            None,
        )
    created = existing is None
    app_id = _entry_app_id(existing) if existing is not None else None
    if app_id is None:
        app_id = shortcut_app_id(f'"{spec.exe}"', spec.app_name)
        if app_id in {_entry_app_id(item) for item in entries}:
            raise ShortcutError(
                f"Another Steam shortcut already uses the ID {app_id}; rename it "
                "in Steam or remove it first"
            )
    if existing is None:
        entry = _new_entry(app_id)
        entries.append(entry)
    else:
        entry = existing
        _set_field(entry, "appid", _signed(app_id))
    _set_field(entry, "AppName", spec.app_name)
    _set_field(entry, "Exe", f'"{spec.exe}"')
    _set_field(entry, "StartDir", f'"{spec.start_dir}"')
    _set_field(entry, "LaunchOptions", spec.launch_options)
    tags = _field(entry, "tags", None)
    if not isinstance(tags, dict):
        tags = {}
        _set_field(entry, "tags", tags)
    if LAUNCHER_TAG not in [str(value) for value in tags.values()]:
        tags[str(len(tags))] = LAUNCHER_TAG
    key = next(name for name in document if str(name).casefold() == "shortcuts")
    document[key] = _renumbered(entries)
    # Artwork first, so the icon path names a file that exists.
    try:
        user.grid_dir.mkdir(parents=True, exist_ok=True)
        written = write_grid_images(user.grid_dir, app_id, images or {})
    except OSError as error:
        raise ShortcutError(f"Could not write Steam artwork: {error}") from error
    if "icon" in written:
        _set_field(entry, "icon", str(written["icon"]))
    backup = save_shortcuts(user.shortcuts_path, document)
    cleared = clear_compat_tool(user.steam_root, app_id)
    return ShortcutResult(
        app_id, created, user.shortcuts_path, backup, written, cleared
    )


def remove_shortcuts(
    user: SteamUser,
    app_ids: Iterable[int],
    is_running: Callable[[Path], bool] = steam_is_running,
) -> list[LauncherShortcut]:
    """Remove launcher-created shortcuts with these IDs and their artwork."""
    wanted = {app_id & 0xFFFFFFFF for app_id in app_ids}
    _ensure_stopped(user.steam_root, is_running)
    document = load_shortcuts(user.shortcuts_path)
    shortcuts = _shortcut_map(document)
    kept: list[Any] = []
    removed: list[LauncherShortcut] = []
    for entry in shortcuts.values():
        app_id = _entry_app_id(entry)
        if app_id in wanted and is_launcher_shortcut(entry):
            reference, profile = _launch_arguments(str(_field(entry, "LaunchOptions")))
            removed.append(
                LauncherShortcut(
                    app_id, str(_field(entry, "AppName")), reference, profile
                )
            )
        else:
            kept.append(entry)
    if not removed:
        return []
    key = next(name for name in document if str(name).casefold() == "shortcuts")
    document[key] = _renumbered(kept)
    save_shortcuts(user.shortcuts_path, document)
    for shortcut in removed:
        try:
            remove_grid_images(user.grid_dir, shortcut.app_id)
        except OSError:
            pass
    return removed


# Closing Steam -----------------------------------------------------------------


def close_steam(
    steam_root: Path,
    executable: list[str],
    timeout: float = 30,
    is_running: Callable[[Path], bool] = steam_is_running,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Ask Steam to shut down (``steam -shutdown``) and wait; True once closed.

    Blocks for up to ``timeout`` seconds; call it off the GUI thread.
    """
    if not is_running(steam_root):
        return True
    shutdown = subprocess.Popen(
        [*executable, "-shutdown"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + timeout
    try:
        while is_running(steam_root) and time.monotonic() < deadline:
            shutdown.poll()
            sleep(0.2)
    finally:
        if shutdown.poll() is None:
            shutdown.terminate()
            try:
                shutdown.wait(timeout=5)
            except subprocess.TimeoutExpired:
                shutdown.kill()
                shutdown.wait()
    return not is_running(steam_root)
