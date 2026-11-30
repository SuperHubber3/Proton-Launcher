# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import unittest

from proton_launcher.launch_options import (
    apply_launch_options,
    merge_arguments,
    merge_environment_text,
    parse_launch_options,
)
from proton_launcher.models import LaunchProfile
from proton_launcher.runner import parse_environment_text


class LaunchOptionsParserTests(unittest.TestCase):
    def test_example_from_steam(self):
        parsed = parse_launch_options(
            "PROTON_ENABLE_NVAPI=1 DXVK_ASYNC=1 gamemoderun mangohud %command% "
            "-dx11 -skipintro"
        )
        self.assertTrue(parsed.has_command)
        self.assertEqual(
            parsed.changes,
            {"force_nvapi": True, "enable_gamemode": True, "enable_mangohud": True},
        )
        self.assertEqual(parsed.environment, {"DXVK_ASYNC": "1"})
        self.assertEqual(parsed.arguments, ["-dx11", "-skipintro"])
        self.assertEqual(parsed.not_applied, [])

    def test_proton_switches_map_to_profile_fields(self):
        parsed = parse_launch_options(
            "PROTON_NO_ESYNC=1 PROTON_NO_FSYNC=1 PROTON_USE_WINED3D=1 PROTON_LOG=1 "
            "PROTON_ENABLE_WAYLAND=1 PROTON_ENABLE_HDR=1 PROTON_USE_SDL=1 "
            "PROTON_FORCE_LARGE_ADDRESS_AWARE=1 WAYLANDDRV_RAWINPUT=1 DXVK_HUD=fps "
            "%command%"
        )
        self.assertEqual(
            parsed.changes,
            {
                "disable_esync": True,
                "disable_fsync": True,
                "use_wined3d": True,
                "enable_proton_log": True,
                "enable_wayland": True,
                "enable_hdr": True,
                "prefer_sdl_input": True,
                "force_large_address_aware": True,
                "enable_wayland_raw_input": True,
                "dxvk_hud": "fps",
            },
        )
        self.assertEqual(parsed.environment, {})

    def test_switch_values_other_than_one_stay_in_environment(self):
        parsed = parse_launch_options(
            "PROTON_NO_ESYNC=0 WINEDEBUG=-all DXVK_HUD=devinfo,fps %command%"
        )
        self.assertEqual(parsed.changes, {})
        # WINEDEBUG stays a variable: the wine_debug field would enable logs.
        self.assertEqual(
            parsed.environment,
            {"PROTON_NO_ESYNC": "0", "WINEDEBUG": "-all", "DXVK_HUD": "devinfo,fps"},
        )

    def test_upscaler_version_pin_is_kept(self):
        parsed = parse_launch_options(
            "PROTON_DLSS_UPGRADE=310.2.1 PROTON_FSR4_UPGRADE=1 %command%"
        )
        self.assertEqual(parsed.changes, {"dlss_upgrade": True, "fsr4_upgrade": True})
        self.assertEqual(parsed.environment, {"PROTON_DLSS_UPGRADE": "310.2.1"})

    def test_quoted_values_and_arguments(self):
        parsed = parse_launch_options(
            'WINEDLLOVERRIDES="winmm,version=n,b;dinput8=n,b" '
            "VKD3D_CONFIG='two words' %command% \"-name=My Game\" -windowed"
        )
        self.assertEqual(
            parsed.environment,
            {
                "WINEDLLOVERRIDES": "winmm,version=n,b;dinput8=n,b",
                "VKD3D_CONFIG": "two words",
            },
        )
        self.assertEqual(parsed.arguments, ["-name=My Game", "-windowed"])
        self.assertEqual(parsed.not_applied, [])

    def test_unbalanced_quote_falls_back_to_spaces(self):
        parsed = parse_launch_options('DXVK_HUD="bar %command% -x')
        self.assertIn("unbalanced", parsed.not_applied[0])
        self.assertEqual(parsed.environment, {"DXVK_HUD": '"bar'})
        self.assertEqual(parsed.arguments, ["-x"])

    def test_missing_command_treats_leading_assignments_as_environment(self):
        parsed = parse_launch_options(
            "PROTON_ENABLE_WAYLAND=1 SDL_VIDEODRIVER=x11 --skip-intro -w"
        )
        self.assertFalse(parsed.has_command)
        self.assertEqual(parsed.changes, {"enable_wayland": True})
        self.assertEqual(parsed.environment, {"SDL_VIDEODRIVER": "x11"})
        self.assertEqual(parsed.arguments, ["--skip-intro", "-w"])

    def test_missing_command_with_only_arguments(self):
        parsed = parse_launch_options("--launcher-skip -intro")
        self.assertEqual(parsed.arguments, ["--launcher-skip", "-intro"])
        self.assertEqual(parsed.changes, {})

    def test_missing_command_with_export_lines(self):
        parsed = parse_launch_options(
            "export PROTON_ENABLE_WAYLAND=1\nexport PROTON_ENABLE_HDR=1"
        )
        self.assertEqual(parsed.changes, {"enable_wayland": True, "enable_hdr": True})
        self.assertEqual(parsed.arguments, [])
        self.assertEqual(parsed.not_applied, [])

    def test_empty_text(self):
        parsed = parse_launch_options("   ")
        self.assertTrue(parsed.empty)
        self.assertFalse(parsed.has_command)

    def test_command_token_is_case_insensitive(self):
        parsed = parse_launch_options("gamemoderun %COMMAND% -x")
        self.assertTrue(parsed.has_command)
        self.assertEqual(parsed.arguments, ["-x"])

    def test_multiple_wrappers_and_paths(self):
        parsed = parse_launch_options(
            "/usr/bin/gamemoderun prime-run mangohud env DXVK_ASYNC=1 %command%"
        )
        self.assertEqual(
            parsed.changes,
            {
                "enable_gamemode": True,
                "prefer_discrete_gpu": True,
                "enable_mangohud": True,
            },
        )
        self.assertEqual(parsed.environment, {"DXVK_ASYNC": "1"})
        self.assertEqual(parsed.not_applied, [])

    def test_switcherooctl_launch_prefers_discrete_gpu(self):
        parsed = parse_launch_options("switcherooctl launch %command%")
        self.assertEqual(parsed.changes, {"prefer_discrete_gpu": True})
        self.assertEqual(parsed.not_applied, [])

    def test_unknown_wrappers_are_reported(self):
        parsed = parse_launch_options(
            "game-performance mangohud ~/.lsfg python3 patcher.py --rate 165 -- "
            "%command%"
        )
        self.assertEqual(parsed.changes, {"enable_mangohud": True})
        self.assertEqual(len(parsed.not_applied), 2)
        self.assertIn("game-performance", parsed.not_applied[0])
        self.assertIn("~/.lsfg python3 patcher.py --rate 165 --", parsed.not_applied[1])

    def test_reporter_paths_and_shell_expansion_are_not_applied(self):
        parsed = parse_launch_options(
            "VKD3D_SHADER_OVERRIDE=$HOME/override CACHE=/mnt/games/cache "
            "DXVK_ASYNC=1 %command%"
        )
        self.assertEqual(parsed.environment, {"DXVK_ASYNC": "1"})
        self.assertEqual(len(parsed.not_applied), 2)
        self.assertIn("shell expansion", parsed.not_applied[0])
        self.assertIn("reporter's computer", parsed.not_applied[1])

    def test_host_loader_and_interpreter_variables_are_not_imported(self):
        parsed = parse_launch_options(
            "LD_PRELOAD=libhack.so LD_LIBRARY_PATH=lib PYTHONPATH=. PATH=bin "
            "SDL_DYNAMIC_API=libSDL2.so VK_ICD_FILENAMES=icd.json "
            "WINEDLLPATH=dlls WINEPREFIX=pfx GIO_MODULE_DIR=mods "
            "DXVK_ASYNC=1 WINEDLLOVERRIDES=dxgi=n,b __GL_THREADED_OPTIMIZATIONS=1 "
            "RADV_PERFTEST=gpl mesa_glthread=true SDL_VIDEODRIVER=x11 "
            "VKD3D_CONFIG=dxr %command%"
        )
        self.assertEqual(
            parsed.environment,
            {
                "DXVK_ASYNC": "1",
                "WINEDLLOVERRIDES": "dxgi=n,b",
                "__GL_THREADED_OPTIMIZATIONS": "1",
                "RADV_PERFTEST": "gpl",
                "mesa_glthread": "true",
                "SDL_VIDEODRIVER": "x11",
                "VKD3D_CONFIG": "dxr",
            },
        )
        dropped = [item.split("=", 1)[0] for item in parsed.not_applied]
        self.assertEqual(
            dropped,
            [
                "LD_PRELOAD",
                "LD_LIBRARY_PATH",
                "PYTHONPATH",
                "PATH",
                "SDL_DYNAMIC_API",
                "VK_ICD_FILENAMES",
                "WINEDLLPATH",
                "WINEPREFIX",
                "GIO_MODULE_DIR",
            ],
        )
        self.assertTrue(all("not imported" in item for item in parsed.not_applied))
        profile = apply_launch_options(LaunchProfile("", "", ""), parsed)
        self.assertNotIn("LD_PRELOAD", parse_environment_text(profile.environment_text))

    def test_shell_operators_stop_parsing(self):
        parsed = parse_launch_options("mangohud %command% -x 2>&1 | tee log; echo")
        self.assertEqual(parsed.arguments, ["-x"])
        self.assertEqual(len(parsed.not_applied), 1)
        self.assertTrue(parsed.not_applied[0].startswith("2 >& 1 | tee log ; echo"))

    def test_gamescope_flags_map_to_fields(self):
        parsed = parse_launch_options(
            "gamescope -W 3840 -H 2160 -w 2560 -h 1440 -r 120 --framerate-limit=60 "
            "-f -S fit -F fsr --sharpness 5 --adaptive-sync --hdr-enabled "
            "--mangoapp --prefer-output HDMI-A-1 -- gamemoderun %command% -dx12"
        )
        self.assertEqual(
            parsed.changes,
            {
                "enable_gamescope": True,
                "gamescope_output_width": 3840,
                "gamescope_output_height": 2160,
                "gamescope_game_width": 2560,
                "gamescope_game_height": 1440,
                "gamescope_refresh_rate": 120,
                "gamescope_fps_limit": 60,
                "gamescope_scaler": "fit",
                "gamescope_filter": "fsr",
                "gamescope_sharpness": 5,
                "gamescope_adaptive_sync": True,
                "enable_hdr": True,
                "enable_mangohud": True,
                "gamescope_window_mode": "fullscreen",
                "gamescope_extra_arguments": "--prefer-output HDMI-A-1",
                "enable_gamemode": True,
            },
        )
        self.assertEqual(parsed.arguments, ["-dx12"])

    def test_gamescope_without_mode_flag_is_windowed(self):
        parsed = parse_launch_options("gamescope -w1280 -h720 %command%")
        self.assertEqual(parsed.changes["gamescope_window_mode"], "windowed")
        self.assertEqual(parsed.changes["gamescope_game_width"], 1280)
        self.assertEqual(parsed.changes["gamescope_game_height"], 720)
        self.assertNotIn("gamescope_extra_arguments", parsed.changes)

    def test_gamescope_legacy_and_invalid_values(self):
        parsed = parse_launch_options(
            "gamescope -b -U -S sideways -r fast --sharpness 99 -- %command%"
        )
        self.assertEqual(parsed.changes["gamescope_window_mode"], "borderless")
        self.assertEqual(parsed.changes["gamescope_filter"], "fsr")
        self.assertNotIn("gamescope_scaler", parsed.changes)
        self.assertNotIn("gamescope_refresh_rate", parsed.changes)
        self.assertEqual(
            parsed.changes["gamescope_extra_arguments"],
            "-S sideways -r fast --sharpness 99",
        )


class ApplyLaunchOptionsTests(unittest.TestCase):
    def test_apply_merges_environment_and_arguments(self):
        profile = LaunchProfile(
            "id",
            "Name",
            "game",
            arguments="-dx11 -windowed",
            environment_text="KEEP=1\nDXVK_ASYNC=0",
        )
        parsed = parse_launch_options(
            "DXVK_ASYNC=1 VKD3D_CONFIG=' spaced ' gamemoderun %command% -dx11 -skipintro"
        )
        result = apply_launch_options(profile, parsed)
        self.assertTrue(result.enable_gamemode)
        self.assertEqual(result.arguments, "-dx11 -windowed -skipintro")
        self.assertEqual(
            parse_environment_text(result.environment_text),
            {"KEEP": "1", "DXVK_ASYNC": "1", "VKD3D_CONFIG": " spaced "},
        )
        self.assertFalse(profile.enable_gamemode)  # the input is not modified

    def test_merge_helpers(self):
        self.assertEqual(merge_environment_text("", {"A": "1"}), "A=1")
        self.assertEqual(
            merge_environment_text("# comment\nA=0", {"A": "1", "B": '"x"'}),
            "# comment\nA=1\nB='\"x\"'",
        )
        self.assertEqual(merge_arguments("", ["-a", "two words"]), "-a 'two words'")
        self.assertEqual(merge_arguments("-a", ["-a"]), "-a")


if __name__ == "__main__":
    unittest.main()
