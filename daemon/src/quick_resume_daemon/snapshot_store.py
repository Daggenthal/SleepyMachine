"""NVMe snapshot slot metadata, streaming Zstd/LZ4 compression, quota & config store."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .storage_manager import (
    GIB,
    DiskBenchmarkResult,
    clamp_quota_bytes,
    inspect_storage,
)

DEFAULT_QUOTA_BYTES = 40 * GIB  # 40 GiB default NVMe cap
SUPPORTED_CODECS = ("zstd-1", "lz4")


@dataclass
class StageTimingsMs:
    """Per-stage latency telemetry surfaced when Developer Options is enabled."""

    freeze_ms: float = 0.0
    criu_dump_ms: float = 0.0
    compress_ms: float = 0.0
    total_suspend_ms: float = 0.0
    decompress_ms: float = 0.0
    criu_restore_ms: float = 0.0
    thaw_ms: float = 0.0
    total_resume_ms: float = 0.0


@dataclass
class SnapshotSlot:
    slot_id: str
    app_id: str
    title: str
    pid: int
    created_at_wall: float
    suspended_at_monotonic: float
    size_bytes: int
    raw_bytes: int
    compression: str  # "zstd-1" or "lz4"
    images_dir: str
    archive_path: Optional[str] = None
    wayland_inode: Optional[int] = None
    game_on_microsd: bool = False
    vram_evicted_bytes: int = 0
    timings: StageTimingsMs = field(default_factory=StageTimingsMs)

    @property
    def compression_ratio(self) -> float:
        if self.size_bytes <= 0 or self.raw_bytes <= 0:
            return 1.0
        return round(self.raw_bytes / self.size_bytes, 2)


@dataclass
class DaemonConfig:
    snapshot_dir: str
    quota_bytes: int = DEFAULT_QUOTA_BYTES
    compression: str = "zstd-1"
    developer_options_enabled: bool = False
    last_benchmark: Optional[Dict[str, object]] = None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def compress_images_dir(images_dir: Path, archive_path: Path, codec: str = "zstd-1") -> tuple[int, int, float]:
    """Stream-compress `images_dir` into `archive_path` using native `zstd -1 -T0` or `lz4 -1`.

    Returns (raw_bytes, compressed_bytes, elapsed_ms).
    """
    if codec not in SUPPORTED_CODECS:
        raise ValueError(f"Unsupported compression codec: {codec!r} (expected one of {SUPPORTED_CODECS})")

    images_dir = Path(images_dir)
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = _dir_size_bytes(images_dir)

    comp_cmd = (
        ["zstd", "-1", "-T0", "-q", "-f", "-o", str(archive_path)]
        if codec == "zstd-1"
        else ["lz4", "-1", "-q", "-f", "-", str(archive_path)]
    )

    t0 = time.perf_counter()
    tar_proc = subprocess.Popen(
        ["tar", "-cf", "-", "-C", str(images_dir), "."],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    comp_proc = subprocess.Popen(
        comp_cmd,
        stdin=tar_proc.stdout,
        stderr=subprocess.PIPE,
    )
    assert tar_proc.stdout is not None
    tar_proc.stdout.close()

    _, comp_err = comp_proc.communicate()
    _, tar_err = tar_proc.communicate()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if tar_proc.returncode != 0:
        raise RuntimeError(f"tar failed during snapshot compression: {tar_err.decode(errors='replace')}")
    if comp_proc.returncode != 0:
        raise RuntimeError(f"{codec} failed during snapshot compression: {comp_err.decode(errors='replace')}")

    compressed_bytes = archive_path.stat().st_size
    return (raw_bytes, compressed_bytes, round(elapsed_ms, 2))


def decompress_images_archive(archive_path: Path, dest_dir: Path, codec: str = "zstd-1") -> float:
    """Stream-decompress `archive_path` into `dest_dir`. Returns elapsed_ms."""
    if codec not in SUPPORTED_CODECS:
        raise ValueError(f"Unsupported compression codec: {codec!r}")

    archive_path = Path(archive_path)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    decomp_cmd = (
        ["zstd", "-d", "-T0", "-q", "-c", str(archive_path)]
        if codec == "zstd-1"
        else ["lz4", "-d", "-q", "-c", str(archive_path)]
    )

    t0 = time.perf_counter()
    decomp_proc = subprocess.Popen(
        decomp_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    tar_proc = subprocess.Popen(
        ["tar", "-xf", "-", "-C", str(dest_dir)],
        stdin=decomp_proc.stdout,
        stderr=subprocess.PIPE,
    )
    assert decomp_proc.stdout is not None
    decomp_proc.stdout.close()

    _, tar_err = tar_proc.communicate()
    _, decomp_err = decomp_proc.communicate()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if decomp_proc.returncode != 0:
        raise RuntimeError(f"{codec} decompress failed: {decomp_err.decode(errors='replace')}")
    if tar_proc.returncode != 0:
        raise RuntimeError(f"tar extract failed: {tar_err.decode(errors='replace')}")

    return round(elapsed_ms, 2)


class SnapshotStore:
    """Manages Quick Resume slots, streaming compression, config, and LRU NVMe quota."""

    def __init__(
        self,
        root_dir: Path,
        max_quota_bytes: Optional[int] = None,
        config_path: Optional[Path] = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = config_path or (self.root_dir.parent / "config.json")
        self._config = self._load_or_init_config(max_quota_bytes)

    def _load_or_init_config(self, override_quota: Optional[int]) -> DaemonConfig:
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                cfg = DaemonConfig(
                    snapshot_dir=str(self.root_dir),
                    quota_bytes=int(raw.get("quota_bytes", DEFAULT_QUOTA_BYTES)),
                    compression=str(raw.get("compression", "zstd-1")),
                    developer_options_enabled=bool(raw.get("developer_options_enabled", False)),
                    last_benchmark=raw.get("last_benchmark"),
                )
                if override_quota is not None:
                    cfg.quota_bytes = override_quota
                return cfg
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                pass
        return DaemonConfig(
            snapshot_dir=str(self.root_dir),
            quota_bytes=override_quota if override_quota is not None else DEFAULT_QUOTA_BYTES,
        )

    @property
    def config(self) -> DaemonConfig:
        return self._config

    @property
    def max_quota_bytes(self) -> int:
        return self._config.quota_bytes

    def save_config(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(asdict(self._config), indent=2), encoding="utf-8")

    def update_config(
        self,
        quota_bytes: Optional[int] = None,
        compression: Optional[str] = None,
        developer_options_enabled: Optional[bool] = None,
        last_benchmark: Optional[DiskBenchmarkResult] = None,
    ) -> DaemonConfig:
        if quota_bytes is not None:
            drive = inspect_storage(self.root_dir, existing_snapshot_usage_bytes=self.total_usage_bytes())
            self._config.quota_bytes = clamp_quota_bytes(quota_bytes, drive)
        if compression is not None:
            if compression not in SUPPORTED_CODECS:
                raise ValueError(f"Unsupported compression codec: {compression}")
            self._config.compression = compression
        if developer_options_enabled is not None:
            self._config.developer_options_enabled = bool(developer_options_enabled)
        if last_benchmark is not None:
            self._config.last_benchmark = asdict(last_benchmark)
        self.save_config()
        return self._config

    def _meta_path(self, slot_id: str) -> Path:
        return self.root_dir / slot_id / "slot.json"

    def _parse_slot(self, data: dict) -> SnapshotSlot:
        timings_raw = data.get("timings") or {}
        timings = StageTimingsMs(**{k: float(v) for k, v in timings_raw.items() if k in StageTimingsMs.__dataclass_fields__})
        return SnapshotSlot(
            slot_id=str(data["slot_id"]),
            app_id=str(data["app_id"]),
            title=str(data["title"]),
            pid=int(data["pid"]),
            created_at_wall=float(data["created_at_wall"]),
            suspended_at_monotonic=float(data["suspended_at_monotonic"]),
            size_bytes=int(data["size_bytes"]),
            raw_bytes=int(data.get("raw_bytes", data["size_bytes"])),
            compression=str(data.get("compression", "zstd-1")),
            images_dir=str(data["images_dir"]),
            archive_path=data.get("archive_path"),
            wayland_inode=data.get("wayland_inode"),
            game_on_microsd=bool(data.get("game_on_microsd", False)),
            vram_evicted_bytes=int(data.get("vram_evicted_bytes", 0)),
            timings=timings,
        )

    def list_slots(self) -> List[SnapshotSlot]:
        slots: List[SnapshotSlot] = []
        for meta in sorted(self.root_dir.glob("*/slot.json")):
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
                slots.append(self._parse_slot(data))
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
        return sorted(slots, key=lambda s: s.created_at_wall, reverse=True)

    def total_usage_bytes(self) -> int:
        return sum(s.size_bytes for s in self.list_slots())

    def register_slot(
        self,
        slot_id: str,
        app_id: str,
        title: str,
        pid: int,
        size_bytes: int,
        compression: Optional[str] = None,
        raw_bytes: Optional[int] = None,
        archive_path: Optional[str] = None,
        wayland_inode: Optional[int] = None,
        game_on_microsd: bool = False,
        vram_evicted_bytes: int = 0,
        timings: Optional[StageTimingsMs] = None,
    ) -> SnapshotSlot:
        slot_dir = self.root_dir / slot_id
        images_dir = slot_dir / "criu_images"
        images_dir.mkdir(parents=True, exist_ok=True)

        slot = SnapshotSlot(
            slot_id=slot_id,
            app_id=app_id,
            title=title,
            pid=pid,
            created_at_wall=time.time(),
            suspended_at_monotonic=time.monotonic(),
            size_bytes=size_bytes,
            raw_bytes=raw_bytes if raw_bytes is not None else size_bytes,
            compression=compression or self._config.compression,
            images_dir=str(images_dir),
            archive_path=archive_path,
            wayland_inode=wayland_inode,
            game_on_microsd=game_on_microsd,
            vram_evicted_bytes=vram_evicted_bytes,
            timings=timings or StageTimingsMs(),
        )
        self.save_slot(slot)
        return slot

    def save_slot(self, slot: SnapshotSlot) -> None:
        meta_path = self._meta_path(slot.slot_id)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(asdict(slot), indent=2), encoding="utf-8")

    def compress_slot(self, slot_id: str, remove_raw_images: bool = True) -> SnapshotSlot:
        """Stream-compress a slot's CRIU images directory and enforce NVMe quota."""
        slot = self.get_slot(slot_id)
        if slot is None:
            raise KeyError(f"Unknown snapshot slot: {slot_id}")

        ext = "tar.zst" if slot.compression == "zstd-1" else "tar.lz4"
        archive_path = self.root_dir / slot_id / f"checkpoint.{ext}"
        images_dir = Path(slot.images_dir)

        raw_bytes, compressed_bytes, elapsed_ms = compress_images_dir(
            images_dir=images_dir,
            archive_path=archive_path,
            codec=slot.compression,
        )
        if remove_raw_images and images_dir.exists():
            shutil.rmtree(images_dir)

        slot.raw_bytes = raw_bytes
        slot.size_bytes = compressed_bytes
        slot.archive_path = str(archive_path)
        slot.timings.compress_ms = elapsed_ms
        slot.timings.total_suspend_ms = round(
            slot.timings.freeze_ms + slot.timings.criu_dump_ms + slot.timings.compress_ms, 2
        )
        self.save_slot(slot)
        self.enforce_quota(incoming_bytes=0, protect_slot_id=slot_id)
        return slot

    def decompress_slot(self, slot_id: str) -> SnapshotSlot:
        """Stream-decompress a slot's archive back into its CRIU images directory."""
        slot = self.get_slot(slot_id)
        if slot is None:
            raise KeyError(f"Unknown snapshot slot: {slot_id}")
        if not slot.archive_path or not Path(slot.archive_path).exists():
            return slot

        images_dir = Path(slot.images_dir)
        if images_dir.exists():
            shutil.rmtree(images_dir)

        elapsed_ms = decompress_images_archive(
            archive_path=Path(slot.archive_path),
            dest_dir=images_dir,
            codec=slot.compression,
        )
        slot.timings.decompress_ms = elapsed_ms
        self.save_slot(slot)
        return slot

    def discard_slot(self, slot_id: str) -> bool:
        slot_dir = self.root_dir / slot_id
        if not slot_dir.exists():
            return False
        shutil.rmtree(slot_dir)
        return True

    def enforce_quota(self, incoming_bytes: int = 0, protect_slot_id: Optional[str] = None) -> List[str]:
        """Evict oldest slots until total_usage_bytes + incoming_bytes <= max_quota_bytes."""
        evicted: List[str] = []
        slots_oldest_first = list(reversed(self.list_slots()))
        current_usage = sum(s.size_bytes for s in slots_oldest_first)

        for slot in slots_oldest_first:
            if current_usage + incoming_bytes <= self.max_quota_bytes:
                break
            if protect_slot_id and slot.slot_id == protect_slot_id:
                continue
            if self.discard_slot(slot.slot_id):
                evicted.append(slot.slot_id)
                current_usage -= slot.size_bytes

        return evicted

    def get_slot(self, slot_id: str) -> Optional[SnapshotSlot]:
        for slot in self.list_slots():
            if slot.slot_id == slot_id:
                return slot
        return None
