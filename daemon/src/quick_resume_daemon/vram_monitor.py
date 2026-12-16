"""Dynamic DRM VRAM and host system RAM telemetry.

Queries /sys/class/drm/card*/device/mem_info_vram_* dynamically rather than
hardcoding VRAM limits, supporting both Steam Machine (8GB discrete VRAM +
16GB RAM) and Steam Deck (16GB unified APU memory).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


@dataclass(frozen=True)
class GpuMemoryInfo:
    card_name: str
    vram_used_bytes: int
    vram_total_bytes: Optional[int]
    gtt_used_bytes: Optional[int]
    gtt_total_bytes: Optional[int]


@dataclass(frozen=True)
class SystemMemorySnapshot:
    gpus: List[GpuMemoryInfo]
    ram_total_bytes: int
    ram_available_bytes: int

    @property
    def total_vram_used_bytes(self) -> int:
        return sum(g.vram_used_bytes for g in self.gpus)

    @property
    def total_vram_capacity_bytes(self) -> int:
        return sum(g.vram_total_bytes or 0 for g in self.gpus)


def _read_int_file(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def query_drm_vram(drm_root: Path = Path("/sys/class/drm")) -> List[GpuMemoryInfo]:
    """Scan /sys/class/drm/card*/device/mem_info_vram_used for GPU memory stats."""
    results: List[GpuMemoryInfo] = []
    if not drm_root.exists():
        return results

    for card_dir in sorted(drm_root.glob("card[0-9]*")):
        # Skip connector sub-entries such as card0-DP-1
        if "-" in card_dir.name:
            continue
        device_dir = card_dir / "device"
        vram_used = _read_int_file(device_dir / "mem_info_vram_used")
        if vram_used is None:
            continue
        results.append(
            GpuMemoryInfo(
                card_name=card_dir.name,
                vram_used_bytes=vram_used,
                vram_total_bytes=_read_int_file(device_dir / "mem_info_vram_total"),
                gtt_used_bytes=_read_int_file(device_dir / "mem_info_gtt_used"),
                gtt_total_bytes=_read_int_file(device_dir / "mem_info_gtt_total"),
            )
        )
    return results


def query_host_ram(meminfo_path: Path = Path("/proc/meminfo")) -> tuple[int, int]:
    """Return (ram_total_bytes, ram_available_bytes) from /proc/meminfo."""
    total_kb = 0
    avail_kb = 0
    try:
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return (0, 0)
    return (total_kb * 1024, avail_kb * 1024)


def query_system_memory(
    drm_root: Path = Path("/sys/class/drm"),
    meminfo_path: Path = Path("/proc/meminfo"),
) -> SystemMemorySnapshot:
    gpus = query_drm_vram(drm_root=drm_root)
    ram_total, ram_avail = query_host_ram(meminfo_path=meminfo_path)
    return SystemMemorySnapshot(
        gpus=gpus,
        ram_total_bytes=ram_total,
        ram_available_bytes=ram_avail,
    )
