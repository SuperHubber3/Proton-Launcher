# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import resource
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6  # noqa: E402
from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication, QTabWidget, QWidget  # noqa: E402

from proton_launcher import diagnostics_dialog  # noqa: E402
from proton_launcher.diagnostics import (  # noqa: E402
    CheckResult,
    DiagnosticContext,
    FixAction,
    FixKind,
    SessionLog,
    Status,
    VulkanDevice,
    VulkanQuery,
    check_gpu_choice,
    check_last_launch,
    check_lsfg,
    check_optional_tools,
    check_proton_build,
    dll_winetricks_verb,
    latest_session_log,
    missing_dll_verbs,
    read_lsfg_profiles,
    run_diagnostics,
)
from proton_launcher.diagnostics_system import (  # noqa: E402
    MAP_COUNT_RECOMMENDED,
    NOFILE_CONFIG_FILES,
    SYSCTL_FILE,
    DriverFacts,
    ProtonBuildInfo,
    SyncPlan,
    SystemFacts,
    VulkanIcd,
    check_32bit_drivers,
    check_filesystems,
    check_map_count,
    check_nvidia_versions,
    check_open_file_limit,
    check_sync,
    describe_mount,
    elf_bits,
    find_vulkan_icds,
    gather_driver_facts,
    inspect_proton_build,
    map_count_command,
    mount_for_path,
    nofile_command,
    parse_mountinfo,
    pe_bits,
    plan_sync,
    remount_exec_command,
    resolve_mount_path,
    wow64_active,
)
from proton_launcher.gpus import GpuDevice  # noqa: E402
from proton_launcher.models import GameEntry, GameSource, LaunchProfile  # noqa: E402
from proton_launcher.upscalers import LsfgInstall  # noqa: E402

NVIDIA = GpuDevice("0000:01:00.0", "10de", "2860", "nvidia", "NVIDIA RTX 4070")
AMD = GpuDevice("0000:66:00.0", "1002", "15bf", "amdgpu", "AMD Phoenix1", True)

MOUNTINFO = """\
22 1 0:21 /@ / rw,noatime shared:1 - btrfs /dev/nvme0n1p2 rw,ssd,subvolid=256,subvol=/@
30 22 0:21 /@home /home rw,noatime shared:2 - btrfs /dev/nvme0n1p2 rw,ssd,subvolid=257,subvol=/@home
31 22 259:1 / /boot rw,relatime shared:3 - vfat /dev/nvme0n1p1 rw,fmask=0077
32 22 8:1 / /mnt/windows rw,relatime shared:4 - ntfs3 /dev/sda1 rw,uid=1000
33 22 8:2 / /run/media/me/Games rw,nosuid,nodev,relatime shared:5 - fuseblk /dev/sda2 rw,user_id=0
34 22 179:1 / /mnt/sd rw,nosuid,nodev,noexec,relatime shared:6 - exfat /dev/mmcblk0p1 rw
35 22 8:17 / /data rw,relatime shared:7 - ext4 /dev/sdb1 rw
36 30 8:17 /games /home/me/Games rw,relatime shared:7 - ext4 /dev/sdb1 rw
37 30 0:21 /@home/me/shared /home/me/Bound rw shared:2 - btrfs /dev/nvme0n1p2 rw,subvol=/@home
38 22 8:33 / /mnt/My\\040Drive rw,relatime shared:8 - xfs /dev/sdc1 rw
39 22 0:40 / /mnt/over rw shared:9 - tmpfs tmpfs rw
40 39 8:49 / /mnt/over rw shared:10 - ext4 /dev/sdd1 rw
41 22 0:41 / /mnt/a rw shared:11 - tmpfs tmpfs rw
42 41 0:42 / /mnt/a/b rw shared:12 - tmpfs tmpfs rw
43 22 8:65 / /mnt/a rw shared:13 - ext4 /dev/sde1 rw
44 22 8:81 / /mnt/native rw,noexec shared:14 - ext4 /dev/sdf1 rw
"""


def same(path: Path) -> str:
    return str(path)


class MountTests(unittest.TestCase):
    def setUp(self):
        self.mounts = parse_mountinfo(MOUNTINFO)

    def mount(self, path: str):
        return mount_for_path(path, self.mounts)

    def test_parses_fields_and_escapes(self):
        self.assertEqual(len(self.mounts), 16)
        root = self.mounts[0]
        self.assertEqual(
            (root.fs_type, root.root, root.mount_point), ("btrfs", "/@", "/")
        )
        self.assertEqual(root.super_option("subvol"), "/@")
        self.assertIn("noexec", self.mounts[5].options)
        self.assertEqual(self.mount("/mnt/My Drive/game").fs_type, "xfs")

    def test_longest_mount_point_wins_on_a_path_boundary(self):
        self.assertEqual(self.mount("/home/me/file").mount_point, "/home")
        self.assertEqual(self.mount("/mnt/windows/Games/x").fs_type, "ntfs3")
        self.assertEqual(self.mount("/mnt/windows2/x").mount_point, "/")
        self.assertEqual(self.mount("/boot").fs_type, "vfat")

    def test_bind_mounts_and_btrfs_subvolumes(self):
        bind = self.mount("/home/me/Games/compatdata/1/pfx")
        self.assertEqual((bind.fs_type, bind.root), ("ext4", "/games"))
        self.assertIn("bind mount of /games", describe_mount(bind))
        home = describe_mount(self.mount("/home/me/x"))
        self.assertIn("subvolume /@home", home)
        self.assertNotIn("bind mount", home)
        nested = describe_mount(self.mount("/home/me/Bound/save"))
        self.assertIn("subvolume /@home, bind mount of /me/shared", nested)

    def test_later_mounts_hide_earlier_ones(self):
        # Mounted twice on the same directory: the later one is visible.
        self.assertEqual(self.mount("/mnt/over/x").fs_type, "ext4")
        # /mnt/a/b hangs below the /mnt/a that was covered afterwards.
        hidden = self.mount("/mnt/a/b/x")
        self.assertEqual((hidden.mount_point, hidden.fs_type), ("/mnt/a", "ext4"))

    def test_resolve_walks_up_to_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / "real"
            real.mkdir()
            link = Path(directory) / "link"
            link.symlink_to(real)
            self.assertEqual(
                resolve_mount_path(link / "not" / "yet"), os.path.realpath(real)
            )


class FilesystemCheckTests(unittest.TestCase):
    def setUp(self):
        self.mounts = parse_mountinfo(MOUNTINFO)

    def check(self, targets, kind="proton"):
        return check_filesystems(targets, self.mounts, kind, resolve=same)

    def test_windows_filesystems_break_prefixes_but_only_warn_for_games(self):
        for path in ("/mnt/windows/pfx", "/run/media/me/Games/pfx", "/boot/pfx"):
            [result] = self.check([("prefix", Path(path))])
            self.assertEqual(result.status, Status.PROBLEM, path)
            self.assertIn("symlinks", result.explanation)
            self.assertIn("Using-a-NTFS-disk", result.fix)
        [game] = self.check([("game", Path("/run/media/me/Games/common/X"))])
        self.assertEqual(game.status, Status.WARNING)
        self.assertIn("ntfs-3g", game.explanation)

    def test_noexec_blocks_native_games_and_offers_a_remount_command(self):
        [native] = self.check([("game", Path("/mnt/native/game"))], kind="native")
        self.assertEqual(native.status, Status.PROBLEM)
        [action] = native.actions
        self.assertEqual(action.kind, FixKind.COPY)
        self.assertEqual(action.text, "sudo mount -o remount,exec /mnt/native")
        [proton] = self.check([("game", Path("/mnt/native/game"))])
        self.assertEqual(proton.status, Status.WARNING)
        # exFAT and noexec: one result naming both.
        [sd] = self.check([("prefix", Path("/mnt/sd/pfx"))])
        self.assertEqual(sd.status, Status.PROBLEM)
        self.assertIn("noexec", sd.explanation)

    def test_linux_filesystems_give_one_ok_result(self):
        [result] = self.check(
            [
                ("prefix", Path("/home/me/Games/compatdata/1")),
                ("game", Path("/data/games/common/X")),
                ("library", Path("/data/games")),
                ("proton", Path("/home/me/.steam/compatibilitytools.d/GE")),
            ]
        )
        self.assertEqual(result.status, Status.OK)
        # The library shares the game's mount, so it is listed once.
        self.assertEqual(len(result.details), 3)

    def test_unreadable_mountinfo(self):
        [result] = check_filesystems([("prefix", Path("/x"))], None, "proton")
        self.assertEqual(result.status, Status.WARNING)


class LimitTests(unittest.TestCase):
    def test_map_count_thresholds(self):
        low = check_map_count(65530)
        self.assertEqual(low.status, Status.WARNING)
        [action] = low.actions
        self.assertEqual(action.kind, FixKind.COPY)
        self.assertIn(f"vm.max_map_count = {MAP_COUNT_RECOMMENDED}", action.text)
        self.assertNotIn("sudo", low.explanation)
        self.assertEqual(check_map_count(1_048_575).status, Status.WARNING)
        self.assertEqual(check_map_count(1_048_576).status, Status.OK)
        self.assertEqual(check_map_count(MAP_COUNT_RECOMMENDED).status, Status.OK)
        self.assertEqual(check_map_count(None).status, Status.WARNING)

    def test_open_file_limit_matters_only_for_esync(self):
        esync, fsync = SyncPlan("esync"), SyncPlan("fsync")
        low = check_open_file_limit((1024, 4096), esync)
        self.assertEqual(low.status, Status.WARNING)
        kinds = [action.kind for action in low.actions]
        self.assertEqual(kinds, [FixKind.COPY, FixKind.PROFILE])
        self.assertIn("DefaultLimitNOFILE=1024:524288", low.actions[0].text)
        self.assertEqual(low.actions[1].values, (("disable_esync", True),))
        # Wine raises the soft limit itself; the hard limit decides.
        self.assertEqual(
            check_open_file_limit((1024, 524_288), esync).status, Status.OK
        )
        self.assertEqual(
            check_open_file_limit((1024, resource.RLIM_INFINITY), esync).status,
            Status.OK,
        )
        self.assertEqual(check_open_file_limit((1024, 4096), fsync).status, Status.OK)
        self.assertIsNone(check_open_file_limit((1024, 4096), None))


def fake_elf(path: Path, bits: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF" + bytes([1 if bits == 32 else 2]) + bytes(59))
    return path


def fake_pe(path: Path, machine: int) -> Path:
    header = bytearray(64)
    header[:2] = b"MZ"
    header[0x3C:0x40] = (64).to_bytes(4, "little")
    path.write_bytes(bytes(header) + b"PE\0\0" + machine.to_bytes(2, "little"))
    return path


class ProtonBuildTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def build(self, name, *, i386_unix=True, script="", server=b""):
        root = self.tmp / name
        wine = root / "files" / "lib" / "wine"
        (wine / "x86_64-unix").mkdir(parents=True)
        (wine / "i386-windows").mkdir()
        (wine / "x86_64-unix" / "ntdll.so").touch()
        if i386_unix:
            (wine / "i386-unix").mkdir()
            (wine / "i386-unix" / "ntdll.so").touch()
        (root / "proton").write_text(script)
        if server:
            (root / "files" / "bin").mkdir()
            (root / "files" / "bin" / "wineserver").write_bytes(server)
        return inspect_proton_build(root)

    def test_wow64_layouts(self):
        classic = self.build("classic", server=b"WINEESYNC\0WINEFSYNC\0")
        self.assertFalse(classic.wow64_only or classic.wow64_option)
        self.assertTrue(classic.inspected and classic.esync and classic.fsync)
        self.assertFalse(classic.ntsync)
        self.assertFalse(wow64_active(classic, {"PROTON_USE_WOW64": "1"}))

        capable = self.build(
            "capable",
            script='if "PROTON_USE_WOW64" in self.env: pass',
            server=b"WINEFSYNC\0/dev/ntsync\0PROTON_NO_NTSYNC",
        )
        self.assertTrue(capable.wow64_option)
        self.assertFalse(capable.wow64_only)
        self.assertFalse(capable.esync)
        self.assertTrue(capable.ntsync and not capable.ntsync_opt_in)
        self.assertFalse(wow64_active(capable, {}))
        self.assertTrue(wow64_active(capable, {"PROTON_USE_WOW64": "1"}))

        new = self.build("wow64", i386_unix=False)
        self.assertTrue(new.wow64_only)
        self.assertTrue(wow64_active(new, {}))
        # Without a wineserver the sync support is guessed.
        self.assertFalse(new.inspected)
        self.assertTrue(new.esync)

    def test_sync_plan_follows_protons_order(self):
        profile = LaunchProfile("p", "P", "k")
        modern = ProtonBuildInfo(
            Path("/p/GE"), inspected=True, esync=False, ntsync=True
        )
        self.assertEqual(plan_sync(modern, profile, {}, True, "7.3.6").mode, "ntsync")
        plan = plan_sync(modern, profile, {}, False, "7.3.6")
        self.assertEqual(plan.mode, "fsync")
        result = check_sync(plan, modern, profile, False)
        self.assertEqual(result.status, Status.OK)
        self.assertEqual(result.actions[0].kind, FixKind.COPY)
        self.assertIn("modprobe ntsync", result.actions[0].text)
        self.assertEqual(
            plan_sync(modern, profile, {"PROTON_NO_NTSYNC": "1"}, True, "7.3").mode,
            "fsync",
        )
        no_fsync = LaunchProfile("p", "P", "k", disable_fsync=True)
        plan = plan_sync(modern, no_fsync, {}, False, "7.3.6")
        self.assertEqual(plan.mode, "wineserver")
        result = check_sync(plan, modern, no_fsync, False)
        self.assertEqual(result.status, Status.WARNING)
        self.assertEqual(result.actions[0].values, (("disable_fsync", False),))

        old = ProtonBuildInfo(Path("/p/Proton 8"), inspected=True)
        self.assertEqual(plan_sync(old, no_fsync, {}, False, "6.1").mode, "esync")
        self.assertEqual(plan_sync(old, profile, {}, False, "5.15.0").mode, "esync")
        self.assertEqual(
            plan_sync(old, profile, {"PROTON_NO_FSYNC": "1"}, False, "6.1").mode,
            "esync",
        )
        opt_in = ProtonBuildInfo(Path("/p/x"), ntsync=True, ntsync_opt_in=True)
        self.assertEqual(plan_sync(opt_in, profile, {}, True, "6.14").mode, "fsync")
        self.assertEqual(
            plan_sync(opt_in, profile, {"PROTON_USE_NTSYNC": "1"}, True, "6.14").mode,
            "ntsync",
        )


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.icd_dir = self.root / "usr/share/vulkan/icd.d"
        self.icd_dir.mkdir(parents=True)

    def tearDown(self):
        self.directory.cleanup()

    def icd(self, name: str, library: str, directory: Path | None = None):
        directory = directory or self.icd_dir
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(
            json.dumps(
                {"file_format_version": "1.0.1", "ICD": {"library_path": library}}
            )
        )

    def test_header_word_sizes(self):
        self.assertEqual(elf_bits(fake_elf(self.root / "a.so", 32)), 32)
        self.assertEqual(elf_bits(fake_elf(self.root / "b.so", 64)), 64)
        self.assertEqual(pe_bits(fake_pe(self.root / "x86.exe", 0x14C)), 32)
        self.assertEqual(pe_bits(fake_pe(self.root / "x64.exe", 0x8664)), 64)
        self.assertIsNone(pe_bits(self.root / "a.so"))
        self.assertIsNone(elf_bits(self.root / "missing.so"))

    def test_finds_32bit_icds_on_a_fake_root(self):
        fake_elf(self.root / "usr/lib/libvulkan_radeon.so", 64)
        fake_elf(self.root / "usr/lib32/libvulkan_radeon.so", 32)
        fake_elf(self.root / "usr/lib/libGLX_nvidia.so.0", 64)
        fake_elf(self.root / "usr/lib/libGLX_mesa.so.0", 64)
        fake_elf(self.root / "usr/lib32/libGLX_mesa.so.0", 32)
        self.icd("radeon_icd.x86_64.json", "/usr/lib/libvulkan_radeon.so")
        self.icd("radeon_icd.i686.json", "/usr/lib32/libvulkan_radeon.so")
        self.icd(
            "nvidia_icd.json", "libGLX_nvidia.so.0", self.root / "etc/vulkan/icd.d"
        )
        self.icd("broken.json", "/usr/lib32/libvulkan_intel.so")
        icds = {icd.manifest.name: icd for icd in find_vulkan_icds(self.root)}
        self.assertEqual(icds["radeon_icd.i686.json"].bits, {32})
        self.assertEqual(icds["radeon_icd.x86_64.json"].vendor, "amd")
        self.assertEqual(icds["nvidia_icd.json"].bits, {64})
        self.assertEqual(icds["nvidia_icd.json"].vendor, "nvidia")
        self.assertEqual(icds["broken.json"].bits, frozenset())

        facts = gather_driver_facts(self.root)
        profile = LaunchProfile("p", "P", "k")
        amd = check_32bit_drivers(profile, [AMD], "proton", facts)
        self.assertEqual(amd.status, Status.OK)
        # Both GPUs are considered unless the profile picks one.
        both = check_32bit_drivers(profile, [AMD, NVIDIA], "proton", facts, exe_bits=32)
        self.assertEqual(both.status, Status.PROBLEM)
        self.assertIn("32-bit Vulkan driver for NVIDIA", both.explanation)
        self.assertIn("lib32-nvidia-utils", both.fix)
        picked = LaunchProfile("p", "P", "k", gpu_device=AMD.slot)
        self.assertEqual(
            check_32bit_drivers(picked, [AMD, NVIDIA], "proton", facts).status,
            Status.OK,
        )

        # By NVIDIA's ICD and the missing 32-bit library:
        unknown = check_32bit_drivers(profile, [NVIDIA], "proton", facts)
        self.assertEqual(unknown.status, Status.WARNING)
        native64 = check_32bit_drivers(profile, [NVIDIA], "native", facts, exe_bits=64)
        self.assertEqual(native64.status, Status.OK)

    def test_wow64_builds_do_not_need_32bit_drivers(self):
        facts = DriverFacts(
            [
                VulkanIcd(
                    Path("nvidia_icd.json"),
                    "libGLX_nvidia.so.0",
                    "nvidia",
                    frozenset({64}),
                )
            ],
            {"libGLX_nvidia.so.0": frozenset({64})},
        )
        profile = LaunchProfile("p", "P", "k")
        new = ProtonBuildInfo(Path("/p/Proton-WoW64"), wow64_only=True)
        result = check_32bit_drivers(profile, [NVIDIA], "proton", facts, new, True, 32)
        self.assertEqual(result.status, Status.OK)
        self.assertIn("new WoW64 build", result.explanation)
        capable = ProtonBuildInfo(Path("/p/GE"), wow64_option=True)
        classic = check_32bit_drivers(
            profile, [NVIDIA], "proton", facts, capable, False, 32
        )
        self.assertEqual(classic.status, Status.PROBLEM)
        self.assertIn("PROTON_USE_WOW64=1", classic.fix)
        opted = check_32bit_drivers(profile, [NVIDIA], "proton", facts, capable, True)
        self.assertEqual(opted.status, Status.OK)
        self.assertIn("WoW64 mode", opted.explanation)

    def test_nvidia_versions(self):
        fake_elf(self.root / "usr/lib/libnvidia-glcore.so.620.73.04", 64)
        fake_elf(self.root / "usr/lib32/libnvidia-glcore.so.610.10", 32)
        module = self.root / "sys/module/nvidia/version"
        module.parent.mkdir(parents=True)
        module.write_text("620.73.04\n")
        facts = gather_driver_facts(self.root)
        self.assertEqual(facts.nvidia_libraries, {64: "620.73.04", 32: "610.10"})
        mismatch = check_nvidia_versions(facts)
        self.assertEqual(mismatch.status, Status.PROBLEM)
        self.assertIn("32-bit libraries are 610.10", mismatch.explanation)
        self.assertEqual(
            check_nvidia_versions(facts, needs_32bit=False).status, Status.WARNING
        )
        module.write_text("620.80.01\n")
        stale = check_nvidia_versions(gather_driver_facts(self.root))
        self.assertIn("Reboot", stale.fix)
        facts = DriverFacts(
            nvidia_kernel="620.73.04",
            nvidia_libraries={64: "620.73.04", 32: "620.73.04"},
        )
        self.assertEqual(check_nvidia_versions(facts).status, Status.OK)
        self.assertIsNone(check_nvidia_versions(DriverFacts()))


WINE_LOG = """\
$ /games/proton waitforexitandrun /games/Game.exe
0024:err:module:import_dll Library D3DCOMPILER_47.dll (which is needed by L"C:\\\\Game\\\\Game.exe") not found
0024:err:module:import_dll Library MSVCP140.dll (which is needed by L"C:\\\\Game\\\\Engine.dll") not found
0024:err:module:import_dll Loading library XINPUT1_3.DLL (which is needed by L"C:\\\\Game\\\\Game.exe") failed (error c000007b).
0024:err:module:import_dll Library steam_api.dll (which is needed by L"C:\\\\Game\\\\Game.exe") not found
0024:err:module:LdrInitializeThunk Importing dlls for L"C:\\\\Game\\\\Game.exe" failed, status c0000135
"""


class WinetricksVerbTests(unittest.TestCase):
    def test_dll_to_verb(self):
        cases = {
            "d3dcompiler_47.dll": "d3dcompiler_47",
            "D3DCOMPILER_43.DLL": "d3dcompiler_43",
            "MSVCP140.dll": "vcrun2022",
            "vcruntime140_1.dll": "vcrun2022",
            "msvcr120.dll": "vcrun2013",
            "MSVCR100.dll": "vcrun2010",
            "mfc140u.dll": "mfc140",
            # "I".lower() is "i" in Python whatever the locale (unlike tr_TR).
            "XINPUT1_3.DLL": "xinput",
            "d3dx9_43.dll": "d3dx9",
            "d3dx10_43.dll": "d3dx10",
            "d3dx11_43.dll": "d3dx11_43",
            "XAudio2_7.dll": "xact",
            "x3daudio1_7.dll": "xact",
            "PhysXLoader.dll": "physx",
            "mscoree.dll": "dotnet48",
            "C:\\windows\\system32\\d3dcompiler_47.dll": "d3dcompiler_47",
            "d3dcompiler_47": "d3dcompiler_47",
        }
        for dll, verb in cases.items():
            self.assertEqual(dll_winetricks_verb(dll), verb, dll)
        for dll in ("steam_api.dll", "xaudio2_9.dll", "game.dll"):
            self.assertIsNone(dll_winetricks_verb(dll), dll)

    def test_log_offers_winetricks_with_every_known_verb(self):
        self.assertEqual(
            missing_dll_verbs(WINE_LOG), ["d3dcompiler_47", "vcrun2022", "xinput"]
        )
        log = SessionLog(Path("/logs/s.log"), 1.0e9, "primary")
        results = check_last_launch(log, WINE_LOG)
        missing = next(r for r in results if "DLL the game needs" in r.explanation)
        [action] = missing.actions
        self.assertEqual(action.kind, FixKind.WINETRICKS)
        self.assertEqual(action.verbs, ("d3dcompiler_47", "vcrun2022", "xinput"))
        self.assertEqual(action.label, "Install d3dcompiler_47, vcrun2022, xinput")
        native = check_last_launch(log, WINE_LOG, winetricks=False)
        self.assertTrue(all(not result.actions for result in native))

    def test_sync_failures_in_the_log_offer_profile_toggles(self):
        log = SessionLog(Path("/logs/s.log"), 1.0e9, "primary")
        [esync] = check_last_launch(log, "eventfd: Too many open files\n")
        self.assertEqual(esync.actions[0].values, (("disable_esync", True),))
        [fsync] = check_last_launch(
            log,
            "Server is running with WINEFSYNC but this process can't use "
            "__NR_futex_waitv.\n",
        )
        self.assertEqual(fsync.actions[0].values, (("disable_fsync", True),))


class FixActionTests(unittest.TestCase):
    def test_only_whitelisted_profile_fields(self):
        with self.assertRaises(ValueError):
            FixAction.profile("Bad", proton_path="/tmp/x")
        action = FixAction.profile("Turn off Esync", disable_esync=True)
        self.assertEqual(action.kind, FixKind.PROFILE)

    def test_checks_attach_fixes(self):
        host = VulkanQuery(
            (
                VulkanDevice("1002", "15bf", "AMD Radeon 780M", "INTEGRATED_GPU"),
                VulkanDevice("10005", "0000", "llvmpipe", "PHYSICAL_DEVICE_TYPE_CPU"),
            )
        )
        nvidia_profile = LaunchProfile("p", "P", "k", gpu_device=NVIDIA.slot)
        hidden = check_gpu_choice(nvidia_profile, [AMD, NVIDIA], host)
        self.assertEqual(hidden.status, Status.PROBLEM)
        self.assertEqual(hidden.actions[0].values, (("gpu_device", AMD.slot),))
        self.assertEqual(hidden.actions[0].label, "Use AMD Phoenix1")
        gone = LaunchProfile("p", "P", "k", gpu_device="0000:09:00.0")
        self.assertEqual(
            check_gpu_choice(gone, [AMD], host).actions[0].values,
            (("gpu_device", ""),),
        )
        discrete = LaunchProfile("p", "P", "k", prefer_discrete_gpu=True)
        self.assertEqual(
            check_gpu_choice(discrete, [AMD], host, which=lambda _p: None)
            .actions[0]
            .values,
            (("prefer_discrete_gpu", False),),
        )

        tools = LaunchProfile(
            "p", "P", "k", enable_gamescope=True, enable_mangohud=True
        )
        results = check_optional_tools(tools, which=lambda _program: None)
        self.assertEqual(
            [result.actions[0].values for result in results],
            [(("enable_gamescope", False),), (("enable_mangohud", False),)],
        )
        self.assertEqual(results[1].actions[0].label, "Turn off MangoHud")

        empty = LaunchProfile("p", "P", "k")
        self.assertEqual(
            check_proton_build(empty, "No default Proton").actions[0].kind,
            FixKind.SETTINGS,
        )
        self.assertEqual(
            check_proton_build(empty, "No default Proton", False).actions[0].kind,
            FixKind.PROTON_BUILDS,
        )
        self.assertEqual(
            check_proton_build(empty).actions[0].kind, FixKind.PROTON_BUILDS
        )


class RunDiagnosticsSystemTests(unittest.TestCase):
    def test_injected_system_facts(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            launcher = tmp / "Proton" / "proton"
            (launcher.parent / "files").mkdir(parents=True)
            launcher.write_text("")
            launcher.chmod(0o755)
            prefix = tmp / "prefix"
            prefix.mkdir()
            game = GameEntry(GameSource.SHORTCUT, 42, "Game", tmp, tmp)
            profile = LaunchProfile("p", "Default", game.key, proton_path=str(launcher))
            mounts = parse_mountinfo(
                f"1 0 0:1 / / rw - ext4 /dev/sda1 rw\n"
                f"2 1 0:2 / {os.path.realpath(prefix)} rw - ntfs3 /dev/sdb1 rw\n"
            )
            results = run_diagnostics(
                DiagnosticContext(game, profile, prefix),
                runner=lambda *_args: None,
                which=lambda _program: None,
                gpus=[],
                lsfg_install=None,
                system=SystemFacts(mounts, 65530, (1024, 4096), False, "6.1.0"),
            )
        titles = {(r.category, r.title): r for r in results}
        self.assertEqual(titles[("Filesystem", "Prefix")].status, Status.PROBLEM)
        self.assertEqual(titles[("System", "Memory map limit")].status, Status.WARNING)
        # No wineserver in the fake build: an older Proton with esync is assumed.
        self.assertEqual(titles[("System", "Synchronization")].status, Status.OK)
        self.assertEqual(titles[("System", "Open-file limit")].status, Status.OK)


class FakeHost:
    def __init__(self, context: DiagnosticContext):
        self.context = context
        self.calls: list[tuple] = []
        self.accept_options = True
        self.error: Exception | None = None

    def _check(self, game_key, profile_id):
        if self.error:
            raise self.error
        assert (game_key, profile_id) == (
            self.context.game.key,
            self.context.profile.id,
        )

    def diagnostics_context(self, game_key="", profile_id=""):
        self._check(game_key, profile_id)
        self.calls.append(("context",))
        return self.context

    def diagnostics_apply_profile_values(self, game_key, profile_id, values):
        self._check(game_key, profile_id)
        self.calls.append(("profile", values))
        for name, value in values.items():
            setattr(self.context.profile, name, value)

    def diagnostics_open_runtime_options(self, game_key, profile_id, tab):
        self._check(game_key, profile_id)
        self.calls.append(("runtime_options", tab))
        return self.accept_options

    def diagnostics_run_winetricks(self, game_key, profile_id, verbs, prefix=""):
        self._check(game_key, profile_id)
        self.calls.append(
            ("winetricks", verbs, prefix) if prefix else ("winetricks", verbs)
        )

    def open_settings(self, initial_tab="general"):
        self.calls.append(("settings", initial_tab))

    def open_proton_builds(self, highlight=None):
        self.calls.append(("proton_builds",))


class FixDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        game = GameEntry(GameSource.SHORTCUT, 42, "Example", Path("/s"), Path("/l"))
        self.context = DiagnosticContext(
            game, LaunchProfile("p1", "Fast", game.key), Path("/prefix")
        )
        self.runs = 0

    def checks(self, context, progress=None):
        self.runs += 1
        profile = context.profile
        esync = CheckResult(
            "System",
            "Open-file limit",
            Status.OK if profile.disable_esync else Status.WARNING,
            "Esync needs more files.",
            actions=(
                ()
                if profile.disable_esync
                else (
                    FixAction.copy("Copy limit command", "sudo true"),
                    FixAction.profile("Turn off Esync", disable_esync=True),
                )
            ),
        )
        return [
            esync,
            CheckResult(
                "lsfg-vk",
                "Frame generation",
                Status.PROBLEM,
                "Missing profile.",
                actions=(
                    FixAction.runtime_options("Open Upscaling options", "upscaling"),
                ),
            ),
            CheckResult(
                "Last launch",
                "Launch",
                Status.PROBLEM,
                "A DLL is missing.",
                actions=(FixAction.winetricks(["d3dcompiler_47"]),),
            ),
            CheckResult(
                "Proton",
                "Proton build",
                Status.PROBLEM,
                "No default Proton.",
                actions=(
                    FixAction.settings("Choose the default Proton"),
                    FixAction.proton_builds(),
                ),
            ),
        ]

    def dialog(self, host=None):
        dialog = diagnostics_dialog.DiagnosticsDialog(
            self.context, run_checks=self.checks, host=host
        )
        self.addCleanup(dialog.close)
        self.wait(dialog)
        return dialog

    def wait(self, dialog):
        deadline = time.monotonic() + 10
        while dialog.running and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertFalse(dialog.running)

    def select(self, dialog, title):
        for index in range(dialog.tree.topLevelItemCount()):
            item = dialog.tree.topLevelItem(index)
            if item.text(1).endswith(title):
                dialog.tree.setCurrentItem(item)
                return item
        self.fail(title)

    def labels(self, dialog):
        return [button.text() for button in dialog.fix_buttons]

    def test_profile_fix_goes_through_the_host_and_reruns(self):
        host = FakeHost(self.context)
        dialog = self.dialog(host)
        self.select(dialog, "Open-file limit")
        self.assertFalse(dialog.fix_row.isHidden())
        self.assertEqual(self.labels(dialog), ["Copy limit command", "Turn off Esync"])
        dialog.fix_buttons[1].click()
        self.assertEqual(host.calls[0], ("profile", {"disable_esync": True}))
        self.assertEqual(host.calls[1], ("context",))
        self.wait(dialog)
        self.assertEqual(self.runs, 2)
        item = self.select(dialog, "Open-file limit")
        self.assertEqual(item.text(0), "OK")
        self.assertEqual(self.labels(dialog), [])
        self.assertTrue(dialog.fix_row.isHidden())

    def test_dialog_fixes(self):
        host = FakeHost(self.context)
        dialog = self.dialog(host)

        self.select(dialog, "Frame generation")
        host.accept_options = False
        dialog.fix_buttons[0].click()
        self.assertEqual(host.calls[-1], ("runtime_options", "upscaling"))
        self.assertEqual(self.runs, 1)  # cancelled: no new run
        host.accept_options = True
        dialog.fix_buttons[0].click()
        self.wait(dialog)
        self.assertEqual(self.runs, 2)

        self.select(dialog, "Launch")
        self.assertEqual(self.labels(dialog), ["Install d3dcompiler_47"])
        dialog.fix_buttons[0].click()
        self.assertEqual(host.calls[-1], ("winetricks", ["d3dcompiler_47"]))
        self.assertIn("Winetricks is installing", dialog.status_label.text())
        self.assertFalse(dialog.running)

        self.select(dialog, "Proton build")
        self.assertEqual(
            self.labels(dialog), ["Choose the default Proton", "Open Proton builds"]
        )
        dialog.fix_buttons[0].click()
        self.assertIn(("settings", "general"), host.calls)
        self.wait(dialog)
        self.select(dialog, "Proton build")
        dialog.fix_buttons[1].click()
        self.assertIn(("proton_builds",), host.calls)
        self.wait(dialog)

        self.select(dialog, "Open-file limit")
        dialog.fix_buttons[0].click()
        self.assertEqual(QApplication.clipboard().text(), "sudo true")

    def test_without_a_host_only_copy_fixes_show(self):
        dialog = self.dialog()
        self.select(dialog, "Open-file limit")
        self.assertEqual(self.labels(dialog), ["Copy limit command"])
        self.select(dialog, "Frame generation")
        self.assertTrue(dialog.fix_row.isHidden())

    def test_host_errors_are_shown(self):
        host = FakeHost(self.context)
        dialog = self.dialog(host)
        self.select(dialog, "Open-file limit")
        host.error = ValueError("The main window shows another game")
        with patch.object(diagnostics_dialog.QMessageBox, "warning") as warning:
            dialog.fix_buttons[1].click()
        self.assertIn("another game", warning.call_args.args[2])
        self.assertEqual(self.runs, 1)

    def test_select_tab(self):
        tabs = QTabWidget()
        for name in ("General", "&Troubleshooting", "Upscaling"):
            tabs.addTab(QWidget(), name)
        tabs.setTabEnabled(2, False)
        self.assertTrue(diagnostics_dialog.select_tab(tabs, "troubleshooting"))
        self.assertEqual(tabs.currentIndex(), 1)
        self.assertFalse(diagnostics_dialog.select_tab(tabs, "upscaling"))
        self.assertFalse(diagnostics_dialog.select_tab(tabs, "missing"))


class MainWindowHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_RUNTIME_DIR": str(self.tmp / "runtime"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
                "XDG_CONFIG_HOME": str(self.tmp / "config"),
                "XDG_DATA_HOME": str(self.tmp / "data"),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(self.directory.cleanup)

    def window(self):
        from proton_launcher.profiles import ConfigStore
        from proton_launcher.ui import MainWindow

        window = MainWindow(ConfigStore(self.tmp / "config.json"))
        self.addCleanup(window.close)
        window._force_quit = True
        executable = self.tmp / "Game" / "Game.exe"
        executable.parent.mkdir()
        executable.touch()
        game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            self.tmp / "Library",
            shortcut_exe=str(executable),
        )
        window.games = [game]
        window.game_combo.blockSignals(True)
        window.game_combo.clear()
        window.game_combo.addItem(game.label, game.key)
        window.game_combo.blockSignals(False)
        window.game_combo.setCurrentIndex(0)
        window.game_changed()
        return window, game

    def test_profile_changes_go_through_the_editor(self):
        window, game = self.window()
        profile_id = window.current_profile.id
        with patch.object(
            window, "configure_runtime_options", return_value=True
        ) as dialog:
            self.assertTrue(
                window.diagnostics_open_runtime_options(
                    game.key, profile_id, "upscaling"
                )
            )
        dialog.assert_called_once_with("upscaling")

        window.diagnostics_apply_profile_values(
            game.key,
            profile_id,
            {"disable_esync": True, "enable_gamescope": True, "gpu_device": ""},
        )
        self.assertTrue(window.runtime_option_values["disable_esync"])
        self.assertTrue(window.gamescope_checkbox.isChecked())
        # The default profile autosaves like any other edit.
        self.assertTrue(window.autosave_timer.isActive())
        context = window.diagnostics_context(game.key, profile_id)
        self.assertTrue(context.profile.disable_esync)
        self.assertTrue(context.profile.enable_gamescope)

        with self.assertRaises(ValueError):
            window.diagnostics_apply_profile_values(
                game.key, profile_id, {"proton_path": "/x"}
            )
        self.assertFalse(window._profile_from_ui().proton_path == "/x")
        with self.assertRaises(ValueError):
            window.diagnostics_apply_profile_values(
                "steam:/other:1", profile_id, {"disable_fsync": True}
            )
        self.assertFalse(window.runtime_option_values["disable_fsync"])
        with self.assertRaises(ValueError):
            window.diagnostics_context(game.key, "another-profile")

    def test_winetricks_fix_refuses_another_prefix(self):
        from proton_launcher.models import ProtonInstallation

        window, game = self.window()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        installation = ProtonInstallation("Test", proton, proton.parent, "test")
        window.protons = [installation]
        window.default_proton = installation
        profile_id = window.current_profile.id
        prefix = window.diagnostics_context(game.key, profile_id).prefix
        from proton_launcher import ui

        with (
            patch.object(window, "_start_tool_session") as start,
            patch.object(ui, "build_winetricks_spec") as build,
        ):
            with self.assertRaisesRegex(ValueError, "Run the checks again"):
                window.diagnostics_run_winetricks(
                    game.key, profile_id, ["vcrun2022"], str(self.tmp / "other")
                )
            start.assert_not_called()
            window.diagnostics_run_winetricks(
                game.key, profile_id, ["vcrun2022"], str(prefix)
            )
            start.assert_called_once()
            build.assert_called_once_with(str(proton), prefix, ["vcrun2022"])

    def test_context_looks_up_the_launched_profile(self):
        from proton_launcher.launch_history import LaunchRecord

        window, game = self.window()
        context = window.diagnostics_context()
        self.assertIsNone(context.launch_profile(game.key, "s1"))
        window.launch_history.tracker.history.add(
            LaunchRecord("s1", game.key, profile_id="pa", profile_name="Profile A")
        )
        self.assertEqual(context.launch_profile(game.key, "s1"), ("pa", "Profile A"))
        self.assertIsNone(context.launch_profile(game.key, "s2"))


def run_shell_fix(command: str, fake_bin: Path) -> subprocess.CompletedProcess:
    """Run a copyable fix as the user would, minus sudo, with ``fake_bin`` first
    on PATH so sysctl does not touch the system."""
    assert command.startswith("sudo "), command
    environment = dict(os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    return subprocess.run(
        command.removeprefix("sudo "),
        shell=True,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )


class ReviewCommandTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        sysctl = self.bin / "sysctl"
        sysctl.write_text(f'#!/bin/sh\necho "$@" >> "{self.tmp}/sysctl-calls"\n')
        sysctl.chmod(0o755)

    def test_remount_command_quotes_the_mount_point(self):
        for mount_point in (
            "/mnt/native",
            "/run/media/user/Bob's Games",
            "/mnt/x'; rm -rf ~ #",
            "/mnt/My Drive",
        ):
            command = remount_exec_command(mount_point)
            self.assertEqual(
                shlex.split(command),
                ["sudo", "mount", "-o", "remount,exec", mount_point],
                command,
            )

    def test_fix_commands_use_launcher_specific_drop_ins(self):
        self.assertIn("proton-launcher", SYSCTL_FILE)
        for path in NOFILE_CONFIG_FILES:
            self.assertIn("proton-launcher", Path(path).name)
        self.assertIn(SYSCTL_FILE, map_count_command())
        for path in NOFILE_CONFIG_FILES:
            self.assertIn(path, nofile_command())

    def test_sysctl_command_creates_the_file_but_never_overwrites_it(self):
        target = self.tmp / "sysctl.d" / "80-proton-launcher.conf"
        target.parent.mkdir()
        result = run_shell_fix(map_count_command(1234, str(target)), self.bin)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "vm.max_map_count = 1234\n")
        self.assertEqual(
            (self.tmp / "sysctl-calls").read_text().split(), ["-p", str(target)]
        )
        target.write_text("kernel.sysrq = 1\n")
        result = run_shell_fix(map_count_command(1234, str(target)), self.bin)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_text(), "kernel.sysrq = 1\n")
        self.assertIn("vm.max_map_count = 1234", result.stderr)

    def test_nofile_command_creates_files_but_never_overwrites_them(self):
        system = self.tmp / "system.conf.d" / "proton-launcher-nofile.conf"
        user = self.tmp / "user.conf.d" / "proton-launcher-nofile.conf"
        user.parent.mkdir()
        user.write_text("[Manager]\nDefaultLimitCORE=0\n")
        command = nofile_command(4096, (str(system), str(user)))
        result = run_shell_fix(command, self.bin)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            system.read_text(), "[Manager]\nDefaultLimitNOFILE=1024:4096\n"
        )
        self.assertEqual(user.read_text(), "[Manager]\nDefaultLimitCORE=0\n")
        self.assertIn("DefaultLimitNOFILE=1024:4096", result.stderr)
        self.assertIn(str(user), result.stderr)


class LsfgConfigTypeTests(unittest.TestCase):
    def test_wrong_active_in_type_is_a_configuration_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "conf.toml"
            for value in ("1", "true", "{ a = 1 }", "1.5"):
                config.write_text(
                    f'version = 2\n[[profile]]\nname = "x"\nactive_in = {value}\n'
                )
                profiles, error = read_lsfg_profiles(config)
                self.assertEqual(profiles, [], value)
                self.assertIn("active_in", error, value)
            # Run through the whole check: it reports the file, not a crash.
            install = LsfgInstall(Path("/x/VkLayer_LSFGVK.json"), False, "2")
            result = check_lsfg(
                LaunchProfile("p", "P", "k"),
                install,
                profiles,
                "/games/Game.exe",
                config_error=error,
                config_path=config,
            )
            self.assertEqual(result.status, Status.PROBLEM)
            self.assertIn("active_in", result.explanation)


MISSING_DLL_LOG = (
    "err:module:import_dll Library MSVCP140.dll (needed by game) not found\n"
)


class LastLaunchTargetTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        launcher = self.tmp / "Proton" / "proton"
        (launcher.parent / "files").mkdir(parents=True)
        launcher.write_text("")
        launcher.chmod(0o755)
        self.game = GameEntry(GameSource.SHORTCUT, 42, "Game", self.tmp, self.tmp)
        self.profile = LaunchProfile(
            "profile-b", "Profile B", self.game.key, proton_path=str(launcher)
        )
        self.records = self.tmp / "sessions"
        self.records.mkdir()

    def record(self, prefix: Path, text: str, session_id: str = "s1") -> None:
        log = self.tmp / f"{session_id}.log"
        log.write_text(text)
        (self.records / f"{session_id}.json").write_text(
            json.dumps(
                {
                    "id": session_id,
                    "kind": "primary",
                    "game_key": self.game.key,
                    "prefix": str(prefix),
                    "log_path": str(log),
                    "started_at": 1.0e9,
                }
            )
        )

    def launch_results(self, prefix: Path, launch_profile=None) -> list[CheckResult]:
        context = DiagnosticContext(
            self.game,
            self.profile,
            prefix,
            records_dir=self.records,
            launch_profile=launch_profile,
        )
        results = run_diagnostics(
            context,
            runner=lambda *_args: None,
            which=lambda _program: None,
            gpus=[],
            lsfg_install=None,
            system=SystemFacts([], 2**30, (1024, 2**20), False, "6.1.0"),
        )
        return [result for result in results if result.category == "Last launch"]

    def test_session_log_carries_its_prefix_and_id(self):
        self.record(self.tmp / "prefix-a", "")
        log = latest_session_log(self.records, self.game.key)
        self.assertEqual(log.prefix, str(self.tmp / "prefix-a"))
        self.assertEqual(log.session_id, "s1")

    def test_fixes_apply_only_to_the_prefix_the_log_came_from(self):
        prefix_a, prefix_b = self.tmp / "prefix-a", self.tmp / "prefix-b"
        self.record(prefix_a, MISSING_DLL_LOG)
        [same] = self.launch_results(prefix_a)
        [action] = same.actions
        self.assertEqual(action.kind, FixKind.WINETRICKS)
        self.assertEqual(action.verbs, ("vcrun2022",))
        self.assertEqual(action.target, str(prefix_a))

        [other] = self.launch_results(prefix_b)
        self.assertEqual(other.status, Status.PROBLEM)
        self.assertEqual(other.actions, ())
        self.assertIn(str(prefix_a), other.fix)

    def test_fixes_apply_only_to_the_profile_the_log_came_from(self):
        prefix = self.tmp / "prefix"
        self.record(prefix, "eventfd: Too many open files\n")
        lookups: list[tuple[str, str]] = []

        def launched(game_key, session_id):
            lookups.append((game_key, session_id))
            return ("profile-a", "Profile A")

        [other] = self.launch_results(prefix, launched)
        self.assertEqual(lookups, [(self.game.key, "s1")])
        self.assertEqual(other.actions, ())
        self.assertIn("Profile A", other.fix)

        [same] = self.launch_results(prefix, lambda *_: ("profile-b", "Profile B"))
        self.assertEqual(same.actions[0].values, (("disable_esync", True),))
        # Unknown history (old launch, history failed): the prefix decides.
        [unknown] = self.launch_results(prefix, lambda *_: None)
        self.assertEqual(unknown.actions[0].values, (("disable_esync", True),))

    def test_check_last_launch_without_a_match_note_keeps_fixes(self):
        log = SessionLog(Path("/logs/s.log"), 1.0e9, "primary")
        [result] = check_last_launch(log, MISSING_DLL_LOG, other_target="Used X.")
        self.assertEqual(result.actions, ())
        self.assertTrue(result.fix.endswith("Used X."))


class ReviewHost(FakeHost):
    def __init__(self, context):
        super().__init__(context)
        self.fresh: DiagnosticContext | None = None

    def diagnostics_context(self, game_key="", profile_id=""):
        context = super().diagnostics_context(game_key, profile_id)
        return self.fresh or context


class ReviewDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        game = GameEntry(GameSource.SHORTCUT, 42, "Example", Path("/s"), Path("/l"))
        self.context = DiagnosticContext(
            game, LaunchProfile("p1", "Fast", game.key), Path("/prefix")
        )
        self.seen: list[DiagnosticContext] = []

    def checks(self, context, progress=None):
        self.seen.append(context)
        return [CheckResult("GPU", "GPU", Status.OK, "Fine.")]

    def wait(self, condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertTrue(condition())

    def test_run_again_picks_up_profile_edits(self):
        host = ReviewHost(self.context)
        dialog = diagnostics_dialog.DiagnosticsDialog(
            self.context, run_checks=self.checks, host=host
        )
        self.addCleanup(dialog.close)
        self.wait(lambda: not dialog.running)
        edited = LaunchProfile("p1", "Fast", self.context.game.key, disable_esync=True)
        host.fresh = DiagnosticContext(self.context.game, edited, Path("/prefix"))
        dialog.rerun_button.click()
        self.wait(lambda: not dialog.running)
        self.assertEqual(len(self.seen), 2)
        self.assertTrue(self.seen[1].profile.disable_esync)
        self.assertIn(("context",), host.calls)

    def test_run_again_without_a_host_reuses_the_context(self):
        dialog = diagnostics_dialog.DiagnosticsDialog(
            self.context, run_checks=self.checks
        )
        self.addCleanup(dialog.close)
        self.wait(lambda: not dialog.running)
        dialog.rerun_button.click()
        self.wait(lambda: not dialog.running)
        self.assertEqual(len(self.seen), 2)
        self.assertIs(self.seen[1], self.context)

    def test_deleting_the_dialog_mid_check_releases_the_task(self):
        release = threading.Event()

        def slow(context, progress=None):
            release.wait(10)
            return []

        dialog = diagnostics_dialog.DiagnosticsDialog(self.context, run_checks=slow)
        task = dialog.task
        self.assertIn(task, diagnostics_dialog._RUNNING_TASKS)
        shiboken6.delete(dialog)
        release.set()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(10_000))
        self.wait(lambda: task not in diagnostics_dialog._RUNNING_TASKS)

    def test_winetricks_fix_names_the_log_prefix(self):
        host = FakeHost(self.context)
        dialog = diagnostics_dialog.DiagnosticsDialog(
            self.context, run_checks=self.checks, host=host
        )
        self.addCleanup(dialog.close)
        self.wait(lambda: not dialog.running)
        dialog.apply_fix(FixAction.winetricks(["vcrun2022"], "/prefix"))
        self.assertEqual(host.calls[-1], ("winetricks", ["vcrun2022"], "/prefix"))


if __name__ == "__main__":
    unittest.main()
