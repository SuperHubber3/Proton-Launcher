# SPDX-License-Identifier: GPL-3.0-only
"""Tests for the headless command line, the console script, and packaging."""

from __future__ import annotations

import inspect
import io
import json
import os
import tempfile
import tomllib
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from proton_launcher import cli_commands, desktop_entries, resources
from proton_launcher.cli import build_parser, command_of, usage_error
from proton_launcher.cli_commands import (
    DIAGNOSE_SCHEMA_VERSION,
    LIST_SCHEMA_VERSION,
    CommandError,
    Library,
    ProtonSetup,
)
from proton_launcher.diagnostics import CheckResult, Status
from proton_launcher.models import GameEntry, GameSource, LaunchProfile
from proton_launcher.profiles import ConfigStore
from proton_launcher.proton_builds import (
    InstallResult,
    Release,
    ReleaseAsset,
    ReleaseFeed,
)
from proton_launcher.proton_updates import BuildUpdate, UpdateCheckResult
from proton_launcher.save_backups import BackupInfo
from proton_launcher.sessions import SessionRecord

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def options(*arguments: str):
    parsed, unknown = build_parser().parse_known_args(list(arguments))
    return parsed, unknown


def record(session_id: str, game_key: str, name: str, kind: str = "primary"):
    return SessionRecord(session_id, kind, game_key, name, "/prefix", "systemd")


class FakeSessions:
    def __init__(self, records: list[SessionRecord]):
        self.records = records
        self.stopped: list[str] = []

    def active(self) -> list[SessionRecord]:
        return list(self.records)

    def stop(self, item: SessionRecord) -> None:
        self.stopped.append(item.id)


class TempTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)
        self.out = io.StringIO()
        self.err = io.StringIO()

    def game(self, app_id: int, name: str, installed: bool = True) -> GameEntry:
        install_dir = self.tmp / "games" / name
        if installed:
            install_dir.mkdir(parents=True, exist_ok=True)
        return GameEntry(
            GameSource.STEAM,
            app_id,
            name,
            self.tmp / "Steam",
            self.tmp / "Steam",
            install_dir=install_dir,
        )

    def store(self) -> ConfigStore:
        return ConfigStore(self.tmp / "config" / "config.json")


class ParserTests(unittest.TestCase):
    def assertUsage(self, expected: str, *arguments: str):
        parsed, unknown = options(*arguments)
        self.assertIn(expected, usage_error(parsed, unknown), arguments)

    def test_valid_combinations(self):
        for arguments in (
            [],
            ["--hidden"],
            ["--launch", "x", "--profile", "p", "--hidden"],
            ["--list"],
            ["--list", "--json"],
            ["--diagnose", "x", "--profile", "p", "--json"],
            ["--backup", "x", "--profile", "p"],
            ["--stop", "x"],
            ["--stop-all"],
            ["--proton-update"],
            ["--proton-update", "--yes"],
            ["--couch"],
            # Qt's own options reach the GUI.
            ["-platform", "offscreen"],
        ):
            parsed, unknown = options(*arguments)
            self.assertEqual(usage_error(parsed, unknown), "", arguments)

    def test_commands_are_exclusive(self):
        self.assertUsage(
            "--list cannot be combined with --diagnose", *("--list", "--diagnose", "x")
        )
        self.assertUsage(
            "--stop cannot be combined with --stop-all", *("--stop", "x", "--stop-all")
        )
        self.assertUsage(
            "--launch cannot be combined with --couch", *("--couch", "--launch", "x")
        )

    def test_option_requirements(self):
        self.assertUsage("--profile requires", "--list", "--profile", "p")
        self.assertUsage("--profile requires", "--stop", "x", "--profile", "p")
        self.assertUsage("--json requires", "--backup", "x", "--json")
        self.assertUsage("--json requires", "--json")
        self.assertUsage("--yes requires --proton-update", "--yes")
        self.assertUsage(
            "--hidden cannot be combined with --couch", *("--couch", "--hidden")
        )
        self.assertUsage(
            "--hidden cannot be combined with --list", *("--list", "--hidden")
        )
        self.assertUsage("--diagnose needs a game", "--diagnose", " ")
        self.assertUsage(
            "unrecognized arguments: -platform", *("--list", "-platform", "offscreen")
        )

    def test_command_of(self):
        self.assertEqual(command_of(options()[0]), "")
        self.assertEqual(command_of(options("--stop-all")[0]), "--stop-all")

    def test_usage_errors_exit_2_without_qt(self):
        from proton_launcher import __main__ as entry

        for arguments in (
            ["--json"],
            ["--yes"],
            ["--list", "--backup", "x"],
            ["--diagnose"],
        ):
            with (
                patch("sys.stderr", io.StringIO()),
                patch.object(entry, "QApplication") as application,
                self.assertRaises(SystemExit) as raised,
            ):
                entry.main(arguments)
            self.assertEqual(raised.exception.code, 2, arguments)
            application.assert_not_called()

    def test_headless_commands_skip_qt(self):
        from proton_launcher import __main__ as entry

        with (
            patch.object(entry, "QApplication") as application,
            patch.object(cli_commands, "run_stop", return_value=0) as stop,
        ):
            self.assertEqual(entry.main(["--stop-all"]), 0)
        application.assert_not_called()
        stop.assert_called_once_with("", True)


class RunDispatchTests(unittest.TestCase):
    def test_command_errors_print_and_return_their_code(self):
        parsed, _ = options("--backup", "x")
        stderr = io.StringIO()
        with (
            patch("sys.stderr", stderr),
            patch.object(
                cli_commands, "run_backup", side_effect=CommandError("broken", 1)
            ),
        ):
            self.assertEqual(cli_commands.run(parsed), 1)
        self.assertIn("broken", stderr.getvalue())

    def test_interrupt_returns_130(self):
        parsed, _ = options("--proton-update")
        with (
            patch("sys.stderr", io.StringIO()),
            patch.object(
                cli_commands, "run_proton_update", side_effect=KeyboardInterrupt
            ),
        ):
            self.assertEqual(cli_commands.run(parsed), 130)


class ListTests(TempTest):
    def library(self) -> Library:
        store = self.store()
        first = self.game(42, "Alpha")
        second = self.game(7, "Beta", installed=False)
        custom = GameEntry(
            GameSource.CUSTOM,
            900001,
            "Gamma",
            self.tmp / "Steam",
            self.tmp / "Steam",
            shortcut_exe=str(self.tmp / "gone" / "game.exe"),
            external_id="abc",
        )
        store.ensure_game(first.key)
        store.put_profile(LaunchProfile("p1", "Modded", first.key))
        data = store.game_data(first.key)
        data.update(
            playtime_seconds=3600.5,
            launch_count=3,
            last_played=1_700_000_000,
            favorite=True,
            last_profile_id="p1",
        )
        store.save()
        return Library(store, [second, custom, first], [self.tmp / "Steam"])

    def test_schema(self):
        library = self.library()
        cache = MagicMock()
        cache.lookup.side_effect = lambda app_id: (
            (True, "Gold", True) if app_id == 42 else (False, None, False)
        )
        with patch.object(
            cli_commands,
            "protondb_app_id",
            side_effect=lambda game: game.app_id if game.source.is_steam else None,
        ):
            document = cli_commands.list_document(
                library, {library.games[2].key}, cache
            )
        self.assertEqual(document["version"], LIST_SCHEMA_VERSION)
        self.assertEqual(
            [game["name"] for game in document["games"]], ["Alpha", "Beta", "Gamma"]
        )
        alpha, beta, gamma = document["games"]
        self.assertEqual(
            set(alpha),
            {
                "key",
                "reference",
                "name",
                "source",
                "app_id",
                "installed",
                "running",
                "playtime_seconds",
                "launch_count",
                "last_played",
                "favorite",
                "hidden",
                "last_profile_id",
                "profiles",
                "protondb",
            },
        )
        self.assertEqual(alpha["reference"], "steam:42")
        self.assertEqual(alpha["source"], "steam")
        self.assertEqual(alpha["app_id"], 42)
        self.assertTrue(alpha["installed"])
        self.assertTrue(alpha["running"])
        self.assertEqual(alpha["playtime_seconds"], 3600)
        self.assertEqual(alpha["launch_count"], 3)
        self.assertEqual(alpha["last_played"], "2023-11-14T22:13:20Z")
        self.assertTrue(alpha["favorite"])
        self.assertEqual(alpha["last_profile_id"], "p1")
        self.assertEqual(
            alpha["profiles"],
            [{"id": "default", "name": "Default"}, {"id": "p1", "name": "Modded"}],
        )
        self.assertEqual(
            alpha["protondb"], {"app_id": 42, "tier": "Gold", "cached": True}
        )
        # Never configured: the Default profile it would get, no metadata.
        self.assertFalse(beta["installed"])
        self.assertFalse(beta["running"])
        self.assertIsNone(beta["last_played"])
        self.assertEqual(beta["profiles"], [{"id": "default", "name": "Default"}])
        self.assertEqual(beta["protondb"], {"app_id": 7, "tier": None, "cached": False})
        self.assertEqual(gamma["key"], "custom:abc")
        self.assertIsNone(gamma["app_id"])
        self.assertFalse(gamma["installed"])
        self.assertIsNone(gamma["protondb"])
        # Round-trips through JSON.
        self.assertEqual(json.loads(json.dumps(document)), document)

    def test_run_list_json_and_text(self):
        library = self.library()
        sessions = FakeSessions([record("s1", library.games[0].key, "Beta")])
        with (
            patch.object(cli_commands, "open_store", return_value=library.store),
            patch.object(cli_commands, "load_library", return_value=library),
            patch.object(cli_commands, "SessionManager", return_value=sessions),
            patch.object(cli_commands, "ProtonDBCache", return_value=None),
            patch.object(cli_commands, "protondb_app_id", return_value=None),
        ):
            self.assertEqual(cli_commands.run_list(True, self.out, self.err), 0)
            document = json.loads(self.out.getvalue())
            text = io.StringIO()
            self.assertEqual(cli_commands.run_list(False, text, self.err), 0)
        self.assertEqual(document["version"], 1)
        running = {game["name"]: game["running"] for game in document["games"]}
        self.assertEqual(running, {"Alpha": False, "Beta": True, "Gamma": False})
        self.assertEqual(
            text.getvalue().splitlines()[:3],
            [
                "steam:42\tAlpha",
                "    profile default\tDefault",
                "    profile p1\tModded",
            ],
        )

    def test_list_does_not_write_the_config(self):
        store = self.store()
        store.save()
        before = store.path.stat().st_mtime_ns
        reopened = cli_commands.open_store(store.path)
        game = self.game(1, "New")
        cli_commands.game_document(game, [game], reopened, set(), None)
        self.assertTrue(reopened.read_only)
        self.assertEqual(store.path.stat().st_mtime_ns, before)

    def test_invalid_config_is_a_command_error(self):
        path = self.tmp / "config.json"
        path.write_text("{not json")
        with self.assertRaises(CommandError) as raised:
            cli_commands.open_store(path)
        self.assertEqual(raised.exception.exit_code, 1)


class DiagnoseTests(TempTest):
    def run_with(self, statuses: list[Status], json_output: bool = False) -> int:
        store = self.store()
        game = self.game(42, "Alpha")
        library = Library(store, [game], [])
        results = [
            CheckResult("GPU", f"Check {index}", status, "Explained.", "Fix it.")
            for index, status in enumerate(statuses)
        ]
        with (
            patch.object(cli_commands, "open_store", return_value=store),
            patch.object(cli_commands, "load_library", return_value=library),
            patch.object(
                cli_commands,
                "discover_proton_setup",
                return_value=ProtonSetup([], None),
            ),
            patch.object(cli_commands, "run_diagnostics", return_value=results) as run,
        ):
            code = cli_commands.run_diagnose(
                "Alpha", "", json_output, self.out, self.err
            )
        context = run.call_args.args[0]
        self.assertEqual(context.game, game)
        # No default Proton: reported by the Proton check, not an exception.
        self.assertIn("No default Proton", context.proton_error)
        return code

    def test_exit_codes(self):
        self.assertEqual(self.run_with([Status.OK, Status.OK]), 0)
        self.assertEqual(self.run_with([Status.OK, Status.WARNING]), 1)
        self.assertEqual(self.run_with([Status.WARNING, Status.PROBLEM]), 2)

    def test_text_report(self):
        self.run_with([Status.WARNING])
        report = self.out.getvalue()
        self.assertIn("Overall: Warning", report)
        self.assertIn("[Warning] GPU — Check 0: Explained.", report)

    def test_json_report(self):
        self.assertEqual(self.run_with([Status.OK, Status.PROBLEM], True), 2)
        document = json.loads(self.out.getvalue())
        self.assertEqual(document["version"], DIAGNOSE_SCHEMA_VERSION)
        self.assertEqual(document["overall"], "problem")
        self.assertEqual(document["game"]["reference"], "steam:42")
        self.assertEqual(document["profile"], {"id": "default", "name": "Default"})
        self.assertEqual(
            document["checks"][1],
            {
                "category": "GPU",
                "title": "Check 1",
                "status": "problem",
                "explanation": "Explained.",
                "fix": "Fix it.",
                "details": [],
            },
        )
        self.assertTrue(document["generated_at"].endswith("Z"))

    def test_unknown_game_is_a_usage_error(self):
        store = self.store()
        library = Library(store, [self.game(42, "Alpha")], [])
        parsed, _ = options("--diagnose", "Nothing")
        with (
            patch("sys.stderr", self.err),
            patch.object(cli_commands, "open_store", return_value=store),
            patch.object(cli_commands, "load_library", return_value=library),
            patch.object(cli_commands, "run_diagnostics") as run,
        ):
            self.assertEqual(cli_commands.run(parsed), 2)
        run.assert_not_called()
        self.assertIn("No detected game", self.err.getvalue())

    def test_unreadable_config_exits_3(self):
        with patch.object(
            cli_commands, "open_store", side_effect=CommandError("Configuration")
        ):
            with self.assertRaises(CommandError) as raised:
                cli_commands.run_diagnose("x", out=self.out, err=self.err)
        self.assertEqual(raised.exception.exit_code, 3)

    def test_unopened_game_gets_the_new_game_defaults_without_saving(self):
        store = self.store()
        store.settings["new_game_defaults"] = {
            "enable_mangohud": True,
            "dxvk_hud": "fps",
        }
        store.save()
        config = store.path.read_text()
        game = self.game(42, "Alpha")
        profile = cli_commands.find_profile(store, game, "")
        self.assertEqual(profile.id, "default")
        self.assertEqual(profile.name, "Default")
        self.assertEqual(profile.game_key, game.key)
        self.assertTrue(profile.enable_mangohud)
        self.assertEqual(profile.dxvk_hud, "fps")
        # Read-only: the game is not added to the configuration.
        self.assertNotIn(game.key, store.data["games"])
        self.assertEqual(store.path.read_text(), config)
        # The same profile the GUI stores when it first selects the game.
        store.ensure_game(game.key, cli_commands.new_game_profile(game))
        self.assertEqual(store.profiles(game.key), [profile])

    def test_resolved_profile_uses_the_default_proton(self):
        default = MagicMock()
        default.launcher = Path("/proton/proton")
        profile = LaunchProfile("default", "Default", "k", use_default_proton=True)
        self.assertEqual(
            cli_commands.resolved_profile(profile, default).proton_path,
            "/proton/proton",
        )
        steam = LaunchProfile(
            "p", "P", "k", proton_path="/x", launch_through_steam=True
        )
        self.assertEqual(cli_commands.resolved_profile(steam, None).proton_path, "")
        with self.assertRaises(ValueError):
            cli_commands.resolved_profile(profile, None)


class BackupTests(TempTest):
    def setup_library(self, paths: list[str]) -> tuple[Library, GameEntry]:
        store = self.store()
        game = self.game(42, "Alpha")
        store.ensure_game(game.key)
        store.game_data(game.key)["save_backups"] = {"paths": paths}
        store.settings["save_backup_location"] = str(self.tmp / "sync")
        store.save()
        return Library(store, [game], []), game

    def run_backup(self, library: Library, **patches):
        with (
            patch.object(cli_commands, "open_store", return_value=library.store),
            patch.object(cli_commands, "load_library", return_value=library),
            patch.object(cli_commands, "SessionManager", return_value=FakeSessions([])),
        ):
            with patch.multiple(cli_commands, **patches):
                return cli_commands.run_backup("Alpha", "", self.out, self.err)

    def test_backs_up_to_the_sync_folder(self):
        library, game = self.setup_library(["C:/Saves"])
        info = BackupInfo(
            self.tmp / "sync" / "b.zip", datetime(2026, 1, 1), "manual", 2, 2048, 100
        )
        create = MagicMock(return_value=info)
        self.assertEqual(self.run_backup(library, create_backup=create), 0)
        key, settings, prefix, reason = create.call_args.args
        self.assertEqual(key, game.key)
        self.assertEqual(settings["location"], str(self.tmp / "sync"))
        self.assertEqual(reason, "manual")
        self.assertEqual(prefix, game.default_prefix.resolve(strict=False))
        self.assertIn("Backed up 2 files", self.out.getvalue())

    def test_unchanged_saves_are_not_an_error(self):
        library, _game = self.setup_library(["C:/Saves"])
        code = self.run_backup(
            library,
            create_backup=MagicMock(return_value=None),
            has_save_data=MagicMock(return_value=True),
        )
        self.assertEqual(code, 0)
        self.assertIn("have not changed", self.out.getvalue())

    def test_no_files_and_no_paths_fail(self):
        library, _game = self.setup_library(["C:/Saves"])
        with self.assertRaises(CommandError):
            self.run_backup(
                library,
                create_backup=MagicMock(return_value=None),
                has_save_data=MagicMock(return_value=False),
            )
        library, _game = self.setup_library([])
        with self.assertRaises(CommandError) as raised:
            self.run_backup(library, create_backup=MagicMock())
        self.assertIn("no save locations", str(raised.exception))

    def test_backup_errors_become_command_errors(self):
        library, _game = self.setup_library(["C:/Saves"])
        with self.assertRaises(CommandError) as raised:
            self.run_backup(
                library, create_backup=MagicMock(side_effect=OSError("disk full"))
            )
        self.assertIn("disk full", str(raised.exception))


class StopTests(TempTest):
    def test_stop_sessions_by_game_and_by_record_name(self):
        alpha, beta = self.game(42, "Alpha"), self.game(7, "Beta")
        sessions = FakeSessions(
            [
                record("a1", alpha.key, "Alpha"),
                record("a2", alpha.key, "Alpha", "followup"),
                record("b1", beta.key, "Beta"),
                record("z1", "custom:gone", "Gone Game"),
            ]
        )
        stopped, label = cli_commands.stop_sessions(sessions, [alpha, beta], "alpha")
        self.assertEqual([item.id for item in stopped], ["a1", "a2"])
        self.assertEqual(label, "Alpha")
        stopped, label = cli_commands.stop_sessions(sessions, [alpha], "gone game")
        self.assertEqual([item.id for item in stopped], ["z1"])
        with self.assertRaises(ValueError):
            cli_commands.stop_sessions(sessions, [alpha], "nothing")
        stopped, _ = cli_commands.stop_sessions(sessions, [], "", everything=True)
        self.assertEqual(len(stopped), 4)

    def test_answer_stop_request(self):
        alpha = self.game(42, "Alpha")
        sessions = FakeSessions([record("a1", alpha.key, "Alpha")])
        reply = cli_commands.answer_stop_request(
            {"command": "stop", "stop": "Alpha"}, [alpha], sessions
        )
        self.assertEqual(
            reply,
            {
                "ok": True,
                "handled": "stop",
                "stopped": 1,
                "message": "Stopping 1 session of Alpha",
            },
        )
        reply = cli_commands.answer_stop_request(
            {"command": "stop", "stop": "Nope"}, [alpha], sessions
        )
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["usage"])
        reply = cli_commands.answer_stop_request(
            {"command": "stop-all"}, [], FakeSessions([])
        )
        self.assertEqual(reply["message"], "No sessions are running")

    def test_prefers_the_running_instance(self):
        with (
            patch.object(
                cli_commands,
                "ask_running_instance",
                return_value={"ok": True, "handled": "stop", "message": "Stopping"},
            ) as ask,
            patch.object(cli_commands, "SessionManager") as manager,
        ):
            self.assertEqual(cli_commands.run_stop("Alpha", False, self.out), 0)
        manager.assert_not_called()
        request = ask.call_args.args[0]
        self.assertEqual(request["command"], "stop")
        self.assertEqual(request["stop"], "Alpha")
        self.assertFalse(request["show"])
        self.assertEqual(self.out.getvalue(), "Stopping\n")

    def test_running_instance_rejection(self):
        with patch.object(
            cli_commands,
            "ask_running_instance",
            return_value={
                "ok": False,
                "handled": "stop",
                "usage": True,
                "message": "?",
            },
        ):
            self.assertEqual(cli_commands.run_stop("x", False, self.out, self.err), 2)

    def test_acts_directly_without_an_instance(self):
        alpha = self.game(42, "Alpha")
        sessions = FakeSessions([record("a1", alpha.key, "Alpha")])
        library = Library(self.store(), [alpha], [])
        for reply in (None, {"ok": True, "message": "Shown"}):
            sessions.stopped.clear()
            with (
                patch.object(cli_commands, "ask_running_instance", return_value=reply),
                patch.object(cli_commands, "SessionManager", return_value=sessions),
                patch.object(cli_commands, "open_store", return_value=library.store),
                patch.object(cli_commands, "load_library", return_value=library),
            ):
                code = cli_commands.run_stop("Alpha", False, self.out, self.err)
            self.assertEqual(code, 0)
            self.assertEqual(sessions.stopped, ["a1"])
        # The second reply came from a launcher without stop support.
        self.assertIn("does not support --stop", self.err.getvalue())

    def test_stop_all_directly_skips_game_discovery(self):
        sessions = FakeSessions([record("a1", "k", "A"), record("b1", "j", "B")])
        with (
            patch.object(cli_commands, "ask_running_instance", return_value=None),
            patch.object(cli_commands, "SessionManager", return_value=sessions),
            patch.object(cli_commands, "load_library") as load,
        ):
            self.assertEqual(cli_commands.run_stop("", True, self.out, self.err), 0)
        load.assert_not_called()
        self.assertEqual(sessions.stopped, ["a1", "b1"])
        self.assertIn("Stopping 2 sessions of every game", self.out.getvalue())

    def test_ask_running_instance_checks_the_lock_first(self):
        free = MagicMock()
        free.acquire.return_value = True
        with (
            patch("proton_launcher.instance.InstanceLock", return_value=free),
            patch("proton_launcher.instance.forward_request") as forward,
        ):
            self.assertIsNone(cli_commands.ask_running_instance({"command": "stop"}))
        forward.assert_not_called()
        free.release.assert_called_once()
        held = MagicMock()
        held.acquire.return_value = False
        with (
            patch("proton_launcher.instance.InstanceLock", return_value=held),
            patch(
                "proton_launcher.instance.forward_request",
                side_effect=[None, {"ok": True, "handled": "stop"}],
            ) as forward,
            patch.object(cli_commands.time, "sleep"),
        ):
            reply = cli_commands.ask_running_instance({"command": "stop"}, wait=5)
        self.assertEqual(reply["handled"], "stop")
        self.assertEqual(forward.call_count, 2)


class RunningInstanceHandlerTests(TempTest):
    def test_main_window_answers_stop_requests(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from proton_launcher.ui import MainWindow

        alpha = self.game(42, "Alpha")
        window = MagicMock()
        window.games = [alpha]
        window.sessions = FakeSessions([record("a1", alpha.key, "Alpha")])
        replies: list[dict] = []
        with patch("proton_launcher.ui.QTimer") as timer:
            MainWindow.handle_instance_request(
                window, {"command": "stop", "stop": "Alpha"}, replies.append
            )
        self.assertEqual(replies[0]["stopped"], 1)
        self.assertEqual(window.sessions.stopped, ["a1"])
        window.external_library.wait_for_scan.assert_called_once()
        window.launch_from_request.assert_not_called()
        timer.singleShot.assert_called_once_with(0, window._refresh_sessions)


class ProtonUpdateTests(TempTest):
    def update(self) -> BuildUpdate:
        return BuildUpdate(
            "ge-proton", "GE-Proton11-14", None, "GE-Proton11-14.tar.gz", ("11-12",)
        )

    def run_update(self, result: UpdateCheckResult, install: bool, **patches):
        store = self.store()
        patches.setdefault("_install_update", MagicMock())
        with (
            patch.object(cli_commands, "open_store", return_value=store),
            patch.object(cli_commands, "discover_steam_roots", return_value=[]),
            patch.object(cli_commands, "check_for_updates", return_value=result),
            patch.multiple(cli_commands, **patches),
        ):
            return cli_commands.run_proton_update(
                install, self.out, self.err, client=MagicMock()
            )

    def test_lists_updates_without_installing(self):
        install = MagicMock()
        code = self.run_update(
            UpdateCheckResult([self.update()]), False, _install_update=install
        )
        self.assertEqual(code, 0)
        install.assert_not_called()
        self.assertEqual(self.out.getvalue(), "GE-Proton11-14\t(installed: 11-12)\n")

    def test_up_to_date_and_failed_checks(self):
        self.assertEqual(self.run_update(UpdateCheckResult(), False), 0)
        self.assertIn("up to date", self.out.getvalue())
        failed = UpdateCheckResult([], False, ["GE-Proton: offline"])
        with self.assertRaises(CommandError):
            self.run_update(failed, False)
        self.assertIn("offline", self.err.getvalue())

    def test_yes_installs_each_update(self):
        install = MagicMock(return_value=self.tmp / "GE-Proton11-14")
        code = self.run_update(
            UpdateCheckResult([self.update()]), True, _install_update=install
        )
        self.assertEqual(code, 0)
        install.assert_called_once()
        self.assertIn("Installed", self.out.getvalue())
        failing = MagicMock(side_effect=OSError("no space"))
        code = self.run_update(
            UpdateCheckResult([self.update()]), True, _install_update=failing
        )
        self.assertEqual(code, 1)
        self.assertIn("no space", self.err.getvalue())

    def test_install_update_targets_the_steam_install_with_the_family(self):
        asset = ReleaseAsset("GE-Proton11-14.tar.gz", "https://example.invalid/a", 10)
        release = Release("GE-Proton11-14", "GE-Proton11-14", "", assets=(asset,))
        client = MagicMock()
        client.fetch_releases.return_value = ReleaseFeed("ge-proton", (release,), 0.0)
        empty, used = MagicMock(name="empty"), MagicMock(name="used")
        build = MagicMock(source_id="ge-proton")
        with (
            patch.object(cli_commands, "discover_targets", return_value=[empty, used]),
            patch.object(
                cli_commands,
                "list_installed",
                side_effect=lambda target: [build] if target is used else [],
            ),
            patch.object(
                cli_commands,
                "install_release",
                return_value=InstallResult(self.tmp / "GE-Proton11-14", ()),
            ) as install,
        ):
            path = cli_commands._install_update(self.update(), client, [], self.err)
        self.assertEqual(path, self.tmp / "GE-Proton11-14")
        target, source, chosen, chosen_asset, used_client, _progress = (
            install.call_args.args
        )
        self.assertIs(target, used)
        self.assertEqual(source.id, "ge-proton")
        self.assertIs(chosen, release)
        self.assertIs(chosen_asset, asset)
        self.assertIs(used_client, client)

    def test_progress_lines_when_not_a_terminal(self):
        progress = cli_commands._InstallProgress("GE", self.err)
        for done in (0, 10, 30, 60, 100):
            progress("download", done, 100)
        progress("extract", 5, 10)
        progress.finish()
        lines = self.err.getvalue().splitlines()
        self.assertEqual(lines[0], "GE: downloading 0% of 100 B")
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[-1], "GE: extracting 50%")


class EntryPointTests(unittest.TestCase):
    def test_console_script_points_at_main(self):
        with open(PROJECT_ROOT / "pyproject.toml", "rb") as handle:
            project = tomllib.load(handle)
        target = project["project"]["scripts"]["proton-launcher"]
        module_name, function_name = target.split(":")
        module = __import__(module_name, fromlist=[function_name])
        main = getattr(module, function_name)
        self.assertTrue(callable(main))
        # Console scripts call main() with no arguments and exit with its result.
        parameter = inspect.signature(main).parameters["argv"]
        self.assertIsNone(parameter.default)

    def test_wheel_carries_assets_and_helpers(self):
        with open(PROJECT_ROOT / "pyproject.toml", "rb") as handle:
            setuptools = tomllib.load(handle)["tool"]["setuptools"]
        for package, folder in setuptools["package-dir"].items():
            self.assertTrue((PROJECT_ROOT / folder).is_dir(), folder)
            self.assertIn(package, setuptools["packages"])

    def test_data_path_prefers_the_installed_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "proton_launcher"
            (package / "assets").mkdir(parents=True)
            (package / "assets" / "icon.svg").write_text("")
            with (
                patch.object(resources, "PACKAGE_DIR", package),
                patch.object(resources, "CHECKOUT_ROOT", Path(directory)),
            ):
                self.assertEqual(
                    resources.data_path("assets", "icon.svg"),
                    package / "assets" / "icon.svg",
                )
                self.assertEqual(
                    resources.data_path("helpers", "x.exe"),
                    Path(directory) / "helpers" / "x.exe",
                )

    def test_bundled_files_exist_in_this_checkout(self):
        from proton_launcher import runner, wemod_bridge

        self.assertTrue(runner.RUNAS_HELPER.is_file())
        self.assertTrue(wemod_bridge.STEAM_RETRY_HELPER.is_file())
        self.assertTrue(desktop_entries.APP_ICON.is_file())


class DesktopCommandTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)

    def test_checkout_detection(self):
        self.assertFalse(resources.running_from_checkout(self.tmp))
        (self.tmp / "run.sh").write_text("#!/bin/sh\n")
        (self.tmp / "pyproject.toml").write_text("")
        self.assertTrue(resources.running_from_checkout(self.tmp))
        # This test suite runs from a checkout.
        self.assertTrue(resources.running_from_checkout())

    def test_checkout_uses_run_sh(self):
        run_script = self.tmp / "run.sh"
        run_script.write_text("#!/bin/sh\n")
        run_script.chmod(0o755)
        with (
            patch.object(resources, "CHECKOUT_ROOT", self.tmp),
            patch.object(resources, "running_from_checkout", return_value=True),
        ):
            self.assertEqual(resources.launcher_command(), [str(run_script)])

    def test_installed_copy_uses_the_console_script(self):
        script = self.tmp / "bin" / "proton-launcher"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        with (
            patch.object(resources, "running_from_checkout", return_value=False),
            patch.object(resources.sys, "executable", str(self.tmp / "bin" / "py")),
        ):
            self.assertEqual(resources.installed_command(), script)
            self.assertEqual(resources.launcher_command(), [str(script)])
            game = GameEntry(GameSource.STEAM, 42, "G", Path("/s"), Path("/l"))
            entry = desktop_entries.render_entry(game, "steam:42")
        self.assertIn(f'Exec="{script}" "--launch" "steam:42"', entry)
        self.assertNotIn("\nPath=", entry)

    def test_installed_copy_without_a_script_uses_python_m(self):
        with (
            patch.object(resources, "running_from_checkout", return_value=False),
            patch.object(resources, "installed_command", return_value=None),
        ):
            command = resources.launcher_command()
        self.assertEqual(command[1:], ["-m", "proton_launcher"])

    def test_checkout_entry_keeps_the_working_directory(self):
        game = GameEntry(GameSource.STEAM, 42, "G", Path("/s"), Path("/l"))
        with patch.object(resources, "running_from_checkout", return_value=True):
            entry = desktop_entries.render_entry(game, "steam:42")
        self.assertIn(f"\nPath={resources.CHECKOUT_ROOT}\n", entry)


class ArchPackageTests(unittest.TestCase):
    def test_pkgbuild_and_desktop_file(self):
        folder = PROJECT_ROOT / "packaging" / "arch"
        pkgbuild = (folder / "PKGBUILD").read_text()
        self.assertIn("pkgname=proton-launcher-git", pkgbuild)
        self.assertIn("python -m build --wheel --no-isolation", pkgbuild)
        self.assertIn('python -m installer --destdir="$pkgdir"', pkgbuild)
        for package in ("'python>=3.14'", "'pyside6'", "'python-vdf'"):
            self.assertIn(package, pkgbuild)
        desktop = (folder / "proton-launcher.desktop").read_text()
        self.assertIn("Exec=proton-launcher\n", desktop)
        self.assertIn("Icon=proton-launcher\n", desktop)


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    unittest.main()
