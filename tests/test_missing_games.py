# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher.external_games import (
    LauncherLocations,
    external_key,
    managed_prefix,
)
from proton_launcher.missing_games import (
    DISMISSED_KEY,
    NAME_KEY,
    CheckInput,
    MissingKind,
    MountTable,
    SteamLibrary,
    adopt_as_custom_game,
    build_delete_plan,
    classify_games,
    dismiss,
    execute_delete_plan,
    forget_game,
    game_seen,
    is_dismissed,
    library_unavailable,
    own_prefix,
    prune_dismissals,
    read_steam_libraries,
    relink_custom_game,
    relink_profiles,
    remember_names,
    resolve_executable,
    unavailable_reason,
    undismissed,
    unreliable_sources,
)
from proton_launcher.models import DiscoveryIssue, GameEntry, GameSource, LaunchProfile
from proton_launcher.prefix_storage import StorageError, protected_paths
from proton_launcher.profile_prefix import KIND_COPY, write_marker
from proton_launcher.profiles import ConfigValidator, default_config
from proton_launcher.save_backups import mark_location
from proton_launcher.sessions import SessionRecord


def touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_prefix(path: Path) -> Path:
    (path / "pfx" / "drive_c").mkdir(parents=True, exist_ok=True)
    touch(path / "version", "GE-Proton10-1\n")
    return path


def profile(game_key: str, profile_id: str = "default", **values) -> dict:
    name = "Default" if profile_id == "default" else profile_id.title()
    return LaunchProfile(profile_id, name, game_key, **values).to_dict()


def game_data(game_key: str, *profiles: dict, **metadata) -> dict:
    data = {
        "prefix_override": "",
        "last_profile_id": "default",
        "profiles": {item["id"]: item for item in profiles}
        or {"default": profile(game_key)},
    }
    data.update(metadata)
    return data


def library_folders(path: Path, libraries: dict[Path, list[int]]) -> None:
    lines = ['"libraryfolders"', "{"]
    for index, (library, apps) in enumerate(libraries.items()):
        lines += [f'\t"{index}"', "\t{", f'\t\t"path"\t\t"{library}"', '\t\t"apps"']
        lines += ["\t\t{"] + [f'\t\t\t"{app}"\t\t"1"' for app in apps] + ["\t\t}"]
        lines += ["\t}"]
    lines.append("}")
    touch(path / "steamapps" / "libraryfolders.vdf", "\n".join(lines) + "\n")


class MissingGamesTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name).resolve()
        self.steam = self.tmp / "Steam"
        (self.steam / "steamapps").mkdir(parents=True)
        self.media = self.tmp / "media"
        self.media.mkdir()
        self.mounts = MountTable(media_roots=(self.media,))
        self.managed = self.tmp / "managed"

    def tearDown(self):
        self.directory.cleanup()

    def steam_game(self, app_id: int = 100, name: str = "Game", library=None):
        library = library or self.steam
        install = library / "steamapps" / "common" / name
        exe = touch(install / "Game.exe")
        game = GameEntry(
            GameSource.STEAM,
            app_id,
            name,
            self.steam,
            library,
            install,
            default_executable=str(exe),
        )
        return game, exe

    def steam_key(self, app_id: int) -> str:
        return f"steam:{self.steam}:{app_id}"

    def classify(self, games, stored, **options):
        check = CheckInput(list(games), stored, managed_root=self.managed, **options)
        return classify_games(check, self.mounts)


class ClassificationTests(MissingGamesTestCase):
    def test_executable_missing_for_listed_game(self):
        game, exe = self.steam_game()
        moved = game.install_dir / "Old" / "Game.exe"
        stored = {
            game.key: game_data(
                game.key,
                profile(game.key, executable=str(exe)),
                profile(game.key, "modded", executable=str(moved)),
                launch_count=2,
                last_played=1_700_000_000,
            )
        }
        [found] = self.classify([game], stored)
        self.assertEqual(found.kind, MissingKind.EXECUTABLE)
        self.assertEqual(found.paths, (str(moved),))
        self.assertTrue(found.listed)
        self.assertFalse(found.can_delete)
        self.assertEqual(found.last_played, 1_700_000_000)

    def test_steam_default_executable_missing_is_reported(self):
        game, exe = self.steam_game()
        stored = {
            game.key: game_data(
                game.key, profile(game.key, executable=str(exe)), launch_count=1
            )
        }
        exe.unlink()
        [found] = self.classify([game], stored)
        self.assertEqual(found.kind, MissingKind.EXECUTABLE)
        self.assertEqual(found.paths, (str(exe),))

    def test_games_never_launched_are_not_reported(self):
        game, exe = self.steam_game()
        # Selecting a game stores a Default profile with its default executable.
        stored = {game.key: game_data(game.key, profile(game.key, executable=str(exe)))}
        exe.unlink()
        self.assertEqual(self.classify([game], stored), [])
        # An unlisted game with only that entry is not reported either.
        key = self.steam_key(555)
        stored = {key: game_data(key, profile(key, executable="/gone/x.exe"))}
        self.assertEqual(self.classify([], stored), [])

    def test_executable_the_user_chose_counts_without_launches(self):
        game, _exe = self.steam_game()
        chosen = game.install_dir / "Launcher.exe"
        stored = {
            game.key: game_data(game.key, profile(game.key, executable=str(chosen)))
        }
        self.assertTrue(game_seen(stored[game.key], game))
        [found] = self.classify([game], stored)
        self.assertEqual(found.paths, (str(chosen),))

    def test_command_and_steam_launch_profiles_are_skipped(self):
        game, _exe = self.steam_game()
        stored = {
            game.key: game_data(
                game.key,
                profile(game.key, mode="command", executable="/gone/a.exe"),
                profile(
                    game.key,
                    "steam",
                    executable="/gone/b.exe",
                    launch_through_steam=True,
                ),
                favorite=True,
            )
        }
        self.assertEqual(self.classify([game], stored), [])

    def test_relative_paths_resolve_against_the_install_folder(self):
        game, _exe = self.steam_game()
        touch(game.install_dir / "bin" / "Game.exe")
        self.assertEqual(
            resolve_executable("bin/Game.exe", game.install_dir),
            game.install_dir / "bin" / "Game.exe",
        )
        self.assertIsNone(resolve_executable("bin/Game.exe", None))
        self.assertIsNone(resolve_executable("C:\\Games\\x.exe", game.install_dir))
        stored = {
            game.key: game_data(
                game.key,
                profile(game.key, executable="bin/Game.exe"),
                profile(game.key, "old", executable="'old/Game.exe'"),
                launch_count=1,
            )
        }
        [found] = self.classify([game], stored)
        self.assertEqual(found.paths, (str(game.install_dir / "old" / "Game.exe"),))

    def test_unlisted_steam_game_is_missing_with_its_prefix(self):
        library_folders(self.steam, {self.steam: [100]})
        key = self.steam_key(100)
        prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        stored = {
            key: game_data(
                key,
                profile(key, executable=str(self.steam / "common" / "x.exe")),
                playtime_seconds=60,
                **{NAME_KEY: "Old Game"},
            )
        }
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.GAME)
        self.assertEqual(found.name, "Old Game")
        self.assertFalse(found.listed)
        self.assertTrue(found.can_delete)
        self.assertEqual(found.prefixes, (prefix,))
        self.assertIn("Steam no longer lists", found.detail)

    def test_unlisted_game_with_a_manifest_is_not_reported(self):
        key = self.steam_key(100)
        touch(self.steam / "steamapps" / "appmanifest_100.acf", "broken")
        stored = {key: game_data(key, launch_count=1)}
        self.assertEqual(self.classify([], stored), [])

    def test_library_on_a_missing_drive_is_unavailable(self):
        drive = self.media / "Games" / "SteamLibrary"
        library_folders(self.steam, {self.steam: [], drive: [100]})
        key = self.steam_key(100)
        stored = {key: game_data(key, launch_count=1)}
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.UNAVAILABLE)
        self.assertFalse(found.can_delete)
        self.assertIn("not available", found.detail)

    def test_library_that_is_an_empty_mount_point_is_unavailable(self):
        mount = self.tmp / "data"
        mount.mkdir()
        library_folders(self.steam, {self.steam: [], mount: [100]})
        self.assertIn("empty", library_unavailable(mount, self.mounts))
        key = self.steam_key(100)
        stored = {key: game_data(key, launch_count=1)}
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.UNAVAILABLE)

    def test_offline_library_hides_games_it_may_hold(self):
        # A custom library has no app list, so any unlisted game may be there.
        offline = self.media / "Other"
        key = self.steam_key(100)
        stored = {key: game_data(key, launch_count=1)}
        [found] = self.classify([], stored, custom_libraries=[str(offline)])
        self.assertEqual(found.kind, MissingKind.UNAVAILABLE)

    def test_removed_shortcut_ignores_offline_libraries(self):
        # Shortcuts live in the Steam folder, so an offline library does not
        # explain a missing one.
        library_folders(self.steam, {self.steam: [], self.media / "Lib": [7]})
        key = f"shortcut:{self.steam}:2484063038"
        exe = self.tmp / "Games" / "Removed" / "Game.exe"
        stored = {key: game_data(key, profile(key, executable=str(exe)), favorite=True)}
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.GAME)
        self.assertEqual(found.paths, (str(exe),))
        self.assertIn("non-Steam shortcut", found.detail)
        # ...but an executable on an offline drive does.
        stored[key]["profiles"]["default"]["executable"] = str(self.media / "x.exe")
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.UNAVAILABLE)

    def test_unmounted_fstab_mount_point_is_unavailable(self):
        mount = self.tmp / "games"
        exe = mount / "Game" / "Game.exe"
        mounts = MountTable(frozenset(), frozenset({mount}), (self.media,))
        self.assertIn("not mounted", unavailable_reason(exe, mounts))
        mounted = MountTable(frozenset({mount}), frozenset({mount}), (self.media,))
        mount.mkdir()
        self.assertEqual(unavailable_reason(exe, mounted), "")

    def test_media_root_covered_by_a_mount_is_really_missing(self):
        drive = self.media / "user" / "Drive"
        (drive / "Games").mkdir(parents=True)
        exe = drive / "Games" / "Game" / "Game.exe"
        # No mount covers the drive folder: it is an empty mount point.
        self.assertTrue(unavailable_reason(exe, self.mounts))
        mounts = MountTable(frozenset({drive}), frozenset(), (self.media,))
        self.assertEqual(unavailable_reason(exe, mounts), "")
        # A symbolic link into an unmounted drive counts as well.
        link = self.tmp / "Games"
        link.symlink_to(self.media / "user" / "Missing")
        self.assertTrue(unavailable_reason(link / "Game.exe", mounts))

    def test_read_steam_libraries_keeps_offline_ones(self):
        offline = self.media / "Lib"
        library_folders(self.steam, {self.steam: [1], offline: [2, 3]})
        libraries = read_steam_libraries(self.steam, [str(self.tmp / "custom")])
        self.assertIn(SteamLibrary(offline, frozenset({2, 3})), libraries)
        self.assertIn(SteamLibrary(self.tmp / "custom"), libraries)

    def test_custom_game_with_missing_executable_is_a_missing_game(self):
        exe = self.tmp / "Games" / "Custom" / "Custom.exe"
        game = GameEntry(
            GameSource.CUSTOM,
            1,
            "Custom",
            self.steam,
            self.steam,
            default_executable=str(exe),
            external_id="abc",
            prefix_dir=make_prefix(managed_prefix(self.managed, "custom:abc")),
        )
        stored = {
            game.key: game_data(
                game.key, profile(game.key, executable=str(exe)), launch_count=1
            )
        }
        [found] = self.classify([game], stored)
        self.assertEqual(found.kind, MissingKind.GAME)
        self.assertTrue(found.listed)
        self.assertEqual(found.paths, (str(exe),))
        self.assertEqual(found.prefixes, (game.prefix_dir,))
        # The same game on a drive that is not connected is left alone.
        game.default_executable = str(self.media / "Drive" / "Custom.exe")
        [found] = self.classify([game], stored)
        self.assertEqual(found.kind, MissingKind.UNAVAILABLE)

    def test_unlisted_launcher_game_and_unreliable_scans(self):
        key = external_key(GameSource.LUTRIS, "my-game")
        prefix = make_prefix(managed_prefix(self.managed, key))
        stored = {key: game_data(key, launch_count=1)}
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.GAME)
        self.assertEqual(found.prefixes, (prefix,))
        self.assertEqual(found.external_id, "my-game")
        skipped = self.classify(
            [], stored, unreliable_sources=frozenset({GameSource.LUTRIS})
        )
        self.assertEqual(skipped, [])
        # Its old executable on a missing drive makes it unavailable.
        stored[key]["profiles"]["default"]["executable"] = str(self.media / "x.exe")
        [found] = self.classify([], stored)
        self.assertEqual(found.kind, MissingKind.UNAVAILABLE)

    def test_unreliable_sources_follow_the_issue_paths(self):
        locations = LauncherLocations(
            heroic=(self.tmp / "heroic",),
            lutris=((self.tmp / "lutris-data", self.tmp / "lutris-config"),),
            bottles=(self.tmp / "bottles",),
            managed_prefixes=self.managed,
        )
        self.assertEqual(unreliable_sources([], locations), frozenset())
        lutris = DiscoveryIssue(self.tmp / "lutris-config" / "games" / "x.yml", "x")
        self.assertEqual(
            unreliable_sources([lutris], locations), frozenset({GameSource.LUTRIS})
        )
        failed = DiscoveryIssue(Path(), "Game import failed")
        self.assertIn(GameSource.HEROIC_GOG, unreliable_sources([failed], locations))

    def test_remember_names_only_for_seen_games(self):
        game, _exe = self.steam_game()
        other, _ = self.steam_game(200, "Other")
        stored = {
            game.key: game_data(game.key, launch_count=1),
            other.key: game_data(other.key),
        }
        self.assertTrue(remember_names(stored, [game, other]))
        self.assertEqual(stored[game.key][NAME_KEY], "Game")
        self.assertNotIn(NAME_KEY, stored[other.key])
        self.assertFalse(remember_names(stored, [game, other]))


class SettingsTests(MissingGamesTestCase):
    def test_defaults_and_validation(self):
        config = default_config()
        self.assertTrue(config["settings"]["check_missing_games"])
        self.assertEqual(config["settings"][DISMISSED_KEY], {})
        config["settings"]["check_missing_games"] = "yes"
        config["settings"][DISMISSED_KEY] = ["bad"]
        config["games"]["steam:/x:1"] = {"profiles": {}, NAME_KEY: 5}
        report = ConfigValidator.validate(config)
        self.assertEqual(report.errors, [])
        repaired = report.repaired
        self.assertTrue(repaired["settings"]["check_missing_games"])
        self.assertEqual(repaired["settings"][DISMISSED_KEY], {})
        self.assertEqual(repaired["games"]["steam:/x:1"][NAME_KEY], "")

    def test_dismissal_until_the_problem_changes(self):
        game, exe = self.steam_game()
        old = game.install_dir / "Old.exe"
        stored = {
            game.key: game_data(
                game.key, profile(game.key, executable=str(old)), launch_count=1
            )
        }
        settings: dict = {}
        [found] = self.classify([game], stored)
        dismiss(settings, found)
        self.assertTrue(is_dismissed(settings, found))
        self.assertEqual(undismissed(settings, [found]), [])
        # A different missing path is a new problem.
        stored[game.key]["profiles"]["default"]["executable"] = str(
            game.install_dir / "Other.exe"
        )
        [changed] = self.classify([game], stored)
        self.assertFalse(is_dismissed(settings, changed))
        self.assertEqual(undismissed(settings, [changed]), [changed])
        # Fixed games lose their dismissal, so a later problem is reported.
        stored[game.key]["profiles"]["default"]["executable"] = str(exe)
        self.assertEqual(self.classify([game], stored), [])
        self.assertTrue(prune_dismissals(settings, []))
        self.assertEqual(settings[DISMISSED_KEY], {})

    def test_unavailable_games_are_not_in_the_startup_notice(self):
        key = self.steam_key(100)
        library_folders(self.steam, {self.steam: [], self.media / "Lib": [100]})
        found = self.classify([], {key: game_data(key, launch_count=1)})
        self.assertEqual(found[0].kind, MissingKind.UNAVAILABLE)
        self.assertEqual(undismissed({}, found), [])


class RelinkTests(MissingGamesTestCase):
    def test_relative_paths_stay_relative_inside_the_install_folder(self):
        game, _exe = self.steam_game()
        install = game.install_dir
        new = touch(install / "Binaries" / "Win64" / "Game.exe")
        data = game_data(
            game.key,
            profile(game.key, executable="Game-old.exe"),
            profile(
                game.key,
                "abs",
                executable=str(install / "Game-old.exe"),
                working_directory=str(install),
            ),
            profile(game.key, "other", executable=str(install / "Tool.exe")),
        )
        changed = relink_profiles(data, str(install / "Game-old.exe"), new, install)
        self.assertEqual(sorted(changed), ["abs", "default"])
        profiles = data["profiles"]
        self.assertEqual(profiles["default"]["executable"], "Binaries/Win64/Game.exe")
        self.assertEqual(profiles["abs"]["executable"], str(new))
        self.assertEqual(profiles["abs"]["working_directory"], str(new.parent))
        self.assertEqual(profiles["other"]["executable"], str(install / "Tool.exe"))

    def test_relative_path_becomes_absolute_outside_the_install_folder(self):
        game, _exe = self.steam_game()
        new = touch(self.tmp / "Elsewhere" / "Game.exe")
        data = game_data(game.key, profile(game.key, executable="Game-old.exe"))
        relink_profiles(data, str(game.install_dir / "Game-old.exe"), new, None)
        self.assertEqual(data["profiles"]["default"]["executable"], "Game-old.exe")
        relink_profiles(
            data, str(game.install_dir / "Game-old.exe"), new, game.install_dir
        )
        self.assertEqual(data["profiles"]["default"]["executable"], str(new))

    def test_custom_game_record(self):
        old = str(self.tmp / "old.exe")
        records = [{"id": "a", "name": "A", "executable": old, "prefix": ""}]
        new = touch(self.tmp / "new.exe")
        self.assertFalse(relink_custom_game(records, "b", old, new))
        self.assertTrue(relink_custom_game(records, "a", old, new))
        self.assertEqual(records[0]["executable"], str(new))

    def test_adopt_as_custom_game_moves_profiles_and_playtime(self):
        key = self.steam_key(100)
        old = str(self.tmp / "gone" / "Game.exe")
        stored = {
            key: game_data(
                key,
                profile(key, executable=old, launch_through_steam=True),
                profile(key, "modded", executable=old, arguments="-mods"),
                playtime_seconds=3600,
            )
        }
        settings = {"custom_games": [], DISMISSED_KEY: {key: "x"}}
        prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        [found] = self.classify([], stored)
        new = touch(self.tmp / "moved" / "Game.exe")
        new_key, record = adopt_as_custom_game(stored, settings, found, new, prefix)
        self.assertEqual(new_key, f"custom:{record['id']}")
        self.assertNotIn(key, stored)
        self.assertEqual(settings["custom_games"], [record])
        self.assertEqual(record["prefix"], str(prefix))
        self.assertEqual(settings[DISMISSED_KEY], {})
        moved = stored[new_key]
        self.assertEqual(moved["playtime_seconds"], 3600)
        for item in moved["profiles"].values():
            self.assertEqual(item["game_key"], new_key)
            self.assertEqual(item["executable"], str(new))
            self.assertFalse(item["launch_through_steam"])
        self.assertEqual(moved["profiles"]["modded"]["arguments"], "-mods")
        self.assertEqual(ConfigValidator.validate(default_config()).errors, [])

    def test_forget_game_removes_data_and_custom_record(self):
        stored = {"custom:a": {}, "steam:/x:1": {}}
        settings = {
            "custom_games": [{"id": "a"}, {"id": "b"}],
            DISMISSED_KEY: {"custom:a": "x"},
        }
        forget_game(stored, settings, "custom:a")
        self.assertEqual(list(stored), ["steam:/x:1"])
        self.assertEqual(settings["custom_games"], [{"id": "b"}])
        self.assertEqual(settings[DISMISSED_KEY], {})


class DeletePlanTests(MissingGamesTestCase):
    def setUp(self):
        super().setUp()
        self.profile_root = self.tmp / "profile-prefixes"
        self.proc = self.tmp / "proc"
        self.proc.mkdir()

    def missing_steam_game(self, app_id: int = 100, **profile_values):
        key = self.steam_key(app_id)
        stored = {key: game_data(key, profile(key, **profile_values), launch_count=1)}
        return key, stored

    def plan(self, found, stored, games=(), records=(), backup=None):
        libraries = [self.steam]
        return build_delete_plan(
            found,
            games=list(games),
            stored=stored,
            libraries=libraries,
            protected=protected_paths(list(games), libraries, [self.steam]),
            records=records,
            proc_root=self.proc,
            backup_settings=backup,
            profile_prefix_root=self.profile_root,
        )

    def test_plan_includes_launcher_profile_prefixes(self):
        game_prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        copy = make_prefix(self.profile_root / "game-modded-1234")
        write_marker(copy, KIND_COPY, self.steam_key(100), "default", game_prefix)
        key, stored = self.missing_steam_game(profile_prefix=str(copy))
        [found] = self.classify([], stored)
        self.assertEqual(found.prefixes, (game_prefix, copy))
        self.assertEqual(own_prefix(found, stored), game_prefix)
        plan = self.plan(found, stored)
        self.assertEqual([item.path for item in plan.deletable], [game_prefix, copy])
        self.assertEqual(plan.prefixes[1].label, "Prefix of profile “Default”")
        result = execute_delete_plan(
            plan,
            [game_prefix, copy],
            protected=protected_paths([], [self.steam], [self.steam]),
            proc_root=self.proc,
        )
        self.assertEqual(result.errors, [])
        self.assertFalse(game_prefix.exists())
        self.assertFalse(copy.exists())

    def test_profile_prefix_the_user_chose_is_kept(self):
        chosen = make_prefix(self.tmp / "My Prefixes" / "game")
        key, stored = self.missing_steam_game(profile_prefix=str(chosen))
        [found] = self.classify([], stored)
        plan = self.plan(found, stored)
        self.assertEqual(plan.deletable, [])
        self.assertIn("folder you chose", plan.prefixes[0].problem)

    def test_refuses_steam_tool_ids(self):
        make_prefix(self.steam / "steamapps" / "compatdata" / "1493710")
        key, stored = self.missing_steam_game(1493710)
        [found] = self.classify([], stored)
        plan = self.plan(found, stored)
        self.assertEqual(plan.deletable, [])
        self.assertIn("Steam tool", plan.prefixes[0].problem)

    def test_refuses_symbolic_links(self):
        target = make_prefix(self.tmp / "real-prefix")
        link = self.steam / "steamapps" / "compatdata" / "100"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        key, stored = self.missing_steam_game()
        [found] = self.classify([], stored)
        self.assertEqual(found.prefixes, (link,))
        plan = self.plan(found, stored)
        self.assertIn("symbolic link", plan.prefixes[0].problem)
        result = execute_delete_plan(plan, [link], protected=[], proc_root=self.proc)
        self.assertEqual(result.deleted, [])
        self.assertTrue(target.is_dir())

    def test_refuses_prefixes_in_use(self):
        prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        key, stored = self.missing_steam_game()
        [found] = self.classify([], stored)
        record = SessionRecord("s1", "primary", "other", "Other", str(prefix), "x")
        plan = self.plan(found, stored, records=[record])
        self.assertIn("in use", plan.prefixes[0].problem)
        # A process started elsewhere with the prefix counts too.
        process = self.proc / "4242"
        process.mkdir()
        (process / "environ").write_bytes(
            b"HOME=/x\0STEAM_COMPAT_DATA_PATH=" + str(prefix).encode() + b"\0"
        )
        touch(process / "comm", "game.exe\n")
        plan = self.plan(found, stored)
        self.assertIn("Process 4242: game.exe", plan.prefixes[0].problem)

    def test_refuses_a_prefix_an_installed_game_uses(self):
        prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        installed = GameEntry(
            GameSource.CUSTOM,
            7,
            "Installed",
            self.steam,
            self.steam,
            external_id="x",
            prefix_dir=prefix,
        )
        key, stored = self.missing_steam_game()
        [found] = self.classify([installed], stored)
        plan = self.plan(found, stored, games=[installed])
        self.assertIn("also used by", plan.prefixes[0].problem)

    def test_only_games_that_are_gone(self):
        game, _exe = self.steam_game()
        stored = {
            game.key: game_data(
                game.key, profile(game.key, executable="/gone.exe"), launch_count=1
            )
        }
        [found] = self.classify([game], stored)
        with self.assertRaises(ValueError):
            self.plan(found, stored, games=[game])

    def test_failed_backup_deletes_nothing(self):
        prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        key, stored = self.missing_steam_game()
        [found] = self.classify([], stored)
        backup = {"paths": ["%USERPROFILE%/Saved Games/Game"]}
        plan = self.plan(found, stored, backup=backup)
        self.assertIsNotNone(plan.backup_settings)
        with patch(
            "proton_launcher.missing_games.create_backup",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(StorageError):
                execute_delete_plan(
                    plan, [prefix], protected=[], proc_root=self.proc, back_up=True
                )
        self.assertTrue(prefix.is_dir())
        self.assertIsNone(
            self.plan(found, stored, backup={"paths": []}).backup_settings
        )

    def test_backup_runs_before_deleting(self):
        prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        saves = prefix / "pfx" / "drive_c" / "users" / "steamuser" / "Saves"
        touch(saves / "slot1.sav", "data")
        key, stored = self.missing_steam_game()
        [found] = self.classify([], stored)
        location = self.tmp / "backups"
        backup = {"paths": [str(saves)], "location": str(location)}
        location.mkdir()
        mark_location(location)
        plan = self.plan(found, stored, backup=backup)
        result = execute_delete_plan(
            plan, [prefix], protected=[], proc_root=self.proc, back_up=True
        )
        self.assertEqual(result.deleted, [prefix])
        self.assertTrue(result.notes and "Backed up 1 save file" in result.notes[0])
        self.assertTrue(any(location.rglob("*.zip")))

    def test_batch_backups_are_not_pruned_before_their_prefixes_go(self):
        game_prefix = make_prefix(self.steam / "steamapps" / "compatdata" / "100")
        copy = make_prefix(self.profile_root / "game-modded-1234")
        write_marker(copy, KIND_COPY, self.steam_key(100), "default", game_prefix)
        for prefix, text in ((game_prefix, "first"), (copy, "second")):
            saves = prefix / "pfx" / "drive_c" / "users" / "steamuser"
            touch(saves / "AppData" / "Roaming" / "Foo" / "slot.sav", text)
        key, stored = self.missing_steam_game(profile_prefix=str(copy))
        [found] = self.classify([], stored)
        location = self.tmp / "backups"
        location.mkdir()
        mark_location(location)
        backup = {"paths": ["%APPDATA%\\Foo"], "keep": 1, "location": str(location)}
        plan = self.plan(found, stored, backup=backup)
        result = execute_delete_plan(
            plan,
            [game_prefix, copy],
            protected=protected_paths([], [self.steam], [self.steam]),
            proc_root=self.proc,
            back_up=True,
        )
        self.assertEqual(result.deleted, [game_prefix, copy])
        archives = sorted(location.rglob("*.zip"))
        self.assertEqual(len(archives), 2)


if __name__ == "__main__":
    unittest.main()
