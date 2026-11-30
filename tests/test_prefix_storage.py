# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher.models import GameEntry, GameSource  # noqa: E402
from proton_launcher.prefix_storage import (  # noqa: E402
    StorageEntry,
    StorageError,
    check_prefix_deletion,
    clear_shader_cache,
    collect_entries,
    delete_prefix,
    measure_entries,
    measure_tree,
    processes_using,
    protected_paths,
    running_sessions,
)
from proton_launcher.sessions import SessionRecord  # noqa: E402

DATA = os.urandom(256 * 1024)


def write_manifest(library: Path, app_id: int, name: str, install_dir: str) -> None:
    (library / "steamapps" / f"appmanifest_{app_id}.acf").write_text(
        '"AppState"\n{\n'
        f'\t"appid"\t"{app_id}"\n\t"name"\t"{name}"\n'
        f'\t"installdir"\t"{install_dir}"\n}}\n'
    )


def make_prefix(path: Path, version: str = "GE-Proton10-1") -> Path:
    (path / "pfx" / "drive_c").mkdir(parents=True)
    (path / "pfx" / "system.reg").write_text("WINE REGISTRY Version 2\n")
    (path / "version").write_text(version + "\n")
    (path / "pfx" / "dosdevices").mkdir()
    (path / "pfx" / "dosdevices" / "z:").symlink_to("/")
    return path


def fake_process(proc: Path, pid: int, *variables: str) -> None:
    folder = proc / str(pid)
    folder.mkdir(parents=True)
    (folder / "environ").write_bytes(
        b"\0".join(item.encode() for item in ("HOME=/x", *variables)) + b"\0"
    )
    (folder / "comm").write_text("game.exe\n")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name).resolve()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp / "home"),
                "XDG_DATA_HOME": str(self.tmp / "data"),
                "XDG_STATE_HOME": str(self.tmp / "state"),
            },
        )
        self.environment.start()
        (self.tmp / "home").mkdir()
        self.steam = self.tmp / "Steam"
        self.library = self.tmp / "Library"
        self.steamapps = self.library / "steamapps"
        self.compatdata = self.steamapps / "compatdata"
        self.shadercache = self.steamapps / "shadercache"
        for folder in (self.steam, self.compatdata, self.shadercache):
            folder.mkdir(parents=True)
        self.install = self.steamapps / "common" / "Example"
        self.install.mkdir(parents=True)
        write_manifest(self.library, 42, "Example", "Example")
        self.game = GameEntry(
            GameSource.STEAM, 42, "Example", self.steam, self.library, self.install
        )
        self.proc = self.tmp / "proc"
        self.proc.mkdir()

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def protected(self):
        return protected_paths([self.game], [self.library], [self.steam])

    def entry(self, entries, app_id) -> StorageEntry:
        return next(entry for entry in entries if entry.app_id == app_id)


class MeasureTreeTests(Fixture):
    def test_hard_links_count_once_and_symlinks_are_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        for number in range(8):
            (outside / f"big{number}").write_bytes(DATA)
        plain = self.tmp / "plain"
        plain.mkdir()
        (plain / "file").write_bytes(DATA)
        linked = self.tmp / "linked"
        linked.mkdir()
        (linked / "file").write_bytes(DATA)
        os.link(linked / "file", linked / "second")
        os.link(linked / "file", linked / "third")
        (linked / "to-outside").symlink_to(outside)
        (linked / "to-root").symlink_to("/")

        plain_size = measure_tree(plain)
        linked_size = measure_tree(linked)
        outside_size = measure_tree(outside)

        self.assertGreaterEqual(plain_size.bytes, len(DATA))
        # Hard links add nothing; two symlinks add at most a few blocks.
        self.assertLess(linked_size.bytes - plain_size.bytes, 64 * 1024)
        self.assertLess(linked_size.bytes, outside_size.bytes)
        # The hard-linked file once, plus the two symlinks.
        self.assertEqual(linked_size.files, 3)

    def test_shared_hard_links_count_once_across_trees(self):
        first, second = self.tmp / "first", self.tmp / "second"
        first.mkdir()
        second.mkdir()
        (first / "file").write_bytes(DATA)
        os.link(first / "file", second / "file")
        seen: set = set()
        a = measure_tree(first, seen)
        b = measure_tree(second, seen)
        self.assertGreaterEqual(b.bytes, len(DATA))
        self.assertGreaterEqual(a.unique, len(DATA))
        self.assertLess(b.unique, len(DATA))

    def test_prefix_dosdevices_link_to_root_is_not_followed(self):
        prefix = make_prefix(self.compatdata / "42")
        start = time.monotonic()
        size = measure_tree(prefix)
        self.assertLess(time.monotonic() - start, 5)
        self.assertLess(size.bytes, 1024 * 1024)

    def test_measure_entries_reads_proton_version(self):
        make_prefix(self.compatdata / "42", "GE-Proton9-5")
        (self.shadercache / "42").mkdir()
        (self.shadercache / "42" / "cache").write_bytes(DATA)
        entries = collect_entries([self.game], {}, [self.library])
        measure_entries(entries, [])
        entry = self.entry(entries, 42)
        self.assertTrue(entry.measured)
        self.assertEqual(entry.proton, "GE-Proton9-5")
        self.assertGreaterEqual(entry.shader_size, len(DATA))
        self.assertGreater(entry.modified, 0)


class OwnerTests(Fixture):
    def test_owner_resolution(self):
        for app_id in (42, 0, 1493710, 555, 777, 888):
            make_prefix(self.compatdata / str(app_id))
        (self.compatdata / "not-a-number").mkdir()
        write_manifest(self.library, 555, "Old Game", "OldGame")
        write_manifest(self.library, 888, "Proton 9.0", "Proton 9.0")
        (self.shadercache / "42").mkdir()
        (self.shadercache / "999").mkdir()
        custom = make_prefix(self.tmp / "prefixes" / "custom")
        orphan = make_prefix(self.tmp / "prefixes" / "orphan")
        overrides = {
            self.game.key: str(custom),
            "steam:/gone:31337": str(orphan),
        }

        entries = collect_entries([self.game], overrides, [self.library])

        game = self.entry(entries, 42)
        self.assertEqual(game.names, ["Example"])
        self.assertTrue(game.installed)
        self.assertEqual(game.shader_cache, self.shadercache / "42")
        self.assertEqual(game.prefix_root, self.compatdata)
        self.assertTrue(self.entry(entries, 0).tool)
        self.assertTrue(self.entry(entries, 1493710).tool)
        self.assertEqual(self.entry(entries, 1493710).name, "Proton Experimental")
        self.assertTrue(self.entry(entries, 888).tool)
        old = self.entry(entries, 555)
        self.assertEqual(
            (old.name, old.installed, old.tool), ("Old Game", False, False)
        )
        self.assertEqual(self.entry(entries, 777).name, "Uninstalled game (ID 777)")
        shader_only = self.entry(entries, 999)
        self.assertIsNone(shader_only.prefix)
        self.assertEqual(shader_only.name, "Uninstalled game (ID 999)")
        by_prefix = {entry.prefix: entry for entry in entries}
        self.assertEqual(by_prefix[custom].names, ["Example"])
        self.assertIsNone(by_prefix[custom].prefix_root)
        self.assertEqual(by_prefix[orphan].game_keys, ["steam:/gone:31337"])
        self.assertEqual(by_prefix[orphan].name, "Uninstalled game (ID 31337)")
        self.assertEqual(len(entries), 9)

    def test_launcher_managed_prefix_comes_from_game_entries(self):
        managed = make_prefix(self.tmp / "managed" / "game")

        class ManagedGame(GameEntry):
            @property
            def default_prefix(self) -> Path:
                return managed

        game = ManagedGame(GameSource.SHORTCUT, 5, "Managed", self.steam, self.tmp)
        entries = collect_entries([game], {}, [self.library])
        self.assertEqual([(e.prefix, e.name) for e in entries], [(managed, "Managed")])


class DeletionGuardTests(Fixture):
    def test_tool_prefixes_are_never_deleted(self):
        for app_id in (0, 1628350):
            make_prefix(self.compatdata / str(app_id))
        entries = collect_entries([], {}, [self.library])
        for entry in entries:
            with self.assertRaisesRegex(StorageError, "Steam tool"):
                delete_prefix(entry, self.protected(), proc_root=self.proc)
            self.assertTrue(entry.prefix.is_dir())

    def test_symlinked_prefix_outside_library_is_not_followed(self):
        target = make_prefix(self.tmp / "elsewhere" / "123")
        (target / "precious").write_text("keep")
        (self.compatdata / "123").symlink_to(target)
        entries = collect_entries([], {}, [self.library])
        entry = self.entry(entries, 123)
        with self.assertRaisesRegex(StorageError, "symbolic link"):
            delete_prefix(entry, self.protected(), proc_root=self.proc)
        self.assertEqual((target / "precious").read_text(), "keep")

    def test_linked_override_prefix_is_not_deleted_through(self):
        target = make_prefix(self.tmp / "elsewhere" / "custom")
        (target / "precious").write_text("keep")
        link = self.tmp / "home" / "custom-prefix"
        link.symlink_to(target)
        # Once for a loaded game, once for an override left by a removed game.
        for games, overrides in (
            ([self.game], {self.game.key: str(link)}),
            ([], {"steam:999": str(link)}),
        ):
            with self.subTest(loaded=bool(games)):
                entries = collect_entries(games, overrides, [self.library])
                entry = {entry.prefix: entry for entry in entries}[link]
                with self.assertRaisesRegex(StorageError, "symbolic link"):
                    delete_prefix(entry, self.protected(), proc_root=self.proc)
                self.assertTrue(link.is_symlink())
                self.assertEqual((target / "precious").read_text(), "keep")

    def test_deleting_does_not_follow_links_inside_the_prefix(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        prefix = make_prefix(self.compatdata / "777")
        (prefix / "pfx" / "dosdevices" / "d:").symlink_to(outside)
        entry = self.entry(collect_entries([], {}, [self.library]), 777)
        removed = delete_prefix(entry, self.protected(), proc_root=self.proc)
        self.assertEqual(removed, prefix)
        self.assertFalse(prefix.exists())
        self.assertEqual((outside / "keep").read_text(), "keep")
        self.assertIsNone(entry.prefix)

    def test_library_prefix_must_be_inside_compatdata(self):
        stray = make_prefix(self.tmp / "stray" / "42")
        entry = StorageEntry(["Fake"], app_id=42, library=self.library, prefix=stray)
        entry.prefix_root = self.compatdata
        with self.assertRaisesRegex(StorageError, "not a prefix inside"):
            check_prefix_deletion(entry, self.protected())

    def test_custom_prefix_guards(self):
        not_prefix = self.tmp / "home" / "Documents"
        not_prefix.mkdir()
        entry = StorageEntry(["Game"], prefix=not_prefix)
        with self.assertRaisesRegex(StorageError, "does not look like"):
            check_prefix_deletion(entry, self.protected())
        # A prefix override pointing at a folder that holds the game itself.
        container = make_prefix(self.tmp / "container")
        game = GameEntry(
            GameSource.SHORTCUT,
            7,
            "Inside",
            self.steam,
            self.library,
            container / "Game",
        )
        protected = protected_paths([game], [self.library], [self.steam])
        entry = StorageEntry(["Inside"], prefix=container)
        with self.assertRaisesRegex(StorageError, "contains"):
            check_prefix_deletion(entry, protected)
        self.assertTrue(container.is_dir())

    def test_running_session_blocks_deletion(self):
        prefix = make_prefix(self.compatdata / "42")
        entry = self.entry(collect_entries([self.game], {}, [self.library]), 42)
        by_prefix = SessionRecord("a", "primary", "other", "Other", str(prefix), "pg")
        by_game = SessionRecord("b", "tool", self.game.key, "Example", "", "pg")
        unrelated = SessionRecord("c", "primary", "x", "X", str(self.tmp), "pg")
        self.assertEqual(len(running_sessions(entry, [by_prefix, by_game])), 2)
        self.assertEqual(running_sessions(entry, [unrelated]), [])
        with self.assertRaisesRegex(StorageError, "in use"):
            delete_prefix(entry, self.protected(), [by_prefix], self.proc)
        self.assertTrue(prefix.is_dir())

    def test_running_processes_block_deletion(self):
        prefix = make_prefix(self.compatdata / "555")
        entry = self.entry(collect_entries([], {}, [self.library]), 555)
        fake_process(self.proc, 10, f"STEAM_COMPAT_DATA_PATH={self.tmp}/other")
        self.assertEqual(processes_using(entry, self.proc), [])
        fake_process(self.proc, 11, f"WINEPREFIX={prefix}/pfx")
        self.assertEqual(processes_using(entry, self.proc), ["Process 11: game.exe"])
        with self.assertRaisesRegex(StorageError, "Process 11"):
            delete_prefix(entry, self.protected(), proc_root=self.proc)
        self.assertTrue(prefix.is_dir())

    def test_steam_app_id_and_shader_path_count_as_in_use(self):
        (self.shadercache / "555").mkdir()
        entry = self.entry(collect_entries([], {}, [self.library]), 555)
        fake_process(self.proc, 12, "STEAM_COMPAT_APP_ID=555")
        with self.assertRaisesRegex(StorageError, "running"):
            clear_shader_cache(entry, proc_root=self.proc)
        (self.proc / "12" / "environ").write_bytes(
            f"STEAM_COMPAT_SHADER_PATH={self.shadercache}/555\0".encode()
        )
        with self.assertRaisesRegex(StorageError, "running"):
            clear_shader_cache(entry, proc_root=self.proc)
        (self.proc / "12" / "environ").write_bytes(b"STEAM_COMPAT_APP_ID=5550\0")
        clear_shader_cache(entry, proc_root=self.proc)
        self.assertFalse((self.shadercache / "555").exists())

    def test_symlinked_shader_cache_is_refused(self):
        target = self.tmp / "cache-target"
        target.mkdir()
        (self.shadercache / "42").symlink_to(target)
        entry = self.entry(collect_entries([self.game], {}, [self.library]), 42)
        with self.assertRaisesRegex(StorageError, "symbolic link"):
            clear_shader_cache(entry, proc_root=self.proc)
        self.assertTrue(target.is_dir())


class DialogTests(Fixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_idle(self, dialog):
        self.app.processEvents()
        deadline = time.monotonic() + 10
        while dialog.is_busy() and time.monotonic() < deadline:
            QThreadPool.globalInstance().waitForDone(50)
            self.app.processEvents()
        self.app.processEvents()
        self.assertFalse(dialog.is_busy())

    def make_dialog(self, records=()):
        from proton_launcher.prefix_storage_dialog import PrefixStorageDialog

        dialog = PrefixStorageDialog(
            [self.game],
            {},
            [self.library],
            [],
            steam_roots=[self.steam],
            sessions_provider=lambda: list(records),
            backup_settings=lambda _key: {"paths": [], "keep": 3},
            proc_root=self.proc,
        )
        self.addCleanup(dialog.deleteLater)
        self.wait_idle(dialog)
        return dialog

    def select(self, dialog, app_id):
        index = next(
            number
            for number, entry in enumerate(dialog.entries)
            if entry.app_id == app_id
        )
        dialog.tree.setCurrentItem(dialog.items[index])
        return dialog.entries[index]

    def test_dialog_lists_entries_and_guards_buttons(self):
        make_prefix(self.compatdata / "42")
        (self.compatdata / "42" / "data").write_bytes(DATA)
        make_prefix(self.compatdata / "777")
        make_prefix(self.compatdata / "1493710")
        (self.shadercache / "42").mkdir()
        dialog = self.make_dialog()

        self.assertTrue(dialog.scan_complete)
        self.assertEqual(dialog.tree.topLevelItemCount(), 3)
        self.assertIn("3 prefixes", dialog.totals_label.text())
        self.assertIn("1 shader cache:", dialog.totals_label.text())
        self.assertTrue(all(entry.measured for entry in dialog.entries))

        dialog.tree.sortByColumn(2, dialog.tree.header().sortIndicatorOrder())
        self.select(dialog, 42)
        self.assertFalse(dialog.delete_button.isEnabled())
        self.assertTrue(dialog.clear_shader_button.isEnabled())
        dialog.allow_installed.setChecked(True)
        self.assertTrue(dialog.delete_button.isEnabled())
        self.select(dialog, 1493710)
        self.assertFalse(dialog.delete_button.isEnabled())
        self.assertIn("Steam tool", dialog.delete_button.toolTip())
        dialog.allow_installed.setChecked(False)
        self.select(dialog, 777)
        self.assertTrue(dialog.delete_button.isEnabled())

        with patch.object(dialog, "confirm_delete", return_value="delete"):
            dialog.delete_selected_prefix()
        self.wait_idle(dialog)
        self.assertFalse((self.compatdata / "777").exists())
        self.assertTrue(dialog.changed)
        self.assertEqual(dialog.tree.topLevelItemCount(), 2)
        dialog.reject()

    def test_dialog_refuses_prefix_in_use(self):
        prefix = make_prefix(self.compatdata / "777")
        record = SessionRecord("a", "primary", "x", "Game", str(prefix), "pg")
        dialog = self.make_dialog([record])
        self.select(dialog, 777)
        with (
            patch.object(dialog, "confirm_delete") as confirm,
            patch("proton_launcher.prefix_storage_dialog.QMessageBox.warning") as warn,
        ):
            dialog.delete_selected_prefix()
        confirm.assert_not_called()
        warn.assert_called_once()
        self.assertTrue(prefix.is_dir())

    def test_main_window_opens_prefix_storage(self):
        from proton_launcher.profiles import ConfigStore
        from proton_launcher.ui import MainWindow

        with patch.dict(
            os.environ,
            {
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        ):
            window = MainWindow(ConfigStore(self.tmp / "config.json"))
            try:
                actions = [
                    action.text()
                    for menu in window.menuBar().actions()
                    if menu.text() == "Tools"
                    for action in menu.menu().actions()
                ]
                self.assertIn("Prefix storage…", actions)
                window.games = [self.game]
                window.libraries = [self.library]
                with patch(
                    "proton_launcher.ui.PrefixStorageDialog.exec", return_value=0
                ) as run:
                    window.open_prefix_storage()
                run.assert_called_once()
                self.app.processEvents()
                QThreadPool.globalInstance().waitForDone(5000)
                self.app.processEvents()
            finally:
                window._force_quit = True
                window.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
