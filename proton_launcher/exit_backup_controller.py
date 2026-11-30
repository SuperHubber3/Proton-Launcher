# SPDX-License-Identifier: GPL-3.0-only
"""The launcher's side of save backups after a game exits.

The session worker normally backs up on its own (see
:mod:`proton_launcher.exit_backups`); this reports its result and backs up
the sessions it left: stopped sessions, killed workers, and sessions that
waited for another session of the same game. Backups run on a thread pool,
never on the GUI thread.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable
from typing import Any

from PySide6.QtCore import QCoreApplication, QObject, QRunnable, QThreadPool, Signal

from .exit_backups import (
    FAILED,
    OFF,
    REPORTED,
    SETTLE_DELAY,
    WAITING,
    ExitBackupResult,
    run_exit_backup,
    session_backup_prefix,
)
from .sessions import SessionKind, SessionRecord

# How long quitting waits for a backup that is still being written.
QUIT_WAIT_MS = 60_000


class _Signals(QObject):
    finished = Signal(object, object)


class ExitBackupTask(QRunnable):
    def __init__(
        self,
        record: SessionRecord,
        settings: dict[str, Any] | None,
        mark: Callable[[SessionRecord, str, str], None],
        signals: _Signals,
    ):
        super().__init__()
        self.record = record
        self.settings = settings
        self.mark = mark
        self.signals = signals

    def run(self) -> None:
        # A stopped session may have ended a moment ago; let Wine and the
        # game finish writing before reading the saves.
        since_exit = time.time() - (self.record.ended_at or 0.0)
        if 0 <= since_exit < SETTLE_DELAY:
            time.sleep(SETTLE_DELAY - since_exit)
        result = run_exit_backup(
            self.record.game_key, self.settings, session_backup_prefix(self.record)
        )
        try:
            # Marked here so it holds even when the launcher quits meanwhile.
            self.mark(self.record, result.status, result.message)
        except Exception:  # noqa: BLE001 - the record is only bookkeeping
            pass
        try:
            self.signals.finished.emit(self.record, result)
        except RuntimeError:
            pass  # the window was destroyed while backing up


def _same_prefix(first: str, second: str) -> bool:
    return bool(first and second) and (
        first == second or os.path.realpath(first) == os.path.realpath(second)
    )


def _waiting_key(record: SessionRecord) -> tuple[str, str]:
    """A backup covers one prefix: profiles with their own prefixes of one
    game each need theirs."""
    prefix = record.prefix
    return record.game_key, os.path.realpath(prefix) if prefix else ""


class ExitBackupController(QObject):
    """Decide when finished sessions are backed up and report the results.

    ``settings_for(game_key)`` returns the game's backup settings with the
    effective folder, or None when they cannot be read. ``log(text, game_key)``
    writes a console line and ``notify(text)`` shows a tray message.
    ``mark(record, status, message)`` stores the outcome on the session
    record; it is called from the pool's thread.
    """

    def __init__(
        self,
        parent: QObject | None,
        *,
        settings_for: Callable[[str], dict[str, Any] | None],
        log: Callable[[str, str], None],
        notify: Callable[[str], None],
        mark: Callable[[SessionRecord, str, str], None],
    ):
        super().__init__(parent)
        self.settings_for = settings_for
        self.log = log
        self.notify = notify
        self.mark = mark
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.signals = _Signals(self)
        self.signals.finished.connect(self._finished)
        # (game key, prefix) -> the latest finished session still to back up.
        self.waiting: dict[tuple[str, str], SessionRecord] = {}
        self.running: set[str] = set()
        application = QCoreApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(self.wait_for_running)

    def sessions_finished(self, records: Iterable[SessionRecord]) -> None:
        """Take the primary sessions SessionManager.take_finished returned."""
        primary = [
            record
            for record in records
            if record.kind == SessionKind.PRIMARY.value and record.exit_backup
        ]
        for record in sorted(primary, key=lambda item: item.ended_at):
            key = _waiting_key(record)
            if record.exit_backup in REPORTED:
                self._report(record.game_key, record.exit_backup_message, record)
                # The worker backed up this prefix after this session; an
                # earlier session of it still waiting is covered by it.
                earlier = self.waiting.get(key)
                if earlier is not None and earlier.ended_at <= record.ended_at:
                    del self.waiting[key]
            elif record.exit_backup in WAITING:
                earlier = self.waiting.get(key)
                if earlier is None or earlier.ended_at <= record.ended_at:
                    self.waiting[key] = record

    def sessions_polled(self, active: Iterable[SessionRecord]) -> None:
        """Start waiting backups whose game and prefix no longer run."""
        running = [
            record for record in active if record.kind == SessionKind.PRIMARY.value
        ]
        for key, record in list(self.waiting.items()):
            if record.game_key in self.running:
                continue
            if any(
                other.id != record.id
                and (
                    other.game_key == record.game_key
                    or _same_prefix(other.prefix, record.prefix)
                )
                for other in running
            ):
                continue
            del self.waiting[key]
            self._start(record)

    def busy(self) -> bool:
        return bool(self.running)

    def wait_for_running(self, msecs: int = QUIT_WAIT_MS) -> bool:
        return self.pool.waitForDone(msecs)

    def _start(self, record: SessionRecord) -> None:
        try:
            settings = self.settings_for(record.game_key)
        except Exception:  # noqa: BLE001 - treated as unreadable settings
            settings = None
        if settings is None:
            return
        if not settings.get("backup_after_exit") or not settings.get("paths"):
            self.mark(record, OFF, "")
            return
        self.running.add(record.game_key)
        self.pool.start(ExitBackupTask(record, settings, self.mark, self.signals))

    def _finished(self, record: SessionRecord, result: ExitBackupResult) -> None:
        self.running.discard(record.game_key)
        self._report(record.game_key, result.message, record, result.failed)

    def _report(
        self,
        game_key: str,
        message: str,
        record: SessionRecord,
        failed: bool | None = None,
    ) -> None:
        if not message:
            return
        self.log(message, game_key)
        if failed is None:
            failed = record.exit_backup == FAILED
        if failed:
            self.notify(f"{record.game_name}: {message}")
