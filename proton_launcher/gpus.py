# SPDX-License-Identifier: GPL-3.0-only
"""Detect GPUs from sysfs and build the environment that selects one."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

SYSFS_PCI_DEVICES = Path("/sys/bus/pci/devices")
PCI_ID_FILES = (
    Path("/usr/share/hwdata/pci.ids"),
    Path("/usr/share/misc/pci.ids"),
    Path("/usr/share/pci.ids"),
)
PCI_SLOT = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
# Drivers that hold a GPU for passthrough or leave it unusable for rendering.
UNUSABLE_DRIVERS = {"", "vfio-pci", "pci-stub", "pciback", "xen-pciback"}
VENDOR_NAMES = {"10de": "NVIDIA", "1002": "AMD", "8086": "Intel"}
# Vulkan loader manifest name patterns, matching what switcheroo-control uses.
VULKAN_DRIVER_PATTERNS = {
    "nvidia": "*nvidia*",
    "amdgpu": "*radeon*",
    "radeon": "*radeon*",
    "i915": "*intel*",
    "xe": "*intel*",
    "nouveau": "*nouveau*",
}


@dataclass(frozen=True, slots=True)
class GpuDevice:
    slot: str
    vendor_id: str
    device_id: str
    driver: str
    name: str
    boot_vga: bool = False

    @property
    def label(self) -> str:
        short_slot = self.slot[5:] if self.slot.startswith("0000:") else self.slot
        details = [short_slot, self.driver]
        if self.boot_vga:
            details.append("default")
        return f"{self.name} ({', '.join(details)})"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _hex_id(value: str) -> str:
    return value.lower().removeprefix("0x").zfill(4)


@lru_cache(maxsize=1)
def _pci_names(wanted: frozenset[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Look up vendor and device names in pci.ids without loading the whole file."""
    wanted_vendors = {vendor for vendor, _device in wanted}
    vendor_names: dict[str, str] = {}
    device_names: dict[tuple[str, str], str] = {}
    for path in PCI_ID_FILES:
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            vendor = ""
            for line in handle:
                if not line.strip() or line.startswith("#"):
                    continue
                if line.startswith("C "):
                    break
                if not line.startswith("\t"):
                    vendor = line[:4].lower()
                    if vendor in wanted_vendors:
                        vendor_names[vendor] = line[4:].strip()
                elif vendor in wanted_vendors and not line.startswith("\t\t"):
                    key = (vendor, line[1:5].lower())
                    if key in wanted:
                        device_names[key] = line[5:].strip()
        break
    result: dict[tuple[str, str], str] = {}
    for vendor, device in wanted:
        vendor_name = VENDOR_NAMES.get(vendor) or vendor_names.get(vendor, "")
        device_name = device_names.get((vendor, device), "")
        # "AD106M [GeForce RTX 4070 Max-Q / Mobile]" -> the marketing name.
        marketing = re.search(r"\[([^\]]+)\]", device_name)
        if marketing:
            device_name = marketing.group(1)
        name = " ".join(part for part in (vendor_name, device_name) if part)
        result[(vendor, device)] = name or f"GPU {vendor}:{device}"
    return result


def detect_gpus(devices_root: Path = SYSFS_PCI_DEVICES) -> list[GpuDevice]:
    """Return render-capable display controllers, default GPU first."""
    found: list[tuple[str, str, str, str, bool]] = []
    try:
        entries = sorted(devices_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not _read(entry / "class").lower().startswith("0x03"):
            continue
        driver_link = entry / "driver"
        try:
            driver = driver_link.resolve(strict=True).name
        except OSError:
            driver = ""
        if driver in UNUSABLE_DRIVERS:
            continue
        found.append(
            (
                entry.name.lower(),
                _hex_id(_read(entry / "vendor")),
                _hex_id(_read(entry / "device")),
                driver,
                _read(entry / "boot_vga") == "1",
            )
        )
    names = _pci_names(frozenset((vendor, device) for _, vendor, device, _, _ in found))
    gpus = [
        GpuDevice(slot, vendor, device, driver, names[(vendor, device)], boot_vga)
        for slot, vendor, device, driver, boot_vga in found
    ]
    gpus.sort(key=lambda gpu: (not gpu.boot_vga, gpu.slot))
    return gpus


def find_gpu(slot: str, gpus: list[GpuDevice]) -> GpuDevice | None:
    wanted = slot.strip().lower()
    return next((gpu for gpu in gpus if gpu.slot == wanted), None)


def nvidia_selectable(gpu: GpuDevice, gpus: list[GpuDevice]) -> bool:
    """PRIME offload can only target "the" NVIDIA GPU, not one of several."""
    return sum(1 for other in gpus if other.driver == "nvidia") <= 1


def gpu_environment(gpu: GpuDevice, gpus: list[GpuDevice]) -> dict[str, str]:
    """Environment that makes OpenGL and Vulkan programs render on ``gpu``."""
    environment: dict[str, str] = {}
    pattern = VULKAN_DRIVER_PATTERNS.get(gpu.driver)
    if gpu.driver == "nvidia" and not nvidia_selectable(gpu, gpus):
        raise ValueError(
            f"{gpu.name} cannot be chosen: with several NVIDIA GPUs, the NVIDIA "
            "driver offers no variable that selects one of them. Use System "
            "default or the NVIDIA settings instead"
        )
    if gpu.driver == "nvidia":
        environment["__GLX_VENDOR_LIBRARY_NAME"] = "nvidia"
        environment["__VK_LAYER_NV_optimus"] = "NVIDIA_only"
        if not gpu.boot_vga:
            # PRIME render offload: another GPU drives the display.
            environment["__NV_PRIME_RENDER_OFFLOAD"] = "1"
    else:
        domain, bus, rest = gpu.slot.split(":")
        device, function = rest.split(".")
        environment["DRI_PRIME"] = f"pci-{domain}_{bus}_{device}_{function}"
        # Mesa's device-select layer: expose only the chosen device so
        # DXVK and VKD3D cannot fall back to a discrete GPU they rank higher.
        environment["MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE"] = "1"
        same_ids = [
            other
            for other in gpus
            if (other.vendor_id, other.device_id) == (gpu.vendor_id, gpu.device_id)
        ]
        if len(same_ids) == 1:
            environment["MESA_VK_DEVICE_SELECT"] = f"{gpu.vendor_id}:{gpu.device_id}"
        if any(other.driver == "nvidia" for other in gpus):
            environment["__VK_LAYER_NV_optimus"] = "non_NVIDIA_only"
    if pattern:
        environment["VK_LOADER_DRIVERS_SELECT"] = pattern
    return environment


def gamescope_device_argument(gpu: GpuDevice) -> list[str]:
    return ["--prefer-vk-device", f"{gpu.vendor_id}:{gpu.device_id}"]


def is_pci_slot(value: str) -> bool:
    return bool(PCI_SLOT.match(value.strip().lower()))
