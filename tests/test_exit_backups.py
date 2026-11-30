# SPDX-License-Identifier: GPL-3.0-only
"""Save backups when a game session ends (worker and launcher paths)."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher import exit_backups, session_worker  # noqa: E402
from proton_launcher.exit_backup_controller import (  # noqa: E402
    ExitBackupController,
    ExitBackupTask,
)
from proton_launcher.exit_backups import (  # noqa: E402
    DEFERRED,
    EMPTY,
    FAILED,
    OFF,
    PENDING,
    SAVED,
    SETTLE_DELAY,
    UNAVAILABLE,
    UNCHANGED,
    ExitBackupResult,
    after_session_exit,
    other_session_running,
    run_exit_backup,
    session_backup_prefix,
    settings_from_config,
)
from proton_launcher.models import GameEntry, GameSource, LaunchSpec  # noqa: E402
from proton_launcher.profiles import ConfigStore, ConfigValidator  # noqa: E402
from proton_launcher.save_backup_dialog import (  # noqa: E402
    REASON_LABELS,
    SaveBackupDialog,
)
from proton_launcher.save_backups import (  # noqa: E402
    AFTER_EXIT_REASON,
    MACHINE_ENVIRONMENT,
    backup_after_exit,
    backup_lock,
    create_backup,
    list_backups,
    mark_location,
    normalize_backup_settings,
    prune_backups,
)
from proton_launcher.sessions import (  # noqa: E402
    SessionKind,
    SessionManager,
    SessionRecord,
)
from proton_launcher.ui import MainWindow  # noqa: E402
from tests import test_ui  # noqa: E402
from tests.test_save_backups import GAME_KEY, PrefixTestCase, write  # noqa: E402

ENABLED = {"paths": ["%APPDATA%\\Foo"], "keep": 10, "backup_after_exit": True}


def app() -> QApplication:
    instance = QApplication.instance() or QApplication([])
    instance.setQuitOnLastWindowClosed(False)
    return instance


class SaveTestCase(PrefixTestCase):
    def setUp(self):
        super().setUp()
        self.saves = self.user / "AppData" / "Roaming" / "Foo"
        write(self.saves / "slot1.sav", "one")

    def change(self) -> None:
        path = self.saves / "slot1.sav"
        write(path, path.read_text() + "+")
        stamp = time.time() + 5
        os.utime(path, (stamp, stamp))


# Settings ------------------------------------------------------------------


class SettingTests(SaveTestCase):
    def config(self, value) -> dict:
        store = ConfigStore(self.root / "config.json")
        store.ensure_game(GAME_KEY)
        data = json.loads(json.dumps(store.data))
        data["games"][GAME_KEY]["save_backups"] = {"paths": [], "keep": 3, **value}
        return data

    def test_validator_resets_a_non_boolean_flag(self):
        report = ConfigValidator.validate(self.config({"backup_after_exit": "yes"}))
        self.assertFalse(report.errors)
        self.assertIsNotNone(report.repaired)
        backups = report.repaired["games"][GAME_KEY]["save_backups"]
        self.assertIs(backups["backup_after_exit"], False)
        self.assertTrue(
            any(
                issue.path.endswith("save_backups.backup_after_exit")
                for issue in report.issues
            )
        )

    def test_validator_keeps_a_boolean_flag(self):
        report = ConfigValidator.validate(self.config({"backup_after_exit": True}))
        self.assertFalse(report.errors)
        self.assertIsNone(report.repaired)

    def test_normalized_settings_keep_the_flag_only_when_enabled(self):
        self.assertNotIn("backup_after_exit", normalize_backup_settings({}))
        self.assertNotIn(
            "backup_after_exit", normalize_backup_settings({"backup_after_exit": 1})
        )
        self.assertIs(
            normalize_backup_settings({"backup_after_exit": True})["backup_after_exit"],
            True,
        )

    def test_dialog_checkbox_round_trips(self):
        app()
        game = GameEntry(GameSource.STEAM, 4242, "Foo", self.root, self.root)
        dialog = SaveBackupDialog(game, self.prefix, ENABLED)
        try:
            self.assertTrue(dialog.after_exit.isChecked())
            self.assertEqual(dialog.after_exit.text(), "Back up when the game exits")
            dialog.after_exit.setChecked(False)
            self.assertNotIn("backup_after_exit", dialog.settings())
            dialog.after_exit.setChecked(True)
            self.assertIs(dialog.settings()["backup_after_exit"], True)
        finally:
            dialog.deleteLater()

    def test_settings_come_from_the_config_file_with_the_global_folder(self):
        config = self.root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "settings": {"save_backup_location": "/mnt/sync"},
                    "games": {GAME_KEY: {"save_backups": ENABLED}},
                }
            )
        )
        settings = settings_from_config(config, GAME_KEY)
        self.assertIs(settings["backup_after_exit"], True)
        self.assertEqual(settings["location"], "/mnt/sync")
        self.assertEqual(settings_from_config(config, "other")["paths"], [])
        self.assertIsNone(settings_from_config(self.root / "missing.json", GAME_KEY))


# The backup kind -------------------------------------------------------------


class KindTests(SaveTestCase):
    def test_after_exit_backups_are_named_listed_and_labelled(self):
        info = backup_after_exit(GAME_KEY, ENABLED, self.prefix)
        self.assertRegex(info.name, r"^\d{8}T\d{6}\.\d{6}Z-after-exit\.zip$")
        self.assertEqual(info.reason, AFTER_EXIT_REASON)
        self.assertFalse(info.is_manual)
        self.assertEqual(
            [item.reason for item in list_backups(GAME_KEY)], [AFTER_EXIT_REASON]
        )
        self.assertEqual(REASON_LABELS[AFTER_EXIT_REASON], "After exit")

    def test_disabled_setting_makes_no_backup(self):
        settings = {**ENABLED, "backup_after_exit": False}
        self.assertIsNone(backup_after_exit(GAME_KEY, settings, self.prefix))
        self.assertEqual(list_backups(GAME_KEY), [])

    def test_after_exit_backups_carry_this_computers_name_in_a_sync_folder(self):
        sync = self.root / "Sync"
        sync.mkdir()
        mark_location(sync)
        with patch.dict(os.environ, {MACHINE_ENVIRONMENT: "desk"}):
            info = backup_after_exit(
                GAME_KEY, {**ENABLED, "location": str(sync)}, self.prefix
            )
        self.assertTrue(info.name.endswith("-after-exit@desk.zip"))
        self.assertEqual(info.path.parent.parent, sync)

    def test_after_exit_backups_are_pruned_before_manual_ones(self):
        manual = create_backup(GAME_KEY, ENABLED, self.prefix, "manual")
        made = []
        for _ in range(3):
            self.change()
            made.append(backup_after_exit(GAME_KEY, ENABLED, self.prefix))
        deleted = prune_backups(GAME_KEY, 2)
        self.assertEqual(deleted, [made[0].path, made[1].path])
        remaining = {info.path for info in list_backups(GAME_KEY)}
        self.assertEqual(remaining, {manual.path, made[2].path})


class ResultTests(SaveTestCase):
    def test_saved_then_unchanged(self):
        result = run_exit_backup(GAME_KEY, ENABLED, self.prefix)
        self.assertEqual(result.status, SAVED)
        self.assertRegex(
            result.message, r"^Save backup after exit: saved 1 file \(\d+ B\)$"
        )
        again = run_exit_backup(GAME_KEY, ENABLED, self.prefix)
        self.assertEqual(again.status, UNCHANGED)
        self.assertEqual(again.message, "Save backup after exit skipped: no changes")
        self.assertEqual(len(list_backups(GAME_KEY)), 1)

    def test_off_and_empty(self):
        self.assertEqual(
            run_exit_backup(
                GAME_KEY, {**ENABLED, "backup_after_exit": False}, self.prefix
            ).status,
            OFF,
        )
        empty = {**ENABLED, "paths": ["%APPDATA%\\Missing"]}
        self.assertEqual(run_exit_backup(GAME_KEY, empty, self.prefix).status, EMPTY)

    def test_unavailable_folder_skips_with_a_message(self):
        missing = self.root / "Unplugged"
        result = run_exit_backup(
            GAME_KEY, {**ENABLED, "location": str(missing)}, self.prefix
        )
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertTrue(result.message.startswith("Save backup after exit skipped: "))
        self.assertIn(str(missing), result.message)
        self.assertFalse(result.failed)
        self.assertFalse(missing.exists())

    def test_failure_is_reported_not_raised(self):
        with patch(
            "proton_launcher.exit_backups.backup_after_exit",
            side_effect=OSError("disk full"),
        ):
            result = run_exit_backup(GAME_KEY, ENABLED, self.prefix)
        self.assertEqual(result.status, FAILED)
        self.assertTrue(result.failed)
        self.assertEqual(result.message, "Save backup after exit failed: disk full")


class LockTests(SaveTestCase):
    def test_concurrent_backups_make_one_archive(self):
        # Worker and launcher racing on the same unchanged saves.
        results = []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            results.append(backup_after_exit(GAME_KEY, ENABLED, self.prefix))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(item is not None for item in results), 1)
        self.assertEqual(len(list_backups(GAME_KEY)), 1)

    def test_a_held_lock_times_out(self):
        directory = self.root / "lockme"
        directory.mkdir()
        with backup_lock(directory):
            failures = []

            def other():
                try:
                    with backup_lock(directory, timeout=0.2):
                        pass
                except OSError as error:
                    failures.append(str(error))

            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
        self.assertEqual(len(failures), 1)
        self.assertIn("still running", failures[0])
        with backup_lock(directory, timeout=0.2):
            pass


# Session worker (window closed) ---------------------------------------------


class WorkerTests(SaveTestCase):
    def setUp(self):
        super().setUp()
        self.records = self.root / "sessions"
        self.records.mkdir()
        self.config = self.root / "config.json"
        self.write_config(ENABLED)
        # The session ran in a profile's own prefix, not the game's default.
        self.default_prefix = self.root / "default-prefix"
        self.record = self.write_record("me", prefix=str(self.prefix))
        self.payload = {
            "exit_backup_config": str(self.config),
            "records_dir": str(self.records),
        }
        self.sleeps: list[float] = []

    def write_config(self, backups: dict) -> None:
        self.config.write_text(
            json.dumps({"settings": {}, "games": {GAME_KEY: {"save_backups": backups}}})
        )

    def write_record(self, session_id: str, **fields) -> Path:
        data = {
            "id": session_id,
            "kind": "primary",
            "game_key": GAME_KEY,
            "game_name": "Foo",
            "prefix": str(self.default_prefix),
            "backend": "process-group",
            "phase": "running",
            "started_at": 1.0,
            "ended_at": 2.0,
            "exit_backup": PENDING,
            **fields,
        }
        path = self.records / f"{session_id}.json"
        path.write_text(json.dumps(data))
        return path

    def run_worker(self, **options):
        options.setdefault("processes", lambda: set())
        options.setdefault("alive", lambda data: True)
        return after_session_exit(
            self.payload, self.record, sleep=self.sleeps.append, **options
        )

    def stored(self) -> dict:
        return json.loads(self.record.read_text())

    def test_backs_up_the_sessions_prefix_and_marks_the_record(self):
        result = self.run_worker()
        self.assertEqual(result.status, SAVED)
        self.assertIn(SETTLE_DELAY, self.sleeps)
        stored = self.stored()
        self.assertEqual(stored["exit_backup"], SAVED)
        self.assertEqual(stored["exit_backup_message"], result.message)
        self.assertEqual(session_backup_prefix(stored), self.prefix)
        [info] = list_backups(GAME_KEY)
        self.assertEqual(info.reason, AFTER_EXIT_REASON)

    def test_waits_for_leftover_session_processes_first(self):
        answers = iter([{11, 12}, {12}, set()])
        self.run_worker(processes=lambda: next(answers))
        self.assertEqual(
            self.sleeps,
            [exit_backups.PROCESS_POLL_INTERVAL] * 2 + [SETTLE_DELAY],
        )

    def test_unchanged_saves_make_no_second_backup(self):
        self.run_worker()
        self.record = self.write_record("again", prefix=str(self.prefix))
        result = self.run_worker()
        self.assertEqual(result.status, UNCHANGED)
        self.assertEqual(len(list_backups(GAME_KEY)), 1)

    def test_option_off_is_recorded_without_waiting(self):
        self.write_config({**ENABLED, "backup_after_exit": False})
        self.assertEqual(self.run_worker().status, OFF)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.stored()["exit_backup"], OFF)
        self.assertEqual(list_backups(GAME_KEY), [])

    def test_stopped_session_is_left_to_the_launcher(self):
        self.record = self.write_record("me", prefix=str(self.prefix), phase="stopping")
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.stored()["exit_backup"], PENDING)
        self.assertEqual(list_backups(GAME_KEY), [])

    def test_unreadable_config_is_left_to_the_launcher(self):
        self.config.write_text("{broken")
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.stored()["exit_backup"], PENDING)

    def test_not_applicable_sessions_are_ignored(self):
        self.record = self.write_record("me", exit_backup="")
        self.assertIsNone(self.run_worker())
        self.assertNotIn("exit_backup_message", self.stored())

    def test_defers_while_another_session_of_the_game_runs(self):
        self.write_record("other", ended_at=0.0, prefix="/elsewhere")
        alive = MagicMock(return_value=True)
        result = self.run_worker(alive=alive)
        self.assertEqual(result.status, DEFERRED)
        self.assertEqual(self.stored()["exit_backup"], DEFERRED)
        self.assertEqual(list_backups(GAME_KEY), [])
        self.assertEqual(alive.call_args.args[0]["id"], "other")

    def test_another_session_in_the_same_prefix_also_defers(self):
        self.write_record(
            "other", game_key="steam:x:1", ended_at=0.0, prefix=str(self.prefix)
        )
        self.assertEqual(self.run_worker().status, DEFERRED)

    def test_ended_dead_or_unrelated_sessions_do_not_defer(self):
        self.write_record("ended", ended_at=5.0)
        self.write_record("finished", ended_at=0.0, phase="finished")
        self.write_record("unrelated", game_key="steam:x:1", ended_at=0.0, prefix="/x")
        self.write_record("tool", kind="tool", ended_at=0.0)
        self.write_record("dead", ended_at=0.0)
        record = json.loads(self.record.read_text())
        self.assertFalse(
            other_session_running(
                self.records, record, lambda data: data["id"] != "dead"
            )
        )

    def test_worker_runs_the_backup_after_the_game_exits(self):
        record = self.records / "spec-record.json"
        payload = {
            "record_path": str(record),
            "log_path": str(self.root / "log.txt"),
            "launch_spec": {},
            "track_exit": True,
        }
        spec = self.root / "spec.json"
        spec.write_text(json.dumps(payload))
        order = []
        with (
            patch.object(session_worker, "_redirect_log"),
            patch.object(
                session_worker,
                "_run_and_record_exit",
                side_effect=lambda *_: order.append("game") or 3,
            ),
            patch.object(
                session_worker,
                "after_session_exit",
                side_effect=lambda *args, **_: order.append(("backup", args)),
            ),
        ):
            self.assertEqual(session_worker.run(spec), 3)
        self.assertEqual(order, ["game", ("backup", (payload, record))])


# SessionManager --------------------------------------------------------------


class ManagerTests(PrefixTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": str(self.root / "state"),
                "XDG_RUNTIME_DIR": str(self.root / "run"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(SessionManager, "_detect_systemd", return_value=True):
            self.manager = SessionManager()

    def start(self, kind: SessionKind, config: str):
        payloads = []
        with (
            patch.object(
                self.manager,
                "_private_json",
                side_effect=lambda path, value: payloads.append(value),
            ),
            patch(
                "proton_launcher.sessions.subprocess.run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ),
        ):
            record = self.manager.start(
                kind,
                LaunchSpec("/bin/true", [], {}, str(self.root)),
                GAME_KEY,
                "Foo",
                self.prefix,
                exit_backup_config=config,
            )
        return record, next(item for item in payloads if "launch_spec" in item)

    def test_primary_sessions_start_pending_with_the_config_path(self):
        record, payload = self.start(SessionKind.PRIMARY, "/cfg.json")
        self.assertEqual(record.exit_backup, PENDING)
        self.assertEqual(payload["exit_backup_config"], "/cfg.json")
        record, payload = self.start(SessionKind.PRIMARY, "")
        self.assertEqual(record.exit_backup, "")
        self.assertFalse(payload["exit_backup_config"])
        record, payload = self.start(SessionKind.TOOL, "/cfg.json")
        self.assertEqual(record.exit_backup, "")
        self.assertFalse(payload["exit_backup_config"])

    def test_mark_exit_backup_merges_into_the_record(self):
        path = self.manager.records_dir / "abc.json"
        path.write_text(json.dumps({"id": "abc", "phase": "finished"}))
        record = SessionRecord("abc", "primary", GAME_KEY, "Foo", "/p", "systemd")
        self.manager.mark_exit_backup(record, SAVED, "done")
        stored = json.loads(path.read_text())
        self.assertEqual((stored["exit_backup"], stored["phase"]), (SAVED, "finished"))
        # A removed record is not recreated with only these fields.
        missing = SessionRecord("gone", "primary", GAME_KEY, "Foo", "/p", "systemd")
        self.manager.mark_exit_backup(missing, SAVED, "done")
        self.assertFalse((self.manager.records_dir / "gone.json").exists())


# Launcher (window open) --------------------------------------------------------


def finished_record(
    session_id: str, status: str, *, ended_at: float = 10.0, message: str = "", **fields
) -> SessionRecord:
    values = {
        "game_key": GAME_KEY,
        "game_name": "Foo",
        "prefix": "/prefixes/foo",
        **fields,
    }
    return SessionRecord(
        session_id,
        fields.pop("kind", "primary"),
        values["game_key"],
        values["game_name"],
        values["prefix"],
        "systemd",
        phase="finished",
        started_at=1.0,
        ended_at=ended_at,
        exit_backup=status,
        exit_backup_message=message,
    )


def running_record(session_id: str, **fields) -> SessionRecord:
    return SessionRecord(
        session_id,
        fields.get("kind", "primary"),
        fields.get("game_key", GAME_KEY),
        "Foo",
        fields.get("prefix", "/prefixes/foo"),
        "systemd",
        phase="running",
    )


class ControllerTests(PrefixTestCase):
    def setUp(self):
        super().setUp()
        app()
        self.log = MagicMock()
        self.notify = MagicMock()
        self.mark = MagicMock()
        self.settings = dict(ENABLED)
        self.controller = ExitBackupController(
            None,
            settings_for=lambda key: self.settings,
            log=self.log,
            notify=self.notify,
            mark=self.mark,
        )
        self.addCleanup(self.controller.deleteLater)
        # Stopped on its own: patch.stopall would also undo the environment.
        self.pool_patch = patch.object(self.controller.pool, "start")
        self.start = self.pool_patch.start()
        self.addCleanup(self.pool_patch.stop)

    def started(self) -> list[SessionRecord]:
        return [call.args[0].record for call in self.start.call_args_list]

    def test_pending_session_runs_on_the_thread_pool(self):
        with patch("proton_launcher.exit_backup_controller.run_exit_backup") as backup:
            self.controller.sessions_finished([finished_record("a", PENDING)])
            self.controller.sessions_polled([])
            backup.assert_not_called()
        [task] = [call.args[0] for call in self.start.call_args_list]
        self.assertIsInstance(task, ExitBackupTask)
        self.assertEqual(task.record.id, "a")
        self.assertTrue(self.controller.busy())

    def test_worker_results_are_reported_and_not_redone(self):
        self.controller.sessions_finished(
            [
                finished_record(
                    "a", SAVED, message="Save backup after exit: saved 2 files (1 KiB)"
                )
            ]
        )
        self.controller.sessions_polled([])
        self.start.assert_not_called()
        self.log.assert_called_once_with(
            "Save backup after exit: saved 2 files (1 KiB)", GAME_KEY
        )
        self.notify.assert_not_called()

    def test_worker_failure_shows_a_tray_message(self):
        self.controller.sessions_finished(
            [finished_record("a", FAILED, message="Save backup after exit failed: x")]
        )
        self.log.assert_called_once_with("Save backup after exit failed: x", GAME_KEY)
        self.notify.assert_called_once()
        self.assertIn("failed: x", self.notify.call_args.args[0])

    def test_unavailable_folder_is_logged_without_a_tray_message(self):
        self.controller.sessions_finished(
            [
                finished_record(
                    "a", UNAVAILABLE, message="Save backup after exit skipped: gone"
                )
            ]
        )
        self.log.assert_called_once()
        self.notify.assert_not_called()

    def test_waits_while_another_session_of_the_game_runs(self):
        self.controller.sessions_finished([finished_record("a", PENDING)])
        self.controller.sessions_polled([running_record("b", prefix="/other")])
        self.start.assert_not_called()
        # Same prefix, different game: still waits.
        self.controller.sessions_polled(
            [running_record("c", game_key="steam:x:1", prefix="/prefixes/foo")]
        )
        self.start.assert_not_called()
        # Other games' sessions and non-game sessions do not hold it back.
        self.controller.sessions_polled(
            [
                running_record("d", game_key="steam:x:1", prefix="/other"),
                running_record("e", kind="tool"),
            ]
        )
        self.assertEqual([record.id for record in self.started()], ["a"])

    def test_later_worker_backup_supersedes_a_waiting_session(self):
        self.controller.sessions_finished([finished_record("a", DEFERRED, ended_at=5)])
        self.controller.sessions_polled([running_record("b")])
        self.controller.sessions_finished(
            [
                finished_record(
                    "b",
                    SAVED,
                    ended_at=9,
                    message="Save backup after exit: saved 1 file (3 B)",
                )
            ]
        )
        self.controller.sessions_polled([])
        self.start.assert_not_called()
        self.assertEqual(self.controller.waiting, {})

    def test_worker_backup_of_another_prefix_does_not_cover_a_waiting_session(self):
        # Two profiles of the game with their own prefixes: A ends first and
        # defers; B's worker backs up only B's prefix.
        self.controller.sessions_finished(
            [finished_record("a", DEFERRED, ended_at=5, prefix="/prefixes/a")]
        )
        self.controller.sessions_polled([running_record("b", prefix="/prefixes/b")])
        self.start.assert_not_called()
        self.controller.sessions_finished(
            [
                finished_record(
                    "b",
                    SAVED,
                    ended_at=9,
                    prefix="/prefixes/b",
                    message="Save backup after exit: saved 1 file (3 B)",
                )
            ]
        )
        self.controller.sessions_polled([])
        self.assertEqual([record.id for record in self.started()], ["a"])

    def test_waiting_sessions_in_two_prefixes_each_get_a_backup(self):
        self.controller.sessions_finished(
            [
                finished_record("a", PENDING, ended_at=5, prefix="/prefixes/a"),
                finished_record("b", PENDING, ended_at=9, prefix="/prefixes/b"),
            ]
        )
        self.controller.sessions_polled([])
        # One backup of a game at a time.
        self.assertEqual([record.id for record in self.started()], ["a"])
        self.controller._finished(self.started()[0], ExitBackupResult(UNCHANGED, "m"))
        self.controller.sessions_polled([])
        self.assertEqual([record.id for record in self.started()], ["a", "b"])

    def test_one_backup_for_several_waiting_sessions_of_a_game(self):
        self.controller.sessions_finished(
            [
                finished_record("late", PENDING, ended_at=9),
                finished_record("early", DEFERRED, ended_at=5),
            ]
        )
        self.controller.sessions_polled([])
        self.assertEqual([record.id for record in self.started()], ["late"])

    def test_no_second_backup_of_a_game_while_one_runs(self):
        self.controller.sessions_finished([finished_record("a", PENDING)])
        self.controller.sessions_polled([])
        self.controller.sessions_finished([finished_record("b", PENDING, ended_at=20)])
        self.controller.sessions_polled([])
        self.assertEqual(len(self.start.call_args_list), 1)
        self.controller._finished(self.started()[0], ExitBackupResult(UNCHANGED, "m"))
        self.controller.sessions_polled([])
        self.assertEqual([record.id for record in self.started()], ["a", "b"])

    def test_option_off_marks_without_a_task(self):
        self.settings = {**ENABLED, "backup_after_exit": False}
        record = finished_record("a", PENDING)
        self.controller.sessions_finished([record])
        self.controller.sessions_polled([])
        self.start.assert_not_called()
        self.mark.assert_called_once_with(record, OFF, "")

    def test_not_applicable_sessions_are_ignored(self):
        self.controller.sessions_finished([finished_record("a", "")])
        self.controller.sessions_polled([])
        self.start.assert_not_called()
        self.log.assert_not_called()

    def test_task_marks_the_record_and_reports_failure(self):
        record = finished_record("a", PENDING)
        task = ExitBackupTask(record, ENABLED, self.mark, self.controller.signals)
        self.controller.running.add(GAME_KEY)
        with patch(
            "proton_launcher.exit_backup_controller.run_exit_backup",
            return_value=ExitBackupResult(
                FAILED, "Save backup after exit failed: boom"
            ),
        ) as backup:
            task.run()
        backup.assert_called_once_with(GAME_KEY, ENABLED, Path("/prefixes/foo"))
        self.mark.assert_called_once_with(
            record, FAILED, "Save backup after exit failed: boom"
        )
        QApplication.processEvents()
        self.log.assert_called_once_with(
            "Save backup after exit failed: boom", GAME_KEY
        )
        self.notify.assert_called_once()
        self.assertFalse(self.controller.busy())

    def test_real_pool_run_backs_up_off_the_gui_thread(self):
        self.pool_patch.stop()
        saves = self.user / "AppData" / "Roaming" / "Foo"
        write(saves / "slot.sav", "data")
        record = finished_record("a", PENDING, prefix=str(self.prefix))
        threads = []
        real = run_exit_backup

        def recording(*args):
            threads.append(threading.current_thread())
            return real(*args)

        with patch(
            "proton_launcher.exit_backup_controller.run_exit_backup",
            side_effect=recording,
        ):
            self.controller.sessions_finished([record])
            self.controller.sessions_polled([])
            self.assertTrue(self.controller.wait_for_running(10_000))
        QApplication.processEvents()
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], threading.main_thread())
        self.mark.assert_called_once()
        self.assertEqual(self.mark.call_args.args[1], SAVED)
        self.assertIn("saved 1 file", self.log.call_args.args[0])
        self.assertEqual(list_backups(GAME_KEY)[0].reason, AFTER_EXIT_REASON)


class WindowTests(PrefixTestCase):
    """The window hands finished sessions to the controller."""

    def setUp(self):
        super().setUp()
        app()
        patcher = patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": str(self.root / "state"),
                "XDG_RUNTIME_DIR": str(self.root / "run"),
                "XDG_CACHE_HOME": str(self.root / "cache"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.window = MainWindow(ConfigStore(self.root / "config.json"))
        self.addCleanup(self.close)

    def close(self):
        self.window._force_quit = True
        self.window.close()
        QApplication.processEvents()

    def test_finished_session_triggers_a_pooled_backup(self):
        store = self.window.store
        store.ensure_game(GAME_KEY)
        store.game_data(GAME_KEY)["save_backups"] = dict(ENABLED)
        store.settings["save_backup_location"] = str(self.root / "Sync")
        record = finished_record("a", PENDING, prefix=str(self.prefix))
        self.window.sessions = MagicMock()
        self.window.sessions.take_finished.return_value = [record]
        with (
            patch.object(self.window.exit_backups.pool, "start") as start,
            patch("proton_launcher.exit_backup_controller.run_exit_backup") as backup,
        ):
            self.window._apply_sessions([])
        backup.assert_not_called()
        [task] = [call.args[0] for call in start.call_args_list]
        self.assertIs(task.record, record)
        self.assertIs(task.settings["backup_after_exit"], True)
        self.assertEqual(task.settings["location"], str(self.root / "Sync"))

    def test_worker_result_is_logged_to_the_games_console(self):
        record = finished_record(
            "a", SAVED, message="Save backup after exit: saved 3 files (1.2 MiB)"
        )
        self.window.sessions = MagicMock()
        self.window.sessions.take_finished.return_value = [record]
        with patch.object(self.window.exit_backups.pool, "start") as start:
            self.window._apply_sessions([])
        start.assert_not_called()
        self.assertIn(
            "Save backup after exit: saved 3 files (1.2 MiB)",
            self.window.console_lines[GAME_KEY],
        )


class LaunchTests(unittest.TestCase):
    """A Proton launch asks the session for an after-exit backup."""

    setUpClass = classmethod(test_ui.UiTests.setUpClass.__func__)
    setUp = test_ui.UiTests.setUp
    tearDown = test_ui.UiTests.tearDown

    def launch(self):
        game = self.window.current_game()
        with (
            patch.object(self.window.sessions, "start") as start,
            patch.object(self.window, "_refresh_sessions"),
        ):
            start.return_value = SessionRecord(
                "r", "primary", game.key, game.name, "/tmp", "process-group"
            )
            self.window.launch()
        return start

    def test_proton_launch_passes_the_config_path(self):
        start = self.launch()
        primary = start.call_args
        self.assertEqual(primary.args[0], SessionKind.PRIMARY)
        self.assertEqual(
            primary.kwargs["exit_backup_config"], str(self.window.store.path)
        )


class SettleTests(unittest.TestCase):
    def test_launcher_task_waits_out_the_settle_delay_off_the_gui_thread(self):
        record = finished_record("a", PENDING, ended_at=time.time() - 0.5)
        task = ExitBackupTask(record, ENABLED, MagicMock(), MagicMock())
        with (
            patch("proton_launcher.exit_backup_controller.time.sleep") as sleep,
            patch(
                "proton_launcher.exit_backup_controller.run_exit_backup",
                return_value=ExitBackupResult(UNCHANGED, "m"),
            ),
        ):
            task.run()
        [call] = sleep.call_args_list
        self.assertAlmostEqual(call.args[0], SETTLE_DELAY - 0.5, delta=0.2)
