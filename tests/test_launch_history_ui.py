# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMenu, QMessageBox  # noqa: E402

from proton_launcher.launch_history import (  # noqa: E402
    RESULT_FAILED,
    RESULT_WORKED,
    LaunchHistory,
    LaunchRecord,
)
from proton_launcher.launch_history_dialog import (  # noqa: E402
    LaunchHistoryDialog,
    LaunchResultBar,
    RunComparisonDialog,
)
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.performance import (  # noqa: E402
    PerformanceSummary,
    history_entry,
)
from proton_launcher.performance_dialog import PerformanceHistoryDialog  # noqa: E402
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.sessions import SessionRecord  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402

GAME_KEY = "shortcut:/steam:42"


def perf_entry(session_id: str, started_at: float, avg: float, log: str = "") -> dict:
    summary = PerformanceSummary(
        frames=600,
        duration=60.0,
        avg_fps=avg,
        low_1_fps=avg * 0.8,
        low_01_fps=avg * 0.6,
        max_frame_time=25.0,
        spikes=3,
    )
    return history_entry(
        summary, session_id=session_id, profile="Fast", started_at=started_at, log=log
    )


def mangohud_log(frame_times: list[float]) -> str:
    lines = ["os,cpu,gpu\n", "Linux,CPU,GPU\n", "fps,frametime,elapsed\n"]
    elapsed = 0.0
    for frame_time in frame_times:
        elapsed += frame_time * 1e6
        lines.append(f"{1000 / frame_time:.3f},{frame_time},{int(elapsed)}\n")
    return "".join(lines)


def record(session_id: str, started_at: float, **changes) -> LaunchRecord:
    profile = LaunchProfile("p1", "Fast", GAME_KEY, proton_path="/p/proton")
    base = LaunchRecord(
        session_id,
        GAME_KEY,
        "Example",
        started_at=started_at,
        ended_at=started_at + 30,
        duration=30.0,
        profile_id="p1",
        profile_name="Fast",
        profile=profile.to_dict(),
        proton_name="GE-Proton9-20",
        proton_path="/p/proton",
        prefix="/compat/42",
        gpu_name="System default",
    )
    return replace(base, **changes)


class QtTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)

    def tearDown(self):
        self.app.processEvents()
        self.directory.cleanup()


class HistoryDialogTests(QtTestCase):
    def make_dialog(self, records, **values) -> LaunchHistoryDialog:
        dialog = LaunchHistoryDialog("Example", GAME_KEY, records, **values)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_lists_runs_with_steam_marking_and_filters(self):
        records = [
            record("a", 100.0, result=RESULT_WORKED),
            record("b", 200.0, method="steam", proton_name="Chosen by Steam"),
            record("c", 300.0, result=RESULT_FAILED, performance_session_id="c"),
        ]
        dialog = self.make_dialog(
            records, performance_entries=[perf_entry("c", 300.0, 90.0)]
        )
        table = dialog.table
        self.assertEqual(table.rowCount(), 3)
        # Newest first.
        self.assertEqual(table.item(0, 5).text(), "Didn't work")
        self.assertIn("90 FPS", table.item(0, 6).text())
        self.assertIn("Launch through Steam", table.item(1, 1).text())
        self.assertEqual(table.item(1, 2).text(), "Through Steam")
        self.assertEqual(table.item(2, 4).text(), "30 s")

        dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("worked"))
        self.assertEqual([item.session_id for item in dialog.visible], ["a"])
        dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("performance"))
        self.assertEqual([item.session_id for item in dialog.visible], ["c"])

    def test_marks_and_clears_selected_runs_through_the_tracker(self):
        calls = []

        class Tracker:
            def set_result(self, game_key, session_id, result):
                calls.append((game_key, session_id, result))

        dialog = self.make_dialog([record("a", 100.0)], tracker=Tracker())
        dialog.table.selectRow(0)
        dialog.worked_button.click()
        self.assertEqual(dialog.table.item(0, 5).text(), "Worked")
        dialog.clear_button.click()
        self.assertEqual(dialog.table.item(0, 5).text(), "")
        self.assertEqual(calls, [(GAME_KEY, "a", RESULT_WORKED), (GAME_KEY, "a", "")])
        # The selection survives the refresh.
        self.assertEqual(len(dialog.selected_records()), 1)

    def test_compare_to_last_working_run_shows_changed_settings(self):
        working = record("a", 100.0, result=RESULT_WORKED)
        broken = record("b", 200.0, proton_name="GE-Proton10-1")
        broken.profile["enable_hdr"] = True
        dialog = self.make_dialog([working, broken])
        dialog.table.selectRow(0)
        dialog.compare_working_button.click()
        comparison = dialog.comparison
        self.assertIsInstance(comparison, RunComparisonDialog)
        self.assertIs(comparison.left, working)
        self.assertIs(comparison.right, broken)
        rows = comparison.setting_rows()
        self.assertIn(("Proton", "", ""), rows)
        self.assertIn(("Proton build", "GE-Proton9-20", "GE-Proton10-1"), rows)
        self.assertIn(("Enable HDR", "Off", "On"), rows)
        changed_only = len(rows)
        comparison.show_all.setChecked(True)
        self.assertGreater(len(comparison.setting_rows()), changed_only)
        self.assertIn(("Enable HDR (changed)", "Off", "On"), comparison.setting_rows())
        self.assertIsNone(comparison.metrics_table)
        comparison.close()

    def test_compare_to_last_working_without_one_explains(self):
        dialog = self.make_dialog([record("a", 100.0)])
        dialog.table.selectRow(0)
        with patch.object(QMessageBox, "information") as information:
            dialog.compare_to_last_working()
        information.assert_called_once()
        self.assertIsNone(dialog.comparison)

    def test_compare_selected_puts_older_run_left_and_shows_performance(self):
        root = self.tmp / "perf"
        for name, frame_time in (("a", 10.0), ("b", 12.0)):
            (root / name).mkdir(parents=True)
            (root / name / "game.csv").write_text(mangohud_log([frame_time] * 50))
        entries = [
            perf_entry("a", 100.0, 100.0, log="a/game.csv"),
            perf_entry("b", 200.0, 110.0, log="b/game.csv"),
        ]
        dialog = self.make_dialog(
            [
                record("a", 100.0, performance_session_id="a"),
                record("b", 200.0, performance_session_id="b"),
            ],
            performance_entries=entries,
            root=root,
        )
        dialog.table.selectAll()
        self.assertTrue(dialog.compare_button.isEnabled())
        dialog.compare_button.click()
        comparison = dialog.comparison
        self.assertEqual(comparison.left.session_id, "a")
        table = comparison.metrics_table
        self.assertEqual(table.rowCount(), 6)
        self.assertEqual(table.item(0, 0).text(), "Average FPS")
        self.assertEqual(table.item(0, 1).text(), "100")
        self.assertEqual(table.item(0, 2).text(), "110")
        self.assertEqual(table.item(0, 3).text(), "+10.0 (+10.0 %), better")
        self.assertEqual(comparison.setting_rows(), [("No settings differ", "", "")])
        comparison.pool.waitForDone(5000)
        self.app.processEvents()
        labels = [label for label, _points in comparison.chart.series]
        self.assertEqual(len(labels), 2)
        self.assertTrue(labels[0].startswith("A: "))
        comparison.close()

    def test_open_log_and_create_profile(self):
        log = self.tmp / "s.log"
        log.write_text("hello")
        dialog = self.make_dialog(
            [record("a", 100.0, log_path=str(log)), record("b", 50.0)]
        )
        dialog.table.selectRow(0)
        with patch(
            "proton_launcher.launch_history_dialog.QDesktopServices.openUrl"
        ) as open_url:
            dialog.log_button.click()
        self.assertEqual(open_url.call_args.args[0].toLocalFile(), str(log))
        requested = []
        dialog.create_profile_requested.connect(requested.append)
        dialog.create_button.click()
        self.assertEqual([item.session_id for item in requested], ["a"])

        dialog.table.selectRow(1)
        self.assertFalse(dialog.log_button.isEnabled())
        log.unlink()
        dialog.table.selectRow(0)
        with patch.object(QMessageBox, "information") as information:
            dialog.open_log()
        information.assert_called_once()


class ResultBarTests(QtTestCase):
    def test_asks_and_reports_the_answer(self):
        bar = LaunchResultBar()
        self.addCleanup(bar.deleteLater)
        answers = []
        bar.answered.connect(lambda item, result: answers.append((item, result)))
        history = []
        bar.history_requested.connect(history.append)
        run = record("a", 100.0, game_name="Counter-Strike 2", duration=12.0)
        bar.ask(run)
        self.assertFalse(bar.isHidden())
        self.assertEqual(
            bar.label.text(), "Counter-Strike 2 exited after 12 s. Did it work?"
        )
        bar.failed_action.trigger()
        self.assertTrue(bar.isHidden())
        self.assertEqual(answers, [(run, RESULT_FAILED)])
        bar.ask(run)
        bar.history_action.trigger()
        self.assertEqual(history, [GAME_KEY])
        self.assertTrue(bar.isHidden())


class PerformanceDialogCompareTests(QtTestCase):
    def test_two_logged_sessions_can_be_compared(self):
        history = LaunchHistory(self.tmp / "history")
        history.add(record("a", 100.0, performance_session_id="a"))
        newer = record("b", 200.0, performance_session_id="b")
        newer.profile["dxvk_hud"] = "fps"
        history.add(newer)

        from proton_launcher.launch_history_dialog import LaunchHistoryTracker

        tracker = LaunchHistoryTracker(history=history)
        self.addCleanup(tracker.deleteLater)
        entries = [perf_entry("b", 200.0, 120.0), perf_entry("a", 100.0, 100.0)]
        dialog = PerformanceHistoryDialog(
            "Example",
            entries,
            root=self.tmp / "perf",
            game_key=GAME_KEY,
            launch_history=tracker,
        )
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.compare_button.isEnabled())
        dialog.table.selectAll()
        self.assertTrue(dialog.compare_button.isEnabled())
        dialog.compare_button.click()
        comparison = dialog.comparison
        self.assertEqual(comparison.metrics_table.item(0, 1).text(), "100")
        self.assertEqual(comparison.metrics_table.item(0, 2).text(), "120")
        tracker.wait()
        self.app.processEvents()
        self.assertEqual(comparison.left.session_id, "a")
        self.assertIn(("DXVK HUD", "Off", "FPS"), comparison.setting_rows())
        comparison.close()


class MainWindowLaunchHistoryTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
                "LAUNCH_HISTORY_SECRET": "",
            },
        )
        self.environment.start()
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        library = self.tmp / "Library"
        executable = library / "Game" / "Game.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        (proton.parent / "version").write_text("1700000000 GE-Proton9-20\n")
        self.game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            library,
            shortcut_exe=str(executable),
        )
        self.proton = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        self.window.games = [self.game]
        self.window.protons = [self.proton]
        self.window.default_proton = self.proton
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(self.game.label, self.game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()
        self.tracker = self.window.launch_history.tracker

    def tearDown(self):
        self.window.performance.pool.waitForDone(5000)
        self.tracker.wait()
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.environment.stop()
        super().tearDown()

    def settle(self) -> None:
        self.tracker.wait()
        self.app.processEvents()

    def launch(self, started_at: float) -> SessionRecord:
        session = SessionRecord(
            "s1",
            "primary",
            self.game.key,
            self.game.name,
            str(self.game.default_prefix),
            "process-group",
            log_path=str(self.tmp / "s1.log"),
            started_at=started_at,
        )
        self.window.environment_edit.setPlainText(
            "DXVK_ASYNC=1\nLAUNCH_HISTORY_SECRET=hunter2"
        )
        with (
            patch.object(self.window.sessions, "start", return_value=session),
            patch.object(self.window, "_refresh_sessions"),
        ):
            self.assertTrue(self.window.launch(interactive=False))
        self.settle()
        return session

    def test_launch_is_recorded_and_short_session_asks_whether_it_worked(self):
        self.assertTrue(
            any(
                action.text() == "Launch history…"
                for menu in self.window.menuBar().findChildren(QMenu)
                for action in menu.actions()
            )
        )
        session = self.launch(time.time() - 12)
        (stored,) = self.tracker.history.load(self.game.key)
        self.assertEqual(stored.session_id, "s1")
        self.assertEqual(stored.profile_name, "Default")
        self.assertEqual(stored.proton_name, "Test Proton")
        self.assertEqual(stored.proton_version, "GE-Proton9-20")
        self.assertEqual(stored.prefix, str(self.game.default_prefix))
        self.assertEqual(stored.profile["proton_path"], str(self.proton.launcher))
        self.assertEqual(stored.environment["DXVK_ASYNC"], "1")
        self.assertEqual(stored.environment["LAUNCH_HISTORY_SECRET"], "<redacted>")
        self.assertNotIn("hunter2", stored.profile["environment_text"])
        self.assertEqual(stored.log_path, str(self.tmp / "s1.log"))
        self.assertFalse(stored.finished)

        session.ended_at = session.started_at + 12
        session.exit_code = 3
        with patch.object(
            self.window.sessions, "take_finished", return_value=[session]
        ):
            self.window._record_finished_sessions()
        self.settle()
        (stored,) = self.tracker.history.load(self.game.key)
        self.assertEqual(stored.duration, 12.0)
        self.assertEqual(stored.exit_code, 3)
        bar = self.window.launch_history.bar
        self.assertFalse(bar.isHidden())
        self.assertIn("Example exited after 12 s", bar.label.text())

        bar.worked_action.trigger()
        self.settle()
        self.assertTrue(bar.isHidden())
        self.assertEqual(self.tracker.history.load(self.game.key)[0].result, "worked")

    def test_long_session_does_not_ask(self):
        session = self.launch(time.time() - 600)
        session.ended_at = time.time()
        with patch.object(
            self.window.sessions, "take_finished", return_value=[session]
        ):
            self.window._record_finished_sessions()
        self.settle()
        self.assertTrue(self.window.launch_history.bar.isHidden())
        self.assertTrue(self.tracker.history.load(self.game.key)[0].finished)

    def test_history_dialog_creates_and_selects_a_profile_from_a_run(self):
        self.launch(time.time())
        self.window.launch_history.open_history()
        self.settle()
        dialog = self.window.launch_history.dialog
        self.assertEqual(dialog.table.rowCount(), 1)
        dialog.table.selectRow(0)
        with patch.object(QMessageBox, "information"):
            dialog.create_button.click()
        current = self.window.current_profile
        self.assertTrue(current.name.startswith("Default (from "))
        self.assertEqual(current.proton_path, str(self.proton.launcher))
        self.assertFalse(current.use_default_proton)
        names = [profile.name for profile in self.window.store.profiles(self.game.key)]
        self.assertIn("Default", names)
        self.assertEqual(self.window.profile_combo.currentData(), current.id)
        dialog.close()


if __name__ == "__main__":
    unittest.main()
