# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from proton_launcher import save_backups  # noqa: E402
from proton_launcher.models import GameEntry, GameSource  # noqa: E402
from proton_launcher.save_backup_dialog import (  # noqa: E402
    SaveBackupDialog,
    confirm_outside_restore,
)
from proton_launcher.save_backups import (  # noqa: E402
    DEFAULT_KEEP,
    backup_before_launch,
    backup_directory,
    create_backup,
    default_backup_settings,
    delete_backup,
    list_backups,
    normalize_backup_settings,
    portable_save_path,
    resolve_save_path,
    restore_backup,
    suggest_save_paths,
)

GAME_KEY = "steam:/fake/steam:4242"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class PrefixTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        environment = patch.dict(
            os.environ,
            {"HOME": str(self.home), "XDG_DATA_HOME": str(self.root / "data")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.addCleanup(self.temp.cleanup)
        self.prefix = self.root / "library" / "steamapps" / "compatdata" / "4242"
        self.drive = self.prefix / "pfx" / "drive_c"
        self.user = self.drive / "users" / "steamuser"
        self.user.mkdir(parents=True)


class ResolveSavePathTests(PrefixTestCase):
    def test_variables_map_into_the_steamuser_profile(self):
        cases = {
            "%USERPROFILE%\\Documents\\My Games\\Foo": "Documents/My Games/Foo",
            "%APPDATA%\\Foo": "AppData/Roaming/Foo",
            "%LOCALAPPDATA%\\Foo": "AppData/Local/Foo",
            "%LOCALAPPDATA%Low\\Pub\\Foo": "AppData/LocalLow/Pub/Foo",
            "%appdata%/Foo/Bar": "AppData/Roaming/Foo/Bar",
        }
        for entry, relative in cases.items():
            with self.subTest(entry=entry):
                self.assertEqual(
                    resolve_save_path(entry, self.prefix), self.user / relative
                )

    def test_drive_and_other_variables(self):
        self.assertEqual(
            resolve_save_path("C:\\Games\\Save", self.prefix),
            self.drive / "Games" / "Save",
        )
        self.assertEqual(
            resolve_save_path("%PROGRAMDATA%\\Foo", self.prefix),
            self.drive / "ProgramData" / "Foo",
        )
        dosdevices = self.prefix / "pfx" / "dosdevices"
        dosdevices.mkdir()
        (dosdevices / "z:").symlink_to("/")
        self.assertEqual(
            resolve_save_path("Z:\\tmp\\x", self.prefix), Path("/tmp/x").resolve()
        )
        with self.assertRaisesRegex(ValueError, "not mapped"):
            resolve_save_path("D:\\Saves", self.prefix)

    def test_existing_directories_match_case_insensitively(self):
        actual = self.user / "appdata" / "roaming" / "FooGame"
        actual.mkdir(parents=True)
        self.assertEqual(resolve_save_path("%APPDATA%\\foogame", self.prefix), actual)
        self.assertEqual(
            resolve_save_path("%APPDATA%\\foogame\\New Dir", self.prefix),
            actual / "New Dir",
        )

    def test_my_documents_fallback(self):
        legacy = self.user / "My Documents" / "Foo"
        legacy.mkdir(parents=True)
        self.assertEqual(
            resolve_save_path("%USERPROFILE%\\Documents\\Foo", self.prefix), legacy
        )

    def test_host_paths_and_tilde(self):
        self.assertEqual(
            resolve_save_path("~/Saves/Foo", self.prefix), self.home / "Saves/Foo"
        )
        self.assertEqual(
            resolve_save_path("/srv/saves", self.prefix), Path("/srv/saves")
        )

    def test_invalid_entries(self):
        for entry in (
            "",
            "relative\\path",
            "%WINDIR%\\Foo",
            "%APPDATA%Low\\Foo",
            "%APPDATA%\\..\\..\\..",
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                resolve_save_path(entry, self.prefix)

    def test_portable_round_trip(self):
        cases = {
            self.user
            / "AppData"
            / "LocalLow"
            / "Pub"
            / "Foo": ("%LOCALAPPDATA%Low\\Pub\\Foo"),
            self.user / "AppData" / "Local" / "Foo": "%LOCALAPPDATA%\\Foo",
            self.user / "AppData" / "Roaming" / "Foo": "%APPDATA%\\Foo",
            self.user
            / "Documents"
            / "My Games"
            / "Foo": ("%USERPROFILE%\\Documents\\My Games\\Foo"),
            self.drive / "Games" / "Foo": "C:\\Games\\Foo",
        }
        for path, entry in cases.items():
            with self.subTest(entry=entry):
                self.assertEqual(portable_save_path(path, self.prefix), entry)
                self.assertEqual(resolve_save_path(entry, self.prefix), path)
        outside = self.root / "elsewhere"
        self.assertEqual(portable_save_path(outside, self.prefix), str(outside))


class SuggestionTests(PrefixTestCase):
    def make(self, relative: str, age_days: float = 0) -> Path:
        path = self.user / relative
        save = write(path / "save.dat", "x")
        stamp = time.time() - age_days * 86400
        os.utime(save, (stamp, stamp))
        return path

    def test_ranks_name_matches_and_skips_noise(self):
        self.make("Documents/My Games/Foo Bar Game", age_days=30)
        self.make("AppData/LocalLow/Studio/Foo Bar Saves", age_days=1)
        self.make("AppData/Roaming/OtherThing", age_days=0)
        self.make("AppData/Roaming/OldThing", age_days=200)
        self.make("AppData/Roaming/Microsoft/Windows")
        self.make("AppData/Local/Temp/junk")
        self.make("AppData/Local/D3DSCache/shader")
        self.make("Documents/wine_gecko")
        (self.user / "AppData" / "Local" / "EmptyDir").mkdir(parents=True)

        suggestions = suggest_save_paths(
            self.prefix, "Foo Bar Game: Definitive Edition", None
        )

        self.assertEqual(
            suggestions,
            [
                "%USERPROFILE%\\Documents\\My Games\\Foo Bar Game",
                "%LOCALAPPDATA%Low\\Studio\\Foo Bar Saves",
                "%APPDATA%\\OtherThing",
                "%APPDATA%\\OldThing",
            ],
        )

    def test_install_directory_name_is_a_hint_and_limit_applies(self):
        self.make("AppData/Roaming/Unrelated", age_days=0)
        self.make("AppData/Local/HK", age_days=50)
        suggestions = suggest_save_paths(
            self.prefix, "Hollow Knight", Path("/games/HK"), limit=1
        )
        self.assertEqual(suggestions, ["%LOCALAPPDATA%\\HK"])

    def test_missing_prefix_has_no_suggestions(self):
        self.assertEqual(suggest_save_paths(self.root / "nope", "Foo", None), [])


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            default_backup_settings(),
            {"paths": [], "backup_before_launch": False, "keep": DEFAULT_KEEP},
        )

    def test_normalization_repairs_bad_values(self):
        self.assertEqual(normalize_backup_settings(None), default_backup_settings())
        self.assertEqual(
            normalize_backup_settings(
                {
                    "paths": [" %APPDATA%\\Foo ", "", 3, "%APPDATA%\\Foo", "/x"],
                    "backup_before_launch": 1,
                    "keep": "0",
                    "extra": True,
                }
            ),
            {
                "paths": ["%APPDATA%\\Foo", "/x"],
                "backup_before_launch": True,
                "keep": 1,
            },
        )
        self.assertEqual(
            normalize_backup_settings(
                {"paths": "/one", "backup_before_launch": "yes", "keep": 10**6}
            ),
            {"paths": ["/one"], "backup_before_launch": False, "keep": 999},
        )
        self.assertEqual(normalize_backup_settings({"keep": True})["keep"], 10)
        self.assertEqual(normalize_backup_settings({"keep": "x"})["keep"], 10)


class BackupTests(PrefixTestCase):
    def setUp(self):
        super().setUp()
        self.saves = self.user / "AppData" / "Roaming" / "Foo"
        write(self.saves / "slot1.sav", "one")
        write(self.saves / "nested" / "slot2.sav", "two")
        (self.saves / "empty").mkdir()
        self.settings = {"paths": ["%APPDATA%\\Foo"], "keep": 10}

    def change(self, name: str = "slot1.sav", text: str | None = None):
        path = self.saves / name
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        write(path, text if text is not None else current + "+")

    def test_create_writes_archive_with_manifest(self):
        info = create_backup(GAME_KEY, self.settings, self.prefix, "before-launch")

        self.assertIsNotNone(info)
        self.assertEqual(info.reason, "before-launch")
        self.assertEqual(info.file_count, 2)
        self.assertEqual(info.total_bytes, 6)
        self.assertEqual(info.entries, ("%APPDATA%\\Foo",))
        self.assertEqual(info.path.parent, backup_directory(GAME_KEY))
        self.assertTrue(info.path.is_relative_to(self.root / "data"))
        self.assertRegex(info.name, r"^\d{8}T\d{6}\.\d{6}Z-before-launch\.zip$")
        with zipfile.ZipFile(info.path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            names = archive.namelist()
        folder = manifest["entries"][0]["folder"]
        self.assertIn(f"{folder}/slot1.sav", names)
        self.assertIn(f"{folder}/nested/slot2.sav", names)
        self.assertIn(f"{folder}/empty/", names)
        self.assertEqual(manifest["entries"][0]["source"], str(self.saves))
        self.assertEqual(manifest["file_count"], 2)
        self.assertEqual(manifest["total_bytes"], 6)
        self.assertEqual([item.path for item in list_backups(GAME_KEY)], [info.path])
        self.assertEqual(
            [path.name for path in info.path.parent.iterdir()], [info.name]
        )

    def test_identical_content_is_not_backed_up_twice(self):
        first = create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        self.assertIsNone(create_backup(GAME_KEY, self.settings, self.prefix, "manual"))
        # Same content with new timestamps is still a duplicate.
        stamp = time.time() + 100
        os.utime(self.saves / "slot1.sav", (stamp, stamp))
        self.assertIsNone(create_backup(GAME_KEY, self.settings, self.prefix, "manual"))
        self.change()
        second = create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        self.assertIsNotNone(second)
        self.assertEqual(
            [item.path for item in list_backups(GAME_KEY)], [second.path, first.path]
        )
        self.assertEqual(
            [
                path.name
                for path in backup_directory(GAME_KEY).iterdir()
                if path.suffix != ".zip"
            ],
            [],
        )

    def test_nothing_to_back_up(self):
        missing = {"paths": ["%APPDATA%\\Missing"]}
        self.assertIsNone(create_backup(GAME_KEY, missing, self.prefix, "manual"))
        (self.user / "AppData" / "Roaming" / "Empty").mkdir()
        empty = {"paths": ["%APPDATA%\\Empty"]}
        self.assertIsNone(create_backup(GAME_KEY, empty, self.prefix, "manual"))
        self.assertEqual(list_backups(GAME_KEY), [])

    def test_before_launch_hook_respects_setting(self):
        self.assertIsNone(backup_before_launch(GAME_KEY, self.settings, self.prefix))
        enabled = {**self.settings, "backup_before_launch": True}
        info = backup_before_launch(GAME_KEY, enabled, self.prefix)
        self.assertEqual(info.reason, "before-launch")

    def test_prune_keeps_newest_and_spares_manual_backups(self):
        settings = {**self.settings, "keep": 3}
        manual = create_backup(GAME_KEY, settings, self.prefix, "manual")
        automatic = []
        for _ in range(4):
            self.change()
            automatic.append(
                create_backup(GAME_KEY, settings, self.prefix, "before-launch")
            )
        remaining = [item.path for item in list_backups(GAME_KEY)]
        self.assertEqual(remaining, [automatic[3].path, automatic[2].path, manual.path])

    def test_manual_backups_are_pruned_when_they_alone_exceed_keep(self):
        settings = {**self.settings, "keep": 2}
        created = []
        for _ in range(3):
            self.change()
            created.append(create_backup(GAME_KEY, settings, self.prefix, "manual"))
        self.assertEqual(
            [item.path for item in list_backups(GAME_KEY)],
            [created[2].path, created[1].path],
        )

    def test_stale_temp_files_are_swept_before_a_backup(self):
        directory = backup_directory(GAME_KEY)
        directory.mkdir(parents=True)
        old = time.time() - 2 * save_backups.STALE_TEMP_SECONDS
        stale = write(directory / ".backup-abc123_x.tmp", "partial")
        fresh = write(directory / ".backup-def456.tmp", "in progress")
        other = write(directory / "notes.tmp", "keep")
        outside = write(self.root / "outside.tmp", "keep")
        link = directory / ".backup-link.tmp"
        link.symlink_to(outside)
        for path in (stale, other, outside):
            os.utime(path, (old, old))
        os.utime(link, (old, old), follow_symlinks=False)

        self.assertIsNotNone(
            create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        )

        self.assertFalse(stale.exists())
        for path in (fresh, other, outside):
            self.assertTrue(path.exists(), path)
        self.assertTrue(link.is_symlink())

    def test_size_limit(self):
        write(self.saves / "big.bin", "x" * 100)
        with self.assertRaisesRegex(ValueError, "size limit"):
            create_backup(GAME_KEY, self.settings, self.prefix, "manual", size_limit=50)
        self.assertEqual(list_backups(GAME_KEY), [])

    def test_dangerous_paths_are_refused(self):
        write(self.home / "file.txt", "x")
        for entry in (
            "C:\\",
            "C:\\users",
            "%USERPROFILE%",
            "/",
            "~",
            str(self.prefix),
            str(self.prefix / "pfx"),
            str(self.root),
            str(self.root / "data"),
        ):
            with (
                self.subTest(entry=entry),
                self.assertRaisesRegex(ValueError, "Refusing"),
            ):
                create_backup(GAME_KEY, {"paths": [entry]}, self.prefix, "manual")

    def test_overlapping_paths_are_refused(self):
        settings = {"paths": ["%APPDATA%\\Foo", "%APPDATA%\\Foo\\nested"]}
        with self.assertRaisesRegex(ValueError, "overlap"):
            create_backup(GAME_KEY, settings, self.prefix, "manual")

    def test_delete_backup(self):
        info = create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        with self.assertRaises(ValueError):
            delete_backup("steam:/other:1", info)
        delete_backup(GAME_KEY, info)
        self.assertFalse(info.path.exists())
        self.assertEqual(list_backups(GAME_KEY), [])

    def test_restore_round_trip_takes_before_restore_snapshot(self):
        original = tree(self.saves)
        backup = create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        self.change("slot1.sav", "changed")
        write(self.saves / "added.sav", "new")
        (self.saves / "nested" / "slot2.sav").unlink()
        modified = tree(self.saves)

        snapshot = restore_backup(GAME_KEY, backup, self.settings, self.prefix)

        self.assertEqual(tree(self.saves), original)
        self.assertTrue((self.saves / "empty").is_dir())
        self.assertEqual(snapshot.reason, "before-restore")
        self.assertEqual(
            [item.reason for item in list_backups(GAME_KEY)],
            ["before-restore", "manual"],
        )
        leftovers = [
            path.name
            for path in self.saves.parent.iterdir()
            if path.name.startswith(".")
        ]
        self.assertEqual(leftovers, [])

        restore_backup(GAME_KEY, snapshot, self.settings, self.prefix)
        self.assertEqual(tree(self.saves), modified)

    def test_restore_recreates_missing_folder_and_single_file_entries(self):
        single = write(self.user / "Documents" / "options.ini", "a=1")
        settings = {
            "paths": ["%APPDATA%\\Foo", "%USERPROFILE%\\Documents\\options.ini"]
        }
        backup = create_backup(GAME_KEY, settings, self.prefix, "manual")
        original = tree(self.saves)
        write(single, "a=2")
        shutil.rmtree(self.saves)

        restore_backup(GAME_KEY, backup, settings, self.prefix)

        self.assertEqual(single.read_text(encoding="utf-8"), "a=1")
        self.assertEqual(tree(self.saves), original)

    def test_restore_rolls_back_when_a_swap_fails(self):
        other = self.user / "AppData" / "Local" / "Bar"
        write(other / "bar.sav", "bar-old")
        settings = {"paths": ["%APPDATA%\\Foo", "%LOCALAPPDATA%\\Bar"]}
        backup = create_backup(GAME_KEY, settings, self.prefix, "manual")
        self.change("slot1.sav", "current")
        write(other / "bar.sav", "bar-current")
        current_foo = tree(self.saves)
        current_bar = tree(other)
        real_rename = os.rename
        calls = []

        def flaky_rename(source, destination):
            calls.append((source, destination))
            if len(calls) == 4:
                raise OSError("disk on fire")
            real_rename(source, destination)

        with patch.object(save_backups, "_rename", flaky_rename):
            with self.assertRaisesRegex(OSError, "disk on fire"):
                restore_backup(GAME_KEY, backup, settings, self.prefix)

        self.assertEqual(len(calls), 7)
        self.assertEqual(tree(self.saves), current_foo)
        self.assertEqual(tree(other), current_bar)
        for parent in (self.saves.parent, other.parent):
            self.assertEqual(
                [path.name for path in parent.iterdir() if path.name.startswith(".")],
                [],
            )

    def craft_backup(self, members: list[tuple[zipfile.ZipInfo | str, bytes]]):
        directory = backup_directory(GAME_KEY)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "20260101T000000.000000Z-manual.zip"
        manifest = {
            "format": 1,
            "entries": [{"entry": "%APPDATA%\\Foo", "folder": "Foo", "kind": "dir"}],
        }
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            for member, data in members:
                archive.writestr(member, data)
        return path

    def test_restore_rejects_unsafe_members(self):
        link = zipfile.ZipInfo("Foo/link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for member in (
            "Foo/../../../evil.txt",
            "/tmp/evil.txt",
            "Foo/./x",
            "Other/x",
            "C:/evil.txt",
            link,
        ):
            with self.subTest(member=getattr(member, "filename", member)):
                path = self.craft_backup([(member, b"evil")])
                before = tree(self.saves)
                with self.assertRaises(ValueError):
                    restore_backup(GAME_KEY, path, self.settings, self.prefix)
                self.assertEqual(tree(self.saves), before)
                self.assertEqual([item.path for item in list_backups(GAME_KEY)], [path])
                path.unlink()
        self.assertFalse((self.root / "evil.txt").exists())

    def test_restore_rejects_backups_of_other_games(self):
        stray = self.root / "20260101T000000.000000Z-manual.zip"
        stray.write_bytes(b"")
        with self.assertRaises(ValueError):
            restore_backup(GAME_KEY, stray, self.settings, self.prefix)


class SaveBackupDialogTests(PrefixTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dialog_lists_paths_and_backs_up(self):
        saves = self.user / "AppData" / "Roaming" / "Foo"
        write(saves / "slot.sav", "data")
        game = GameEntry(
            GameSource.STEAM,
            4242,
            "Foo",
            self.root / "steam",
            self.root / "library",
        )
        settings = {
            "paths": ["%APPDATA%\\foo", "%APPDATA%\\Missing"],
            "backup_before_launch": True,
            "keep": 4,
        }
        dialog = SaveBackupDialog(game, self.prefix, settings)
        self.addCleanup(dialog.deleteLater)

        self.assertEqual(dialog.path_list.count(), 2)
        self.assertEqual(dialog.path_list.item(0).toolTip(), str(saves))
        self.assertIn("Not found", dialog.path_list.item(1).toolTip())
        self.assertEqual(dialog.backup_table.rowCount(), 0)
        self.assertEqual(dialog.settings(), normalize_backup_settings(settings))

        with patch.object(QMessageBox, "warning") as warning:
            dialog._back_up_now()
            self.assertTrue(dialog.is_busy())
            task = dialog._task
            self.assertTrue(task.wait(10000))
            deadline = time.monotonic() + 10
            while dialog.is_busy() and time.monotonic() < deadline:
                QApplication.processEvents()
        warning.assert_not_called()
        self.assertEqual(dialog.backup_table.rowCount(), 1)
        self.assertEqual(dialog.backup_table.item(0, 1).text(), "Manual")
        self.assertIn("Backed up 1 file ", dialog.status.text())

        dialog.keep.setValue(7)
        dialog.before_launch.setChecked(False)
        self.assertEqual(
            dialog.settings(),
            {
                "paths": ["%APPDATA%\\foo", "%APPDATA%\\Missing"],
                "backup_before_launch": False,
                "keep": 7,
            },
        )

    def make_dialog(self, keep: int, **kwargs) -> SaveBackupDialog:
        self.saves = self.user / "AppData" / "Roaming" / "Foo"
        write(self.saves / "slot.sav", "data")
        game = GameEntry(
            GameSource.STEAM,
            4242,
            "Foo",
            self.root / "steam",
            self.root / "library",
        )
        settings = {"paths": ["%APPDATA%\\Foo"], "keep": keep}
        dialog = SaveBackupDialog(game, self.prefix, settings, **kwargs)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def run_task(self, dialog: SaveBackupDialog) -> None:
        self.assertTrue(dialog.is_busy())
        self.assertTrue(dialog._task.wait(10000))
        deadline = time.monotonic() + 10
        while dialog.is_busy() and time.monotonic() < deadline:
            QApplication.processEvents()
        self.assertFalse(dialog.is_busy())

    def test_unsaved_keep_does_not_prune(self):
        dialog = self.make_dialog(keep=10)
        key = dialog.game.key
        settings = {"paths": ["%APPDATA%\\Foo"], "keep": 10}
        for index in range(3):
            # Different sizes, so coarse mtimes cannot hide a change.
            write(self.saves / "slot.sav", "data" + "!" * index)
            create_backup(key, settings, self.prefix, "manual")
        self.assertEqual(len(list_backups(key)), 3)

        dialog.keep.setValue(1)
        write(self.saves / "slot.sav", "the newest saves")
        with patch.object(QMessageBox, "warning") as warning:
            dialog._back_up_now()
            self.run_task(dialog)
        warning.assert_not_called()
        self.assertEqual(len(list_backups(key)), 4)

        write(self.saves / "slot.sav", "edited after the backup")
        oldest = list_backups(key)[-1]
        dialog.backup_table.selectRow(dialog.backup_table.rowCount() - 1)
        self.assertEqual(dialog._selected_backup().path, oldest.path)
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch.object(QMessageBox, "warning") as warning,
        ):
            dialog._restore()
            self.run_task(dialog)
        warning.assert_not_called()
        # The before-restore snapshot is new; nothing was pruned at keep=1.
        self.assertEqual(len(list_backups(key)), 5)
        self.assertEqual(tree(self.saves), {"slot.sav": "data"})

    def test_restore_asks_before_writing_outside_the_save_locations(self):
        dialog = self.make_dialog(keep=10)
        key = dialog.game.key
        host = write(self.home / "Documents" / "slot.sav", "old host save")
        settings = {"paths": ["%APPDATA%\\Foo", "~/Documents/slot.sav"]}
        create_backup(key, settings, self.prefix, "manual")
        write(host, "current host save")
        write(self.saves / "slot.sav", "current")
        dialog._refresh_backups()
        dialog.backup_table.selectRow(0)
        target = "proton_launcher.save_backup_dialog.confirm_outside_restore"

        with patch(target, return_value=None) as ask:
            dialog._restore()
        self.assertEqual(ask.call_args.args[2], [host])
        self.assertFalse(dialog.is_busy())

        with (
            patch(target, return_value=False),
            patch.object(QMessageBox, "warning") as warning,
        ):
            dialog._restore()
            self.run_task(dialog)
        warning.assert_not_called()
        self.assertEqual(tree(self.saves), {"slot.sav": "data"})
        self.assertEqual(host.read_text(encoding="utf-8"), "current host save")

        dialog.backup_table.selectRow(dialog.backup_table.rowCount() - 1)
        with (
            patch(target, return_value=True),
            patch.object(QMessageBox, "warning") as warning,
        ):
            dialog._restore()
            self.run_task(dialog)
        warning.assert_not_called()
        self.assertEqual(host.read_text(encoding="utf-8"), "old host save")

    def test_outside_restore_confirmation_lists_the_paths(self):
        shown = []

        def capture(box):
            shown.append(box.text())
            return 0

        with patch.object(QMessageBox, "exec", new=capture):
            answer = confirm_outside_restore(
                None, "the backup", [self.home / "Documents" / "slot.sav"]
            )
        self.assertIsNone(answer)
        self.assertIn(str(self.home / "Documents" / "slot.sav"), shown[0])

    def test_restore_refused_while_the_game_runs(self):
        running = [False]
        dialog = self.make_dialog(keep=10, is_game_running=lambda: running[0])
        key = dialog.game.key
        info = create_backup(key, {"paths": ["%APPDATA%\\Foo"]}, self.prefix, "manual")
        write(self.saves / "slot.sav", "changed saves")
        dialog._refresh_backups()
        dialog.backup_table.selectRow(0)
        self.assertEqual(dialog._selected_backup().path, info.path)

        def start_game(*_args):
            running[0] = True
            return QMessageBox.Yes

        # The game starts while the confirmation is open.
        with (
            patch.object(QMessageBox, "question", side_effect=start_game),
            patch.object(QMessageBox, "warning") as warning,
        ):
            dialog._restore()
        self.assertFalse(dialog.is_busy())
        warning.assert_called_once()
        self.assertIn("Stop Foo", dialog.status.text())
        self.assertEqual(tree(self.saves), {"slot.sav": "changed saves"})

        # Already running: refused before asking.
        with (
            patch.object(QMessageBox, "question") as question,
            patch.object(QMessageBox, "warning"),
        ):
            dialog._restore()
        question.assert_not_called()
        self.assertFalse(dialog.is_busy())


if __name__ == "__main__":
    unittest.main()
