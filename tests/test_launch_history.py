# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from proton_launcher.gpus import GpuDevice
from proton_launcher.launch_history import (
    GROUP_ENVIRONMENT,
    GROUP_ORDER,
    GROUP_PREFIX,
    GROUP_PROTON,
    GROUP_RUNTIME,
    HISTORY_LIMIT,
    METHOD_NATIVE,
    METHOD_STEAM,
    REDACTED,
    RESULT_FAILED,
    RESULT_WORKED,
    LaunchHistory,
    LaunchRecord,
    build_launch_record,
    complete_launch_record,
    diff_records,
    format_delta,
    last_working_run,
    launcher_environment,
    performance_deltas,
    performance_entry,
    profile_from_record,
    redact_environment_text,
    result_question,
    should_ask_result,
    spikes_per_minute,
)
from proton_launcher.models import LaunchProfile, LaunchSpec, ProtonInstallation
from proton_launcher.profiles import ConfigStore

GAME_KEY = "shortcut:/steam:42"
BASE_ENVIRONMENT = {"HOME": "/home/player", "PATH": "/usr/bin", "API_TOKEN": "old"}
GPU = GpuDevice("0000:01:00.0", "10de", "2860", "nvidia", "GeForce RTX 4070")


def make_proton(root: Path, name: str, version: str = "") -> ProtonInstallation:
    root.mkdir(parents=True, exist_ok=True)
    (root / "proton").touch()
    if version:
        (root / "version").write_text(f"1700000000 {version}\n")
    return ProtonInstallation(name, root / "proton", root, "test", name)


def make_record(
    session_id: str = "s1",
    started_at: float = 1_000.0,
    *,
    profile: LaunchProfile | None = None,
    **changes,
) -> LaunchRecord:
    profile = profile or LaunchProfile("p1", "Fast", GAME_KEY, proton_path="/p/proton")
    record = LaunchRecord(
        session_id,
        GAME_KEY,
        "Example",
        started_at=started_at,
        profile_id=profile.id,
        profile_name=profile.name,
        profile=profile.to_dict(),
        proton_name="GE-Proton9-20",
        proton_path="/p/proton",
        proton_version="GE-Proton9-20",
        prefix="/prefixes/42",
        gpu_name="System default",
    )
    return replace(record, **changes)


class BuildRecordTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.proton = make_proton(self.tmp / "GE", "GE-Proton9-20 (Steam)", "GE-9-20")

    def tearDown(self):
        self.directory.cleanup()

    def build(self, profile: LaunchProfile, spec: LaunchSpec, **values):
        return build_launch_record(
            game_key=GAME_KEY,
            game_name="Example",
            profile=profile,
            spec=spec,
            session_id="s1",
            started_at=500.0,
            log_path="/state/logs/s1.log",
            session_prefix=values.pop("session_prefix", "/compat/42"),
            protons=[self.proton],
            base_environment=BASE_ENVIRONMENT,
            **values,
        )

    def test_proton_launch_records_resolved_build_prefix_gpu_and_environment(self):
        profile = LaunchProfile(
            "p1",
            "Fast",
            GAME_KEY,
            proton_path=str(self.proton.launcher),
            use_default_proton=True,
            gpu_device=GPU.slot,
            environment_text="DXVK_ASYNC=1\nSTEAM_AUTH_KEY=hunter2",
        )
        spec = LaunchSpec(
            str(self.proton.launcher),
            ["run", "/games/Game.exe"],
            {
                **BASE_ENVIRONMENT,
                # A profile's own prefix comes from the spec, not the game.
                "STEAM_COMPAT_DATA_PATH": "/profiles/p1/compat",
                "DXVK_ASYNC": "1",
                "STEAM_AUTH_KEY": "hunter2",
                "API_TOKEN": "new-secret",
            },
            "/games",
        )
        record = self.build(profile, spec, performance_session_id="s1")
        complete_launch_record(record, gpus=[GPU])

        self.assertEqual(record.method, "proton")
        self.assertEqual(record.proton_name, "GE-Proton9-20 (Steam)")
        self.assertEqual(record.proton_path, str(self.proton.launcher))
        self.assertEqual(record.proton_version, "GE-9-20")
        self.assertEqual(record.prefix, "/profiles/p1/compat")
        self.assertEqual(record.gpu_device, GPU.slot)
        self.assertEqual(record.gpu_name, "GeForce RTX 4070")
        self.assertEqual(record.performance_session_id, "s1")
        self.assertEqual(record.program, str(self.proton.launcher))
        self.assertEqual(record.arguments, ["run", "/games/Game.exe"])
        # Inherited, unchanged variables are not stored.
        self.assertNotIn("HOME", record.environment)
        self.assertNotIn("PATH", record.environment)
        self.assertEqual(record.environment["DXVK_ASYNC"], "1")
        self.assertEqual(record.environment["STEAM_AUTH_KEY"], REDACTED)
        self.assertEqual(record.environment["API_TOKEN"], REDACTED)
        self.assertNotIn("hunter2", json.dumps(record.to_dict()))
        self.assertNotIn("new-secret", json.dumps(record.to_dict()))
        self.assertEqual(record.profile["gpu_device"], GPU.slot)
        self.assertEqual(record.profile["proton_path"], str(self.proton.launcher))

    def test_launcher_environment_keeps_added_and_changed_variables(self):
        self.assertEqual(
            launcher_environment(
                {"A": "1", "B": "changed", "C": "same"}, {"B": "old", "C": "same"}
            ),
            {"A": "1", "B": "changed"},
        )

    def test_redacts_secret_lines_in_profile_environment_text(self):
        text, names = redact_environment_text(
            "export GITHUB_TOKEN=abc\nDXVK_HUD=fps\nmy_password='x y'"
        )
        self.assertEqual(
            text,
            f"export GITHUB_TOKEN={REDACTED}\nDXVK_HUD=fps\nmy_password={REDACTED}",
        )
        self.assertEqual(names, ["GITHUB_TOKEN", "my_password"])

    def test_steam_launch_is_marked_and_uses_steam_prefix(self):
        profile = LaunchProfile(
            "p1", "Steam", GAME_KEY, launch_through_steam=True, gpu_device=GPU.slot
        )
        spec = LaunchSpec("steam", ["steam://rungameid/1"], BASE_ENVIRONMENT, "/")
        record = complete_launch_record(self.build(profile, spec), gpus=[GPU])
        self.assertEqual(record.method, METHOD_STEAM)
        self.assertEqual(record.method_label, "Launch through Steam")
        self.assertEqual(record.prefix, "/compat/42")
        self.assertEqual(record.proton_name, "Chosen by Steam")
        self.assertEqual(record.proton_path, "")
        self.assertIn("Not applied", record.gpu_name)
        self.assertEqual(record.environment, {})

    def test_native_launch_has_no_prefix_and_names_switcheroo(self):
        profile = LaunchProfile(
            "p1", "Native", GAME_KEY, use_native_runtime=True, prefer_discrete_gpu=True
        )
        spec = LaunchSpec(
            "/games/game.sh",
            [],
            {**BASE_ENVIRONMENT, "PROTON_LAUNCHER_SESSION_ID": "x"},
            "/games",
        )
        record = complete_launch_record(self.build(profile, spec), gpus=[])
        self.assertEqual(record.method, METHOD_NATIVE)
        self.assertEqual(record.prefix, "")
        self.assertEqual(record.proton_name, "")
        self.assertEqual(record.gpu_name, "Discrete GPU (switcheroo-control)")

    def test_missing_gpu_and_default_gpu_names(self):
        profile = LaunchProfile("p1", "A", GAME_KEY, gpu_device="0000:09:00.0")
        spec = LaunchSpec("/p/proton", [], {}, "/")
        record = complete_launch_record(self.build(profile, spec), gpus=[GPU])
        self.assertEqual(record.gpu_name, "0000:09:00.0 (not found)")
        default = complete_launch_record(
            self.build(LaunchProfile("p1", "A", GAME_KEY), spec), gpus=[]
        )
        self.assertEqual(default.gpu_name, "System default")


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.history = LaunchHistory(self.tmp / "history")

    def tearDown(self):
        self.directory.cleanup()

    def test_keeps_the_newest_fifty_records_per_game(self):
        for number in range(HISTORY_LIMIT + 5):
            self.history.add(make_record(f"s{number}", 1000.0 + number))
        self.history.add(replace(make_record("other"), game_key="steam:/steam:7"))
        records = self.history.load(GAME_KEY)
        self.assertEqual(len(records), HISTORY_LIMIT)
        self.assertEqual(records[0].session_id, f"s{HISTORY_LIMIT + 4}")
        self.assertEqual(records[-1].session_id, "s5")
        self.assertEqual(len(self.history.load("steam:/steam:7")), 1)

    def test_records_survive_profile_edit_and_deletion(self):
        store = ConfigStore(self.tmp / "config.json")
        profile = LaunchProfile(
            "p1", "Tweaked", GAME_KEY, proton_path="/p/proton", enable_hdr=True
        )
        store.put_profile(profile)
        self.history.add(make_record(profile=profile))
        store.put_profile(replace(profile, name="Renamed", enable_hdr=False))
        store.delete_profile(LaunchProfile.from_dict(profile.to_dict()))
        self.assertNotIn("p1", store.game_data(GAME_KEY)["profiles"])

        (record,) = LaunchHistory(self.tmp / "history").load(GAME_KEY)
        self.assertEqual(record.profile_name, "Tweaked")
        self.assertTrue(record.profile["enable_hdr"])
        rebuilt, _notes = profile_from_record(record, GAME_KEY, ["Default"], [])
        self.assertTrue(rebuilt.enable_hdr)
        self.assertNotEqual(rebuilt.id, "p1")

    def test_finish_fills_end_time_duration_and_exit_code_once(self):
        self.history.add(make_record("s1", 1000.0))
        record = self.history.finish(GAME_KEY, "s1", 1000.0, 1012.5, exit_code=1)
        self.assertEqual(record.ended_at, 1012.5)
        self.assertEqual(record.duration, 12.5)
        self.assertEqual(record.exit_code, 1)
        again = self.history.finish(GAME_KEY, "s1", 1000.0, 2000.0, exit_code=0)
        self.assertEqual(again.ended_at, 1012.5)
        (stored,) = self.history.load(GAME_KEY)
        self.assertEqual((stored.duration, stored.exit_code), (12.5, 1))
        self.assertIsNone(self.history.finish(GAME_KEY, "missing", 0, 1))

    def test_results_can_be_set_and_cleared(self):
        self.history.add(make_record("s1"))
        self.history.set_result(GAME_KEY, "s1", RESULT_WORKED, now=50.0)
        (record,) = self.history.load(GAME_KEY)
        self.assertEqual((record.result, record.result_marked_at), ("worked", 50.0))
        self.assertEqual(record.result_label, "Worked")
        self.history.set_result(GAME_KEY, "s1", "")
        self.assertEqual(self.history.load(GAME_KEY)[0].result, "")
        with self.assertRaises(ValueError):
            self.history.set_result(GAME_KEY, "s1", "maybe")

    def test_attach_performance_copies_matching_summaries(self):
        self.history.add(make_record("s1", performance_session_id="s1"))
        self.history.add(make_record("s2", 2000.0))
        entry = {"session_id": "s1", "frames": 10, "avg_fps": 99.0}
        changed = self.history.attach_performance(GAME_KEY, [entry])
        self.assertEqual([record.session_id for record in changed], ["s1"])
        records = {item.session_id: item for item in self.history.load(GAME_KEY)}
        self.assertEqual(records["s1"].performance, entry)
        self.assertIsNone(records["s2"].performance)
        # The copy stays usable after performance history drops the entry.
        self.assertEqual(performance_entry(records["s1"], []), entry)
        newer = {**entry, "avg_fps": 1.0}
        self.assertEqual(performance_entry(records["s1"], [newer]), newer)

    def test_corrupt_files_and_records_are_ignored(self):
        self.history.root.mkdir(parents=True)
        self.history.path(GAME_KEY).write_text("{not json")
        self.assertEqual(self.history.load(GAME_KEY), [])
        self.history.path(GAME_KEY).write_text(
            json.dumps(
                {
                    "game_key": GAME_KEY,
                    "records": [
                        "junk",
                        {"session_id": ""},
                        {
                            "session_id": "ok",
                            "game_key": GAME_KEY,
                            "duration": "long",
                            "exit_code": True,
                            "result": "maybe",
                        },
                    ],
                }
            )
        )
        (record,) = self.history.load(GAME_KEY)
        self.assertEqual(record.session_id, "ok")
        self.assertEqual(record.duration, 0.0)
        self.assertIsNone(record.exit_code)
        self.assertEqual(record.result, "")


class PromptTests(unittest.TestCase):
    def test_short_recent_unmarked_sessions_are_asked_about(self):
        record = make_record(ended_at=1012.0, duration=12.0)
        self.assertTrue(should_ask_result(record, now=1020.0))
        self.assertEqual(
            result_question(record), "Example exited after 12 s. Did it work?"
        )

    def test_long_old_marked_or_running_sessions_are_not(self):
        self.assertFalse(
            should_ask_result(make_record(ended_at=1100, duration=95), now=1101)
        )
        self.assertFalse(
            should_ask_result(make_record(ended_at=1012, duration=12), now=5000)
        )
        self.assertFalse(
            should_ask_result(
                make_record(ended_at=1012, duration=12, result=RESULT_FAILED),
                now=1013,
            )
        )
        self.assertFalse(should_ask_result(make_record(), now=1001))

    def test_last_working_run_prefers_runs_before_the_reference(self):
        old = make_record("a", 100.0, result=RESULT_WORKED)
        middle = make_record("b", 200.0, result=RESULT_WORKED)
        current = make_record("c", 300.0)
        later = make_record("d", 400.0, result=RESULT_WORKED)
        records = [later, current, middle, old]
        self.assertIs(last_working_run(records, current), middle)
        self.assertIs(last_working_run(records, old), later)
        self.assertIsNone(last_working_run([current], current))


class DiffTests(unittest.TestCase):
    def test_only_changed_rows_grouped_with_human_labels(self):
        base = LaunchProfile("p1", "Fast", GAME_KEY, proton_path="/p/proton")
        left = make_record(
            "a",
            profile=base,
            environment={
                "DXVK_ASYNC": "1",
                "MANGOHUD_CONFIG": "read_cfg,output_folder=/perf/aaa,log_duration=0",
                "PROTON_LAUNCHER_SESSION_ID": "aaa",
            },
        )
        right = make_record(
            "b",
            profile=replace(base, enable_hdr=True, dlss_upgrade=True, mode="command"),
            proton_name="GE-Proton10-1",
            proton_version="GE-Proton10-1",
            environment={
                "MANGOHUD_CONFIG": "read_cfg,output_folder=/perf/bbb,log_duration=0",
                "PROTON_LAUNCHER_SESSION_ID": "bbb",
                "PROTON_LOG": "1",
            },
        )
        rows = diff_records(left, right)
        labelled = {(row.group, row.label): (row.left, row.right) for row in rows}
        self.assertEqual(
            labelled[(GROUP_PROTON, "Proton build")],
            ("GE-Proton9-20", "GE-Proton10-1"),
        )
        self.assertEqual(labelled[(GROUP_RUNTIME, "Enable HDR")], ("Off", "On"))
        self.assertEqual(
            labelled[(GROUP_RUNTIME, "Upgrade DLSS to the latest version")],
            ("Off", "On"),
        )
        self.assertEqual(labelled[("Launch options", "Run")], ("Executable", "Command"))
        # Removed and added variables show "—" on the side without them.
        self.assertEqual(labelled[(GROUP_ENVIRONMENT, "DXVK_ASYNC")], ("1", "—"))
        self.assertEqual(labelled[(GROUP_ENVIRONMENT, "PROTON_LOG")], ("—", "1"))
        # Per-session values are not differences.
        self.assertNotIn((GROUP_ENVIRONMENT, "MANGOHUD_CONFIG"), labelled)
        self.assertNotIn((GROUP_ENVIRONMENT, "PROTON_LAUNCHER_SESSION_ID"), labelled)
        self.assertTrue(all(row.changed for row in rows))
        self.assertNotIn("Prefix", {row.label for row in rows})
        groups = [row.group for row in rows]
        self.assertEqual(groups, sorted(groups, key=GROUP_ORDER.index))

    def test_show_all_includes_unchanged_rows(self):
        left = make_record("a")
        right = make_record("b")
        self.assertEqual(diff_records(left, right), [])
        rows = diff_records(left, right, include_unchanged=True)
        self.assertIn(("Prefix", "/prefixes/42"), [(r.label, r.left) for r in rows])
        self.assertFalse(any(row.changed for row in rows))

    def test_unknown_profile_fields_are_grouped_by_name(self):
        left = make_record("a")
        right = make_record("b")
        right.profile["use_own_prefix"] = True
        (row,) = diff_records(left, right)
        self.assertEqual(
            (row.group, row.label, row.left, row.right),
            (GROUP_PREFIX, "Use own prefix", "—", "On"),
        )


class ProfileFromRecordTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.started = time.mktime((2026, 11, 25, 14, 2, 0, 0, 0, -1))

    def tearDown(self):
        self.directory.cleanup()

    def record(self, proton: ProtonInstallation | None = None, **changes):
        profile = LaunchProfile(
            "p1",
            "Fast",
            GAME_KEY,
            proton_path=str(proton.launcher) if proton else "/gone/proton",
            use_default_proton=True,
            enable_gamemode=True,
            environment_text=f"DXVK_ASYNC=1\nAPI_KEY={REDACTED}",
        )
        return make_record(
            "s1",
            self.started,
            profile=profile,
            proton_name=proton.display_name if proton else "GE-Proton9-20",
            proton_path=str(proton.launcher) if proton else "/gone/proton",
            **changes,
        )

    def test_exact_path_is_kept_and_name_is_new(self):
        proton = make_proton(self.tmp / "GE", "GE-Proton9-20", "GE-Proton9-20")
        profile, notes = profile_from_record(
            self.record(proton), GAME_KEY, ["Default", "Fast"], [proton]
        )
        self.assertEqual(profile.name, "Fast (from 25 Nov 14:02)")
        self.assertNotEqual(profile.id, "p1")
        self.assertEqual(profile.game_key, GAME_KEY)
        self.assertEqual(profile.proton_path, str(proton.launcher))
        self.assertFalse(profile.use_default_proton)
        self.assertTrue(profile.enable_gamemode)
        self.assertEqual(len(notes), 1)
        self.assertIn("API_KEY", notes[0])
        taken, _ = profile_from_record(
            self.record(proton),
            GAME_KEY,
            ["Default", "Fast (from 25 Nov 14:02)"],
            [proton],
        )
        self.assertEqual(taken.name, "Fast (from 25 Nov 14:02) (2)")

    def test_moved_build_is_found_by_name_then_version(self):
        by_name = make_proton(self.tmp / "moved", "GE-Proton9-20", "other")
        profile, notes = profile_from_record(self.record(), GAME_KEY, [], [by_name])
        self.assertEqual(profile.proton_path, str(by_name.launcher))
        self.assertIn("was found as GE-Proton9-20", notes[0])

        by_version = make_proton(self.tmp / "renamed", "GE 9-20", "GE-Proton9-20")
        profile, _ = profile_from_record(
            self.record(), GAME_KEY, [], [make_proton(self.tmp / "x", "X"), by_version]
        )
        self.assertEqual(profile.proton_path, str(by_version.launcher))

    def test_missing_build_falls_back_to_default_with_a_warning(self):
        other = make_proton(self.tmp / "other", "Proton 8.0", "proton-8.0-5")
        profile, notes = profile_from_record(self.record(), GAME_KEY, [], [other])
        self.assertTrue(profile.use_default_proton)
        self.assertEqual(profile.proton_path, "")
        self.assertIn("GE-Proton9-20 is not installed", notes[0])

    def test_native_and_steam_runs_keep_their_launch_type(self):
        native, _ = profile_from_record(
            self.record(method=METHOD_NATIVE), GAME_KEY, [], []
        )
        self.assertTrue(native.use_native_runtime)
        self.assertFalse(native.use_default_proton)
        steam_record = self.record(method=METHOD_STEAM)
        steam_record.profile["launch_through_steam"] = True
        steam, notes = profile_from_record(steam_record, GAME_KEY, [], [])
        self.assertTrue(steam.launch_through_steam)
        self.assertTrue(steam.use_default_proton)
        self.assertFalse(any("not installed" in note for note in notes))


class PerformanceDeltaTests(unittest.TestCase):
    def test_deltas_percentages_and_direction(self):
        left = {
            "avg_fps": 100.0,
            "low_1_fps": 50.0,
            "low_01_fps": 40.0,
            "max_frame_time": 20.0,
            "spikes": 12,
            "duration": 120.0,
        }
        right = {
            "avg_fps": 110.0,
            "low_1_fps": 45.0,
            "low_01_fps": 40.0,
            "max_frame_time": 25.0,
            "spikes": 3,
            "duration": 60.0,
        }
        metrics = {metric.key: metric for metric in performance_deltas(left, right)}
        self.assertEqual(
            list(metrics),
            [
                "avg_fps",
                "low_1_fps",
                "low_01_fps",
                "max_frame_time",
                "spikes_per_minute",
                "duration",
            ],
        )
        average = metrics["avg_fps"]
        self.assertAlmostEqual(average.delta, 10.0)
        self.assertAlmostEqual(average.percent, 10.0)
        self.assertTrue(average.improved)
        self.assertEqual(format_delta(average), "+10.0 (+10.0 %), better")
        low = metrics["low_1_fps"]
        self.assertFalse(low.improved)
        self.assertEqual(format_delta(low), "−5.0 (−10.0 %), worse")
        self.assertIsNone(metrics["low_01_fps"].improved)
        self.assertEqual(format_delta(metrics["low_01_fps"]), "±0")
        self.assertFalse(metrics["max_frame_time"].improved)
        self.assertEqual(
            format_delta(metrics["max_frame_time"]), "+5.0 ms (+25.0 %), worse"
        )
        spikes = metrics["spikes_per_minute"]
        self.assertAlmostEqual(spikes.left, 6.0)
        self.assertAlmostEqual(spikes.right, 3.0)
        self.assertTrue(spikes.improved)
        duration = metrics["duration"]
        self.assertIsNone(duration.improved)
        self.assertEqual(format_delta(duration), "−1 min 0 s (−50.0 %)")

    def test_zero_baseline_has_no_percentage(self):
        self.assertEqual(spikes_per_minute({"spikes": 5, "duration": 0}), 0.0)
        average, *_rest = performance_deltas({}, {"avg_fps": 30.0})
        self.assertIsNone(average.percent)
        self.assertEqual(format_delta(average), "+30.0, better")


if __name__ == "__main__":
    unittest.main()
