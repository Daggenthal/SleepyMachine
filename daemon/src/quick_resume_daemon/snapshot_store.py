"""NVMe snapshot slot metadata, direct high-speed Zstd/LZ4/raw compression, quota & config store."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .storage_manager import (
    GIB,
    DiskBenchmarkResult,
    clamp_quota_bytes,
    inspect_storage,
)

DEFAULT_QUOTA_BYTES = 40 * GIB  # 40 GiB default NVMe cap
SUPPORTED_CODECS = ("zstd-fast", "zstd-1", "lz4", "none")
DIRECT_COMPRESS_THRESHOLD_BYTES = 2 * 1024 * 1024  # Compress >=2 MiB files directly (skips tar pipe bottleneck!)


def read_boot_id() -> str:
    """Return the Linux kernel's unique per-boot UUID (changes on every reboot)."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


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
    boot_id: str = ""
    suspended_at_boottime: float = 0.0
    cold_boot_capable: bool = False
    thumbnail_path: Optional[str] = None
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
    compression: str = "zstd-fast"
    developer_options_enabled: bool = False
    background_compression: bool = True
    auto_suspend_on_switch: bool = True
    auto_lru_eviction: bool = True
    auto_suspend_on_power_event: bool = True
    critical_battery_pct: int = 5
    controller_quick_suspend: bool = False
    verbose_logging: bool = False
    live_logging: bool = False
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


def _direct_compress_cmd(codec: str, src: Path, dst: Path) -> List[str]:
    if codec == "zstd-fast":
        return ["zstd", "--fast=3", "-T0", "-q", "-f", str(src), "-o", str(dst)]
    if codec == "zstd-1":
        return ["zstd", "-1", "-T0", "-q", "-f", str(src), "-o", str(dst)]
    if codec == "lz4":
        return ["lz4", "-1", "-q", "-f", str(src), str(dst)]
    raise ValueError(f"Unsupported direct codec: {codec!r}")


def _direct_decompress_cmd(codec: str, src: Path, dst: Path) -> List[str]:
    if codec in ("zstd-fast", "zstd-1"):
        return ["zstd", "-d", "-T0", "-q", "-f", str(src), "-o", str(dst)]
    if codec == "lz4":
        return ["lz4", "-d", "-q", "-f", str(src), str(dst)]
    raise ValueError(f"Unsupported direct codec: {codec!r}")


def _run_cancellable(
    cmd: List[str],
    cancel_event: Optional[threading.Event] = None,
    low_priority: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    preexec = None
    if low_priority:
        def _renice() -> None:
            try:
                os.nice(10)
            except OSError:
                pass
        preexec = _renice

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        preexec_fn=preexec,
    )
    if cancel_event is None:
        _, err = proc.communicate()
        return subprocess.CompletedProcess(cmd, proc.returncode, b"", err)

    while proc.poll() is None:
        if cancel_event.is_set():
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError):
                    pass
            raise InterruptedError("Background compression cancelled for immediate resume")
        time.sleep(0.02)
    _, err = proc.communicate()
    return subprocess.CompletedProcess(cmd, proc.returncode, b"", err)


def compress_images_dir_fast(
    images_dir: Path,
    bundle_dir: Path,
    codec: str = "zstd-fast",
    cancel_event: Optional[threading.Event] = None,
    low_priority: bool = False,
) -> tuple[int, int, float]:
    """Direct per-file high-speed compression (bypasses single-threaded `tar | pipe` bottleneck).

    Large files (`>= 2 MiB`, such as CRIU `pages-*.img`) are compressed directly by `zstd -T0`
    or `lz4 -1` (~2x faster compression & ~1.9x faster decompression than `tar | zstd`).
    Small metadata files are bundled in an uncompressed `meta.tar`.
    Returns `(raw_bytes, compressed_bytes, elapsed_ms)`.
    """
    if codec not in SUPPORTED_CODECS:
        raise ValueError(f"Unsupported compression codec: {codec!r} (expected one of {SUPPORTED_CODECS})")

    images_dir = Path(images_dir)
    bundle_dir = Path(bundle_dir)
    raw_bytes = _dir_size_bytes(images_dir)

    if codec == "none":
        return (raw_bytes, raw_bytes, 0.0)

    tmp_dir = bundle_dir.parent / f".{bundle_dir.name}.part.{os.getpid()}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    ext = "lz4" if codec == "lz4" else "zst"
    large_files: List[Dict[str, str]] = []
    small_rel_paths: List[str] = []

    t0 = time.perf_counter()
    try:
        for p in sorted(images_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(images_dir).as_posix()
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            if sz >= DIRECT_COMPRESS_THRESHOLD_BYTES:
                out_name = f"blob_{len(large_files)}.{ext}"
                large_files.append({"rel": rel, "blob": out_name})
            else:
                small_rel_paths.append(rel)

        # Compress large files directly (no tar pipe copy!)
        for item in large_files:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Background compression cancelled")
            src_p = images_dir / item["rel"]
            dst_p = tmp_dir / item["blob"]
            res = _run_cancellable(
                _direct_compress_cmd(codec, src_p, dst_p),
                cancel_event=cancel_event,
                low_priority=low_priority,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"{codec} direct compress failed on {item['rel']}: {res.stderr.decode(errors='replace')}"
                )

        # Bundle tiny metadata files into an uncompressed meta.tar (<5 ms)
        has_meta_tar = False
        if small_rel_paths:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Background compression cancelled")
            list_file = tmp_dir / "_meta_list.txt"
            list_file.write_text("\n".join(small_rel_paths) + "\n", encoding="utf-8")
            meta_tar = tmp_dir / "meta.tar"
            res_tar = _run_cancellable(
                ["tar", "-cf", str(meta_tar), "-C", str(images_dir), "-T", str(list_file)],
                cancel_event=cancel_event,
                low_priority=low_priority,
            )
            list_file.unlink(missing_ok=True)
            if res_tar.returncode != 0:
                raise RuntimeError(f"meta.tar failed: {res_tar.stderr.decode(errors='replace')}")
            has_meta_tar = True

        manifest = {
            "format": "direct_v1",
            "codec": codec,
            "large_files": large_files,
            "has_meta_tar": has_meta_tar,
        }
        (tmp_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Background compression cancelled")

        if bundle_dir.exists():
            shutil.rmtree(bundle_dir, ignore_errors=True)
        tmp_dir.rename(bundle_dir)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        compressed_bytes = _dir_size_bytes(bundle_dir)
        return (raw_bytes, compressed_bytes, round(elapsed_ms, 2))
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def decompress_images_bundle(bundle_dir: Path, dest_dir: Path) -> float:
    """Decompress a `direct_v1` bundle back into `dest_dir` with parallel large-file decode."""
    bundle_dir = Path(bundle_dir)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    codec = str(manifest.get("codec", "zstd-fast"))
    large_files: List[Dict[str, str]] = list(manifest.get("large_files") or [])
    has_meta_tar = bool(manifest.get("has_meta_tar", False))

    t0 = time.perf_counter()

    def _decode_one(item: Dict[str, str]) -> None:
        src_p = bundle_dir / item["blob"]
        dst_p = dest_dir / item["rel"]
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            _direct_decompress_cmd(codec, src_p, dst_p),
            capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"{codec} direct decompress failed on {item['rel']}: {res.stderr.decode(errors='replace')}"
            )

    def _extract_meta() -> None:
        if has_meta_tar and (bundle_dir / "meta.tar").is_file():
            res_tar = subprocess.run(
                ["tar", "-xf", str(bundle_dir / "meta.tar"), "-C", str(dest_dir)],
                capture_output=True,
            )
            if res_tar.returncode != 0:
                raise RuntimeError(f"meta.tar extract failed: {res_tar.stderr.decode(errors='replace')}")

    total_jobs = len(large_files) + (1 if (has_meta_tar and (bundle_dir / "meta.tar").is_file()) else 0)
    if total_jobs > 1:
        with ThreadPoolExecutor(max_workers=min(4, total_jobs)) as pool:
            futs = [pool.submit(_decode_one, it) for it in large_files]
            if has_meta_tar and (bundle_dir / "meta.tar").is_file():
                futs.append(pool.submit(_extract_meta))
            for f in futs:
                f.result()
    else:
        for it in large_files:
            _decode_one(it)
        _extract_meta()

    return round((time.perf_counter() - t0) * 1000.0, 2)


def compress_images_dir(images_dir: Path, archive_path: Path, codec: str = "zstd-1") -> tuple[int, int, float]:
    """Stream-compress `images_dir` into `archive_path` using native `zstd` or `lz4`.

    Returns (raw_bytes, compressed_bytes, elapsed_ms).
    """
    if codec not in SUPPORTED_CODECS:
        raise ValueError(f"Unsupported compression codec: {codec!r} (expected one of {SUPPORTED_CODECS})")

    images_dir = Path(images_dir)
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = _dir_size_bytes(images_dir)

    if codec == "none":
        t0 = time.perf_counter()
        res = subprocess.run(["tar", "-cf", str(archive_path), "-C", str(images_dir), "."], capture_output=True)
        if res.returncode != 0:
            raise RuntimeError(f"tar failed: {res.stderr.decode(errors='replace')}")
        return (raw_bytes, archive_path.stat().st_size, round((time.perf_counter() - t0) * 1000.0, 2))

    if codec == "zstd-fast":
        comp_cmd = ["zstd", "--fast=3", "-T0", "-q", "-f", "-o", str(archive_path)]
    elif codec == "zstd-1":
        comp_cmd = ["zstd", "-1", "-T0", "-q", "-f", "-o", str(archive_path)]
    else:
        comp_cmd = ["lz4", "-1", "-q", "-f", "-", str(archive_path)]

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

    if archive_path.is_dir() and (archive_path / "manifest.json").is_file():
        return decompress_images_bundle(archive_path, dest_dir)

    if codec == "none":
        t0 = time.perf_counter()
        res = subprocess.run(["tar", "-xf", str(archive_path), "-C", str(dest_dir)], capture_output=True)
        if res.returncode != 0:
            raise RuntimeError(f"tar extract failed: {res.stderr.decode(errors='replace')}")
        return round((time.perf_counter() - t0) * 1000.0, 2)

    decomp_cmd = (
        ["zstd", "-d", "-T0", "-q", "-c", str(archive_path)]
        if codec in ("zstd-fast", "zstd-1")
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
                comp = str(raw.get("compression", "zstd-fast"))
                if comp not in SUPPORTED_CODECS:
                    comp = "zstd-fast"
                cfg = DaemonConfig(
                    snapshot_dir=str(self.root_dir),
                    quota_bytes=int(raw.get("quota_bytes", DEFAULT_QUOTA_BYTES)),
                    compression=comp,
                    developer_options_enabled=bool(raw.get("developer_options_enabled", False)),
                    background_compression=bool(raw.get("background_compression", True)),
                    auto_suspend_on_switch=bool(raw.get("auto_suspend_on_switch", True)),
                    auto_lru_eviction=bool(raw.get("auto_lru_eviction", True)),
                    auto_suspend_on_power_event=bool(raw.get("auto_suspend_on_power_event", True)),
                    critical_battery_pct=max(2, min(25, int(raw.get("critical_battery_pct", 5)))),
                    controller_quick_suspend=bool(raw.get("controller_quick_suspend", False)),
                    verbose_logging=bool(raw.get("verbose_logging", False)),
                    live_logging=bool(raw.get("live_logging", False)),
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
        background_compression: Optional[bool] = None,
        auto_suspend_on_switch: Optional[bool] = None,
        auto_lru_eviction: Optional[bool] = None,
        auto_suspend_on_power_event: Optional[bool] = None,
        critical_battery_pct: Optional[int] = None,
        controller_quick_suspend: Optional[bool] = None,
        verbose_logging: Optional[bool] = None,
        live_logging: Optional[bool] = None,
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
        if background_compression is not None:
            self._config.background_compression = bool(background_compression)
        if auto_suspend_on_switch is not None:
            self._config.auto_suspend_on_switch = bool(auto_suspend_on_switch)
        if auto_lru_eviction is not None:
            self._config.auto_lru_eviction = bool(auto_lru_eviction)
        if auto_suspend_on_power_event is not None:
            self._config.auto_suspend_on_power_event = bool(auto_suspend_on_power_event)
        if critical_battery_pct is not None:
            self._config.critical_battery_pct = max(2, min(25, int(critical_battery_pct)))
        if controller_quick_suspend is not None:
            self._config.controller_quick_suspend = bool(controller_quick_suspend)
        if verbose_logging is not None:
            self._config.verbose_logging = bool(verbose_logging)
        if live_logging is not None:
            self._config.live_logging = bool(live_logging)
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
            boot_id=str(data.get("boot_id", "")),
            suspended_at_boottime=float(data.get("suspended_at_boottime", 0.0) or 0.0),
            cold_boot_capable=bool(data.get("cold_boot_capable", False)),
            thumbnail_path=data.get("thumbnail_path"),
            timings=timings,
        )

    def list_slots(self) -> List[SnapshotSlot]:
        slots: List[SnapshotSlot] = []
        for meta in sorted(self.root_dir.glob("*/slot.json")):
            if meta.parent.name.startswith("."):
                continue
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
        thumbnail_path: Optional[str] = None,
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
            boot_id=read_boot_id(),
            thumbnail_path=thumbnail_path,
            timings=timings or StageTimingsMs(),
        )
        self.save_slot(slot)
        return slot

    def save_slot(self, slot: SnapshotSlot) -> None:
        meta_path = self._meta_path(slot.slot_id)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(asdict(slot), indent=2), encoding="utf-8")

    def compress_slot(
        self,
        slot_id: str,
        remove_raw_images: bool = True,
        cancel_event: Optional[threading.Event] = None,
        low_priority: bool = False,
    ) -> SnapshotSlot:
        """Compress a slot's CRIU images directory using direct per-file compression and enforce quota."""
        slot = self.get_slot(slot_id)
        if slot is None:
            raise KeyError(f"Unknown snapshot slot: {slot_id}")

        images_dir = Path(slot.images_dir)
        if slot.compression == "none":
            raw_bytes = _dir_size_bytes(images_dir)
            slot.raw_bytes = raw_bytes
            slot.size_bytes = raw_bytes
            slot.archive_path = None
            slot.timings.compress_ms = 0.0
            slot.timings.total_suspend_ms = round(
                slot.timings.freeze_ms + slot.timings.criu_dump_ms, 2
            )
            self.save_slot(slot)
            self.enforce_quota(incoming_bytes=0, protect_slot_id=slot_id)
            return slot

        bundle_dir = self.root_dir / slot_id / "checkpoint.bundle"
        raw_bytes, compressed_bytes, elapsed_ms = compress_images_dir_fast(
            images_dir=images_dir,
            bundle_dir=bundle_dir,
            codec=slot.compression,
            cancel_event=cancel_event,
            low_priority=low_priority,
        )
        if remove_raw_images and images_dir.exists():
            shutil.rmtree(images_dir, ignore_errors=True)

        slot.raw_bytes = raw_bytes
        slot.size_bytes = compressed_bytes
        slot.archive_path = str(bundle_dir)
        slot.timings.compress_ms = elapsed_ms
        slot.timings.total_suspend_ms = round(
            slot.timings.freeze_ms + slot.timings.criu_dump_ms + slot.timings.compress_ms, 2
        )
        self.save_slot(slot)
        self.enforce_quota(incoming_bytes=0, protect_slot_id=slot_id)
        return slot

    def decompress_slot(self, slot_id: str) -> SnapshotSlot:
        """Decompress a slot's archive back into its CRIU images directory (0 ms if raw images still intact)."""
        slot = self.get_slot(slot_id)
        if slot is None:
            raise KeyError(f"Unknown snapshot slot: {slot_id}")

        images_dir = Path(slot.images_dir)
        # Zero-wait fast path: raw CRIU images still intact (e.g. `none` codec or resumed before bg compression finished!)
        if images_dir.is_dir() and (images_dir / "inventory.img").is_file():
            slot.timings.decompress_ms = 0.0
            self.save_slot(slot)
            return slot

        if not slot.archive_path or not Path(slot.archive_path).exists():
            return slot

        if images_dir.exists():
            shutil.rmtree(images_dir)

        arch = Path(slot.archive_path)
        if arch.is_dir() and (arch / "manifest.json").is_file():
            elapsed_ms = decompress_images_bundle(bundle_dir=arch, dest_dir=images_dir)
        else:
            elapsed_ms = decompress_images_archive(
                archive_path=arch,
                dest_dir=images_dir,
                codec=slot.compression,
            )
        slot.timings.decompress_ms = elapsed_ms
        self.save_slot(slot)
        return slot

    def discard_slot(self, slot_id: str, background: bool = False) -> bool:
        slot_dir = self.root_dir / slot_id
        if not slot_dir.exists():
            return False
        if background:
            trash_dir = self.root_dir / f".trash-{slot_id}-{int(time.time() * 1000)}"
            try:
                slot_dir.rename(trash_dir)
                threading.Thread(
                    target=shutil.rmtree,
                    args=(trash_dir,),
                    kwargs={"ignore_errors": True},
                    name=f"TrashSlot-{slot_id[:16]}",
                    daemon=True,
                ).start()
                return True
            except OSError:
                pass
        shutil.rmtree(slot_dir, ignore_errors=True)
        return True

    def check_quota_for_incoming(
        self,
        incoming_bytes: int = 0,
        exclude_slot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return quota headroom and the oldest LRU slot(s) that would need eviction."""
        slots_oldest_first = list(reversed(self.list_slots()))
        current_usage = sum(s.size_bytes for s in slots_oldest_first)
        quota = self.max_quota_bytes
        overflow = max(0, (current_usage + max(0, int(incoming_bytes))) - quota)
        evict_candidates: List[Dict[str, Any]] = []
        if overflow > 0:
            freed = 0
            for slot in slots_oldest_first:
                if exclude_slot_id and slot.slot_id == exclude_slot_id:
                    continue
                evict_candidates.append(
                    {
                        "slot_id": slot.slot_id,
                        "app_id": slot.app_id,
                        "title": slot.title,
                        "size_bytes": slot.size_bytes,
                        "created_at_wall": slot.created_at_wall,
                    }
                )
                freed += slot.size_bytes
                if freed >= overflow:
                    break
        return {
            "within_quota": overflow == 0,
            "used_bytes": current_usage,
            "quota_bytes": quota,
            "incoming_bytes": max(0, int(incoming_bytes)),
            "overflow_bytes": overflow,
            "auto_lru_eviction": bool(self._config.auto_lru_eviction),
            "evictable_slots": evict_candidates,
        }

    def enforce_quota(
        self,
        incoming_bytes: int = 0,
        protect_slot_id: Optional[str] = None,
        force: bool = False,
    ) -> List[str]:
        """Evict oldest slots until total_usage_bytes + incoming_bytes <= max_quota_bytes.

        Respects `config.auto_lru_eviction` unless `force=True`.
        """
        if not force and not self._config.auto_lru_eviction:
            return []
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
