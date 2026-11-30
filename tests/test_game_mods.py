# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from proton_launcher import game_mods as gm  # noqa: E402
from proton_launcher.models import GameEntry, GameSource  # noqa: E402
from proton_launcher.profiles import ConfigStore  # noqa: E402
from proton_launcher.proton_builds import (  # noqa: E402
    ChecksumError,
    InstallCancelled,
    ReleaseClient,
    UnsafeArchiveError,
    parse_releases,
)

# --------------------------------------------------------------------------
# Synthetic files


def make_pe(
    machine: int = gm.MACHINE_AMD64,
    imports: tuple[str, ...] = (),
    delay_imports: tuple[str, ...] = (),
) -> bytes:
    """A minimal PE image with an import and a delay-load table."""
    pe64 = machine == gm.MACHINE_AMD64
    optional_size = 240 if pe64 else 224
    pe_offset = 0x80
    section_rva = 0x1000
    section_raw = 0x400
    body = bytearray()
    descriptors = bytearray()
    delay = bytearray()
    names_start = 20 * (len(imports) + 1) + 32 * (len(delay_imports) + 1)
    names = bytearray()

    def name_rva(name: str) -> int:
        rva = section_rva + names_start + len(names)
        names.extend(name.encode() + b"\0")
        return rva

    for name in imports:
        descriptors += struct.pack("<IIIII", 0, 0, 0, name_rva(name), 0)
    descriptors += bytes(20)
    for name in delay_imports:
        delay += struct.pack("<II", 1, name_rva(name)) + bytes(24)
    delay += bytes(32)
    body = descriptors + delay + names
    import_rva = section_rva if imports else 0
    delay_rva = section_rva + len(descriptors) if delay_imports else 0

    header = bytearray(section_raw)
    header[0:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, pe_offset)
    header[pe_offset : pe_offset + 4] = b"PE\0\0"
    coff = pe_offset + 4
    struct.pack_into("<HHIIIHH", header, coff, machine, 1, 0, 0, 0, optional_size, 0)
    optional = coff + 20
    struct.pack_into("<H", header, optional, 0x20B if pe64 else 0x10B)
    if pe64:
        struct.pack_into("<Q", header, optional + 24, 0x140000000)
    else:
        struct.pack_into("<I", header, optional + 28, 0x400000)
    struct.pack_into("<I", header, optional + 60, section_raw)  # SizeOfHeaders
    directories = optional + (112 if pe64 else 96)
    struct.pack_into("<I", header, directories - 4, 16)
    struct.pack_into("<II", header, directories + 8, import_rva, len(descriptors))
    struct.pack_into("<II", header, directories + 13 * 8, delay_rva, len(delay))
    section = optional + optional_size
    raw_size = (len(body) + 0x1FF) & ~0x1FF
    header[section : section + 8] = b".rdata\0\0"
    struct.pack_into(
        "<IIII", header, section + 8, len(body), section_rva, raw_size, section_raw
    )
    return bytes(header) + bytes(body) + bytes(raw_size - len(body))


def make_zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def make_reshade_setup(dll32: bytes | None = None, dll64: bytes | None = None):
    """A setup .exe with the zip appended to its PE image, as reshade.me's."""
    payload = make_zip(
        {
            "ReShade32.dll": dll32 or make_pe(gm.MACHINE_I386, ("kernel32.dll",)),
            "ReShade32.json": b"{}",
            "ReShade64.dll": dll64 or make_pe(gm.MACHINE_AMD64, ("kernel32.dll",)),
            "ReShade64.json": b"{}",
        }
    )
    # A trailing signature block, like the real setup's Authenticode data.
    return make_pe(gm.MACHINE_I386, ("mscoree.dll",)) + payload + b"\0" * 64


RESHADE_PAGE = """<html><body>
<a href="/downloads/ReShade_Setup_6.7.1.exe" class="button">Old</a>
<a href="/downloads/ReShade_Setup_6.8.0.exe" class="button">Download ReShade 6.8.0</a>
<a href="/downloads/ReShade_Setup_6.8.0_Addon.exe" class="button">Add-on</a>
<a href="https://evil.example/downloads/ReShade_Setup_9.9.9.exe">elsewhere</a>
</body></html>"""

# Modelled on builds.bepinex.dev (checked 2026-11-25), newest first.
BE_PAGE = """
<a class="artifact-link" href="/projects/bepinex_be/792/BepInEx-Unity.IL2CPP-win-x64-6.0.0-be.792%2B3448ef7.zip">x</a>
<a class="artifact-link" href="/projects/bepinex_be/793/BepInEx-Unity.Mono-win-x64-6.0.0-be.793%2Bdbc82f0.zip">x</a>
<a class="artifact-link" href="/projects/bepinex_be/793/BepInEx-Unity.IL2CPP-win-x86-6.0.0-be.793%2Bdbc82f0.zip">x</a>
<a class="artifact-link" href="/projects/bepinex_be/793/BepInEx-Unity.IL2CPP-win-x64-6.0.0-be.793%2Bdbc82f0.zip">x</a>
<a class="artifact-link" href="/projects/bepinex_be/793/BepInEx-Unity.IL2CPP-linux-x64-6.0.0-be.793%2Bdbc82f0.zip">x</a>
"""
BE_X64_URL = (
    "https://builds.bepinex.dev/projects/bepinex_be/793/"
    "BepInEx-Unity.IL2CPP-win-x64-6.0.0-be.793%2Bdbc82f0.zip"
)


def asset(name: str, digest: str = "", size: int = 0) -> dict:
    return {
        "name": name,
        "browser_download_url": f"https://example.invalid/{name}",
        "size": size,
        "digest": digest,
    }


def bepinex_releases(digest: str = "", size: int = 0) -> list[dict]:
    # Asset names as published on GitHub (checked 2026-11-25).
    return [
        {
            "tag_name": "v6.0.0-pre.2",
            "name": "BepInEx 6.0.0-pre.2",
            "prerelease": True,
            "published_at": "2024-08-27T19:20:16Z",
            "assets": [asset("BepInEx-Unity.Mono-win-x64-6.0.0-pre.2.zip")],
        },
        {
            "tag_name": "v5.4.23.6",
            "name": "BepInEx 5.4.23.6",
            "prerelease": False,
            "published_at": "2026-10-23T23:52:28Z",
            "assets": [
                asset("BepInEx_linux_x64_5.4.23.6.zip"),
                asset("BepInEx_Patcher_5.4.23.6.zip"),
                asset("BepInEx_win_x64_5.4.23.6.zip", digest, size),
                asset("BepInEx_win_x86_5.4.23.6.zip"),
            ],
        },
        {
            "tag_name": "v5.4.22",
            "name": "BepInEx 5.4.22",
            "prerelease": False,
            "published_at": "2023-08-30T01:05:45Z",
            "assets": [
                asset("BepInEx_unix_5.4.22.0.zip"),
                asset("BepInEx_x64_5.4.22.0.zip"),
                asset("BepInEx_x86_5.4.22.0.zip"),
            ],
        },
    ]


BEPINEX_ZIP_FILES = {
    "winhttp.dll": b"doorstop",
    "doorstop_config.ini": b"[General]\n",
    ".doorstop_version": b"4.3",
    "BepInEx/core/BepInEx.dll": b"core",
}


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200):
        super().__init__(body)
        self.status = status
        self.headers = {"content-length": str(len(body))}


class FakeOpener:
    def __init__(self):
        self.routes: dict[str, bytes] = {}
        self.calls: list[str] = []

    def __call__(self, url, headers, timeout):
        self.calls.append(url)
        if url not in self.routes:
            raise OSError("offline")
        return FakeResponse(self.routes[url])


def unity_game(root: Path, runtime: str = "mono", bits: int = 64) -> Path:
    machine = gm.MACHINE_AMD64 if bits == 64 else gm.MACHINE_I386
    root.mkdir(parents=True, exist_ok=True)
    executable = root / "Game.exe"
    executable.write_bytes(make_pe(machine, ("kernel32.dll",)))
    (root / "UnityPlayer.dll").write_bytes(make_pe(machine, ("opengl32.dll",)))
    if runtime == "il2cpp":
        (root / "GameAssembly.dll").write_bytes(b"MZ")
        (root / "Game_Data" / "il2cpp_data").mkdir(parents=True)
    else:
        (root / "Game_Data" / "Managed").mkdir(parents=True)
    return executable


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# PE headers and graphics APIs


class PeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def write(self, name: str, data: bytes) -> Path:
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def test_reads_bitness_and_imports(self):
        path = self.write(
            "game64.exe",
            make_pe(gm.MACHINE_AMD64, ("KERNEL32.dll", "d3d11.dll"), ("dxgi.dll",)),
        )
        info = gm.read_pe_info(path)
        self.assertEqual(info.bits, 64)
        self.assertEqual(info.imports, ("kernel32.dll", "d3d11.dll", "dxgi.dll"))
        path = self.write("game32.exe", make_pe(gm.MACHINE_I386, ("d3d9.dll",)))
        info = gm.read_pe_info(path)
        self.assertEqual((info.bits, info.imports), (32, ("d3d9.dll",)))

    def test_arm64_is_reported_without_bits(self):
        info = gm.read_pe_info(self.write("arm.exe", make_pe(gm.MACHINE_ARM64)))
        self.assertEqual(info.bits, 0)
        self.assertEqual(gm.describe_machine(info), "ARM64")

    def test_rejects_non_pe_and_truncated_files(self):
        with self.assertRaises(gm.GameModError):
            gm.read_pe_info(self.write("script.sh", b"#!/bin/sh\n"))
        with self.assertRaises(gm.GameModError):
            gm.read_pe_info(self.write("cut.exe", make_pe()[:0x90]))

    def test_api_detection_order_and_mapping(self):
        apis = gm.apis_from_imports(["vulkan-1.dll", "d3d9.dll", "d3d12.dll"])
        self.assertEqual([api.id for api in apis], ["dxgi", "d3d9", "vulkan"])
        self.assertEqual(gm.APIS_BY_ID["dxgi"].proxy, "dxgi")
        self.assertEqual(gm.APIS_BY_ID["opengl"].proxy, "opengl32")
        self.assertEqual(gm.APIS_BY_ID["vulkan"].proxy, "")
        self.assertTrue(gm.APIS_BY_ID["d3d9"].needs_d3dcompiler)
        self.assertFalse(gm.APIS_BY_ID["opengl"].needs_d3dcompiler)

    def test_target_detection_reads_the_executable(self):
        path = self.write("g.exe", make_pe(gm.MACHINE_I386, ("opengl32.dll",)))
        target = gm.detect_reshade_target(path)
        self.assertEqual(target.suggested, gm.API_OPENGL)
        self.assertEqual(target.detected_from, "g.exe")

    def test_unity_games_suggest_direct3d_11(self):
        executable = unity_game(self.tmp / "unity")
        target = gm.detect_reshade_target(executable)
        self.assertEqual([api.id for api in target.apis], ["dxgi", "opengl"])
        self.assertIn("Unity", target.detected_from)

    def test_no_api_detected(self):
        target = gm.detect_reshade_target(self.write("g.exe", make_pe()))
        self.assertIsNone(target.suggested)


# --------------------------------------------------------------------------
# ReShade


class ReShadeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_page_parsing_picks_newest_of_each_build(self):
        releases = gm.parse_reshade_page(RESHADE_PAGE)
        plain = gm.pick_reshade_release(releases, addon=False)
        addon = gm.pick_reshade_release(releases, addon=True)
        self.assertEqual(plain.version, "6.8.0")
        self.assertEqual(
            plain.url, "https://reshade.me/downloads/ReShade_Setup_6.8.0.exe"
        )
        self.assertTrue(addon.url.endswith("ReShade_Setup_6.8.0_Addon.exe"))
        self.assertFalse(any("evil" in item.url for item in releases))
        self.assertEqual(gm.parse_reshade_page("<html></html>"), [])

    def test_extracts_the_dll_matching_the_bitness(self):
        setup = self.tmp / "ReShade_Setup.exe"
        setup.write_bytes(make_reshade_setup())
        for bits in (32, 64):
            target = self.tmp / f"dxgi{bits}.dll"
            gm.extract_reshade_dll(setup, bits, target)
            self.assertEqual(gm.read_pe_info(target).bits, bits)

    def test_rejects_a_dll_of_the_wrong_bitness(self):
        setup = self.tmp / "setup.exe"
        setup.write_bytes(make_reshade_setup(dll64=make_pe(gm.MACHINE_I386)))
        with self.assertRaisesRegex(gm.GameModError, "not a 64-bit"):
            gm.extract_reshade_dll(setup, 64, self.tmp / "dxgi.dll")

    def test_rejects_a_setup_without_archive(self):
        setup = self.tmp / "setup.exe"
        setup.write_bytes(make_pe())
        with self.assertRaisesRegex(gm.GameModError, "no readable archive"):
            gm.extract_reshade_dll(setup, 64, self.tmp / "dxgi.dll")

    def test_ini_points_at_the_shared_shaders(self):
        text = gm.reshade_ini(Path("/home/user/.cache/proton-launcher/shaders"))
        self.assertIn(
            "EffectSearchPaths=Z:\\home\\user\\.cache\\proton-launcher\\shaders"
            "\\Shaders\\**",
            text,
        )
        self.assertIn("TextureSearchPaths=Z:\\home", text)
        self.assertIn("\r\n", text)
        self.assertIn(".\\reshade-shaders\\Shaders", gm.reshade_ini(None))

    def test_native_d3dcompiler_detection(self):
        prefix = self.tmp / "prefix"
        system32 = prefix / "pfx" / "drive_c" / "windows" / "system32"
        syswow64 = system32.parent / "syswow64"
        system32.mkdir(parents=True)
        syswow64.mkdir()
        self.assertFalse(gm.native_d3dcompiler_installed(prefix, 64))
        builtin = b"MZ" + b"\0" * 62 + b"Wine builtin DLL\0"
        (system32 / "d3dcompiler_47.dll").write_bytes(builtin)
        self.assertFalse(gm.native_d3dcompiler_installed(prefix, 64))
        (system32 / "d3dcompiler_47.dll").write_bytes(make_pe())
        self.assertTrue(gm.native_d3dcompiler_installed(prefix, 64))
        self.assertFalse(gm.native_d3dcompiler_installed(prefix, 32))


# --------------------------------------------------------------------------
# Unity and BepInEx


class UnityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_mono_game(self):
        game = gm.detect_unity(unity_game(self.tmp / "mono", "mono", 32))
        self.assertEqual((game.runtime, game.bits, game.bepinex_major), ("mono", 32, 5))
        self.assertEqual(game.data_dir.name, "Game_Data")

    def test_il2cpp_game(self):
        game = gm.detect_unity(unity_game(self.tmp / "il2cpp", "il2cpp"))
        self.assertEqual(
            (game.runtime, game.bits, game.bepinex_major), ("il2cpp", 64, 6)
        )

    def test_old_unity_without_player_dll(self):
        root = self.tmp / "old"
        executable = unity_game(root)
        (root / "UnityPlayer.dll").unlink()
        self.assertEqual(gm.detect_unity(executable).runtime, "mono")

    def test_non_unity_game_is_refused(self):
        executable = self.tmp / "Other.exe"
        executable.write_bytes(make_pe())
        with self.assertRaisesRegex(gm.GameModError, "not a Unity game"):
            gm.detect_unity(executable)

    def test_unity_without_scripting_folder_is_refused(self):
        root = self.tmp / "odd"
        root.mkdir()
        (root / "Game.exe").write_bytes(make_pe())
        (root / "UnityPlayer.dll").write_bytes(make_pe())
        (root / "Game_Data").mkdir()
        with self.assertRaisesRegex(gm.GameModError, "Managed"):
            gm.detect_unity(root / "Game.exe")

    def test_bepinex5_asset_matching(self):
        releases = parse_releases(bepinex_releases())
        release, found = gm.select_bepinex5_asset(releases, 64)
        self.assertEqual(
            (release.tag, found.name), ("v5.4.23.6", "BepInEx_win_x64_5.4.23.6.zip")
        )
        _, found = gm.select_bepinex5_asset(releases, 32)
        self.assertEqual(found.name, "BepInEx_win_x86_5.4.23.6.zip")
        # Older naming without "win_".
        release, found = gm.select_bepinex5_asset(releases[2:], 64)
        self.assertEqual(found.name, "BepInEx_x64_5.4.22.0.zip")
        self.assertIsNone(gm.select_bepinex5_asset(releases[:1], 64))

    def test_bleeding_edge_page_parsing(self):
        build = gm.parse_bepinex_be_page(BE_PAGE, 64)
        self.assertEqual(build.number, 793)
        self.assertEqual(
            build.name, "BepInEx-Unity.IL2CPP-win-x64-6.0.0-be.793+dbc82f0.zip"
        )
        self.assertEqual(build.url, BE_X64_URL)
        self.assertEqual(build.version, "6.0.0-be.793+dbc82f0")
        self.assertEqual(gm.parse_bepinex_be_page(BE_PAGE, 32).number, 793)
        self.assertIsNone(gm.parse_bepinex_be_page("<html></html>", 64))


# --------------------------------------------------------------------------
# Archives


class ZipExtractionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.out = self.tmp / "out"
        self.out.mkdir()

    def tearDown(self):
        self.directory.cleanup()

    def archive(self, entries: list[zipfile.ZipInfo | str]) -> Path:
        path = self.tmp / "a.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for entry in entries:
                archive.writestr(entry, b"data")
        return path

    def test_extracts_files(self):
        files = gm.safe_extract_zip(self.archive(["a/b.txt", "c.txt"]), self.out)
        self.assertEqual(sorted(files), ["a/b.txt", "c.txt"])
        self.assertEqual((self.out / "a" / "b.txt").read_bytes(), b"data")

    def test_rejects_unsafe_members(self):
        link = zipfile.ZipInfo("link")
        link.external_attr = 0o120777 << 16
        for entries in (["../evil"], ["/abs"], ["a\\b"], ["C:/x"], [link]):
            with self.subTest(entries=entries):
                with self.assertRaises(UnsafeArchiveError):
                    gm.safe_extract_zip(self.archive(entries), self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_rejects_case_duplicates(self):
        with self.assertRaises(UnsafeArchiveError):
            gm.safe_extract_zip(self.archive(["A.dll", "a.dll"]), self.out)


# --------------------------------------------------------------------------
# Overrides


class OverrideTests(unittest.TestCase):
    def test_add_records_only_changes(self):
        result, changes = gm.add_overrides(
            {"winhttp": "n,b", "dxgi": "b", "d3d11": "n"},
            {"winhttp": "n,b", "DXGI.dll": "n, b", "d3d9": "n,b"},
        )
        self.assertEqual(
            result, {"winhttp": "n,b", "dxgi": "n,b", "d3d11": "n", "d3d9": "n,b"}
        )
        self.assertEqual(
            changes,
            {
                "dxgi": gm.OverrideChange("n,b", "b"),
                "d3d9": gm.OverrideChange("n,b", None),
            },
        )

    def test_remove_restores_previous_and_keeps_user_edits(self):
        changes = {
            "dxgi": gm.OverrideChange("n,b", "b"),
            "d3d9": gm.OverrideChange("n,b", None),
            "winhttp": gm.OverrideChange("n,b", None),
        }
        result = gm.remove_overrides(
            {"dxgi": "n,b", "d3d9": "n,b", "winhttp": "n", "other": "b"}, changes
        )
        # winhttp was changed by the user afterwards, so it stays.
        self.assertEqual(result, {"dxgi": "b", "winhttp": "n", "other": "b"})


# --------------------------------------------------------------------------
# Manifests


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.store = gm.ManifestStore(self.tmp / "data")
        self.game = self.tmp / "game"
        self.game.mkdir()
        self.staged = self.tmp / "staged"
        self.staged.mkdir()

    def tearDown(self):
        self.directory.cleanup()

    def stage(self, name: str, data: bytes) -> Path:
        path = self.staged / name.replace("/", "_")
        path.write_bytes(data)
        return path

    def install(self, files: dict[str, bytes], cancel=None) -> gm.ComponentInstall:
        install = gm.ComponentInstall(gm.RESHADE, str(self.game), "1.0")
        staged = {name: self.stage(name, data) for name, data in files.items()}
        return gm.install_files(self.store, "key", install, staged, cancel)

    def test_install_and_uninstall_restore_existing_files(self):
        (self.game / "dxgi.dll").write_bytes(b"original")
        install = self.install({"dxgi.dll": b"reshade", "sub/dir/x.txt": b"x"})
        self.assertTrue(install.complete)
        self.assertEqual((self.game / "dxgi.dll").read_bytes(), b"reshade")
        recorded = {item.path: item for item in install.files}
        self.assertEqual(recorded["dxgi.dll"].sha256, sha256(b"reshade"))
        self.assertEqual(recorded["dxgi.dll"].backup, "dxgi.dll")
        self.assertEqual(recorded["sub/dir/x.txt"].backup, "")
        self.assertEqual(sorted(install.directories), ["sub", "sub/dir"])
        self.assertEqual(self.store.get("key", gm.RESHADE).files, install.files)

        result = gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertTrue(result.finished)
        self.assertEqual((self.game / "dxgi.dll").read_bytes(), b"original")
        self.assertEqual(result.restored, ["dxgi.dll"])
        self.assertFalse((self.game / "sub").exists())
        self.assertIsNone(self.store.get("key", gm.RESHADE))
        self.assertFalse(self.store.backup_dir("key", gm.RESHADE).exists())

    def test_modified_files_are_kept_until_forced(self):
        (self.game / "dxgi.dll").write_bytes(b"original")
        self.install({"dxgi.dll": b"reshade", "ReShade.ini": b"[GENERAL]"})
        (self.game / "dxgi.dll").write_bytes(b"user replaced it")
        (self.game / "ReShade.log").write_text("log")
        result = gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertFalse(result.finished)
        self.assertEqual(result.modified, ["dxgi.dll"])
        self.assertEqual(result.removed, ["ReShade.ini"])
        self.assertEqual((self.game / "dxgi.dll").read_bytes(), b"user replaced it")
        self.assertIn("left in place", gm.summarize_uninstall(result))
        remaining = self.store.get("key", gm.RESHADE)
        self.assertEqual([item.path for item in remaining.files], ["dxgi.dll"])

        forced = gm.uninstall_component(
            self.store, "key", gm.RESHADE, remove_modified=True
        )
        self.assertTrue(forced.finished)
        self.assertEqual((self.game / "dxgi.dll").read_bytes(), b"original")
        # Files the mod created itself are never touched.
        self.assertTrue((self.game / "ReShade.log").exists())

    def test_missing_files_still_restore_backups(self):
        (self.game / "dxgi.dll").write_bytes(b"original")
        self.install({"dxgi.dll": b"reshade"})
        (self.game / "dxgi.dll").unlink()
        result = gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertEqual(result.missing, ["dxgi.dll"])
        self.assertEqual((self.game / "dxgi.dll").read_bytes(), b"original")

    def test_folders_with_other_files_are_kept(self):
        self.install({"BepInEx/core/BepInEx.dll": b"core"})
        (self.game / "BepInEx" / "config").mkdir()
        (self.game / "BepInEx" / "config" / "x.cfg").write_text("x")
        result = gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertEqual(result.kept_directories, ["BepInEx"])
        self.assertFalse((self.game / "BepInEx" / "core").exists())

    def test_existing_spelling_is_reused(self):
        (self.game / "DXGI.dll").write_bytes(b"original")
        install = self.install({"dxgi.dll": b"reshade"})
        self.assertEqual([item.path for item in install.files], ["DXGI.dll"])
        self.assertEqual(sorted(p.name for p in self.game.iterdir()), ["DXGI.dll"])

    def test_cancel_rolls_back(self):
        (self.game / "a.dll").write_bytes(b"original")
        calls = []

        def cancel():
            calls.append(1)
            return len(calls) > 1

        with self.assertRaises(InstallCancelled):
            self.install({"a.dll": b"new", "b/c.dll": b"new"}, cancel)
        self.assertEqual((self.game / "a.dll").read_bytes(), b"original")
        self.assertFalse((self.game / "b").exists())
        self.assertIsNone(self.store.get("key", gm.RESHADE))

    def test_refuses_links_and_outside_paths(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.game / "linked").symlink_to(outside)
        with self.assertRaisesRegex(gm.GameModError, "link"):
            self.install({"linked/x.dll": b"x"})
        self.assertEqual(list(outside.iterdir()), [])
        (self.game / "dxgi.dll").symlink_to(outside / "target.dll")
        with self.assertRaisesRegex(gm.GameModError, "not a regular file"):
            self.install({"dxgi.dll": b"x"})
        with self.assertRaises(gm.GameModError):
            self.install({"../escape.dll": b"x"})

    def test_uninstall_refuses_a_game_folder_replaced_by_a_link(self):
        self.install({"BepInEx/core/BepInEx.dll": b"core", "winhttp.dll": b"w"})
        other = self.tmp / "other"
        self.game.rename(other)
        self.game.symlink_to(other)
        with self.assertRaisesRegex(gm.GameModError, "link"):
            gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertEqual((other / "winhttp.dll").read_bytes(), b"w")
        self.assertEqual((other / "BepInEx/core/BepInEx.dll").read_bytes(), b"core")
        self.assertIsNotNone(self.store.get("key", gm.RESHADE))

    def test_uninstall_refuses_a_parent_folder_replaced_by_a_link(self):
        self.install({"BepInEx/core/BepInEx.dll": b"core", "winhttp.dll": b"w"})
        other = self.tmp / "other"
        (self.game / "BepInEx").rename(other)
        (self.game / "BepInEx").symlink_to(other)
        with self.assertRaisesRegex(gm.GameModError, "link"):
            gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertEqual((other / "core/BepInEx.dll").read_bytes(), b"core")
        # Nothing was changed, not even the files outside the link.
        self.assertEqual((self.game / "winhttp.dll").read_bytes(), b"w")
        self.assertIsNotNone(self.store.get("key", gm.RESHADE))

    def test_manifest_round_trip(self):
        install = gm.ComponentInstall(
            gm.BEPINEX,
            "/games/x",
            "5.4",
            12.5,
            [gm.InstalledFile("winhttp.dll", "ab", "winhttp.dll")],
            ["BepInEx"],
            {"winhttp": gm.OverrideChange("n,b", None)},
            "default",
            "mono",
            True,
        )
        self.store.put("key", install)
        self.assertEqual(self.store.get("key", gm.BEPINEX), install)
        self.assertEqual(self.store.load("other"), {})
        path = self.store.slot("key") / gm.MANIFEST_NAME
        path.write_text("not json")
        self.assertEqual(self.store.load("key"), {})


# --------------------------------------------------------------------------
# Whole installs with the network mocked


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.store = gm.ManifestStore(self.tmp / "data")
        self.cache = self.tmp / "cache"
        self.opener = FakeOpener()
        self.client = ReleaseClient(self.opener, self.tmp / "api-cache", token="")
        self.opener.routes[gm.RESHADE_HOME] = RESHADE_PAGE.encode()
        self.opener.routes["https://reshade.me/downloads/ReShade_Setup_6.8.0.exe"] = (
            make_reshade_setup()
        )
        self.opener.routes[gm.SHADERS_URL] = make_zip(
            {
                "reshade-shaders-slim/Shaders/ReShade.fxh": b"//",
                "reshade-shaders-slim/Textures/lut.png": b"png",
            }
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_reshade_install(self):
        game = self.tmp / "game"
        game.mkdir()
        executable = game / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_AMD64, ("d3d11.dll",)))
        (game / "dxgi.dll").write_bytes(b"original")
        target = gm.detect_reshade_target(executable)
        stages = []
        outcome = gm.install_reshade(
            self.store,
            "key",
            "default",
            target,
            target.suggested,
            self.client,
            self.cache,
            progress=lambda stage, *_: stages.append(stage),
        )
        self.assertEqual(outcome.wanted_overrides, {"dxgi": "n,b"})
        self.assertTrue(outcome.needs_d3dcompiler)
        self.assertEqual(gm.read_pe_info(game / "dxgi.dll").bits, 64)
        shaders = gm.reshade_shaders_dir(self.cache)
        self.assertTrue((shaders / "Shaders" / "ReShade.fxh").is_file())
        ini = (game / "ReShade.ini").read_text()
        self.assertIn(gm.wine_path(shaders / "Shaders"), ini)
        self.assertIn("download", stages)
        installed = self.store.get("key", gm.RESHADE)
        self.assertEqual((installed.version, installed.variant), ("6.8.0", "dxgi"))
        # No temporary files are left in the cache.
        self.assertEqual(
            sorted(p.name for p in self.cache.iterdir()), ["reshade-shaders"]
        )

        # Reinstalling for another API replaces the old proxy DLL.
        outcome = gm.install_reshade(
            self.store,
            "key",
            "default",
            target,
            gm.API_D3D9,
            self.client,
            self.cache,
            shaders=False,
        )
        self.assertEqual((game / "dxgi.dll").read_bytes(), b"original")
        self.assertTrue((game / "d3d9.dll").is_file())
        self.assertIn("reshade-shaders\\Shaders", (game / "ReShade.ini").read_text())

    def reshade_game(self) -> tuple[Path, gm.ReShadeTarget]:
        game = self.tmp / "game"
        game.mkdir()
        executable = game / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_AMD64, ("d3d11.dll",)))
        (game / "dxgi.dll").write_bytes(b"original")
        return game, gm.detect_reshade_target(executable)

    def install(self, target: gm.ReShadeTarget, api: gm.GraphicsApi):
        return gm.install_reshade(
            self.store,
            "key",
            "default",
            target,
            api,
            self.client,
            self.cache,
            shaders=False,
        )

    def snapshot(self, game: Path) -> dict[str, bytes]:
        return {
            path.relative_to(game).as_posix(): path.read_bytes()
            for path in game.rglob("*")
            if path.is_file()
        }

    def test_update_refused_for_changed_files_changes_nothing(self):
        game, target = self.reshade_game()
        self.install(target, gm.API_DXGI)
        (game / "ReShade.ini").write_text("[GENERAL]\nEdited=1\n")
        before = self.snapshot(game)
        manifest = self.store.get("key", gm.RESHADE).to_dict()
        with self.assertRaisesRegex(gm.GameModError, "ReShade.ini"):
            self.install(target, gm.API_D3D9)
        self.assertEqual(self.snapshot(game), before)
        self.assertEqual(self.store.get("key", gm.RESHADE).to_dict(), manifest)
        # The old install can still be removed, with the original put back.
        gm.uninstall_component(self.store, "key", gm.RESHADE, remove_modified=True)
        self.assertEqual((game / "dxgi.dll").read_bytes(), b"original")

    def test_failed_update_puts_the_previous_install_back(self):
        game, target = self.reshade_game()
        self.install(target, gm.API_DXGI)
        before = self.snapshot(game)
        previous = self.store.get("key", gm.RESHADE)
        real_copy = gm._copy_into_place
        calls = []

        def failing_copy(source, destination):
            calls.append(destination)
            if len(calls) == 2:
                raise OSError("disk full")
            return real_copy(source, destination)

        with patch.object(gm, "_copy_into_place", failing_copy):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.install(target, gm.API_D3D9)
        self.assertEqual(self.snapshot(game), before)
        restored = self.store.get("key", gm.RESHADE)
        self.assertEqual(
            (restored.version, restored.variant, restored.complete),
            (previous.version, previous.variant, previous.complete),
        )
        self.assertEqual(
            [(item.path, item.sha256, item.backup) for item in restored.files],
            [(item.path, item.sha256, item.backup) for item in previous.files],
        )
        self.assertEqual(restored.overrides, previous.overrides)
        gm.uninstall_component(self.store, "key", gm.RESHADE)
        self.assertEqual((game / "dxgi.dll").read_bytes(), b"original")
        self.assertFalse((game / "ReShade.ini").exists())

    def test_vulkan_is_refused(self):
        executable = self.tmp / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_AMD64, ("vulkan-1.dll",)))
        target = gm.detect_reshade_target(executable)
        with self.assertRaisesRegex(gm.GameModError, "Vulkan layer"):
            gm.install_reshade(
                self.store, "key", "", target, target.suggested, self.client, self.cache
            )
        self.assertEqual(self.opener.calls, [])

    def bepinex_routes(self, data: bytes, digest: str = "") -> None:
        source = gm.bepinex_source()
        self.opener.routes[source.api_url()] = json.dumps(
            bepinex_releases(digest, len(data))
        ).encode()
        self.opener.routes["https://example.invalid/BepInEx_win_x64_5.4.23.6.zip"] = (
            data
        )

    def test_bepinex5_install_verifies_the_digest(self):
        data = make_zip(BEPINEX_ZIP_FILES)
        self.bepinex_routes(data, "sha256:" + sha256(data))
        game = gm.detect_unity(unity_game(self.tmp / "game"))
        outcome = gm.install_bepinex(
            self.store, "key", "default", game, self.client, self.cache
        )
        self.assertEqual(outcome.wanted_overrides, {"winhttp": "n,b"})
        self.assertEqual(outcome.verified_by, ("GitHub sha256 digest",))
        self.assertTrue(
            (self.tmp / "game" / "BepInEx" / "core" / "BepInEx.dll").is_file()
        )
        self.assertEqual(outcome.install.version, "5.4.23.6")

    def test_bepinex_checksum_mismatch_changes_nothing(self):
        data = make_zip(BEPINEX_ZIP_FILES)
        self.bepinex_routes(data, "sha256:" + "0" * 64)
        game = gm.detect_unity(unity_game(self.tmp / "game"))
        with self.assertRaises(ChecksumError):
            gm.install_bepinex(self.store, "key", "", game, self.client, self.cache)
        self.assertFalse((self.tmp / "game" / "winhttp.dll").exists())
        self.assertIsNone(self.store.get("key", gm.BEPINEX))

    def test_bepinex6_for_il2cpp_comes_from_the_builds_site(self):
        self.opener.routes[gm.BEPINEX_BE_URL] = BE_PAGE.encode()
        self.opener.routes[BE_X64_URL] = make_zip(BEPINEX_ZIP_FILES)
        game = gm.detect_unity(unity_game(self.tmp / "game", "il2cpp"))
        outcome = gm.install_bepinex(
            self.store, "key", "", game, self.client, self.cache
        )
        self.assertEqual(outcome.install.version, "6.0.0-be.793+dbc82f0")
        self.assertEqual(outcome.install.variant, "il2cpp")
        self.assertIn(BE_X64_URL, self.opener.calls)

    def test_bepinex_zip_without_doorstop_is_refused(self):
        self.bepinex_routes(make_zip({"readme.txt": b"x"}))
        game = gm.detect_unity(unity_game(self.tmp / "game"))
        with self.assertRaisesRegex(gm.GameModError, "winhttp.dll"):
            gm.install_bepinex(self.store, "key", "", game, self.client, self.cache)


# --------------------------------------------------------------------------
# Dialog


def make_game(root: Path, install_dir: Path | None = None) -> GameEntry:
    return GameEntry(
        GameSource.SHORTCUT,
        42,
        "Example",
        root / "Steam",
        root / "Lib",
        install_dir=install_dir,
    )


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.game_dir = self.tmp / "game"
        self.prefix = self.tmp / "prefix"
        (self.prefix / "pfx" / "drive_c" / "windows" / "system32").mkdir(parents=True)
        self.overrides: dict[str, dict[str, str]] = {"default": {"winmm": "n,b"}}
        self.verbs: list[list[str]] = []
        self.running = False
        self.opener = FakeOpener()
        self.opener.routes[gm.RESHADE_HOME] = RESHADE_PAGE.encode()
        self.opener.routes["https://reshade.me/downloads/ReShade_Setup_6.8.0.exe"] = (
            make_reshade_setup()
        )
        self.opener.routes[gm.SHADERS_URL] = make_zip(
            {"reshade-shaders-slim/Shaders/ReShade.fxh": b"//"}
        )
        self.store = gm.ManifestStore(self.tmp / "data")

    def tearDown(self):
        self.dialog.deleteLater()
        self.app.processEvents()
        self.directory.cleanup()

    def open(self, executable: Path):
        from proton_launcher.game_mods_dialog import GameModsDialog

        self.dialog = GameModsDialog(
            make_game(self.tmp, self.game_dir),
            "default",
            self.prefix,
            str(executable),
            game_running=lambda _path: self.running,
            update_overrides=self.update_overrides,
            install_components=self.verbs.append,
            client=ReleaseClient(self.opener, self.tmp / "api-cache", token=""),
            store=self.store,
            cache_dir=self.tmp / "cache",
            auto_detect=False,
        )
        self.dialog.detect()
        self.wait()

    def update_overrides(self, profile_id, transform) -> bool:
        if profile_id not in self.overrides:
            return False
        self.overrides[profile_id] = transform(dict(self.overrides[profile_id]))
        return True

    def wait(self):
        deadline = time.monotonic() + 10
        while self.dialog.is_busy() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertFalse(self.dialog.is_busy())

    def test_reshade_install_and_uninstall(self):
        self.game_dir.mkdir()
        executable = self.game_dir / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_AMD64, ("d3d9.dll",)))
        self.open(executable)
        dialog = self.dialog
        self.assertIn("64-bit, Direct3D 9", dialog.reshade_detected_label.text())
        self.assertEqual(dialog.api_combo.currentData(), "d3d9")
        self.assertTrue(dialog.d3dcompiler_checkbox.isChecked())
        self.assertIn("not a Unity game", dialog.bepinex_detected_label.text())
        self.assertFalse(dialog.bepinex_install_button.isEnabled())
        self.assertFalse(dialog.reshade_uninstall_button.isEnabled())

        dialog.install_reshade()
        self.wait()
        self.assertTrue((self.game_dir / "d3d9.dll").is_file())
        self.assertEqual(self.overrides["default"], {"winmm": "n,b", "d3d9": "n,b"})
        self.assertEqual(self.verbs, [["d3dcompiler_47"]])
        self.assertEqual(
            self.store.get(dialog.game.key, gm.RESHADE).overrides,
            {"d3d9": gm.OverrideChange("n,b", None)},
        )
        self.assertEqual(dialog.reshade_install_button.text(), "Reinstall")
        self.assertIn("Steam", dialog.status_label.text())

        # ReShade rewrites its ini; uninstall keeps it unless told otherwise.
        (self.game_dir / "ReShade.ini").write_text("[GENERAL]\nchanged\n")
        with patch.object(dialog, "confirm_remove_modified", return_value=True) as ask:
            dialog.uninstall(gm.RESHADE)
            self.wait()
            self.wait()
        ask.assert_called_once()
        self.assertEqual(ask.call_args.args[1], ["ReShade.ini"])
        self.assertFalse((self.game_dir / "d3d9.dll").exists())
        self.assertFalse((self.game_dir / "ReShade.ini").exists())
        self.assertEqual(self.overrides["default"], {"winmm": "n,b"})
        self.assertIsNone(self.store.get(dialog.game.key, gm.RESHADE))
        self.assertEqual(dialog.reshade_installed_label.text(), "Not installed")

    def test_running_game_blocks_install(self):
        self.game_dir.mkdir()
        executable = self.game_dir / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_AMD64, ("d3d11.dll",)))
        self.open(executable)
        self.running = True
        self.dialog.install_reshade()
        self.wait()
        self.assertIn("is running", self.dialog.status_label.text())
        self.assertFalse((self.game_dir / "dxgi.dll").exists())
        self.assertNotIn(gm.RESHADE_HOME, self.opener.calls)

    def test_vulkan_cannot_be_installed(self):
        self.game_dir.mkdir()
        executable = self.game_dir / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_AMD64, ("vulkan-1.dll",)))
        self.open(executable)
        self.assertEqual(self.dialog.api_combo.currentData(), "vulkan")
        self.assertFalse(self.dialog.reshade_install_button.isEnabled())
        self.assertIn("Vulkan layer", self.dialog.reshade_install_button.toolTip())

    def test_opengl_does_not_offer_d3dcompiler(self):
        self.game_dir.mkdir()
        executable = self.game_dir / "Game.exe"
        executable.write_bytes(make_pe(gm.MACHINE_I386, ("opengl32.dll",)))
        self.open(executable)
        self.assertFalse(self.dialog.d3dcompiler_checkbox.isEnabled())
        self.dialog.install_reshade()
        self.wait()
        self.assertTrue((self.game_dir / "opengl32.dll").is_file())
        self.assertEqual(self.verbs, [])

    def test_bepinex_install_for_unity(self):
        executable = unity_game(self.game_dir)
        data = make_zip(BEPINEX_ZIP_FILES)
        self.opener.routes[gm.bepinex_source().api_url()] = json.dumps(
            bepinex_releases("sha256:" + sha256(data), len(data))
        ).encode()
        self.opener.routes["https://example.invalid/BepInEx_win_x64_5.4.23.6.zip"] = (
            data
        )
        self.open(executable)
        self.assertIn("Unity (Mono), 64-bit", self.dialog.bepinex_detected_label.text())
        self.dialog.install_bepinex()
        self.wait()
        self.assertTrue((self.game_dir / "winhttp.dll").is_file())
        self.assertEqual(self.overrides["default"]["winhttp"], "n,b")
        self.dialog.uninstall(gm.BEPINEX)
        self.wait()
        self.assertFalse((self.game_dir / "winhttp.dll").exists())
        self.assertNotIn("winhttp", self.overrides["default"])

    def test_missing_executable(self):
        self.open(self.tmp / "missing.exe")
        self.assertIn("does not exist", self.dialog.reshade_detected_label.text())
        self.assertFalse(self.dialog.reshade_install_button.isEnabled())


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
                "XDG_DATA_HOME": str(self.tmp / "data"),
            },
        )
        self.environment.start()
        self.window = MainWindow(ConfigStore(self.tmp / "config.json"))
        self.game = make_game(self.tmp, self.tmp / "game")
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

    def test_tools_menu_opens_the_dialog_and_overrides_reach_the_profile(self):
        window = self.window
        window.exe_edit.setText("Game.exe")
        self.assertEqual(window.game_mods_action.text(), "Install ReShade / BepInEx…")
        seen = {}

        class FakeDialog:
            def __init__(self, game, profile_id, prefix, executable, parent, **kwargs):
                seen.update(
                    game=game,
                    profile_id=profile_id,
                    prefix=prefix,
                    executable=executable,
                    **kwargs,
                )

            def exec(self):
                return 0

        with patch("proton_launcher.ui.GameModsDialog", FakeDialog):
            window.game_mods_action.trigger()
        self.assertIs(seen["game"], self.game)
        self.assertEqual(seen["profile_id"], window.current_profile.id)
        self.assertEqual(seen["executable"], str(self.tmp / "game" / "Game.exe"))
        self.assertFalse(seen["game_running"](self.tmp / "game" / "Game.exe"))

        found = seen["update_overrides"](
            window.current_profile.id, lambda current: {**current, "dxgi": "n,b"}
        )
        self.assertTrue(found)
        self.assertEqual(window.runtime_option_values["dll_overrides"], {"dxgi": "n,b"})
        stored = window.store.game_data(self.game.key)["profiles"][
            window.current_profile.id
        ]
        self.assertEqual(stored["dll_overrides"], {"dxgi": "n,b"})
        self.assertEqual(window._profile_from_ui().dll_overrides, {"dxgi": "n,b"})
        self.assertFalse(seen["update_overrides"]("no-such-profile", dict))

        started = []
        with (
            patch(
                "proton_launcher.ui.build_winetricks_spec",
                lambda proton, prefix, verbs: ("spec", proton, prefix, verbs),
            ),
            patch.object(
                window,
                "_start_tool_session",
                lambda game, spec, label: started.append((spec, label)),
            ),
        ):
            seen["install_components"](["d3dcompiler_47"])
        self.assertEqual(
            started,
            [
                (
                    (
                        "spec",
                        str(self.tmp / "Proton" / "proton"),
                        seen["prefix"],
                        ["d3dcompiler_47"],
                    ),
                    "Winetricks d3dcompiler_47",
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
