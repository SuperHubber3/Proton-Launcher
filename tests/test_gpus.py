# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from proton_launcher import gpus as gpu_module
from proton_launcher.gpus import (
    GpuDevice,
    detect_gpus,
    find_gpu,
    gpu_environment,
)
from proton_launcher.models import GameEntry, GameSource, LaunchProfile
from proton_launcher.runner import (
    WEMOD_GAME_ENVIRONMENT_VARIABLE,
    build_launch_spec,
)

NVIDIA = GpuDevice("0000:01:00.0", "10de", "2860", "nvidia", "NVIDIA RTX")
AMD_IGPU = GpuDevice("0000:66:00.0", "1002", "15bf", "amdgpu", "AMD Phoenix1", True)


class GpuDetectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temporary.name)
        self.devices = self.tmp / "devices"
        self.drivers = self.tmp / "drivers"
        self.devices.mkdir()
        self.drivers.mkdir()
        pci_ids = self.tmp / "pci.ids"
        pci_ids.write_text(
            "# comment\n"
            "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n"
            "\t15bf  Phoenix1\n"
            "10de  NVIDIA Corporation\n"
            "\t2860  AD106M [GeForce RTX 4070 Max-Q / Mobile]\n"
            "\t\t1043 23bd  Subsystem\n"
            "1234  Example Vendor\n"
            "C 03  Display controller\n"
            "\t00  VGA compatible controller\n"
        )
        gpu_module._pci_names.cache_clear()
        patcher = patch.object(gpu_module, "PCI_ID_FILES", (pci_ids,))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(gpu_module._pci_names.cache_clear)
        self.addCleanup(self.temporary.cleanup)

    def device(self, slot, pci_class, vendor, device, driver="", boot_vga=None):
        path = self.devices / slot
        path.mkdir()
        (path / "class").write_text(pci_class + "\n")
        (path / "vendor").write_text(vendor + "\n")
        (path / "device").write_text(device + "\n")
        if boot_vga is not None:
            (path / "boot_vga").write_text("1\n" if boot_vga else "0\n")
        if driver:
            target = self.drivers / driver
            target.mkdir(exist_ok=True)
            os.symlink(target, path / "driver")

    def test_detects_render_capable_gpus_default_first(self):
        self.device("0000:01:00.0", "0x030200", "0x10de", "0x2860", "nvidia", False)
        self.device("0000:66:00.0", "0x030000", "0x1002", "0x15bf", "amdgpu", True)
        self.device("0000:02:00.0", "0x030000", "0x1234", "0x0001", "vfio-pci")
        self.device("0000:03:00.0", "0x030000", "0x1234", "0x0002")
        self.device("0000:04:00.0", "0x020000", "0x8086", "0x1533", "igb")
        self.device("0000:05:00.0", "0x030000", "0x1234", "0x9999", "virtio-pci")

        gpus = detect_gpus(self.devices)

        self.assertEqual(
            [gpu.slot for gpu in gpus],
            ["0000:66:00.0", "0000:01:00.0", "0000:05:00.0"],
        )
        self.assertEqual(gpus[0].name, "AMD Phoenix1")
        self.assertTrue(gpus[0].boot_vga)
        self.assertEqual(gpus[1].name, "NVIDIA GeForce RTX 4070 Max-Q / Mobile")
        self.assertEqual(gpus[1].label, f"{gpus[1].name} (01:00.0, nvidia)")
        self.assertEqual(gpus[2].name, "Example Vendor")
        self.assertIn("default", gpus[0].label)

    def test_missing_sysfs_returns_no_gpus(self):
        self.assertEqual(detect_gpus(self.tmp / "missing"), [])

    def test_find_gpu_ignores_case_and_whitespace(self):
        self.assertIs(find_gpu(" 0000:66:00.0 ", [NVIDIA, AMD_IGPU]), AMD_IGPU)
        self.assertIsNone(find_gpu("0000:07:00.0", [NVIDIA, AMD_IGPU]))


class GpuEnvironmentTests(unittest.TestCase):
    def test_nvidia_offload_environment(self):
        environment = gpu_environment(NVIDIA, [AMD_IGPU, NVIDIA])
        self.assertEqual(
            environment,
            {
                "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
                "__VK_LAYER_NV_optimus": "NVIDIA_only",
                "__NV_PRIME_RENDER_OFFLOAD": "1",
                "VK_LOADER_DRIVERS_SELECT": "*nvidia*",
            },
        )

    def test_primary_nvidia_skips_prime_offload(self):
        primary = GpuDevice("0000:01:00.0", "10de", "2684", "nvidia", "RTX", True)
        environment = gpu_environment(primary, [primary])
        self.assertNotIn("__NV_PRIME_RENDER_OFFLOAD", environment)

    def test_mesa_environment_hides_nvidia(self):
        environment = gpu_environment(AMD_IGPU, [AMD_IGPU, NVIDIA])
        self.assertEqual(
            environment,
            {
                "DRI_PRIME": "pci-0000_66_00_0",
                "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE": "1",
                "MESA_VK_DEVICE_SELECT": "1002:15bf",
                "__VK_LAYER_NV_optimus": "non_NVIDIA_only",
                "VK_LOADER_DRIVERS_SELECT": "*radeon*",
            },
        )

    def test_identical_nvidia_gpus_select_by_pci_through_device_select(self):
        first = GpuDevice("0000:01:00.0", "10de", "2684", "nvidia", "RTX", True)
        second = GpuDevice("0000:02:00.0", "10de", "2684", "nvidia", "RTX")
        with tempfile.TemporaryDirectory() as directory:
            layers = Path(directory)
            with patch.object(gpu_module, "VULKAN_IMPLICIT_LAYER_DIRS", (layers,)):
                with self.assertRaisesRegex(ValueError, "device-select"):
                    gpu_environment(second, [first, second])
                self.assertFalse(gpu_module.nvidia_selectable(second, [first, second]))
                (layers / "VkLayer_MESA_device_select.json").write_text("{}")
                environment = gpu_environment(second, [first, second])
        self.assertEqual(
            environment,
            {
                "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
                "__VK_LAYER_NV_optimus": "NVIDIA_only",
                "__NV_PRIME_RENDER_OFFLOAD": "1",
                "DRI_PRIME": "pci-0000_02_00_0",
                "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE": "1",
                "VK_LOADER_DRIVERS_SELECT": "*nvidia*",
            },
        )
        self.assertTrue(gpu_module.nvidia_vulkan_only(second, [first, second]))
        self.assertFalse(gpu_module.nvidia_vulkan_only(NVIDIA, [AMD_IGPU, NVIDIA]))

    def test_identical_mesa_gpus_select_by_pci_path_only(self):
        first = GpuDevice("0000:03:00.0", "1002", "744c", "amdgpu", "AMD")
        second = GpuDevice("0000:08:00.0", "1002", "744c", "amdgpu", "AMD")
        environment = gpu_environment(second, [first, second])
        self.assertEqual(environment["DRI_PRIME"], "pci-0000_08_00_0")
        self.assertNotIn("MESA_VK_DEVICE_SELECT", environment)
        self.assertNotIn("__VK_LAYER_NV_optimus", environment)


class GpuLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)
        self.proton = self.tmp / "proton"
        self.proton.touch()
        self.executable = self.tmp / "game.exe"
        self.executable.touch()
        steam = self.tmp / "Steam"
        self.game = GameEntry(GameSource.STEAM, 42, "Game", steam, steam)
        patcher = patch(
            "proton_launcher.runner.detect_gpus", return_value=[AMD_IGPU, NVIDIA]
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def profile(self, **values):
        return LaunchProfile(
            "id",
            "GPU",
            self.game.key,
            str(self.proton),
            executable=str(self.executable),
            **values,
        )

    def test_selected_gpu_overrides_profile_environment_and_switcheroo(self):
        profile = self.profile(
            gpu_device="0000:01:00.0",
            prefer_discrete_gpu=True,
            environment_text="__GLX_VENDOR_LIBRARY_NAME=mesa\nKEEP=1",
        )

        spec = build_launch_spec(self.game, profile)

        self.assertEqual(spec.program, str(self.proton))
        self.assertEqual(spec.environment["__NV_PRIME_RENDER_OFFLOAD"], "1")
        self.assertEqual(spec.environment["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
        self.assertEqual(spec.environment["KEEP"], "1")

    def test_missing_gpu_blocks_launch(self):
        with self.assertRaisesRegex(ValueError, "0000:09:00.0.*not found"):
            build_launch_spec(self.game, self.profile(gpu_device="0000:09:00.0"))

    def test_gamescope_prefers_selected_vulkan_device(self):
        profile = self.profile(gpu_device="0000:66:00.0", enable_gamescope=True)
        with patch(
            "proton_launcher.runner.shutil.which", return_value="/usr/bin/gamescope"
        ):
            spec = build_launch_spec(self.game, profile)

        self.assertEqual(spec.program, "/usr/bin/gamescope")
        index = spec.arguments.index("--prefer-vk-device")
        self.assertEqual(spec.arguments[index + 1], "1002:15bf")
        self.assertLess(index, spec.arguments.index("--"))
        self.assertEqual(spec.environment["DRI_PRIME"], "pci-0000_66_00_0")

    def test_native_launch_receives_gpu_environment(self):
        native = self.tmp / "game.sh"
        native.touch()
        native.chmod(0o755)
        profile = self.profile(
            gpu_device="0000:01:00.0", use_native_runtime=True, use_default_proton=False
        )
        profile.executable = str(native)

        spec = build_launch_spec(self.game, profile)

        self.assertEqual(spec.program, str(native))
        self.assertEqual(spec.environment["VK_LOADER_DRIVERS_SELECT"], "*nvidia*")

    def test_wemod_applies_gpu_environment_to_game_only(self):
        wemod = self.tmp / "WeMod.exe"
        wemod.touch()
        profile = self.profile(gpu_device="0000:01:00.0", launch_wemod=True)
        with patch(
            "proton_launcher.runner.resolve_wemod_executable", return_value=wemod
        ):
            spec = build_launch_spec(self.game, profile, wemod_path=str(wemod))

        game_only = spec.environment[WEMOD_GAME_ENVIRONMENT_VARIABLE]
        for name in ("__NV_PRIME_RENDER_OFFLOAD", "VK_LOADER_DRIVERS_SELECT"):
            self.assertIn(name, game_only)


if __name__ == "__main__":
    unittest.main()
