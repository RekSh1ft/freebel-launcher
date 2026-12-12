"""freebel.gpus — detect PCI graphics cards and select the fastest discrete GPU cleanly.

Adapted from Wyze3306/BedrockOnLinux (bol/gpus.py).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DRM = Path("/sys/class/drm")
PCI_IDS = (
    Path("/usr/share/hwdata/pci.ids"),
    Path("/usr/share/misc/pci.ids"),
    Path("/usr/share/pci.ids"),
)

SETTING = "gpu"
AUTO = "auto"

_VENDORS = {"10de": "NVIDIA", "8086": "Intel", "1002": "AMD", "1af4": "Virtio"}
_INTEL_DISCRETE = re.compile(r"^(56|e2)", re.I)

GPU_ENV_KEYS = (
    "MESA_VK_DEVICE_SELECT",
    "DRI_PRIME",
    "__NV_PRIME_RENDER_OFFLOAD",
    "__VK_LAYER_NV_optimus",
    "__GLX_VENDOR_LIBRARY_NAME",
)


@dataclass(frozen=True)
class Gpu:
    slot: str
    vendor: str
    device: str
    driver: str
    boot_vga: bool
    name: str

    @property
    def nvidia(self) -> bool:
        return self.driver == "nvidia"

    @property
    def integrated(self) -> bool:
        return self.vendor == "8086" and not _INTEL_DISCRETE.match(self.device)


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _pci_names(vendor: str, device: str, pci_ids=None) -> tuple[str, str]:
    for candidate in ([Path(pci_ids)] if pci_ids else PCI_IDS):
        try:
            handle = open(candidate, encoding="utf-8", errors="replace")
        except OSError:
            continue
        vendor_name = ""
        with handle:
            for line in handle:
                if not line.strip() or line.startswith("#"):
                    continue
                if not line.startswith("\t"):
                    if vendor_name:
                        return vendor_name, ""
                    if line[:4].lower() == vendor:
                        vendor_name = line[4:].strip()
                    continue
                if vendor_name and not line.startswith("\t\t") and line[1:5].lower() == device:
                    return vendor_name, line[5:].strip()
        if vendor_name:
            return vendor_name, ""
    return "", ""


def _display_name(vendor: str, device: str, pci_ids=None) -> str:
    short = _VENDORS.get(vendor, "")
    vendor_name, device_name = _pci_names(vendor, device, pci_ids)
    bracket = re.search(r"\[([^\]]+)\]", device_name)
    model = bracket.group(1) if bracket else device_name
    if model:
        return f"{short or vendor_name.split()[0]} {model}".strip()
    return f"{short or 'GPU'} ({vendor}:{device})"


def list_gpus(drm_root=None, pci_ids=None) -> list[Gpu]:
    root = Path(drm_root) if drm_root is not None else DRM
    found: dict[str, Gpu] = {}
    try:
        cards = sorted(root.glob("card[0-9]*"))
    except OSError:
        return []
    for card in cards:
        if "-" in card.name:
            continue
        device = card / "device"
        vendor = _read(device / "vendor").lower().removeprefix("0x")
        model = _read(device / "device").lower().removeprefix("0x")
        if not vendor or not model:
            continue
        try:
            slot = os.path.basename(os.path.realpath(device))
            driver = os.path.basename(os.path.realpath(device / "driver")) if (device / "driver").exists() else ""
        except OSError:
            continue
        if slot in found or not re.match(r"^[0-9a-f]{4}:", slot, re.I):
            continue
        found[slot] = Gpu(
            slot=slot,
            vendor=vendor,
            device=model,
            driver=driver,
            boot_vga=_read(device / "boot_vga") == "1",
            name=_display_name(vendor, model, pci_ids),
        )
    return sorted(found.values(), key=lambda g: (not g.boot_vga, g.slot))


def preferred_discrete_gpu(gpus: list[Gpu]) -> Optional[Gpu]:
    if len(gpus) < 2:
        return None
    boot = next((g for g in gpus if g.boot_vga), None)
    others = [g for g in gpus if not g.boot_vga]
    if boot is None:
        return next((g for g in gpus if g.nvidia), None)
    if not boot.nvidia:
        nv = next((g for g in others if g.nvidia), None)
        if nv is not None:
            return nv
    if boot.integrated:
        disc = next((g for g in others if not g.integrated and g.driver in ("amdgpu", "xe", "i915")), None)
        if disc is not None:
            return disc
    return None


def chosen_gpu(settings: Optional[dict], gpus: list[Gpu]) -> Optional[Gpu]:
    slot = str((settings or {}).get(SETTING) or AUTO).strip()
    if slot and slot != AUTO:
        return next((g for g in gpus if g.slot == slot), None)
    return preferred_discrete_gpu(gpus)


def gpu_env(gpu: Gpu) -> dict[str, str]:
    env = {
        "MESA_VK_DEVICE_SELECT": f"{gpu.vendor}:{gpu.device}!",
        "DRI_PRIME": "pci-" + re.sub(r"[:.]", "_", gpu.slot),
    }
    if gpu.nvidia:
        env.update({
            "__NV_PRIME_RENDER_OFFLOAD": "1",
            "__VK_LAYER_NV_optimus": "NVIDIA_only",
            "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
        })
    return env


def apply_gpu_choice(env: dict[str, str], settings: Optional[dict], gpus=None) -> Optional[Gpu]:
    gpu_list = list_gpus() if gpus is None else gpus
    gpu = chosen_gpu(settings, gpu_list)
    if gpu is None:
        return gpu_list[0] if gpu_list else None
    for key in GPU_ENV_KEYS:
        env.pop(key, None)
    env.update(gpu_env(gpu))
    return gpu


def diagnose_gpu_driver(gpus: list[Gpu], selected: Optional[Gpu]) -> Optional[str]:
    """Return an actionable warning string if GPU driver setup is known to cause slow FPS."""
    target = selected or (gpus[0] if gpus else None)
    if target is None:
        return (
            "No PCI graphics card detected in /sys/class/drm — "
            "Vulkan may fall back to CPU software rendering."
        )
    if target.driver == "nouveau":
        return (
            f"NVIDIA card ({target.name}) is using the open-source 'nouveau' driver, "
            "which lacks fast Vulkan support and causes very low FPS. "
            "Install the proprietary NVIDIA driver (e.g. Linux Mint Driver Manager) and reboot."
        )
    if target.vendor == "10de" and not target.nvidia:
        return (
            f"NVIDIA card ({target.name}) uses driver '{target.driver or 'none'}' instead of 'nvidia'. "
            "Install proprietary NVIDIA drivers for Vulkan acceleration."
        )
    if len(gpus) >= 2 and target.integrated:
        disc = next((g for g in gpus if not g.integrated and g.driver == "nouveau"), None)
        if disc is not None:
            return (
                f"Discrete NVIDIA card ({disc.name}) is on 'nouveau', so Minecraft is running on {target.name}. "
                "Install the proprietary NVIDIA driver in Driver Manager for full FPS."
            )
    return None

