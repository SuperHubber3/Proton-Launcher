# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher.dll_overrides import (
    clean_overrides,
    describe_overrides,
    format_overrides,
    game_dll_overrides,
    merge_overrides,
    normalize_name,
    parse_overrides,
)
from proton_launcher.dropin_dlls import scan_game_folder, suggested_overrides
from proton_launcher.launch_history import (
    LaunchRecord,
    diff_records,
    format_value,
    profile_from_record,
)
from proton_launcher.models import (
    DEFAULT_NON_STEAM_WINEDLLOVERRIDES,
    DEFAULT_WEMOD_WINEDLLOVERRIDES,
    GameEntry,
    GameSource,
    LaunchProfile,
)
from proton_launcher.profile_transfer import export_profile, import_profile
from proton_launcher.profiles import ConfigValidator, default_profile
from proton_launcher.runner import build_followup_launch_spec, build_launch_spec


class OverrideParsingTests(unittest.TestCase):
    def test_names_are_lowercased_without_dll_suffix(self):
        self.assertEqual(normalize_name(" DXGI.DLL "), "dxgi")
        self.assertEqual(normalize_name("Version.dll"), "version")
        # Locale-independent: "I" never becomes a dotless ı.
        self.assertEqual(normalize_name("WINMM"), "winmm")
        self.assertEqual(normalize_name("DINPUT8.Dll"), "dinput8")
        self.assertEqual(normalize_name("steam.exe"), "steam.exe")
        self.assertEqual(normalize_name("a;b"), "")
        self.assertEqual(normalize_name("a=b"), "")
        self.assertEqual(normalize_name(".dll"), "")

    def test_parse_splits_lists_and_ignores_entries_without_equals(self):
        self.assertEqual(
            parse_overrides("dxgi,D3D11.dll=n,b;winmm=;bogus; version = n , b "),
            {"dxgi": "n,b", "d3d11": "n,b", "winmm": "", "version": "n,b"},
        )

    def test_later_entry_wins(self):
        self.assertEqual(parse_overrides("dxgi=n;DXGI.dll=b"), {"dxgi": "b"})

    def test_merge_keeps_first_position_and_later_value(self):
        merged = merge_overrides({"a": "n", "b": "b"}, {"A.DLL": "", "c": "n,b"})
        self.assertEqual(merged, {"a": "", "b": "b", "c": "n,b"})
        self.assertEqual(format_overrides(merged), "a=;b=b;c=n,b")

    def test_precedence_structured_over_environment_over_online_fix(self):
        value = game_dll_overrides(
            {"WINMM.dll": "b", "dxgi": "n,b"},
            "winmm=n;winhttp=;version=n,b",
            True,
        )
        self.assertEqual(
            value,
            "onlinefix64=n;steamoverlay64=n;winmm=b;dnet=n;steam_api64=n;"
            "winhttp=;version=n,b;dxgi=n,b",
        )

    def test_structured_without_online_fix_or_environment(self):
        self.assertEqual(game_dll_overrides({"dxgi": "n,b"}, None, False), "dxgi=n,b")
        self.assertEqual(game_dll_overrides({"dxgi": "n,b"}, "", False), "dxgi=n,b")

    def test_profiles_without_structured_entries_keep_old_behaviour(self):
        # Online-fix replaces the whole variable, exactly as before.
        self.assertEqual(
            game_dll_overrides({}, "game_hook=n,b", True),
            DEFAULT_NON_STEAM_WINEDLLOVERRIDES,
        )
        self.assertEqual(
            game_dll_overrides({}, "Game_Hook=n,b", False), "Game_Hook=n,b"
        )
        self.assertIsNone(game_dll_overrides({}, None, False))

    def test_clean_overrides_repairs_stored_values(self):
        self.assertEqual(
            clean_overrides({"DXGI.dll": " N, B", "x": "bogus", "y;z": "n"}),
            ({"dxgi": "n,b"}, True),
        )
        self.assertEqual(clean_overrides(["dxgi"]), ({}, True))
        self.assertEqual(
            clean_overrides({"dxgi": "n,b", "winmm": ""}),
            ({"dxgi": "n,b", "winmm": ""}, False),
        )

    def test_describe(self):
        self.assertEqual(
            describe_overrides({"winmm": "", "dxgi": "n,b"}),
            "dxgi=n,b; winmm=disabled",
        )
        self.assertEqual(describe_overrides({}), "")


class LaunchEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)
        self.environment = patch.dict(
            os.environ,
            {"HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state")},
        )
        self.environment.start()
        os.environ.pop("WINEDLLOVERRIDES", None)
        self.proton = self.tmp / "Proton" / "proton"
        self.proton.parent.mkdir()
        self.proton.touch()
        self.executable = self.tmp / "Game" / "game.exe"
        self.executable.parent.mkdir()
        self.executable.touch()
        steam = self.tmp / "Steam"
        steam.mkdir()
        self.game = GameEntry(
            GameSource.SHORTCUT, 123, "Game", steam, steam, self.executable.parent
        )

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def profile(self, **changes) -> LaunchProfile:
        return LaunchProfile(
            "id",
            "Profile",
            self.game.key,
            str(self.proton),
            executable=str(self.executable),
            **changes,
        )

    def test_structured_overrides_merge_with_online_fix_and_environment(self):
        spec = build_launch_spec(
            self.game,
            self.profile(
                apply_online_fix=True,
                environment_text="WINEDLLOVERRIDES=winhttp=b;d3d9=n",
                dll_overrides={"winhttp": "", "dxgi": "n,b"},
            ),
        )
        self.assertEqual(
            spec.environment["WINEDLLOVERRIDES"],
            "onlinefix64=n;steamoverlay64=n;winmm=n,b;dnet=n;steam_api64=n;"
            "winhttp=;d3d9=n;dxgi=n,b",
        )

    def test_online_fix_without_structured_entries_is_unchanged(self):
        spec = build_launch_spec(
            self.game,
            self.profile(
                apply_online_fix=True,
                environment_text="WINEDLLOVERRIDES=game_hook=n,b",
            ),
        )
        self.assertEqual(
            spec.environment["WINEDLLOVERRIDES"], DEFAULT_NON_STEAM_WINEDLLOVERRIDES
        )

    def test_environment_text_alone_passes_through(self):
        spec = build_launch_spec(
            self.game, self.profile(environment_text="WINEDLLOVERRIDES=Hook=n,b")
        )
        self.assertEqual(spec.environment["WINEDLLOVERRIDES"], "Hook=n,b")
        spec = build_launch_spec(self.game, self.profile())
        self.assertNotIn("WINEDLLOVERRIDES", spec.environment)

    def test_wemod_keeps_its_own_override_separate(self):
        wemod = self.tmp / "wemod"
        wemod.touch()
        wemod_exe = self.tmp / "wemod_data" / "wemod_bin" / "WeMod.exe"
        wemod_exe.parent.mkdir(parents=True)
        wemod_exe.touch()
        spec = build_launch_spec(
            self.game,
            self.profile(launch_wemod=True, dll_overrides={"dinput8": "n,b"}),
            wemod_path=str(wemod),
        )
        self.assertEqual(spec.environment["WINEDLLOVERRIDES"], "dinput8=n,b")
        self.assertEqual(
            spec.environment["PL_WEMOD_WINEDLLOVERRIDES"],
            DEFAULT_WEMOD_WINEDLLOVERRIDES,
        )

    def test_follow_up_inherits_structured_overrides(self):
        helper = self.executable.parent / "helper.exe"
        helper.touch()
        profile = self.profile(
            followup_enabled=True,
            followup_executable=str(helper),
            dll_overrides={"version": "n,b"},
        )
        spec = build_followup_launch_spec(self.game, profile)
        self.assertEqual(spec.environment["WINEDLLOVERRIDES"], "version=n,b")


class ProfileStorageTests(unittest.TestCase):
    def validate(self, **changes):
        data = default_profile("steam:/root:1").to_dict()
        data.update(changes)
        issues = []
        ConfigValidator._validate_profile(
            data, "steam:/root:1", "default", "$.profile", issues
        )
        return data, issues

    def test_defaults_are_valid(self):
        data, issues = self.validate()
        self.assertEqual(data["dll_overrides"], {})
        self.assertFalse([issue for issue in issues if issue.severity == "error"])

    def test_overrides_are_normalized_on_load(self):
        data, issues = self.validate(dll_overrides={"DXGI.DLL": "n,b", "x": "q"})
        self.assertEqual(data["dll_overrides"], {"dxgi": "n,b"})
        self.assertTrue(any(issue.path.endswith("dll_overrides") for issue in issues))

    def test_missing_field_is_added(self):
        data = default_profile("steam:/root:1").to_dict()
        del data["dll_overrides"]
        issues = []
        ConfigValidator._validate_profile(
            data, "steam:/root:1", "default", "$.profile", issues
        )
        self.assertEqual(data["dll_overrides"], {})

    def test_export_import_round_trip(self):
        root = Path("/games/Game")
        game = GameEntry(GameSource.STEAM, 1, "Game", root, root, root)
        profile = LaunchProfile(
            "id",
            "Mods",
            game.key,
            dll_overrides={"dxgi": "n,b", "winmm": ""},
        )
        document = json.loads(json.dumps(export_profile(profile, game)))
        self.assertEqual(
            document["profile"]["dll_overrides"], {"dxgi": "n,b", "winmm": ""}
        )
        imported, _notes = import_profile(document, game, set())
        self.assertEqual(imported.dll_overrides, {"dxgi": "n,b", "winmm": ""})

        document["profile"]["dll_overrides"] = {"D3D11.dll": "B,N", "bad": "x"}
        imported, _notes = import_profile(document, game, set())
        self.assertEqual(imported.dll_overrides, {"d3d11": "b,n"})

    def test_launch_history_labels_and_profile_from_run(self):
        self.assertEqual(
            format_value("dll_overrides", {"winmm": "", "dxgi": "n,b"}),
            "dxgi=n,b; winmm=disabled",
        )
        self.assertEqual(format_value("dll_overrides", {}), "—")
        base = LaunchProfile("id", "P", "steam:/root:1").to_dict()
        left = LaunchRecord("a", "steam:/root:1", profile=dict(base))
        right = LaunchRecord(
            "b",
            "steam:/root:1",
            profile={**base, "dll_overrides": {"dxgi": "n,b"}},
        )
        rows = {row.label: row for row in diff_records(left, right)}
        self.assertEqual(rows["DLL overrides"].left, "—")
        self.assertEqual(rows["DLL overrides"].right, "dxgi=n,b")
        profile, _notes = profile_from_record(right, "steam:/root:1", [], [])
        self.assertEqual(profile.dll_overrides, {"dxgi": "n,b"})


class DropInScanTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "Game"
        self.root.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def touch(self, *names: str) -> None:
        for name in names:
            path = self.root / name
            if name.endswith("/"):
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()

    def scan(self, executable: str = "game.exe"):
        return scan_game_folder(self.root / executable, self.root)

    def kinds(self, findings) -> dict[str, tuple[str, str]]:
        return {finding.kind: (finding.dll, finding.reason) for finding in findings}

    def test_reshade(self):
        self.touch("game.exe", "dxgi.dll", "ReShade.ini", "reshade-shaders/")
        (finding,) = self.scan()
        self.assertEqual(finding.kind, "reshade")
        self.assertEqual(finding.dll, "dxgi")
        self.assertEqual(finding.mode, "n,b")
        self.assertEqual(finding.reason, "ReShade found: dxgi.dll + ReShade.ini")

    def test_reshade_marker_without_dll_is_a_note(self):
        self.touch("game.exe", "reshade-shaders/")
        (finding,) = self.scan()
        self.assertFalse(finding.actionable)

    def test_asi_loader_in_scripts_folder(self):
        self.touch("game.exe", "dinput8.dll", "scripts/a.asi", "scripts/b.ASI")
        (finding,) = self.scan()
        self.assertEqual(finding.kind, "asi")
        self.assertEqual(finding.dll, "dinput8")
        self.assertIn("2 .asi plugins", finding.reason)

    def test_scripts_folder_without_asi_is_not_an_asi_loader(self):
        self.touch("game.exe", "version.dll", "scripts/main.lua")
        (finding,) = self.scan()
        self.assertEqual(finding.kind, "dll")
        self.assertEqual(finding.dll, "version")
        self.assertIn("probably", finding.reason)

    def test_special_k(self):
        self.touch("game.exe", "d3d11.dll", "SpecialK.ini")
        (finding,) = self.scan()
        self.assertEqual((finding.kind, finding.dll), ("specialk", "d3d11"))

    def test_bepinex_uses_winhttp(self):
        self.touch("game.exe", "winhttp.dll", "doorstop_config.ini", "BepInEx/core/")
        (finding,) = self.scan()
        self.assertEqual((finding.kind, finding.dll), ("bepinex", "winhttp"))
        self.assertEqual(
            finding.reason, "BepInEx found: winhttp.dll + doorstop_config.ini"
        )

    def test_script_extender_is_a_note(self):
        self.touch("SkyrimSE.exe", "skse64_loader.exe")
        (finding,) = self.scan("SkyrimSE.exe")
        self.assertEqual(finding.kind, "extender")
        self.assertFalse(finding.actionable)
        self.assertIn("skse64_loader.exe", finding.reason)

    def test_executable_in_subfolder_and_upper_case_names(self):
        self.touch("Binaries/Win64/Game.exe", "Binaries/Win64/DXGI.DLL")
        findings = scan_game_folder(self.root / "Binaries/Win64/Game.exe", self.root)
        self.assertEqual(suggested_overrides(findings), {"dxgi": "n,b"})
        self.assertIn("DXGI.DLL", findings[0].reason)

    def test_sometimes_shipped_dlls_are_weaker(self):
        self.touch("game.exe", "xinput1_3.dll")
        (finding,) = self.scan()
        self.assertIn("may be", finding.reason)

    def test_loose_dll_in_a_non_game_folder_is_ignored(self):
        self.touch("game.exe", "redist/dxgi.dll")
        self.assertEqual(self.scan(), [])

    def test_depth_is_limited_to_two_levels(self):
        self.touch("game.exe", "a/b/reshade-shaders/", "a/b/dxgi.dll")
        self.assertEqual(len(self.scan()), 1)
        self.touch("c/d/e/ReShade.ini", "c/d/e/dxgi.dll", "c/d/e/x.exe")
        self.assertEqual(len(self.scan()), 1)

    def test_missing_folders(self):
        self.assertEqual(scan_game_folder(None, None), [])
        self.assertEqual(
            scan_game_folder(self.root / "nope" / "game.exe", self.root / "x"), []
        )


if __name__ == "__main__":
    unittest.main()
