# SPDX-License-Identifier: GPL-3.0-only
"""Profile prefixes: resolution, copying, storage, transfer and the UI."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from proton_launcher import prefix_copy  # noqa: E402
from proton_launcher.diagnostics import (  # noqa: E402
    CommandOutput,
    DiagnosticContext,
    Status,
    check_prefix,
    run_diagnostics,
)
from proton_launcher.mod_managers import MANAGERS, manager_profile  # noqa: E402
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    LaunchSpec,
    ProtonInstallation,
)
from proton_launcher.prefix_copy import (  # noqa: E402
    MARKER_NAME,
    TEMP_PREFIX,
    CopyCancelled,
    PrefixCopyError,
    copy_prefix,
    delete_profile_copy,
    plan_copy,
)
from proton_launcher.prefix_storage import (  # noqa: E402
    StorageError,
    collect_entries,
    delete_prefix,
    in_use,
)
from proton_launcher.profile_prefix import (  # noqa: E402
    KIND_COPY,
    badge,
    check_existing_folder,
    create_empty_prefix,
    launch_prefix,
    managed_destination,
    other_users,
    profile_prefix_owners,
    profile_prefix_root,
    protontricks_problem,
    read_marker,
    steam_launch_problem,
)
from proton_launcher.profile_transfer import (  # noqa: E402
    export_profile,
    import_profile,
)
from proton_launcher.profiles import ConfigStore, ConfigValidator  # noqa: E402
from proton_launcher.runner import (  # noqa: E402
    build_followup_launch_spec,
    build_launch_spec,
    build_steam_launch_spec,
    build_wemod_launch_spec,
)
from proton_launcher.sessions import SessionKind, SessionRecord  # noqa: E402
from proton_launcher.ui import MainWindow  # noqa: E402

MTIME = 1_600_000_000_123_456_789


def make_prefix(path: Path, version: str = "GE-Proton10-1") -> Path:
    """A small Proton compatibility folder with the usual links."""
    pfx = path / "pfx"
    drive_c = pfx / "drive_c"
    (drive_c / "windows" / "system32").mkdir(parents=True)
    (drive_c / "windows" / "system32" / "kernel32.dll").write_bytes(b"MZ" * 4096)
    (pfx / "system.reg").write_text("WINE REGISTRY Version 2\n")
    (path / "version").write_text(version + "\n")
    dosdevices = pfx / "dosdevices"
    dosdevices.mkdir()
    (dosdevices / "c:").symlink_to("../drive_c")
    (dosdevices / "z:").symlink_to("/")
    return path


def touch_tree(root: Path) -> None:
    for directory, folders, files in os.walk(root, topdown=False):
        for name in [*files, *folders]:
            os.utime(Path(directory) / name, ns=(MTIME, MTIME), follow_symlinks=False)
    os.utime(root, ns=(MTIME, MTIME))


def leftovers(parent: Path) -> list[str]:
    return [item.name for item in parent.iterdir() if item.name.startswith(TEMP_PREFIX)]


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
        self.root = profile_prefix_root()
        self.library = self.tmp / "Library"
        self.game = GameEntry(
            GameSource.STEAM,
            440,
            "Example",
            self.tmp / "Steam",
            self.library,
            install_dir=self.library / "steamapps" / "common" / "Example",
        )
        self.game.install_dir.mkdir(parents=True)
        self.source = make_prefix(self.game.default_prefix)

    def tearDown(self):
        self.environment.stop()
        for directory, folders, _files in os.walk(self.tmp):
            for name in folders:
                path = Path(directory) / name
                if not path.is_symlink():
                    path.chmod(0o755)
        self.directory.cleanup()


# Copying --------------------------------------------------------------------


class CopyTests(Fixture):
    def build_rich_prefix(self) -> None:
        drive_c = self.source / "pfx" / "drive_c"
        saves = drive_c / "users" / "steamuser" / "Saved Games"
        saves.mkdir(parents=True)
        (saves / "slot1.sav").write_bytes(b"save" * 100)
        os.link(saves / "slot1.sav", saves / "slot1-link.sav")
        (saves / "latest").symlink_to("slot1.sav")
        (saves / "folder-link").symlink_to("../../..")
        tool = drive_c / "tool.exe"
        tool.write_bytes(b"MZtool")
        tool.chmod(0o755)
        readonly = drive_c / "readonly.txt"
        readonly.write_text("keep")
        readonly.chmod(0o444)
        locked = drive_c / "locked"
        locked.mkdir()
        (locked / "inside.txt").write_text("inside")
        # Shader caches are left out of the copy.
        (self.source / "shadercache" / "dxvk").mkdir(parents=True)
        (self.source / "shadercache" / "dxvk" / "cache.bin").write_bytes(b"x" * 10)
        d3d = drive_c / "users" / "steamuser" / "AppData" / "Local" / "D3DSCache"
        d3d.mkdir(parents=True)
        (d3d / "blob").write_bytes(b"y")
        touch_tree(self.source)
        locked.chmod(0o555)

    def test_copy_preserves_links_hard_links_permissions_and_times(self):
        self.build_rich_prefix()
        destination = self.root / "copy"
        result = copy_prefix(
            self.source, destination, game_key=self.game.key, profile_id="p"
        )
        self.assertEqual(result.destination, destination)
        pfx = destination / "pfx"
        # Links are copied as links and never followed.
        self.assertEqual(os.readlink(pfx / "dosdevices" / "z:"), "/")
        self.assertEqual(os.readlink(pfx / "dosdevices" / "c:"), "../drive_c")
        saves = pfx / "drive_c" / "users" / "steamuser" / "Saved Games"
        self.assertEqual(os.readlink(saves / "latest"), "slot1.sav")
        self.assertTrue((saves / "folder-link").is_symlink())
        self.assertEqual(os.readlink(saves / "folder-link"), "../../..")
        # A hard-linked pair stays one file.
        first, second = (saves / "slot1.sav").stat(), (saves / "slot1-link.sav").stat()
        self.assertEqual(first.st_ino, second.st_ino)
        self.assertNotEqual(
            first.st_ino,
            (self.source / "pfx/drive_c/users/steamuser/Saved Games/slot1.sav")
            .stat()
            .st_ino,
        )
        self.assertEqual(result.hard_links, 1)
        # Permissions and modification times.
        drive_c = pfx / "drive_c"
        self.assertEqual(stat.S_IMODE((drive_c / "tool.exe").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((drive_c / "readonly.txt").stat().st_mode), 0o444)
        self.assertEqual(stat.S_IMODE((drive_c / "locked").stat().st_mode), 0o555)
        self.assertEqual((drive_c / "locked" / "inside.txt").read_text(), "inside")
        for path in (
            drive_c / "tool.exe",
            drive_c / "locked",
            pfx / "system.reg",
            saves / "latest",
            pfx / "dosdevices" / "z:",
        ):
            with self.subTest(path=path.name):
                self.assertEqual(path.lstat().st_mtime_ns, MTIME)
        self.assertEqual(
            (drive_c / "windows/system32/kernel32.dll").read_bytes(), b"MZ" * 4096
        )
        # Shader caches are skipped; the marker records the source.
        self.assertFalse((destination / "shadercache").exists())
        self.assertFalse((drive_c / "users/steamuser/AppData/Local/D3DSCache").exists())
        self.assertIn("shadercache", result.skipped)
        marker = read_marker(destination)
        self.assertEqual(marker["kind"], KIND_COPY)
        self.assertEqual(marker["source"], str(self.source))
        self.assertEqual(marker["profile_id"], "p")
        self.assertEqual(leftovers(self.root), [])
        # The source is untouched.
        self.assertFalse((self.source / MARKER_NAME).exists())

    def test_absolute_links_into_the_source_point_into_the_copy(self):
        drive_c = self.source / "pfx" / "drive_c"
        (drive_c / "data").mkdir()
        (drive_c / "data" / "file.txt").write_text("original")
        outside = self.tmp / "outside"
        outside.mkdir()
        (drive_c / "abs-dir").symlink_to(drive_c / "data")
        (drive_c / "abs-root").symlink_to(self.source)
        (drive_c / "abs-dangling").symlink_to(drive_c / "gone")
        (drive_c / "external").symlink_to(outside)
        (drive_c / "relative").symlink_to("data")
        # The same folder reached through a link to it.
        alias = self.tmp / "alias"
        alias.symlink_to(self.source)
        (drive_c / "abs-alias").symlink_to(alias / "pfx" / "drive_c" / "data")

        destination = self.root / "copy"
        copy_prefix(alias, destination)
        copied = destination / "pfx" / "drive_c"
        self.assertEqual(os.readlink(copied / "abs-dir"), str(copied / "data"))
        self.assertEqual(os.readlink(copied / "abs-root"), str(destination))
        self.assertEqual(os.readlink(copied / "abs-dangling"), str(copied / "gone"))
        self.assertEqual(os.readlink(copied / "abs-alias"), str(copied / "data"))
        self.assertEqual(os.readlink(copied / "external"), str(outside))
        self.assertEqual(os.readlink(copied / "relative"), "data")
        (copied / "abs-dir" / "file.txt").write_text("changed in the copy")
        self.assertEqual((drive_c / "data" / "file.txt").read_text(), "original")

    def test_cancel_leaves_nothing(self):
        self.build_rich_prefix()
        copied: list[str] = []
        temporary: list[Path] = []

        def progress(_done: int, _total: int, current: str) -> None:
            if current:
                copied.append(current)
                temporary.extend(self.root.glob(TEMP_PREFIX + "*"))

        with self.assertRaises(CopyCancelled):
            copy_prefix(
                self.source,
                self.root / "copy",
                progress=progress,
                cancelled=lambda: bool(copied),
            )
        # It was cancelled half-way, after the temporary folder was made.
        self.assertTrue(temporary)
        self.assertFalse((self.root / "copy").exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failure_leaves_nothing(self):
        self.build_rich_prefix()
        original = prefix_copy._Copier._copy_regular

        def failing(copier, src, dst, info):
            if src.name == "readonly.txt":
                raise PermissionError(errno.EACCES, "Permission denied", str(src))
            original(copier, src, dst, info)

        with patch.object(prefix_copy._Copier, "_copy_regular", failing):
            with self.assertRaises(PrefixCopyError) as raised:
                copy_prefix(self.source, self.root / "copy")
        self.assertIn("readonly.txt", str(raised.exception))
        self.assertIn("Nothing was kept", str(raised.exception))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_refuses_when_space_is_short_without_reflinks(self):
        with (
            patch.object(prefix_copy, "reflink_supported", return_value=False),
            self.assertRaises(PrefixCopyError) as raised,
        ):
            copy_prefix(self.source, self.root / "copy", disk_free=lambda _p: 1024)
        self.assertIn("needs about", str(raised.exception))
        self.assertIn("no reflink", str(raised.exception))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_reflink_copies_skip_the_space_check(self):
        def fake_clone(source_fd: int, destination_fd: int) -> None:
            os.lseek(source_fd, 0, os.SEEK_SET)
            while block := os.read(source_fd, 65536):
                os.write(destination_fd, block)

        with (
            patch.object(prefix_copy, "reflink_supported", return_value=True),
            patch.object(prefix_copy, "clone_file", fake_clone),
        ):
            result = copy_prefix(
                self.source, self.root / "copy", disk_free=lambda _p: 1024
            )
        self.assertGreater(result.reflinked, 0)
        self.assertEqual(
            (self.root / "copy/pfx/drive_c/windows/system32/kernel32.dll").read_bytes(),
            b"MZ" * 4096,
        )

    def test_falls_back_when_reflinks_and_copy_file_range_fail(self):
        def no_clone(_source: int, _destination: int) -> None:
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        def no_range(*_args):
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        with (
            patch.object(prefix_copy, "reflink_supported", return_value=True),
            patch.object(prefix_copy, "clone_file", no_clone),
            patch.object(prefix_copy.os, "copy_file_range", no_range),
        ):
            result = copy_prefix(self.source, self.root / "copy")
        self.assertEqual(result.reflinked, 0)
        self.assertGreater(result.files, 0)
        self.assertEqual(
            (self.root / "copy/pfx/drive_c/windows/system32/kernel32.dll").read_bytes(),
            b"MZ" * 4096,
        )

    def test_reflink_probe_reports_unsupported_filesystem(self):
        def no_clone(_source: int, _destination: int) -> None:
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        with patch.object(prefix_copy, "clone_file", no_clone):
            plan = plan_copy(self.source, self.root / "copy")
        self.assertFalse(plan.reflink)
        self.assertGreater(plan.bytes, 0)
        self.assertEqual(leftovers(self.root), [])

    def test_refuses_a_prefix_in_use(self):
        record = SessionRecord(
            "s", "primary", self.game.key, "Example", str(self.source), "pg"
        )
        with self.assertRaises(PrefixCopyError) as raised:
            copy_prefix(self.source, self.root / "copy", records=[record])
        self.assertIn("in use", str(raised.exception))
        proc = self.tmp / "proc" / "77"
        proc.mkdir(parents=True)
        (proc / "environ").write_bytes(
            f"STEAM_COMPAT_DATA_PATH={self.source}\0".encode()
        )
        (proc / "comm").write_text("game.exe\n")
        with self.assertRaises(PrefixCopyError) as raised:
            copy_prefix(self.source, self.root / "copy", proc_root=self.tmp / "proc")
        self.assertIn("Process 77", str(raised.exception))
        self.assertFalse(self.root.exists() and any(self.root.iterdir()))

    def test_refuses_missing_source_and_existing_destination(self):
        with self.assertRaises(PrefixCopyError):
            copy_prefix(self.tmp / "missing", self.root / "copy")
        (self.root / "copy").mkdir(parents=True)
        with self.assertRaises(PrefixCopyError):
            copy_prefix(self.source, self.root / "copy")

    def test_delete_profile_copy_is_guarded(self):
        copy = copy_prefix(self.source, self.root / "copy").destination
        with self.assertRaises(PrefixCopyError):
            delete_profile_copy(self.source, self.root)
        plain = self.root / "plain"
        plain.mkdir()
        with self.assertRaises(PrefixCopyError):
            delete_profile_copy(plain, self.root)
        link = self.root / "link"
        link.symlink_to(copy)
        with self.assertRaises(PrefixCopyError):
            delete_profile_copy(link, self.root)
        record = SessionRecord("s", "primary", "k", "Example", str(copy), "pg")
        with self.assertRaises(PrefixCopyError):
            delete_profile_copy(copy, self.root, [record])
        (copy / "pfx" / "drive_c" / "locked").mkdir()
        (copy / "pfx" / "drive_c" / "locked").chmod(0o555)
        self.assertEqual(delete_profile_copy(copy, self.root), copy)
        self.assertFalse(copy.exists())
        self.assertTrue(self.source.is_dir())


# Resolution and helpers -----------------------------------------------------


class ResolutionTests(Fixture):
    def setUp(self):
        super().setUp()
        self.proton = self.tmp / "Proton" / "proton"
        self.proton.parent.mkdir()
        self.proton.touch()
        self.executable = self.game.install_dir / "Game.exe"
        self.executable.touch()
        self.own = self.tmp / "own-prefix"
        self.profile = LaunchProfile(
            "p",
            "Testing",
            self.game.key,
            proton_path=str(self.proton),
            use_default_proton=False,
            executable=str(self.executable),
            profile_prefix=str(self.own),
        )

    def test_launch_prefix_prefers_the_profile(self):
        self.assertEqual(launch_prefix(self.game, self.profile), self.own)
        plain = LaunchProfile("d", "Default", self.game.key)
        self.assertEqual(launch_prefix(self.game, plain), self.game.default_prefix)
        override = self.tmp / "override"
        self.assertEqual(launch_prefix(self.game, plain, str(override)), override)
        self.assertEqual(
            launch_prefix(self.game, self.profile, str(override)), self.own
        )

    def test_direct_launch_uses_the_profile_prefix(self):
        spec = build_launch_spec(self.game, self.profile)
        self.assertEqual(spec.environment["STEAM_COMPAT_DATA_PATH"], str(self.own))
        # An explicit prefix from the caller still wins.
        spec = build_launch_spec(self.game, self.profile, self.tmp / "explicit")
        self.assertEqual(
            spec.environment["STEAM_COMPAT_DATA_PATH"], str(self.tmp / "explicit")
        )

    def test_followup_and_wemod_use_the_profile_prefix(self):
        self.profile.followup_executable = str(self.executable)
        spec = build_followup_launch_spec(self.game, self.profile)
        self.assertEqual(spec.environment["STEAM_COMPAT_DATA_PATH"], str(self.own))
        wemod = self.tmp / "wemod" / "wemod"
        wemod.parent.mkdir()
        wemod.touch()
        (wemod.parent / "wemod_data" / "wemod_bin").mkdir(parents=True)
        (wemod.parent / "wemod_data" / "wemod_bin" / "WeMod.exe").touch()
        spec = build_wemod_launch_spec(self.game, self.profile, str(wemod))
        self.assertEqual(spec.environment["STEAM_COMPAT_DATA_PATH"], str(self.own))

    def test_steam_launch_is_blocked(self):
        self.profile.launch_through_steam = True
        self.assertIn("Steam's own prefix", steam_launch_problem(self.profile))
        with self.assertRaises(ValueError) as raised:
            build_steam_launch_spec(self.game, self.profile)
        self.assertIn("Launch through Steam", str(raised.exception))
        self.profile.profile_prefix = ""
        self.assertEqual(steam_launch_problem(self.profile), "")

    def test_protontricks_is_explained(self):
        self.assertIn("Winetricks", protontricks_problem(self.profile))
        self.assertEqual(protontricks_problem(LaunchProfile("d", "D", "k")), "")

    def test_existing_folder_check(self):
        self.assertEqual(check_existing_folder(self.source), self.source)
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(check_existing_folder(empty), empty)
        with self.assertRaises(ValueError) as raised:
            check_existing_folder(self.source / "pfx")
        self.assertIn("contains it", str(raised.exception))
        other = self.tmp / "other"
        other.mkdir()
        (other / "file.txt").touch()
        with self.assertRaises(ValueError):
            check_existing_folder(other)
        with self.assertRaises(ValueError):
            check_existing_folder(self.tmp / "missing")

    def test_managed_destination_is_unique_and_named(self):
        first = managed_destination(self.root, self.game, self.profile)
        self.assertTrue(first.name.startswith("example-testing-"))
        create_empty_prefix(first, self.game.key, self.profile.id)
        second = managed_destination(self.root, self.game, self.profile)
        self.assertNotEqual(first, second)
        self.assertEqual(second.name, first.name + "-2")

    def test_badge_names_the_profile(self):
        copy = copy_prefix(self.source, self.root / "copy").destination
        self.profile.profile_prefix = str(copy)
        text, details = badge(self.profile, copy, "Prefix: GE-Proton10-1")
        self.assertEqual(text, "Prefix: copy for Testing (GE-Proton10-1)")
        self.assertIn(f"Copied from: {self.source}", details)
        plain = LaunchProfile("d", "Default", self.game.key)
        self.assertEqual(badge(plain, self.source, "Prefix: X"), ("Prefix: X", []))

    def test_owners_list_profiles_and_unused_copies(self):
        used = create_empty_prefix(self.root / "used", self.game.key, "p")
        unused = create_empty_prefix(self.root / "unused", self.game.key, "gone")
        games = {
            self.game.key: {
                "profiles": {
                    "p": {"name": "Testing", "profile_prefix": str(used)},
                    "q": {"name": "Other", "profile_prefix": str(used)},
                    "d": {"name": "Default", "profile_prefix": ""},
                }
            }
        }
        owners = profile_prefix_owners(games, {self.game.key: "Example"}, self.root)
        labels = sorted(owner.label for owner in owners)
        self.assertEqual(
            labels,
            [
                "Example (unused profile prefix)",
                "Example · Other (profile prefix)",
                "Example · Testing (profile prefix)",
            ],
        )
        self.assertIn(unused, {owner.path for owner in owners})
        self.assertEqual(
            other_users(games, used, self.game.key, "p", {self.game.key: "Example"}),
            ["Example · Other"],
        )


# Configuration, transfer, storage, diagnostics, mod managers ----------------


class IntegrationTests(Fixture):
    def test_validator_adds_the_field_and_clears_relative_paths(self):
        store = ConfigStore(self.tmp / "config.json")
        store.ensure_game("k")
        profile = store.data["games"]["k"]["profiles"]["default"]
        del profile["profile_prefix"]
        report = ConfigValidator.validate(store.data)
        self.assertEqual(
            report.repaired["games"]["k"]["profiles"]["default"]["profile_prefix"], ""
        )
        profile["profile_prefix"] = "relative/folder"
        report = ConfigValidator.validate(store.data)
        self.assertFalse(report.errors)
        self.assertEqual(
            report.repaired["games"]["k"]["profiles"]["default"]["profile_prefix"], ""
        )
        store.data = report.repaired
        store.set_profile_prefix("k", "default", str(self.tmp / "own"))
        reloaded = ConfigStore(self.tmp / "config.json")
        self.assertEqual(
            reloaded.profiles("k")[0].profile_prefix, str(self.tmp / "own")
        )
        with self.assertRaises(ValueError):
            store.set_profile_prefix("k", "missing", "")

    def test_export_drops_and_import_strips_the_profile_prefix(self):
        profile = LaunchProfile(
            "p", "Testing", self.game.key, profile_prefix=str(self.tmp / "own")
        )
        document = export_profile(profile, self.game)
        self.assertNotIn("profile_prefix", document["profile"])
        document["profile"]["profile_prefix"] = "/elsewhere/prefix"
        imported, notes = import_profile(document, self.game, set())
        self.assertEqual(imported.profile_prefix, "")
        self.assertTrue(any("/elsewhere/prefix" in note for note in notes))

    def test_storage_lists_profile_prefixes_and_refuses_in_use(self):
        copy = copy_prefix(self.source, self.root / "copy").destination
        unused = create_empty_prefix(self.root / "unused", self.game.key, "gone")
        (unused / "pfx").mkdir()
        games = {
            self.game.key: {
                "profiles": {"p": {"name": "Testing", "profile_prefix": str(copy)}}
            }
        }
        owners = profile_prefix_owners(games, {self.game.key: "Example"}, self.root)
        entries = collect_entries([self.game], {}, [self.library], owners)
        by_path = {entry.prefix: entry for entry in entries}
        entry = by_path[copy]
        self.assertEqual(entry.name, "Example · Testing (profile prefix)")
        self.assertEqual(entry.profiles, ["Example · Testing"])
        self.assertEqual(entry.game_keys, [self.game.key])
        self.assertTrue(entry.installed)
        orphan = by_path[unused]
        self.assertEqual(orphan.name, "Example (unused profile prefix)")
        self.assertFalse(orphan.installed)
        # A running session of the game, or one in the copy, blocks deletion.
        record = SessionRecord("s", "primary", self.game.key, "Example", "", "pg")
        self.assertTrue(in_use(entry, [record], self.tmp / "proc"))
        with self.assertRaises(StorageError):
            delete_prefix(entry, [], [record], self.tmp / "proc")
        in_copy = SessionRecord("t", "tool", "other", "Other", str(copy), "pg")
        with self.assertRaises(StorageError):
            delete_prefix(entry, [], [in_copy], self.tmp / "proc")
        self.assertTrue(copy.is_dir())
        delete_prefix(entry, [], [], self.tmp / "proc")
        self.assertFalse(copy.exists())

    def test_storage_does_not_delete_through_a_linked_profile_prefix(self):
        copy = copy_prefix(self.source, self.root / "copy").destination
        elsewhere = self.tmp / "elsewhere"
        copy.rename(elsewhere)
        copy.symlink_to(elsewhere)
        games = {
            self.game.key: {
                "profiles": {"p": {"name": "Testing", "profile_prefix": str(copy)}}
            }
        }
        owners = profile_prefix_owners(games, {self.game.key: "Example"}, self.root)
        self.assertEqual([owner.path for owner in owners], [copy])
        entries = collect_entries([self.game], {}, [self.library], owners)
        entry = {entry.prefix: entry for entry in entries}[copy]
        with self.assertRaisesRegex(StorageError, "link"):
            delete_prefix(entry, [], [], self.tmp / "proc")
        self.assertTrue(copy.is_symlink())
        self.assertTrue((elsewhere / "pfx").is_dir())
        # Other profiles using the link or its target still count as users.
        self.assertEqual(
            other_users(games, elsewhere, self.game.key, "x", {}),
            [f"{self.game.key} · Testing"],
        )

    def test_check_prefix_names_the_profile_prefix(self):
        profile = LaunchProfile(
            "p", "Testing", self.game.key, profile_prefix=str(self.source)
        )
        self.assertEqual(check_prefix(self.source, [], profile).title, "Profile prefix")
        profile.profile_prefix = ""
        self.assertEqual(check_prefix(self.source, [], profile).title, "Prefix")

    def test_diagnostics_flag_steam_launch_with_profile_prefix(self):
        profile = LaunchProfile(
            "p",
            "Testing",
            self.game.key,
            launch_through_steam=True,
            profile_prefix=str(self.tmp / "own"),
        )
        results = run_diagnostics(
            DiagnosticContext(self.game, profile, self.game.default_prefix),
            runner=lambda *_args: CommandOutput(1, "", "missing"),
            which=lambda _program: None,
            gpus=[],
            lsfg_install=None,
        )
        statuses = {(r.category, r.title): r.status for r in results}
        self.assertEqual(statuses[("Proton", "Profile prefix")], Status.PROBLEM)

    def test_mod_manager_profile_keeps_the_profile_prefix(self):
        base = LaunchProfile(
            "p", "Testing", self.game.key, profile_prefix=str(self.tmp / "own")
        )
        manager = MANAGERS[0]
        created = manager_profile(self.game, base, manager, self.tmp / "MO2.exe")
        self.assertEqual(created.profile_prefix, str(self.tmp / "own"))


# Main window ----------------------------------------------------------------


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name).resolve()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_DATA_HOME": str(self.tmp / "data"),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        library = self.tmp / "Library"
        self.executable = library / "steamapps" / "common" / "Game" / "Game.exe"
        self.executable.parent.mkdir(parents=True)
        self.executable.touch()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        self.game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            library,
            shortcut_exe=str(self.executable),
        )
        installation = ProtonInstallation(
            "Test Proton", proton, proton.parent, "test", "test-proton"
        )
        self.window.games = [self.game]
        self.window.protons = [installation]
        self.window.default_proton = installation
        self.window.game_combo.blockSignals(True)
        self.window.game_combo.clear()
        self.window.game_combo.addItem(self.game.label, self.game.key)
        self.window.game_combo.blockSignals(False)
        self.window.game_combo.setCurrentIndex(0)
        self.window.game_changed()
        self.source = make_prefix(self.game.default_prefix)
        self.actions = self.window.profile_prefix_actions

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def wait_idle(self) -> None:
        deadline = time.monotonic() + 10
        while self.actions.is_busy() and time.monotonic() < deadline:
            QThreadPool.globalInstance().waitForDone(50)
            self.app.processEvents()
        self.app.processEvents()

    def use_copy(self) -> Path:
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.actions.use_copy()
            self.wait_idle()
        return Path(self.window.current_profile.profile_prefix)

    def stored_prefix(self) -> str:
        profiles = self.window.store.game_data(self.game.key)["profiles"]
        return profiles["default"]["profile_prefix"]

    def test_menu_has_the_actions(self):
        labels = [action.text() for action in self.window.profile_prefix_menu.actions()]
        self.assertEqual(
            labels,
            [
                "Use a copy of the prefix…",
                "Use a new empty prefix…",
                "Choose existing prefix folder…",
                "Use the game's prefix again…",
            ],
        )
        self.assertEqual(self.window.profile_prefix_button.text(), "Profile prefix")

    def test_use_copy_sets_the_profile_prefix_and_badge(self):
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.Yes
        ) as question:
            self.actions.use_copy()
            text = question.call_args.args[2]
            self.wait_idle()
        self.assertIn("stay in the copy", text)
        self.assertNotIn("Steam Cloud", text)
        copy = Path(self.window.current_profile.profile_prefix)
        self.assertTrue((copy / "pfx" / "system.reg").is_file())
        self.assertTrue(copy.is_relative_to(profile_prefix_root()))
        self.assertEqual(self.stored_prefix(), str(copy))
        self.assertTrue(
            self.window.prefix_badge.text().startswith("Prefix: copy for Default")
        )
        self.assertIn(str(copy), self.window.prefix_badge.toolTip())
        # The autosaved Default profile keeps the field.
        self.window._autosave_default()
        self.assertEqual(self.stored_prefix(), str(copy))
        self.assertEqual(self.window._prefix_for_game(self.game), copy)

    def test_copy_confirmation_mentions_steam_cloud_for_steam_games(self):
        steam_game = GameEntry(
            GameSource.STEAM, 99, "Cloud", self.tmp / "Steam", self.tmp / "Library"
        )
        self.window.games = [steam_game]
        self.window.game_combo.clear()
        self.window.game_combo.addItem(steam_game.label, steam_game.key)
        self.window.game_changed()
        make_prefix(steam_game.default_prefix)
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.No
        ) as question:
            self.actions.use_copy()
        self.assertIn("Steam Cloud", question.call_args.args[2])
        self.assertEqual(self.window.current_profile.profile_prefix, "")

    def test_copy_is_refused_while_the_prefix_is_in_use(self):
        record = SessionRecord(
            "s", "primary", self.game.key, "Example", str(self.source), "pg"
        )
        with (
            patch.object(self.window.sessions, "active", return_value=[record]),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "question") as question,
        ):
            self.actions.use_copy()
        question.assert_not_called()
        self.assertIn("in use", warning.call_args.args[2])

    def test_cancelled_copy_keeps_the_game_prefix(self):
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            with patch.object(prefix_copy, "plan_copy", side_effect=CopyCancelled):
                self.actions.use_copy()
                self.wait_idle()
        self.assertEqual(self.window.current_profile.profile_prefix, "")
        self.assertIn("cancelled", self.window.status.text())

    def test_launch_tools_backups_and_diagnostics_use_the_profile_prefix(self):
        copy = self.use_copy()
        with (
            patch.object(self.window.sessions, "start") as start,
            patch.object(self.window, "_register_session"),
            patch.object(self.window, "_refresh_sessions"),
            patch.object(self.window.performance, "started"),
        ):
            self.assertTrue(self.window.launch(interactive=False))
        spec, prefix = start.call_args.args[1], start.call_args.args[4]
        self.assertEqual(prefix, copy)
        self.assertEqual(spec.environment["STEAM_COMPAT_DATA_PATH"], str(copy))
        game, _profile, tool_prefix = self.window._tool_context()
        self.assertEqual(tool_prefix, copy)
        with patch("proton_launcher.ui.SaveBackupDialog") as dialog:
            dialog.return_value.exec.return_value = 0
            self.window.open_save_backups()
        self.assertEqual(dialog.call_args.args[1], copy)
        with patch("proton_launcher.ui.DiagnosticsDialog") as diagnostics:
            self.window.diagnose_game()
        self.assertEqual(diagnostics.call_args.args[0].prefix, copy)
        with patch("proton_launcher.ui.ModManagerDialog") as mod_dialog:
            mod_dialog.return_value.profile = None
            self.window.open_mod_manager_setup()
        self.assertEqual(mod_dialog.call_args.args[3], copy)
        self.assertEqual(mod_dialog.call_args.args[1].profile_prefix, str(copy))

    def test_steam_launch_and_protontricks_are_refused(self):
        self.use_copy()
        self.window.steam_launch_checkbox.setEnabled(True)
        self.window.steam_launch_checkbox.setChecked(True)
        with patch.object(self.window.sessions, "start") as start:
            self.assertFalse(self.window.launch(interactive=False))
        start.assert_not_called()
        self.assertIn("Steam's own prefix", self.window.last_launch_error)
        self.window.steam_launch_checkbox.setChecked(False)
        with patch.object(QMessageBox, "warning") as warning:
            self.window.open_protontricks()
        self.assertIn("Protontricks only works", warning.call_args.args[2])

    def test_actions_are_refused_with_launch_through_steam(self):
        self.window.steam_launch_checkbox.setEnabled(True)
        self.window.steam_launch_checkbox.setChecked(True)
        with (
            patch.object(QMessageBox, "information") as information,
            patch.object(QMessageBox, "question") as question,
        ):
            self.actions.use_copy()
        question.assert_not_called()
        self.assertIn("Steam's own prefix", information.call_args.args[2])

    def test_use_game_prefix_again_can_delete_the_copy(self):
        copy = self.use_copy()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.actions.use_game_prefix()
            self.wait_idle()
        self.assertEqual(self.window.current_profile.profile_prefix, "")
        self.assertEqual(self.stored_prefix(), "")
        self.assertFalse(copy.exists())
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.window.prefix_badge.text().startswith("Prefix: copy"))

    def test_use_game_prefix_again_can_keep_the_copy(self):
        copy = self.use_copy()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.actions.use_game_prefix()
        self.assertEqual(self.window.current_profile.profile_prefix, "")
        self.assertTrue(copy.is_dir())

    def test_use_empty_prefix(self):
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.actions.use_empty()
        own = Path(self.window.current_profile.profile_prefix)
        self.assertTrue(own.is_dir())
        self.assertEqual(json.loads((own / MARKER_NAME).read_text())["kind"], "empty")
        self.assertTrue(
            self.window.prefix_badge.text().startswith("Prefix: new prefix for")
        )

    def test_choose_existing_folder(self):
        folder = make_prefix(self.tmp / "Existing")
        with (
            patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)),
            patch.object(QMessageBox, "question", return_value=QMessageBox.No),
        ):
            self.actions.choose_existing()
        self.assertEqual(self.window.current_profile.profile_prefix, str(folder))
        self.assertTrue(
            self.window.prefix_badge.text().startswith("Prefix: own folder for")
        )
        bad = self.tmp / "NotAPrefix"
        bad.mkdir()
        (bad / "readme.txt").touch()
        with (
            patch.object(QFileDialog, "getExistingDirectory", return_value=str(bad)),
            patch.object(QMessageBox, "warning") as warning,
        ):
            self.actions.choose_existing()
        self.assertIn("not a Proton compatibility folder", warning.call_args.args[2])
        self.assertEqual(self.window.current_profile.profile_prefix, str(folder))

    def test_choose_existing_offers_the_proton_that_created_it(self):
        other = self.tmp / "Other Proton"
        (other / "files" / "share" / "fonts").mkdir(parents=True)
        (other / "proton").touch()
        build = ProtonInstallation("Other Proton", other / "proton", other, "test")
        self.window.protons.append(build)
        self.window._populate_proton_combo(self.window.current_profile)
        folder = make_prefix(self.tmp / "Existing")
        (folder / "config_info").write_text(
            f"GE-Proton9\n{other / 'files' / 'share' / 'fonts'}/\n"
        )
        with (
            patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)),
            patch.object(
                QMessageBox, "question", return_value=QMessageBox.Yes
            ) as question,
        ):
            self.actions.choose_existing()
        self.assertIn("Other Proton", question.call_args.args[2])
        self.assertEqual(self.window.proton_combo.currentData(), str(other / "proton"))

    def test_profile_switch_updates_the_badge(self):
        self.use_copy()
        with patch("proton_launcher.ui.QInputDialog.getText", return_value=("B", True)):
            self.window.new_profile()
        self.assertEqual(self.window.current_profile.name, "B")
        self.assertEqual(self.window.current_profile.profile_prefix, "")
        self.assertFalse(self.window.prefix_badge.text().startswith("Prefix: copy"))
        self.assertEqual(
            self.window._prefix_for_game(self.game), self.game.default_prefix
        )

    def test_prefix_storage_receives_profile_prefixes(self):
        copy = self.use_copy()
        with patch("proton_launcher.ui.PrefixStorageDialog") as dialog:
            dialog.return_value.log = []
            dialog.return_value.changed = False
            self.window.open_prefix_storage()
        owners = dialog.call_args.kwargs["profile_prefixes"]
        self.assertEqual([owner.path for owner in owners], [copy])
        self.assertEqual(owners[0].profile_name, "Default")

    def test_tool_sessions_record_the_profile_prefix(self):
        # Prefix "in use" checks rely on the recorded prefix.
        copy = self.use_copy()
        with (
            patch.object(self.window.sessions, "start") as start,
            patch.object(self.window, "_register_session"),
            patch.object(self.window, "_refresh_sessions"),
        ):
            self.window._start_tool_session(
                self.game, LaunchSpec("tool", [], {}, "/"), "Tool"
            )
        self.assertEqual(start.call_args.args[0], SessionKind.TOOL)
        self.assertEqual(start.call_args.args[4], copy)


if __name__ == "__main__":
    unittest.main()
