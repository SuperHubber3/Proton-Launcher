# SPDX-License-Identifier: GPL-3.0-only
"""Save backups in a chosen (possibly synced) folder shared by computers."""

from __future__ import annotations

import hashlib
import os
import shutil
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from proton_launcher import save_backups  # noqa: E402
from proton_launcher.models import GameEntry, GameSource  # noqa: E402
from proton_launcher.save_backup_dialog import (  # noqa: E402
    MACHINE_COLUMN,
    THIS_COMPUTER,
    SaveBackupDialog,
    confirm_backup_location_change,
    games_using_global_location,
)
from proton_launcher.save_backups import (  # noqa: E402
    LOCATION_MARKER,
    BackupLocation,
    BackupLocationUnavailable,
    BackupMoveError,
    backup_before_launch,
    backup_directory,
    create_backup,
    delete_backup,
    is_sync_artifact,
    list_backups,
    location_for,
    machine_tag,
    mark_location,
    move_backups,
    normalize_backup_settings,
    portable_backup_key,
    restore_backup,
    unconfigured_restore_targets,
    with_backup_location,
)
from proton_launcher.ui import MainWindow  # noqa: E402
from tests.test_save_backups import GAME_KEY, PrefixTestCase, tree, write  # noqa: E402

MACHINE = save_backups.MACHINE_ENVIRONMENT


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SyncTestCase(PrefixTestCase):
    def setUp(self):
        super().setUp()
        self.saves = self.user / "AppData" / "Roaming" / "Foo"
        write(self.saves / "slot1.sav", "one")
        self.settings = {"paths": ["%APPDATA%\\Foo"], "keep": 10}
        self.sync = self.root / "Sync"
        self.sync.mkdir()
        self.assertTrue(mark_location(self.sync))
        self.location = BackupLocation.from_text(str(self.sync))
        self.as_machine("desk")

    def as_machine(self, name: str) -> None:
        environment = patch.dict(os.environ, {MACHINE: name})
        environment.start()
        self.addCleanup(environment.stop)

    def change(self, text: str | None = None) -> None:
        path = self.saves / "slot1.sav"
        write(path, text if text is not None else path.read_text() + "+")

    def backup(self, reason: str = "manual", **settings):
        return create_backup(
            GAME_KEY,
            {**self.settings, **settings},
            self.prefix,
            reason,
            location=self.location,
        )

    def backup_as(self, machine: str, reason: str = "manual", **settings):
        with patch.dict(os.environ, {MACHINE: machine}):
            return self.backup(reason, **settings)


class MachineTagTests(unittest.TestCase):
    def test_override_is_sanitized(self):
        with patch.dict(os.environ, {MACHINE: "  My Desk.local!"}):
            self.assertEqual(machine_tag(), "my-desk-local")

    def test_host_name_plus_machine_id_hash(self):
        with (
            patch.dict(os.environ, {MACHINE: ""}),
            patch(
                "proton_launcher.save_backups.socket.gethostname",
                return_value="SteamDeck",
            ),
            patch("proton_launcher.save_backups.Path.read_text", return_value="abc\n"),
        ):
            first = machine_tag()
        with (
            patch.dict(os.environ, {MACHINE: ""}),
            patch(
                "proton_launcher.save_backups.socket.gethostname",
                return_value="SteamDeck",
            ),
            patch("proton_launcher.save_backups.Path.read_text", return_value="def\n"),
        ):
            second = machine_tag()
        self.assertRegex(first, r"^steamdeck-[0-9a-f]{6}$")
        # Two Steam Decks share a host name but not a tag.
        self.assertNotEqual(first, second)
        with (
            patch.dict(os.environ, {MACHINE: ""}),
            patch("proton_launcher.save_backups.socket.gethostname", return_value=""),
            patch("proton_launcher.save_backups.Path.read_text", side_effect=OSError),
        ):
            self.assertEqual(machine_tag(), "computer")


class LocationTests(SyncTestCase):
    def test_from_text(self):
        default = BackupLocation.from_text("")
        self.assertFalse(default.custom)
        self.assertEqual(default.root, save_backups.backup_root())
        self.assertFalse(BackupLocation.from_text(str(default.root) + "/").custom)
        home = BackupLocation.from_text("~/Sync")
        self.assertEqual(home.root, self.home / "Sync")
        self.assertTrue(home.custom)
        self.assertEqual(default.machine, "")
        self.assertEqual(self.location.machine, "desk")

    def test_settings_location(self):
        self.assertNotIn("location", normalize_backup_settings({"location": "  "}))
        self.assertNotIn("location", normalize_backup_settings({"location": 3}))
        self.assertEqual(
            normalize_backup_settings({"location": " /x "})["location"], "/x"
        )
        self.assertEqual(location_for({}, str(self.sync)), self.location)
        self.assertEqual(
            location_for({"location": "/games"}, str(self.sync)).root, Path("/games")
        )
        self.assertFalse(location_for({}, "").custom)
        self.assertEqual(
            with_backup_location({}, str(self.sync))["location"], str(self.sync)
        )
        self.assertEqual(
            with_backup_location({"location": "/games"}, str(self.sync))["location"],
            "/games",
        )
        self.assertNotIn("location", with_backup_location({}, ""))

    def test_portable_game_folder_and_machine_name(self):
        info = self.backup()
        self.assertEqual(portable_backup_key(GAME_KEY), "steam-4242")
        self.assertEqual(
            portable_backup_key("shortcut:/home/a/.steam/root:3000000001"),
            "shortcut-3000000001",
        )
        self.assertEqual(info.path.parent, self.sync / "steam-4242")
        self.assertRegex(info.name, r"^\d{8}T\d{6}\.\d{6}Z-manual@desk\.zip$")
        self.assertEqual((info.machine, info.local), ("desk", True))
        # Nothing went to the default folder.
        self.assertFalse((self.root / "data").exists())
        # Settings can carry the location instead of the keyword.
        self.change()
        other = create_backup(
            GAME_KEY,
            {**self.settings, "location": str(self.sync)},
            self.prefix,
            "manual",
        )
        self.assertEqual(other.path.parent, info.path.parent)

    def test_save_paths_inside_the_backup_folder_are_refused(self):
        write(self.sync / "Saves" / "a.sav", "x")
        with self.assertRaisesRegex(ValueError, "overlaps the save backup"):
            self.backup(paths=[str(self.sync / "Saves")])

    def test_backups_from_every_computer_are_listed_and_restorable(self):
        mine = self.backup()
        self.change("laptop saves")
        theirs = self.backup_as("laptop")
        self.change("current")
        backups = list_backups(GAME_KEY, location=self.location)
        self.assertEqual([info.path for info in backups], [theirs.path, mine.path])
        self.assertEqual(
            [(info.machine, info.local) for info in backups],
            [("laptop", False), ("desk", True)],
        )
        # The default folder knows nothing about these.
        self.assertEqual(list_backups(GAME_KEY), [])

        snapshot = restore_backup(
            GAME_KEY, theirs, self.settings, self.prefix, location=self.location
        )
        self.assertEqual(tree(self.saves), {"slot1.sav": "laptop saves"})
        self.assertTrue(snapshot.local)
        self.assertTrue(snapshot.name.endswith("-before-restore@desk.zip"))

    def test_restore_skips_saves_outside_this_computers_save_locations(self):
        host = write(self.home / "Documents" / "slot.sav", "laptop host save")
        theirs = self.backup_as(
            "laptop", paths=["%APPDATA%\\Foo", "~/Documents/slot.sav"]
        )
        write(host, "desk host save")
        self.change("desk")
        self.assertEqual(
            unconfigured_restore_targets(
                GAME_KEY, theirs, self.settings, self.prefix, location=self.location
            ),
            [host],
        )

        restore_backup(
            GAME_KEY, theirs, self.settings, self.prefix, location=self.location
        )
        self.assertEqual(tree(self.saves), {"slot1.sav": "one"})
        self.assertEqual(host.read_text(encoding="utf-8"), "desk host save")

        restore_backup(
            GAME_KEY,
            theirs,
            self.settings,
            self.prefix,
            location=self.location,
            include_unconfigured=True,
        )
        self.assertEqual(host.read_text(encoding="utf-8"), "laptop host save")

        # Nothing left once the outside paths are skipped.
        only_host = {"paths": ["%APPDATA%\\Bar"]}
        with self.assertRaisesRegex(ValueError, "save locations"):
            restore_backup(
                GAME_KEY, theirs, only_host, self.prefix, location=self.location
            )

    def test_duplicate_check_ignores_other_computers(self):
        self.backup_as("laptop")
        mine = self.backup()
        self.assertIsNotNone(mine)
        self.assertIsNone(self.backup())

    def test_pruning_only_touches_this_computers_backups(self):
        theirs = []
        for _ in range(3):
            self.change()
            theirs.append(self.backup_as("laptop", "before-launch"))
        mine = []
        for _ in range(3):
            self.change()
            mine.append(self.backup("before-launch", keep=2))
        remaining = {
            info.path for info in list_backups(GAME_KEY, location=self.location)
        }
        self.assertEqual(remaining, {info.path for info in (*theirs, mine[1], mine[2])})
        self.assertEqual(
            save_backups.prune_backups(GAME_KEY, 1, location=self.location),
            [mine[1].path],
        )
        for info in theirs:
            self.assertTrue(info.path.exists())

    def test_sync_tool_files_and_half_written_archives_are_ignored(self):
        mine = self.backup()
        directory = mine.path.parent
        stem = mine.name.removesuffix("@desk.zip")
        artifacts = [
            f".syncthing.{stem}@laptop.zip.tmp",
            f"~syncthing~{stem}@laptop.zip.tmp",
            f"{stem}@laptop.sync-conflict-20261125-101010-ABCDEFG.zip",
            f"{stem}@desk (conflicted copy 2026-11-25 101010).zip",
            f"{stem}@desk (Bob's conflicted copy 2026-11-25).zip",
            f".{stem}@laptop.zip.~1a2b3c",
            f"{stem}@laptop.zip.part",
            f"{stem}@laptop.zip.partial",
        ]
        for name in artifacts:
            self.assertTrue(is_sync_artifact(name), name)
            shutil.copy(mine.path, directory / name)
        self.assertFalse(is_sync_artifact(mine.name))
        data = mine.path.read_bytes()
        half = directory / f"{stem}-2@laptop.zip"
        half.write_bytes(data[: len(data) // 2])
        damaged_own = directory / f"{stem}-3@desk.zip"
        damaged_own.write_bytes(data[: len(data) // 2])

        listed = [info.path for info in list_backups(GAME_KEY, location=self.location)]
        # This computer's damaged archive stays listed so it can be deleted.
        self.assertEqual(sorted(listed), sorted([mine.path, damaged_own]))
        with self.assertRaisesRegex(ValueError, "not a save backup"):
            delete_backup(GAME_KEY, directory / artifacts[2], location=self.location)
        self.assertEqual(
            save_backups.prune_backups(GAME_KEY, 1, location=self.location),
            [damaged_own],
        )
        for name in artifacts:
            self.assertTrue((directory / name).exists(), name)
        self.assertTrue(half.exists())

    def test_missing_folder_is_never_created(self):
        missing = BackupLocation.from_text(str(self.root / "Unplugged" / "Sync"))
        self.assertIn("not available", missing.problem())
        with self.assertRaises(BackupLocationUnavailable):
            create_backup(
                GAME_KEY, self.settings, self.prefix, "manual", location=missing
            )
        enabled = {**self.settings, "backup_before_launch": True}
        with self.assertRaises(BackupLocationUnavailable):
            backup_before_launch(GAME_KEY, enabled, self.prefix, location=missing)
        self.assertFalse((self.root / "Unplugged").exists())

    def test_empty_unmarked_mount_point_is_unavailable(self):
        mount = self.root / "media" / "usb"
        mount.mkdir(parents=True)
        location = BackupLocation.from_text(str(mount))
        self.assertIn("may not be mounted", location.problem())
        with self.assertRaises(BackupLocationUnavailable):
            create_backup(
                GAME_KEY, self.settings, self.prefix, "manual", location=location
            )
        self.assertEqual(list(mount.iterdir()), [])
        # Choosing the folder marks it; then it works.
        self.assertTrue(mark_location(mount))
        self.assertEqual(location.problem(), "")
        self.assertIsNotNone(
            create_backup(
                GAME_KEY, self.settings, self.prefix, "manual", location=location
            )
        )

    def test_used_unmarked_folder_is_available_and_gets_marked(self):
        folder = self.root / "Dropbox"
        write(folder / "notes.txt", "x")
        location = BackupLocation.from_text(str(folder))
        self.assertEqual(location.problem(), "")
        self.assertIsNotNone(
            create_backup(
                GAME_KEY, self.settings, self.prefix, "manual", location=location
            )
        )
        self.assertTrue((folder / LOCATION_MARKER).is_file())

    def test_relative_folder_is_unavailable(self):
        self.assertIn("full path", BackupLocation.from_text("Sync").problem())


class LaunchTests(SyncTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def window(self, global_location: str):
        window = MagicMock()
        window._save_backup_settings.return_value = normalize_backup_settings(
            {**self.settings, "backup_before_launch": True}
        )
        window.store.settings = {"save_backup_location": global_location}
        return window

    def game(self) -> GameEntry:
        return GameEntry(
            GameSource.STEAM, 4242, "Foo", self.root / "steam", self.root / "library"
        )

    def test_prefix_storage_backs_up_to_the_global_folder(self):
        window = self.window(str(self.sync))
        window.store.data = {
            "games": {
                GAME_KEY: {"save_backups": self.settings},
                "steam:/other:1": {
                    "save_backups": {**self.settings, "location": "/games"}
                },
            }
        }
        window.games = []
        with (
            patch("proton_launcher.ui.PrefixStorageDialog") as dialog,
            patch("proton_launcher.ui.profile_prefix_owners", return_value=[]),
        ):
            dialog.return_value.log = []
            dialog.return_value.changed = False
            MainWindow.open_prefix_storage(window)
        backup_settings = dialog.call_args.kwargs["backup_settings"]
        self.assertEqual(backup_settings(GAME_KEY)["location"], str(self.sync))
        self.assertEqual(backup_settings("steam:/other:1")["location"], "/games")
        self.assertEqual(backup_settings(GAME_KEY)["paths"], self.settings["paths"])

    def test_unavailable_folder_warns_and_launches(self):
        missing = str(self.root / "Unplugged")
        for interactive in (True, False):
            window = self.window(missing)
            with patch.object(QMessageBox, "warning") as warning:
                self.assertTrue(
                    MainWindow._backup_saves_before_launch(
                        window, self.game(), self.prefix, interactive
                    )
                )
            warning.assert_not_called()
            self.assertIn("Save backup skipped", window._log.call_args.args[0])
            self.assertIn(missing, window._log.call_args.args[0])
        self.assertFalse(Path(missing).exists())
        self.assertFalse((self.root / "data").exists())

    def test_launch_backup_uses_the_global_folder(self):
        window = self.window(str(self.sync))
        self.assertTrue(
            MainWindow._backup_saves_before_launch(window, self.game(), self.prefix)
        )
        backups = list_backups(GAME_KEY, location=self.location)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].reason, "before-launch")


class MoveTests(SyncTestCase):
    def default_backups(self, count: int = 2) -> list:
        created = []
        for _ in range(count):
            self.change()
            created.append(
                create_backup(GAME_KEY, self.settings, self.prefix, "manual")
            )
        return created

    def test_move_from_default_to_sync_folder(self):
        originals = self.default_backups()
        hashes = sorted(digest(info.path) for info in originals)
        report = move_backups([GAME_KEY], BackupLocation.default(), self.location)
        self.assertEqual(len(report.moved), 2)
        self.assertEqual(report.left_behind, [])
        for info in originals:
            self.assertFalse(info.path.exists())
        self.assertFalse(backup_directory(GAME_KEY).exists())
        moved = list_backups(GAME_KEY, location=self.location)
        self.assertEqual(sorted(digest(info.path) for info in moved), hashes)
        self.assertTrue(all(info.name.endswith("@desk.zip") for info in moved))
        self.assertTrue(all(info.local for info in moved))
        self.assertEqual(
            [
                path.name
                for path in moved[0].path.parent.iterdir()
                if path.suffix != ".zip"
            ],
            [],
        )

        # And back again: names keep their tag.
        report = move_backups([GAME_KEY], self.location, BackupLocation.default())
        self.assertEqual(len(report.moved), 2)
        self.assertEqual(len(list_backups(GAME_KEY)), 2)
        self.assertEqual(list_backups(GAME_KEY, location=self.location), [])

    def test_other_computers_backups_stay_in_the_shared_folder(self):
        mine = self.backup()
        self.change()
        theirs = self.backup_as("laptop")
        other = self.root / "Nextcloud"
        other.mkdir()
        mark_location(other)
        destination = BackupLocation.from_text(str(other))
        report = move_backups([GAME_KEY], self.location, destination)
        self.assertEqual([path.name for path in report.moved], [mine.name])
        self.assertFalse(mine.path.exists())
        self.assertTrue(theirs.path.exists())

    def test_failed_verification_rolls_back_everything(self):
        originals = self.default_backups(3)
        real = save_backups._file_digest
        calls = []

        def flaky(path):
            calls.append(path)
            return "bad" if len(calls) == 2 else real(path)

        with (
            patch.object(save_backups, "_file_digest", side_effect=flaky),
            self.assertRaisesRegex(BackupMoveError, "Nothing was moved"),
        ):
            move_backups([GAME_KEY], BackupLocation.default(), self.location)
        for info in originals:
            self.assertTrue(info.path.exists())
        self.assertEqual(list_backups(GAME_KEY, location=self.location), [])
        self.assertEqual(
            [path.name for path in self.sync.rglob("*") if path.is_file()],
            [LOCATION_MARKER],
        )

    def test_cancel_and_unavailable_destination_move_nothing(self):
        originals = self.default_backups()
        with self.assertRaisesRegex(BackupMoveError, "cancelled"):
            move_backups(
                [GAME_KEY],
                BackupLocation.default(),
                self.location,
                cancelled=lambda: True,
            )
        missing = BackupLocation.from_text(str(self.root / "gone"))
        with self.assertRaisesRegex(BackupMoveError, "not available"):
            move_backups([GAME_KEY], BackupLocation.default(), missing)
        self.assertFalse((self.root / "gone").exists())
        for info in originals:
            self.assertTrue(info.path.exists())

    def test_existing_copies_are_reused_and_conflicts_get_a_new_name(self):
        same, different = self.default_backups()
        directory = self.location.prepare_game_directory(GAME_KEY)
        shutil.copy(same.path, directory / same.name.replace(".zip", "@desk.zip"))
        (directory / different.name.replace(".zip", "@desk.zip")).write_bytes(b"x")
        report = move_backups([GAME_KEY], BackupLocation.default(), self.location)
        self.assertEqual(report.already_present, 1)
        self.assertEqual(
            [path.name for path in report.moved],
            [different.name.replace(".zip", "-2@desk.zip")],
        )
        self.assertFalse(same.path.exists())
        self.assertFalse(different.path.exists())

    def test_progress_is_reported(self):
        self.default_backups(2)
        seen = []
        move_backups(
            [GAME_KEY],
            BackupLocation.default(),
            self.location,
            progress=lambda done, total: seen.append((done, total)),
        )
        self.assertEqual(seen, [(0, 2), (1, 2), (2, 2)])

    def test_original_is_kept_when_its_copy_was_pruned_meanwhile(self):
        older, newer = self.default_backups(2)
        directory = backup_directory(GAME_KEY, self.location)

        def concurrent_prune(done, total):
            # A backup written to the destination now prunes the older copy
            # before the move deletes the originals.
            if done == total:
                for path in directory.glob(older.name.replace(".zip", "*")):
                    path.unlink()

        report = move_backups(
            [GAME_KEY],
            BackupLocation.default(),
            self.location,
            progress=concurrent_prune,
        )
        self.assertTrue(older.path.exists())
        self.assertFalse(newer.path.exists())
        self.assertEqual(report.left_behind, [older.path])
        self.assertEqual(
            [path.name for path in report.moved],
            [newer.name.replace(".zip", "@desk.zip")],
        )


class DialogTests(SyncTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def game(self) -> GameEntry:
        return GameEntry(
            GameSource.STEAM, 4242, "Foo", self.root / "steam", self.root / "library"
        )

    def test_listing_labels_computers(self):
        self.backup()
        self.change()
        self.backup_as("laptop")
        dialog = SaveBackupDialog(
            self.game(), self.prefix, self.settings, global_location=str(self.sync)
        )
        self.addCleanup(dialog.deleteLater)
        table = dialog.backup_table
        self.assertFalse(table.isColumnHidden(MACHINE_COLUMN))
        self.assertEqual(
            [table.item(row, MACHINE_COLUMN).text() for row in range(2)],
            ["laptop", THIS_COMPUTER],
        )
        default = SaveBackupDialog(self.game(), self.prefix, self.settings)
        self.addCleanup(default.deleteLater)
        self.assertTrue(default.backup_table.isColumnHidden(MACHINE_COLUMN))

    def test_unavailable_folder_is_reported_in_the_dialog(self):
        dialog = SaveBackupDialog(
            self.game(),
            self.prefix,
            self.settings,
            global_location=str(self.root / "gone"),
        )
        self.addCleanup(dialog.deleteLater)
        self.assertIn("not available", dialog.status.text())
        with patch.object(QMessageBox, "warning") as warning:
            dialog._open_folder()
        warning.assert_called_once()
        self.assertFalse((self.root / "gone").exists())

    def test_confirm_moves_only_when_asked(self):
        originals = [create_backup(GAME_KEY, self.settings, self.prefix, "manual")]
        default = BackupLocation.default()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            self.assertFalse(
                confirm_backup_location_change(None, [GAME_KEY], "", str(self.sync))
            )
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.assertTrue(
                confirm_backup_location_change(None, [GAME_KEY], "", str(self.sync))
            )
        self.assertTrue(originals[0].path.exists())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(
                confirm_backup_location_change(None, [GAME_KEY], default, self.location)
            )
        self.assertFalse(originals[0].path.exists())
        self.assertEqual(len(list_backups(GAME_KEY, location=self.location)), 1)
        # Nothing left to move: no question.
        with patch.object(QMessageBox, "question") as question:
            self.assertTrue(
                confirm_backup_location_change(None, [GAME_KEY], "", str(self.sync))
            )
        question.assert_not_called()

    def test_confirm_refuses_an_unusable_folder(self):
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(
                confirm_backup_location_change(
                    None, [GAME_KEY], "", str(self.root / "gone")
                )
            )
        warning.assert_called_once()

    def test_failed_move_keeps_the_dialog_open(self):
        key = self.game().key
        create_backup(key, self.settings, self.prefix, "manual")
        dialog = SaveBackupDialog(self.game(), self.prefix, self.settings)
        self.addCleanup(dialog.deleteLater)
        dialog.location_field.set_value(str(self.sync))
        self.assertFalse(dialog.location_note.isHidden())
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(save_backups, "_file_digest", return_value="bad"),
        ):
            dialog.accept()
        warning.assert_called_once()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(len(list_backups(key)), 1)

    def test_per_game_folder_moves_on_save(self):
        key = self.game().key
        create_backup(key, self.settings, self.prefix, "manual")
        dialog = SaveBackupDialog(self.game(), self.prefix, self.settings)
        self.addCleanup(dialog.deleteLater)
        dialog.location_field.set_value(str(self.sync))
        # Until Save, the dialog still works with the saved folder.
        self.assertEqual(dialog.backup_table.rowCount(), 1)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.settings()["location"], str(self.sync))
        self.assertEqual(list_backups(key), [])
        self.assertEqual(len(list_backups(key, location=self.location)), 1)

    def test_games_using_global_location(self):
        games = {
            "a": {"save_backups": {"paths": ["x"]}},
            "b": {"save_backups": {"location": "/elsewhere"}},
            "c": {},
            "d": "broken",
        }
        self.assertEqual(games_using_global_location(games), ["a", "c", "d"])


class SettingsDialogTests(SyncTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        from proton_launcher.profiles import ConfigStore
        from proton_launcher.settings_dialog import SettingsDialog

        store = ConfigStore(self.root / "config.json")
        store.game_data(GAME_KEY)["save_backups"] = dict(self.settings)
        refreshed = []
        dialog = SettingsDialog(
            store, [], "", [], [], "systemd", lambda: refreshed.append(True)
        )
        self.addCleanup(dialog.deleteLater)
        return store, dialog, refreshed

    def test_global_folder_change_moves_backups_and_saves(self):
        original = create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        store, dialog, refreshed = self.make()
        self.assertEqual(dialog.backup_folder.value(), "")
        self.assertTrue(dialog.check_proton_updates.isChecked())
        dialog.backup_folder.set_value(str(self.sync))
        dialog.check_proton_updates.setChecked(False)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dialog._save()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(refreshed, [True])
        self.assertEqual(store.settings["save_backup_location"], str(self.sync))
        self.assertIs(store.settings["check_proton_updates"], False)
        self.assertFalse(original.path.exists())
        self.assertEqual(len(list_backups(GAME_KEY, location=self.location)), 1)

    def test_cancelled_move_keeps_the_old_folder(self):
        create_backup(GAME_KEY, self.settings, self.prefix, "manual")
        store, dialog, refreshed = self.make()
        dialog.backup_folder.set_value(str(self.sync))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            dialog._save()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(refreshed, [])
        self.assertEqual(store.settings["save_backup_location"], "")
        self.assertEqual(len(list_backups(GAME_KEY)), 1)


class ConfigTests(unittest.TestCase):
    def test_backup_location_setting_default_and_repair(self):
        from proton_launcher.profiles import ConfigValidator, default_config

        config = default_config()
        self.assertEqual(config["settings"]["save_backup_location"], "")
        config["settings"]["save_backup_location"] = 7
        report = ConfigValidator.validate(config)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.repaired["settings"]["save_backup_location"], "")


if __name__ == "__main__":
    unittest.main()
