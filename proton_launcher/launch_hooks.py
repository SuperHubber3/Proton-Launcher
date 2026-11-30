# SPDX-License-Identifier: GPL-3.0-only
"""Host commands around a launch: pre-launch, post-exit, and a custom wrapper.

These run arbitrary programs on the user's machine, outside the Wine prefix
and outside any container:

- The **pre-launch command** runs in the launcher, off the GUI thread, before
  anything else of the launch happens. It runs through ``/bin/sh -c``, so it
  is shell syntax (``&&``, pipes, quoting, ``$VARIABLES``). The launch is
  described by ``PL_*`` environment variables instead of text pasted into the
  command, so a game name with quotes in it cannot change what runs: write
  ``"$PL_GAME_NAME"``.
- The **post-exit command** runs the same way after the game's session ends,
  in the session worker (so it also runs when the launcher window is closed),
  after the save backup. A session stopped from the launcher is left for the
  launcher, which runs it when it notices the finished session: systemd
  kills the worker seconds after a stop. The record's ``post_exit`` field
  makes it run once: whoever moves it from ``pending`` to ``running`` under
  the record lock runs it.
- The **wrapper** is a program and its arguments placed in front of the game
  command. It is split like a shell would split it (:func:`shlex.split`) but
  never run through a shell, so ``;`` or ``&&`` are refused.

Nothing here imports Qt: the session worker uses it.
"""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import GameEntry, LaunchProfile

# Profile fields of this feature. The command fields run code; they never come
# in from outside (profile import, ProtonDB reports) without the user's say.
COMMAND_FIELDS = ("pre_launch_command", "post_exit_command", "wrapper_command")
HOOK_FIELDS = (
    "pre_launch_command",
    "pre_launch_abort_on_failure",
    "pre_launch_timeout",
    "post_exit_command",
    "post_exit_timeout",
    "wrapper_command",
)
FIELD_LABELS = {
    "pre_launch_command": "Pre-launch command",
    "pre_launch_abort_on_failure": "Abort the launch if the pre-launch command fails",
    "pre_launch_timeout": "Pre-launch timeout (seconds)",
    "post_exit_command": "Post-exit command",
    "post_exit_timeout": "Post-exit timeout (seconds)",
    "wrapper_command": "Wrapper command",
}

DEFAULT_TIMEOUT = 60
MIN_TIMEOUT = 1
MAX_TIMEOUT = 3600
# After a timeout: SIGTERM to the command's process group, then SIGKILL.
KILL_GRACE = 3.0
# Output kept from one command, from its end.
OUTPUT_LIMIT = 64_000
SHELL = "/bin/sh"
# The launcher does not run a post-exit command for a session that ended
# longer ago than this (a worker that was killed, found the next day).
STALE_AFTER = 15 * 60

# Session record values of ``post_exit``.
PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
TIMED_OUT = "timeout"
SKIPPED = "skipped"
FINAL = frozenset({DONE, FAILED, TIMED_OUT, SKIPPED})

PRE_LAUNCH = "pre-launch"
POST_EXIT = "post-exit"
SHELL_OPERATORS = frozenset({";", "&&", "||", "|", "&", ">", "<", ">>", "|&"})


def valid_timeout(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_TIMEOUT <= value <= MAX_TIMEOUT
    )


def configured_commands(values: Mapping[str, Any]) -> dict[str, str]:
    """The non-empty command fields of a profile dict, by field name."""
    return {
        name: values[name].strip()
        for name in COMMAND_FIELDS
        if isinstance(values.get(name), str) and values[name].strip()
    }


def describe_commands(commands: Mapping[str, str]) -> list[str]:
    return [f"{FIELD_LABELS[name]}: {value}" for name, value in commands.items()]


# Wrapper -----------------------------------------------------------------------


def wrapper_arguments(
    profile: LaunchProfile, which: Callable[[str], str | None] | None = None
) -> list[str]:
    """The profile's wrapper as argument list, its program resolved.

    Placed by the runner after GameMode and before MangoHud:
    ``[switcherooctl launch] [gamescope … --] [gamemoderun] WRAPPER [mangohud]
    proton …`` (or the Steam Linux Runtime entry point), so the wrapper runs
    inside Gamescope and applies to the game rather than the compositor.
    """
    text = profile.wrapper_command.strip()
    if not text:
        return []
    try:
        arguments = shlex.split(text)
    except ValueError as error:
        raise ValueError(f"The wrapper command cannot be split: {error}") from error
    if arguments and arguments[-1] == "%command%":
        # Pasted from Steam's launch options; the game command goes there.
        arguments.pop()
    if not arguments:
        return []
    if "%command%" in arguments:
        raise ValueError(
            "The wrapper command can contain %command% only at its end; put "
            "game arguments in the Arguments field"
        )
    operators = [item for item in arguments if item in SHELL_OPERATORS]
    if operators:
        raise ValueError(
            "The wrapper command is a program and its arguments, not a shell "
            f"command ({operators[0]} is not allowed). Use the pre-launch "
            "command for shell syntax"
        )
    program = arguments[0]
    if "/" in program:
        path = Path(os.path.expanduser(program))
        if not (path.is_file() and os.access(path, os.X_OK)):
            raise ValueError(f"The wrapper program is not an executable file: {path}")
        resolved = str(path)
    else:
        found = (which or shutil.which)(program)
        if not found:
            raise ValueError(
                f"The wrapper program {program} is not installed or not in PATH"
            )
        resolved = found
    return [resolved, *arguments[1:]]


# Environment -------------------------------------------------------------------


def launch_method(profile: LaunchProfile) -> str:
    if profile.launch_through_steam:
        return "steam"
    if profile.use_native_runtime:
        return "native"
    return "proton"


def hook_variables(
    game: GameEntry, profile: LaunchProfile, prefix: Path | None, phase: str
) -> dict[str, str]:
    """``PL_*`` variables that describe the launch to a hook command."""
    if profile.mode == "executable":
        executable = (
            str(Path(os.path.expanduser(profile.executable.strip())))
            if profile.executable.strip()
            else ""
        )
    else:
        executable = profile.command.strip()
    method = launch_method(profile)
    return {
        "PL_HOOK": phase,
        "PL_GAME_NAME": game.name,
        "PL_GAME_KEY": game.key,
        "PL_GAME_SOURCE": game.source.value,
        "PL_STEAM_APP_ID": str(game.app_id) if game.source.is_steam else "",
        "PL_PROFILE": profile.name,
        "PL_PROFILE_ID": profile.id,
        "PL_LAUNCH_METHOD": method,
        # Native games have no Wine prefix.
        "PL_PREFIX": "" if method == "native" or prefix is None else str(prefix),
        "PL_INSTALL_DIR": str(game.install_dir) if game.install_dir else "",
        "PL_EXE": executable,
    }


def hook_directory(game: GameEntry) -> str:
    """Hooks start in the game's install folder, or the home folder."""
    if game.install_dir and game.install_dir.is_dir():
        return str(game.install_dir)
    return str(Path.home())


# Running -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HookResult:
    status: str  # DONE, FAILED or TIMED_OUT
    exit_code: int | None = None
    output: str = ""
    duration: float = 0.0
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == DONE

    def message(self, label: str) -> str:
        """One line for the console and the session log."""
        seconds = f"{self.duration:.1f} s"
        if self.status == DONE:
            return f"{label} finished ({seconds})"
        if self.status == TIMED_OUT:
            return f"{label} timed out after {seconds} and was stopped"
        if self.error:
            return f"{label} could not run: {self.error}"
        if self.exit_code is not None and self.exit_code < 0:
            return f"{label} was killed by signal {-self.exit_code}"
        hint = " (command not found)" if self.exit_code == 127 else ""
        return f"{label} failed with exit code {self.exit_code}{hint}"


def _signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except ProcessLookupError, PermissionError:
        pass


def run_hook(
    command: str,
    environment: Mapping[str, str],
    timeout: float,
    cwd: str | None = None,
) -> HookResult:
    """Run ``command`` through ``/bin/sh -c``; never raises.

    Output goes to an unnamed temporary file rather than a pipe, so a program
    the command leaves running in the background (``obs &``) neither blocks
    this call nor dies with it. On timeout the command's process group is
    stopped, background programs included.
    """
    started = time.monotonic()
    try:
        output = tempfile.TemporaryFile()
    except OSError as error:
        # ENOSPC, EMFILE: a failed result like a Popen error, not an exception.
        return HookResult(FAILED, error=error.strerror or str(error))
    with output:
        try:
            process = subprocess.Popen(
                [SHELL, "-c", command],
                env=dict(environment),
                cwd=cwd or None,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            return HookResult(FAILED, error=error.strerror or str(error))
        status = DONE
        try:
            code = process.wait(timeout=max(0.1, float(timeout)))
        except subprocess.TimeoutExpired:
            status = TIMED_OUT
            _signal_group(process.pid, signal.SIGTERM)
            try:
                code = process.wait(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                _signal_group(process.pid, signal.SIGKILL)
                code = process.wait()
        duration = time.monotonic() - started
        output.seek(0, os.SEEK_END)
        size = output.tell()
        output.seek(max(0, size - OUTPUT_LIMIT))
        text = output.read().decode(errors="replace")
    if status == DONE and code != 0:
        status = FAILED
    return HookResult(status, code, text.rstrip("\n"), duration)


def output_lines(result: HookResult, label: str) -> list[str]:
    """Console lines: the command's output, then the result."""
    lines = [f"[{label}] {line}" for line in result.output.splitlines()]
    lines.append(result.message(label.capitalize()))
    return lines


# Post-exit hook on the session record -----------------------------------------


def post_exit_payload(
    command: str,
    timeout: int,
    variables: Mapping[str, str],
    cwd: str,
    base_environment: Mapping[str, str],
) -> dict[str, Any] | None:
    """What SessionManager.start stores for the worker; None without a command."""
    if not command.strip():
        return None
    return {
        "command": command.strip(),
        "timeout": int(timeout),
        "variables": dict(variables),
        "cwd": cwd,
        # The worker runs under systemd, whose environment lacks the
        # desktop session's (DISPLAY, WAYLAND_DISPLAY, D-Bus address).
        "environment": dict(base_environment),
    }


def record_hook(payload: Mapping[str, Any]) -> str:
    """The part of the hook kept on the session record for the launcher."""
    return json.dumps(
        {
            "command": payload["command"],
            "timeout": payload["timeout"],
            "variables": payload["variables"],
            "cwd": payload["cwd"],
        },
        sort_keys=True,
    )


def parse_record_hook(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("command"), str)
        or not value["command"].strip()
    ):
        return None
    variables = value.get("variables")
    timeout = value.get("timeout")
    return {
        "command": value["command"],
        "timeout": timeout if valid_timeout(timeout) else DEFAULT_TIMEOUT,
        "variables": (
            {str(key): str(item) for key, item in variables.items()}
            if isinstance(variables, dict)
            else {}
        ),
        "cwd": str(value.get("cwd") or ""),
    }


def _read_record(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, value: dict[str, Any]) -> None:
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


def claim_post_exit(record_path: Path) -> dict[str, Any] | None:
    """Move the record's post-exit hook from pending to running.

    Uses the record's lock file (see sessions.merge_record_fields), so only
    one of the worker and the launcher wins. Returns the record when this
    caller won.
    """
    if not record_path.exists():
        return None
    lock_path = record_path.with_suffix(".lock")
    try:
        with open(lock_path, "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = _read_record(record_path)
            if data.get("post_exit") != PENDING:
                return None
            data["post_exit"] = RUNNING
            _write_json(record_path, data)
            return data
    except OSError:
        return None


def finish_post_exit(record_path: Path, status: str, message: str) -> None:
    from .sessions import merge_record_fields

    if not record_path.exists():
        return
    try:
        merge_record_fields(
            record_path, {"post_exit": status, "post_exit_message": message}
        )
    except OSError, ValueError, TypeError:
        pass


def _exit_code_text(record: Mapping[str, Any]) -> str:
    code = record.get("exit_code")
    return str(code) if isinstance(code, int) and not isinstance(code, bool) else ""


def run_claimed_post_exit(
    record: Mapping[str, Any],
    hook: Mapping[str, Any],
    base_environment: Mapping[str, str],
    run: Callable[..., HookResult] = run_hook,
) -> HookResult:
    environment = {
        **base_environment,
        **hook.get("variables", {}),
        "PL_HOOK": POST_EXIT,
        "PL_SESSION_ID": str(record.get("id", "")),
        "PL_EXIT_CODE": _exit_code_text(record),
    }
    return run(
        str(hook["command"]),
        environment,
        hook.get("timeout", DEFAULT_TIMEOUT),
        str(hook.get("cwd") or "") or None,
    )


def after_exit_in_worker(
    payload: Mapping[str, Any],
    record_path: Path,
    run: Callable[..., HookResult] = run_hook,
) -> HookResult | None:
    """Run in the session worker after the save backup; never raises.

    Returns None when there is nothing to run or the session was stopped
    (the launcher runs it then).
    """
    try:
        hook = payload.get("post_exit")
        if not isinstance(hook, dict) or not str(hook.get("command", "")).strip():
            return None
        if _read_record(record_path).get("phase") == "stopping":
            print(
                "Post-exit command left to the launcher: the session was stopped",
                flush=True,
            )
            return None
        record = claim_post_exit(record_path)
        if record is None:
            return None
        print(f"Running post-exit command: {hook['command']}", flush=True)
        result = run_claimed_post_exit(
            record, hook, hook.get("environment") or os.environ, run
        )
        for line in output_lines(result, POST_EXIT):
            print(line, flush=True)
        finish_post_exit(
            record_path, result.status, result.message("Post-exit command")
        )
        return result
    except Exception as error:  # noqa: BLE001 - must not fail the session
        print(f"Post-exit command failed: {error}", flush=True)
        return None
