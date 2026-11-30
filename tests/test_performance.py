# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.performance import (  # noqa: E402
    HISTORY_LIMIT,
    FrameLog,
    PerformanceSummary,
    add_history_entry,
    apply_performance_logging,
    chart_points,
    cleanup_raw_logs,
    create_session_directory,
    format_last_session,
    history_entry,
    main_session_log,
    mangohud_logging_config,
    parse_mangohud_log,
    percentile,
    performance_history,
    read_mangohud_log,
    records_performance,
    resolve_log,
    summarize_frames,
    summarize_session,
    valid_history,
    write_session_metadata,
)
from proton_launcher.performance_dialog import (  # noqa: E402
    PerformanceHistoryDialog,
    PerformanceTracker,
    last_session_markup,
    record_performance_checkbox,
)
from proton_launcher.profiles import ConfigStore, ConfigValidator  # noqa: E402
from proton_launcher.runner import (
    WEMOD_GAME_ENVIRONMENT_VARIABLE,  # noqa: E402
    build_launch_spec,  # noqa: E402
)
from proton_launcher.runtime_options_dialog import RuntimeOptionsDialog  # noqa: E402
from proton_launcher.sessions import SessionRecord  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402

SYSTEM_HEADER = "os,cpu,gpu,ram,kernel,driver,cpuscheduler\n"
SYSTEM_VALUES = (
    "CachyOS,AMD Ryzen 9 7940HS w/ Radeon 780M Graphics,"
    "NVIDIA GeForce RTX 4070 Laptop GPU,15555460,7.3.6-1-cachyos,,powersave\n"
)
FRAME_HEADER = (
    "fps,frametime,cpu_load,cpu_power,gpu_load,cpu_temp,gpu_temp,gpu_core_clock,"
    "gpu_mem_clock,gpu_vram_used,gpu_power,ram_used,swap_used,process_rss,"
    "cpu_mhz,elapsed\n"
)


def frame_row(frame_time: float, elapsed_ns: int) -> str:
    fps = 1000 / frame_time
    return (
        f"{fps:.3f},{frame_time},15.7,0,13,82,71,800,2120,0.34,16,12.1,7.1,0,0,"
        f"{elapsed_ns}\n"
    )


def mangohud_log(frame_times: list[float], *, versioned: bool = False) -> str:
    """A log in MangoHud 0.8.4's format, as written on the test host."""
    lines = []
    if versioned:
        lines += ["v1\n", "0.8.4-1+\n", "-" * 21 + "SYSTEM INFO" + "-" * 21 + "\n"]
    lines += [SYSTEM_HEADER, SYSTEM_VALUES]
    if versioned:
        lines.append("-" * 20 + "FRAME METRICS" + "-" * 20 + "\n")
    lines.append(FRAME_HEADER)
    elapsed = 0.0
    for frame_time in frame_times:
        elapsed += frame_time * 1e6
        lines.append(frame_row(frame_time, int(elapsed)))
    return "".join(lines)


class LogParsingTests(unittest.TestCase):
    def test_parses_mangohud_084_log(self):
        log = parse_mangohud_log(mangohud_log([7.14204, 7.08922, 7.05457]))
        self.assertEqual(log.frame_times, [7.14204, 7.08922, 7.05457])
        self.assertEqual(log.cpu, "AMD Ryzen 9 7940HS w/ Radeon 780M Graphics")
        self.assertEqual(log.gpu, "NVIDIA GeForce RTX 4070 Laptop GPU")
        self.assertAlmostEqual(log.elapsed[-1], (7.14204 + 7.08922 + 7.05457) / 1e3)

    def test_parses_log_versioning_header(self):
        log = parse_mangohud_log(mangohud_log([10.0, 12.0], versioned=True))
        self.assertEqual(log.frame_times, [10.0, 12.0])
        self.assertEqual(log.gpu, "NVIDIA GeForce RTX 4070 Laptop GPU")

    def test_mangoapp_log_without_gpu_name(self):
        text = mangohud_log([16.6]).replace("NVIDIA GeForce RTX 4070 Laptop GPU", "", 1)
        log = parse_mangohud_log(text)
        self.assertEqual(log.gpu, "")
        self.assertEqual(log.frame_times, [16.6])

    def test_older_log_without_frametime_column_uses_fps(self):
        text = (
            "os,cpu,gpu,ram,kernel,driver\r\n"
            "Arch,Ryzen,Radeon,16,6.1,Mesa\r\n"
            "fps,cpu_load,gpu_load,elapsed\r\n"
            "50,10,20,20000000\r\n"
            "100,10,20,30000000\r\n"
        )
        log = parse_mangohud_log(text)
        self.assertEqual(log.frame_times, [20.0, 10.0])
        self.assertEqual(log.cpu, "Ryzen")
        self.assertEqual(log.elapsed, [0.02, 0.03])

    def test_truncated_final_line_is_dropped(self):
        complete = mangohud_log([10.0, 11.0])
        # A cut inside the last column would still parse as a number.
        truncated = complete + frame_row(30.0, 51_000_000)[:-4]
        self.assertEqual(parse_mangohud_log(truncated).frame_times, [10.0, 11.0])
        # A cut that leaves too few columns.
        truncated = complete + "99.1,10.09,15"
        self.assertEqual(parse_mangohud_log(truncated).frame_times, [10.0, 11.0])

    def test_malformed_rows_are_skipped(self):
        text = mangohud_log([10.0]) + "garbage,row\n" + "x,nan" + ",0" * 14 + "\n"
        text += frame_row(-1.0, 5) + frame_row(12.0, 22_000_000)
        log = parse_mangohud_log(text)
        self.assertEqual(log.frame_times, [10.0, 12.0])
        self.assertEqual(len(log.elapsed), 2)

    def test_header_only_and_empty_logs(self):
        self.assertEqual(parse_mangohud_log(mangohud_log([])).frame_times, [])
        self.assertEqual(parse_mangohud_log("").frame_times, [])
        self.assertEqual(summarize_frames(FrameLog()).frames, 0)


class StatisticsTests(unittest.TestCase):
    def test_percentile_uses_nearest_rank(self):
        values = [float(number) for number in range(1, 101)]
        self.assertEqual(percentile(values, 99), 99.0)
        self.assertEqual(percentile(values, 50), 50.0)
        self.assertEqual(percentile(values, 100), 100.0)
        self.assertEqual(percentile(values, 0), 1.0)
        thousand = [float(number) for number in range(1, 1001)]
        self.assertEqual(percentile(thousand, 99.9), 999.0)
        self.assertEqual(percentile([5.0], 99.9), 5.0)
        with self.assertRaises(ValueError):
            percentile([], 50)

    def test_summary_lows_spikes_and_average(self):
        times = [10.0] * 990 + [20.0] * 9 + [50.0]
        summary = summarize_frames(FrameLog(frame_times=times))
        self.assertEqual(summary.frames, 1000)
        self.assertAlmostEqual(summary.avg_fps, 1000 * 1000 / 10130)
        # 990th slowest-to-fastest frame time is 10 ms.
        self.assertAlmostEqual(summary.low_1_fps, 100.0)
        # 999th is 20 ms.
        self.assertAlmostEqual(summary.low_01_fps, 50.0)
        self.assertEqual(summary.max_frame_time, 50.0)
        self.assertEqual(summary.median_frame_time, 10.0)
        # 20 ms is exactly twice the median, which is not a spike.
        self.assertEqual(summary.spikes, 1)
        self.assertAlmostEqual(summary.duration, 10.13)

    def test_small_sample_lows_use_slowest_frames(self):
        summary = summarize_frames(FrameLog(frame_times=[10.0, 10.0, 12.0, 40.0]))
        self.assertAlmostEqual(summary.low_01_fps, 25.0)
        self.assertAlmostEqual(summary.low_1_fps, 25.0)
        self.assertEqual(summary.median_frame_time, 11.0)
        self.assertEqual(summary.spikes, 1)

    def test_duration_prefers_elapsed_column(self):
        log = FrameLog(frame_times=[10.0, 10.0, 10.0], elapsed=[0.01, 0.5, 1.0])
        self.assertAlmostEqual(summarize_frames(log).duration, 1.0)

    def test_chart_points_keep_spikes(self):
        times = [10.0] * 1000
        times[537] = 80.0
        points = chart_points(FrameLog(frame_times=times), max_points=100)
        self.assertLessEqual(len(points), 100)
        self.assertEqual(max(value for _, value in points), 80.0)
        self.assertEqual(points[0], (0.0, 10.0))
        self.assertAlmostEqual(points[1][0], 0.1)


class LargeLogTests(unittest.TestCase):
    """Logs are read as a stream with bounded memory (see EXACT_FRAME_LIMIT)."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "log.csv"

    def tearDown(self):
        self.directory.cleanup()

    def write(self, frame_times: list[float]) -> None:
        self.path.write_text(mangohud_log(frame_times), encoding="utf-8")

    def test_streamed_file_matches_parsed_text(self):
        times = [10.0, 12.5, 9.0, 40.0, 11.0] * 40
        self.write(times)
        streamed = read_mangohud_log(self.path)
        parsed = parse_mangohud_log(mangohud_log(times))
        self.assertEqual(streamed.frame_times, parsed.frame_times)
        self.assertEqual(streamed.elapsed, parsed.elapsed)
        self.assertEqual(summarize_frames(streamed), summarize_frames(parsed))
        self.assertEqual(chart_points(streamed), chart_points(parsed))

    def test_long_log_is_aggregated_in_bounded_memory(self):
        times = [10.0] * 4000 + [20.0] * 40 + [50.0] * 5
        exact = summarize_frames(parse_mangohud_log(mangohud_log(times)))
        self.write(times)
        with patch("proton_launcher.performance.EXACT_FRAME_LIMIT", 500):
            log = read_mangohud_log(self.path)
            summary = summarize_frames(log)
            points = chart_points(log, max_points=100)
        # Individual frames are no longer kept once the limit is passed.
        self.assertLessEqual(len(log.frame_times), 500)
        self.assertLessEqual(len(log.elapsed), 500)
        self.assertEqual(summary.frames, exact.frames)
        self.assertAlmostEqual(summary.avg_fps, exact.avg_fps, places=6)
        self.assertAlmostEqual(summary.duration, exact.duration, places=6)
        self.assertEqual(summary.max_frame_time, 50.0)
        for name in ("low_1_fps", "low_01_fps", "median_frame_time"):
            self.assertAlmostEqual(
                getattr(summary, name), getattr(exact, name), delta=0.01 * 100
            )
        self.assertEqual(summary.spikes, exact.spikes)
        self.assertLessEqual(len(points), 100)
        self.assertGreater(len(points), 25)
        self.assertEqual(max(value for _, value in points), 50.0)
        self.assertEqual(points[0][0], 0.0)
        self.assertAlmostEqual(points[-1][0], exact.duration, delta=2.0)
        xs = [x for x, _ in points]
        self.assertEqual(xs, sorted(xs))

    def test_rows_past_the_limit_are_not_read(self):
        self.write([10.0] * 300)
        with patch("proton_launcher.performance.MAX_LOG_ROWS", 100):
            log = read_mangohud_log(self.path)
        self.assertTrue(log.truncated)
        self.assertEqual(len(log.frame_times), 100)
        self.assertTrue(summarize_frames(log).truncated)
        self.assertFalse(read_mangohud_log(self.path).truncated)

    def test_overlong_line_is_skipped_without_loading_it(self):
        text = mangohud_log([10.0])
        text += "9" * 1_000_000 + "\n" + frame_row(12.0, 22_000_000)
        self.path.write_text(text, encoding="utf-8")
        with patch("proton_launcher.performance.MAX_LINE_LENGTH", 4096):
            log = read_mangohud_log(self.path)
        self.assertEqual(log.frame_times, [10.0, 12.0])


class SampleRangeTests(unittest.TestCase):
    def test_chart_uses_elapsed_column_for_time(self):
        # Three frames, a 60 s pause in logging, then two more frames.
        text = "os,cpu,gpu\nLinux,CPU,GPU\nfps,frametime,elapsed\n"
        text += "62.5,16,16000000\n62.5,16,32000000\n62.5,16,48000000\n"
        text += "62.5,16,60048000000\n62.5,16,60064000000\n"
        points = chart_points(parse_mangohud_log(text))
        self.assertEqual(len(points), 5)
        self.assertAlmostEqual(points[0][0], 0.0)
        self.assertAlmostEqual(points[2][0], 0.032)
        self.assertAlmostEqual(points[3][0], 60.032)
        self.assertAlmostEqual(points[4][0], 60.048)

    def test_chart_falls_back_to_frame_times_without_monotonic_elapsed(self):
        log = FrameLog(frame_times=[10.0, 10.0, 10.0], elapsed=[0.01, 0.005, 0.03])
        self.assertEqual([x for x, _ in chart_points(log)], [0.0, 0.01, 0.02])

    def test_out_of_range_frame_times_are_rejected(self):
        text = mangohud_log([10.0])
        text += frame_row(1e300, 30_000_000) + frame_row(2e6, 40_000_000)
        text += frame_row(12.0, 52_000_000)
        log = parse_mangohud_log(text)
        self.assertEqual(log.frame_times, [10.0, 12.0])
        summary = summarize_frames(log)
        self.assertEqual(summary.frames, 2)
        self.assertEqual(summary.max_frame_time, 12.0)
        self.assertEqual(len(chart_points(log)), 2)
        # Without a frametime column a near-zero FPS gives a huge frame time.
        fps_only = "os,cpu\nLinux,CPU\nfps,elapsed\n1e-7,1000\n50,21000000\n"
        self.assertEqual(parse_mangohud_log(fps_only).frame_times, [20.0])

    def test_negative_elapsed_row_is_rejected(self):
        text = mangohud_log([10.0]) + frame_row(12.0, -5)
        self.assertEqual(parse_mangohud_log(text).frame_times, [10.0])


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(os.environ)
        self.environment.start()
        os.environ.pop("MANGOHUD_CONFIG", None)
        self.proton = self.tmp / "proton"
        self.proton.touch()
        self.executable = self.tmp / "game.exe"
        self.executable.touch()
        steam = self.tmp / "Steam"
        steam.mkdir()
        self.game = GameEntry(GameSource.STEAM, 42, "Game", steam, steam)
        self.logs = self.tmp / "logs" / "abc"

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def profile(self, **values) -> LaunchProfile:
        defaults = {
            "proton_path": str(self.proton),
            "executable": str(self.executable),
            "enable_mangohud": True,
            "record_performance": True,
        }
        defaults.update(values)
        return LaunchProfile("id", "Benchmark", self.game.key, **defaults)

    def test_new_config_keeps_users_config_file(self):
        value = mangohud_logging_config(None, Path("/logs/a b"))
        self.assertEqual(
            value,
            "read_cfg,output_folder=/logs/a b,autostart_log=1,log_duration=0,"
            "log_interval=0",
        )
        self.assertTrue(mangohud_logging_config("  ", Path("/l")).startswith("read_"))

    def test_existing_config_is_extended(self):
        value = mangohud_logging_config("fps_limit=60,no_display,", Path("/l"))
        self.assertTrue(value.startswith("fps_limit=60,no_display,output_folder=/l,"))
        self.assertNotIn("read_cfg", value)
        self.assertTrue(value.endswith("log_duration=0,log_interval=0"))

    def test_folder_with_option_separator_is_rejected(self):
        for folder in ("/a:b", "/a;b", "/a,b"):
            with self.assertRaisesRegex(ValueError, "Record performance"):
                mangohud_logging_config(None, Path(folder))

    def test_apply_updates_environment(self):
        environment = {"MANGOHUD_CONFIG": "gpu_stats=0"}
        apply_performance_logging(environment, Path("/l"))
        self.assertTrue(
            environment["MANGOHUD_CONFIG"].startswith("gpu_stats=0,output_folder=/l")
        )

    def test_records_performance_needs_mangohud_and_direct_launch(self):
        self.assertTrue(records_performance(self.profile()))
        self.assertFalse(records_performance(self.profile(enable_mangohud=False)))
        self.assertFalse(records_performance(self.profile(record_performance=False)))
        self.assertFalse(records_performance(self.profile(launch_through_steam=True)))

    def build(self, profile: LaunchProfile, tools: dict[str, str] | None = None):
        tools = tools or {"mangohud": "/usr/bin/mangohud"}
        with patch("proton_launcher.runner.shutil.which", side_effect=tools.get):
            return build_launch_spec(
                self.game, profile, performance_dir=self.logs, wemod_path=""
            )

    def test_proton_launch_sets_logging(self):
        spec = self.build(self.profile())
        self.assertEqual(spec.program, "/usr/bin/mangohud")
        self.assertEqual(
            spec.environment["MANGOHUD_CONFIG"],
            mangohud_logging_config(None, self.logs),
        )

    def test_profile_environment_config_is_appended(self):
        spec = self.build(self.profile(environment_text="MANGOHUD_CONFIG=fps_only"))
        self.assertEqual(
            spec.environment["MANGOHUD_CONFIG"],
            mangohud_logging_config("fps_only", self.logs),
        )

    def test_process_environment_config_is_appended(self):
        os.environ["MANGOHUD_CONFIG"] = "read_cfg,position=top-right"
        spec = self.build(self.profile())
        self.assertTrue(
            spec.environment["MANGOHUD_CONFIG"].startswith(
                f"read_cfg,position=top-right,output_folder={self.logs},"
            )
        )

    def test_no_logging_without_option_or_mangohud(self):
        for profile in (
            self.profile(record_performance=False),
            self.profile(enable_mangohud=False),
        ):
            spec = self.build(profile)
            self.assertNotIn("MANGOHUD_CONFIG", spec.environment)

    def test_gamescope_passes_logging_to_mangoapp(self):
        tools = {"gamescope": "/usr/bin/gamescope", "mangoapp": "/usr/bin/mangoapp"}
        spec = self.build(self.profile(enable_gamescope=True), tools)
        self.assertEqual(spec.program, "/usr/bin/gamescope")
        self.assertIn("--mangoapp", spec.arguments)
        self.assertNotIn("/usr/bin/mangohud", spec.arguments)
        self.assertIn(f"output_folder={self.logs}", spec.environment["MANGOHUD_CONFIG"])

    def test_native_launch_sets_logging(self):
        executable = self.tmp / "game.sh"
        executable.touch(mode=0o755)
        profile = self.profile(
            use_native_runtime=True, proton_path="", executable=str(executable)
        )
        spec = self.build(profile)
        self.assertEqual(spec.program, "/usr/bin/mangohud")
        self.assertIn(f"output_folder={self.logs}", spec.environment["MANGOHUD_CONFIG"])

    def test_wemod_keeps_logging_for_the_game_only(self):
        wemod = self.tmp / "wemod-launcher" / "wemod"
        wemod.parent.mkdir()
        wemod.touch()
        binary = wemod.parent / "wemod_data" / "wemod_bin" / "WeMod.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        tools = {"mangohud": "/usr/bin/mangohud"}
        with patch("proton_launcher.runner.shutil.which", side_effect=tools.get):
            spec = build_launch_spec(
                self.game,
                self.profile(launch_wemod=True),
                wemod_path=str(wemod),
                performance_dir=self.logs,
            )
        self.assertIn("MANGOHUD_CONFIG", spec.environment)
        self.assertIn(
            "MANGOHUD_CONFIG",
            json.loads(spec.environment[WEMOD_GAME_ENVIRONMENT_VARIABLE]),
        )


def entry(session_id: str, started_at: float, **values) -> dict:
    summary = PerformanceSummary(
        frames=values.pop("frames", 600),
        duration=60.0,
        avg_fps=100.0,
        low_1_fps=80.0,
        low_01_fps=60.0,
        max_frame_time=25.0,
        spikes=3,
        cpu="CPU",
        gpu="GPU",
    )
    return history_entry(
        summary,
        session_id=session_id,
        profile=values.pop("profile", "Default"),
        started_at=started_at,
        log=values.pop("log", ""),
    )


class HistoryTests(unittest.TestCase):
    def test_retention_keeps_newest_entries(self):
        game: dict = {}
        for number in range(HISTORY_LIMIT + 5):
            add_history_entry(game, entry(f"s{number}", 1000.0 + number))
        stored = game["performance_sessions"]
        self.assertEqual(len(stored), HISTORY_LIMIT)
        self.assertEqual(stored[0]["session_id"], "s5")
        self.assertEqual(performance_history(game)[0]["session_id"], "s24")
        self.assertTrue(valid_history(stored))

    def test_same_session_is_replaced(self):
        game: dict = {}
        add_history_entry(game, entry("a", 1.0))
        add_history_entry(game, entry("a", 1.0, profile="Other"))
        self.assertEqual(len(game["performance_sessions"]), 1)
        self.assertEqual(game["performance_sessions"][0]["profile"], "Other")

    def test_validator_rules(self):
        good = entry("a", 1.0, log="abc/game.csv")
        self.assertTrue(valid_history([good]))
        self.assertFalse(valid_history({}))
        self.assertFalse(valid_history([good] * (HISTORY_LIMIT + 1)))
        for change in (
            {"avg_fps": -1},
            {"avg_fps": float("nan")},
            {"frames": 1.5},
            {"spikes": True},
            {"session_id": ""},
            {"cpu": None},
            {"log": "../escape.csv"},
            {"log": "/abs/path.csv"},
        ):
            self.assertFalse(valid_history([{**good, **change}]), change)

    def test_config_validator_resets_invalid_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            game = store.game_data("steam:/s:1")
            add_history_entry(game, entry("a", 1.0))
            store.save()
            reloaded = ConfigStore(Path(directory) / "config.json")
            self.assertEqual(
                len(performance_history(reloaded.game_data("steam:/s:1"))), 1
            )
            game["performance_sessions"] = [{"session_id": 3}]
            report = ConfigValidator.validate(store.data)
            self.assertFalse(report.errors)
            self.assertEqual(
                report.repaired["games"]["steam:/s:1"]["performance_sessions"], []
            )

    def test_record_performance_profile_field_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            store.ensure_game("steam:/s:1")
            profile = store.data["games"]["steam:/s:1"]["profiles"]["default"]
            self.assertIs(profile["record_performance"], False)
            profile["record_performance"] = "yes"
            report = ConfigValidator.validate(store.data)
            self.assertTrue(
                any("record_performance" in issue.path for issue in report.errors)
            )

    def test_last_session_text(self):
        self.assertEqual(
            format_last_session(entry("a", 1.0)),
            "Last session: 100 FPS average · 1% low 80 · 0.1% low 60 · 3 spikes "
            "· 1 min 0 s",
        )
        self.assertIn("no frame-time log", format_last_session(entry("b", 1, frames=0)))
        self.assertEqual(last_session_markup({}), "")
        markup = last_session_markup({"performance_sessions": [entry("a", 1.0)]})
        self.assertIn('<a href="history">', markup)


class SessionFolderTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name) / "performance"

    def tearDown(self):
        self.directory.cleanup()

    def session(self, session_id: str, *, summarized: bool = False) -> Path:
        directory = create_session_directory(self.root)
        write_session_metadata(
            directory,
            session_id=session_id,
            game_key="game",
            profile_name="Default",
            started_at=1000.0,
        )
        if summarized:
            data = json.loads((directory / "session.json").read_text())
            data["summarized"] = True
            (directory / "session.json").write_text(json.dumps(data))
        return directory

    def test_summarizes_largest_log_and_ignores_mangohud_summary(self):
        directory = self.session("abc")
        (directory / "Launcher_2026.csv").write_text(mangohud_log([16.0] * 5))
        (directory / "Game_2026.csv").write_text(mangohud_log([10.0] * 50))
        (directory / "Game_2026_summary.csv").write_text("x" * 100_000)
        self.assertEqual(main_session_log(directory).name, "Game_2026.csv")

        result = summarize_session("abc", self.root)
        self.assertEqual(result["frames"], 50)
        self.assertEqual(result["profile"], "Default")
        self.assertEqual(result["started_at"], 1000.0)
        self.assertEqual(result["log"], f"{directory.name}/Game_2026.csv")
        self.assertEqual(resolve_log(result, self.root), directory / "Game_2026.csv")
        self.assertTrue(
            json.loads((directory / "session.json").read_text())["summarized"]
        )

    def test_session_without_log_and_unknown_session(self):
        self.session("nolog")
        result = summarize_session("nolog", self.root)
        self.assertEqual(result["frames"], 0)
        self.assertEqual(result["log"], "")
        self.assertIsNone(summarize_session("unknown", self.root))
        self.assertIsNone(summarize_session("x", self.root / "missing"))

    def test_cleanup_by_age_orphans_and_size(self):
        now = time.time()
        old = self.session("old", summarized=True)
        os.utime(old, (now - 20 * 86400, now - 20 * 86400))
        orphan = create_session_directory(self.root)
        os.utime(orphan, (now - 2 * 86400, now - 2 * 86400))
        fresh_orphan = create_session_directory(self.root)
        running = self.session("running")
        (running / "big.csv").write_bytes(b"x" * 6000)
        older = self.session("older", summarized=True)
        (older / "a.csv").write_bytes(b"x" * 3000)
        os.utime(older, (now - 3600, now - 3600))
        newer = self.session("newer", summarized=True)
        (newer / "a.csv").write_bytes(b"x" * 3000)

        removed = cleanup_raw_logs(self.root, now=now, max_bytes=10_000)

        self.assertEqual(set(removed), {old, orphan, older})
        for kept in (fresh_orphan, running, newer):
            self.assertTrue(kept.is_dir())

    def test_resolve_log_rejects_escaping_paths(self):
        self.assertIsNone(resolve_log({"log": "../x.csv"}, self.root))
        self.assertIsNone(resolve_log({"log": "gone/x.csv"}, self.root))


class PerformanceUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.root = self.tmp / "performance"

    def tearDown(self):
        self.directory.cleanup()

    def wait(self, pool) -> None:
        pool.waitForDone(5000)
        self.app.processEvents()

    def test_checkbox_requires_mangohud(self):
        profile = LaunchProfile("id", "P", "game")
        self.assertFalse(record_performance_checkbox(profile).isEnabled())
        profile.record_performance = True
        # A ticked box stays usable so it can be turned off.
        self.assertTrue(record_performance_checkbox(profile).isEnabled())
        profile.enable_mangohud = True
        profile.enable_gamescope = True
        checkbox = record_performance_checkbox(profile)
        self.assertTrue(checkbox.isEnabled() and checkbox.isChecked())
        self.assertIn("mangoapp", checkbox.toolTip())

    def test_runtime_options_dialog_round_trips_option(self):
        profile = LaunchProfile(
            "id", "P", "game", enable_mangohud=True, record_performance=True
        )
        dialog = RuntimeOptionsDialog(profile, gpus=[])
        self.assertTrue(dialog.values()["record_performance"])
        dialog.record_performance.setChecked(False)
        self.assertFalse(dialog.values()["record_performance"])

    def test_history_dialog_lists_sessions_and_draws_chart(self):
        directory = self.root / "abc"
        directory.mkdir(parents=True)
        (directory / "Game.csv").write_text(mangohud_log([10.0] * 200 + [45.0]))
        entries = [
            entry("new", 2000.0, log="abc/Game.csv", profile="Fast"),
            entry("old", 1000.0, log="gone/Game.csv"),
            entry("empty", 500.0, frames=0),
        ]
        dialog = PerformanceHistoryDialog("Example", entries, root=self.root)
        self.assertEqual(dialog.table.rowCount(), 3)
        self.assertEqual(dialog.table.item(0, 1).text(), "Fast")
        self.assertEqual(dialog.table.item(0, 3).text(), "100")
        self.assertEqual(dialog.table.item(0, 7).text(), "3")
        self.assertEqual(dialog.table.item(2, 2).text(), "No log")
        self.wait(dialog.pool)
        self.assertEqual(max(value for _, value in dialog.chart.points), 45.0)
        self.assertIn("CPU · GPU", dialog.details.text())
        dialog.resize(800, 600)
        self.assertFalse(dialog.grab().isNull())

        dialog.table.selectRow(1)
        self.wait(dialog.pool)
        self.assertEqual(dialog.chart.points, [])
        self.assertIn("deleted", dialog.chart.placeholder)
        dialog.table.selectRow(2)
        self.assertIn("no log", dialog.chart.placeholder.casefold())
        self.assertFalse(dialog.chart.grab().isNull())
        dialog.close()

    def test_empty_history_dialog(self):
        dialog = PerformanceHistoryDialog("Example", [], root=self.root)
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertFalse(dialog.grab().isNull())

    def test_tracker_records_summary_after_session(self):
        store = ConfigStore(self.tmp / "config.json")
        tracker = PerformanceTracker(store, root=self.root)
        self.assertIsNone(tracker.prepare(LaunchProfile("id", "P", "game")))
        profile = LaunchProfile(
            "id", "P", "game", enable_mangohud=True, record_performance=True
        )
        directory = tracker.prepare(profile)
        self.assertTrue(directory.is_dir())
        self.assertEqual(directory.parent, self.root)
        tracker.started(directory, "session", "game", "P", 1234.0)
        (directory / "Game.csv").write_text(mangohud_log([10.0] * 30))
        changed: list[str] = []
        messages: list[str] = []
        tracker.history_changed.connect(changed.append)
        tracker.message.connect(lambda text, _key: messages.append(text))

        tracker.session_finished("session", "game")
        tracker.session_finished("other-session", "game")
        self.wait(tracker.pool)

        self.assertEqual(changed, ["game"])
        history = performance_history(
            ConfigStore(self.tmp / "config.json").game_data("game")
        )
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["frames"], 30)
        self.assertEqual(history[0]["started_at"], 1234.0)
        self.assertTrue(any("FPS average" in text for text in messages))


class MainWindowPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        os.environ.pop("MANGOHUD_CONFIG", None)
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        library = self.tmp / "Library"
        executable = library / "Game" / "Game.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        self.game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            library,
            shortcut_exe=str(executable),
        )
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        self.window.games = [self.game]
        self.window.protons = [installation]
        self.window.default_proton = installation
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(self.game.label, self.game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()

    def tearDown(self):
        self.window.performance.pool.waitForDone(5000)
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def test_last_session_line_follows_history(self):
        self.assertFalse(self.window.performance_label.isVisibleTo(self.window))
        add_history_entry(
            self.window.store.game_data(self.game.key), entry("a", time.time())
        )
        self.window._performance_history_changed(self.game.key)
        self.assertTrue(self.window.performance_label.isVisibleTo(self.window))
        self.assertIn("100 FPS average", self.window.performance_label.text())

    def test_finished_session_is_summarized(self):
        record = SessionRecord(
            "r1", "primary", self.game.key, self.game.name, "/tmp", "process-group"
        )
        with (
            patch.object(self.window.sessions, "take_finished", return_value=[record]),
            patch.object(self.window.performance, "session_finished") as finished,
        ):
            self.window._record_finished_sessions()
        finished.assert_called_once_with("r1", self.game.key)

    def test_launch_records_performance_into_session_folder(self):
        self.window.mangohud_checkbox.setEnabled(True)
        self.window.mangohud_checkbox.setChecked(True)
        self.window.runtime_option_values["record_performance"] = True
        record = SessionRecord(
            "r1",
            "primary",
            self.game.key,
            self.game.name,
            "/tmp",
            "process-group",
            started_at=55.0,
        )
        with (
            patch(
                "proton_launcher.runner.shutil.which", return_value="/usr/bin/mangohud"
            ),
            patch.object(self.window.sessions, "start", return_value=record) as start,
            patch.object(self.window, "_refresh_sessions"),
        ):
            self.assertTrue(self.window.launch(interactive=False))
        spec = start.call_args.args[1]
        folder = self.window.performance.root
        self.assertEqual(folder, self.tmp / "state" / "proton-launcher" / "performance")
        directory = next(folder.iterdir())
        self.assertIn(
            f"read_cfg,output_folder={directory},", spec.environment["MANGOHUD_CONFIG"]
        )
        metadata = json.loads((directory / "session.json").read_text())
        self.assertEqual(metadata["session_id"], "r1")
        self.assertEqual(metadata["started_at"], 55.0)


if __name__ == "__main__":
    unittest.main()
