# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .launch_hooks import record_hook
from .models import LaunchSpec


class SessionKind(StrEnum):
    PRIMARY = "primary"
    FOLLOWUP = "followup"
    WEMOD = "wemod"
    TOOL = "tool"


@dataclass(slots=True)
class SessionRecord:
    id: str
    kind: str
    game_key: str
    game_name: str
    prefix: str
    backend: str
    unit: str = ""
    pid: int = 0
    start_ticks: int = 0
    phase: str = "starting"
    log_path: str = ""
    parent_id: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    # The game's exit code when the worker waited for it; negative = signal.
    exit_code: int | None = None
    playtime_counted: bool = False
    # Save backup after the game exits; see proton_launcher.exit_backups.
    exit_backup: str = ""
    exit_backup_message: str = ""
    # Post-exit command (launch_hooks.py): "" none, "pending", "running",
    # then "done", "failed", "timeout" or "skipped"; the hook is JSON.
    post_exit: str = ""
    post_exit_message: str = ""
    post_exit_hook: str = ""

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> SessionRecord:
        return cls(
            **{
                key: value.get(key, field.default)
                for key, field in cls.__dataclass_fields__.items()
            }
        )


def state_root() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "proton-launcher"


# Used when XDG_RUNTIME_DIR is not set.
FALLBACK_RUNTIME_PARENT = Path("/tmp")


class RuntimeDirectoryError(OSError):
    """The runtime directory could be controlled by another user."""


def secure_directory(path: Path) -> Path:
    """Create or check a directory that only the current user can use.

    Session specs in the runtime directory are executed by the worker, so a
    directory another local user created or can write to must not be used.
    """
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    try:
        # O_NOFOLLOW refuses a symlink; checking and fixing through the
        # descriptor leaves no window to swap the directory in between.
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise RuntimeDirectoryError(
            f"{path} is not a directory (it may be a symlink): {error.strerror}. "
            "Remove it so Proton Launcher can create its private runtime "
            "directory, or set XDG_RUNTIME_DIR to a private directory"
        ) from error
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid():
            raise RuntimeDirectoryError(
                f"{path} belongs to user ID {info.st_uid}, not to you; remove it "
                "or set XDG_RUNTIME_DIR to a private directory"
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            # Directories from older versions were created with the umask.
            # The owner check means nobody else created this one.
            os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    return path


def runtime_root() -> Path:
    """The private runtime directory, created and checked on every call."""
    configured = os.environ.get("XDG_RUNTIME_DIR")
    if configured:
        base = Path(configured)
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        # /tmp is shared and the name is predictable, so another user could
        # create it first; secure_directory refuses such a directory.
        base = secure_directory(
            FALLBACK_RUNTIME_PARENT / f"proton-launcher-{os.getuid()}"
        )
    return secure_directory(base / "proton-launcher")


def _lock_path(record_path: Path) -> Path:
    return record_path.with_suffix(".lock")


def merge_record_fields(path: Path, updates: dict[str, Any]) -> None:
    """Merge fields into a record file under an exclusive lock.

    Both the manager and the session worker update the same record file from
    different processes; whole-file rewrites would let one side erase the
    other's fields.
    """
    with open(_lock_path(path), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text())
        except OSError, ValueError:
            data = {}
        data.update(updates)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def process_start_ticks(pid: int) -> int:
    try:
        # The comm field can contain spaces and parentheses. Everything after
        # its final ')' begins with state; starttime is field 22 overall.
        tail = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(tail[19])
    except OSError, ValueError, IndexError:
        return 0


class SessionManager:
    def __init__(self):
        self.root = state_root()
        self.records_dir = self.root / "sessions"
        self.logs_dir = self.root / "logs"
        self.runtime_dir = runtime_root()
        for directory in (self.records_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self._children: dict[str, subprocess.Popen] = {}
        self._finished_records: set[Path] = set()
        # Polling runs on a worker thread while the GUI thread starts and stops
        # sessions; every method touching the shared state takes this lock.
        self._lock = threading.RLock()
        self._newly_finished: list[SessionRecord] = []
        # Incremented by every start and stop so a poll snapshot taken earlier
        # can be recognized as stale.
        self.revision = 0
        self.systemd_available = self._detect_systemd()
        self.cleanup_old_records()

    @property
    def backend_name(self) -> str:
        return (
            "systemd user services"
            if self.systemd_available
            else "process-group fallback"
        )

    @staticmethod
    def _detect_systemd() -> bool:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-system-running"],
                capture_output=True,
                text=True,
                check=False,
                timeout=2,
            )
            return result.stdout.strip() in {"running", "degraded"}
        except OSError, subprocess.TimeoutExpired:
            return False

    def start(self, *args, **kwargs) -> SessionRecord:
        with self._lock:
            self.revision += 1
            return self._start(*args, **kwargs)

    def _start(
        self,
        kind: SessionKind,
        spec: LaunchSpec,
        game_key: str,
        game_name: str,
        prefix: Path,
        *,
        watch_target: str = "",
        watch_baseline: set[int] | None = None,
        delay_seconds: float = 0.0,
        watch_any_prefix: bool = False,
        watch_session_id: str = "",
        steam_managed: bool = False,
        exit_backup_config: str = "",
        post_exit_hook: dict[str, Any] | None = None,
    ) -> SessionRecord:
        """``exit_backup_config`` is the launcher's config file for a primary
        session whose saves can be backed up when it ends; the worker reads
        the game's backup settings from it then (see exit_backups).
        ``post_exit_hook`` is a primary session's post-exit command from
        launch_hooks.post_exit_payload; the worker runs it after the backup."""
        if kind != SessionKind.PRIMARY:
            post_exit_hook = None
        if watch_target and watch_any_prefix and not watch_session_id:
            raise ValueError("Prefix-free process watching requires a session ID")
        session_id = uuid.uuid4().hex
        unit = f"proton-launcher-{kind.value}-{session_id}.service"
        log_path = self.logs_dir / f"{session_id}.log"
        backend = "systemd" if self.systemd_available else "process-group"
        record = SessionRecord(
            session_id,
            kind.value,
            game_key,
            game_name,
            str(prefix),
            backend,
            unit=unit if self.systemd_available else "",
            log_path=str(log_path),
            phase="waiting" if watch_target else "starting",
            started_at=time.time(),
            exit_backup=(
                "pending" if exit_backup_config and kind == SessionKind.PRIMARY else ""
            ),
            post_exit="pending" if post_exit_hook else "",
            post_exit_hook=record_hook(post_exit_hook) if post_exit_hook else "",
        )
        record_path = self._record_path(session_id)
        self._write_record(record)
        payload = {
            "record_path": str(record_path),
            "log_path": str(log_path),
            "launch_spec": {
                "program": spec.program,
                "arguments": spec.arguments,
                "environment": spec.environment,
                "working_directory": spec.working_directory,
            },
            "watch": (
                {
                    "target": watch_target,
                    "prefix": "" if watch_any_prefix else str(prefix),
                    "session_id": watch_session_id,
                    "baseline": sorted(watch_baseline or set()),
                    "delay_seconds": delay_seconds,
                }
                if watch_target
                else None
            ),
            "steam_managed": steam_managed,
            # Lets the worker start the Steam request in its own scope.
            "systemd": self.systemd_available,
            "prefix": str(prefix),
            # Primary sessions wait for the game instead of exec'ing it so the
            # worker can record when it ended, for playtime.
            "track_exit": kind == SessionKind.PRIMARY,
            "records_dir": str(self.records_dir),
            "exit_backup_config": record.exit_backup and exit_backup_config,
            "post_exit": post_exit_hook,
        }
        spec_path = self.runtime_dir / f"{session_id}.json"
        self._private_json(spec_path, payload)
        worker = [
            sys.executable,
            "-m",
            "proton_launcher.session_worker",
            str(spec_path),
        ]
        try:
            if self.systemd_available:
                project_root = Path(__file__).resolve().parent.parent
                command = [
                    "systemd-run",
                    "--user",
                    "--quiet",
                    "--collect",
                    f"--unit={unit}",
                    "--property=KillMode=control-group",
                    "--property=TimeoutStopSec=5s",
                    f"--working-directory={project_root}",
                    *worker,
                ]
                try:
                    result = subprocess.run(
                        command, capture_output=True, text=True, check=False, timeout=8
                    )
                except subprocess.TimeoutExpired as error:
                    # The unit may have been created anyway; stop it so a game
                    # the manager no longer tracks is not left running.
                    subprocess.run(
                        ["systemctl", "--user", "--no-block", "stop", unit],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    raise OSError(f"systemd-run did not respond: {error}") from error
                if result.returncode:
                    raise OSError(result.stderr.strip() or result.stdout.strip())
            else:
                process = subprocess.Popen(
                    worker,
                    cwd=Path(__file__).resolve().parent.parent,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                record.pid = process.pid
                record.start_ticks = process_start_ticks(process.pid)
                self._children[record.id] = process
                merge_record_fields(
                    record_path,
                    {"pid": record.pid, "start_ticks": record.start_ticks},
                )
        except Exception:
            spec_path.unlink(missing_ok=True)
            record_path.unlink(missing_ok=True)
            _lock_path(record_path).unlink(missing_ok=True)
            raise
        return record

    ACTIVE_UNIT_STATES = frozenset(
        {"active", "activating", "deactivating", "reloading"}
    )
    # Only these mean the unit ended. A unit systemd no longer knows reports
    # LoadState=not-found with ActiveState=inactive.
    ENDED_UNIT_STATES = frozenset({"inactive", "failed"})

    def active(self) -> list[SessionRecord]:
        with self._lock:
            return self._active()

    def take_finished(self) -> list[SessionRecord]:
        """Primary sessions that ended and have not been counted for playtime."""
        with self._lock:
            finished, self._newly_finished = self._newly_finished, []
            return finished

    def mark_playtime_counted(self, record: SessionRecord) -> None:
        record.playtime_counted = True
        try:
            merge_record_fields(
                self._record_path(record.id), {"playtime_counted": True}
            )
        except OSError:
            pass

    def mark_exit_backup(
        self, record: SessionRecord, status: str, message: str = ""
    ) -> None:
        """Record the after-exit backup's outcome; safe from any thread."""
        record.exit_backup = status
        record.exit_backup_message = message
        path = self._record_path(record.id)
        if not path.exists():
            # Merging would create a record holding only these fields.
            return
        try:
            merge_record_fields(
                path, {"exit_backup": status, "exit_backup_message": message}
            )
        except OSError:
            pass

    def _queue_finished(self, record: SessionRecord) -> None:
        if record.kind == SessionKind.PRIMARY.value and not record.playtime_counted:
            if not record.ended_at:
                # The worker records the exit time; older records and killed
                # workers fall back to the last log write.
                try:
                    record.ended_at = Path(record.log_path).stat().st_mtime
                except OSError:
                    record.ended_at = time.time()
            self._newly_finished.append(record)

    def _active(self) -> list[SessionRecord]:
        pending: list[tuple[Path, SessionRecord]] = []
        for path in self.records_dir.glob("*.json"):
            if path in self._finished_records:
                continue
            try:
                record = SessionRecord.from_dict(json.loads(path.read_text()))
            except OSError, ValueError, TypeError:
                continue
            if record.phase == "finished":
                self._finished_records.add(path)
                self._queue_finished(record)
                continue
            pending.append((path, record))
        # One batched systemctl query per poll; per-record calls block the UI
        # thread for up to two seconds each when the user manager is slow.
        unit_states = self._unit_states(
            [
                record.unit
                for _, record in pending
                if record.backend == "systemd" and record.unit
            ]
        )
        result: list[SessionRecord] = []
        for path, record in pending:
            if record.backend == "systemd" and record.unit:
                alive = self._unit_alive(unit_states, record.unit)
                if alive is None:
                    # systemctl did not answer: keep the record as it is until
                    # a later poll can tell whether the unit ended.
                    result.append(record)
                    continue
            else:
                alive = self._local_process_alive(record)
            if alive:
                result.append(record)
            else:
                record.phase = "finished"
                # Merge so a concurrent ended_at write from the worker survives.
                merge_record_fields(path, {"phase": "finished"})
                try:
                    record = SessionRecord.from_dict(json.loads(path.read_text()))
                except OSError, ValueError, TypeError:
                    pass
                self._finished_records.add(path)
                self._queue_finished(record)
        self._cancel_orphaned_followups(result)
        return sorted(result, key=lambda item: item.id)

    def _cancel_orphaned_followups(self, active_records: list[SessionRecord]) -> None:
        """Stop waiting follow-ups whose primary session already finished."""
        active_ids = {record.id for record in active_records}
        for record in active_records:
            if (
                record.kind == SessionKind.FOLLOWUP.value
                and record.phase == "waiting"
                and record.parent_id
                and record.parent_id not in active_ids
            ):
                self._append_log(
                    record,
                    "Stopping the follow-up: the game session ended before "
                    "the watched program appeared",
                )
                self.stop(record)
                record.phase = "stopping"

    @staticmethod
    def _append_log(record: SessionRecord, message: str) -> None:
        if not record.log_path:
            return
        try:
            with open(record.log_path, "a", encoding="utf-8") as handle:
                handle.write(message + "\n")
        except OSError:
            pass

    @staticmethod
    def _unit_states(units: list[str]) -> dict[str, str] | None:
        """ActiveState per unit, or None when systemctl could not be queried."""
        if not units:
            return {}
        try:
            result = subprocess.run(
                ["systemctl", "--user", "show", "--property=Id,ActiveState", *units],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )
        except OSError, subprocess.TimeoutExpired:
            return None
        if result.returncode:
            return None
        states: dict[str, str] = {}
        # One block of properties per unit, separated by blank lines; the
        # property order within a block is systemd's, not the requested one.
        for block in result.stdout.split("\n\n"):
            fields = dict(
                line.split("=", 1) for line in block.splitlines() if "=" in line
            )
            unit_id = fields.get("Id", "").strip()
            state = fields.get("ActiveState", "").strip()
            if unit_id and state:
                states[unit_id] = state
        return states

    @classmethod
    def _unit_alive(cls, states: dict[str, str] | None, unit: str) -> bool | None:
        """False only for a unit systemd reports as ended; None when unknown."""
        if states is None or unit not in states:
            return None
        return states[unit] not in cls.ENDED_UNIT_STATES

    def is_active(self, record: SessionRecord) -> bool:
        with self._lock:
            return self._is_active(record)

    def _is_active(self, record: SessionRecord) -> bool:
        """Whether the session may still run; True when systemd cannot tell."""
        if record.backend == "systemd" and record.unit:
            alive = self._unit_alive(self._unit_states([record.unit]), record.unit)
            return alive is not False
        return self._local_process_alive(record)

    def _local_process_alive(self, record: SessionRecord) -> bool:
        child = self._children.get(record.id)
        if child is not None:
            if child.poll() is None:
                return True
            self._children.pop(record.id, None)
            return False
        return bool(
            record.pid
            and record.start_ticks
            and process_start_ticks(record.pid) == record.start_ticks
        )

    def stop(self, record: SessionRecord) -> None:
        with self._lock:
            self.revision += 1
            self._stop(record)

    def _stop(self, record: SessionRecord) -> None:
        child = self._children.get(record.id)
        if child is not None and child.poll() is not None:
            self._children.pop(record.id, None)
            record.phase = "finished"
            merge_record_fields(self._record_path(record.id), {"phase": "finished"})
            return
        if record.backend == "systemd" and record.unit:
            try:
                subprocess.run(
                    ["systemctl", "--user", "--no-block", "stop", record.unit],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=2,
                )
            except OSError, subprocess.TimeoutExpired:
                pass
        elif record.pid and process_start_ticks(record.pid) == record.start_ticks:
            try:
                os.killpg(record.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            threading.Thread(
                target=self._force_fallback_after_timeout,
                args=(record.pid, record.start_ticks),
                daemon=True,
            ).start()
        record.phase = "stopping"
        merge_record_fields(self._record_path(record.id), {"phase": "stopping"})

    @staticmethod
    def _force_fallback_after_timeout(pid: int, start_ticks: int) -> None:
        time.sleep(5)
        if process_start_ticks(pid) != start_ticks:
            return
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def link_parent(self, record: SessionRecord, parent_id: str) -> None:
        """Tie a follow-up to its primary session for automatic cancellation."""
        record.parent_id = parent_id
        merge_record_fields(self._record_path(record.id), {"parent_id": parent_id})

    def records(self, kind: SessionKind | None = None) -> list[SessionRecord]:
        records = self.active()
        return [item for item in records if kind is None or item.kind == kind.value]

    def stop_kind(self, kind: SessionKind) -> None:
        for record in self.records(kind):
            self.stop(record)

    def stop_all(self) -> None:
        for record in self.active():
            self.stop(record)

    def log_text(self, record: SessionRecord, max_bytes: int = 256_000) -> str:
        try:
            with Path(record.log_path).open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - max_bytes))
                return handle.read().decode(errors="replace")
        except OSError:
            return ""

    def cleanup_old_records(self, max_age_days: int = 30) -> None:
        cutoff = time.time() - max_age_days * 86400
        for path in self.records_dir.glob("*.json"):
            try:
                record = SessionRecord.from_dict(json.loads(path.read_text()))
                if path.stat().st_mtime >= cutoff:
                    # Uncounted game sessions stay visible to active() so their
                    # playtime is recorded by this run.
                    if record.phase == "finished" and (
                        record.playtime_counted
                        or record.kind != SessionKind.PRIMARY.value
                    ):
                        self._finished_records.add(path)
                    continue
                if record.phase != "finished" and self.is_active(record):
                    continue
                if self._awaits_playtime(record):
                    # Left for active() to queue through take_finished; once
                    # mark_playtime_counted runs, a later cleanup removes it.
                    continue
                self._remove_record(path, record)
            except OSError, ValueError, TypeError:
                continue
        self._remove_orphan_locks()

    @staticmethod
    def _awaits_playtime(record: SessionRecord) -> bool:
        """An ended game session whose playtime was never counted.

        Without an end time or a log to take it from, the session's length is
        unknown, so it is not worth keeping.
        """
        return bool(
            record.kind == SessionKind.PRIMARY.value
            and not record.playtime_counted
            and record.started_at
            and (
                record.ended_at or (record.log_path and Path(record.log_path).is_file())
            )
        )

    @staticmethod
    def _remove_record(path: Path, record: SessionRecord) -> None:
        lock_path = _lock_path(path)
        with open(lock_path, "a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # A worker is updating this record right now; try next time.
                return
            path.unlink(missing_ok=True)
            if record.log_path:
                Path(record.log_path).unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)

    def _remove_orphan_locks(self) -> None:
        for lock_path in self.records_dir.glob("*.lock"):
            if lock_path.with_suffix(".json").exists():
                continue
            try:
                with open(lock_path, "a", encoding="utf-8") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not lock_path.with_suffix(".json").exists():
                        lock_path.unlink(missing_ok=True)
            except OSError:
                continue

    def _record_path(self, session_id: str) -> Path:
        return self.records_dir / f"{session_id}.json"

    def _write_record(self, record: SessionRecord) -> None:
        self._private_json(self._record_path(record.id), asdict(record))

    @staticmethod
    def _private_json(path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
