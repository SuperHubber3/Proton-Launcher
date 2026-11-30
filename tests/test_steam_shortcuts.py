# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import io
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import vdf

from proton_launcher import steam_shortcuts
from proton_launcher.cli import refers_to
from proton_launcher.models import GameEntry, GameSource
from proton_launcher.steam import discover_games, parse_shortcuts
from proton_launcher.steam_shortcuts import (
    BACKUPS_KEPT,
    LAUNCHER_TAG,
    ShortcutError,
    SteamRunningError,
    SteamUser,
    add_or_update_shortcut,
    backups,
    build_spec,
    close_steam,
    compat_tool,
    is_launcher_shortcut,
    launcher_shortcuts,
    load_shortcuts,
    remove_shortcuts,
    rungameid,
    save_shortcuts,
    shortcut_app_id,
    steam_users,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
COMMAND = ["/opt/Proton Launcher/run.sh"]


def _never_running(_root: Path) -> bool:
    return False


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def _other_shortcut(app_id: int, name: str) -> dict:
    # A shortcut the user made in Steam, with a field this app does not know.
    return {
        "appid": app_id - 2**32 if app_id >= 2**31 else app_id,
        "AppName": name,
        "Exe": f'"/usr/bin/{name.lower()}"',
        "StartDir": '"/usr/bin/"',
        "icon": "",
        "ShortcutPath": "",
        "LaunchOptions": "--fullscreen",
        "IsHidden": 0,
        "AllowDesktopConfig": 1,
        "AllowOverlay": 1,
        "OpenVR": 0,
        "Devkit": 0,
        "DevkitGameID": "",
        "DevkitOverrideAppID": 0,
        "LastPlayTime": 1700000000,
        "FlatpakAppID": "",
        "SomeFutureField": "keep me",
        "tags": {"0": "Favorites"},
    }


class SteamShortcutTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.root = self.tmp / "Steam"
        (self.root / "steamapps").mkdir(parents=True)
        self.user = SteamUser(self.root, "1001", "Player", "player")
        self.other = SteamUser(self.root, "2002")
        self.user.config_dir.mkdir(parents=True)
        self.other.config_dir.mkdir(parents=True)
        self.existing = {
            "shortcuts": {
                "0": _other_shortcut(0x8ABCDEF1, "Emulator"),
                "1": _other_shortcut(0x8ABCDEF2, "Browser"),
            }
        }
        self.original_bytes = vdf.binary_dumps(self.existing)
        _write(self.user.shortcuts_path, self.original_bytes)
        self.other_bytes = vdf.binary_dumps(
            {"shortcuts": {"0": _other_shortcut(0x8ABCDEF3, "Other")}}
        )
        _write(self.other.shortcuts_path, self.other_bytes)
        self.spec = build_spec("Hades", "heroic-epic:Hades", "default", COMMAND)
        self.images = {
            "capsule": _write(self.tmp / "art" / "capsule.png", PNG),
            "header": _write(self.tmp / "art" / "header.jpg", JPEG),
            "icon": _write(self.tmp / "art" / "icon.png", PNG),
        }

    def tearDown(self):
        self.directory.cleanup()

    def add(self, spec=None, images=None):
        return add_or_update_shortcut(
            self.user,
            spec or self.spec,
            self.images if images is None else images,
            is_running=_never_running,
        )

    def entries(self, user=None) -> list[dict]:
        document = load_shortcuts((user or self.user).shortcuts_path)
        return list(document["shortcuts"].values())

    def test_app_id_matches_the_crc32_check_value(self):
        # CRC-32 of "123456789" is the standard check value 0xCBF43926.
        self.assertEqual(shortcut_app_id("12345", "6789"), 0xCBF43926)
        self.assertEqual(
            shortcut_app_id('"/bin/true"', "True"),
            zlib.crc32(b'"/bin/true"True') | 0x80000000,
        )
        self.assertEqual(rungameid(0xCBF43926), 0xCBF4392602000000)

    def test_spec_launch_options_and_quoting(self):
        spec = build_spec(
            "Game", "steam:/home/me/My Steam:42", "p1", ["/x/proton-launcher"]
        )
        self.assertEqual(spec.exe, "/x/proton-launcher")
        self.assertEqual(spec.start_dir, "/x")
        self.assertEqual(
            spec.launch_options, '--launch "steam:/home/me/My Steam:42" --profile p1'
        )
        python = build_spec(
            "Game", "custom:1", "default", ["/usr/bin/python3", "-m", "proton_launcher"]
        )
        self.assertEqual(
            python.launch_options,
            "-m proton_launcher --launch custom:1 --profile default",
        )

    def test_add_round_trip_keeps_other_entries_and_unknown_fields(self):
        result = self.add()
        self.assertTrue(result.created)
        entries = self.entries()
        self.assertEqual(entries[:2], list(self.existing["shortcuts"].values()))
        entry = entries[2]
        self.assertEqual(entry["AppName"], "Hades")
        self.assertEqual(entry["Exe"], '"/opt/Proton Launcher/run.sh"')
        self.assertEqual(
            entry["LaunchOptions"], "--launch heroic-epic:Hades --profile default"
        )
        self.assertIn(LAUNCHER_TAG, entry["tags"].values())
        expected_id = shortcut_app_id('"/opt/Proton Launcher/run.sh"', "Hades")
        self.assertEqual(result.app_id, expected_id)
        self.assertEqual(entry["appid"] & 0xFFFFFFFF, expected_id)
        self.assertLess(entry["appid"], 0)  # stored as a signed 32-bit value
        self.assertEqual(
            list(load_shortcuts(self.user.shortcuts_path)["shortcuts"]), ["0", "1", "2"]
        )
        # The other Steam user's file is untouched.
        self.assertEqual(self.other.shortcuts_path.read_bytes(), self.other_bytes)

    def test_unchanged_document_dumps_to_identical_bytes(self):
        document = load_shortcuts(self.user.shortcuts_path)
        self.assertEqual(vdf.binary_dumps(document), self.original_bytes)
        self.assertTrue(self.original_bytes.endswith(b"\x08\x08"))

    def test_grid_images_are_written_under_the_shortcut_id(self):
        result = self.add()
        grid = self.user.grid_dir
        app_id = result.app_id
        self.assertEqual((grid / f"{app_id}p.png").read_bytes(), PNG)
        self.assertEqual((grid / f"{app_id}.jpg").read_bytes(), JPEG)
        self.assertEqual((grid / f"{app_id}_icon.png").read_bytes(), PNG)
        self.assertFalse((grid / f"{app_id}_hero.png").exists())
        self.assertEqual(self.entries()[2]["icon"], str(grid / f"{app_id}_icon.png"))

    def test_adding_again_updates_instead_of_duplicating(self):
        first = self.add()
        renamed = build_spec("Hades II", "heroic-epic:Hades", "default", COMMAND)
        second = self.add(renamed, images={"header": self.images["capsule"]})
        self.assertFalse(second.created)
        self.assertEqual(second.app_id, first.app_id)  # Steam keeps its ID
        entries = self.entries()
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[2]["AppName"], "Hades II")
        # A header in another format replaces the old one.
        grid = self.user.grid_dir
        self.assertTrue((grid / f"{first.app_id}.png").is_file())
        self.assertFalse((grid / f"{first.app_id}.jpg").exists())
        # The icon set earlier stays.
        self.assertTrue(entries[2]["icon"].endswith("_icon.png"))
        # Another profile is a separate shortcut.
        modded = build_spec("Hades (Modded)", "heroic-epic:Hades", "p2", COMMAND)
        self.assertTrue(self.add(modded).created)
        self.assertEqual(len(self.entries()), 4)

    def test_update_finds_a_legacy_reference_to_the_same_game(self):
        legacy_spec = build_spec("Portal", "steam:400", "default", COMMAND)
        first = self.add(legacy_spec)
        full_key = f"steam:{self.root}:400"
        current = build_spec("Portal", full_key, "default", COMMAND)

        def same_game(reference: str) -> bool:
            return reference in {full_key, "steam:400"}

        second = add_or_update_shortcut(
            self.user, current, {}, is_running=_never_running, same_game=same_game
        )
        self.assertFalse(second.created)
        self.assertEqual(second.app_id, first.app_id)
        ours = [entry for entry in self.entries() if is_launcher_shortcut(entry)]
        self.assertEqual(len(ours), 1)
        self.assertEqual(
            steam_shortcuts._launch_arguments(ours[0]["LaunchOptions"]),
            (full_key, "default"),
        )
        # Without the hint only the exact reference matches, as before.
        other = build_spec("Portal 2", "steam:/elsewhere:400", "default", COMMAND)
        self.assertTrue(self.add(other).created)

    def test_exact_reference_wins_over_a_legacy_one(self):
        self.add(build_spec("Legacy", "steam:400", "default", COMMAND))
        full_key = f"steam:{self.root}:400"
        exact = self.add(build_spec("Exact", full_key, "default", COMMAND))
        result = add_or_update_shortcut(
            self.user,
            build_spec("Renamed", full_key, "default", COMMAND),
            {},
            is_running=_never_running,
            same_game=lambda reference: reference in {full_key, "steam:400"},
        )
        self.assertEqual(result.app_id, exact.app_id)
        names = [entry["AppName"] for entry in self.entries()]
        self.assertEqual(names[-2:], ["Legacy", "Renamed"])

    def test_references_to_a_game_in_two_steam_roots(self):
        first = GameEntry(GameSource.STEAM, 400, "Portal", self.root, self.root)
        other_root = self.tmp / "Other Steam"
        second = GameEntry(GameSource.STEAM, 400, "Portal", other_root, other_root)
        games = [first, second]
        # The full key names exactly one of them.
        self.assertTrue(refers_to(first.key, first, games))
        self.assertFalse(refers_to(first.key, second, games))
        # A short reference written before the second root appeared is
        # ambiguous now; it may be either, so updating either reuses it.
        self.assertTrue(refers_to("steam:400", first, games))
        self.assertTrue(refers_to("steam:400", second, games))
        self.assertTrue(refers_to("steam:400", first, [first]))
        self.assertFalse(refers_to("steam:401", first, games))
        self.assertFalse(refers_to("shortcut:400", first, games))
        # A full key whose Steam root moved still means the game when unique.
        self.assertTrue(refers_to("steam:/moved/Steam:400", first, [first]))
        custom = GameEntry(
            GameSource.CUSTOM, 7, "Tool", self.root, self.root, external_id="abc"
        )
        self.assertTrue(refers_to("custom:abc", custom, [custom]))
        self.assertFalse(refers_to("custom:other", custom, [custom]))

    def test_update_keeps_fields_steam_added(self):
        result = self.add()
        document = load_shortcuts(self.user.shortcuts_path)
        document["shortcuts"]["2"]["LastPlayTime"] = 1234
        document["shortcuts"]["2"]["OpenVR"] = 1
        _write(self.user.shortcuts_path, vdf.binary_dumps(document))
        self.add()
        entry = self.entries()[2]
        self.assertEqual(entry["LastPlayTime"], 1234)
        self.assertEqual(entry["OpenVR"], 1)
        self.assertEqual(entry["appid"] & 0xFFFFFFFF, result.app_id)

    def test_remove_only_touches_launcher_shortcuts(self):
        result = self.add()
        other_id = 0x8ABCDEF1
        self.assertEqual(
            [item.app_id for item in launcher_shortcuts(self.user)], [result.app_id]
        )
        self.assertEqual(remove_shortcuts(self.user, {other_id}, _never_running), [])
        removed = remove_shortcuts(self.user, {result.app_id, other_id}, _never_running)
        self.assertEqual([item.name for item in removed], ["Hades"])
        self.assertEqual(removed[0].reference, "heroic-epic:Hades")
        self.assertEqual(self.user.shortcuts_path.read_bytes(), self.original_bytes)
        self.assertEqual(list(self.user.grid_dir.iterdir()), [])

    def test_refuses_while_steam_runs(self):
        with self.assertRaises(SteamRunningError):
            add_or_update_shortcut(self.user, self.spec, {}, is_running=lambda _r: True)
        with self.assertRaises(SteamRunningError):
            remove_shortcuts(self.user, {1}, is_running=lambda _r: True)
        self.assertEqual(self.user.shortcuts_path.read_bytes(), self.original_bytes)
        self.assertFalse(self.user.grid_dir.exists())
        self.assertEqual(backups(self.user.shortcuts_path), [])

    def test_backups_are_kept_and_pruned(self):
        result = self.add()
        saved = backups(self.user.shortcuts_path)
        self.assertEqual(len(saved), 1)
        self.assertEqual(result.backup, saved[0])
        self.assertEqual(saved[0].read_bytes(), self.original_bytes)
        for index in range(BACKUPS_KEPT + 3):
            self.add(
                build_spec(f"Hades {index}", "heroic-epic:Hades", "default", COMMAND)
            )
        self.assertEqual(len(backups(self.user.shortcuts_path)), BACKUPS_KEPT)

    def test_new_file_for_a_user_without_shortcuts(self):
        self.user.shortcuts_path.unlink()
        result = self.add()
        self.assertIsNone(result.backup)
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.user.shortcuts_path.stat().st_mode & 0o777, 0o644)

    def test_failed_write_leaves_the_file_alone(self):
        with patch.object(
            steam_shortcuts.os, "replace", side_effect=OSError("disk full")
        ):
            with self.assertRaisesRegex(ShortcutError, "disk full"):
                self.add()
        self.assertEqual(self.user.shortcuts_path.read_bytes(), self.original_bytes)
        leftovers = [
            path.name
            for path in self.user.config_dir.iterdir()
            if path.name.startswith(".shortcuts.vdf.")
        ]
        self.assertEqual(leftovers, [])

    def test_bad_read_back_restores_the_backup(self):
        original_read = Path.read_bytes
        calls = {"count": 0}

        def corrupt(path: Path):
            data = original_read(path)
            if path == self.user.shortcuts_path:
                calls["count"] += 1
                if calls["count"] == 1:  # the verification read
                    return data[:-1]
            return data

        with patch.object(Path, "read_bytes", corrupt):
            with self.assertRaisesRegex(ShortcutError, "restored"):
                save_shortcuts(self.user.shortcuts_path, {"shortcuts": {}})
        self.assertEqual(self.user.shortcuts_path.read_bytes(), self.original_bytes)

    def test_malformed_file_is_not_overwritten(self):
        _write(self.user.shortcuts_path, b"\x00shortcuts\x00\x00broken")
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertEqual(
            self.user.shortcuts_path.read_bytes(), b"\x00shortcuts\x00\x00broken"
        )

    def test_launcher_shortcut_detection(self):
        self.assertTrue(is_launcher_shortcut({"tags": {"0": LAUNCHER_TAG}}))
        self.assertTrue(
            is_launcher_shortcut(
                {"exe": '"/usr/bin/proton-launcher"', "LaunchOptions": "--launch x"}
            )
        )
        self.assertTrue(
            is_launcher_shortcut(
                {
                    "Exe": '"/usr/bin/python3"',
                    "LaunchOptions": "-m proton_launcher --launch x",
                }
            )
        )
        self.assertFalse(is_launcher_shortcut(_other_shortcut(1, "Emulator")))
        self.assertFalse(
            is_launcher_shortcut(
                {"Exe": '"/games/run.sh"', "LaunchOptions": "--launch x"}
            )
        )

    def test_discovery_skips_launcher_shortcuts(self):
        self.add()
        games = parse_shortcuts(self.user.shortcuts_path, self.root, [self.root])
        self.assertEqual(sorted(game.name for game in games), ["Browser", "Emulator"])
        self.assertTrue(all(game.source == GameSource.SHORTCUT for game in games))
        by_name = {game.name: game for game in games}
        self.assertEqual(by_name["Browser"].shortcut_exe, "/usr/bin/browser")
        with patch(
            "proton_launcher.steam.discover_steam_roots", return_value=[self.root]
        ):
            found, issues = discover_games()
        self.assertEqual(issues, [])
        self.assertEqual(
            sorted(game.name for game in found), ["Browser", "Emulator", "Other"]
        )

    def test_forced_compatibility_tool_is_cleared(self):
        app_id = shortcut_app_id('"/opt/Proton Launcher/run.sh"', "Hades")
        config = self.root / "config" / "config.vdf"
        _write(
            config,
            vdf.dumps(
                {
                    "InstallConfigStore": {
                        "Software": {
                            "Valve": {
                                "Steam": {
                                    "CompatToolMapping": {
                                        "0": {
                                            "name": "proton_9",
                                            "config": "",
                                            "priority": "75",
                                        },
                                        str(app_id): {
                                            "name": "GE-Proton10-1",
                                            "config": "",
                                            "priority": "250",
                                        },
                                    }
                                }
                            }
                        }
                    }
                },
                pretty=True,
            ),
        )
        self.assertEqual(compat_tool(self.root, app_id), "GE-Proton10-1")
        result = self.add()
        self.assertEqual(result.cleared_compat_tool, "GE-Proton10-1")
        self.assertEqual(compat_tool(self.root, app_id), "")
        mapping = vdf.loads(config.read_text())["InstallConfigStore"]["Software"][
            "Valve"
        ]["Steam"]["CompatToolMapping"]
        self.assertEqual(list(mapping), ["0"])

    def test_no_compat_mapping_leaves_config_alone(self):
        config = _write(
            self.root / "config" / "config.vdf", '"InstallConfigStore"\n{\n}\n'
        )
        before = config.read_bytes()
        self.assertEqual(self.add().cleared_compat_tool, "")
        self.assertEqual(config.read_bytes(), before)

    def _compat_config(self, mapping_lines: str) -> str:
        return (
            '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n'
            '\t\t\t"Steam"\n\t\t\t{\n'
            "\t\t\t\t// Steam keeps repeated keys in some sections.\n"
            '\t\t\t\t"CDN"\n\t\t\t\t{\n'
            '\t\t\t\t\t"server"\t\t"a.example"\n'
            '\t\t\t\t\t"server"\t\t"b.example"\n'
            "\t\t\t\t}\n"
            '\t\t\t\t"CompatToolMapping"\n\t\t\t\t{\n'
            '\t\t\t\t\t"0"\n\t\t\t\t\t{\n\t\t\t\t\t\t"name"\t\t"proton_9"\n'
            "\t\t\t\t\t}\n"
            f"{mapping_lines}"
            "\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n"
        )

    def test_clearing_compat_tool_keeps_every_other_byte(self):
        app_id = shortcut_app_id('"/opt/Proton Launcher/run.sh"', "Hades")
        block = (
            f'\t\t\t\t\t"{app_id}"\n\t\t\t\t\t{{\n'
            '\t\t\t\t\t\t"name"\t\t"GE-Proton10-1"\n'
            '\t\t\t\t\t\t"config"\t\t""\n'
            '\t\t\t\t\t\t"priority"\t\t"250"\n'
            "\t\t\t\t\t}\n"
        )
        config = _write(self.root / "config" / "config.vdf", self._compat_config(block))
        before = config.read_bytes()
        self.assertEqual(self.add().cleared_compat_tool, "GE-Proton10-1")
        self.assertEqual(config.read_bytes(), self._compat_config("").encode("utf-8"))
        self.assertEqual(
            config.with_name("config.vdf.proton-launcher.bak").read_bytes(), before
        )
        self.assertEqual(compat_tool(self.root, app_id), "")

    def test_compat_edit_handles_crlf_bom_and_key_case(self):
        data = (
            b'\xef\xbb\xbf"InstallConfigStore"\r\n{\r\n"software"\r\n{\r\n'
            b'"VALVE"\r\n{\r\n"steam"\r\n{\r\n"compattoolmapping"\r\n{\r\n'
            b'"7"\r\n{\r\n"name" "GE"\r\n}\r\n"8"\r\n{\r\n"name" "p"\r\n}\r\n'
            b"}\r\n}\r\n}\r\n}\r\n}\r\n"
        )
        edited, removed = steam_shortcuts.remove_compat_entry(data, 7)
        self.assertEqual(removed, 1)
        self.assertEqual(edited, data.replace(b'"7"\r\n{\r\n"name" "GE"\r\n}\r\n', b""))

    def test_refuses_compat_edit_it_cannot_prove_lossless(self):
        app_id = shortcut_app_id('"/opt/Proton Launcher/run.sh"', "Hades")
        # Steam's parser ignores a third token on a line; the token view does
        # not, so the two disagree and the file must be left alone.
        block = (
            '\t\t\t\t\t"note"\t\t"1"\t\t"stray"\n'
            f'\t\t\t\t\t"{app_id}"\n\t\t\t\t\t{{\n'
            '\t\t\t\t\t\t"name"\t\t"GE-Proton10-1"\n'
            "\t\t\t\t\t}\n"
        )
        config = _write(self.root / "config" / "config.vdf", self._compat_config(block))
        before = config.read_bytes()
        self.assertEqual(compat_tool(self.root, app_id), "GE-Proton10-1")
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse(config.with_name("config.vdf.proton-launcher.bak").exists())

    def test_steam_users_and_names(self):
        _write(
            self.root / "config" / "loginusers.vdf",
            vdf.dumps(
                {
                    "users": {
                        str(76561197960265728 + 1001): {
                            "AccountName": "player",
                            "PersonaName": "Player One",
                        }
                    }
                }
            ),
        )
        (self.root / "userdata" / "0" / "config").mkdir(parents=True)
        (self.root / "userdata" / "ac").mkdir(parents=True)
        users = steam_users(self.root)
        self.assertEqual([user.account_id for user in users], ["1001", "2002"])
        self.assertEqual(users[0].label, "Player One (player)")
        self.assertEqual(users[1].label, "Account 2002")

    def test_close_steam_waits_for_exit(self):
        states = iter([True, True, True, False, False])
        with patch.object(steam_shortcuts.subprocess, "Popen") as popen:
            popen.return_value.poll.return_value = 0
            closed = close_steam(
                self.root,
                ["steam"],
                timeout=5,
                is_running=lambda _root: next(states),
                sleep=lambda _seconds: None,
            )
        self.assertTrue(closed)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], ["steam", "-shutdown"])

    def test_launcher_command_prefers_the_console_script(self):
        bin_dir = self.tmp / "venv" / "bin"
        script = _write(bin_dir / "proton-launcher", "#!/bin/sh\n")
        with patch.object(steam_shortcuts.sys, "executable", str(bin_dir / "python")):
            script.chmod(0o755)
            self.assertEqual(steam_shortcuts.launcher_command(), [str(script)])
            script.chmod(0o644)
            with patch.object(
                steam_shortcuts.resources,
                "launcher_command",
                return_value=["/x/run.sh"],
            ):
                self.assertEqual(steam_shortcuts.launcher_command(), ["/x/run.sh"])

    def test_load_accepts_empty_and_missing_files(self):
        self.user.shortcuts_path.write_bytes(b"")
        self.assertEqual(load_shortcuts(self.user.shortcuts_path), {"shortcuts": {}})
        self.assertEqual(load_shortcuts(self.tmp / "missing.vdf"), {"shortcuts": {}})
        self.assertEqual(
            vdf.binary_load(io.BytesIO(vdf.binary_dumps({"shortcuts": {}}))),
            {"shortcuts": {}},
        )


if __name__ == "__main__":
    unittest.main()
