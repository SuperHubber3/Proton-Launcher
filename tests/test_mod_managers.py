# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from proton_launcher import mod_managers as mm  # noqa: E402
from proton_launcher.models import GameEntry, GameSource, LaunchProfile  # noqa: E402
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.proton_builds import (  # noqa: E402
    ChecksumError,
    InstallCancelled,
    ReleaseClient,
    UnsafeArchiveError,
    parse_releases,
)

BSDTAR = shutil.which("bsdtar")
SEVEN_ZIP = next(
    (path for path in map(shutil.which, ("7z", "7zz", "7za")) if path), None
)
EXTRACTORS = [tool for tool in (SEVEN_ZIP, BSDTAR) if tool]


def asset(name: str, digest: str = "", size: int = 10) -> dict:
    return {
        "name": name,
        "browser_download_url": f"https://example.invalid/{name}",
        "size": size,
        "digest": digest,
    }


# Modelled on the real GitHub responses (asset names checked 2026-11-25).
MO2_RELEASES = [
    {
        "tag_name": "v2.5.3rc1",
        "name": "v2.5.3 RC 1",
        "prerelease": True,
        "published_at": "2025-01-01T00:00:00Z",
        "assets": [asset("Mod.Organizer-2.5.3rc1.7z")],
    },
    {
        "tag_name": "v2.5.2",
        "name": "v2.5.2",
        "prerelease": False,
        "published_at": "2024-08-04T08:34:46Z",
        "assets": [
            asset("Mod.Organizer-2.5.2-commits.txt"),
            asset("Mod.Organizer-2.5.2-pdbs.7z"),
            asset("Mod.Organizer-2.5.2-src.7z"),
            asset("Mod.Organizer-2.5.2-uibase.7z"),
            asset("Mod.Organizer-2.5.2.7z"),
            asset("Mod.Organizer-2.5.2.exe"),
        ],
    },
]
VORTEX_RELEASES = [
    {
        "tag_name": "v2.12.0-beta.1",
        "name": "2.12.0-beta.1",
        "prerelease": True,
        "published_at": "2026-11-23T12:56:40Z",
        "assets": [
            asset("latest.yml"),
            asset("vortex-setup-2.12.0-beta.1.exe"),
            asset("vortex-setup-2.12.0-beta.1.exe.blockmap"),
        ],
    },
    {
        "tag_name": "v2.11.0",
        "name": "2.11.0",
        "prerelease": False,
        "published_at": "2026-11-18T15:40:45Z",
        "assets": [
            asset("latest.yml"),
            # The size of DialogTests' fake installer.
            asset("vortex-setup-2.11.0.exe", size=len(b"MZ installer")),
            asset("vortex-setup-2.11.0.exe.blockmap"),
        ],
    },
]


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, error: Exception | None = None):
        super().__init__(body)
        self.status = status
        self.headers = {"content-length": str(len(body))}
        self.error = error

    def read(self, size: int = -1) -> bytes:
        chunk = super().read(size)
        if self.error is not None and not chunk:
            raise self.error
        return chunk


class FakeOpener:
    def __init__(self):
        self.routes: dict[str, bytes] = {}
        # URL -> error raised once the body has been read up to its end.
        self.broken: dict[str, Exception] = {}
        self.calls: list[str] = []

    def __call__(self, url, headers, timeout):
        self.calls.append(url)
        if url not in self.routes:
            raise OSError("offline")
        return FakeResponse(self.routes[url], error=self.broken.get(url))


def make_game(root: Path) -> GameEntry:
    return GameEntry(GameSource.SHORTCUT, 42, "Example", root / "Steam", root / "Lib")


def make_prefix(root: Path) -> Path:
    prefix = root / "compatdata" / "42"
    (prefix / "pfx" / "drive_c" / "windows").mkdir(parents=True)
    (prefix / "pfx" / "system.reg").write_text("WINE REGISTRY Version 2\n")
    return prefix


def build_archive(
    tmp: Path, files: dict[str, bytes], name: str = "out.7z", rename: str = ""
) -> Path:
    """Build a .7z from ``files``; ``rename`` is a bsdtar -s substitution."""
    source = Path(tempfile.mkdtemp(dir=tmp))
    for relative, payload in files.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    archive = tmp / name
    members = sorted(path.name for path in source.iterdir())
    if BSDTAR:
        command = [BSDTAR, "-c", "--format", "7zip", "-f", str(archive)]
        if rename:
            command += ["-P", "-s", rename]
        subprocess.run([*command, *members], cwd=source, check=True)
    else:
        assert not rename and SEVEN_ZIP
        subprocess.run(
            [SEVEN_ZIP, "a", "-bso0", "-bsp0", str(archive), *members],
            cwd=source,
            check=True,
        )
    return archive


class ReleaseSelectionTests(unittest.TestCase):
    def test_mod_organizer_uses_the_stable_portable_archive(self):
        releases = parse_releases(MO2_RELEASES)
        release, chosen = mm.latest_manager_release(mm.MOD_ORGANIZER_2, releases)
        self.assertEqual(release.tag, "v2.5.2")
        self.assertEqual(chosen.name, "Mod.Organizer-2.5.2.7z")

    def test_vortex_skips_betas_and_blockmaps(self):
        releases = parse_releases(VORTEX_RELEASES)
        release, chosen = mm.latest_manager_release(mm.VORTEX, releases)
        self.assertEqual(release.tag, "v2.11.0")
        self.assertEqual(chosen.name, "vortex-setup-2.11.0.exe")

    def test_release_without_matching_asset_is_skipped(self):
        payload = [
            {"tag_name": "v9", "assets": [asset("Mod.Organizer-9-src.7z")]},
        ]
        self.assertIsNone(
            mm.latest_manager_release(mm.MOD_ORGANIZER_2, parse_releases(payload))
        )

    def test_fetch_latest_asks_for_a_larger_page_without_network(self):
        opener = FakeOpener()
        source = mm.VORTEX.release_source()
        self.assertIn("per_page=50", source.api_url())
        self.assertIn("repos/Nexus-Mods/Vortex/releases", source.api_url())
        opener.routes[source.api_url()] = json.dumps(VORTEX_RELEASES).encode()
        with tempfile.TemporaryDirectory() as directory:
            client = ReleaseClient(opener, Path(directory), token="")
            release, chosen = mm.fetch_latest(mm.VORTEX, client)
        self.assertEqual((release.tag, chosen.name), ("v2.11.0", chosen.name))
        self.assertEqual(opener.calls, [source.api_url()])

    def test_fetch_latest_reports_missing_release(self):
        opener = FakeOpener()
        source = mm.MOD_ORGANIZER_2.release_source()
        opener.routes[source.api_url()] = json.dumps(MO2_RELEASES[:1]).encode()
        with tempfile.TemporaryDirectory() as directory:
            client = ReleaseClient(opener, Path(directory), token="")
            with self.assertRaisesRegex(mm.ModManagerError, "No stable"):
                mm.fetch_latest(mm.MOD_ORGANIZER_2, client)


class ListingTests(unittest.TestCase):
    SEVEN_ZIP_LISTING = (
        "Path = archive.7z\nType = 7z\n\n----------\n"
        "Path = dir\nAttributes = D drwxr-xr-x\n\n"
        "Path = dir/file.txt\nAttributes = A -rw-r--r--\n\n"
        "Path = dir/link\nAttributes = A lrwxrwxrwx\n\n"
        "Path = dir/reparse\nAttributes = AL\n\n"
        "Path = dir/fifo\nAttributes = A prw-r--r--\n\n"
        "Path = plain\nAttributes = A\n"
    )

    def test_7z_listing_kinds(self):
        members = mm.parse_7z_listing(self.SEVEN_ZIP_LISTING)
        self.assertEqual(
            [(item.name, item.kind) for item in members],
            [
                ("dir", "dir"),
                ("dir/file.txt", "file"),
                ("dir/link", "symlink"),
                ("dir/reparse", "symlink"),
                ("dir/fifo", "special"),
                ("plain", "file"),
            ],
        )

    def test_bsdtar_listing_kinds(self):
        names = "dir/\ndir/a b.txt\ndir/link\n"
        verbose = (
            "drwxr-xr-x  0 0 0 0 Aug  4  2024 dir/\n"
            "-rw-r--r--  0 0 0 3 Aug  4  2024 dir/a b.txt\n"
            "lrwxrwxrwx  0 0 0 0 Aug  4  2024 dir/link -> /etc/passwd\n"
        )
        members = mm.parse_bsdtar_listing(names, verbose)
        self.assertEqual([item.kind for item in members], ["dir", "file", "symlink"])
        self.assertEqual(members[1].name, "dir/a b.txt")

    def test_check_members_rejects_unsafe_names_and_links(self):
        for name, kind in (
            ("/etc/passwd", "file"),
            ("../escape.txt", "file"),
            ("ok/../../escape.txt", "file"),
            ("C:/Windows/evil.dll", "file"),
            ("dir\\..\\evil.dll", "file"),
            ("dir/link", "symlink"),
            ("dir/hard", "hardlink"),
            ("dir/fifo", "special"),
        ):
            with self.subTest(name=name, kind=kind):
                with self.assertRaises(UnsafeArchiveError):
                    mm.check_members([mm.ArchiveMember(name, kind)])
        self.assertEqual(
            mm.check_members(
                [mm.ArchiveMember("./a/", "dir"), mm.ArchiveMember("a/b", "file")]
            ),
            ["a", "a/b"],
        )

    def test_extracted_tree_with_a_link_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sub").mkdir()
            (root / "sub" / "file").write_text("x")
            mm.verify_extracted_tree(root)
            (root / "sub" / "link").symlink_to("/etc")
            with self.assertRaisesRegex(UnsafeArchiveError, "link"):
                mm.verify_extracted_tree(root)

    def test_listings_report_sizes(self):
        members = mm.parse_7z_listing(
            "----------\nPath = a\nSize = 5000\nAttributes = A -rw-r--r--\n\n"
            "Path = d\nSize = 0\nAttributes = D drwxr-xr-x\n\n"
            "Path = b\nSize = \nAttributes = A\n"
        )
        self.assertEqual([item.size for item in members], [5000, 0, 0])
        members = mm.parse_bsdtar_listing(
            "a\nd/\n",
            "-rw-r--r--  0 0      0        5000 Nov 30 16:52 a\n"
            "drwxr-xr-x  0 0      0           0 Nov 30 16:52 d/\n",
        )
        self.assertEqual([item.size for item in members], [5000, 0])

    def test_check_members_enforces_count_and_size_budgets(self):
        members = [mm.ArchiveMember(f"f{index}", "file", 10) for index in range(4)]
        self.assertEqual(len(mm.check_members(members)), 4)
        with patch.object(mm, "MAX_ARCHIVE_MEMBERS", 3):
            with self.assertRaisesRegex(UnsafeArchiveError, "more than 3"):
                mm.check_members(members)
        with patch.object(mm, "MAX_EXTRACTED_BYTES", 39):
            with self.assertRaisesRegex(UnsafeArchiveError, "larger"):
                mm.check_members(members)

    def test_extracted_tree_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sub").mkdir()
            (root / "sub" / "file").write_bytes(b"x" * 100)
            mm.verify_extracted_tree(root)
            with patch.object(mm, "MAX_EXTRACTED_BYTES", 99):
                with self.assertRaisesRegex(UnsafeArchiveError, "larger"):
                    mm.verify_extracted_tree(root)
            with patch.object(mm, "MAX_ARCHIVE_MEMBERS", 1):
                with self.assertRaisesRegex(UnsafeArchiveError, "more than 1"):
                    mm.verify_extracted_tree(root)

    def test_missing_extractor_is_reported(self):
        with self.assertRaisesRegex(mm.ModManagerError, "7-Zip"):
            mm.find_extractor(lambda _name: None)


@unittest.skipUnless(EXTRACTORS, "7z or bsdtar is required")
class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.outside = self.tmp / "outside"
        self.outside.mkdir()

    def tearDown(self):
        self.directory.cleanup()

    def destination(self) -> Path:
        path = Path(tempfile.mkdtemp(dir=self.tmp / "outside"))
        return path

    def test_safe_archive_extracts_with_every_tool(self):
        archive = build_archive(
            self.tmp, {"ModOrganizer.exe": b"MZ", "plugins/a.dll": b"dll"}
        )
        for tool in EXTRACTORS:
            with self.subTest(tool=tool):
                target = self.destination()
                progress: list[tuple] = []
                mm.safe_extract_7z(
                    archive, target, lambda *a: progress.append(a), tool=tool
                )
                self.assertEqual((target / "ModOrganizer.exe").read_bytes(), b"MZ")
                self.assertEqual((target / "plugins" / "a.dll").read_bytes(), b"dll")
                self.assertTrue(progress)

    @unittest.skipUnless(BSDTAR, "bsdtar builds the malicious archives")
    def test_parent_and_absolute_paths_are_refused_before_extraction(self):
        escape = self.tmp / "escaped"
        cases = {
            "parent": ",^payload,../../escaped/payload,",
            "absolute": f",^payload,{escape}/payload,",
        }
        for label, rename in cases.items():
            archive = build_archive(
                self.tmp, {"payload": b"x"}, name=f"{label}.7z", rename=rename
            )
            for tool in EXTRACTORS:
                with self.subTest(label=label, tool=tool):
                    target = self.destination()
                    with self.assertRaises(UnsafeArchiveError):
                        mm.safe_extract_7z(archive, target, tool=tool)
                    self.assertFalse(escape.exists())
                    self.assertEqual(list(target.iterdir()), [])

    @unittest.skipUnless(BSDTAR, "bsdtar builds the malicious archives")
    def test_symlinks_are_refused(self):
        source = self.tmp / "linksrc"
        (source / "dir").mkdir(parents=True)
        (source / "dir" / "escape").symlink_to("../../../../../etc")
        (source / "dir" / "inside").symlink_to("escape")
        archive = self.tmp / "links.7z"
        subprocess.run(
            [BSDTAR, "-c", "--format", "7zip", "-f", str(archive), "dir"],
            cwd=source,
            check=True,
        )
        for tool in EXTRACTORS:
            with self.subTest(tool=tool):
                target = self.destination()
                with self.assertRaisesRegex(UnsafeArchiveError, "link"):
                    mm.safe_extract_7z(archive, target, tool=tool)
                self.assertEqual(list(target.iterdir()), [])

    def test_corrupt_archive_is_a_readable_error(self):
        archive = self.tmp / "broken.7z"
        archive.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\0" * 64)
        for tool in EXTRACTORS:
            with self.subTest(tool=tool):
                with self.assertRaises(UnsafeArchiveError):
                    mm.safe_extract_7z(archive, self.destination(), tool=tool)

    def test_oversized_archive_is_refused_before_extraction(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ" * 100})
        for tool in EXTRACTORS:
            with self.subTest(tool=tool):
                target = self.destination()
                with patch.object(mm, "MAX_EXTRACTED_BYTES", 199):
                    with self.assertRaisesRegex(UnsafeArchiveError, "larger"):
                        mm.safe_extract_7z(archive, target, tool=tool)
                self.assertEqual(list(target.iterdir()), [])

    def test_listing_that_understates_sizes_still_fails(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ" * 100})
        lying = [mm.ArchiveMember("ModOrganizer.exe", "file", 1)]
        for tool in EXTRACTORS:
            with self.subTest(tool=tool):
                with (
                    patch.object(mm, "list_archive", return_value=lying),
                    patch.object(mm, "MAX_EXTRACTED_BYTES", 199),
                ):
                    with self.assertRaisesRegex(UnsafeArchiveError, "larger"):
                        mm.safe_extract_7z(archive, self.destination(), tool=tool)

    def test_cancel_stops_extraction(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ"})
        target = self.destination()
        with self.assertRaises(InstallCancelled):
            mm.safe_extract_7z(archive, target, cancel=lambda: True, tool=EXTRACTORS[0])


@unittest.skipUnless(EXTRACTORS, "7z or bsdtar is required")
class ArchiveInstallTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.prefix = make_prefix(self.tmp)
        self.opener = FakeOpener()
        self.client = ReleaseClient(self.opener, self.tmp / "cache", token="")

    def tearDown(self):
        self.directory.cleanup()

    def plan(self, payload: bytes, digest: bool = True, tag: str = "v2.5.2"):
        name = "Mod.Organizer-2.5.2.7z"
        value = "sha256:" + hashlib.sha256(payload).hexdigest() if digest else ""
        release = parse_releases(
            [
                {
                    "tag_name": tag,
                    "assets": [asset(name, value, len(payload))],
                }
            ]
        )[0]
        self.opener.routes[release.assets[0].url] = payload
        installed = mm.detect_installed(mm.MOD_ORGANIZER_2, self.prefix)
        return mm.plan_install(
            mm.MOD_ORGANIZER_2, self.prefix, release, release.assets[0], installed
        )

    def test_install_then_update_keeps_user_files(self):
        first = build_archive(
            self.tmp,
            {"ModOrganizer.exe": b"old", "plugins/old.dll": b"o"},
            name="first.7z",
        )
        result = mm.install_archive(
            self.plan(first.read_bytes(), tag="v2.5.1"), self.client
        )
        target = mm.drive_c(self.prefix) / "Modding" / "MO2"
        self.assertEqual(result.executable, target / "ModOrganizer.exe")
        self.assertFalse(result.updated)
        self.assertEqual(result.verified_by, ("GitHub sha256 digest",))
        self.assertTrue((target / "portable.txt").is_file())
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        installed = mm.detect_installed(mm.MOD_ORGANIZER_2, self.prefix)
        self.assertEqual(installed.version, "v2.5.1")
        (target / "mods" / "MyMod").mkdir(parents=True)
        (target / "ModOrganizer.ini").write_text("[General]\n")

        second = build_archive(
            self.tmp,
            {"ModOrganizer.exe": b"new", "plugins/new.dll": b"n"},
            name="second.7z",
        )
        result = mm.install_archive(self.plan(second.read_bytes()), self.client)
        self.assertTrue(result.updated)
        self.assertEqual((target / "ModOrganizer.exe").read_bytes(), b"new")
        self.assertTrue((target / "plugins" / "new.dll").is_file())
        self.assertTrue((target / "plugins" / "old.dll").is_file())
        self.assertTrue((target / "mods" / "MyMod").is_dir())
        self.assertEqual((target / "ModOrganizer.ini").read_text(), "[General]\n")
        self.assertEqual(
            mm.detect_installed(mm.MOD_ORGANIZER_2, self.prefix).version, "v2.5.2"
        )
        leftovers = [
            item.name
            for item in target.parent.iterdir()
            if item.name.startswith(".proton-launcher-") and item.name != mm.MARKER_NAME
        ]
        self.assertEqual(leftovers, [])

    def test_archive_in_a_single_folder_is_unwrapped(self):
        archive = build_archive(self.tmp, {"MO2/ModOrganizer.exe": b"MZ"})
        result = mm.install_archive(self.plan(archive.read_bytes()), self.client)
        self.assertEqual(result.executable.read_bytes(), b"MZ")

    def test_checksum_mismatch_installs_nothing(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ"})
        plan = self.plan(archive.read_bytes())
        # Same length, so only the digest catches it.
        self.opener.routes[plan.asset.url] = bytes(
            byte ^ 0xFF for byte in archive.read_bytes()
        )
        with self.assertRaises(ChecksumError):
            mm.install_archive(plan, self.client)
        modding = mm.drive_c(self.prefix) / "Modding"
        self.assertEqual(list(modding.iterdir()), [])

    def test_archive_without_the_program_is_refused(self):
        archive = build_archive(self.tmp, {"readme.txt": b"hi"})
        with self.assertRaisesRegex(mm.ModManagerError, "ModOrganizer.exe"):
            mm.install_archive(self.plan(archive.read_bytes()), self.client)
        self.assertFalse((mm.drive_c(self.prefix) / "Modding" / "MO2").exists())

    def test_cancelled_download_cleans_up(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ"})
        with self.assertRaises(InstallCancelled):
            mm.install_archive(
                self.plan(archive.read_bytes()), self.client, cancel=lambda: True
            )
        modding = mm.drive_c(self.prefix) / "Modding"
        self.assertEqual(list(modding.iterdir()), [])

    def test_unverified_release_still_installs(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ"})
        result = mm.install_archive(
            self.plan(archive.read_bytes(), digest=False), self.client
        )
        self.assertEqual(result.verified_by, ())

    def install_first(self) -> Path:
        first = build_archive(
            self.tmp,
            {"ModOrganizer.exe": b"old", "plugins": b"a file", "lib/a.dll": b"a"},
            name="first.7z",
        )
        mm.install_archive(self.plan(first.read_bytes(), tag="v2.5.1"), self.client)
        return mm.drive_c(self.prefix) / "Modding" / "MO2"

    def snapshot(self, root: Path) -> dict[str, bytes | None]:
        return {
            path.relative_to(root).as_posix(): (
                path.read_bytes() if path.is_file() else None
            )
            for path in root.rglob("*")
        }

    def assert_unchanged(self, target: Path, before: dict) -> None:
        self.assertEqual(self.snapshot(target), before)
        self.assertEqual(
            mm.detect_installed(mm.MOD_ORGANIZER_2, self.prefix).version, "v2.5.1"
        )
        leftovers = [
            item.name
            for item in target.parent.iterdir()
            if item.name.startswith(".proton-launcher-") and item.name != mm.MARKER_NAME
        ]
        self.assertEqual(leftovers, [])

    def test_update_conflict_is_found_before_anything_changes(self):
        target = self.install_first()
        before = self.snapshot(target)
        # The new release has a plugins folder where the old one has a file.
        second = build_archive(
            self.tmp,
            {"ModOrganizer.exe": b"new", "plugins/new.dll": b"n", "lib/b.dll": b"b"},
            name="second.7z",
        )
        with self.assertRaisesRegex(mm.ModManagerError, "plugins"):
            mm.install_archive(self.plan(second.read_bytes()), self.client)
        self.assert_unchanged(target, before)

    def test_failed_update_restores_replaced_files(self):
        target = self.install_first()
        before = self.snapshot(target)
        second = build_archive(
            self.tmp,
            {
                "ModOrganizer.exe": b"new",
                "lib/a.dll": b"new a",
                "lib/b.dll": b"b",
                "new/c.dll": b"c",
                "zz.dll": b"z",
            },
            name="second.7z",
        )
        real_replace = os.replace

        def failing_replace(source, destination):
            if Path(destination).name == "c.dll":
                raise OSError("disk full")
            return real_replace(source, destination)

        with patch.object(mm.os, "replace", failing_replace):
            with self.assertRaisesRegex(mm.ModManagerError, "disk full"):
                mm.install_archive(self.plan(second.read_bytes()), self.client)
        self.assert_unchanged(target, before)

    def test_oversized_archive_is_refused_before_extraction(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ" * 100})
        with patch.object(mm, "MAX_EXTRACTED_BYTES", 50):
            with self.assertRaisesRegex(UnsafeArchiveError, "larger"):
                mm.install_archive(self.plan(archive.read_bytes()), self.client)
        self.assertFalse((mm.drive_c(self.prefix) / "Modding" / "MO2").exists())

    def test_interrupted_download_is_a_mod_manager_error(self):
        archive = build_archive(self.tmp, {"ModOrganizer.exe": b"MZ"})
        plan = self.plan(archive.read_bytes())
        self.opener.broken[plan.asset.url] = http.client.IncompleteRead(b"x", 10)
        with self.assertRaisesRegex(mm.ModManagerError, "Could not download"):
            mm.install_archive(plan, self.client)
        modding = mm.drive_c(self.prefix) / "Modding"
        self.assertEqual(list(modding.iterdir()), [])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        releases = parse_releases(MO2_RELEASES)
        self.release, self.asset = mm.latest_manager_release(
            mm.MOD_ORGANIZER_2, releases
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_uninitialized_prefix_is_refused(self):
        with self.assertRaisesRegex(mm.ModManagerError, "Launch the game once"):
            mm.plan_install(
                mm.MOD_ORGANIZER_2, self.tmp / "missing", self.release, self.asset
            )

    def test_foreign_folder_is_not_overwritten(self):
        prefix = make_prefix(self.tmp)
        target = mm.drive_c(prefix) / "Modding" / "MO2"
        target.mkdir(parents=True)
        (target / "notes.txt").write_text("mine")
        with self.assertRaisesRegex(mm.ModManagerError, "already exists"):
            mm.plan_install(mm.MOD_ORGANIZER_2, prefix, self.release, self.asset)

    def test_linked_modding_folder_is_refused(self):
        prefix = make_prefix(self.tmp)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (mm.drive_c(prefix) / "Modding").symlink_to(elsewhere)
        with self.assertRaisesRegex(mm.ModManagerError, "symbolic link"):
            mm.plan_install(mm.MOD_ORGANIZER_2, prefix, self.release, self.asset)

    def test_markers_follow_a_copied_prefix(self):
        original = make_prefix(self.tmp)
        target = mm.drive_c(original) / "Modding" / "MO2"
        target.mkdir(parents=True)
        (target / "ModOrganizer.exe").write_bytes(b"MZ")
        mm.write_marker(original, mm.MOD_ORGANIZER_2, "v2.5.2", target)
        marker = mm.read_markers(original)[mm.MOD_ORGANIZER_2.id]
        self.assertEqual(marker["path"], "Modding/MO2")

        copy = self.tmp / "copy"
        shutil.copytree(original, copy, symlinks=True)
        installed = mm.detect_installed(mm.MOD_ORGANIZER_2, copy)
        copied = mm.drive_c(copy) / "Modding" / "MO2"
        self.assertEqual(installed.executable, copied / "ModOrganizer.exe")
        self.assertEqual(installed.version, "v2.5.2")
        plan = mm.plan_install(
            mm.MOD_ORGANIZER_2, copy, self.release, self.asset, installed
        )
        self.assertEqual(plan.install_dir, copied)

    def test_legacy_absolute_markers_are_rebased_or_ignored(self):
        original = make_prefix(self.tmp)
        custom = mm.drive_c(original) / "Tools" / "MO2"
        custom.mkdir(parents=True)
        (custom / "ModOrganizer.exe").write_bytes(b"MZ")
        marker_file = mm.drive_c(original) / "Modding" / mm.MARKER_NAME

        def legacy(prefix, path):
            marker_file = mm.drive_c(prefix) / "Modding" / mm.MARKER_NAME
            marker_file.parent.mkdir(parents=True, exist_ok=True)
            marker_file.write_text(
                json.dumps({"mo2": {"tag": "v2.5.0", "path": str(path)}})
            )

        legacy(original, custom)
        self.assertTrue(marker_file.is_file())
        # Inside the prefix: accepted as it is.
        installed = mm.detect_installed(mm.MOD_ORGANIZER_2, original)
        self.assertEqual(installed.directory, custom)
        self.assertEqual(installed.version, "v2.5.0")
        # A copy whose marker still names the original: rebased onto the copy.
        copy = self.tmp / "copy"
        shutil.copytree(original, copy, symlinks=True)
        installed = mm.detect_installed(mm.MOD_ORGANIZER_2, copy)
        self.assertEqual(installed.directory, mm.drive_c(copy) / "Tools" / "MO2")
        self.assertEqual(installed.version, "v2.5.0")
        # No counterpart in this prefix: not installed.
        other = make_prefix(self.tmp / "other")
        legacy(other, custom)
        self.assertIsNone(mm.detect_installed(mm.MOD_ORGANIZER_2, other))
        # Relative markers that climb out of drive C: are ignored.
        mm.write_marker(other, mm.MOD_ORGANIZER_2, "v1", mm.drive_c(other))
        markers = json.loads(
            (mm.drive_c(other) / "Modding" / mm.MARKER_NAME).read_text()
        )
        markers["mo2"]["path"] = "../../../../copy/pfx/drive_c/Tools/MO2"
        (mm.drive_c(other) / "Modding" / mm.MARKER_NAME).write_text(json.dumps(markers))
        self.assertIsNone(mm.detect_installed(mm.MOD_ORGANIZER_2, other))

    def test_windows_install_dir(self):
        prefix = make_prefix(self.tmp)
        plan = mm.plan_install(mm.VORTEX, prefix, self.release, self.asset)
        self.assertEqual(plan.windows_install_dir, "C:\\Modding\\Vortex")
        self.assertFalse(plan.update)

    def test_prefix_in_use(self):
        prefix = self.tmp / "compatdata" / "42"
        self.assertTrue(mm.prefix_in_use(["", str(prefix) + "/"], prefix))
        self.assertFalse(mm.prefix_in_use([str(self.tmp / "other")], prefix))


class VortexInstallerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.prefix = make_prefix(self.tmp)
        self.game = make_game(self.tmp)
        self.proton = self.tmp / "Proton" / "proton"
        self.proton.parent.mkdir()
        self.proton.touch()
        self.payload = b"MZ installer"
        digest = "sha256:" + hashlib.sha256(self.payload).hexdigest()
        self.release = parse_releases(
            [
                {
                    "tag_name": "v2.11.0",
                    "assets": [asset("vortex-setup-2.11.0.exe", digest, 12)],
                }
            ]
        )[0]
        self.opener = FakeOpener()
        self.opener.routes[self.release.assets[0].url] = self.payload
        self.client = ReleaseClient(self.opener, self.tmp / "cache", token="")

    def tearDown(self):
        self.directory.cleanup()

    def download(self) -> mm.DownloadedInstaller:
        installed = mm.detect_installed(mm.VORTEX, self.prefix)
        plan = mm.plan_install(
            mm.VORTEX, self.prefix, self.release, self.release.assets[0], installed
        )
        return mm.download_installer(plan, self.client)

    def test_silent_installer_launch_spec(self):
        download = self.download()
        self.assertEqual(download.path.read_bytes(), self.payload)
        self.assertEqual(download.verified_by, ("GitHub sha256 digest",))
        with patch.dict(os.environ, {"HOME": str(self.tmp)}):
            spec = mm.build_installer_spec(self.game, str(self.proton), download)
        self.assertEqual(spec.program, str(self.proton))
        self.assertEqual(
            spec.arguments,
            ["run", str(download.path), "/S", "/D=C:\\Modding\\Vortex"],
        )
        self.assertEqual(spec.environment["STEAM_COMPAT_DATA_PATH"], str(self.prefix))
        self.assertEqual(spec.working_directory, str(download.path.parent))
        mm.cleanup_installer(download)
        self.assertFalse(download.path.parent.exists())

    def test_interrupted_download_is_a_mod_manager_error(self):
        url = self.release.assets[0].url
        for error in (
            http.client.IncompleteRead(b"MZ", 10),
            http.client.HTTPException("bad response"),
            OSError("connection reset"),
        ):
            with self.subTest(error=type(error).__name__):
                self.opener.broken[url] = error
                with self.assertRaisesRegex(mm.ModManagerError, "Could not download"):
                    self.download()
                modding = mm.drive_c(self.prefix) / "Modding"
                self.assertEqual(list(modding.iterdir()), [])

    def test_installer_spec_needs_proton(self):
        download = self.download()
        with self.assertRaisesRegex(mm.ModManagerError, "Proton"):
            mm.build_installer_spec(self.game, "", download)

    def test_finish_checks_the_program_and_records_the_release(self):
        download = self.download()
        with self.assertRaisesRegex(mm.ModManagerError, "does not exist"):
            mm.finish_installer(download)
        executable = mm.drive_c(self.prefix) / "Modding" / "Vortex" / "Vortex.exe"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"MZ")
        result = mm.finish_installer(download)
        self.assertEqual(result.executable, executable)
        installed = mm.detect_installed(mm.VORTEX, self.prefix)
        self.assertEqual(
            (installed.executable, installed.version), (executable, "v2.11.0")
        )

    def test_update_uses_the_existing_folder_and_needs_a_new_program(self):
        existing = mm.drive_c(self.prefix) / "Program Files" / "Vortex"
        existing.mkdir(parents=True)
        (existing / "Vortex.exe").write_bytes(b"MZ old")
        download = self.download()
        self.assertTrue(download.plan.update)
        self.assertEqual(
            mm.installer_arguments(download.plan),
            ["/S", "/D=C:\\Program Files\\Vortex"],
        )
        with self.assertRaisesRegex(mm.ModManagerError, "without replacing"):
            mm.finish_installer(download)
        (existing / "Vortex.exe").unlink()
        (existing / "Vortex.exe").write_bytes(b"MZ new build")
        self.assertTrue(mm.finish_installer(download).updated)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.game = make_game(self.tmp)
        self.base = LaunchProfile(
            "default",
            "Default",
            self.game.key,
            proton_path="/opt/proton/proton",
            use_default_proton=False,
            executable="/games/Game.exe",
            launch_wemod=True,
        )
        self.exe = self.tmp / "pfx" / "drive_c" / "Modding" / "MO2" / "ModOrganizer.exe"

    def tearDown(self):
        self.directory.cleanup()

    def test_profile_uses_the_game_proton_only(self):
        outcome = mm.add_manager_profile(
            [self.base], self.game, self.base, mm.MOD_ORGANIZER_2, self.exe
        )
        self.assertTrue(outcome.created)
        profile = outcome.profile
        self.assertEqual(profile.name, "Mod Organizer 2")
        self.assertEqual(profile.executable, str(self.exe))
        self.assertEqual(profile.proton_path, "/opt/proton/proton")
        self.assertFalse(profile.use_default_proton)
        self.assertFalse(profile.launch_wemod)
        self.assertNotEqual(profile.id, self.base.id)

    def test_existing_profile_with_the_name_is_not_overwritten(self):
        store = ConfigStore(self.tmp / "config.json")
        other = LaunchProfile(
            "other", "Mod Organizer 2", self.game.key, executable="/x/Other.exe"
        )
        store.put_profile(self.base)
        store.put_profile(other)
        outcome = mm.add_manager_profile(
            store.profiles(self.game.key),
            self.game,
            self.base,
            mm.MOD_ORGANIZER_2,
            self.exe,
        )
        self.assertTrue(outcome.created)
        self.assertEqual(outcome.profile.name, "Mod Organizer 2 (2)")
        store.put_profile(outcome.profile)
        reloaded = ConfigStore(self.tmp / "config.json")
        self.assertEqual(reloaded.validation_issues, [])
        by_id = {item.id: item for item in reloaded.profiles(self.game.key)}
        self.assertEqual(by_id["other"].executable, "/x/Other.exe")
        self.assertEqual(by_id[outcome.profile.id].executable, str(self.exe))

    def test_profile_already_running_the_manager_is_reused(self):
        existing = mm.manager_profile(
            self.game, self.base, mm.MOD_ORGANIZER_2, self.exe, "My MO2"
        )
        outcome = mm.add_manager_profile(
            [self.base, existing], self.game, self.base, mm.MOD_ORGANIZER_2, self.exe
        )
        self.assertFalse(outcome.created)
        self.assertIs(outcome.profile, existing)

    def test_native_profile_is_refused(self):
        native = LaunchProfile("n", "Native", self.game.key, use_native_runtime=True)
        with self.assertRaisesRegex(mm.ModManagerError, "Proton"):
            mm.add_manager_profile([], self.game, native, mm.VORTEX, self.exe)

    def test_unique_names(self):
        self.assertEqual(mm.unique_profile_name("Vortex", ["vortex"]), "Vortex (2)")
        self.assertEqual(
            mm.unique_profile_name("Vortex", ["Vortex", "Vortex (2)"]), "Vortex (3)"
        )
        self.assertEqual(mm.unique_profile_name("Vortex", ["Default"]), "Vortex")


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from proton_launcher.mod_manager_dialog import ModManagerDialog

        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.prefix = make_prefix(self.tmp)
        self.game = make_game(self.tmp)
        self.proton = self.tmp / "Proton" / "proton"
        self.proton.parent.mkdir()
        self.proton.touch()
        self.saved: list[LaunchProfile] = []
        self.started: list = []
        self.active: list[str] = []
        self.opener = FakeOpener()
        payload = b"MZ installer"
        self.opener.routes["https://example.invalid/vortex-setup-2.11.0.exe"] = payload
        for manager, releases in (
            (mm.MOD_ORGANIZER_2, MO2_RELEASES),
            (mm.VORTEX, VORTEX_RELEASES),
        ):
            self.opener.routes[manager.release_source().api_url()] = json.dumps(
                releases
            ).encode()
        base = LaunchProfile(
            "default",
            "Default",
            self.game.key,
            proton_path=str(self.proton),
            use_default_proton=True,
        )
        self.dialog = ModManagerDialog(
            self.game,
            base,
            str(self.proton),
            self.prefix,
            existing_profiles=lambda: [base, *self.saved],
            save_profile=self.saved.append,
            active_prefixes=lambda: list(self.active),
            start_installer=self.start_installer,
            session_active=lambda _record: False,
            stop_session=lambda _record: None,
            client=ReleaseClient(self.opener, self.tmp / "cache", token=""),
            auto_refresh=False,
        )
        self.dialog.manager_combo.setCurrentIndex(
            self.dialog.manager_combo.findData("vortex")
        )

    def tearDown(self):
        self.dialog.deleteLater()
        self.app.processEvents()
        self.directory.cleanup()

    def start_installer(self, spec, label):
        self.started.append(spec)
        executable = mm.drive_c(self.prefix) / "Modding" / "Vortex" / "Vortex.exe"
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_bytes(b"MZ")
        return object()

    def wait(self):
        deadline = time.monotonic() + 10
        while self.dialog.is_busy() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertFalse(self.dialog.is_busy())

    def test_refresh_shows_latest_release(self):
        self.dialog.refresh()
        self.wait()
        self.assertIn("v2.11.0", self.dialog.latest_label.text())
        self.assertEqual(self.dialog.install_button.text(), "Install")
        self.assertFalse(self.dialog.profile_button.isEnabled())

    def test_vortex_install_runs_installer_and_creates_profile(self):
        self.dialog.install()
        self.wait()  # download
        self.wait()  # installer session
        self.assertEqual(len(self.started), 1)
        self.assertEqual(
            self.started[0].arguments[-2:], ["/S", "/D=C:\\Modding\\Vortex"]
        )
        self.assertEqual([item.name for item in self.saved], ["Vortex"])
        self.assertTrue(self.saved[0].use_default_proton)
        self.assertIs(self.dialog.profile, self.saved[0])
        self.assertTrue(self.dialog.profile_button.isEnabled())
        # Creating it again reuses the profile instead of adding another.
        self.dialog.create_profile_only()
        self.assertEqual(len(self.saved), 1)
        staging = [
            item
            for item in (mm.drive_c(self.prefix) / "Modding").iterdir()
            if item.name.startswith(".proton-launcher-extract-")
        ]
        self.assertEqual(staging, [])

    def test_running_session_in_prefix_blocks_install(self):
        self.active.append(str(self.prefix))
        self.dialog.install()
        self.wait()
        self.assertIn("running in this prefix", self.dialog.status_label.text())
        self.assertEqual(self.started, [])
        self.assertEqual(self.saved, [])


class MainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from proton_launcher.models import ProtonInstallation
        from proton_launcher.ui import MainWindow

        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        self.game = make_game(self.tmp)
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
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

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.environment.stop()
        self.directory.cleanup()

    def test_tools_menu_opens_setup_and_selects_the_new_profile(self):
        window = self.window
        self.assertEqual(window.mod_manager_action.text(), "Set up mod manager…")
        seen = {}

        class FakeDialog:
            def __init__(self, game, base, proton_path, prefix, parent, **kwargs):
                seen.update(
                    game=game, base=base, proton=proton_path, prefix=prefix, **kwargs
                )
                self.profile = mm.manager_profile(
                    game, base, mm.VORTEX, prefix / "Vortex.exe"
                )
                kwargs["save_profile"](self.profile)

            def exec(self):
                return 0

        with patch("proton_launcher.ui.ModManagerDialog", FakeDialog):
            window.mod_manager_action.trigger()
        self.assertIs(seen["game"], self.game)
        self.assertEqual(seen["proton"], str(self.tmp / "Proton" / "proton"))
        self.assertEqual(seen["prefix"], self.game.default_prefix.resolve())
        self.assertEqual(window.current_profile.name, "Vortex")
        self.assertEqual(window.profile_combo.currentText(), "Vortex")
        self.assertEqual(seen["active_prefixes"](), [])


if __name__ == "__main__":
    unittest.main()
