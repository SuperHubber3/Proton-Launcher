# SPDX-License-Identifier: GPL-3.0-only
"""Back up a game's saves when its session ends.

The session worker does the backup itself right after the game exits, so the
saves reach a synced backup folder even when the launcher window is closed.
The launcher only backs up sessions the worker could not finish: sessions
that were stopped, workers that were killed, or a configuration it could not
read. The ``exit_backup`` field of the session record tells them apart:

- ``""``: not applicable (native Linux runtime, older records).
- ``"pending"``: nobody has backed this session up yet.
- ``"deferred"``: another session of the same game or prefix was still
  running. The launcher backs it up once none runs, unless a later session
  in the same prefix was backed up by its worker.
- ``"saved"``, ``"unchanged"``, ``"empty"``, ``"unavailable"``, ``"failed"``:
  the worker finished; ``exit_backup_message`` holds the line to report.
- ``"off"``: the option was off when the session ended.

The launcher only sees a session as finished once its worker has exited, so
the two never back up the same session at the same time, and the backup
folder lock (:func:`~proton_launcher.save_backups.backup_lock`) serializes
backups of one game across processes.

This module must not import Qt: the session worker runs without it.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .save_backups import (
    BackupInfo,
    BackupLocationUnavailable,
    backup_after_exit,
    format_size,
    has_save_data,
    normalize_backup_settings,
    with_backup_location,
)
from .sessions import merge_record_fields, process_start_ticks

# Seconds to wait after the game's processes end before reading the saves.
# Some games flush saves late, and Wine closes files after the process ends.
SETTLE_DELAY = 2.0
# How long the worker waits for Wine processes the game left in its session
# (wineserver, a relaunched game) before backing up anyway.
PROCESS_EXIT_TIMEOUT = 15.0
PROCESS_POLL_INTERVAL = 0.25

PENDING = "pending"
DEFERRED = "deferred"
SAVED = "saved"
UNCHANGED = "unchanged"
EMPTY = "empty"
UNAVAILABLE = "unavailable"
FAILED = "failed"
OFF = "off"
# States the launcher still has to act on, and states with a line to report.
WAITING = frozenset({PENDING, DEFERRED})
REPORTED = frozenset({SAVED, UNCHANGED, EMPTY, UNAVAILABLE, FAILED})

MESSAGE_PREFIX = "Save backup after exit"


@dataclass(frozen=True, slots=True)
class ExitBackupResult:
    status: str
    message: str = ""
    info: BackupInfo | None = None

    @property
    def failed(self) -> bool:
        return self.status == FAILED


def _field(record: Any, name: str, default: Any = "") -> Any:
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


def session_backup_prefix(record: Any) -> Path:
    """The prefix a finished session ran in, which is the one to back up.

    The session record stores the prefix the launch actually used (a game's
    override, Steam's compatdata folder, or a profile's own prefix), not the
    game's default. Accepts a :class:`~proton_launcher.sessions.SessionRecord`
    or its JSON dict.
    """
    return Path(str(_field(record, "prefix", "")))


def describe_result(
    info: BackupInfo | None, settings: dict[str, Any], prefix: Path
) -> ExitBackupResult:
    if info is not None:
        noun = "file" if info.file_count == 1 else "files"
        return ExitBackupResult(
            SAVED,
            f"{MESSAGE_PREFIX}: saved {info.file_count} {noun} "
            f"({format_size(info.total_bytes)})",
            info,
        )
    if has_save_data(settings, prefix):
        return ExitBackupResult(UNCHANGED, f"{MESSAGE_PREFIX} skipped: no changes")
    return ExitBackupResult(EMPTY, f"{MESSAGE_PREFIX} skipped: no save files found")


def run_exit_backup(
    game_key: str, settings: dict[str, Any] | None, prefix: Path
) -> ExitBackupResult:
    """Back up after a session ended; never raises.

    ``settings`` are the game's backup settings with the effective
    ``location`` (see :func:`~proton_launcher.save_backups.with_backup_location`).
    """
    settings = normalize_backup_settings(settings)
    if not settings.get("backup_after_exit") or not settings["paths"]:
        return ExitBackupResult(OFF)
    try:
        info = backup_after_exit(game_key, settings, prefix)
    except BackupLocationUnavailable as error:
        return ExitBackupResult(UNAVAILABLE, f"{MESSAGE_PREFIX} skipped: {error}")
    except Exception as error:  # noqa: BLE001 - reported, never fatal
        detail = str(error) or error.__class__.__name__
        return ExitBackupResult(FAILED, f"{MESSAGE_PREFIX} failed: {detail}")
    try:
        return describe_result(info, settings, prefix)
    except Exception:  # noqa: BLE001 - the backup itself succeeded
        return ExitBackupResult(UNCHANGED, f"{MESSAGE_PREFIX} skipped: no changes")


def settings_from_config(config_path: Path, game_key: str) -> dict[str, Any] | None:
    """Read a game's backup settings and folder from the launcher's config file.

    Returns None when the file cannot be read; the launcher then does the
    backup itself when it next runs.
    """
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(data, dict):
        return None
    settings = data.get("settings")
    games = data.get("games")
    location = (
        settings.get("save_backup_location", "") if isinstance(settings, dict) else ""
    )
    game = games.get(game_key) if isinstance(games, dict) else None
    backups = game.get("save_backups", {}) if isinstance(game, dict) else {}
    return with_backup_location(backups, location if isinstance(location, str) else "")


# Other sessions ---------------------------------------------------------------


def _same_prefix(first: str, second: str) -> bool:
    if not first or not second:
        return False
    return os.path.realpath(first) == os.path.realpath(second)


def _record_alive(data: dict[str, Any]) -> bool:
    """Whether another session's worker still runs (True when unsure)."""
    if data.get("backend") == "systemd" and data.get("unit"):
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", str(data["unit"])],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except OSError, subprocess.TimeoutExpired:
            return True
        return result.stdout.strip() in {
            "active",
            "activating",
            "deactivating",
            "reloading",
        }
    try:
        pid = int(data.get("pid") or 0)
        ticks = int(data.get("start_ticks") or 0)
    except TypeError, ValueError:
        return False
    return bool(pid and ticks and process_start_ticks(pid) == ticks)


def other_session_running(
    records_dir: Path,
    record: dict[str, Any],
    alive: Callable[[dict[str, Any]], bool] = _record_alive,
) -> bool:
    """Whether another game session of the same game or prefix still runs.

    Sessions whose game already exited (``ended_at`` is set) are finishing,
    not running: each backs up on its own, and the backup folder lock plus the
    unchanged check keep that to one new backup.
    """
    own_id = str(record.get("id", ""))
    game_key = str(record.get("game_key", ""))
    prefix = str(record.get("prefix", ""))
    try:
        paths = list(Path(records_dir).glob("*.json"))
    except OSError:
        return False
    for path in paths:
        try:
            other = json.loads(path.read_text())
        except OSError, ValueError:
            continue
        if (
            not isinstance(other, dict)
            or other.get("id") == own_id
            or other.get("kind") != "primary"
            or other.get("phase") == "finished"
            or other.get("ended_at")
        ):
            continue
        if other.get("game_key") != game_key and not _same_prefix(
            str(other.get("prefix", "")), prefix
        ):
            continue
        if alive(other):
            return True
    return False


# Session worker -----------------------------------------------------------------


def _own_cgroup_procs() -> Path | None:
    """The cgroup.procs file of this worker's systemd unit, if it has one."""
    try:
        lines = Path("/proc/self/cgroup").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            group = line[3:].strip()
            if group.endswith(".service") and "proton-launcher-" in group:
                return Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.procs"
    return None


def session_processes(proc_root: Path = Path("/proc")) -> set[int]:
    """Other live processes of this session (its systemd unit or process group).

    Wine keeps wineserver running for a moment after the game exits, and some
    games restart themselves; both stay in the session's unit or group.
    """
    own = os.getpid()
    procs = _own_cgroup_procs()
    if procs is not None:
        try:
            pids = {int(item) for item in procs.read_text().split()}
        except OSError, ValueError:
            pids = set()
        else:
            return {pid for pid in pids if pid != own and _not_zombie(pid, proc_root)}
    group = os.getpgrp()
    result: set[int] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return result
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == own:
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except OSError, IndexError:
            continue
        # After the comm field: state, ppid, pgrp.
        if len(fields) > 2 and fields[0] != "Z" and fields[2] == str(group):
            result.add(int(entry.name))
    return result


def _not_zombie(pid: int, proc_root: Path) -> bool:
    try:
        fields = (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    except OSError, IndexError:
        return False
    return bool(fields) and fields[0] != "Z"


def _read_record(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _stopping(record_path: Path) -> bool:
    return _read_record(record_path).get("phase") == "stopping"


def after_session_exit(
    payload: dict[str, Any],
    record_path: Path,
    *,
    wait_for_processes: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    processes: Callable[[], set[int]] = session_processes,
    alive: Callable[[dict[str, Any]], bool] = _record_alive,
) -> ExitBackupResult | None:
    """Run in the session worker once the game exited; never raises.

    Returns the result written to the record, or None when the record was
    left for the launcher (stopped session, unreadable configuration).
    """

    def merge(fields: dict[str, Any]) -> None:
        try:
            merge_record_fields(record_path, fields)
        except OSError, ValueError, TypeError:
            pass

    try:
        config = str(payload.get("exit_backup_config") or "")
        record = _read_record(record_path)
        if not config or record.get("exit_backup") != PENDING:
            return None
        # A stopped session is backed up by the launcher that stopped it; the
        # worker has only seconds before systemd or the fallback kills it.
        if record.get("phase") == "stopping":
            return None
        game_key = str(record.get("game_key", ""))
        settings = settings_from_config(Path(config), game_key)
        if settings is None:
            return None
        if not settings.get("backup_after_exit") or not settings.get("paths"):
            merge({"exit_backup": OFF})
            return ExitBackupResult(OFF)
        if wait_for_processes:
            deadline = time.monotonic() + PROCESS_EXIT_TIMEOUT
            while processes() and time.monotonic() < deadline:
                if _stopping(record_path):
                    return None
                sleep(PROCESS_POLL_INTERVAL)
        sleep(SETTLE_DELAY)
        record = _read_record(record_path) or record
        if record.get("phase") == "stopping":
            return None
        records_dir = Path(str(payload.get("records_dir") or record_path.parent))
        if other_session_running(records_dir, record, alive):
            merge({"exit_backup": DEFERRED})
            return ExitBackupResult(DEFERRED)
        # Settings may have changed while waiting.
        settings = settings_from_config(Path(config), game_key) or settings
        result = run_exit_backup(game_key, settings, session_backup_prefix(record))
        merge({"exit_backup": result.status, "exit_backup_message": result.message})
        return result
    except Exception as error:  # noqa: BLE001 - the launcher retries later
        print(f"{MESSAGE_PREFIX} was left to the launcher: {error}", flush=True)
        return None
