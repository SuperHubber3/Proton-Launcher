# SPDX-License-Identifier: GPL-3.0-only
"""Tests for session tracking, the session worker and process matching."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from proton_launcher import session_worker, sessions
from proton_launcher.process_watcher import command_matches, find_matching_pids
from proton_launcher.sessions import (
    RuntimeDirectoryError,
    SessionKind,
    SessionManager,
    SessionRecord,
    runtime_root,
    secure_directory,
)

OLD = time.time() - 60 * 86400


def completed(stdout: str, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr="")


def unit_output(unit: str, state: str) -> str:
    # systemd prints properties in its own order, not the requested one.
    return f"ActiveState={state}\nId={unit}\n"


class TempTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)


class ManagerTest(TempTest):
    systemd = True

    def setUp(self):
        super().setUp()
        patcher = patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "run"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = self.new_manager()

    def new_manager(self) -> SessionManager:
        with patch.object(SessionManager, "_detect_systemd", return_value=self.systemd):
            return SessionManager()

    def write_record(self, session_id: str, *, old: bool = False, **fields) -> Path:
        record = {
            "id": session_id,
            "kind": SessionKind.PRIMARY.value,
            "game_key": "steam:x:42",
            "game_name": "Game",
            "prefix": "/tmp",
            "backend": "systemd",
            "unit": f"proton-launcher-primary-{session_id}.service",
            "phase": "running",
            "log_path": str(self.manager.logs_dir / f"{session_id}.log"),
            "started_at": 100.0,
            **fields,
        }
        path = self.manager.records_dir / f"{session_id}.json"
        path.write_text(json.dumps(record))
        if old:
            os.utime(path, (OLD, OLD))
        return path


class UnitStateTests(ManagerTest):
    def test_a_slow_systemctl_does_not_finish_live_sessions(self):
        path = self.write_record("live")
        unit = "proton-launcher-primary-live.service"
        answers = [
            subprocess.TimeoutExpired(["systemctl"], 3),
            completed(unit_output(unit, "active")),
            completed("", code=1),
            completed(unit_output(unit, "inactive")),
        ]
        with patch("proton_launcher.sessions.subprocess.run", side_effect=answers):
            # Timed out: the session stays listed and untouched.
            self.assertEqual([item.id for item in self.manager.active()], ["live"])
            self.assertEqual(json.loads(path.read_text())["phase"], "running")
            self.assertEqual(self.manager.take_finished(), [])
            # Answered active.
            self.assertEqual([item.id for item in self.manager.active()], ["live"])
            # systemctl failed: still unchanged.
            self.assertEqual([item.id for item in self.manager.active()], ["live"])
            self.assertEqual(self.manager.take_finished(), [])
            # Explicitly inactive: now it ended.
            self.assertEqual(self.manager.active(), [])
        self.assertEqual(json.loads(path.read_text())["phase"], "finished")
        self.assertEqual([item.id for item in self.manager.take_finished()], ["live"])

    def test_missing_unit_in_the_answer_is_not_an_end(self):
        self.write_record("a")
        self.write_record("b")
        output = unit_output("proton-launcher-primary-a.service", "failed")
        with patch(
            "proton_launcher.sessions.subprocess.run", return_value=completed(output)
        ):
            self.assertEqual([item.id for item in self.manager.active()], ["b"])
        self.assertEqual([item.id for item in self.manager.take_finished()], ["a"])

    def test_parses_several_units_in_any_property_order(self):
        output = (
            "Id=one.service\nActiveState=active\n\n"
            "ActiveState=inactive\nId=two.service\n\n"
            "Id=three.service\nActiveState=deactivating\n"
        )
        with patch(
            "proton_launcher.sessions.subprocess.run", return_value=completed(output)
        ):
            states = SessionManager._unit_states(
                ["one.service", "two.service", "three.service"]
            )
        self.assertEqual(
            states,
            {
                "one.service": "active",
                "two.service": "inactive",
                "three.service": "deactivating",
            },
        )

    def test_is_active_assumes_running_when_systemctl_fails(self):
        record = SessionRecord(
            "x", "primary", "k", "Game", "/tmp", "systemd", unit="x.service"
        )
        with patch(
            "proton_launcher.sessions.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["systemctl"], 3),
        ):
            self.assertTrue(self.manager.is_active(record))
        with patch(
            "proton_launcher.sessions.subprocess.run",
            return_value=completed(unit_output("x.service", "inactive")),
        ):
            self.assertFalse(self.manager.is_active(record))

    def test_cleanup_keeps_old_sessions_when_systemctl_fails(self):
        path = self.write_record("old", old=True, kind="followup")
        with patch(
            "proton_launcher.sessions.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["systemctl"], 3),
        ):
            self.manager.cleanup_old_records()
        self.assertTrue(path.exists())


class CleanupTests(ManagerTest):
    systemd = False

    def test_lock_files_are_removed_with_their_record(self):
        path = self.write_record(
            "done", old=True, phase="finished", playtime_counted=True
        )
        sessions.merge_record_fields(path, {"note": 1})
        os.utime(path, (OLD, OLD))
        log = self.manager.logs_dir / "done.log"
        log.write_text("output")
        lock = path.with_suffix(".lock")
        self.assertTrue(lock.exists())
        self.manager.cleanup_old_records()
        self.assertFalse(path.exists())
        self.assertFalse(lock.exists())
        self.assertFalse(log.exists())

    def test_orphan_lock_files_are_removed(self):
        orphan = self.manager.records_dir / "gone.lock"
        orphan.write_text("")
        live = self.write_record("live", backend="process-group")
        sessions.merge_record_fields(live, {"note": 1})
        self.manager.cleanup_old_records()
        self.assertFalse(orphan.exists())
        self.assertTrue(live.with_suffix(".lock").exists())

    def test_cleanup_skips_a_record_a_worker_is_updating(self):
        path = self.write_record(
            "busy", old=True, phase="finished", playtime_counted=True
        )
        with open(path.with_suffix(".lock"), "w") as lock:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
            self.manager.cleanup_old_records()
            self.assertTrue(path.exists())

    def test_old_uncounted_game_session_is_counted_before_removal(self):
        path = self.write_record(
            "u", old=True, backend="process-group", unit="", ended_at=160.0
        )
        self.manager.cleanup_old_records()
        self.assertTrue(path.exists())
        self.manager.active()
        [record] = self.manager.take_finished()
        self.assertEqual((record.id, record.ended_at), ("u", 160.0))
        self.manager.mark_playtime_counted(record)
        os.utime(path, (OLD, OLD))
        restarted = self.new_manager()
        self.assertFalse(path.exists())
        restarted.active()
        self.assertEqual(restarted.take_finished(), [])

    def test_old_finished_uncounted_session_survives_a_restart(self):
        path = self.write_record(
            "f", old=True, backend="process-group", phase="finished", ended_at=160.0
        )
        restarted = self.new_manager()
        self.assertTrue(path.exists())
        restarted.active()
        self.assertEqual([item.id for item in restarted.take_finished()], ["f"])

    def test_sessions_without_playtime_are_still_removed(self):
        followup = self.write_record(
            "f", old=True, backend="process-group", kind="followup", ended_at=160.0
        )
        unknown_end = self.write_record("n", old=True, backend="process-group")
        self.manager.cleanup_old_records()
        self.assertFalse(followup.exists())
        self.assertFalse(unknown_end.exists())


class RuntimeDirectoryTests(TempTest):
    def test_creates_a_private_directory(self):
        path = secure_directory(self.tmp / "private")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_tightens_an_own_directory_from_older_versions(self):
        path = self.tmp / "loose"
        path.mkdir(mode=0o755)
        path.chmod(0o755)
        secure_directory(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_refuses_a_symlink(self):
        target = self.tmp / "elsewhere"
        target.mkdir(mode=0o700)
        link = self.tmp / "link"
        link.symlink_to(target)
        with self.assertRaisesRegex(RuntimeDirectoryError, "symlink"):
            secure_directory(link)

    def test_refuses_a_file(self):
        path = self.tmp / "file"
        path.write_text("")
        with self.assertRaises(RuntimeDirectoryError):
            secure_directory(path)

    def test_refuses_a_directory_owned_by_someone_else(self):
        path = self.tmp / "foreign"
        path.mkdir(mode=0o700)
        with patch("proton_launcher.sessions.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(RuntimeDirectoryError, "belongs to user"):
                secure_directory(path)

    def test_fallback_without_xdg_runtime_dir_is_private(self):
        environment = {
            key: value for key, value in os.environ.items() if key != "XDG_RUNTIME_DIR"
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(sessions, "FALLBACK_RUNTIME_PARENT", self.tmp),
        ):
            root = runtime_root()
        base = self.tmp / f"proton-launcher-{os.getuid()}"
        self.assertEqual(root, base / "proton-launcher")
        for path in (base, root):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_fallback_refuses_a_planted_symlink(self):
        target = self.tmp / "attacker"
        target.mkdir(mode=0o777)
        (self.tmp / f"proton-launcher-{os.getuid()}").symlink_to(target)
        environment = {
            key: value for key, value in os.environ.items() if key != "XDG_RUNTIME_DIR"
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(sessions, "FALLBACK_RUNTIME_PARENT", self.tmp),
        ):
            with self.assertRaises(RuntimeDirectoryError):
                runtime_root()
        self.assertFalse((target / "proton-launcher").exists())


class SteamRequestTests(TempTest):
    def setUp(self):
        super().setUp()
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)

    def spec(self, program: str, arguments: list[str]) -> dict:
        return {
            "program": program,
            "arguments": arguments,
            "environment": dict(os.environ),
            "working_directory": str(self.tmp),
        }

    def test_request_that_becomes_the_steam_client_outlives_the_session(self):
        pid_file = self.tmp / "steam.pid"
        client = self.tmp / "steam"
        client.write_text(
            "#!/bin/sh\n" f'echo $$ > "{pid_file}"\n' "exec sleep 30\n",
        )
        client.chmod(0o755)
        payload = {
            "launch_spec": self.spec(str(client), ["steam://launch/42"]),
            "prefix": str(self.tmp / "prefix"),
            "systemd": False,
        }
        record = self.tmp / "record.json"
        record.write_text("{}")
        started = time.monotonic()
        with (
            patch.object(session_worker, "STEAM_LAUNCH_TIMEOUT", 0.5),
            patch.object(session_worker, "_prefix_pids", return_value=set()),
        ):
            code = session_worker._steam_managed(payload, record)
        # The give-up counts from the request, not from the request exiting.
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(code, 0)
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        pid = int(pid_file.read_text())
        try:
            self.assertGreater(sessions.process_start_ticks(pid), 0)
            # Outside this process group, so stopping the session spares it.
            self.assertNotEqual(os.getpgid(pid), os.getpgrp())
            self.assertNotEqual(os.getsid(pid), os.getsid(0))
        finally:
            os.kill(pid, signal.SIGKILL)
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass

    def test_request_uses_a_separate_systemd_scope(self):
        process = MagicMock()
        with patch.object(
            session_worker.subprocess, "Popen", return_value=process
        ) as popen:
            result = session_worker._start_steam_request(
                self.spec("/usr/bin/steam", ["steam://launch/42"]), True
            )
        self.assertIs(result, process)
        command = popen.call_args.args[0]
        self.assertEqual(command[:3], ["systemd-run", "--user", "--scope"])
        self.assertEqual(command[-2:], ["/usr/bin/steam", "steam://launch/42"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_request_falls_back_without_systemd_run(self):
        process = MagicMock()
        with patch.object(
            session_worker.subprocess,
            "Popen",
            side_effect=[FileNotFoundError("systemd-run"), process],
        ) as popen:
            result = session_worker._start_steam_request(
                self.spec("/usr/bin/steam", ["steam://launch/42"]), True
            )
        self.assertIs(result, process)
        self.assertEqual(
            popen.call_args.args[0], ["/usr/bin/steam", "steam://launch/42"]
        )
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_manager_tells_the_worker_about_systemd(self):
        with patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "run"),
            },
        ):
            with patch.object(SessionManager, "_detect_systemd", return_value=True):
                manager = SessionManager()
            payloads = []

            def capture(path, value):
                payloads.append(value)

            with (
                patch.object(manager, "_private_json", side_effect=capture),
                patch(
                    "proton_launcher.sessions.subprocess.run",
                    return_value=completed(""),
                ),
            ):
                from proton_launcher.models import LaunchSpec

                manager.start(
                    SessionKind.PRIMARY,
                    LaunchSpec("/usr/bin/steam", [], {}, str(self.tmp)),
                    "k",
                    "Game",
                    self.tmp / "prefix",
                    steam_managed=True,
                )
        spec = next(item for item in payloads if "launch_spec" in item)
        self.assertTrue(spec["systemd"])
        self.assertTrue(spec["steam_managed"])


class PrefixMatchingTests(TempTest):
    def make_process(self, proc: Path, pid: int, environ: str, cmdline: bytes):
        folder = proc / str(pid)
        folder.mkdir(parents=True)
        (folder / "environ").write_bytes(environ.encode() + b"\0")
        (folder / "cmdline").write_bytes(cmdline)
        (folder / "comm").write_text("wine64-preloader\n")

    def test_prefix_reached_through_a_symlink_matches(self):
        library = self.tmp / "library"
        prefix = library / "steamapps" / "compatdata" / "42"
        prefix.mkdir(parents=True)
        other = library / "steamapps" / "compatdata" / "43"
        other.mkdir()
        link = self.tmp / "games-link"
        link.symlink_to(library)
        proc = self.tmp / "proc"
        # Steam spelled the path through the symlink; the launcher did not.
        self.make_process(
            proc,
            100,
            f"A=1\0STEAM_COMPAT_DATA_PATH={link}/steamapps/compatdata/42/",
            b"Z:\\Games\\Game.exe\0",
        )
        self.make_process(
            proc, 200, f"STEAM_COMPAT_DATA_PATH={other}", b"Z:\\Games\\Game.exe\0"
        )
        self.make_process(proc, 300, "A=1", b"Z:\\Games\\Game.exe\0")
        self.assertEqual(session_worker._prefix_pids(prefix, proc), {100})
        link_prefix = link / "steamapps" / "compatdata" / "42"
        self.assertEqual(session_worker._prefix_pids(link_prefix, proc), {100})
        self.assertEqual(find_matching_pids("Game.exe", prefix, proc), {100})


class CommandMatchingTests(TempTest):
    def test_wrappers_naming_the_game_in_arguments_do_not_match(self):
        cases = [
            (
                b"python3\0/proton/proton\0waitforexitandrun\0/games/Game.exe\0",
                "proton",
            ),
            (
                b"/steam/reaper\0SteamLaunch\0AppId=42\0--\0/proton/proton\0"
                b"waitforexitandrun\0/games/Game.exe\0",
                "reaper",
            ),
            (b"C:\\windows\\system32\\steam.exe\0Z:\\games\\Game.exe\0", "steam.exe"),
            (b"gamescope\0-W\0800\0--\0/games/Game.exe\0", "gamescope"),
            (
                b"/runtime/_v2-entry-point\0--verb=waitforexitandrun\0--\0"
                b"/games/Game.exe\0",
                "_v2-entry-point",
            ),
        ]
        for cmdline, comm in cases:
            with self.subTest(comm=comm):
                self.assertFalse(command_matches(cmdline, comm + "\n", "Game.exe"))

    def test_the_game_process_matches(self):
        self.assertTrue(
            command_matches(b"Z:\\Games\\Game.exe\0-flag\0", "Game.exe\n", "game.exe")
        )
        self.assertTrue(
            command_matches(b"Z:\\Games\\Game.exe\0", "wine64-preloader\n", "Game.exe")
        )
        self.assertTrue(
            command_matches(
                b"C:\\Program Files\\Game\\Game.exe -windowed\0",
                "wine64-preloader\n",
                "Game.exe",
            )
        )
        self.assertTrue(command_matches(b"/games/cs2/cs2\0-steam\0", "cs2\n", "cs2"))

    def test_truncated_comm_matches(self):
        self.assertTrue(
            command_matches(b"\0", "VeryLongGameNam\n", "VeryLongGameName.exe")
        )
        self.assertFalse(command_matches(b"\0", "VeryLongGame\n", "VeryLongGameX"))

    def test_executable_link_matches(self):
        self.assertTrue(
            command_matches(b"renamed\0", "renamed\n", "realgame", "/opt/realgame")
        )
        self.assertTrue(
            command_matches(
                b"renamed\0", "renamed\n", "realgame", "/opt/realgame (deleted)"
            )
        )

    def test_scripts_match_by_script_name(self):
        self.assertTrue(
            command_matches(b"/bin/bash\0./cs2.sh\0-steam\0", "bash\n", "cs2.sh")
        )
        self.assertFalse(
            command_matches(b"/bin/bash\0./cs2.sh\0-steam\0", "bash\n", "cs2")
        )
        self.assertTrue(
            command_matches(
                b"python3.13\0-u\0/opt/tool.py\0", "python3.13\n", "tool.py"
            )
        )
        self.assertFalse(
            command_matches(b"/usr/bin/sh\0-c\0exit\0", "sh\n", "Game.exe")
        )

    def test_find_matching_pids_reads_the_executable_link(self):
        proc = self.tmp / "proc"
        folder = proc / "300"
        folder.mkdir(parents=True)
        (folder / "environ").write_bytes(b"PROTON_LAUNCHER_SESSION_ID=s\0")
        (folder / "cmdline").write_bytes(b"launcher-title\0")
        (folder / "comm").write_text("launcher-title\n")
        binary = self.tmp / "realgame"
        binary.touch()
        (folder / "exe").symlink_to(binary)
        self.assertEqual(
            find_matching_pids("realgame", None, proc, session_id="s"), {300}
        )


if __name__ == "__main__":
    unittest.main()
