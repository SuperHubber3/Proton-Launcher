# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher import diagnostics_dialog  # noqa: E402
from proton_launcher.diagnostics import (  # noqa: E402
    CheckResult,
    CommandOutput,
    DiagnosticContext,
    LsfgProfile,
    Status,
    VulkanQuery,
    check_gpu_choice,
    check_last_launch,
    check_linux_runtime,
    check_lsfg,
    check_nvidia_faults,
    check_optional_tools,
    check_prefix,
    check_proton_build,
    check_vulkan_devices,
    format_report,
    kernel_log_lines,
    latest_session_log,
    lsfg_profile_for,
    parse_nvidia_faults,
    parse_vulkaninfo_summary,
    read_kernel_log,
    read_lsfg_profiles,
    run_command,
    run_diagnostics,
    scan_log,
)
from proton_launcher.gpus import GpuDevice  # noqa: E402
from proton_launcher.models import (  # noqa: E402
    GameEntry,
    GameSource,
    LaunchProfile,
    ProtonInstallation,
)
from proton_launcher.upscalers import LsfgInstall  # noqa: E402

NVIDIA = GpuDevice("0000:01:00.0", "10de", "2860", "nvidia", "NVIDIA RTX 4070")
AMD = GpuDevice("0000:66:00.0", "1002", "15bf", "amdgpu", "AMD Phoenix1", True)

VULKANINFO_BOTH = """\
==========
VULKANINFO
==========

Vulkan Instance Version: 1.4.335

Devices:
========
GPU0:
\tapiVersion         = 1.4.363
\tvendorID           = 0x1002
\tdeviceID           = 0x15bf
\tdeviceType         = PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU
\tdeviceName         = AMD Radeon 780M Graphics (RADV PHOENIX)
\tdriverName         = radv
GPU1:
\tvendorID           = 0x10de
\tdeviceID           = 0x2860
\tdeviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
\tdeviceName         = NVIDIA GeForce RTX 4070 Laptop GPU
\tdriverName         = NVIDIA
GPU2:
\tvendorID           = 0x10005
\tdeviceID           = 0x0000
\tdeviceType         = PHYSICAL_DEVICE_TYPE_CPU
\tdeviceName         = llvmpipe (LLVM 21.1.0, 256 bits)
\tdriverName         = llvmpipe
"""
VULKANINFO_AMD_ONLY = VULKANINFO_BOTH.split("GPU1:")[0]
VULKANINFO_NVIDIA_ONLY = (
    "Devices:\n========\nGPU0:\n"
    + VULKANINFO_BOTH.split("GPU1:\n")[1].split("GPU2:")[0]
)

XID_119 = (
    "[ 5123.456789] zen kernel: NVRM: Xid (PCI:0000:01:00): 119, pid=4242, "
    "name=cs2, Timeout after 6s of waiting for RPC response from GPU0 GSP! "
    "Expected function 76 (GSP_RM_CONTROL) (0x20800a4c 0x4)."
)
KERNEL_LOG_CLEAN = """\
[    4.619005] zen kernel: r8169 0000:03:00.0 eth0: RTL8168h/8111h, XID 541, IRQ 100
[    5.882059] zen kernel: NVRM: GPU0 nvAssertOkFailedNoLog: Assertion failed: \
Invalid data passed [NV_ERR_INVALID_DATA] (0x00000025) returned from \
PlatformRequestHandler failed to get target temp from SBIOS
[  138.869031] zen kernel: NVRM: GPU0 nvCheckOkFailedNoLog: Check failed: Out of \
memory [NV_ERR_NO_MEMORY] (0x00000051) returned from _memdescAllocInternal
"""
CS2_LOG = """\
$ /games/Counter-Strike Global Offensive/game/cs2.sh -steam
basename: extra operand 'Offensive/game/cs2.sh'

FATAL: It appears  was not launched within the Steam for Linux sniper runtime \
environment.
FATAL: Please consult documentation to ensure correct configuration, aborting.
"""


def query(text: str) -> VulkanQuery:
    return VulkanQuery(tuple(parse_vulkaninfo_summary(text)))


def make_profile(**values) -> LaunchProfile:
    return LaunchProfile("p", "Default", "steam:/s:1", **values)


class FakeRunner:
    """Answer commands from a table keyed by the command's leading words."""

    def __init__(self, answers: dict[tuple[str, ...], CommandOutput]):
        self.answers = answers
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, arguments, timeout, environment=None) -> CommandOutput:
        self.calls.append((list(arguments), environment))
        for key, output in self.answers.items():
            if tuple(arguments[: len(key)]) == key:
                return output
        return CommandOutput(-1, error=f"{arguments[0]}: not found")


class VulkanTests(unittest.TestCase):
    def test_summary_parser_reads_every_device(self):
        devices = parse_vulkaninfo_summary(VULKANINFO_BOTH)
        self.assertEqual(
            [(d.vendor_id, d.device_id) for d in devices],
            [("1002", "15bf"), ("10de", "2860"), ("10005", "0000")],
        )
        self.assertTrue(devices[2].is_cpu)
        self.assertEqual(devices[1].name, "NVIDIA GeForce RTX 4070 Laptop GPU")
        self.assertEqual(parse_vulkaninfo_summary("vulkaninfo: error\n"), [])

    def test_all_gpus_visible(self):
        result = check_vulkan_devices(query(VULKANINFO_BOTH), [AMD, NVIDIA])
        self.assertEqual(result.status, Status.OK)
        self.assertIn("NVIDIA GeForce RTX 4070", result.explanation)

    def test_nvidia_missing_after_driver_fault_is_a_problem(self):
        result = check_vulkan_devices(query(VULKANINFO_AMD_ONLY), [AMD, NVIDIA])
        self.assertEqual(result.status, Status.PROBLEM)
        self.assertIn("NVIDIA RTX 4070 is on the PCI bus", result.explanation)
        self.assertIn("reboot", result.fix)

    def test_missing_vulkaninfo_and_failures(self):
        self.assertEqual(check_vulkan_devices(None, [AMD]).status, Status.WARNING)
        failed = check_vulkan_devices(VulkanQuery(error="timed out after 20 s"), [AMD])
        self.assertEqual(failed.status, Status.PROBLEM)
        software = check_vulkan_devices(
            query(
                VULKANINFO_BOTH.split("GPU0:")[0]
                + "GPU2:"
                + VULKANINFO_BOTH.split("GPU2:")[1]
            ),
            [AMD],
        )
        self.assertEqual(software.status, Status.PROBLEM)
        self.assertIn("software renderer", software.explanation)

    def test_profile_gpu_choice(self):
        both = query(VULKANINFO_BOTH)
        gpus = [AMD, NVIDIA]
        self.assertEqual(check_gpu_choice(make_profile(), gpus, both).status, Status.OK)
        missing = check_gpu_choice(make_profile(gpu_device="0000:02:00.0"), gpus, both)
        self.assertEqual(missing.status, Status.PROBLEM)
        self.assertIn("was not found", missing.explanation)
        nvidia = make_profile(gpu_device=NVIDIA.slot)
        hidden = check_gpu_choice(nvidia, gpus, query(VULKANINFO_AMD_ONLY))
        self.assertEqual(hidden.status, Status.PROBLEM)
        selected = check_gpu_choice(nvidia, gpus, both, query(VULKANINFO_NVIDIA_ONLY))
        self.assertEqual(selected.status, Status.OK)
        wrong = check_gpu_choice(nvidia, gpus, both, query(VULKANINFO_BOTH))
        self.assertEqual(wrong.status, Status.WARNING)
        self.assertIn("AMD Radeon 780M", wrong.explanation)

    def test_discrete_preference_needs_switcherooctl(self):
        profile = make_profile(prefer_discrete_gpu=True)
        both = query(VULKANINFO_BOTH)
        absent = check_gpu_choice(profile, [AMD, NVIDIA], both, which=lambda _p: None)
        self.assertEqual(absent.status, Status.PROBLEM)
        present = check_gpu_choice(
            profile, [AMD, NVIDIA], both, which=lambda p: f"/usr/bin/{p}"
        )
        self.assertEqual(present.status, Status.OK)
        self.assertIn("NVIDIA GeForce RTX 4070", present.explanation)


class KernelLogTests(unittest.TestCase):
    def test_xid_119_is_a_problem(self):
        result = check_nvidia_faults(KERNEL_LOG_CLEAN + XID_119 + "\n")
        self.assertEqual(result.status, Status.PROBLEM)
        self.assertIn("Xid 119", result.explanation)
        self.assertIn("GSP", result.explanation)
        self.assertIn("Reboot", result.fix)
        self.assertEqual(result.details, (XID_119.strip(),))

    def test_unrelated_lines_are_ignored(self):
        self.assertEqual(parse_nvidia_faults(KERNEL_LOG_CLEAN), [])
        self.assertEqual(check_nvidia_faults(KERNEL_LOG_CLEAN).status, Status.OK)

    def test_application_xids_are_warnings_and_counted(self):
        line = (
            "NVRM: Xid (PCI:0000:01:00): 13, pid=1, name=game.exe, Graphics Exception"
        )
        result = check_nvidia_faults(f"{line}\n{line}\n")
        self.assertEqual(result.status, Status.WARNING)
        self.assertIn("×2", result.explanation)

    def test_init_failure_without_xid(self):
        faults = parse_nvidia_faults(
            "NVRM: GPU 0000:01:00.0: RmInitAdapter failed! (0x62:0x40:2017)\n"
            "NVRM: GPU 0000:01:00.0: rm_init_adapter failed, device minor number 0\n"
        )
        self.assertEqual(len(faults), 2)
        self.assertTrue(all(fault.status == Status.PROBLEM for fault in faults))

    def test_unreadable_log(self):
        self.assertIsNone(kernel_log_lines(CommandOutput(0, "-- No entries --\n")))
        self.assertIsNone(
            kernel_log_lines(CommandOutput(0, "Hint: You are currently not seeing\n"))
        )
        result = check_nvidia_faults(None, "permission denied")
        self.assertEqual(result.status, Status.WARNING)
        self.assertIn("permission denied", result.explanation)

    def test_falls_back_to_dmesg(self):
        runner = FakeRunner(
            {
                ("journalctl",): CommandOutput(1, "", "Failed to open journal"),
                ("dmesg",): CommandOutput(0, XID_119 + "\n"),
            }
        )
        text, error = read_kernel_log(runner)
        self.assertIn("Xid", text)
        self.assertEqual(error, "")
        runner = FakeRunner(
            {
                ("journalctl",): CommandOutput(0, "-- No entries --\n"),
                ("dmesg",): CommandOutput(
                    1, "", "dmesg: read kernel buffer failed: Operation not permitted"
                ),
            }
        )
        text, error = read_kernel_log(runner)
        self.assertIsNone(text)
        self.assertIn("Operation not permitted", error)


class FileCheckTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def game(self, **values) -> GameEntry:
        return GameEntry(
            GameSource.STEAM,
            730,
            "Counter-Strike 2",
            self.tmp / "Steam",
            self.tmp / "Library",
            **values,
        )

    def test_linux_runtime(self):
        native = make_profile(use_native_runtime=True)
        missing = check_linux_runtime(
            self.game(linux_runtime="SteamLinuxRuntime_sniper"), native
        )
        self.assertEqual(missing.status, Status.PROBLEM)
        self.assertIn(
            "SteamLinuxRuntime_sniper, which is not installed", missing.explanation
        )
        runtime = self.tmp / "SteamLinuxRuntime_sniper"
        runtime.mkdir()
        (runtime / "_v2-entry-point").touch()
        installed = check_linux_runtime(
            self.game(
                linux_runtime="SteamLinuxRuntime_sniper", linux_runtime_dir=runtime
            ),
            native,
        )
        self.assertEqual(installed.status, Status.OK)
        self.assertIsNone(
            check_linux_runtime(
                self.game(linux_runtime="SteamLinuxRuntime_sniper"), make_profile()
            )
        )

    def proton(self, name: str = "GE-Proton10-25", executable: bool = True) -> Path:
        root = self.tmp / name
        (root / "files").mkdir(parents=True)
        launcher = root / "proton"
        launcher.write_text("#!/usr/bin/env python3\n")
        launcher.chmod(0o755 if executable else 0o644)
        return launcher

    def test_proton_build(self):
        launcher = self.proton()
        ok = check_proton_build(make_profile(proton_path=str(launcher)))
        self.assertEqual(ok.status, Status.OK)
        missing = check_proton_build(make_profile(proton_path=str(self.tmp / "x")))
        self.assertEqual(missing.status, Status.PROBLEM)
        plain = self.proton("Plain", executable=False)
        not_executable = check_proton_build(make_profile(proton_path=str(plain)))
        self.assertEqual(not_executable.status, Status.PROBLEM)
        self.assertIn("chmod +x", not_executable.fix)
        unresolved = check_proton_build(
            make_profile(), "No default Proton installation is available"
        )
        self.assertEqual(unresolved.status, Status.PROBLEM)

    def write_prefix(self, prefix: Path, proton_root: Path, version: str) -> None:
        (prefix / "pfx").mkdir(parents=True)
        fonts = proton_root / "files" / "share" / "fonts"
        (prefix / "config_info").write_text(f"{version}\n{fonts}/\n")

    def test_prefix_states(self):
        launcher = self.proton()
        other = self.proton("GE-Proton9-1")
        installations = [
            ProtonInstallation("GE-Proton10-25", launcher, launcher.parent, "test"),
            ProtonInstallation("GE-Proton9-1", other, other.parent, "test"),
        ]
        profile = make_profile(proton_path=str(launcher))
        prefix = self.tmp / "compatdata" / "730"
        self.assertEqual(check_prefix(prefix, installations, profile).status, Status.OK)
        self.write_prefix(prefix, launcher.parent, "GE-Proton10-25")
        self.assertEqual(check_prefix(prefix, installations, profile).status, Status.OK)
        switched = check_prefix(
            prefix, installations, make_profile(proton_path=str(other))
        )
        self.assertEqual(switched.status, Status.WARNING)
        self.assertIn("GE-Proton10-25", switched.explanation)
        unknown = check_prefix(prefix, installations[1:], profile)
        self.assertEqual(unknown.status, Status.WARNING)
        self.assertIn("not installed", unknown.explanation)

    def test_optional_tools(self):
        profile = make_profile(
            enable_gamemode=True, enable_mangohud=True, enable_gamescope=True
        )
        results = check_optional_tools(
            profile,
            lambda program: "/usr/bin/gamescope" if program == "gamescope" else None,
        )
        by_title = {result.title: result.status for result in results}
        self.assertEqual(
            by_title,
            {
                "Gamescope": Status.OK,
                "GameMode": Status.PROBLEM,
                "MangoHud with Gamescope": Status.PROBLEM,
            },
        )
        self.assertEqual(check_optional_tools(make_profile())[0].status, Status.OK)
        steam = make_profile(enable_gamemode=True, launch_through_steam=True)
        self.assertEqual(check_optional_tools(steam, lambda _p: None), [])


class LsfgTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.config = Path(self.temporary.name) / "conf.toml"
        self.config.write_text(
            "version = 2\n[global]\nallow_fp16 = true\n"
            '[[profile]]\nname = "4x"\nactive_in = [ "vkcube", "vkcubepp" ]\n'
            "multiplier = 4\n"
            '[[profile]]\nname = "2x"\nactive_in = "GenshinImpact.exe"\n'
            "multiplier = 2\n"
        )
        self.install = LsfgInstall(Path("/x/VkLayer_LSFGVK.json"), False, "2")

    def tearDown(self):
        self.temporary.cleanup()

    def test_reads_profiles_and_matches_executables(self):
        profiles, error = read_lsfg_profiles(self.config)
        self.assertEqual(error, "")
        self.assertEqual(
            profiles,
            [
                LsfgProfile("4x", ("vkcube", "vkcubepp")),
                LsfgProfile("2x", ("GenshinImpact.exe",)),
            ],
        )
        match = lsfg_profile_for(profiles, "/games/Genshin/GenshinImpact.exe")
        self.assertEqual(match.name, "2x")
        self.assertEqual(
            lsfg_profile_for(profiles, "Z:\\Games\\genshinimpact.exe").name, "2x"
        )
        self.assertIsNone(lsfg_profile_for(profiles, "/games/Other.exe"))
        self.assertEqual(
            lsfg_profile_for([LsfgProfile("cs", ("cs2",))], "/g/cs2.sh").name, "cs"
        )
        self.assertEqual(
            lsfg_profile_for([LsfgProfile("id", ("730",))], "x", 730).name, "id"
        )
        self.config.write_text("[[profile]\n")
        self.assertIn("invalid TOML", read_lsfg_profiles(self.config)[1])

    def test_modes(self):
        profiles, _ = read_lsfg_profiles(self.config)
        exe = "/games/Genshin/GenshinImpact.exe"
        auto = check_lsfg(make_profile(), self.install, profiles, exe)
        self.assertEqual(auto.status, Status.OK)
        self.assertIn("“2x” applies", auto.explanation)
        self.assertIn("harmless", auto.details[0])
        self.assertIsNone(check_lsfg(make_profile(), None, profiles, exe))
        missing_profile = check_lsfg(
            make_profile(lsfg_mode="profile", lsfg_profile="Gone"),
            self.install,
            profiles,
            exe,
        )
        self.assertEqual(missing_profile.status, Status.PROBLEM)
        existing = check_lsfg(
            make_profile(lsfg_mode="profile", lsfg_profile="4x"),
            self.install,
            profiles,
            exe,
        )
        self.assertEqual(existing.status, Status.OK)
        not_installed = check_lsfg(
            make_profile(lsfg_mode="custom"), None, profiles, exe
        )
        self.assertEqual(not_installed.status, Status.PROBLEM)
        legacy = LsfgInstall(Path("/x/legacy.json"), True)
        self.assertEqual(
            check_lsfg(make_profile(lsfg_mode="custom"), legacy, profiles, exe).status,
            Status.PROBLEM,
        )
        unhealthy = check_lsfg(
            make_profile(lsfg_mode="custom"),
            self.install,
            profiles,
            exe,
            healthcheck=CommandOutput(1, "Lossless.dll not found\n"),
        )
        self.assertEqual(unhealthy.status, Status.WARNING)
        self.assertIn("Lossless.dll", unhealthy.explanation)


class LogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def keys(self, text: str) -> list[str]:
        return [match.pattern.key for match in scan_log(text)]

    def test_runtime_fatal_reports_the_specific_cause_only(self):
        matches = scan_log(CS2_LOG)
        self.assertEqual([match.pattern.key for match in matches], ["outside-runtime"])
        self.assertEqual(matches[0].values, {"runtime": "sniper"})

    def test_known_patterns(self):
        self.assertEqual(
            self.keys(
                "wine client error:0: version mismatch 790/795.\n"
                "Or maybe the wrong wineserver is still running?\n"
            ),
            ["wineserver-mismatch"],
        )
        dll = scan_log(
            "0024:err:module:import_dll Library MSVCP140.dll (which is needed by "
            'L"C:\\\\Game\\\\game.exe") not found\n'
        )
        self.assertEqual(dll[0].values, {"dll": "MSVCP140.dll"})
        self.assertIn(
            "device-lost",
            self.keys("err:   DxvkDevice: Device lost (VK_ERROR_DEVICE_LOST)\n"),
        )
        self.assertEqual(
            self.keys(
                "pressure-vessel-wrap[1234]: E: Failed to create runtime: No space left\n"
            ),
            ["pressure-vessel"],
        )

    def test_harmless_lines_are_ignored(self):
        text = (
            "$ /usr/bin/gamescope -- /fatal/proton run game.exe\n"
            "ERROR: [Loader Message] Code 0 : loader_create_instance_chain: Failed to "
            "find 'vkGetInstanceProcAddr' in layer \"/home/u/.local/lib/liblsfg-vk-layer.so\"\n"
            "ERROR: ld.so: object '/s/ubuntu12_32/gameoverlayrenderer.so' from "
            "LD_PRELOAD cannot be preloaded (wrong ELF class: ELFCLASS32): ignored.\n"
        )
        self.assertEqual(scan_log(text), [])

    def write_record(self, name: str, **values) -> Path:
        records = self.tmp / "sessions"
        records.mkdir(exist_ok=True)
        log = self.tmp / f"{name}.log"
        log.write_text(values.pop("text", ""))
        record = {"id": name, "log_path": str(log), **values}
        (records / f"{name}.json").write_text(json.dumps(record))
        return log

    def test_latest_session_log_prefers_newest_primary(self):
        key = "steam:/s:730"
        self.write_record("old", kind="primary", game_key=key, started_at=100.0)
        newest = self.write_record(
            "new", kind="primary", game_key=key, started_at=200.0
        )
        self.write_record("tool", kind="tool", game_key=key, started_at=300.0)
        self.write_record("follow", kind="followup", game_key=key, started_at=400.0)
        self.write_record("other", kind="primary", game_key="x", started_at=500.0)
        log = latest_session_log(self.tmp / "sessions", key)
        self.assertEqual(log.path, newest)
        self.assertIsNone(latest_session_log(self.tmp / "sessions", "missing"))

    def test_last_launch_results(self):
        self.assertEqual(check_last_launch(None, None)[0].status, Status.OK)
        log = self.write_record("cs2", kind="primary", game_key="k", started_at=1.0e9)
        session = latest_session_log(self.tmp / "sessions", "k")
        results = check_last_launch(session, CS2_LOG)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, Status.PROBLEM)
        self.assertIn("sniper", results[0].explanation)
        self.assertIn("SteamLinuxRuntime_sniper", results[0].fix)
        clean = check_last_launch(session, "all good\n")
        self.assertEqual(clean[0].status, Status.OK)
        self.assertEqual(clean[0].details, (str(log),))


class RunDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_native_game_in_runtime_checks_container_and_log(self):
        runtime = self.tmp / "SteamLinuxRuntime_sniper"
        (runtime / "sniper_platform_3.0" / "files" / "bin").mkdir(parents=True)
        (runtime / "sniper_platform_3.0" / "files" / "bin" / "vulkaninfo").touch()
        (runtime / "_v2-entry-point").touch()
        run_script = runtime / "run"
        run_script.write_text("#!/bin/sh\n")
        run_script.chmod(0o755)
        game = GameEntry(
            GameSource.STEAM,
            730,
            "Counter-Strike 2",
            self.tmp / "Steam",
            self.tmp / "Library",
            linux_runtime="SteamLinuxRuntime_sniper",
            linux_runtime_dir=runtime,
        )
        profile = LaunchProfile(
            "p",
            "Default",
            game.key,
            use_native_runtime=True,
            gpu_device=NVIDIA.slot,
            executable="/games/cs2.sh",
        )
        records = self.tmp / "sessions"
        records.mkdir()
        log = self.tmp / "s.log"
        log.write_text(CS2_LOG)
        (records / "s.json").write_text(
            json.dumps(
                {
                    "kind": "primary",
                    "game_key": game.key,
                    "log_path": str(log),
                    "started_at": 1.0e9,
                }
            )
        )
        runner = FakeRunner(
            {
                (str(run_script), "--", "vulkaninfo"): CommandOutput(
                    0, VULKANINFO_NVIDIA_ONLY
                ),
                ("vulkaninfo",): CommandOutput(0, VULKANINFO_BOTH),
                ("journalctl",): CommandOutput(0, KERNEL_LOG_CLEAN + XID_119 + "\n"),
            }
        )
        stages: list[str] = []

        def vulkaninfo_only(program):
            return "/usr/bin/vulkaninfo" if program == "vulkaninfo" else None

        def run_vulkaninfo(arguments, timeout, environment=None):
            output = runner(arguments, timeout, environment)
            # Selected-GPU queries carry the profile's NVIDIA variables.
            if (
                arguments[0] == "vulkaninfo"
                and environment
                and environment.get("__VK_LAYER_NV_optimus") == "NVIDIA_only"
            ):
                return CommandOutput(0, VULKANINFO_NVIDIA_ONLY)
            return output

        results = run_diagnostics(
            DiagnosticContext(game, profile, game.default_prefix, records_dir=records),
            runner=run_vulkaninfo,
            which=vulkaninfo_only,
            gpus=[AMD, NVIDIA],
            lsfg_install=None,
            progress=stages.append,
        )
        titles = {(result.category, result.title): result for result in results}
        self.assertEqual(titles[("GPU", "Vulkan devices (host)")].status, Status.OK)
        self.assertEqual(titles[("GPU", "Profile GPU")].status, Status.OK)
        container = titles[("GPU", "Profile GPU (inside SteamLinuxRuntime_sniper)")]
        self.assertEqual(container.status, Status.OK)
        self.assertEqual(
            titles[("Steam Linux Runtime", "SteamLinuxRuntime_sniper")].status,
            Status.OK,
        )
        self.assertEqual(
            titles[("NVIDIA driver", "Driver faults since boot")].status, Status.PROBLEM
        )
        self.assertNotIn("Proton", {result.category for result in results})
        launch = [result for result in results if result.category == "Last launch"]
        self.assertEqual([result.status for result in launch], [Status.PROBLEM])
        self.assertIn("Checking GPUs inside SteamLinuxRuntime_sniper…", stages)
        # The unfiltered host query hides the selection variables.
        host_environment = next(
            environment
            for arguments, environment in runner.calls
            if arguments == ["vulkaninfo", "--summary"]
            and "__VK_LAYER_NV_optimus" not in environment
        )
        self.assertEqual(host_environment["DISABLE_LSFGVK"], "1")
        self.assertTrue(
            any(arguments[0] == str(run_script) for arguments, _ in runner.calls)
        )

        report = format_report(game, profile, results)
        self.assertIn("Launch: native Linux", report)
        self.assertIn("[Problem] NVIDIA driver", report)
        self.assertIn("    Fix: ", report)

    def test_proton_game_without_vulkaninfo(self):
        launcher = self.tmp / "Proton" / "proton"
        (launcher.parent / "files").mkdir(parents=True)
        launcher.write_text("")
        launcher.chmod(0o755)
        game = GameEntry(GameSource.SHORTCUT, 42, "Game", self.tmp, self.tmp)
        profile = LaunchProfile(
            "p", "Default", game.key, proton_path=str(launcher), lsfg_mode="custom"
        )
        results = run_diagnostics(
            DiagnosticContext(game, profile, self.tmp / "prefix"),
            runner=FakeRunner({}),
            which=lambda _program: None,
            gpus=[AMD],
            lsfg_install=None,
        )
        statuses = {(r.category, r.title): r.status for r in results}
        self.assertEqual(statuses[("GPU", "Vulkan devices (host)")], Status.WARNING)
        self.assertEqual(statuses[("Proton", "Proton build")], Status.OK)
        self.assertEqual(statuses[("Proton", "Prefix")], Status.OK)
        self.assertEqual(statuses[("lsfg-vk", "Frame generation")], Status.PROBLEM)
        self.assertNotIn("NVIDIA driver", {r.category for r in results})


class RunCommandTests(unittest.TestCase):
    def test_output_missing_program_and_timeout(self):
        output = run_command([sys.executable, "-c", "print('hi')"], 10)
        self.assertTrue(output.ok)
        self.assertEqual(output.stdout.strip(), "hi")
        missing = run_command(["/nonexistent/program-for-diagnostics"], 5)
        self.assertFalse(missing.ok)
        self.assertTrue(missing.error)
        started = time.monotonic()
        slow = run_command([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
        self.assertIn("timed out", slow.error)
        self.assertLess(time.monotonic() - started, 10)


class DiagnosticsActionTests(unittest.TestCase):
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
            },
        )
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def test_tools_action_opens_dialog_with_results(self):
        from proton_launcher.profiles import ConfigStore
        from proton_launcher.ui import MainWindow

        window = MainWindow(ConfigStore(self.tmp / "config.json"))
        self.addCleanup(window.close)
        window._force_quit = True
        executable = self.tmp / "Game" / "Game.exe"
        executable.parent.mkdir()
        executable.touch()
        proton = self.tmp / "Proton" / "proton"
        proton.parent.mkdir()
        proton.touch()
        game = GameEntry(
            GameSource.SHORTCUT,
            42,
            "Example",
            self.tmp / "Steam",
            self.tmp / "Library",
            shortcut_exe=str(executable),
        )
        installation = ProtonInstallation("Test Proton", proton, proton.parent, "test")
        window.games = [game]
        window.protons = [installation]
        window.default_proton = installation
        window.game_combo.blockSignals(True)
        window.game_combo.clear()
        window.game_combo.addItem(game.label, game.key)
        window.game_combo.blockSignals(False)
        window.game_combo.setCurrentIndex(0)
        window.game_changed()

        seen: list[DiagnosticContext] = []

        def fake_checks(context, progress=None):
            seen.append(context)
            progress("Checking GPUs…")
            return [
                CheckResult("GPU", "Vulkan devices (host)", Status.OK, "Fine."),
                CheckResult(
                    "Proton", "Proton build", Status.PROBLEM, "Broken.", "Reinstall."
                ),
            ]

        with patch.object(diagnostics_dialog, "run_diagnostics", fake_checks):
            self.assertEqual(window.diagnose_action.text(), "Diagnose game…")
            window.diagnose_action.trigger()
            dialog = window.diagnostics_dialog
            self.assertIsInstance(dialog, diagnostics_dialog.DiagnosticsDialog)
            self.assertTrue(dialog.isVisible())
            deadline = time.monotonic() + 10
            while dialog.running and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
        self.assertFalse(dialog.running)
        self.assertEqual(seen[0].game.key, game.key)
        self.assertEqual(seen[0].profile.proton_path, str(proton))
        self.assertEqual(dialog.tree.topLevelItemCount(), 2)
        problem = dialog.tree.topLevelItem(1)
        self.assertEqual(problem.text(0), "Problem")
        self.assertEqual(problem.child(0).text(2), "Reinstall.")
        self.assertTrue(dialog.copy_button.isEnabled())
        dialog.copy_report()
        copied = QApplication.clipboard().text()
        self.assertIn("[Problem] Proton — Proton build: Broken.", copied)
        dialog.close()


if __name__ == "__main__":
    unittest.main()
