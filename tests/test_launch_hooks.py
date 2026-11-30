# SPDX-License-Identifier: GPL-3.0-only
"""Pre-launch and post-exit commands and the wrapper (no Qt)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher import launch_hooks, session_worker
from proton_launcher.launch_history import (
    PROFILE_FIELDS,
    LaunchRecord,
    profile_from_record,
)
from proton_launcher.launch_hooks import (
    DONE,
    FAILED,
    PENDING,
    RUNNING,
    TIMED_OUT,
    HookResult,
    after_exit_in_worker,
    claim_post_exit,
    hook_variables,
    parse_record_hook,
    post_exit_payload,
    run_hook,
    wrapper_arguments,
)
from proton_launcher.launch_hooks_controller import launch_notes
from proton_launcher.models import GameEntry, GameSource, LaunchProfile
from proton_launcher.profile_transfer import (
    DROPPED_COMMANDS_NOTE,
    export_profile,
    exported_commands,
    import_profile,
)
from proton_launcher.profiles import ConfigValidator, default_config
from proton_launcher.protondb_reports import (
    Report,
    profile_from_report,
    report_base_profile,
)
from proton_launcher.runner import build_launch_spec, build_steam_launch_spec
from proton_launcher.sessions import SessionKind, SessionManager, SessionRecord

TOOLS = {
    "gamescope": "/usr/bin/gamescope",
    "gamemoderun": "/usr/bin/gamemoderun",
    "mangohud": "/usr/bin/mangohud",
    "mangoapp": "/usr/bin/mangoapp",
    "obs-gamecapture": "/usr/bin/obs-gamecapture",
    "taskset": "/usr/bin/taskset",
}
COMMANDS = {
    "pre_launch_command": "mount-games",
    "post_exit_command": "notify-send done",
    "wrapper_command": "obs-gamecapture",
}


class TempTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def proton_game(self) -> tuple[GameEntry, Path, Path]:
        proton = self.tmp / "proton"
        proton.touch()
        executable = self.tmp / "game.exe"
        executable.touch()
        steam = self.tmp / "Steam"
        steam.mkdir()
        install = self.tmp / "Install"
        install.mkdir()
        game = GameEntry(GameSource.STEAM, 42, 'Game\'s "Name"', steam, steam, install)
        return game, proton, executable


class WrapperTests(TempTestCase):
    def test_wrapper_is_split_without_a_shell_and_resolved(self):
        profile = LaunchProfile("", "", "", wrapper_command="taskset -c '0-7'")
        self.assertEqual(
            wrapper_arguments(profile, TOOLS.get), ["/usr/bin/taskset", "-c", "0-7"]
        )
        pasted = LaunchProfile("", "", "", wrapper_command="obs-gamecapture %command%")
        self.assertEqual(
            wrapper_arguments(pasted, TOOLS.get), ["/usr/bin/obs-gamecapture"]
        )
        self.assertEqual(wrapper_arguments(LaunchProfile("", "", ""), TOOLS.get), [])

    def test_wrapper_rejects_shell_syntax_and_missing_programs(self):
        for text, message in (
            ("taskset -c 0 ; rm -rf x", "not a shell command"),
            ("nice && obs", "not a shell command"),
            ("obs %command% -x", "%command%"),
            ("missing-tool", "not installed"),
            ("'unclosed", "cannot be split"),
            (str(self.tmp / "nope"), "not an executable file"),
        ):
            with self.subTest(text=text):
                profile = LaunchProfile("", "", "", wrapper_command=text)
                with self.assertRaisesRegex(ValueError, message):
                    wrapper_arguments(profile, TOOLS.get)

    def test_absolute_wrapper_path(self):
        tool = self.tmp / "my wrapper"
        tool.write_text('#!/bin/sh\nexec "$@"\n')
        tool.chmod(0o755)
        profile = LaunchProfile("", "", "", wrapper_command=f"'{tool}' --x")
        self.assertEqual(wrapper_arguments(profile), [str(tool), "--x"])

    def test_order_with_gamemode_and_mangohud(self):
        game, proton, executable = self.proton_game()
        profile = LaunchProfile(
            "id",
            "P",
            game.key,
            str(proton),
            executable=str(executable),
            enable_gamemode=True,
            enable_mangohud=True,
            wrapper_command="obs-gamecapture",
        )
        with patch("proton_launcher.runner.shutil.which", side_effect=TOOLS.get):
            spec = build_launch_spec(game, profile)
        self.assertEqual(
            [spec.program, *spec.arguments],
            [
                "/usr/bin/gamemoderun",
                "/usr/bin/obs-gamecapture",
                "/usr/bin/mangohud",
                str(proton),
                "run",
                str(executable),
            ],
        )

    def test_wrapper_runs_inside_gamescope(self):
        game, proton, executable = self.proton_game()
        profile = LaunchProfile(
            "id",
            "P",
            game.key,
            str(proton),
            executable=str(executable),
            enable_gamescope=True,
            enable_gamemode=True,
            enable_mangohud=True,
            wrapper_command="taskset -c 0-7",
        )
        with patch("proton_launcher.runner.shutil.which", side_effect=TOOLS.get):
            spec = build_launch_spec(game, profile)
        command = [spec.program, *spec.arguments]
        self.assertEqual(command[0], "/usr/bin/gamescope")
        separator = command.index("--")
        self.assertEqual(
            command[separator + 1 :],
            [
                "/usr/bin/gamemoderun",
                "/usr/bin/taskset",
                "-c",
                "0-7",
                str(proton),
                "run",
                str(executable),
            ],
        )

    def test_wrapper_goes_outside_the_native_runtime_entry_point(self):
        library = self.tmp / "Library"
        install = library / "steamapps" / "common" / "Game"
        executable = install / "game.sh"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\n")
        executable.chmod(0o755)
        runtime = library / "steamapps" / "common" / "SteamLinuxRuntime_sniper"
        runtime.mkdir(parents=True)
        (runtime / "_v2-entry-point").touch()
        game = GameEntry(
            GameSource.STEAM,
            730,
            "Native",
            self.tmp / "Steam",
            library,
            install,
            linux_runtime="SteamLinuxRuntime_sniper",
            linux_runtime_dir=runtime,
        )
        profile = LaunchProfile(
            "n",
            "Native",
            game.key,
            use_native_runtime=True,
            executable=str(executable),
            enable_gamemode=True,
            wrapper_command="obs-gamecapture",
        )
        with patch("proton_launcher.runner.shutil.which", side_effect=TOOLS.get):
            spec = build_launch_spec(game, profile)
        self.assertEqual(
            [spec.program, *spec.arguments],
            [
                "/usr/bin/gamemoderun",
                "/usr/bin/obs-gamecapture",
                str(runtime / "_v2-entry-point"),
                "--verb=waitforexitandrun",
                "--",
                str(executable),
            ],
        )

    def test_follow_up_does_not_use_the_wrapper(self):
        from proton_launcher.runner import build_followup_launch_spec

        game, proton, executable = self.proton_game()
        profile = LaunchProfile(
            "id",
            "P",
            game.key,
            str(proton),
            executable=str(executable),
            wrapper_command="obs-gamecapture",
            followup_enabled=True,
            followup_executable=str(executable),
        )
        with patch("proton_launcher.runner.shutil.which", side_effect=TOOLS.get):
            spec = build_followup_launch_spec(game, profile)
        self.assertEqual(spec.program, str(proton))

    def test_wemod_game_side_gets_the_wrapper(self):
        tool = self.tmp / "Proton"
        tool.mkdir()
        proton = tool / "proton"
        proton.touch()
        wemod = self.tmp / "wemod"
        wemod.touch()
        wemod_exe = self.tmp / "wemod_data" / "wemod_bin" / "WeMod.exe"
        wemod_exe.parent.mkdir(parents=True)
        wemod_exe.touch()
        executable = self.tmp / "game.exe"
        executable.touch()
        steam = self.tmp / "Steam"
        steam.mkdir()
        game = GameEntry(GameSource.SHORTCUT, 42, "Game", steam, steam)
        profile = LaunchProfile(
            "id",
            "WeMod",
            game.key,
            str(proton),
            executable=str(executable),
            launch_wemod=True,
            wrapper_command="obs-gamecapture",
        )
        with patch("proton_launcher.runner.shutil.which", side_effect=TOOLS.get):
            spec = build_launch_spec(game, profile, wemod_path=str(wemod))
        self.assertEqual(
            json.loads(spec.environment["PL_GAME_WRAPPER_ARGUMENTS"]),
            ["/usr/bin/obs-gamecapture"],
        )

    def test_steam_launch_ignores_the_wrapper_and_says_so(self):
        game, _proton, _executable = self.proton_game()
        game.source = GameSource.SHORTCUT
        profile = LaunchProfile(
            "id",
            "P",
            game.key,
            launch_through_steam=True,
            wrapper_command="obs-gamecapture",
        )
        with patch(
            "proton_launcher.runner.steam_client_command", return_value=["/bin/true"]
        ):
            spec = build_steam_launch_spec(game, profile)
        self.assertEqual(spec.program, "/bin/true")
        self.assertNotIn("obs-gamecapture", " ".join(spec.arguments))
        (note,) = launch_notes(profile)
        self.assertIn("does not apply to Launch through Steam", note)
        self.assertEqual(launch_notes(LaunchProfile("", "", "")), [])


class HookRunTests(TempTestCase):
    def test_variables_describe_the_launch(self):
        game, proton, executable = self.proton_game()
        profile = LaunchProfile(
            "pid", "Fast", game.key, str(proton), executable=str(executable)
        )
        values = hook_variables(game, profile, self.tmp / "pfx", "pre-launch")
        self.assertEqual(values["PL_GAME_NAME"], game.name)
        self.assertEqual(values["PL_GAME_KEY"], game.key)
        self.assertEqual(values["PL_STEAM_APP_ID"], "42")
        self.assertEqual(values["PL_PROFILE"], "Fast")
        self.assertEqual(values["PL_PREFIX"], str(self.tmp / "pfx"))
        self.assertEqual(values["PL_INSTALL_DIR"], str(game.install_dir))
        self.assertEqual(values["PL_EXE"], str(executable))
        self.assertEqual(values["PL_LAUNCH_METHOD"], "proton")
        native = LaunchProfile("n", "N", game.key, use_native_runtime=True)
        self.assertEqual(hook_variables(game, native, self.tmp, "x")["PL_PREFIX"], "")
        steam = LaunchProfile("s", "S", game.key, launch_through_steam=True)
        self.assertEqual(
            hook_variables(game, steam, self.tmp, "x")["PL_LAUNCH_METHOD"], "steam"
        )

    def test_command_sees_variables_safely_and_output_is_kept(self):
        game, proton, executable = self.proton_game()
        profile = LaunchProfile("p", "P", game.key, executable=str(executable))
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            **hook_variables(game, profile, None, "pre-launch"),
        }
        result = run_hook(
            'printf "%s|%s\\n" "$PL_GAME_NAME" "$PL_HOOK"; pwd',
            environment,
            10,
            str(game.install_dir),
        )
        self.assertEqual(result.status, DONE)
        self.assertTrue(result.ok)
        self.assertEqual(
            result.output.splitlines(),
            [f"{game.name}|pre-launch", str(game.install_dir)],
        )
        self.assertIn("finished", result.message("Pre-launch command"))

    def test_failure_and_missing_command(self):
        result = run_hook("echo oops >&2; exit 3", {"PATH": "/usr/bin:/bin"}, 10)
        self.assertEqual((result.status, result.exit_code), (FAILED, 3))
        self.assertEqual(result.output, "oops")
        self.assertIn("exit code 3", result.message("X"))
        missing = run_hook("no-such-program-pl", {"PATH": "/usr/bin:/bin"}, 10)
        self.assertEqual(missing.exit_code, 127)
        self.assertIn("command not found", missing.message("X"))

    def test_output_file_error_is_a_failed_result(self):
        # ENOSPC while creating the output file: a result, not an exception.
        error = OSError(28, "No space left on device")
        with patch.object(launch_hooks.tempfile, "TemporaryFile", side_effect=error):
            result = run_hook("true", {"PATH": "/usr/bin:/bin"}, 10)
        self.assertEqual(result.status, FAILED)
        self.assertIn("No space left on device", result.message("X"))

    def test_timeout_stops_the_command_and_its_children(self):
        marker = self.tmp / "survived"
        started = time.monotonic()
        result = run_hook(
            f"(sleep 3; touch '{marker}') & sleep 30",
            {"PATH": "/usr/bin:/bin"},
            0.3,
        )
        self.assertEqual(result.status, TIMED_OUT)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("timed out", result.message("X"))
        time.sleep(3.3)
        self.assertFalse(marker.exists())

    def test_background_program_does_not_block_or_die(self):
        marker = self.tmp / "background"
        started = time.monotonic()
        result = run_hook(
            f"(sleep 1; touch '{marker}') >/dev/null 2>&1 &",
            {"PATH": "/usr/bin:/bin"},
            10,
        )
        self.assertEqual(result.status, DONE)
        self.assertLess(time.monotonic() - started, 0.9)
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists())


class PostExitWorkerTests(TempTestCase):
    def record(self, **fields) -> Path:
        path = self.tmp / "s1.json"
        path.write_text(
            json.dumps(
                {
                    "id": "s1",
                    "kind": "primary",
                    "phase": "running",
                    "exit_code": 4,
                    "post_exit": PENDING,
                    **fields,
                }
            )
        )
        return path

    def payload(self, command: str) -> dict:
        return {
            "post_exit": post_exit_payload(
                command,
                10,
                {"PL_GAME_NAME": "Game"},
                str(self.tmp),
                {"PATH": "/usr/bin:/bin"},
            )
        }

    def test_runs_once_with_exit_code_and_marks_the_record(self):
        out = self.tmp / "out.txt"
        path = self.record()
        payload = self.payload(
            f'echo "$PL_GAME_NAME $PL_EXIT_CODE $PL_SESSION_ID $PL_HOOK" >> "{out}"'
        )
        result = after_exit_in_worker(payload, path)
        self.assertEqual(result.status, DONE)
        self.assertEqual(out.read_text(), "Game 4 s1 post-exit\n")
        record = json.loads(path.read_text())
        self.assertEqual(record["post_exit"], DONE)
        self.assertIn("finished", record["post_exit_message"])
        # Once only: a second run (or the launcher) finds it already done.
        self.assertIsNone(after_exit_in_worker(payload, path))
        self.assertIsNone(claim_post_exit(path))
        self.assertEqual(out.read_text(), "Game 4 s1 post-exit\n")

    def test_stopped_session_is_left_for_the_launcher(self):
        path = self.record(phase="stopping")
        ran = []
        result = after_exit_in_worker(
            self.payload("true"), path, run=lambda *a: ran.append(a)
        )
        self.assertIsNone(result)
        self.assertEqual(ran, [])
        self.assertEqual(json.loads(path.read_text())["post_exit"], PENDING)

    def test_timeout_is_recorded(self):
        path = self.record()
        payload = self.payload("sleep 30")
        payload["post_exit"]["timeout"] = 0.2
        result = after_exit_in_worker(payload, path)
        self.assertEqual(result.status, TIMED_OUT)
        self.assertEqual(json.loads(path.read_text())["post_exit"], TIMED_OUT)

    def test_no_command_does_nothing(self):
        path = self.record()
        self.assertIsNone(after_exit_in_worker({}, path))
        self.assertIsNone(after_exit_in_worker({"post_exit": None}, path))
        self.assertIsNone(post_exit_payload("  ", 5, {}, "", {}))

    def test_claim_is_exclusive(self):
        path = self.record()
        self.assertIsNotNone(claim_post_exit(path))
        self.assertEqual(json.loads(path.read_text())["post_exit"], RUNNING)
        self.assertIsNone(claim_post_exit(path))
        self.assertIsNone(claim_post_exit(self.tmp / "missing.json"))

    def test_worker_runs_the_command_after_the_save_backup(self):
        calls: list[str] = []
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "record_path": str(self.tmp / "r.json"),
                    "log_path": str(self.tmp / "log"),
                    "launch_spec": {},
                    "track_exit": True,
                }
            )
        )
        with (
            patch.object(session_worker, "_redirect_log"),
            patch.object(session_worker, "_update_record"),
            patch.object(session_worker, "_run_and_record_exit", return_value=0),
            patch.object(
                session_worker,
                "after_session_exit",
                side_effect=lambda *a, **k: calls.append("backup"),
            ),
            patch.object(
                session_worker,
                "after_exit_in_worker",
                side_effect=lambda *a, **k: calls.append("post-exit"),
            ),
        ):
            self.assertEqual(session_worker.run(spec_path), 0)
        self.assertEqual(calls, ["backup", "post-exit"])

    def test_steam_managed_session_also_runs_it_after_the_backup(self):
        calls: list[str] = []
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "record_path": str(self.tmp / "r.json"),
                    "log_path": str(self.tmp / "log"),
                    "launch_spec": {},
                    "steam_managed": True,
                }
            )
        )
        with (
            patch.object(session_worker, "_redirect_log"),
            patch.object(session_worker, "_update_record"),
            patch.object(session_worker, "_merge"),
            patch.object(session_worker, "_steam_managed", return_value=0),
            patch.object(
                session_worker,
                "after_session_exit",
                side_effect=lambda *a, **k: calls.append("backup"),
            ),
            patch.object(
                session_worker,
                "after_exit_in_worker",
                side_effect=lambda *a, **k: calls.append("post-exit"),
            ),
        ):
            session_worker.run(spec_path)
        self.assertEqual(calls, ["backup", "post-exit"])

    def test_record_hook_round_trip(self):
        payload = post_exit_payload("echo hi", 30, {"A": "1"}, "/x", {"SECRET": "s"})
        text = launch_hooks.record_hook(payload)
        self.assertNotIn("SECRET", text)
        self.assertEqual(
            parse_record_hook(text),
            {"command": "echo hi", "timeout": 30, "variables": {"A": "1"}, "cwd": "/x"},
        )
        self.assertIsNone(parse_record_hook(""))
        self.assertIsNone(parse_record_hook('{"command": ""}'))


class SessionManagerHookTests(TempTestCase):
    def test_primary_session_records_the_pending_hook(self):
        with patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "run"),
            },
        ):
            with patch.object(SessionManager, "_detect_systemd", return_value=False):
                manager = SessionManager()
            hook = post_exit_payload("echo bye", 20, {"PL_GAME_NAME": "G"}, "/", {})
            from proton_launcher.models import LaunchSpec

            spec = LaunchSpec("/bin/true", [], {"PATH": "/usr/bin:/bin"}, "/")
            with patch("proton_launcher.sessions.subprocess.Popen") as popen:
                popen.return_value.pid = 0
                record = manager.start(
                    SessionKind.PRIMARY, spec, "k", "G", self.tmp, post_exit_hook=hook
                )
                follow = manager.start(
                    SessionKind.FOLLOWUP, spec, "k", "G", self.tmp, post_exit_hook=hook
                )
            stored = json.loads((manager.records_dir / f"{record.id}.json").read_text())
            self.assertEqual(stored["post_exit"], PENDING)
            self.assertEqual(parse_record_hook(stored["post_exit_hook"])["timeout"], 20)
            payload = json.loads(
                (manager.runtime_dir / f"{record.id}.json").read_text()
            )
            self.assertEqual(payload["post_exit"]["command"], "echo bye")
            self.assertEqual(follow.post_exit, "")
            loaded = SessionRecord.from_dict(stored)
            self.assertEqual(loaded.post_exit, PENDING)


class ImportAndSourcesTests(TempTestCase):
    def game(self) -> GameEntry:
        return GameEntry(GameSource.SHORTCUT, 7, "Game", self.tmp, self.tmp)

    def document(self) -> dict:
        profile = LaunchProfile("x", "Shared", "k", **COMMANDS)
        return export_profile(profile, self.game())

    def test_import_drops_commands_and_says_which(self):
        document = self.document()
        self.assertEqual(exported_commands(document), COMMANDS)
        profile, notes = import_profile(document, self.game(), set())
        for name in COMMANDS:
            self.assertEqual(getattr(profile, name), "")
        (note,) = [item for item in notes if item.startswith(DROPPED_COMMANDS_NOTE)]
        for value in COMMANDS.values():
            self.assertIn(value, note)

    def test_import_keeps_commands_only_when_asked(self):
        profile, notes = import_profile(
            self.document(), self.game(), set(), keep_commands=True
        )
        for name, value in COMMANDS.items():
            self.assertEqual(getattr(profile, name), value)
        self.assertFalse(any(n.startswith(DROPPED_COMMANDS_NOTE) for n in notes))
        self.assertEqual(exported_commands({"profile": "nope"}), {})

    def test_protondb_report_never_fills_hooks(self):
        game = GameEntry(GameSource.STEAM, 42, "Game", self.tmp, self.tmp)
        report = Report(
            "r",
            1_700_000_000,
            True,
            "",
            launch_options="obs-gamecapture gamemoderun %command% -dx11",
        )
        base = report_base_profile(game, "From report")
        result = profile_from_report(base, report, [], {})
        profile = result.profile
        for name in launch_hooks.HOOK_FIELDS:
            self.assertEqual(
                getattr(profile, name), getattr(LaunchProfile("", "", ""), name)
            )
        self.assertTrue(any("obs-gamecapture" in item for item in result.not_applied))
        self.assertTrue(profile.enable_gamemode)

    def test_parsed_hook_fields_are_never_applied(self):
        from proton_launcher.launch_options import (
            ParsedLaunchOptions,
            apply_launch_options,
        )

        parsed = ParsedLaunchOptions(changes={"wrapper_command": "evil", **COMMANDS})
        profile = apply_launch_options(LaunchProfile("", "", ""), parsed)
        self.assertEqual(profile.wrapper_command, "")
        self.assertEqual(profile.pre_launch_command, "")

    def test_profile_from_run_restores_and_shows_commands(self):
        record = LaunchRecord(
            session_id="s",
            game_key="k",
            started_at=1_700_000_000,
            profile_name="Mine",
            method="proton",
            profile=LaunchProfile("x", "Mine", "k", **COMMANDS).to_dict(),
        )
        profile, notes = profile_from_record(record, "k", [], [])
        self.assertEqual(profile.post_exit_command, "notify-send done")
        note = next(item for item in notes if "runs these commands" in item)
        for value in COMMANDS.values():
            self.assertIn(value, note)
        for name in launch_hooks.HOOK_FIELDS:
            self.assertIn(name, PROFILE_FIELDS)


class ValidationTests(unittest.TestCase):
    def test_hook_fields_are_validated(self):
        data = default_config()
        profile = LaunchProfile("default", "Default", "k").to_dict()
        profile.update(pre_launch_timeout=0, post_exit_timeout="x")
        data["games"]["k"] = {"profiles": {"default": profile}}
        report = ConfigValidator.validate(data)
        self.assertFalse(report.errors)
        repaired = report.repaired["games"]["k"]["profiles"]["default"]
        self.assertEqual(repaired["pre_launch_timeout"], 60)
        self.assertEqual(repaired["post_exit_timeout"], 60)
        profile = LaunchProfile("default", "Default", "k").to_dict()
        profile["wrapper_command"] = 5
        data["games"]["k"] = {"profiles": {"default": profile}}
        self.assertTrue(ConfigValidator.validate(data).errors)

    def test_hook_result_messages(self):
        self.assertIn("signal 9", HookResult(FAILED, -9).message("X"))
        self.assertIn("could not run", HookResult(FAILED, error="nope").message("X"))


if __name__ == "__main__":
    unittest.main()
