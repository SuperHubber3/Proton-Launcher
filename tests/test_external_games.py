# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher.artwork import game_artwork
from proton_launcher.cli import resolve_game, short_reference
from proton_launcher.external_games import (
    check_custom_game,
    custom_games,
    discover_external_games,
    discover_launcher_games,
    external_app_id,
    launcher_locations,
    managed_prefix,
    managed_prefix_root,
    new_custom_game,
    parse_bottles,
    parse_heroic,
    parse_lutris,
)
from proton_launcher.models import GameEntry, GameSource, LaunchProfile
from proton_launcher.profiles import ConfigValidator, default_config, default_settings
from proton_launcher.protondb import protondb_app_id
from proton_launcher.runner import build_launch_spec, build_steam_launch_spec
from proton_launcher.simple_yaml import YamlError, loads


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, value) -> Path:
    return _touch(path, json.dumps(value))


class TemporaryHome(unittest.TestCase):
    """Every test runs with HOME and the XDG folders inside a temp directory."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            },
        )
        self.environment.start()
        self.steam = self.home / "Steam"
        self.prefixes = managed_prefix_root()

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()


def make_heroic(root: Path, games: Path) -> None:
    """A synthetic Heroic config folder with one Epic, GOG and Amazon game."""
    epic = _touch(games / "Hades" / "x64" / "Hades.exe")
    _write_json(
        root / "legendaryConfig" / "legendary" / "installed.json",
        {
            "Hades": {
                "app_name": "Hades",
                "title": "Hades",
                "install_path": str(games / "Hades"),
                "executable": "x64/Hades.exe",
                "launch_parameters": "-dx11",
                "platform": "Windows",
                "is_dlc": False,
            },
            "HadesDLC": {
                "app_name": "HadesDLC",
                "title": "Hades DLC",
                "install_path": str(games / "Hades"),
                "executable": "x64/Hades.exe",
                "platform": "Windows",
                "is_dlc": True,
            },
            "MacOnly": {
                "app_name": "MacOnly",
                "title": "Mac game",
                "install_path": str(games / "Hades"),
                "executable": "x64/Hades.exe",
                "platform": "Mac",
            },
            "Uninstalled": {
                "app_name": "Uninstalled",
                "title": "Missing files",
                "install_path": str(games / "Gone"),
                "executable": "Gone.exe",
                "platform": "Windows",
            },
        },
    )
    assert epic.is_file()
    _write_json(
        root / "GamesConfig" / "Hades.json",
        {
            "Hades": {
                "winePrefix": "~/Games/Heroic/Prefixes/default/Hades",
                "wineVersion": {"type": "proton", "name": "Proton - GE-Proton"},
                "launcherArgs": "--skip-intro",
            },
            "version": "v0",
            "explicit": True,
        },
    )
    # GOG: the executable's case differs from goggame-*.info, as on Windows.
    _touch(games / "Witcher" / "Bin" / "Witcher.exe")
    _touch(games / "Witcher" / "launcher.exe")
    _write_json(
        games / "Witcher" / "goggame-1207658924.info",
        {
            "gameId": "1207658924",
            "name": "The Witcher",
            "playTasks": [
                {"category": "launcher", "path": "launcher.exe", "type": "FileTask"},
                {
                    "category": "game",
                    "isPrimary": True,
                    "path": "bin\\witcher.exe",
                    "workingDir": "bin",
                    "arguments": "-nointro",
                    "type": "FileTask",
                },
            ],
        },
    )
    _write_json(
        root / "gog_store" / "installed.json",
        {
            "installed": [
                {
                    "appName": "1207658924",
                    "platform": "windows",
                    "install_path": str(games / "Witcher"),
                    "executable": "",
                    "is_dlc": False,
                },
                {
                    "appName": "1111",
                    "platform": "linux",
                    "install_path": str(games / "Witcher"),
                    "is_dlc": False,
                },
            ]
        },
    )
    _write_json(
        root / "GamesConfig" / "1207658924.json",
        {
            "1207658924": {
                "winePrefix": str(games / "Prefixes" / "witcher"),
                "wineVersion": {"type": "wine", "name": "Wine - 9.0"},
            }
        },
    )
    _touch(games / "Amazon Game" / "Game.exe")
    _write_json(
        games / "Amazon Game" / "fuel.json",
        {"Main": {"Command": "Game.exe", "Args": ["-a", "b c"]}, "PostInstall": []},
    )
    _write_json(
        root / "nile_config" / "nile" / "installed.json",
        [{"id": "amzn1.adg.product.1234", "path": str(games / "Amazon Game")}],
    )
    _write_json(
        root / "nile_config" / "nile" / "library.json",
        [{"product": {"id": "amzn1.adg.product.1234", "title": "Amazon Game"}}],
    )


LUTRIS_COLUMNS = (
    "id INTEGER PRIMARY KEY, name TEXT, sortname TEXT, slug TEXT, "
    "installer_slug TEXT, parent_slug TEXT, platform TEXT, runner TEXT, "
    "executable TEXT, directory TEXT, updated DATETIME, lastplayed INTEGER, "
    "installed INTEGER, installed_at INTEGER, year INTEGER, configpath TEXT, "
    "has_custom_banner INTEGER, has_custom_icon INTEGER, "
    "has_custom_coverart_big INTEGER, playtime REAL, service TEXT, "
    "service_id TEXT, discord_id TEXT"
)


def make_lutris(data: Path, config: Path, games: Path) -> None:
    """A synthetic Lutris database and game configs, as Lutris 0.5 writes them."""
    data.mkdir(parents=True, exist_ok=True)
    rows = [
        # name, slug, runner, directory, installed, configpath
        ("Game One", "game-one", "wine", str(games / "one"), 1, "game-one-1700"),
        ("Native", "native", "linux", str(games / "native"), 1, "native-1700"),
        ("Missing", "missing", "wine", str(games / "missing"), 1, "missing-1700"),
        ("Removed", "removed", "wine", str(games / "one"), 0, "removed-1700"),
        ("Broken", "broken", "wine", str(games / "one"), 1, "broken-1700"),
        ("Relative", "relative", "wine", str(games / "rel"), 1, "relative-1700"),
    ]
    with sqlite3.connect(data / "pga.db") as connection:
        connection.execute(f"CREATE TABLE games ({LUTRIS_COLUMNS})")
        connection.executemany(
            "INSERT INTO games (name, slug, runner, directory, installed, "
            "configpath) VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
    connection.close()
    executable = _touch(games / "one" / "drive_c" / "Game One" / "game.exe")
    _touch(
        config / "games" / "game-one-1700.yml",
        "game:\n"
        "  args: -windowed\n"
        f"  exe: {executable}\n"
        f"  prefix: {games / 'one'}\n"
        f"  working_dir: {executable.parent}\n"
        "system:\n"
        "  env:\n"
        "    DXVK_HUD: fps\n"
        "wine:\n"
        "  version: wine-ge-8-26-x86_64\n",
    )
    _touch(games / "native" / "run.sh")
    _touch(
        config / "games" / "native-1700.yml",
        f"game:\n  exe: {games / 'native' / 'run.sh'}\n",
    )
    _touch(
        config / "games" / "missing-1700.yml",
        f"game:\n  exe: {games / 'missing' / 'gone.exe'}\n",
    )
    _touch(config / "games" / "broken-1700.yml", "game:\n  exe: 'unterminated\n")
    _touch(games / "rel" / "Bin" / "Rel.exe")
    _touch(config / "games" / "relative-1700.yml", "game:\n  exe: bin/rel.exe\n")


def make_bottles(data: Path, name: str = "Gaming") -> Path:
    """A synthetic Bottles data folder; returns the bottle folder."""
    bottle = data / "bottles" / name
    program = _touch(bottle / "drive_c" / "Games" / "Game" / "Game.exe")
    _touch(bottle / "drive_c" / "Program Files" / "Tool" / "tool.exe")
    _touch(
        bottle / "bottle.yml",
        "Arch: win64\n"
        "Custom_Path: false\n"
        "DLL_Overrides: {}\n"
        "Environment: Gaming\n"
        "External_Programs:\n"
        "  0b5a6c1e-7f43-4f7b-9d1c-1d2f5f7a9b10:\n"
        "    arguments: -fullscreen\n"
        "    executable: Game.exe\n"
        f"    folder: {program.parent}\n"
        "    id: 0b5a6c1e-7f43-4f7b-9d1c-1d2f5f7a9b10\n"
        "    name: My Bottled Game\n"
        f"    path: {program}\n"
        "  1c6b7d2f-8a54-4a8c-8e2d-2e3a6a8b0c21:\n"
        "    executable: tool.exe\n"
        "    id: 1c6b7d2f-8a54-4a8c-8e2d-2e3a6a8b0c21\n"
        "    name: Tool\n"
        "    path: C:\\Program Files\\Tool\\tool.exe\n"
        "  2d7c8e30-9b65-4b9d-9f3e-3f4b7b9c1d32:\n"
        "    executable: hidden.exe\n"
        "    name: Hidden\n"
        f"    path: {program}\n"
        "    removed: true\n"
        "  3e8d9f41-ac76-4cae-a04f-405c8cad2e43:\n"
        "    executable: gone.exe\n"
        "    name: Gone\n"
        f"    path: {bottle / 'drive_c' / 'gone.exe'}\n"
        "Installed_Dependencies:\n"
        "- vcredist2019\n"
        "Name: Gaming\n"
        "Path: Gaming\n"
        "Runner: soda-9.0-1\n",
    )
    return bottle


class HeroicTests(TemporaryHome):
    def test_reads_epic_gog_and_amazon_windows_games(self):
        root = self.home / ".config" / "heroic"
        make_heroic(root, self.home / "Games")
        games, issues = parse_heroic(root, self.steam, self.prefixes)
        self.assertEqual(issues, [])
        by_key = {game.key: game for game in games}
        self.assertEqual(
            set(by_key),
            {
                "heroic-epic:Hades",
                "heroic-gog:1207658924",
                "heroic-amazon:amzn1.adg.product.1234",
            },
        )
        epic = by_key["heroic-epic:Hades"]
        self.assertEqual(epic.source, GameSource.HEROIC_EPIC)
        self.assertEqual(epic.label, "Hades (Heroic · Epic)")
        self.assertEqual(
            epic.default_executable,
            str(self.home / "Games" / "Hades" / "x64" / "Hades.exe"),
        )
        self.assertEqual(epic.default_arguments, "-dx11 --skip-intro")
        # Heroic runs it with Proton, so its prefix already has pfx/.
        self.assertEqual(
            epic.default_prefix,
            self.home / "Games" / "Heroic" / "Prefixes" / "default" / "Hades",
        )
        gog = by_key["heroic-gog:1207658924"]
        self.assertEqual(gog.name, "The Witcher")
        self.assertEqual(gog.label, "The Witcher (Heroic · GOG)")
        self.assertEqual(
            gog.default_executable,
            str(self.home / "Games" / "Witcher" / "Bin" / "Witcher.exe"),
        )
        self.assertEqual(gog.default_arguments, "-nointro")
        self.assertEqual(
            gog.shortcut_start_dir, str(self.home / "Games" / "Witcher" / "Bin")
        )
        # A plain Wine prefix from Heroic is not reused.
        self.assertEqual(gog.default_prefix, managed_prefix(self.prefixes, gog.key))
        amazon = by_key["heroic-amazon:amzn1.adg.product.1234"]
        self.assertEqual(amazon.name, "Amazon Game")
        self.assertEqual(amazon.default_arguments, "-a 'b c'")
        self.assertEqual(amazon.install_dir, self.home / "Games" / "Amazon Game")

    def test_target_exe_override_wins(self):
        root = self.home / ".config" / "heroic"
        make_heroic(root, self.home / "Games")
        other = _touch(self.home / "Games" / "Hades" / "Other.exe")
        settings = json.loads((root / "GamesConfig" / "Hades.json").read_text())
        settings["Hades"]["targetExe"] = str(other)
        _write_json(root / "GamesConfig" / "Hades.json", settings)
        games, _issues = parse_heroic(root, self.steam, self.prefixes)
        epic = next(game for game in games if game.external_id == "Hades")
        self.assertEqual(epic.default_executable, str(other))

    def test_malformed_files_become_issues(self):
        root = self.home / ".config" / "heroic"
        make_heroic(root, self.home / "Games")
        _touch(root / "legendaryConfig" / "legendary" / "installed.json", "{not json")
        _touch(root / "GamesConfig" / "1207658924.json", "[1, 2")
        _touch(root / "nile_config" / "nile" / "installed.json", '{"id": 1}')
        games, issues = parse_heroic(root, self.steam, self.prefixes)
        self.assertEqual([game.key for game in games], ["heroic-gog:1207658924"])
        # Without readable settings the GOG game gets a prefix of its own.
        self.assertEqual(
            games[0].default_prefix, managed_prefix(self.prefixes, games[0].key)
        )
        self.assertEqual(
            {issue.path.name for issue in issues},
            {"installed.json", "1207658924.json"},
        )
        self.assertEqual(len(issues), 3)

    def test_malformed_gog_metadata_is_an_issue(self):
        root = self.home / ".config" / "heroic"
        make_heroic(root, self.home / "Games")
        _touch(self.home / "Games" / "Witcher" / "goggame-1207658924.info", "{")
        games, issues = parse_heroic(root, self.steam, self.prefixes)
        self.assertNotIn("heroic-gog:1207658924", {game.key for game in games})
        self.assertEqual(len(issues), 1)
        self.assertIn("GOG game metadata", issues[0].message)

    def test_flatpak_heroic_is_found_and_keeps_keys(self):
        flatpak = self.home / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config"
        make_heroic(flatpak / "heroic", self.home / "Games")
        games, issues = discover_launcher_games(launcher_locations(), self.steam)
        self.assertEqual(issues, [])
        native, _ = parse_heroic(flatpak / "heroic", self.steam, self.prefixes)
        self.assertEqual(
            sorted(game.key for game in games), sorted(game.key for game in native)
        )
        # Both installations list the same games once.
        make_heroic(self.home / ".config" / "heroic", self.home / "Games")
        both, _ = discover_launcher_games(launcher_locations(), self.steam)
        self.assertEqual(len(both), 3)


class LutrisTests(TemporaryHome):
    def test_reads_wine_games_and_skips_others(self):
        data = self.home / ".local" / "share" / "lutris"
        config = self.home / ".config" / "lutris"
        make_lutris(data, config, self.home / "Games")
        games, issues = parse_lutris(data, config, self.steam, self.prefixes)
        self.assertEqual(
            [game.key for game in games],
            ["lutris:game-one-1700", "lutris:relative-1700"],
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].path.name, "broken-1700.yml")
        one = games[0]
        self.assertEqual(one.label, "Game One (Lutris)")
        self.assertEqual(one.default_arguments, "-windowed")
        self.assertEqual(
            one.shortcut_start_dir,
            str(self.home / "Games" / "one" / "drive_c" / "Game One"),
        )
        # The Lutris prefix is a plain Wine prefix; Proton gets its own.
        self.assertEqual(one.default_prefix, managed_prefix(self.prefixes, one.key))
        self.assertTrue(
            str(one.default_prefix).startswith(
                str(self.home / ".local" / "share" / "proton-launcher" / "prefixes")
            )
        )
        relative = games[1]
        self.assertEqual(
            relative.default_executable,
            str(self.home / "Games" / "rel" / "Bin" / "Rel.exe"),
        )

    def test_game_configs_in_data_folder_and_flatpak(self):
        flatpak = self.home / ".var" / "app" / "net.lutris.Lutris"
        # Without ~/.config/lutris, Lutris keeps game configs in its data folder.
        make_lutris(flatpak / "data" / "lutris", flatpak / "data" / "lutris", self.home)
        games, issues = discover_launcher_games(launcher_locations(), self.steam)
        self.assertEqual(
            [game.key for game in games],
            ["lutris:game-one-1700", "lutris:relative-1700"],
        )
        self.assertEqual(len(issues), 1)

    def test_malformed_database_is_an_issue(self):
        data = self.home / ".local" / "share" / "lutris"
        _touch(data / "pga.db", "this is not a database")
        games, issues = parse_lutris(
            data, self.home / ".config" / "lutris", self.steam, self.prefixes
        )
        self.assertEqual(games, [])
        self.assertEqual(len(issues), 1)
        self.assertIn("Lutris", issues[0].message)

    def test_database_is_not_modified(self):
        data = self.home / ".local" / "share" / "lutris"
        config = self.home / ".config" / "lutris"
        make_lutris(data, config, self.home / "Games")
        before = (data / "pga.db").read_bytes()
        parse_lutris(data, config, self.steam, self.prefixes)
        self.assertEqual((data / "pga.db").read_bytes(), before)
        self.assertEqual(sorted(path.name for path in data.iterdir()), ["pga.db"])


class BottlesTests(TemporaryHome):
    def test_reads_programs(self):
        data = self.home / ".local" / "share" / "bottles"
        bottle = make_bottles(data)
        games, issues = parse_bottles(data, self.steam, self.prefixes)
        self.assertEqual(issues, [])
        self.assertEqual(
            [(game.key, game.name) for game in games],
            [
                (
                    "bottles:Gaming:0b5a6c1e-7f43-4f7b-9d1c-1d2f5f7a9b10",
                    "My Bottled Game",
                ),
                ("bottles:Gaming:1c6b7d2f-8a54-4a8c-8e2d-2e3a6a8b0c21", "Tool"),
            ],
        )
        game, tool = games
        self.assertEqual(game.label, "My Bottled Game (Bottles)")
        self.assertEqual(game.default_arguments, "-fullscreen")
        self.assertEqual(
            tool.default_executable,
            str(bottle / "drive_c" / "Program Files" / "Tool" / "tool.exe"),
        )
        self.assertEqual(game.default_prefix, managed_prefix(self.prefixes, game.key))
        self.assertNotEqual(game.default_prefix, bottle)

    def test_flatpak_and_custom_bottles_folder(self):
        flatpak = (
            self.home / ".var" / "app" / "com.usebottles.bottles" / "data" / "bottles"
        )
        make_bottles(flatpak)
        elsewhere = self.home / "Bottles"
        make_bottles(elsewhere, "Work")
        _touch(flatpak / "data.yml", f"custom_bottles_path: {elsewhere / 'bottles'}\n")
        games, issues = discover_launcher_games(launcher_locations(), self.steam)
        self.assertEqual(issues, [])
        self.assertEqual(
            sorted({game.key.split(":")[1] for game in games}), ["Gaming", "Work"]
        )
        self.assertEqual(len(games), 4)

    def test_malformed_bottle_is_an_issue(self):
        data = self.home / ".local" / "share" / "bottles"
        make_bottles(data)
        _touch(data / "bottles" / "Broken" / "bottle.yml", "Name: [unclosed\n")
        _touch(data / "bottles" / "Tabbed" / "bottle.yml", "a:\n\tb: 1\n")
        games, issues = parse_bottles(data, self.steam, self.prefixes)
        self.assertEqual(len(games), 2)
        self.assertEqual(
            sorted(issue.path.parent.name for issue in issues), ["Broken", "Tabbed"]
        )


class KeyTests(TemporaryHome):
    def test_keys_are_stable_and_unique(self):
        root = self.home / ".config" / "heroic"
        make_heroic(root, self.home / "Games")
        first, _ = parse_heroic(root, self.steam, self.prefixes)
        again, _ = parse_heroic(root, self.home / "Other Steam", self.prefixes)
        self.assertEqual(
            [(game.key, game.app_id) for game in first],
            [(game.key, game.app_id) for game in again],
        )
        # Moving the install folder keeps the key (and so the profiles).
        moved = self.home / "Moved"
        (self.home / "Games" / "Hades").rename(moved)
        installed = root / "legendaryConfig" / "legendary" / "installed.json"
        document = json.loads(installed.read_text())
        document["Hades"]["install_path"] = str(moved)
        _write_json(installed, document)
        after_move, _ = parse_heroic(root, self.steam, self.prefixes)
        self.assertIn("heroic-epic:Hades", {game.key for game in after_move})

        keys = {f"{source.value}:abc" for source in GameSource}
        self.assertEqual(len(keys), len(GameSource))
        for key in keys:
            app_id = external_app_id(key)
            self.assertEqual(app_id, external_app_id(key))
            self.assertGreaterEqual(app_id, 0x80000000)
            self.assertLess(app_id, 0x100000000)

    def test_key_is_not_tied_to_steam(self):
        game = GameEntry(
            GameSource.LUTRIS,
            external_app_id("lutris:x"),
            "X",
            self.steam,
            self.steam,
            external_id="x",
        )
        self.assertEqual(game.key, "lutris:x")
        game.steam_root = self.home / "Elsewhere"
        self.assertEqual(game.key, "lutris:x")
        steam_game = GameEntry(GameSource.STEAM, 10, "S", self.steam, self.steam)
        self.assertEqual(steam_game.key, f"steam:{self.steam}:10")
        self.assertEqual(
            steam_game.default_prefix, self.steam / "steamapps" / "compatdata" / "10"
        )

    def test_managed_prefix_is_per_game(self):
        first = managed_prefix(self.prefixes, "lutris:a")
        self.assertEqual(first, managed_prefix(self.prefixes, "lutris:a"))
        self.assertNotEqual(first, managed_prefix(self.prefixes, "lutris:b"))
        self.assertEqual(first.parent, self.prefixes)
        self.assertTrue(first.name.startswith("lutris-a-"))

    def test_locations_follow_xdg_and_home(self):
        locations = launcher_locations({"HOME": "/home/u"})
        self.assertEqual(
            locations.heroic,
            (
                Path("/home/u/.config/heroic"),
                Path("/home/u/.var/app/com.heroicgameslauncher.hgl/config/heroic"),
            ),
        )
        self.assertEqual(
            locations.managed_prefixes,
            Path("/home/u/.local/share/proton-launcher/prefixes"),
        )
        custom = launcher_locations(
            {"HOME": "/home/u", "XDG_DATA_HOME": "/data", "XDG_CONFIG_HOME": "/cfg"}
        )
        self.assertEqual(custom.lutris[0], (Path("/data/lutris"), Path("/cfg/lutris")))
        self.assertEqual(custom.bottles[0], Path("/data/bottles"))


class CustomGameTests(TemporaryHome):
    def test_records_become_entries(self):
        exe = _touch(self.home / "Game" / "Game.exe")
        record = new_custom_game(" My Game ", str(exe))
        explicit = {**new_custom_game("Other", str(exe)), "prefix": "~/compat"}
        games = custom_games([record, explicit, "junk"], self.steam, self.prefixes)
        self.assertEqual(len(games), 2)
        self.assertEqual(games[0].key, f"custom:{record['id']}")
        self.assertEqual(games[0].label, "My Game (Custom)")
        self.assertEqual(
            games[0].default_prefix, managed_prefix(self.prefixes, games[0].key)
        )
        self.assertEqual(games[1].default_prefix, self.home / "compat")
        # A missing executable stays listed so the game can be removed.
        exe.unlink()
        self.assertEqual(len(custom_games([record], self.steam, self.prefixes)), 1)

    def test_check_custom_game(self):
        exe = _touch(self.home / "Game" / "Game.EXE")
        self.assertEqual(check_custom_game(" Game ", str(exe)), ("Game", str(exe), ""))
        compat = self.home / "compat"
        self.assertEqual(
            check_custom_game("Game", str(exe), str(compat))[2], str(compat)
        )
        with self.assertRaisesRegex(ValueError, "name"):
            check_custom_game(" ", str(exe))
        with self.assertRaisesRegex(ValueError, "does not exist"):
            check_custom_game("Game", str(self.home / "nope.exe"))
        script = _touch(self.home / "Game" / "run.sh")
        with self.assertRaisesRegex(ValueError, ".exe"):
            check_custom_game("Game", str(script))
        wine_prefix = self.home / "wineprefix"
        _touch(wine_prefix / "system.reg")
        with self.assertRaisesRegex(ValueError, "plain Wine prefix"):
            check_custom_game("Game", str(exe), str(wine_prefix))

    def test_discover_external_games_combines_sources(self):
        exe = _touch(self.home / "Game" / "Game.exe")
        make_bottles(self.home / ".local" / "share" / "bottles")
        settings = {"custom_games": [new_custom_game("Mine", str(exe))]}
        games, issues = discover_external_games(settings, [])
        self.assertEqual(issues, [])
        self.assertEqual(
            [game.source for game in games],
            [GameSource.CUSTOM, GameSource.BOTTLES, GameSource.BOTTLES],
        )
        # Without a Steam root, Proton still gets the default client path.
        self.assertEqual(games[0].steam_root, self.home / ".local" / "share" / "Steam")


class ValidatorTests(unittest.TestCase):
    def test_default_and_validation(self):
        self.assertEqual(default_settings()["custom_games"], [])
        config = default_config()
        record = new_custom_game("Game", "/games/game.exe")
        config["settings"]["custom_games"] = [record, dict(record)]
        report = ConfigValidator.validate(config)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.repaired["settings"]["custom_games"], [record])

        config["settings"]["custom_games"] = [{"id": "x", "name": 1}]
        report = ConfigValidator.validate(config)
        self.assertEqual(
            [issue.path for issue in report.errors], ["$.settings.custom_games"]
        )
        config["settings"]["custom_games"] = "nope"
        self.assertTrue(ConfigValidator.validate(config).errors)

        del config["settings"]["custom_games"]
        report = ConfigValidator.validate(config)
        self.assertEqual(report.repaired["settings"]["custom_games"], [])


class LaunchTests(TemporaryHome):
    def setUp(self):
        super().setUp()
        self.proton = _touch(self.home / "Proton" / "proton")
        self.exe = _touch(self.home / "Games" / "Game" / "Game.exe")

    def _profile(self, game: GameEntry, **values) -> LaunchProfile:
        return LaunchProfile(
            "default",
            "Default",
            game.key,
            proton_path=str(self.proton),
            executable=game.default_executable or game.shortcut_exe,
            arguments=game.default_arguments,
            **values,
        )

    def test_launch_spec_matches_a_shortcut_with_an_executable(self):
        game = custom_games(
            [new_custom_game("Game", str(self.exe))], self.steam, self.prefixes
        )[0]
        shortcut = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Game",
            self.steam,
            self.steam,
            shortcut_exe=str(self.exe),
        )
        spec = build_launch_spec(game, self._profile(game))
        reference = build_launch_spec(shortcut, self._profile(shortcut))
        self.assertEqual(spec.program, reference.program)
        self.assertEqual(spec.arguments, ["run", str(self.exe)])
        self.assertEqual(spec.arguments, reference.arguments)
        self.assertEqual(spec.working_directory, str(self.exe.parent))
        self.assertEqual(spec.working_directory, reference.working_directory)
        self.assertEqual(
            spec.environment["STEAM_COMPAT_DATA_PATH"], str(game.default_prefix)
        )
        self.assertTrue(
            spec.environment["STEAM_COMPAT_DATA_PATH"].startswith(str(self.prefixes))
        )
        self.assertEqual(
            spec.environment["STEAM_COMPAT_CLIENT_INSTALL_PATH"], str(self.steam)
        )
        self.assertNotIn("SteamAppId", spec.environment)

    def test_launch_spec_uses_heroic_proton_prefix_and_arguments(self):
        make_heroic(self.home / ".config" / "heroic", self.home / "Games")
        games, _ = parse_heroic(
            self.home / ".config" / "heroic", self.steam, self.prefixes
        )
        epic = next(game for game in games if game.source == GameSource.HEROIC_EPIC)
        spec = build_launch_spec(epic, self._profile(epic))
        self.assertEqual(
            spec.arguments,
            ["run", epic.default_executable, "-dx11", "--skip-intro"],
        )
        self.assertEqual(
            spec.environment["STEAM_COMPAT_DATA_PATH"],
            str(self.home / "Games" / "Heroic" / "Prefixes" / "default" / "Hades"),
        )

    def test_steam_only_features_are_refused(self):
        game = custom_games(
            [new_custom_game("Game", str(self.exe))], self.steam, self.prefixes
        )[0]
        with self.assertRaisesRegex(ValueError, "not in Steam"):
            build_steam_launch_spec(game, self._profile(game))
        with self.assertRaisesRegex(ValueError, "overlay"):
            build_launch_spec(game, self._profile(game, inject_steam_overlay=True))
        self.assertEqual(game.default_overlay_app_id, "")
        self.assertIsNone(game_artwork(game, "icon"))
        self.assertIsNone(protondb_app_id(game))
        # An ID shipped next to the executable is a known Steam app ID.
        _touch(self.exe.parent / "steam_appid.txt", "570\n")
        self.assertEqual(protondb_app_id(game), 570)

    def test_command_line_references(self):
        exe_game = custom_games(
            [new_custom_game("Unique Game", str(self.exe))], self.steam, self.prefixes
        )[0]
        steam_game = GameEntry(
            GameSource.STEAM, 10, "Steam Game", self.steam, self.steam
        )
        games = [exe_game, steam_game]
        self.assertEqual(short_reference(exe_game, games), exe_game.key)
        self.assertIs(resolve_game(games, exe_game.key), exe_game)
        self.assertIs(resolve_game(games, "unique game"), exe_game)
        self.assertIs(resolve_game(games, "10"), steam_game)


class SimpleYamlTests(unittest.TestCase):
    def test_block_style_as_pyyaml_writes_it(self):
        text = (
            "# Lutris\n"
            "game:\n"
            "  args: -a 'b c'\n"
            "  exe: /games/A Long Folder Name/that continues/on the next\n"
            "    line/game.exe\n"
            "  quoted: 'it''s here'\n"
            '  escaped: "tab\\there \\u00e9"\n'
            "  folded: 'one\n"
            "\n"
            "    two'\n"
            "list:\n"
            "- a\n"
            "- key: 1\n"
            "  other: true\n"
            "- []\n"
            "flow: {a: [1, 2.5, null], 'b': no}\n"
            "block: |\n"
            "  first\n"
            "   indented\n"
            "empty:\n"
            "number: 0x10\n"
        )
        self.assertEqual(
            loads(text),
            {
                "game": {
                    "args": "-a 'b c'",
                    "exe": "/games/A Long Folder Name/that continues/on the next "
                    "line/game.exe",
                    "quoted": "it's here",
                    "escaped": "tab\there é",
                    "folded": "one\ntwo",
                },
                "list": ["a", {"key": 1, "other": True}, []],
                "flow": {"a": [1, 2.5, None], "b": False},
                "block": "first\n indented\n",
                "empty": None,
                "number": 16,
            },
        )

    def test_unsupported_or_broken_input_raises(self):
        for text in (
            "a: &anchor 1\nb: *anchor\n",
            "a: !!python/object:os.system x\n",
            "? complex\n: key\n",
            "a: 'unterminated\n",
            "a: [1, 2\n",
            "a:\n\tb: 1\n",
            "a: 1\n---\nb: 2\n",
            "  a: 1\nb: 2\n",
        ):
            with self.subTest(text=text), self.assertRaises(YamlError):
                loads(text)
        self.assertIsNone(loads(""))
        self.assertIsNone(loads("# only a comment\n"))


if __name__ == "__main__":
    unittest.main()
