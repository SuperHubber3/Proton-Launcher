# SPDX-License-Identifier: GPL-3.0-only
"""Tests for the CLI, shortcuts, artwork, upscalers, prefix tools, profile
transfer, playtime accounting and Steam sandbox detection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher import desktop_entries
from proton_launcher.artwork import game_artwork
from proton_launcher.cli import resolve_game, resolve_profile, short_reference
from proton_launcher.models import (
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.prefix_tools import (
    build_protontricks_spec,
    build_wineserver_kill_spec,
    build_winetricks_spec,
    parse_verbs,
    wine_dll_path,
)
from proton_launcher.profile_transfer import export_profile, import_profile
from proton_launcher.profiles import ConfigStore, ConfigValidator, default_config
from proton_launcher.runner import build_launch_spec
from proton_launcher.sessions import SessionKind, SessionManager
from proton_launcher.steam_accounts import (
    default_pid_file,
    default_registry_path,
    steam_client_command,
    steam_is_running,
    steam_sandbox,
)
from proton_launcher.upscalers import (
    apply_upscaler_environment,
    detect_lsfg,
    lsfg_environment,
    lsfg_profile_names,
    supported_switches,
)


class TempTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)


def steam_game(tmp: Path, app_id: int, name: str, root: str = "Steam") -> GameEntry:
    steam = tmp / root
    return GameEntry(
        GameSource.STEAM,
        app_id,
        name,
        steam,
        steam,
        install_dir=steam / "steamapps" / "common" / name,
    )


class CliTests(TempTest):
    def setUp(self):
        super().setUp()
        self.elden = steam_game(self.tmp, 1245620, "ELDEN RING")
        self.portal = steam_game(self.tmp, 400, "Portal")
        self.portal2 = steam_game(self.tmp, 620, "Portal 2")
        self.shortcut = GameEntry(
            GameSource.SHORTCUT, 400, "Portal", self.tmp / "Steam", self.tmp / "Steam"
        )
        self.games = [self.elden, self.portal, self.portal2, self.shortcut]

    def test_resolves_by_key_id_prefix_and_name(self):
        self.assertIs(resolve_game(self.games, self.elden.key), self.elden)
        self.assertIs(resolve_game(self.games, "1245620"), self.elden)
        self.assertIs(resolve_game(self.games, "steam:400"), self.portal)
        self.assertIs(resolve_game(self.games, "shortcut:400"), self.shortcut)
        # A bare ID prefers the Steam game over a shortcut with the same ID.
        self.assertIs(resolve_game(self.games, "400"), self.portal)
        self.assertIs(resolve_game(self.games, "elden ring"), self.elden)
        self.assertIs(resolve_game(self.games, "elden"), self.elden)

    def test_ambiguous_and_missing_names_fail_clearly(self):
        with self.assertRaisesRegex(ValueError, "several games"):
            resolve_game(
                [self.portal2, self.elden, steam_game(self.tmp, 1, "Portal X")],
                "portal",
            )
        with self.assertRaisesRegex(ValueError, "No detected game"):
            resolve_game(self.games, "Half-Life 3")
        with self.assertRaisesRegex(ValueError, "No detected game"):
            resolve_game(self.games, "steam:999")

    def test_stale_full_key_falls_back_to_app_id(self):
        stale = "steam:/old/path/Steam:1245620"
        self.assertIs(resolve_game(self.games, stale), self.elden)

    def test_short_reference_is_unique(self):
        self.assertEqual(short_reference(self.elden, self.games), "steam:1245620")
        twin = steam_game(self.tmp, 1245620, "ELDEN RING", root="Other")
        self.assertEqual(
            short_reference(self.elden, [self.elden, twin]), self.elden.key
        )

    def test_profile_resolution(self):
        default = LaunchProfile("default", "Default", self.elden.key)
        modded = LaunchProfile("abc", "Modded", self.elden.key)
        profiles = [default, modded]
        self.assertIs(resolve_profile(profiles, ""), default)
        self.assertIs(resolve_profile(profiles, "", "abc"), modded)
        self.assertIs(resolve_profile(profiles, "modded"), modded)
        self.assertIs(resolve_profile(profiles, "abc"), modded)
        with self.assertRaisesRegex(ValueError, "available: Default, Modded"):
            resolve_profile(profiles, "Vanilla")

    def test_list_command_runs_without_a_display(self):
        environment = dict(
            os.environ,
            HOME=str(self.tmp),
            XDG_CONFIG_HOME=str(self.tmp / "config"),
            XDG_DATA_HOME=str(self.tmp / "data"),
        )
        environment.pop("DISPLAY", None)
        environment.pop("WAYLAND_DISPLAY", None)
        result = subprocess.run(
            [sys.executable, "-m", "proton_launcher", "--list"],
            capture_output=True,
            text=True,
            env=environment,
            cwd=Path(__file__).resolve().parent.parent,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class DesktopEntryTests(TempTest):
    def test_exec_quoting_follows_the_desktop_entry_spec(self):
        self.assertEqual(desktop_entries._quote_exec_argument("a b"), '"a b"')
        self.assertEqual(desktop_entries._quote_exec_argument('x"y'), '"x\\\\"y"')
        self.assertEqual(desktop_entries._quote_exec_argument("$5%"), '"\\\\$5%%"')

    def test_install_and_remove_menu_entry(self):
        game = steam_game(self.tmp, 42, "Game: The Sequel")
        with (
            patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}),
            patch.object(desktop_entries, "desktop_dir", return_value=None),
            patch.object(desktop_entries.shutil, "which", return_value=None),
        ):
            [path] = desktop_entries.install_entry(game, "steam:42", "abc", "Modded")
            text = path.read_text()
            self.assertIn("Name=Game: The Sequel (Modded)", text)
            self.assertIn('"--launch" "steam:42" "--profile" "abc"', text)
            self.assertIn(f"X-Proton-Launcher-Game={game.key}", text)
            self.assertTrue(os.access(path, os.X_OK))
            self.assertEqual(desktop_entries.installed_entries(game), [path])
            self.assertEqual(desktop_entries.remove_entries(game), [path])
            self.assertFalse(path.exists())

    def test_remove_ignores_files_it_did_not_write(self):
        game = steam_game(self.tmp, 42, "Game")
        with (
            patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}),
            patch.object(desktop_entries, "desktop_dir", return_value=None),
        ):
            target = (
                desktop_entries.applications_dir()
                / desktop_entries.entry_file_name(game)
            )
            target.parent.mkdir(parents=True)
            target.write_text("[Desktop Entry]\nName=Other\n")
            self.assertEqual(desktop_entries.remove_entries(game), [])
            self.assertTrue(target.exists())


class ArtworkTests(TempTest):
    def test_finds_hashed_icon_nested_and_legacy_images(self):
        game = steam_game(self.tmp, 10, "Counter-Strike")
        cache = game.steam_root / "appcache" / "librarycache"
        folder = cache / "10"
        (folder / "abcd").mkdir(parents=True)
        icon = folder / ("0123456789abcdef0123456789abcdef01234567.jpg")
        icon.write_bytes(b"x")
        nested = folder / "abcd" / "library_capsule.jpg"
        nested.write_bytes(b"x")
        (cache / "10_header.jpg").write_bytes(b"x")
        self.assertEqual(game_artwork(game, "icon"), icon)
        self.assertEqual(game_artwork(game, "capsule"), nested)
        self.assertEqual(game_artwork(game, "header"), cache / "10_header.jpg")
        self.assertIsNone(game_artwork(game, "hero"))

    def test_custom_grid_images_win(self):
        game = steam_game(self.tmp, 10, "Counter-Strike")
        grid = game.steam_root / "userdata" / "123" / "config" / "grid"
        grid.mkdir(parents=True)
        (grid / "10p.png").write_bytes(b"x")
        self.assertEqual(game_artwork(game, "capsule"), grid / "10p.png")


class UpscalerTests(TempTest):
    def test_supported_switches_reads_the_proton_script(self):
        proton = self.tmp / "proton"
        proton.write_text(
            'self.check_environment("PROTON_DLSS_UPGRADE", "dlss")\n'
            "self.check_environment('PROTON_USE_OPTISCALER', 'optiscaler')\n"
        )
        self.assertEqual(
            supported_switches(proton),
            {"PROTON_DLSS_UPGRADE", "PROTON_USE_OPTISCALER"},
        )
        self.assertEqual(supported_switches(self.tmp / "missing"), set())

    def test_toggle_keeps_a_pinned_version(self):
        environment = {"PROTON_DLSS_UPGRADE": "310.2.1.0", "PROTON_XESS_UPGRADE": "0"}
        applied = apply_upscaler_environment(
            {"dlss_upgrade": True, "xess_upgrade": True, "fsr4_upgrade": False},
            environment,
        )
        self.assertEqual(environment["PROTON_DLSS_UPGRADE"], "310.2.1.0")
        self.assertEqual(environment["PROTON_XESS_UPGRADE"], "1")
        self.assertNotIn("PROTON_FSR4_UPGRADE", environment)
        self.assertEqual(applied, {"PROTON_DLSS_UPGRADE", "PROTON_XESS_UPGRADE"})

    def test_lsfg_environment_modes(self):
        self.assertEqual(lsfg_environment("auto"), {})
        self.assertEqual(lsfg_environment("off"), {"DISABLE_LSFGVK": "1"})
        self.assertEqual(
            lsfg_environment("profile", "2x FG"), {"LSFGVK_PROFILE": "2x FG"}
        )
        self.assertEqual(
            lsfg_environment(
                "custom", multiplier=3, flow_scale_percent=70, performance_mode=True
            ),
            {
                "LSFGVK_ENV": "1",
                "LSFGVK_MULTIPLIER": "3",
                "LSFGVK_FLOW_SCALE": "0.70",
                "LSFGVK_PERFORMANCE_MODE": "1",
            },
        )
        with self.assertRaises(ValueError):
            lsfg_environment("custom", flow_scale_percent=10)
        with self.assertRaises(ValueError):
            lsfg_environment("profile", "")

    def test_detects_v2_layer_before_legacy(self):
        layers = self.tmp / "implicit_layer.d"
        layers.mkdir()
        (layers / "a.json").write_text(
            json.dumps({"layer": {"name": "VK_LAYER_LS_frame_generation"}})
        )
        self.assertTrue(detect_lsfg([layers]).legacy)
        (layers / "b.json").write_text(
            json.dumps(
                {
                    "layer": {
                        "name": "VK_LAYER_LSFGVK_frame_generation",
                        "implementation_version": "2",
                    }
                }
            )
        )
        install = detect_lsfg([layers])
        self.assertFalse(install.legacy)
        self.assertEqual(install.version, "2")
        self.assertIsNone(detect_lsfg([self.tmp / "missing"]))

    def test_reads_lsfg_profile_names(self):
        config = self.tmp / "conf.toml"
        config.write_text(
            'version = 2\n[global]\nlog_level = "info"\n'
            '[[profile]]\nname = "4x FG"\nmultiplier = 4\n'
            '[[profile]]\nactive_in = "Game.exe"\nname = "2x FG / 100%"\n'
        )
        self.assertEqual(lsfg_profile_names(config), ["4x FG", "2x FG / 100%"])

    def test_launch_spec_applies_upscalers_and_lsfg(self):
        proton = self.tmp / "proton"
        proton.touch()
        executable = self.tmp / "game.exe"
        executable.touch()
        game = steam_game(self.tmp, 42, "Game")
        profile = LaunchProfile(
            "id",
            "Up",
            game.key,
            str(proton),
            executable=str(executable),
            dlss_upgrade=True,
            use_optiscaler=True,
            lsfg_mode="custom",
            lsfg_multiplier=3,
        )
        with patch("proton_launcher.runner.detect_lsfg") as detect:
            detect.return_value.legacy = False
            spec = build_launch_spec(game, profile)
        self.assertEqual(spec.environment["PROTON_DLSS_UPGRADE"], "1")
        self.assertEqual(spec.environment["PROTON_USE_OPTISCALER"], "1")
        self.assertEqual(spec.environment["LSFGVK_MULTIPLIER"], "3")
        with patch("proton_launcher.runner.detect_lsfg", return_value=None):
            with self.assertRaisesRegex(ValueError, "lsfg-vk.*not installed"):
                build_launch_spec(game, profile)


class PrefixToolTests(TempTest):
    def setUp(self):
        super().setUp()
        proton_root = self.tmp / "GE-Proton"
        wine_bin = proton_root / "files" / "bin"
        wine_bin.mkdir(parents=True)
        for name in ("wine", "wineserver"):
            (wine_bin / name).touch()
        (proton_root / "files" / "lib" / "wine").mkdir(parents=True)
        self.proton = proton_root / "proton"
        self.proton.touch()
        self.wine_bin = wine_bin
        self.prefix = self.tmp / "compatdata" / "42"
        (self.prefix / "pfx").mkdir(parents=True)
        (self.prefix / "pfx" / "system.reg").touch()

    def test_winetricks_uses_the_proton_wine(self):
        with patch(
            "proton_launcher.prefix_tools.shutil.which",
            return_value="/usr/bin/winetricks",
        ):
            spec = build_winetricks_spec(self.proton, self.prefix, ["vcrun2022"])
        self.assertEqual(spec.program, "/usr/bin/winetricks")
        self.assertEqual(spec.arguments, ["--unattended", "vcrun2022"])
        self.assertEqual(spec.environment["WINEPREFIX"], str(self.prefix / "pfx"))
        self.assertEqual(spec.environment["WINE"], str(self.wine_bin / "wine"))
        self.assertTrue(spec.environment["PATH"].startswith(str(self.wine_bin)))

    def test_falls_back_to_bundled_winetricks(self):
        bundled = self.proton.parent / "protonfixes" / "winetricks"
        bundled.parent.mkdir()
        bundled.touch()
        with patch("proton_launcher.prefix_tools.shutil.which", return_value=None):
            spec = build_winetricks_spec(self.proton, self.prefix)
        self.assertEqual(spec.program, str(bundled))
        self.assertEqual(spec.arguments, ["--gui"])

    def test_requires_an_initialized_prefix(self):
        (self.prefix / "pfx" / "system.reg").unlink()
        with self.assertRaisesRegex(ValueError, "launch the game once"):
            build_wineserver_kill_spec(self.proton, self.prefix)

    def test_wineserver_kill(self):
        spec = build_wineserver_kill_spec(self.proton, self.prefix)
        self.assertEqual(spec.program, str(self.wine_bin / "wineserver"))
        self.assertEqual(spec.arguments, ["-k"])

    def test_wine_dll_path_matches_current_proton_layout(self):
        files = self.wine_bin.parent
        (files / "lib" / "vkd3d").mkdir()
        spec = build_wineserver_kill_spec(self.proton, self.prefix)
        self.assertEqual(
            spec.environment["WINEDLLPATH"],
            f"{files / 'lib' / 'vkd3d'}:{files / 'lib' / 'wine'}",
        )

    def test_wine_dll_path_matches_split_lib64_layout(self):
        files = self.wine_bin.parent
        for directory in ("lib64/wine", "lib64/vkd3d", "lib/vkd3d"):
            (files / directory).mkdir(parents=True)
        self.assertEqual(
            wine_dll_path(self.wine_bin),
            [
                files / "lib64" / "vkd3d",
                files / "lib" / "vkd3d",
                files / "lib64" / "wine",
                files / "lib" / "wine",
            ],
        )
        (files / "lib" / "wine").rmdir()
        (files / "lib64" / "wine").rmdir()
        (files / "lib" / "vkd3d").rmdir()
        (files / "lib64" / "vkd3d").rmdir()
        spec = build_wineserver_kill_spec(self.proton, self.prefix)
        self.assertNotIn("WINEDLLPATH", spec.environment)

    def test_verbs_are_validated(self):
        self.assertEqual(parse_verbs("vcrun2022  win10"), ["vcrun2022", "win10"])
        with self.assertRaises(ValueError):
            parse_verbs("vcrun2022; rm -rf /")

    def test_protontricks_requires_a_steam_game(self):
        shortcut = GameEntry(GameSource.SHORTCUT, 7, "X", self.tmp, self.tmp)
        with self.assertRaisesRegex(ValueError, "Steam games"):
            build_protontricks_spec(shortcut)
        with patch(
            "proton_launcher.prefix_tools.shutil.which",
            return_value="/usr/bin/protontricks",
        ):
            spec = build_protontricks_spec(steam_game(self.tmp, 42, "Game"))
        self.assertEqual(spec.arguments, ["--no-term", "42", "--gui"])


class ProfileTransferTests(TempTest):
    def test_round_trip_rebases_install_paths(self):
        source = steam_game(self.tmp, 42, "Game", root="SourceSteam")
        target = steam_game(self.tmp, 42, "Game", root="TargetSteam")
        (target.install_dir / "bin").mkdir(parents=True)
        proton_root = self.tmp / "GE-Proton9-20"
        proton_root.mkdir()
        (proton_root / "proton").touch()
        proton = ProtonInstallation(
            "GE-Proton9-20", proton_root / "proton", proton_root, "custom"
        )
        profile = LaunchProfile(
            "id",
            "Modded",
            source.key,
            "/missing/proton",
            use_default_proton=False,
            executable=str(source.install_dir / "bin" / "game.exe"),
            arguments="-dx12",
            gpu_device="0000:01:00.0",
            dlss_upgrade=True,
        )
        document = export_profile(profile, source)
        document["proton_name"] = "GE-Proton9-20"
        document = json.loads(json.dumps(document))
        imported, notes = import_profile(
            document, target, {"Default", "Modded"}, [proton]
        )
        self.assertEqual(notes, [])
        self.assertNotEqual(imported.id, "id")
        self.assertEqual(imported.game_key, target.key)
        self.assertEqual(imported.name, "Modded (2)")
        self.assertEqual(
            Path(imported.executable),
            (target.install_dir / "bin" / "game.exe").resolve(strict=False),
        )
        self.assertEqual(imported.proton_path, str(proton.launcher))
        self.assertEqual(imported.gpu_device, "")
        self.assertTrue(imported.dlss_upgrade)
        self.assertEqual(imported.arguments, "-dx12")

    def test_export_names_a_symlinked_proton_build(self):
        game = steam_game(self.tmp, 42, "Game")
        real_root = self.tmp / "real" / "GE-Proton9-20"
        real_root.mkdir(parents=True)
        (real_root / "proton").touch()
        tools = self.tmp / "compatibilitytools.d"
        tools.mkdir()
        (tools / "GE-Proton9-20").symlink_to(real_root, target_is_directory=True)
        launcher = tools / "GE-Proton9-20" / "proton"
        proton = ProtonInstallation(
            "GE-Proton9-20", launcher, tools / "GE-Proton9-20", "custom"
        )
        for saved in (str(launcher), str(real_root / "proton")):
            profile = LaunchProfile(
                "id", "P", game.key, saved, use_default_proton=False
            )
            document = export_profile(profile, game, [proton])
            self.assertEqual(document["proton_name"], "GE-Proton9-20")

    def test_missing_proton_falls_back_to_default_with_a_note(self):
        game = steam_game(self.tmp, 42, "Game")
        profile = LaunchProfile(
            "id", "P", game.key, "/missing/proton", use_default_proton=False
        )
        imported, notes = import_profile(export_profile(profile, game), game, set())
        self.assertTrue(imported.use_default_proton)
        self.assertEqual(imported.proton_path, "")
        self.assertTrue(notes)

    def test_rejects_other_files_and_invalid_values(self):
        game = steam_game(self.tmp, 42, "Game")
        with self.assertRaisesRegex(ValueError, "not a Proton Launcher"):
            import_profile({"format": "other"}, game, set())
        document = export_profile(LaunchProfile("id", "P", game.key), game)
        document["profile"]["dxvk_hud"] = "loud"
        with self.assertRaisesRegex(ValueError, "dxvk_hud"):
            import_profile(document, game, set())

    def test_install_relative_paths_cannot_escape(self):
        game = steam_game(self.tmp, 42, "Game")
        document = export_profile(LaunchProfile("id", "P", game.key), game)
        document["install_relative"] = {"executable": "../../../etc/passwd"}
        imported, _ = import_profile(document, game, set())
        self.assertEqual(imported.executable, "")


class PlaytimeTests(TempTest):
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
        with patch.object(SessionManager, "_detect_systemd", return_value=False):
            self.sessions = SessionManager()

    def write_record(self, session_id: str, **fields):
        record = {
            "id": session_id,
            "kind": SessionKind.PRIMARY.value,
            "game_key": "steam:x:42",
            "game_name": "Game",
            "prefix": "/tmp",
            "backend": "process-group",
            "phase": "running",
            "log_path": str(self.tmp / f"{session_id}.log"),
            **fields,
        }
        (self.sessions.records_dir / f"{session_id}.json").write_text(
            json.dumps(record)
        )

    def test_finished_primary_sessions_are_reported_once(self):
        self.write_record("a", started_at=100.0, ended_at=160.0)
        self.write_record("b", kind="followup", started_at=100.0, ended_at=200.0)
        self.write_record("c", phase="finished", started_at=10.0, ended_at=20.0)
        self.write_record(
            "d", phase="finished", started_at=1.0, ended_at=2.0, playtime_counted=True
        )
        self.assertEqual(self.sessions.active(), [])
        finished = {record.id: record for record in self.sessions.take_finished()}
        self.assertEqual(set(finished), {"a", "c"})
        self.assertEqual(finished["a"].ended_at - finished["a"].started_at, 60.0)
        for record in finished.values():
            self.sessions.mark_playtime_counted(record)
        self.assertEqual(self.sessions.take_finished(), [])
        restarted = SessionManager.__new__(SessionManager)
        with patch.object(SessionManager, "_detect_systemd", return_value=False):
            restarted.__init__()
        restarted.active()
        self.assertEqual(restarted.take_finished(), [])

    def test_missing_end_time_falls_back_to_the_log(self):
        log = self.tmp / "e.log"
        log.write_text("output")
        os.utime(log, (500.0, 500.0))
        self.write_record("e", started_at=400.0)
        self.sessions.active()
        [record] = self.sessions.take_finished()
        self.assertEqual(record.ended_at, 500.0)

    def test_worker_records_the_exit_time(self):
        from proton_launcher import session_worker

        record_path = self.sessions.records_dir / "w.json"
        record_path.write_text("{}")
        spec = {
            "program": sys.executable,
            "arguments": ["-c", "raise SystemExit(3)"],
            "environment": dict(os.environ),
            "working_directory": str(self.tmp),
        }
        before = time.time()
        code = session_worker._run_and_record_exit(spec, record_path)
        self.assertEqual(code, 3)
        self.assertGreaterEqual(json.loads(record_path.read_text())["ended_at"], before)

    def test_store_accumulates_playtime(self):
        store = ConfigStore(self.tmp / "config.json")
        store.record_playtime("k", 90, 1000.0)
        store.record_playtime("k", 30, 900.0)
        data = store.game_data("k")
        self.assertEqual(data["playtime_seconds"], 120.0)
        self.assertEqual(data["launch_count"], 2)
        self.assertEqual(data["last_played"], 1000.0)

    def test_validator_repairs_bad_library_metadata(self):
        config = default_config()
        config["settings"]["library_sort"] = "random"
        config["games"]["k"] = {
            "profiles": {},
            "playtime_seconds": "a lot",
            "favorite": "yes",
            "hidden": True,
        }
        report = ConfigValidator.validate(config)
        self.assertFalse(report.errors)
        repaired = report.repaired
        self.assertEqual(repaired["settings"]["library_sort"], "name")
        self.assertEqual(repaired["games"]["k"]["playtime_seconds"], 0)
        self.assertIs(repaired["games"]["k"]["favorite"], False)
        self.assertIs(repaired["games"]["k"]["hidden"], True)


class FollowupParentTests(TempTest):
    def test_followup_notices_a_finished_parent(self):
        from proton_launcher import session_worker

        records = self.tmp / "sessions"
        records.mkdir()
        followup = records / "f.json"
        followup.write_text(json.dumps({"parent_id": ""}))
        self.assertFalse(session_worker._parent_finished(followup))
        followup.write_text(json.dumps({"parent_id": "p"}))
        (records / "p.json").write_text(json.dumps({"phase": "running"}))
        self.assertFalse(session_worker._parent_finished(followup))
        (records / "p.json").write_text(json.dumps({"phase": "finished"}))
        self.assertTrue(session_worker._parent_finished(followup))
        (records / "p.json").unlink()
        self.assertTrue(session_worker._parent_finished(followup))


class SteamSandboxTests(TempTest):
    def test_classifies_roots(self):
        home = self.tmp
        self.assertEqual(steam_sandbox(home / ".local/share/Steam", home), "native")
        self.assertEqual(
            steam_sandbox(home / ".var/app/com.valvesoftware.Steam/data/Steam", home),
            "flatpak",
        )
        self.assertEqual(
            steam_sandbox(home / "snap/steam/common/.steam/root", home), "snap"
        )

    def test_pid_file_follows_the_sandbox(self):
        with patch("proton_launcher.steam_accounts.Path.home", return_value=self.tmp):
            flatpak = self.tmp / ".var/app/com.valvesoftware.Steam/data/Steam"
            self.assertEqual(
                default_pid_file(flatpak),
                self.tmp / ".var/app/com.valvesoftware.Steam/.steam/steam.pid",
            )
            self.assertEqual(default_pid_file(None), self.tmp / ".steam/steam.pid")

    def test_registry_path_follows_the_sandbox(self):
        with patch("proton_launcher.steam_accounts.Path.home", return_value=self.tmp):
            flatpak = self.tmp / ".var/app/com.valvesoftware.Steam/data/Steam"
            snap = self.tmp / "snap/steam/common/.steam/root"
            self.assertEqual(
                default_registry_path(flatpak),
                self.tmp / ".var/app/com.valvesoftware.Steam/.steam/registry.vdf",
            )
            self.assertEqual(
                default_registry_path(snap),
                self.tmp / "snap/steam/common/.steam/registry.vdf",
            )
            self.assertEqual(
                default_registry_path(self.tmp / ".local/share/Steam"),
                self.tmp / ".steam/registry.vdf",
            )
            self.assertEqual(default_registry_path(), self.tmp / ".steam/registry.vdf")

    def test_client_command_follows_the_sandbox(self):
        native = self.tmp / ".local/share/Steam"
        with patch("proton_launcher.steam_accounts.Path.home", return_value=self.tmp):
            self.assertEqual(
                steam_client_command(
                    self.tmp / ".var/app/com.valvesoftware.Steam/data/Steam"
                ),
                ["flatpak", "run", "com.valvesoftware.Steam"],
            )
            self.assertEqual(
                steam_client_command(self.tmp / "snap/steam/common/.steam/root"),
                ["snap", "run", "steam"],
            )
            with patch(
                "proton_launcher.steam_accounts.shutil.which",
                return_value="/usr/bin/steam",
            ):
                self.assertEqual(steam_client_command(native), ["/usr/bin/steam"])
            with patch(
                "proton_launcher.steam_accounts.shutil.which", return_value=None
            ):
                self.assertEqual(steam_client_command(native), ["steam"])
                native.mkdir(parents=True)
                (native / "steam.sh").touch()
                self.assertEqual(
                    steam_client_command(native), [str(native / "steam.sh")]
                )

    def test_flatpak_client_does_not_count_for_native_steam(self):
        proc = self.tmp / "proc"
        entry = proc / "12"
        entry.mkdir(parents=True)
        (entry / "stat").write_text("12 (steam) S 1")
        (entry / "comm").write_text("steam\n")
        (entry / "cgroup").write_text(
            "0::/user.slice/app-flatpak-com.valvesoftware.Steam-1234.scope\n"
        )
        native = self.tmp / ".local/share/Steam"
        flatpak = self.tmp / ".var/app/com.valvesoftware.Steam/data/Steam"
        missing = self.tmp / "steam.pid"
        with patch("proton_launcher.steam_accounts.Path.home", return_value=self.tmp):
            self.assertFalse(steam_is_running(native, proc_root=proc, pid_file=missing))
            self.assertTrue(steam_is_running(flatpak, proc_root=proc, pid_file=missing))


if __name__ == "__main__":
    unittest.main()


class ReviewRegressionTests(TempTest):
    """Scenarios from the code review of the feature batch."""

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

    def test_only_one_process_owns_the_instance_name(self):
        from proton_launcher.instance import InstanceLock

        first = InstanceLock("review-test")
        second = InstanceLock("review-test")
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_uncounted_finished_session_survives_a_restart(self):
        with patch.object(SessionManager, "_detect_systemd", return_value=False):
            sessions = SessionManager()
        (sessions.records_dir / "u.json").write_text(
            json.dumps(
                {
                    "id": "u",
                    "kind": "primary",
                    "game_key": "k",
                    "game_name": "Game",
                    "prefix": "/tmp",
                    "backend": "process-group",
                    "phase": "finished",
                    "started_at": 100.0,
                    "ended_at": 160.0,
                }
            )
        )
        with patch.object(SessionManager, "_detect_systemd", return_value=False):
            restarted = SessionManager()
        restarted.active()
        self.assertEqual([record.id for record in restarted.take_finished()], ["u"])

    def test_a_session_is_never_counted_twice(self):
        store = ConfigStore(self.tmp / "config.json")
        self.assertTrue(store.record_playtime("k", 60, 1000.0, "session-1"))
        self.assertFalse(store.record_playtime("k", 60, 1000.0, "session-1"))
        self.assertEqual(store.game_data("k")["playtime_seconds"], 60.0)
        store.save()
        reloaded = ConfigStore(self.tmp / "config.json")
        self.assertFalse(reloaded.record_playtime("k", 60, 1000.0, "session-1"))

    def test_infinite_playtime_is_repaired(self):
        config = default_config()
        config["games"]["k"] = {"profiles": {}, "playtime_seconds": float("inf")}
        report = ConfigValidator.validate(config)
        self.assertEqual(report.repaired["games"]["k"]["playtime_seconds"], 0)

    def test_followup_cancels_when_the_game_exits_during_the_delay(self):
        from proton_launcher import session_worker

        record = self.tmp / "f.json"
        record.write_text("{}")
        payload = {
            "watch": {
                "target": "Game.exe",
                "prefix": "",
                "session_id": "s",
                "baseline": [],
                "delay_seconds": 0.2,
            },
            "launch_spec": {},
        }
        with (
            patch.object(session_worker, "PARENT_CHECK_INTERVAL", 0.01),
            patch.object(session_worker, "find_matching_pids", return_value={5}),
            patch.object(
                session_worker, "_parent_finished", side_effect=[False, False, True]
            ),
            patch.object(session_worker, "_exec") as execute,
        ):
            session_worker._wait_and_exec(payload, record)
        execute.assert_not_called()

    def test_followup_starts_after_the_delay_while_the_game_runs(self):
        from proton_launcher import session_worker

        record = self.tmp / "f.json"
        record.write_text("{}")
        payload = {
            "watch": {
                "target": "Game.exe",
                "prefix": "",
                "session_id": "s",
                "baseline": [],
                "delay_seconds": 0.03,
            },
            "launch_spec": {"program": "x"},
        }
        with (
            patch.object(session_worker, "PARENT_CHECK_INTERVAL", 0.01),
            patch.object(session_worker, "find_matching_pids", return_value={5}),
            patch.object(session_worker, "_parent_finished", return_value=False),
            patch.object(session_worker, "_exec") as execute,
        ):
            session_worker._wait_and_exec(payload, record)
        execute.assert_called_once_with({"program": "x"})

    def test_one_of_several_nvidia_gpus_is_refused_without_device_select(self):
        from proton_launcher import gpus
        from proton_launcher.gpus import GpuDevice, gpu_environment

        first = GpuDevice("0000:01:00.0", "10de", "2684", "nvidia", "RTX A")
        second = GpuDevice("0000:02:00.0", "10de", "2782", "nvidia", "RTX B")
        with (
            tempfile.TemporaryDirectory() as empty,
            patch.object(gpus, "VULKAN_IMPLICIT_LAYER_DIRS", (Path(empty),)),
            self.assertRaisesRegex(ValueError, "several NVIDIA GPUs"),
        ):
            gpu_environment(second, [first, second])
        self.assertEqual(
            gpu_environment(first, [first])["__GLX_VENDOR_LIBRARY_NAME"], "nvidia"
        )
