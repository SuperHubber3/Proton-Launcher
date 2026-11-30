# SPDX-License-Identifier: GPL-3.0-only
"""The launcher's side of pre-launch and post-exit commands.

The pre-launch command runs on a thread pool while a local event loop keeps
the window responsive; :meth:`LaunchHooks.before_launch` returns once it
finished, so every launch path (the Launch button, couch mode, command-line
and desktop-shortcut requests) waits for it the same way.

Post-exit commands normally run in the session worker
(:func:`~proton_launcher.launch_hooks.after_exit_in_worker`). This runs the
ones it left: sessions stopped from the launcher, and workers that were
killed before they got to it. It waits while the launcher backs up the same
game's saves, so the command still runs after the backup.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QCoreApplication,
    QEventLoop,
    QObject,
    QRunnable,
    QThreadPool,
    Signal,
)

from .launch_hooks import (
    FAILED,
    FINAL,
    PENDING,
    POST_EXIT,
    PRE_LAUNCH,
    RUNNING,
    SKIPPED,
    STALE_AFTER,
    TIMED_OUT,
    HookResult,
    claim_post_exit,
    finish_post_exit,
    hook_directory,
    hook_variables,
    output_lines,
    parse_record_hook,
    post_exit_payload,
    run_claimed_post_exit,
    run_hook,
)
from .models import GameEntry, LaunchProfile
from .runner import process_environment
from .sessions import SessionKind, SessionRecord

QUIT_WAIT_MS = 30_000


class _Signals(QObject):
    finished = Signal(object, object)


class _HookTask(QRunnable):
    def __init__(self, work: Callable[[], Any], token: object, signals: _Signals):
        super().__init__()
        self.work = work
        self.token = token
        self.signals = signals

    def run(self) -> None:
        try:
            result = self.work()
        except Exception as error:  # noqa: BLE001 - reported to the caller
            result = HookResult(FAILED, error=str(error) or type(error).__name__)
        try:
            self.signals.finished.emit(self.token, result)
        except RuntimeError:
            pass  # the window was destroyed meanwhile


def launch_notes(profile: LaunchProfile) -> list[str]:
    """What the profile's commands do not apply to, for the console."""
    if profile.launch_through_steam and profile.wrapper_command.strip():
        return [
            "The wrapper command does not apply to Launch through Steam: Steam "
            "starts the game. Add it to the game's Steam launch options "
            "instead (WRAPPER %command%)"
        ]
    return []


class LaunchHooks(QObject):
    """Pre-launch commands, and post-exit commands the session worker left.

    ``log(text, game_key)`` writes a console line; ``notify(text)`` shows a
    tray message; ``backup_busy(game_key)`` says whether the launcher is
    backing up that game's saves right now.
    """

    def __init__(
        self,
        parent: QObject | None,
        *,
        records_dir: Path,
        log: Callable[[str, str], None],
        notify: Callable[[str], None],
        backup_busy: Callable[[str], bool] = lambda _key: False,
        environment: Callable[[], dict[str, str]] = process_environment,
        run: Callable[..., HookResult] = run_hook,
        now: Callable[[], float] = time.time,
    ):
        super().__init__(parent)
        self.records_dir = Path(records_dir)
        self.log = log
        self.notify = notify
        self.backup_busy = backup_busy
        self.environment = environment
        self.run = run
        self.now = now
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.signals = _Signals(self)
        self.signals.finished.connect(self._finished)
        self.pre_launch_running: str = ""
        # Record ID -> finished session whose post-exit command is still due.
        self.waiting: dict[str, SessionRecord] = {}
        self.running: set[str] = set()
        application = QCoreApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(self.wait_for_running)

    # Pre-launch ---------------------------------------------------------------

    def busy(self) -> bool:
        return bool(self.pre_launch_running or self.running)

    def before_launch(
        self, game: GameEntry, profile: LaunchProfile, prefix: Path | None
    ) -> None:
        """Log notes and run the pre-launch command; raises ValueError to abort."""
        for note in launch_notes(profile):
            self.log(note, game.key)
        command = profile.pre_launch_command.strip()
        if not command:
            return
        if self.pre_launch_running:
            raise ValueError(
                f"The pre-launch command for {self.pre_launch_running} is still "
                "running; try again when it finished"
            )
        environment = {
            **self.environment(),
            **hook_variables(game, profile, prefix, PRE_LAUNCH),
        }
        timeout = profile.pre_launch_timeout
        self.log(
            f"Running pre-launch command (timeout {timeout} s): {command}", game.key
        )
        result = self._run_waiting(
            game.name,
            lambda: self.run(command, environment, timeout, hook_directory(game)),
        )
        for line in output_lines(result, PRE_LAUNCH):
            self.log(line, game.key)
        if result.ok:
            return
        message = result.message("The pre-launch command")
        if profile.pre_launch_abort_on_failure:
            raise ValueError(
                f"{message}, so {game.name} was not launched. Turn off “Abort "
                "the launch if it fails” under Configure → Commands to launch "
                "anyway"
            )
        self.log("Launching anyway: the profile does not abort on failure", game.key)

    def _run_waiting(self, name: str, work: Callable[[], HookResult]) -> HookResult:
        """Run ``work`` on the pool; process events until it finished.

        processEvents rather than a local QEventLoop.exec(): exec() would also
        run deleteLater() requests posted outside it, deleting widgets the
        caller may still use. The task's finished signal wakes the wait.
        """
        box: dict[str, HookResult] = {}

        def store() -> HookResult:
            # The wait ends on the box, so fill it whatever work() does.
            try:
                box["result"] = work()
            except Exception as error:  # noqa: BLE001 - reported to the caller
                box["result"] = HookResult(
                    FAILED, error=str(error) or type(error).__name__
                )
            return box["result"]

        self.pre_launch_running = name
        try:
            self.pool.start(_HookTask(store, object(), self.signals))
            while "result" not in box:
                QCoreApplication.processEvents(
                    QEventLoop.AllEvents | QEventLoop.WaitForMoreEvents
                )
            return box["result"]
        finally:
            self.pre_launch_running = ""

    # Post-exit ----------------------------------------------------------------

    def post_exit_hook(
        self, game: GameEntry, profile: LaunchProfile, prefix: Path | None
    ) -> dict[str, Any] | None:
        """The ``post_exit_hook`` argument for SessionManager.start."""
        return post_exit_payload(
            profile.post_exit_command,
            profile.post_exit_timeout,
            hook_variables(game, profile, prefix, POST_EXIT),
            hook_directory(game),
            self.environment(),
        )

    def sessions_finished(self, records: Iterable[SessionRecord]) -> None:
        """Take the primary sessions SessionManager.take_finished returned."""
        for record in records:
            if record.kind != SessionKind.PRIMARY.value or not record.post_exit:
                continue
            if record.post_exit in FINAL:
                self._report(record, record.post_exit, record.post_exit_message)
            elif record.post_exit == PENDING:
                self.waiting[record.id] = record
            elif record.post_exit == RUNNING:
                self._report(
                    record,
                    FAILED,
                    "The post-exit command was interrupted when the session ended",
                )

    def sessions_polled(self, _active: Iterable[SessionRecord] = ()) -> None:
        """Start due post-exit commands whose game's backup is not running."""
        for record_id, record in list(self.waiting.items()):
            if self.backup_busy(record.game_key):
                continue
            del self.waiting[record_id]
            self._start(record)

    def wait_for_running(self, msecs: int = QUIT_WAIT_MS) -> bool:
        return self.pool.waitForDone(msecs)

    def _record_path(self, record: SessionRecord) -> Path:
        return self.records_dir / f"{record.id}.json"

    def _start(self, record: SessionRecord) -> None:
        path = self._record_path(record)
        hook = parse_record_hook(record.post_exit_hook)
        if hook is None:
            finish_post_exit(path, SKIPPED, "")
            return
        ended = record.ended_at or self.now()
        if self.now() - ended > STALE_AFTER:
            minutes = int((self.now() - ended) // 60)
            message = (
                "Post-exit command not run: the session ended "
                f"{minutes} minutes ago, while the launcher was not running"
            )
            if claim_post_exit(path) is not None:
                finish_post_exit(path, SKIPPED, message)
            self._report(record, SKIPPED, message)
            return
        base = self.environment()
        run = self.run

        def work() -> HookResult | None:
            claimed = claim_post_exit(path)
            if claimed is None:
                return None
            result = run_claimed_post_exit(claimed, hook, base, run)
            finish_post_exit(path, result.status, result.message("Post-exit command"))
            return result

        self.running.add(record.id)
        self.log(f"Running post-exit command: {hook['command']}", record.game_key)
        self.pool.start(_HookTask(work, record, self.signals))

    def _finished(self, token: object, result: HookResult | None) -> None:
        if not isinstance(token, SessionRecord):
            return  # a pre-launch command; _run_waiting has its result
        self.running.discard(token.id)
        if result is None:
            return
        for line in output_lines(result, POST_EXIT)[:-1]:
            self.log(line, token.game_key)
        self._report(token, result.status, result.message("Post-exit command"))

    def _report(self, record: SessionRecord, status: str, message: str) -> None:
        if not message:
            return
        self.log(message, record.game_key)
        if status in {FAILED, TIMED_OUT}:
            self.notify(f"{record.game_name}: {message}")
