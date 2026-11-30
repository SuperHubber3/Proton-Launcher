# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher.dxvk_tuning import (
    DXVK_CONF_KEYS,
    VKD3D_FLAG_NAMES,
    apply_dxvk_tuning,
    dxvk_conf_problems,
    dxvk_config_path,
    parse_dxvk_conf,
    render_dxvk_conf,
    tuning_warnings,
    vkd3d_flags,
)
from proton_launcher.launch_history import (
    LaunchRecord,
    diff_records,
    format_value,
)
from proton_launcher.models import GameEntry, GameSource, LaunchProfile
from proton_launcher.profile_transfer import export_profile, import_profile
from proton_launcher.profiles import ConfigValidator, default_profile
from proton_launcher.runner import build_launch_spec

TUNED = {
    "dxvk_frame_rate": 60,
    "hide_nvidia_gpu": True,
    "vkd3d_config": "dxr,force_static_cbv",
    "vkd3d_feature_level": "12_1",
    "dxvk_conf": "dxgi.maxFrameLatency = 1\n",
}


class ApplyTuningTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def apply(self, custom=None, environment=None, **changes):
        profile = LaunchProfile("p", "P", "steam:/root:1", **changes)
        environment = dict(environment or {})
        applied = apply_dxvk_tuning(
            profile, environment, dict(custom or {}), self.tmp / "dxvk"
        )
        return environment, applied

    def test_defaults_change_nothing(self):
        environment, applied = self.apply()
        self.assertEqual(environment, {})
        self.assertEqual(applied, set())
        self.assertFalse((self.tmp / "dxvk").exists())

    def test_frame_rate_sets_dxvk_and_vkd3d(self):
        environment, applied = self.apply(dxvk_frame_rate=60)
        self.assertEqual(environment["DXVK_FRAME_RATE"], "60")
        self.assertEqual(environment["VKD3D_FRAME_RATE"], "60")
        # DXVK itself does not read DXVK_FRAME_RATE; Valve's Proton does not
        # translate it, so the limit also goes through DXVK_CONFIG.
        self.assertEqual(
            environment["DXVK_CONFIG"], "dxgi.maxFrameRate=60;d3d9.maxFrameRate=60"
        )
        self.assertEqual(
            applied, {"DXVK_FRAME_RATE", "VKD3D_FRAME_RATE", "DXVK_CONFIG"}
        )

    def test_frame_rate_appends_to_existing_dxvk_config(self):
        environment, applied = self.apply(
            environment={"DXVK_CONFIG": "dxgi.syncInterval=0;"},
            dxvk_frame_rate=90,
        )
        self.assertEqual(
            environment["DXVK_CONFIG"],
            "dxgi.syncInterval=0;dxgi.maxFrameRate=90;d3d9.maxFrameRate=90",
        )
        self.assertNotIn("DXVK_CONFIG", applied)

    def test_hide_nvidia(self):
        environment, applied = self.apply(hide_nvidia_gpu=True)
        self.assertEqual(environment, {"PROTON_HIDE_NVIDIA_GPU": "1"})
        self.assertEqual(applied, {"PROTON_HIDE_NVIDIA_GPU"})

    def test_vkd3d_flags_merge_with_environment(self):
        environment, _applied = self.apply(
            environment={"VKD3D_CONFIG": "single_queue,dxr"},
            vkd3d_config="dxr, force_static_cbv,,DXR",
        )
        self.assertEqual(
            environment["VKD3D_CONFIG"], "single_queue,dxr,force_static_cbv"
        )

    def test_feature_level(self):
        environment, applied = self.apply(vkd3d_feature_level="12_2")
        self.assertEqual(environment["VKD3D_FEATURE_LEVEL"], "12_2")
        self.assertEqual(applied, {"VKD3D_FEATURE_LEVEL"})

    def test_dxvk_conf_is_written_per_profile(self):
        environment, applied = self.apply(dxvk_conf="dxgi.maxFrameLatency = 1")
        path = Path(environment["DXVK_CONFIG_FILE"])
        self.assertEqual(
            path, dxvk_config_path("steam:/root:1", "p", self.tmp / "dxvk")
        )
        self.assertEqual(path.parent, self.tmp / "dxvk")
        self.assertEqual(path.read_text(), "dxgi.maxFrameLatency = 1\n")
        self.assertIn("DXVK_CONFIG_FILE", applied)
        self.assertNotEqual(
            dxvk_config_path("steam:/root:1", "q"),
            dxvk_config_path("steam:/root:2", "p"),
        )
        # Rewrites replace the file in place.
        self.apply(dxvk_conf="d3d9.maxFrameLatency = 2\n")
        self.assertEqual(path.read_text(), "d3d9.maxFrameLatency = 2\n")
        self.assertEqual([item.name for item in path.parent.iterdir()], [path.name])

    def test_user_config_file_is_not_replaced(self):
        environment, applied = self.apply(
            custom={"DXVK_CONFIG_FILE": "/mine.conf"},
            environment={"DXVK_CONFIG_FILE": "/mine.conf"},
            dxvk_conf="dxgi.maxFrameLatency = 1\n",
        )
        self.assertEqual(environment["DXVK_CONFIG_FILE"], "/mine.conf")
        self.assertNotIn("DXVK_CONFIG_FILE", applied)
        self.assertFalse((self.tmp / "dxvk").exists())

    def test_wined3d_skips_dxvk_and_vkd3d(self):
        environment, applied = self.apply(use_wined3d=True, **TUNED)
        self.assertEqual(environment, {"PROTON_HIDE_NVIDIA_GPU": "1"})
        self.assertEqual(applied, {"PROTON_HIDE_NVIDIA_GPU"})

    def test_native_skips_everything(self):
        environment, applied = self.apply(use_native_runtime=True, **TUNED)
        self.assertEqual(environment, {})
        self.assertEqual(applied, set())


class DxvkConfTests(unittest.TestCase):
    def test_round_trip(self):
        text = (
            "# mine\n"
            "dxgi.maxFrameLatency = 1\n"
            "d3d9.presentInterval = 0\n"
            "dxgi.customVendorId = 1002\n"
            "dxgi.hideNvidiaGpu = False\n"
            "dxvk.enableGraphicsPipelineLibrary = False\n"
        )
        values, extra = parse_dxvk_conf(text)
        self.assertEqual(
            values,
            {
                "dxgi.maxFrameLatency": "1",
                "d3d9.presentInterval": "0",
                "dxgi.customVendorId": "1002",
                "dxgi.hideNvidiaGpu": "False",
            },
        )
        self.assertEqual(extra, "# mine\ndxvk.enableGraphicsPipelineLibrary = False")
        rendered = render_dxvk_conf(values, extra)
        self.assertEqual(
            rendered,
            "dxgi.maxFrameLatency = 1\n"
            "d3d9.presentInterval = 0\n"
            "dxgi.customVendorId = 1002\n"
            "dxgi.hideNvidiaGpu = False\n"
            "\n"
            "# mine\n"
            "dxvk.enableGraphicsPipelineLibrary = False\n",
        )
        self.assertEqual(parse_dxvk_conf(rendered), (values, extra))

    def test_invalid_typed_values_stay_in_free_text(self):
        values, extra = parse_dxvk_conf(
            "dxgi.maxFrameLatency = 99\ndxgi.customVendorId = nvidia\n"
        )
        self.assertEqual(values, {})
        self.assertEqual(
            extra, "dxgi.maxFrameLatency = 99\ndxgi.customVendorId = nvidia"
        )

    def test_keys_inside_sections_stay_in_free_text(self):
        text = "[game.exe]\ndxgi.maxFrameLatency = 1"
        self.assertEqual(parse_dxvk_conf(text), ({}, text))

    def test_render_empty(self):
        self.assertEqual(render_dxvk_conf({}, "  \n"), "")
        self.assertEqual(render_dxvk_conf({"dxgi.syncInterval": ""}), "")

    def test_problems(self):
        self.assertEqual(
            dxvk_conf_problems("# x\n[a.exe]\na = b\nnonsense\n"),
            ["dxvk.conf line 4 is not “key = value”"],
        )

    def test_key_table(self):
        keys = {item.key for item in DXVK_CONF_KEYS}
        self.assertIn("dxgi.maxFrameLatency", keys)
        self.assertIn("d3d11.samplerAnisotropy", keys)
        self.assertNotIn("dxr11", VKD3D_FLAG_NAMES)
        self.assertEqual(vkd3d_flags(" A, b ,a"), ["a", "b"])


class WarningTests(unittest.TestCase):
    def warnings(self, **changes):
        return tuning_warnings(LaunchProfile("p", "P", "k", **changes))

    def test_no_warnings_by_default(self):
        self.assertEqual(self.warnings(), [])

    def test_gamescope_and_dxvk_limits(self):
        (message,) = self.warnings(
            dxvk_frame_rate=60, enable_gamescope=True, gamescope_fps_limit=30
        )
        self.assertIn("Gamescope FPS limit (30)", message)
        self.assertEqual(self.warnings(dxvk_frame_rate=60, gamescope_fps_limit=30), [])

    def test_wined3d(self):
        (message,) = self.warnings(use_wined3d=True, dxvk_frame_rate=60)
        self.assertIn("WineD3D", message)

    def test_hide_nvidia_with_force_nvapi(self):
        (message,) = self.warnings(hide_nvidia_gpu=True, force_nvapi=True)
        self.assertIn("Force NVAPI", message)

    def test_user_config_file(self):
        (message,) = self.warnings(
            dxvk_conf="dxgi.maxFrameLatency = 1\n",
            environment_text="DXVK_CONFIG_FILE=/mine.conf",
        )
        self.assertIn("DXVK_CONFIG_FILE", message)

    def test_frame_rate_overrides_conf(self):
        (message,) = self.warnings(
            dxvk_frame_rate=60, dxvk_conf="dxgi.maxFrameRate = 30\n"
        )
        self.assertIn("maxFrameRate", message)

    def test_unknown_flag(self):
        (message,) = self.warnings(vkd3d_config="dxr,dxr11")
        self.assertIn("dxr11", message)

    def test_native(self):
        self.assertEqual(
            self.warnings(use_native_runtime=True, use_wined3d=True, **TUNED), []
        )


class LaunchSpecTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)
        self.environment = patch.dict(
            os.environ,
            {"HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state")},
        )
        self.environment.start()
        for name in ("DXVK_CONFIG", "DXVK_CONFIG_FILE", "VKD3D_CONFIG"):
            os.environ.pop(name, None)
        self.proton = self.tmp / "Proton" / "proton"
        self.proton.parent.mkdir()
        self.proton.touch()
        self.executable = self.tmp / "Game" / "game.exe"
        self.executable.parent.mkdir()
        self.executable.touch()
        steam = self.tmp / "Steam"
        steam.mkdir()
        self.game = GameEntry(GameSource.SHORTCUT, 123, "Game", steam, steam)

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def profile(self, **changes) -> LaunchProfile:
        return LaunchProfile(
            "id",
            "Tuned",
            self.game.key,
            str(self.proton),
            executable=str(self.executable),
            **changes,
        )

    def test_proton_launch_gets_every_field(self):
        spec = build_launch_spec(self.game, self.profile(**TUNED))
        environment = spec.environment
        self.assertEqual(environment["DXVK_FRAME_RATE"], "60")
        self.assertEqual(environment["VKD3D_FRAME_RATE"], "60")
        self.assertEqual(environment["PROTON_HIDE_NVIDIA_GPU"], "1")
        self.assertEqual(environment["VKD3D_CONFIG"], "dxr,force_static_cbv")
        self.assertEqual(environment["VKD3D_FEATURE_LEVEL"], "12_1")
        path = Path(environment["DXVK_CONFIG_FILE"])
        self.assertEqual(path.parent, self.tmp / "state" / "proton-launcher" / "dxvk")
        self.assertEqual(path.read_text(), "dxgi.maxFrameLatency = 1\n")

    def test_profile_field_overrides_environment_text(self):
        spec = build_launch_spec(
            self.game,
            self.profile(
                environment_text="DXVK_FRAME_RATE=30\nVKD3D_FEATURE_LEVEL=12_0",
                dxvk_frame_rate=60,
                vkd3d_feature_level="12_2",
            ),
        )
        self.assertEqual(spec.environment["DXVK_FRAME_RATE"], "60")
        self.assertEqual(spec.environment["VKD3D_FEATURE_LEVEL"], "12_2")

    def test_environment_config_file_wins(self):
        spec = build_launch_spec(
            self.game,
            self.profile(
                environment_text="DXVK_CONFIG_FILE=/mine.conf",
                dxvk_conf="dxgi.maxFrameLatency = 1\n",
            ),
        )
        self.assertEqual(spec.environment["DXVK_CONFIG_FILE"], "/mine.conf")
        self.assertFalse((self.tmp / "state" / "proton-launcher" / "dxvk").exists())

    def test_wined3d_launch(self):
        spec = build_launch_spec(self.game, self.profile(use_wined3d=True, **TUNED))
        self.assertEqual(spec.environment["PROTON_USE_WINED3D"], "1")
        for name in (
            "DXVK_FRAME_RATE",
            "VKD3D_FRAME_RATE",
            "VKD3D_CONFIG",
            "VKD3D_FEATURE_LEVEL",
            "DXVK_CONFIG_FILE",
        ):
            self.assertNotIn(name, spec.environment)
        self.assertEqual(spec.environment["PROTON_HIDE_NVIDIA_GPU"], "1")

    def test_native_launch_ignores_tuning(self):
        native = self.tmp / "native"
        native.touch()
        native.chmod(0o755)
        spec = build_launch_spec(
            self.game,
            LaunchProfile(
                "id",
                "Native",
                self.game.key,
                use_native_runtime=True,
                executable=str(native),
                **TUNED,
            ),
        )
        for name in ("DXVK_FRAME_RATE", "PROTON_HIDE_NVIDIA_GPU", "DXVK_CONFIG_FILE"):
            self.assertNotIn(name, spec.environment)

    def test_wemod_marks_tuning_as_game_only(self):
        wemod = self.tmp / "wemod"
        wemod.touch()
        wemod_exe = self.tmp / "wemod_data" / "wemod_bin" / "WeMod.exe"
        wemod_exe.parent.mkdir(parents=True)
        wemod_exe.touch()
        spec = build_launch_spec(
            self.game,
            self.profile(launch_wemod=True, **TUNED),
            wemod_path=str(wemod),
        )
        game_only = set(json.loads(spec.environment["PL_GAME_ONLY_ENVIRONMENT"]))
        self.assertLessEqual(
            {
                "DXVK_FRAME_RATE",
                "VKD3D_FRAME_RATE",
                "DXVK_CONFIG",
                "PROTON_HIDE_NVIDIA_GPU",
                "VKD3D_CONFIG",
                "VKD3D_FEATURE_LEVEL",
                "DXVK_CONFIG_FILE",
            },
            game_only,
        )

    def test_unwritable_state_folder_is_a_launch_error(self):
        blocker = self.tmp / "state"
        blocker.write_text("not a folder")
        with self.assertRaisesRegex(ValueError, "dxvk.conf"):
            build_launch_spec(
                self.game, self.profile(dxvk_conf="dxgi.maxFrameLatency = 1\n")
            )


class StorageTests(unittest.TestCase):
    def validate(self, **changes):
        data = default_profile("steam:/root:1").to_dict()
        data.update(changes)
        issues = []
        ConfigValidator._validate_profile(
            data, "steam:/root:1", "default", "$.profile", issues
        )
        return [issue for issue in issues if issue.severity == "error"]

    def test_validation(self):
        self.assertEqual(self.validate(**TUNED), [])
        (error,) = self.validate(vkd3d_feature_level="13_0")
        self.assertIn("vkd3d_feature_level", error.path)
        (error,) = self.validate(dxvk_frame_rate=-1)
        self.assertIn("dxvk_frame_rate", error.path)
        (error,) = self.validate(hide_nvidia_gpu="yes")
        self.assertIn("hide_nvidia_gpu", error.path)
        (error,) = self.validate(dxvk_conf=None)
        self.assertIn("dxvk_conf", error.path)

    def test_export_import(self):
        root = Path("/games/Game")
        game = GameEntry(GameSource.STEAM, 1, "Game", root, root, root)
        profile = LaunchProfile("id", "Tuned", game.key, **TUNED)
        document = json.loads(json.dumps(export_profile(profile, game)))
        imported, _notes = import_profile(document, game, set())
        for name, value in TUNED.items():
            self.assertEqual(getattr(imported, name), value)
        document["profile"]["vkd3d_feature_level"] = "9_1"
        with self.assertRaises(ValueError):
            import_profile(document, game, set())

    def test_launch_history_labels(self):
        self.assertEqual(format_value("dxvk_frame_rate", 0), "Off")
        self.assertEqual(format_value("dxvk_frame_rate", 60), "60")
        base = LaunchProfile("id", "P", "k").to_dict()
        left = LaunchRecord("a", "k", profile=dict(base))
        right = LaunchRecord("b", "k", profile={**base, **TUNED})
        labels = {row.label: (row.left, row.right) for row in diff_records(left, right)}
        self.assertEqual(labels["DXVK/VKD3D FPS cap"], ("Off", "60"))
        self.assertEqual(labels["Hide NVIDIA GPU"], ("Off", "On"))
        self.assertEqual(labels["VKD3D-Proton flags"], ("—", "dxr,force_static_cbv"))
        self.assertEqual(labels["VKD3D-Proton feature level"], ("—", "12_1"))
        self.assertIn("dxvk.conf", labels)


if __name__ == "__main__":
    unittest.main()
