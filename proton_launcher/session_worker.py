# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .exit_backups import after_session_exit
from .launch_hooks import after_exit_in_worker
from .process_watcher import PrefixMatcher, find_matching_pids
from .sessions import merge_record_fields, process_start_ticks

# Steam can spend minutes on shader compilation, prefix maintenance, or a
# game's own launcher before the first prefix process appears.
STEAM_LAUNCH_TIMEOUT = 300.0


# How often a waiting follow-up checks that its game session still runs.
PARENT_CHECK_INTERVAL = 2.0


def _update_record(path: Path, phase: str) -> None:
    _merge(path, {"phase": phase})


def _merge(path: Path, fields: dict[str, Any]) -> None:
    try:
        merge_record_fields(path, fields)
    except OSError, ValueError, TypeError:
        pass


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _parent_finished(record: Path) -> bool:
    """True when this follow-up's linked game session has ended.

    The manager cancels orphaned follow-ups only while its window runs; this
    check lets the worker give up on its own after the window was closed.
    """
    parent_id = str(_read_json(record).get("parent_id", ""))
    if not parent_id:
        return False
    parent = _read_json(record.with_name(f"{parent_id}.json"))
    if not parent:
        return True
    if parent.get("phase") == "finished":
        return True
    if parent.get("backend") == "systemd" and parent.get("unit"):
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", str(parent["unit"])],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except OSError, subprocess.TimeoutExpired:
            return False
        return result.stdout.strip() not in {"active", "activating", "reloading"}
    pid = int(parent.get("pid") or 0)
    ticks = int(parent.get("start_ticks") or 0)
    return bool(pid and ticks and process_start_ticks(pid) != ticks)


def _redirect_log(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(descriptor, 1)
    os.dup2(descriptor, 2)
    if descriptor > 2:
        os.close(descriptor)


def _run_and_record_exit(spec: dict[str, Any], record: Path) -> int:
    """Run the game as a child so its exit time can be recorded for playtime."""
    program = str(spec["program"])
    arguments = [str(item) for item in spec.get("arguments", [])]
    environment = {str(key): str(value) for key, value in spec["environment"].items()}
    print("$", " ".join([program, *arguments]), flush=True)
    child = subprocess.Popen(
        [program, *arguments],
        cwd=str(spec["working_directory"]),
        env=environment,
    )

    def forward(signum, _frame) -> None:
        # systemd signals the whole control group already; the fallback
        # backend signals the process group. Forwarding covers a direct kill.
        try:
            child.send_signal(signum)
        except ProcessLookupError:
            pass

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, forward)
    while True:
        try:
            code = child.wait()
            break
        except InterruptedError:
            continue
    # The exit code shows in the launch history.
    _merge(record, {"ended_at": time.time(), "exit_code": code})
    return code


def _exec(spec: dict[str, Any]) -> None:
    program = str(spec["program"])
    arguments = [str(item) for item in spec.get("arguments", [])]
    environment = {str(key): str(value) for key, value in spec["environment"].items()}
    os.chdir(str(spec["working_directory"]))
    print("$", " ".join([program, *arguments]), flush=True)
    os.execvpe(program, [program, *arguments], environment)


def _wait_and_exec(payload: dict[str, Any], record: Path) -> None:
    watch = payload["watch"]
    target = str(watch["target"])
    raw_prefix = str(watch["prefix"])
    prefix = Path(raw_prefix) if raw_prefix else None
    session_id = str(watch.get("session_id", ""))
    baseline = {int(item) for item in watch.get("baseline", [])}
    location = str(prefix) if prefix is not None else "all host processes"
    print(f"Watching for {target} in {location}", flush=True)
    next_parent_check = time.monotonic() + PARENT_CHECK_INTERVAL
    while True:
        launched = find_matching_pids(target, prefix, session_id=session_id) - baseline
        if launched:
            break
        if time.monotonic() >= next_parent_check:
            if _parent_finished(record):
                print(
                    f"The game session ended before {target} appeared; "
                    "cancelling the follow-up",
                    flush=True,
                )
                return
            next_parent_check = time.monotonic() + PARENT_CHECK_INTERVAL
        time.sleep(0.25)
    delay = float(watch.get("delay_seconds", 0))
    print(
        f"Detected {target} (PID {min(launched)}); waiting {delay:g} seconds",
        flush=True,
    )
    deadline = time.monotonic() + delay
    while True:
        # Check before every wait and once more right before starting, so a game
        # that exits during the delay cancels the follow-up.
        if _parent_finished(record):
            print(
                "The game session ended before the follow-up started; " "cancelling it",
                flush=True,
            )
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(PARENT_CHECK_INTERVAL, remaining))
    _update_record(record, "running")
    _exec(payload["launch_spec"])


def _start_steam_request(
    spec: dict[str, Any], use_systemd: bool
) -> subprocess.Popen | None:
    """Send the steam:// request without making it part of this session.

    When the Steam client is not running, the request command becomes the
    client itself. Left in this worker's control group or process group, it
    would be killed with the session, and the session could not tell the
    request apart from the game. A separate systemd scope (or, without systemd,
    a separate session) keeps the client alive after this session ends.
    """
    command = [str(spec["program"]), *[str(item) for item in spec.get("arguments", [])]]
    environment = {str(key): str(value) for key, value in spec["environment"].items()}
    options: dict[str, Any] = {
        "cwd": str(spec["working_directory"]),
        "env": environment,
        "stdin": subprocess.DEVNULL,
        # The client's own output would otherwise fill this session's log for
        # as long as Steam runs.
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
    }
    print("$", " ".join(command), flush=True)
    if use_systemd:
        scoped = ["systemd-run", "--user", "--scope", "--collect", "--quiet", "--"]
        try:
            return subprocess.Popen([*scoped, *command], **options)
        except OSError as error:
            print(
                f"Could not start a separate systemd scope ({error}); "
                "starting the Steam request directly",
                flush=True,
            )
    try:
        return subprocess.Popen(command, **options)
    except OSError as error:
        print(f"Could not send the Steam request: {error}", flush=True)
        return None


def _steam_managed(payload: dict[str, Any], record: Path) -> int:
    spec = payload["launch_spec"]
    prefix = Path(payload["prefix"])
    baseline = _prefix_pids(prefix)
    tracked: set[int] = set()
    stopping = False

    def terminate(_signal, _frame) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, terminate)
    request = _start_steam_request(spec, bool(payload.get("systemd")))
    if request is None:
        return 1
    # Counted from sending the request: with the client not yet running, the
    # request command is the client and does not exit.
    deadline = time.monotonic() + STEAM_LAUNCH_TIMEOUT
    empty_since: float | None = None
    running_reported = False
    request_reported = False
    while True:
        if not request_reported and request.poll() is not None:
            request_reported = True
            if request.returncode:
                print(
                    f"The Steam request exited with code {request.returncode}",
                    flush=True,
                )
        current = _prefix_pids(prefix) - baseline
        tracked |= current
        if current:
            if not running_reported:
                _update_record(record, "running")
                running_reported = True
            empty_since = None
        elif tracked:
            empty_since = empty_since or time.monotonic()
            if time.monotonic() - empty_since >= 2:
                return 0
        elif time.monotonic() >= deadline:
            # Steam may still be compiling shaders or showing a launcher, so
            # this allows minutes before giving up.
            print(
                f"No game process appeared in {prefix} within "
                f"{STEAM_LAUNCH_TIMEOUT:.0f} seconds of the Steam request; "
                "giving up on this session. The game may still start through "
                "Steam.",
                flush=True,
            )
            return 0
        if stopping:
            for pid in _prefix_pids(prefix) - baseline:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            time.sleep(2)
            for pid in _prefix_pids(prefix) - baseline:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            return 0
        time.sleep(0.25)


def _prefix_pids(prefix: Path, proc_root: Path = Path("/proc")) -> set[int]:
    matcher = PrefixMatcher(prefix)
    result: set[int] = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if matcher.matches((entry / "environ").read_bytes().split(b"\0")):
                result.add(int(entry.name))
        except OSError:
            continue
    return result


def run(spec_path: Path) -> int:
    payload = json.loads(spec_path.read_text())
    spec_path.unlink(missing_ok=True)
    record = Path(payload["record_path"])
    _redirect_log(Path(payload["log_path"]))
    if payload.get("watch"):
        _wait_and_exec(payload, record)
        return 0
    _update_record(record, "running")
    if payload.get("steam_managed"):
        code = _steam_managed(payload, record)
        _merge(record, {"ended_at": time.time()})
        # Steam's game is not in this session; _steam_managed already waited
        # for the prefix's processes to end.
        after_session_exit(payload, record, wait_for_processes=False)
        # The post-exit command runs after the save backup.
        after_exit_in_worker(payload, record)
        return code
    if payload.get("track_exit"):
        code = _run_and_record_exit(payload["launch_spec"], record)
        after_session_exit(payload, record)
        after_exit_in_worker(payload, record)
        return code
    _exec(payload["launch_spec"])
    return 0


def main() -> int:
    if len(sys.argv) != 2:
        print(
            "Usage: python -m proton_launcher.session_worker SPEC.json", file=sys.stderr
        )
        return 2
    try:
        return run(Path(sys.argv[1]))
    except Exception as exc:
        print(f"Session worker failed: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
