"""Storage drive detection, MicroSD awareness, quota bounds, and R/W speed benchmark.

Designed for SteamOS hardware (Steam Machine NVMe + Steam Deck internal NVMe
and optional non-Express MicroSD cards):
  - Always prefers internal NVMe for snapshot storage even when a game's install
    folder lives on a MicroSD card.
  - Enforces user-configurable disk space quota with safe minimum/maximum bounds
    leaving headroom for SteamOS.
  - Provides an on-demand sequential read/write throughput check (MB/s) so the
    Decky plugin can display expected suspend/resume times and warn on slow media.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

GIB = 1024 * 1024 * 1024
MIB = 1024 * 1024

MIN_QUOTA_BYTES = 4 * GIB        # Minimum allocatable snapshot quota (4 GiB)
OS_HEADROOM_BYTES = 10 * GIB     # Reserve at least 10 GiB free space for SteamOS


@dataclass(frozen=True)
class DriveInfo:
    path: str
    mountpoint: str
    device: str
    media_type: str  # "nvme", "microsd", "usb", "sata", "unknown"
    is_microsd: bool
    is_rotational: bool
    total_bytes: int
    free_bytes: int
    min_quota_bytes: int
    max_quota_bytes: int
    recommended_for_snapshots: bool
    warning: Optional[str] = None


@dataclass(frozen=True)
class DiskBenchmarkResult:
    directory: str
    media_type: str
    sample_bytes: int
    write_mb_per_sec: float
    read_mb_per_sec: float
    est_8gb_resume_sec: float
    est_16gb_resume_sec: float


def _resolve_backing_device(path: Path) -> tuple[str, str]:
    """Return (mountpoint, source_device) for `path` via `findmnt`."""
    resolved = path if path.exists() else path.parent
    try:
        out = subprocess.check_output(
            ["findmnt", "-no", "TARGET,SOURCE", "--target", str(resolved)],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if out:
            parts = out.split(None, 1)
            if len(parts) == 2:
                # Strip btrfs subvolume suffix e.g. /dev/nvme0n1p8[/@home]
                dev = parts[1].split("[", 1)[0]
                return (parts[0], dev)
    except (OSError, subprocess.SubprocessError):
        pass
    return ("/", "unknown")


def _base_block_name(device: str) -> str:
    name = Path(device).name
    if name.startswith("nvme") and "p" in name:
        return name.split("p", 1)[0]
    if name.startswith("mmcblk") and "p" in name:
        return name.split("p", 1)[0]
    # Strip trailing partition digits for sda1 -> sda
    return name.rstrip("0123456789") or name


def classify_block_device(device: str, sys_block_root: Path = Path("/sys/block")) -> tuple[str, bool]:
    """Return (media_type, is_rotational) for a Linux block device path."""
    base = _base_block_name(device)
    is_rotational = False
    rot_path = sys_block_root / base / "queue" / "rotational"
    try:
        is_rotational = rot_path.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        pass

    if base.startswith("nvme"):
        return ("nvme", False)
    if base.startswith("mmcblk"):
        return ("microsd", False)
    if base.startswith("sd"):
        # Check sysfs device symlink for usb vs ata/sata
        dev_link = sys_block_root / base
        try:
            real_sysfs = str(dev_link.resolve())
            if "/usb" in real_sysfs:
                return ("usb", is_rotational)
        except OSError:
            pass
        return ("sata", is_rotational)
    return ("unknown", is_rotational)


def inspect_storage(
    path: Path,
    existing_snapshot_usage_bytes: int = 0,
    sys_block_root: Path = Path("/sys/block"),
) -> DriveInfo:
    """Inspect filesystem capacity, drive type, and safe min/max quota bounds."""
    target = path if path.exists() else path.parent
    usage = shutil.disk_usage(target)
    mountpoint, device = _resolve_backing_device(target)
    media_type, is_rotational = classify_block_device(device, sys_block_root=sys_block_root)
    is_microsd = media_type == "microsd"

    # Available pool includes space already held by existing Quick Resume snapshots
    available_for_qr = max(0, (usage.free + existing_snapshot_usage_bytes) - OS_HEADROOM_BYTES)
    max_quota = max(MIN_QUOTA_BYTES, available_for_qr)
    if usage.free + existing_snapshot_usage_bytes < MIN_QUOTA_BYTES:
        max_quota = usage.free + existing_snapshot_usage_bytes

    recommended = media_type == "nvme"
    warning: Optional[str] = None
    if is_microsd:
        warning = (
            "Path is on a MicroSD card. Non-Express MicroSD cards have significantly lower "
            "sequential write/read speeds (~40-100 MB/s); store Quick Resume snapshots on internal NVMe."
        )
    elif media_type == "usb" or is_rotational:
        warning = "External/rotational storage detected; internal NVMe is recommended for fast Quick Resume."

    return DriveInfo(
        path=str(path),
        mountpoint=mountpoint,
        device=device,
        media_type=media_type,
        is_microsd=is_microsd,
        is_rotational=is_rotational,
        total_bytes=usage.total,
        free_bytes=usage.free,
        min_quota_bytes=MIN_QUOTA_BYTES,
        max_quota_bytes=max_quota,
        recommended_for_snapshots=recommended,
        warning=warning,
    )


def clamp_quota_bytes(requested_bytes: int, drive_info: DriveInfo) -> int:
    """Clamp a user-requested disk quota into [min_quota_bytes, max_quota_bytes]."""
    if drive_info.max_quota_bytes < drive_info.min_quota_bytes:
        return drive_info.max_quota_bytes
    return max(drive_info.min_quota_bytes, min(requested_bytes, drive_info.max_quota_bytes))


def benchmark_directory(directory: Path, sample_mb: int = 64) -> DiskBenchmarkResult:
    """Measure sequential write & read speed (MB/s) in `directory` using a temporary file."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    drive = inspect_storage(directory)

    sample_bytes = max(8, sample_mb) * MIB
    chunk_size = 4 * MIB
    # Slightly incompressible pattern avoids filesystem zero-page optimization
    block = bytes((i * 131 + 17) & 0xFF for i in range(4096)) * (chunk_size // 4096)

    tmp_file = directory / f".sqr_bench_{os.getpid()}.tmp"
    try:
        # Sequential write + fsync
        t0 = time.perf_counter()
        with open(tmp_file, "wb", buffering=0) as f:
            remaining = sample_bytes
            while remaining > 0:
                to_write = min(chunk_size, remaining)
                f.write(block if to_write == chunk_size else block[:to_write])
                remaining -= to_write
            os.fsync(f.fileno())
        write_sec = max(1e-6, time.perf_counter() - t0)

        # Advise kernel to drop page cache for this test file before measuring sequential read
        fd = os.open(tmp_file, os.O_RDONLY)
        try:
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                try:
                    os.posix_fadvise(fd, 0, sample_bytes, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
            t1 = time.perf_counter()
            total_read = 0
            while True:
                buf = os.read(fd, chunk_size)
                if not buf:
                    break
                total_read += len(buf)
            read_sec = max(1e-6, time.perf_counter() - t1)
        finally:
            os.close(fd)

        write_mb_s = (sample_bytes / MIB) / write_sec
        read_mb_s = (total_read / MIB) / read_sec

        # Assume ~55% compressed size under Zstd-1/LZ4 for typical game RAM+VRAM
        est_8gb_resume = ((8 * 1024) * 0.55) / max(1.0, read_mb_s)
        est_16gb_resume = ((16 * 1024) * 0.55) / max(1.0, read_mb_s)

        return DiskBenchmarkResult(
            directory=str(directory),
            media_type=drive.media_type,
            sample_bytes=sample_bytes,
            write_mb_per_sec=round(write_mb_s, 1),
            read_mb_per_sec=round(read_mb_s, 1),
            est_8gb_resume_sec=round(est_8gb_resume, 2),
            est_16gb_resume_sec=round(est_16gb_resume, 2),
        )
    finally:
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass
