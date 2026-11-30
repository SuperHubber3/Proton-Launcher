# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import tarfile
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import vdf

from proton_launcher import proton_builds as pb

GE = pb.SOURCES_BY_ID["ge-proton"]
CACHYOS = pb.SOURCES_BY_ID["proton-cachyos"]
DW = pb.SOURCES_BY_ID["dw-proton"]
EM = pb.SOURCES_BY_ID["proton-em"]

V3_CPUINFO = """processor\t: 0
vendor_id\t: AuthenticAMD
flags\t\t: fpu vme sse sse2 ssse3 fma cx16 sse4_1 sse4_2 movbe popcnt xsave avx \
f16c abm bmi1 avx2 bmi2
processor\t: 1
flags\t\t: fpu
"""


def asset(name: str, size: int = 100, digest: str = "") -> dict:
    return {
        "name": name,
        "browser_download_url": f"https://example.invalid/{name}",
        "size": size,
        "digest": digest,
    }


def release(tag: str, names: list[str], name: str = "", **extra) -> dict:
    return {
        "tag_name": tag,
        "name": name or tag,
        "published_at": "2026-11-03T07:19:38Z",
        "prerelease": False,
        "draft": False,
        "html_url": f"https://example.invalid/{tag}",
        "assets": [asset(item) for item in names],
        **extra,
    }


# Asset names mirror the real releases as of November 2026.
GE_RELEASES = [
    release(
        "GE-Proton11-12",
        [
            "GE-Proton11-12-aarch64.sha512sum",
            "GE-Proton11-12-aarch64.tar.gz",
            "GE-Proton11-12-x86_64.sha512sum",
            "GE-Proton11-12-x86_64.tar.gz",
        ],
        "GE-Proton11-12 Released",
    ),
    release("GE-Proton10-1", ["GE-Proton10-1.sha512sum", "GE-Proton10-1.tar.gz"]),
]
CACHYOS_RELEASES = [
    release(
        "cachyos-11.0-20261015-slr",
        [
            "proton-cachyos-11.0-20261015-slr-arm64.sha512sum",
            "proton-cachyos-11.0-20261015-slr-arm64.tar.xz",
            "proton-cachyos-11.0-20261015-slr-x86_64.sha512sum",
            "proton-cachyos-11.0-20261015-slr-x86_64.tar.xz",
            "proton-cachyos-11.0-20261015-slr-x86_64_v3.sha512sum",
            "proton-cachyos-11.0-20261015-slr-x86_64_v3.tar.xz",
        ],
        "Version 11.0-20261015",
    ),
    release(
        "cachyos-10.0-20250101-slr",
        [
            "proton-cachyos-10.0-20250101-slr-x86_64.tar.zst",
            "proton-cachyos-10.0-20250101-slr-x86_64_v3.tar.zst",
            "proton-cachyos-10.0-20250101-slr-x86_64-debug.tar.zst",
        ],
    ),
]
DW_RELEASES = [
    release(
        "dwproton-11.0-17",
        [
            "dwproton-11.0-17-x86_64.sha512sum",
            "dwproton-11.0-17-x86_64.tar.xz",
            "dwproton-11.0-17-x86_64.tar.xz.torrent",
        ],
    )
]
EM_RELEASES = [
    release(
        "EM-10.0-37-HDR",
        ["proton-EM-10.0-37-HDR.sha256sum", "proton-EM-10.0-37-HDR.tar.xz"],
        "Proton-EM 10.0-37 HDR",
    ),
    release(
        "EM-10.0-35-HDRTEST",
        ["proton-EM-10.0-35-HDRTEST.tar.xz"],
        prerelease=True,
    ),
]
FIXTURES = {
    GE.id: GE_RELEASES,
    CACHYOS.id: CACHYOS_RELEASES,
    DW.id: DW_RELEASES,
    EM.id: EM_RELEASES,
}


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, headers=None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}


class FakeOpener:
    """Serve canned responses keyed by URL and record each request."""

    def __init__(self, routes: dict | None = None):
        self.routes = dict(routes or {})
        self.calls: list[tuple[str, dict]] = []

    def add_feeds(self, feeds: dict | None = None) -> FakeOpener:
        for source_id, payload in (feeds or FIXTURES).items():
            url = pb.SOURCES_BY_ID[source_id].api_url()
            self.routes[url] = json.dumps(payload).encode()
        return self

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers)))
        value = self.routes.get(url)
        if value is None:
            raise OSError("offline")
        if isinstance(value, Exception):
            raise value
        if isinstance(value, FakeResponse):
            value.seek(0)
            return value
        return FakeResponse(value, headers={"content-length": str(len(value))})


def tar_bytes(entries, mode: str = "w:gz") -> bytes:
    """Build a tar archive from (kind, name, payload) tuples."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as tar:
        for kind, name, payload in entries:
            info = tarfile.TarInfo(name)
            info.mtime = 1_700_000_000
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif kind == "file":
                data = payload or b""
                info.size = len(data)
                info.mode = 0o755
                tar.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = payload
                tar.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = payload
                tar.addfile(info)
            elif kind == "device":
                info.type = tarfile.CHRTYPE
                tar.addfile(info)
    return buffer.getvalue()


def tool_manifest(name: str) -> str:
    tool = {"install_path": ".", "display_name": name}
    return vdf.dumps(
        {"compatibilitytools": {"compat_tools": {name: tool}}}, pretty=True
    )


def build_entries(top: str = "GE-Proton11-12") -> list[tuple[str, str, object]]:
    manifest = tool_manifest(top)
    return [
        ("dir", f"{top}/", None),
        ("file", f"{top}/proton", b"#!/usr/bin/env python3\n"),
        ("file", f"{top}/compatibilitytool.vdf", manifest.encode()),
        ("file", f"{top}/version", f"1793687165 {top}\n".encode()),
        ("dir", f"{top}/files", None),
        ("file", f"{top}/files/lib.so", b"lib"),
        ("symlink", f"{top}/files/lib64", "lib.so"),
        ("hardlink", f"{top}/files/lib-copy.so", f"{top}/files/lib.so"),
    ]


def make_build(tools_dir: Path, name: str, internal: str = "", version: str = ""):
    path = tools_dir / name
    path.mkdir(parents=True)
    (path / "proton").write_text("#!/bin/sh\n")
    (path / "compatibilitytool.vdf").write_text(tool_manifest(internal or name))
    if version:
        (path / "version").write_text(f"1793687165 {version}\n")
    return path


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self._directory.name).resolve()
        self.addCleanup(self._directory.cleanup)


class AssetSelectionTests(unittest.TestCase):
    def releases(self, source):
        return pb.parse_releases(FIXTURES[source.id])

    def test_ge_proton_prefers_x86_64_and_accepts_legacy_name(self):
        current, legacy = self.releases(GE)
        chosen = pb.select_asset(GE, current)
        self.assertEqual(chosen.name, "GE-Proton11-12-x86_64.tar.gz")
        self.assertEqual(
            [item.name for item in pb.checksum_assets(current, chosen)],
            ["GE-Proton11-12-x86_64.sha512sum"],
        )
        old = pb.select_asset(GE, legacy)
        self.assertEqual(old.name, "GE-Proton10-1.tar.gz")
        self.assertEqual(
            [item.name for item in pb.checksum_assets(legacy, old)],
            ["GE-Proton10-1.sha512sum"],
        )

    def test_ge_proton_never_picks_aarch64(self):
        only_arm = pb.parse_releases(
            [release("GE-Proton11-13", ["GE-Proton11-13-aarch64.tar.gz"])]
        )[0]
        self.assertIsNone(pb.select_asset(GE, only_arm))

    def test_cachyos_variants(self):
        current, older = self.releases(CACHYOS)
        self.assertEqual(
            pb.select_asset(CACHYOS, current, "x86_64_v3").name,
            "proton-cachyos-11.0-20261015-slr-x86_64_v3.tar.xz",
        )
        self.assertEqual(
            pb.select_asset(CACHYOS, current, "x86_64").name,
            "proton-cachyos-11.0-20261015-slr-x86_64.tar.xz",
        )
        self.assertEqual(
            pb.select_asset(CACHYOS, older, "x86_64").name,
            "proton-cachyos-10.0-20250101-slr-x86_64.tar.zst",
        )
        self.assertEqual(
            pb.select_asset(CACHYOS, older, "x86_64_v3").name,
            "proton-cachyos-10.0-20250101-slr-x86_64_v3.tar.zst",
        )

    def test_dw_proton_ignores_torrent(self):
        (current,) = self.releases(DW)
        chosen = pb.select_asset(DW, current)
        self.assertEqual(chosen.name, "dwproton-11.0-17-x86_64.tar.xz")
        self.assertEqual(
            [item.name for item in pb.checksum_assets(current, chosen)],
            ["dwproton-11.0-17-x86_64.sha512sum"],
        )

    def test_proton_em_uses_tag_and_sha256sum(self):
        current, _pre = self.releases(EM)
        chosen = pb.select_asset(EM, current)
        self.assertEqual(chosen.name, "proton-EM-10.0-37-HDR.tar.xz")
        self.assertEqual(
            [item.name for item in pb.checksum_assets(current, chosen)],
            ["proton-EM-10.0-37-HDR.sha256sum"],
        )

    def test_debug_and_beta_assets_are_skipped(self):
        entry = pb.parse_releases(
            [
                release(
                    "dwproton-12.0-1",
                    ["dwproton-12.0-1-x86_64-debug.tar.xz", "dwproton-12.0-1-beta.tgz"],
                )
            ]
        )[0]
        self.assertIsNone(pb.select_asset(DW, entry))

    def test_newest_release_skips_prereleases(self):
        releases = pb.parse_releases(list(reversed(EM_RELEASES)))
        self.assertEqual(pb.newest_release(EM, releases).tag, "EM-10.0-37-HDR")

    def test_parse_releases_drops_malformed_entries(self):
        parsed = pb.parse_releases(
            [
                None,
                {"name": "no tag"},
                {
                    "tag_name": "x",
                    "assets": [
                        {"name": "a.tar.gz", "browser_download_url": "http://x"},
                        "junk",
                    ],
                },
            ]
        )
        self.assertEqual([item.tag for item in parsed], ["x"])
        self.assertEqual(parsed[0].assets, ())
        with self.assertRaises(pb.ProtonBuildError):
            pb.parse_releases({"message": "Not Found"})

    def test_installed_names_map_to_sources(self):
        for name, expected in (
            ("GE-Proton11-12", GE),
            ("Proton-GE Latest", GE),
            ("proton-cachyos-11.0-20261015-slr-x86_64_v3", CACHYOS),
            ("dwproton-11.0-17-x86_64", DW),
            ("DW-Proton Latest", DW),
            ("proton-EM-10.0-37-HDR", EM),
            ("Proton-EM Latest", EM),
        ):
            self.assertIs(pb.source_for_name(name), expected, name)
        self.assertIsNone(pb.source_for_name("SteamTinkerLaunch"))


class CpuTests(unittest.TestCase):
    def test_reads_first_cpu_flags(self):
        flags = pb.read_cpu_flags(V3_CPUINFO)
        self.assertIn("avx2", flags)
        self.assertNotIn("lzcnt", flags)

    def test_x86_64_v3_detection_accepts_abm_for_lzcnt(self):
        flags = pb.read_cpu_flags(V3_CPUINFO)
        self.assertTrue(pb.supports_x86_64_v3(flags))
        self.assertEqual(pb.default_variant(CACHYOS, flags).id, "x86_64_v3")

    def test_missing_flag_falls_back_to_baseline(self):
        flags = pb.read_cpu_flags(V3_CPUINFO.replace(" avx2", ""))
        self.assertFalse(pb.supports_x86_64_v3(flags))
        self.assertEqual(pb.default_variant(CACHYOS, flags).id, "x86_64")
        self.assertEqual(pb.read_cpu_flags(""), frozenset())
        self.assertEqual(pb.default_variant(GE, frozenset()).id, "x86_64")


class ChecksumTests(unittest.TestCase):
    def test_parse_digest(self):
        self.assertEqual(pb.parse_digest("sha256:ABCD"), ("sha256", "abcd"))
        self.assertIsNone(pb.parse_digest("md6:abcd"))
        self.assertIsNone(pb.parse_digest("abcd"))

    def test_parse_checksum_file(self):
        digest = "a" * 128
        text = f"{'b' * 128}  other.tar.gz\n{digest}  ./GE.tar.gz\n"
        self.assertEqual(
            pb.parse_checksum_file(text, "GE.tar.gz", "GE.sha512sum"),
            ("sha512", digest),
        )
        self.assertEqual(
            pb.parse_checksum_file(
                f"{'c' * 64} *x.tar.xz\n", "x.tar.xz", "x.sha256sum"
            ),
            ("sha256", "c" * 64),
        )
        with self.assertRaises(pb.ChecksumError):
            pb.parse_checksum_file(f"{'c' * 64}  x\n", "x", "x.sha512sum")
        with self.assertRaises(pb.ChecksumError):
            pb.parse_checksum_file("garbage", "x", "x.sha512sum")


class InstallTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.target = pb.InstallTarget("Native", self.tmp / "Steam")
        self.target.steam_root.mkdir()
        self.archive = tar_bytes(build_entries())
        self.sha256 = hashlib.sha256(self.archive).hexdigest()
        self.sha512 = hashlib.sha512(self.archive).hexdigest()

    def release_with(self, digest: str, checksum: str | None) -> pb.Release:
        names = ["GE-Proton11-12-x86_64.tar.gz"]
        if checksum is not None:
            names.append("GE-Proton11-12-x86_64.sha512sum")
        raw = release("GE-Proton11-12", names)
        raw["assets"][0]["digest"] = digest
        raw["assets"][0]["size"] = len(self.archive)
        return pb.parse_releases([raw])[0]

    def client(
        self, checksum: str | None = None
    ) -> tuple[pb.ReleaseClient, FakeOpener]:
        opener = FakeOpener(
            {"https://example.invalid/GE-Proton11-12-x86_64.tar.gz": self.archive}
        )
        if checksum is not None:
            opener.routes["https://example.invalid/GE-Proton11-12-x86_64.sha512sum"] = (
                f"{checksum}  GE-Proton11-12-x86_64.tar.gz\n".encode()
            )
        return pb.ReleaseClient(opener, self.tmp / "cache", token=""), opener

    def install(self, entry: pb.Release, client: pb.ReleaseClient, **kwargs):
        return pb.install_release(
            self.target, GE, entry, pb.select_asset(GE, entry), client, **kwargs
        )

    def assert_no_leftovers(self):
        leftovers = [
            item.name
            for item in self.target.tools_dir.iterdir()
            if item.name.startswith(".")
        ]
        self.assertEqual(leftovers, [])

    def test_install_verifies_digest_and_sha512sum(self):
        entry = self.release_with(f"sha256:{self.sha256}", self.sha512)
        client, _opener = self.client(self.sha512)
        stages = []
        result = self.install(
            entry, client, progress=lambda stage, done, total: stages.append(stage)
        )
        self.assertEqual(result.path, self.target.tools_dir / "GE-Proton11-12")
        self.assertEqual(
            result.verified_by,
            ("GitHub sha256 digest", "GE-Proton11-12-x86_64.sha512sum"),
        )
        self.assertTrue((result.path / "proton").is_file())
        self.assertTrue((result.path / "files" / "lib64").is_symlink())
        self.assertEqual((result.path / "files" / "lib-copy.so").read_bytes(), b"lib")
        self.assertIn("download", stages)
        self.assertIn("extract", stages)
        self.assert_no_leftovers()

    def test_bad_digest_fails_closed(self):
        entry = self.release_with("sha256:" + "0" * 64, None)
        client, _opener = self.client()
        with self.assertRaises(pb.ChecksumError):
            self.install(entry, client)
        self.assertEqual(list(self.target.tools_dir.iterdir()), [])

    def test_bad_sha512sum_fails_closed(self):
        entry = self.release_with(f"sha256:{self.sha256}", "0" * 128)
        client, _opener = self.client("0" * 128)
        with self.assertRaises(pb.ChecksumError):
            self.install(entry, client)
        self.assertEqual(list(self.target.tools_dir.iterdir()), [])

    def test_missing_checksum_file_fails_closed(self):
        entry = self.release_with("", "0" * 128)
        client, _opener = self.client()
        with self.assertRaises(pb.ProtonBuildError):
            self.install(entry, client)
        self.assertFalse((self.target.tools_dir / "GE-Proton11-12").exists())

    def test_refuses_to_overwrite_existing_build(self):
        make_build(self.target.tools_dir, "GE-Proton11-12")
        entry = self.release_with(f"sha256:{self.sha256}", None)
        client, opener = self.client()
        with self.assertRaises(pb.AlreadyInstalledError):
            self.install(entry, client)
        self.assertEqual(opener.calls, [])

    def test_existing_directory_detected_after_extraction(self):
        self.archive = tar_bytes(build_entries("GE-Proton-custom-name"))
        self.sha256 = hashlib.sha256(self.archive).hexdigest()
        make_build(self.target.tools_dir, "GE-Proton-custom-name")
        entry = self.release_with(f"sha256:{self.sha256}", None)
        client, _opener = self.client()
        with self.assertRaises(pb.AlreadyInstalledError):
            self.install(entry, client)
        self.assert_no_leftovers()

    def test_cancel_removes_partial_download(self):
        entry = self.release_with(f"sha256:{self.sha256}", None)
        client, _opener = self.client()
        with self.assertRaises(pb.InstallCancelled):
            self.install(entry, client, cancel=lambda: True)
        self.assertEqual(list(self.target.tools_dir.iterdir()), [])

    def test_truncated_download_is_rejected(self):
        entry = self.release_with("", None)
        client, opener = self.client()
        url = "https://example.invalid/GE-Proton11-12-x86_64.tar.gz"
        opener.routes[url] = FakeResponse(
            self.archive[:100], headers={"content-length": str(len(self.archive))}
        )
        with self.assertRaises(pb.ProtonBuildError):
            self.install(entry, client)
        self.assertEqual(list(self.target.tools_dir.iterdir()), [])

    def test_decompression_and_http_errors_become_build_errors(self):
        entry = self.release_with(f"sha256:{self.sha256}", None)
        client, opener = self.client()
        with patch.object(pb, "safe_extract", side_effect=zlib.error("bad data")):
            with self.assertRaisesRegex(pb.ProtonBuildError, "bad data"):
                self.install(entry, client)
        self.assert_no_leftovers()

        class BrokenResponse(FakeResponse):
            def read(self, *_args):
                raise http.client.IncompleteRead(b"partial", 10)

        url = "https://example.invalid/GE-Proton11-12-x86_64.tar.gz"
        opener.routes[url] = BrokenResponse(b"")
        with self.assertRaises(pb.ProtonBuildError):
            self.install(entry, client)
        self.assert_no_leftovers()

    def test_stale_temp_entries_are_swept_before_install(self):
        tools = self.target.tools_dir
        tools.mkdir()
        old = time.time() - 2 * pb.STALE_TEMP_SECONDS
        part = tools / ".proton-launcher-ab12_cd3.part"
        part.write_bytes(b"x")
        extract = tools / ".proton-launcher-extract-k2j4h5g6"
        make_build(extract, "GE-Proton9-1")
        removing = tools / ".proton-launcher-remove-zz9yy8xx"
        make_build(removing, "GE-Proton8-1")
        fresh = tools / ".proton-launcher-extract-fresh123"
        fresh.mkdir()
        outside = make_build(self.tmp / "elsewhere", "GE-Proton7-1")
        link = tools / ".proton-launcher-remove-link0000"
        link.symlink_to(outside)
        lookalike = make_build(tools, ".proton-launcher-notes")
        build = make_build(tools, "GE-Proton10-1")
        for path in (part, extract, removing, lookalike, build, outside):
            os.utime(path, (old, old))
        os.utime(link, (old, old), follow_symlinks=False)

        entry = self.release_with(f"sha256:{self.sha256}", None)
        client, _opener = self.client()
        self.install(entry, client)

        for path in (part, extract, removing):
            self.assertFalse(path.exists(), path)
        for path in (fresh, lookalike, build, outside / "proton"):
            self.assertTrue(path.exists(), path)
        self.assertTrue(link.is_symlink())
        self.assertEqual(pb.sweep_stale_temp_files(tools), [])
        self.assertEqual(
            pb.sweep_stale_temp_files(tools, now=time.time() + 7200), [fresh]
        )


class ExtractionTests(TempDirTest):
    def extract(self, entries, mode: str = "w:gz") -> Path:
        archive = self.tmp / "archive.tar"
        archive.write_bytes(tar_bytes(entries, mode))
        destination = self.tmp / "out"
        destination.mkdir()
        return pb.safe_extract(archive, destination)

    def assert_rejected(self, extra):
        with self.assertRaises(pb.UnsafeArchiveError):
            self.extract([*build_entries(), *extra])
        self.assertFalse((self.tmp / "evil").exists())

    def test_good_archive_gz_and_xz(self):
        for mode in ("w:gz", "w:xz"):
            with self.subTest(mode=mode):
                root = self.extract(build_entries(), mode)
                self.assertEqual(root.name, "GE-Proton11-12")
                self.assertTrue((root / "compatibilitytool.vdf").is_file())
                shutil.rmtree(self.tmp / "out")

    def test_zstd_archive(self):
        plain = tar_bytes(build_entries(), "w")
        zstd = pb._zstd_module()
        if zstd is not None:
            compressed = zstd.compress(plain)
        elif shutil.which("zstd"):
            compressed = (
                __import__("subprocess")
                .run(["zstd", "-c"], input=plain, capture_output=True, check=True)
                .stdout
            )
        else:
            self.skipTest("No Zstandard support")
        archive = self.tmp / "archive.tar.zst"
        archive.write_bytes(compressed)
        variants = [None]
        if zstd is not None and shutil.which("zstd"):
            variants.append("binary")
        for variant in variants:
            with self.subTest(variant=variant):
                destination = self.tmp / f"out-{variant}"
                destination.mkdir()
                if variant == "binary":
                    with patch.object(pb, "_zstd_module", return_value=None):
                        root = pb.safe_extract(archive, destination)
                else:
                    root = pb.safe_extract(archive, destination)
                self.assertTrue((root / "proton").is_file())

    def test_zstd_without_support_is_a_clear_error(self):
        archive = self.tmp / "archive.tar.zst"
        archive.write_bytes(b"\x28\xb5\x2f\xfd" + b"\0" * 32)
        with (
            patch.object(pb, "_zstd_module", return_value=None),
            patch.object(pb.shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(pb.ProtonBuildError, "zstd"):
                pb.safe_extract(archive, self.tmp)

    def test_rejects_parent_traversal(self):
        self.assert_rejected([("file", "GE-Proton11-12/../../evil", b"x")])

    def test_rejects_absolute_path(self):
        self.assert_rejected([("file", "/tmp/evil", b"x")])

    def test_rejects_symlink_escaping(self):
        self.assert_rejected([("symlink", "GE-Proton11-12/link", "../../evil")])

    def test_rejects_absolute_symlink(self):
        self.assert_rejected([("symlink", "GE-Proton11-12/link", "/etc/passwd")])

    def test_rejects_chained_symlink_escape(self):
        self.assert_rejected(
            [
                ("symlink", "GE-Proton11-12/self", "."),
                ("symlink", "GE-Proton11-12/self/up", ".."),
                ("file", "GE-Proton11-12/self/up/evil", b"x"),
            ]
        )

    def test_rejects_hardlink_escaping(self):
        self.assert_rejected([("hardlink", "GE-Proton11-12/hard", "../evil")])

    def test_rejects_writing_through_a_symlinked_directory(self):
        top = "GE-Proton11-12"
        outside = self.tmp / "evil"
        outside.mkdir()
        for target in ("files", "../../evil"):
            with self.subTest(target=target):
                with self.assertRaisesRegex(pb.UnsafeArchiveError, "through"):
                    self.extract(
                        [
                            *build_entries(),
                            ("symlink", f"{top}/sneaky", "files"),
                            ("file", f"{top}/sneaky/payload", b"x"),
                        ]
                        if target == "files"
                        else [
                            ("dir", f"{top}/", None),
                            ("symlink", f"{top}/a", "."),
                            ("symlink", f"{top}/a/b", target),
                            ("file", f"{top}/a/b/payload", b"x"),
                        ]
                    )
                shutil.rmtree(self.tmp / "out")
        self.assertEqual(list(outside.iterdir()), [])

    def test_rejects_links_that_escape_through_later_links(self):
        top = "GE-Proton11-12"
        # Each link looks fine on its own; together "y" points two levels
        # above the build. The order must not matter.
        links = [
            ("symlink", f"{top}/a/b/c/d", "../../.."),
            ("symlink", f"{top}/a/b/c/y", "d/../../.."),
        ]
        for ordered in (links, links[::-1]):
            with self.subTest(first=ordered[0][1]):
                with self.assertRaisesRegex(pb.UnsafeArchiveError, "outside"):
                    self.extract(
                        [
                            *build_entries(),
                            ("dir", f"{top}/a/b/c/", None),
                            *ordered,
                        ]
                    )
                shutil.rmtree(self.tmp / "out")

    def test_rejects_link_loops_and_replacing_links(self):
        top = "GE-Proton11-12"
        cases = {
            "loop": [
                ("symlink", f"{top}/l1", "l2"),
                ("symlink", f"{top}/l2", "l1"),
            ],
            "file over link": [
                ("symlink", f"{top}/x", "proton"),
                ("file", f"{top}/x", b"x"),
            ],
            "hardlink to link": [
                ("symlink", f"{top}/x", "proton"),
                ("hardlink", f"{top}/h", f"{top}/x"),
            ],
        }
        for name, extra in cases.items():
            with self.subTest(name):
                with self.assertRaises(pb.UnsafeArchiveError):
                    self.extract([*build_entries(), *extra])
                shutil.rmtree(self.tmp / "out")

    def test_checks_do_not_depend_on_realpath(self):
        # CVE-2025-4517 made realpath() stop resolving long link chains.
        top = "GE-Proton11-12"
        real = os.path.realpath
        with patch("os.path.realpath", side_effect=lambda p, **_: os.path.abspath(p)):
            with self.assertRaises(pb.UnsafeArchiveError):
                self.extract(
                    [
                        *build_entries(),
                        ("symlink", f"{top}/a", "."),
                        ("symlink", f"{top}/a/up", ".."),
                        ("file", f"{top}/a/up/evil", b"x"),
                    ]
                )
        self.assertIs(os.path.realpath, real)
        self.assertFalse((self.tmp / "evil").exists())

    def test_allows_internal_links_and_symlinked_directories(self):
        top = "GE-Proton11-12"
        root = self.extract(
            [
                *build_entries(),
                ("dir", f"{top}/files/lib/wine/", None),
                ("file", f"{top}/files/lib/wine/ntdll.so", b"so"),
                ("symlink", f"{top}/files/libdir", "lib"),
                ("symlink", f"{top}/files/share/fonts", "../lib/wine"),
                ("symlink", f"{top}/files/dangling", "missing/file"),
                ("symlink", f"{top}/files/chain", "share/fonts/ntdll.so"),
                ("hardlink", f"{top}/files/lib/copy.so", f"{top}/files/lib.so"),
            ]
        )
        self.assertEqual((root / "files/libdir/wine/ntdll.so").read_bytes(), b"so")
        self.assertEqual((root / "files/chain").read_bytes(), b"so")
        self.assertTrue((root / "files/dangling").is_symlink())

    def test_rejects_device_files(self):
        self.assert_rejected([("device", "GE-Proton11-12/dev", None)])

    def test_requires_single_top_level_directory(self):
        with self.assertRaisesRegex(pb.UnsafeArchiveError, "more than one"):
            self.extract([*build_entries(), ("file", "README", b"x")])
        shutil.rmtree(self.tmp / "out")
        with self.assertRaisesRegex(pb.UnsafeArchiveError, "not a directory"):
            self.extract([("file", "proton", b"x")])

    def test_requires_proton_or_manifest(self):
        with self.assertRaisesRegex(pb.UnsafeArchiveError, "neither"):
            self.extract([("dir", "top/", None), ("file", "top/readme", b"x")])

    def test_rejects_archives_over_the_member_budget(self):
        with patch.object(pb, "MAX_ARCHIVE_MEMBERS", 3):
            with self.assertRaisesRegex(pb.UnsafeArchiveError, "more than 3"):
                self.extract(build_entries())
        self.assertLessEqual(
            sum(1 for _ in (self.tmp / "out").rglob("*")), 3, "extracted past limit"
        )

    def test_rejects_archives_over_the_expanded_size_budget(self):
        top = "GE-Proton11-12"
        entries = [*build_entries(), ("file", f"{top}/big", b"x" * 4096)]
        with patch.object(pb, "MAX_EXTRACTED_BYTES", 4096):
            with self.assertRaisesRegex(pb.UnsafeArchiveError, "larger than"):
                self.extract(entries)
        self.assertFalse((self.tmp / "out" / top / "big").exists())
        shutil.rmtree(self.tmp / "out")
        with patch.object(pb, "MAX_EXTRACTED_BYTES", 8192):
            self.assertTrue((self.extract(entries) / "big").is_file())

    def test_rejects_truncated_or_corrupt_compression(self):
        gz = tar_bytes(build_entries(), "w:gz")
        bad_crc = bytearray(gz)
        bad_crc[-8] ^= 0xFF
        xz = tar_bytes(build_entries(), "w:xz")
        cases = {
            "gzip without trailer": gz[:-8],
            "gzip with bad crc": bytes(bad_crc),
            "xz without footer": xz[:-12],
        }
        zstd = pb._zstd_module()
        if zstd is not None:
            plain = tar_bytes(build_entries(), "w")
            # A zstd frame with a content checksum, minus that checksum.
            frame = zstd.compress(
                plain, options={zstd.CompressionParameter.checksum_flag: 1}
            )
            cases["zstd without checksum"] = frame[:-4]
        for index, (name, data) in enumerate(cases.items()):
            with self.subTest(name):
                archive = self.tmp / f"archive-{index}.bin"
                archive.write_bytes(data)
                destination = self.tmp / f"out-{index}"
                destination.mkdir()
                with self.assertRaises(pb.UnsafeArchiveError):
                    pb.safe_extract(archive, destination)
                if name.startswith("zstd") and shutil.which("zstd"):
                    shutil.rmtree(destination)
                    destination.mkdir()
                    with patch.object(pb, "_zstd_module", return_value=None):
                        with self.assertRaises(pb.UnsafeArchiveError):
                            pb.safe_extract(archive, destination)

    def test_rejects_endless_data_after_the_tar_end(self):
        plain = tar_bytes(build_entries(), "w") + b"\0" * (64 * 1024)
        archive = self.tmp / "archive.tar.gz"
        archive.write_bytes(__import__("gzip").compress(plain))
        destination = self.tmp / "out"
        destination.mkdir()
        with patch.object(pb, "MAX_TRAILING_BYTES", 16 * 1024):
            with self.assertRaisesRegex(pb.UnsafeArchiveError, "after the end"):
                pb.safe_extract(archive, destination)

    def test_rejects_non_tar_download(self):
        archive = self.tmp / "archive"
        archive.write_bytes(b"<html>not a tarball</html>")
        with self.assertRaises(pb.ProtonBuildError):
            pb.safe_extract(archive, self.tmp)


class ExtractionWithoutTarFilterTests(ExtractionTests):
    """The launcher's own checks must hold even without tarfile's filter."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(pb, "_TAR_FILTER", "fully_trusted")
        patcher.start()
        self.addCleanup(patcher.stop)


class InstalledBuildTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.target = pb.InstallTarget("Native", self.tmp / "Steam")
        tools = self.target.tools_dir
        make_build(tools, "GE-Proton11-11")
        make_build(tools, "GE-Proton11-9")
        make_build(tools, "Proton-GE Latest", version="GE-Proton11-12")
        make_build(tools, "proton-cachyos-11.0-20261015-slr-x86_64_v3")
        make_build(tools, "SteamTinkerLaunch", internal="Proton-stl")
        (tools / "no-manifest").mkdir()
        (tools / "no-manifest" / "proton").touch()
        make_build(tools, ".proton-launcher-extract-x")
        (tools / "loose.tar.gz").touch()

    def test_lists_builds_with_sources(self):
        builds = pb.list_installed(self.target)
        self.assertEqual(
            [(item.directory_name, item.source_name) for item in builds],
            [
                ("SteamTinkerLaunch", "Other"),
                ("Proton-GE Latest", "GE-Proton"),
                ("proton-cachyos-11.0-20261015-slr-x86_64_v3", "Proton-CachyOS"),
                ("GE-Proton11-11", "GE-Proton"),
                ("GE-Proton11-9", "GE-Proton"),
            ],
        )
        stl = builds[0]
        self.assertEqual(stl.internal_names, ("Proton-stl",))
        self.assertEqual(builds[1].version, "GE-Proton11-12")

    def test_release_matching_and_updates(self):
        builds = pb.list_installed(self.target)
        ge_new, ge_old = pb.parse_releases(GE_RELEASES)
        # "Proton-GE Latest" records GE-Proton11-12 in its version file.
        self.assertEqual(
            pb.installed_build_for(GE, ge_new, builds).directory_name,
            "Proton-GE Latest",
        )
        self.assertIsNone(pb.installed_build_for(GE, ge_old, builds))
        cachy = pb.parse_releases(CACHYOS_RELEASES)
        self.assertIsNotNone(pb.installed_build_for(CACHYOS, cachy[0], builds))
        self.assertIsNone(pb.installed_build_for(CACHYOS, cachy[1], builds))
        self.assertEqual(pb.infer_variant(CACHYOS, builds), "x86_64_v3")

        feeds = {
            source_id: pb.ReleaseFeed(source_id, tuple(pb.parse_releases(raw)), 0)
            for source_id, raw in FIXTURES.items()
        }
        self.assertEqual(pb.plan_updates(builds, feeds), [])
        without_latest = [
            item for item in builds if item.directory_name != "Proton-GE Latest"
        ]
        plans = pb.plan_updates(without_latest, feeds)
        self.assertEqual(
            [(plan.source.id, plan.asset.name) for plan in plans],
            [("ge-proton", "GE-Proton11-12-x86_64.tar.gz")],
        )

    def test_cachyos_variants_are_separate_installs(self):
        tools = self.target.tools_dir
        shutil.rmtree(tools / "proton-cachyos-11.0-20261015-slr-x86_64_v3")
        make_build(
            tools,
            "proton-cachyos-11.0-20261015-slr-x86_64",
            version="cachyos-11.0-20261015-slr",
        )
        builds = pb.list_installed(self.target)
        newest = pb.parse_releases(CACHYOS_RELEASES)[0]
        v3 = pb.select_asset(CACHYOS, newest, "x86_64_v3")
        baseline = pb.select_asset(CACHYOS, newest, "x86_64")
        self.assertIsNone(pb.installed_build_for(CACHYOS, newest, builds, v3))
        self.assertEqual(
            pb.installed_build_for(CACHYOS, newest, builds, baseline).directory_name,
            "proton-cachyos-11.0-20261015-slr-x86_64",
        )
        feeds = {
            CACHYOS.id: pb.ReleaseFeed(CACHYOS.id, (newest,), 0),
        }
        self.assertEqual(pb.plan_updates(builds, feeds), [])

        v3_build = make_build(tools, "proton-cachyos-11.0-20261015-slr-x86_64_v3")
        builds = pb.list_installed(self.target)
        self.assertEqual(
            pb.installed_build_for(CACHYOS, newest, builds, v3).path, v3_build
        )
        self.assertEqual(
            pb.installed_build_for(CACHYOS, newest, builds, baseline).directory_name,
            "proton-cachyos-11.0-20261015-slr-x86_64",
        )

    def test_usage_from_config_vdf(self):
        config = self.target.steam_root / "config" / "config.vdf"
        config.parent.mkdir(parents=True)
        mapping = {
            "0": "Proton-GE Latest",
            "10": "GE-Proton11-11",
            "20": "ge-proton11-11",
            "30": "Proton-GE Latest",
            "40": "",
        }
        tree = {"Software": {"Valve": {"Steam": {"CompatToolMapping": {}}}}}
        compat = tree["Software"]["Valve"]["Steam"]["CompatToolMapping"]
        for app_id, name in mapping.items():
            compat[app_id] = {"name": name, "config": "", "priority": "250"}
        config.write_text(vdf.dumps({"InstallConfigStore": tree}, pretty=True))
        usage = pb.read_compat_tool_usage(self.target.steam_root)
        self.assertEqual(usage.default_tool, "Proton-GE Latest")
        self.assertEqual(len(usage.app_tools), 3)
        by_name = {
            item.directory_name: pb.build_usage(item, usage)
            for item in pb.list_installed(self.target)
        }
        self.assertEqual(by_name["GE-Proton11-11"].label, "Used by 2 games")
        self.assertEqual(
            by_name["Proton-GE Latest"].label, "Steam default, Used by 1 game"
        )
        self.assertFalse(by_name["GE-Proton11-9"].in_use)
        self.assertEqual(by_name["GE-Proton11-9"].label, "Not used")

    def test_usage_without_config(self):
        usage = pb.read_compat_tool_usage(self.tmp / "missing")
        self.assertEqual(usage, pb.CompatToolUsage())

    def test_remove_build(self):
        path = self.target.tools_dir / "GE-Proton11-9"
        pb.remove_build(self.target, path)
        self.assertFalse(path.exists())
        self.assertFalse(
            any(
                item.name.startswith(".proton-launcher-remove")
                for item in path.parent.iterdir()
            )
        )

    def test_remove_guards(self):
        tools = self.target.tools_dir
        outside = make_build(self.tmp / "elsewhere", "GE-Proton9-1")
        (tools / "linked").symlink_to(outside)
        nested = make_build(tools / "GE-Proton11-11" / "files", "nested")
        for path in (
            tools / "linked",
            outside,
            nested,
            tools / "no-manifest",
            tools / ".proton-launcher-extract-x",
            tools / "GE-Proton11-11" / "..",
            tools,
            tools / "missing",
        ):
            with self.subTest(path=path):
                with self.assertRaises(pb.ProtonBuildError):
                    pb.remove_build(self.target, path)
        self.assertTrue((outside / "proton").is_file())
        self.assertTrue((nested / "proton").is_file())
        self.assertTrue((tools / "no-manifest").is_dir())


class TargetTests(TempDirTest):
    def test_dedupes_symlinked_roots_and_labels_sandboxes(self):
        home = self.tmp
        native = home / ".local/share/Steam"
        native.mkdir(parents=True)
        (home / ".steam").mkdir()
        (home / ".steam/steam").symlink_to(native)
        flatpak = home / ".var/app/com.valvesoftware.Steam/data/Steam"
        flatpak.mkdir(parents=True)
        snap = home / "snap/steam/common/.local/share/Steam"
        snap.mkdir(parents=True)
        (home / "snap/steam/common/.steam").mkdir()
        (home / "snap/steam/common/.steam/root").symlink_to(snap)
        with patch.dict(os.environ, {"HOME": str(home)}):
            targets = pb.discover_targets([native, home / ".steam/steam"], home=home)
            labels = [target.label for target in targets]
        self.assertEqual(
            [(target.kind, target.steam_root) for target in targets],
            [("Native", native), ("Flatpak", flatpak), ("Snap", snap)],
        )
        self.assertEqual(labels[0], "Native (~/.local/share/Steam)")
        self.assertEqual(targets[0].tools_dir, native / "compatibilitytools.d")

    def test_missing_sandbox_roots_are_skipped(self):
        self.assertEqual(pb.discover_targets([], home=self.tmp), [])


class ClientTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        self.opener = FakeOpener().add_feeds()

    def client(self, token: str = "") -> pb.ReleaseClient:
        return pb.ReleaseClient(
            self.opener, self.tmp / "cache", token=token, clock=lambda: self.now
        )

    def test_cache_freshness(self):
        client = self.client()
        first = client.fetch_releases(GE)
        self.assertFalse(first.from_cache)
        self.assertEqual(first.releases[0].tag, "GE-Proton11-12")
        self.assertTrue((self.tmp / "cache" / "ge-proton.json").is_file())
        self.now += pb.CACHE_MAX_AGE_SECONDS - 1
        second = self.client().fetch_releases(GE)
        self.assertTrue(second.from_cache)
        self.assertEqual(second.releases, first.releases)
        self.assertEqual(len(self.opener.calls), 1)
        client.fetch_releases(GE, force=True)
        self.assertEqual(len(self.opener.calls), 2)
        self.now += pb.CACHE_MAX_AGE_SECONDS + 1
        self.assertFalse(self.client().fetch_releases(GE).from_cache)
        self.assertEqual(len(self.opener.calls), 3)

    def test_cache_from_the_future_is_stale(self):
        self.client().fetch_releases(GE)
        self.now -= 3600
        self.client().fetch_releases(GE)
        self.assertEqual(len(self.opener.calls), 2)

    def test_offline_uses_stale_cache_or_raises(self):
        with self.assertRaisesRegex(pb.ProtonBuildError, "offline"):
            pb.ReleaseClient(
                FakeOpener(), self.tmp / "other", token="", clock=lambda: self.now
            ).fetch_releases(GE)
        self.client().fetch_releases(GE)
        self.now += 7200
        self.opener.routes.clear()
        feed = self.client().fetch_releases(GE)
        self.assertTrue(feed.from_cache)
        self.assertIn("offline", feed.warning)
        self.assertEqual(feed.releases[0].tag, "GE-Proton11-12")

    def test_corrupt_cache_is_ignored(self):
        path = self.tmp / "cache" / "ge-proton.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        self.assertFalse(self.client().fetch_releases(GE).from_cache)

    def test_rate_limit_message(self):
        reset = int(time.time()) + 600
        self.opener.routes[GE.api_url()] = FakeResponse(
            b"{}",
            403,
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)},
        )
        with self.assertRaisesRegex(pb.RateLimitError, "GITHUB_TOKEN"):
            self.client().fetch_releases(GE)
        self.opener.routes[GE.api_url()] = FakeResponse(b"{}", 429)
        with self.assertRaises(pb.RateLimitError):
            self.client().fetch_releases(GE)
        self.opener.routes[GE.api_url()] = FakeResponse(b"{}", 404)
        with self.assertRaisesRegex(pb.ProtonBuildError, "HTTP 404"):
            self.client().fetch_releases(GE)

    def test_headers_and_token(self):
        self.client(token="secret").fetch_releases(GE)
        url, headers = self.opener.calls[0]
        self.assertEqual(
            url,
            "https://api.github.com/repos/GloriousEggroll/proton-ge-custom/"
            "releases?per_page=20",
        )
        self.assertEqual(headers["User-Agent"], "proton-launcher")
        self.assertEqual(headers["Accept"], "application/vnd.github+json")
        self.assertEqual(headers["Authorization"], "Bearer secret")
        with patch.dict(os.environ, {"GITHUB_TOKEN": "from-env"}):
            client = pb.ReleaseClient(self.opener, self.tmp / "cache")
        self.assertEqual(client.token, "from-env")

    def test_downloads_never_send_the_token(self):
        self.opener.routes["https://example.invalid/file"] = b"data"
        buffer = io.BytesIO()
        self.client(token="secret").download("https://example.invalid/file", buffer)
        self.assertEqual(buffer.getvalue(), b"data")
        self.assertNotIn("Authorization", self.opener.calls[-1][1])

    def test_download_checks_release_size_and_content_length_separately(self):
        url = "https://example.invalid/file"
        client = self.client()

        def run(body, length, hint):
            headers = {} if length is None else {"content-length": str(length)}
            self.opener.routes[url] = FakeResponse(body, headers=headers)
            buffer = io.BytesIO()
            try:
                return client.download(url, buffer, hint), buffer.getvalue()
            except pb.ProtonBuildError as error:
                return error, buffer.getvalue()

        # The server announces and sends 3 bytes; the release says 9.
        result, _ = run(b"abc", 3, 9)
        self.assertIsInstance(result, pb.ProtonBuildError)
        # Content-Length disagrees with the release size.
        result, _ = run(b"abcdefghi", 5, 9)
        self.assertIsInstance(result, pb.ProtonBuildError)
        # More than either limit stops before the extra bytes are written.
        result, written = run(b"x" * 20, None, 9)
        self.assertIsInstance(result, pb.ProtonBuildError)
        self.assertLessEqual(len(written), 9)
        result, written = run(b"x" * 20, 9, 0)
        self.assertIsInstance(result, pb.ProtonBuildError)
        self.assertLessEqual(len(written), 9)
        # Matching sizes, or only one size known, succeed.
        self.assertEqual(run(b"abcdefghi", 9, 9)[0], 9)
        self.assertEqual(run(b"abc", 3, 0)[0], 3)
        self.assertEqual(run(b"abc", None, 3)[0], 3)
        self.assertEqual(run(b"abc", None, 0)[0], 3)

    def test_release_feed_body_is_capped(self):
        with patch.object(pb, "MAX_FEED_BYTES", 16):
            with self.assertRaisesRegex(pb.ProtonBuildError, "larger than"):
                self.client().fetch_releases(GE)
        self.assertFalse((self.tmp / "cache" / "ge-proton.json").exists())

    def test_format_size(self):
        self.assertEqual(pb.format_size(0), "")
        self.assertEqual(pb.format_size(512), "512 B")
        self.assertEqual(pb.format_size(566_859_228), "540.6 MiB")


class DialogSmokeTests(TempDirTest):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def wait_idle(self, dialog):
        from PySide6.QtCore import QCoreApplication, QThreadPool

        deadline = time.monotonic() + 10
        while dialog.is_busy() and time.monotonic() < deadline:
            QThreadPool.globalInstance().waitForDone(50)
            QCoreApplication.processEvents()
        QCoreApplication.processEvents()
        self.assertFalse(dialog.is_busy())

    def test_dialog_lists_and_installs_with_fake_fetcher(self):
        from proton_launcher.proton_manager_dialog import ProtonManagerDialog

        steam = self.tmp / "Steam"
        steam.mkdir()
        make_build(steam / "compatibilitytools.d", "GE-Proton10-1")
        archive = tar_bytes(build_entries())
        feeds = json.loads(json.dumps(FIXTURES))
        ge_asset = feeds[GE.id][0]["assets"][3]
        ge_asset["digest"] = "sha256:" + hashlib.sha256(archive).hexdigest()
        ge_asset["size"] = len(archive)
        feeds[GE.id][0]["assets"] = [ge_asset]
        opener = FakeOpener({ge_asset["browser_download_url"]: archive}).add_feeds(
            feeds
        )
        client = pb.ReleaseClient(opener, self.tmp / "cache", token="")
        with patch.dict(os.environ, {"HOME": str(self.tmp)}):
            dialog = ProtonManagerDialog(
                [steam], client=client, cpu_flags=pb.read_cpu_flags(V3_CPUINFO)
            )
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.windowTitle(), "Proton builds")
        self.wait_idle(dialog)
        tree = dialog.release_tree
        self.assertEqual(tree.topLevelItemCount(), len(pb.SOURCES))
        ge_item = tree.topLevelItem(0)
        self.assertEqual(ge_item.text(3), "Update available: GE-Proton11-12")
        newest = ge_item.child(0)
        self.assertEqual(newest.text(0), "GE-Proton11-12")
        self.assertEqual(newest.text(3), "Newest, Not installed")
        self.assertEqual(ge_item.child(1).text(3), "Installed")
        self.assertEqual(dialog.variants["proton-cachyos"], "x86_64_v3")
        self.assertTrue(dialog.update_button.isEnabled())

        changed = []
        dialog.buildsChanged.connect(lambda: changed.append(True))
        newest.setSelected(True)
        self.assertTrue(dialog.install_button.isEnabled())
        dialog.install_selected()
        self.assertTrue(dialog.is_busy())
        self.wait_idle(dialog)
        self.assertEqual(changed, [True])
        self.assertTrue(dialog.changed)
        self.assertTrue(
            (steam / "compatibilitytools.d/GE-Proton11-12/proton").is_file()
        )
        self.assertIn("Restart Steam", dialog.status_label.text())
        self.assertEqual(
            dialog.release_tree.topLevelItem(0).text(3), "Newest installed"
        )
        names = [
            dialog.installed_tree.topLevelItem(index).text(0)
            for index in range(dialog.installed_tree.topLevelItemCount())
        ]
        self.assertEqual(names, ["GE-Proton11-12", "GE-Proton10-1"])
        self.assertFalse(dialog.update_button.isEnabled())

    def test_dialog_offline_shows_errors(self):
        from proton_launcher.proton_manager_dialog import ProtonManagerDialog

        client = pb.ReleaseClient(FakeOpener(), self.tmp / "cache", token="")
        dialog = ProtonManagerDialog(
            [], client=client, cpu_flags=frozenset(), targets=[]
        )
        self.addCleanup(dialog.deleteLater)
        self.wait_idle(dialog)
        self.assertIn("offline", dialog.release_tree.topLevelItem(0).text(3))
        self.assertIn("offline", dialog.status_label.text())
        self.assertFalse(dialog.install_button.isEnabled())
        self.assertEqual(dialog.variants["proton-cachyos"], "x86_64")

    def make_dialog(self, steam: Path, **kwargs):
        from proton_launcher.proton_manager_dialog import ProtonManagerDialog

        client = pb.ReleaseClient(FakeOpener(), self.tmp / "cache", token="")
        target = pb.InstallTarget("Native", steam)
        dialog = ProtonManagerDialog(
            client=client,
            cpu_flags=pb.read_cpu_flags(V3_CPUINFO),
            targets=[target],
            auto_refresh=False,
            **kwargs,
        )
        self.addCleanup(dialog.deleteLater)
        return dialog

    def select_installed(self, dialog, name: str) -> None:
        dialog.tabs.setCurrentIndex(1)
        tree = dialog.installed_tree
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.text(0) == name:
                item.setSelected(True)
                return
        self.fail(f"{name} is not listed")

    def test_remove_shows_launcher_usage_and_refuses_running_builds(self):
        from PySide6.QtWidgets import QMessageBox

        steam = self.tmp / "Steam"
        build = make_build(steam / "compatibilitytools.d", "GE-Proton10-1")
        calls: list[Path] = []
        running: list[str] = []

        def usage(path: Path) -> list[str]:
            calls.append(path)
            return ["Profile 'Default' of Elden Ring"]

        dialog = self.make_dialog(
            steam, usage_provider=usage, running_provider=lambda _path: running
        )
        self.select_installed(dialog, "GE-Proton10-1")
        shown: list[str] = []

        def answer(box):
            shown.append(box.text())
            return QMessageBox.StandardButton.Cancel

        with patch.object(QMessageBox, "exec", answer):
            dialog.remove_selected()
        self.assertEqual(calls, [build])
        self.assertIn("Profile 'Default' of Elden Ring", shown[0])
        self.assertIn("Proton Launcher uses it", shown[0])
        self.assertFalse(dialog.is_busy())
        self.assertTrue(build.is_dir())

        running.append("Elden Ring is running")
        with (
            patch.object(QMessageBox, "exec") as confirm,
            patch.object(QMessageBox, "warning") as warning,
        ):
            dialog.remove_selected()
        confirm.assert_not_called()
        warning.assert_called_once()
        self.assertIn("Elden Ring is running", dialog.status_label.text())
        self.assertFalse(dialog.is_busy())
        self.assertTrue(build.is_dir())

    def test_closing_waits_for_a_running_removal(self):
        import threading

        from proton_launcher import proton_manager_dialog as pmd

        steam = self.tmp / "Steam"
        build = make_build(steam / "compatibilitytools.d", "GE-Proton10-1")
        dialog = self.make_dialog(steam)
        self.select_installed(dialog, "GE-Proton10-1")
        release = threading.Event()
        real_remove = pmd.remove_build

        def slow_remove(target, path):
            release.wait(10)
            real_remove(target, path)

        finished: list[int] = []
        changed: list[bool] = []
        dialog.finished.connect(finished.append)
        dialog.buildsChanged.connect(lambda: changed.append(True))
        with (
            patch.object(pmd, "remove_build", slow_remove),
            patch.object(dialog, "_confirm_remove", return_value=True),
        ):
            dialog.remove_selected()
            self.assertTrue(dialog.is_busy())
            self.assertFalse(dialog.cancel_button.isEnabled())
            dialog.reject()
            self.assertEqual(finished, [])
            self.assertIn("Closing when this finishes", dialog.status_label.text())
            release.set()
            self.wait_idle(dialog)
        self.assertFalse(build.exists())
        self.assertEqual(changed, [True])
        self.assertTrue(dialog.changed)
        self.assertEqual(finished, [0])

    def test_update_all_reports_unexpected_errors_and_continues(self):
        from PySide6.QtWidgets import QMessageBox

        from proton_launcher import proton_manager_dialog as pmd

        steam = self.tmp / "Steam"
        tools = steam / "compatibilitytools.d"
        make_build(tools, "GE-Proton10-1")
        make_build(tools, "dwproton-10.0-1-x86_64")
        dialog = self.make_dialog(steam)
        dialog.feeds = {
            source_id: pb.ReleaseFeed(source_id, tuple(pb.parse_releases(raw)), 0)
            for source_id, raw in FIXTURES.items()
        }
        self.assertEqual(
            [plan.source.id for plan in dialog._update_plans()],
            ["ge-proton", "dw-proton"],
        )

        def fake_install(target, source, release, asset, *_args):
            if source.id == "ge-proton":
                raise zlib.error("corrupt stream")
            path = make_build(target.tools_dir, pb.archive_stem(asset.name))
            return pb.InstallResult(path, ())

        with (
            patch.object(pmd, "install_release", fake_install),
            patch.object(QMessageBox, "warning") as warning,
        ):
            dialog.update_all()
            self.wait_idle(dialog)
        warning.assert_not_called()  # The dialog is not shown.
        text = dialog.status_label.text()
        self.assertIn("Installed dwproton-11.0-17-x86_64", text)
        self.assertIn("GE-Proton11-12: Unexpected error: corrupt stream", text)
        self.assertTrue(dialog.changed)

    def test_cachyos_variant_rows_do_not_match_the_other_variant(self):
        steam = self.tmp / "Steam"
        make_build(
            steam / "compatibilitytools.d", "proton-cachyos-11.0-20261015-slr-x86_64"
        )
        dialog = self.make_dialog(steam)
        dialog.feeds = {
            CACHYOS.id: pb.ReleaseFeed(
                CACHYOS.id, tuple(pb.parse_releases(CACHYOS_RELEASES)), 0
            )
        }
        self.assertEqual(dialog.variants[CACHYOS.id], "x86_64_v3")
        dialog._populate_available()
        cachy = dialog.release_tree.topLevelItem(1)
        newest = cachy.child(0)
        self.assertEqual(newest.text(3), "Newest, Not installed")
        newest.setSelected(True)
        self.assertIsNone(dialog._selected_build())
        self.assertFalse(dialog.remove_button.isEnabled())
        self.assertTrue(dialog.install_button.isEnabled())

        dialog.variant_combo.setCurrentIndex(dialog.variant_combo.findData("x86_64"))
        newest = dialog.release_tree.topLevelItem(1).child(0)
        self.assertEqual(newest.text(3), "Newest, Installed")
        newest.setSelected(True)
        self.assertEqual(
            dialog._selected_build().directory_name,
            "proton-cachyos-11.0-20261015-slr-x86_64",
        )
        self.assertTrue(dialog.remove_button.isEnabled())


if __name__ == "__main__":
    unittest.main()
