"""High-level Quick Resume lifecycle orchestrator (AntiCheat -> Freeze -> CRIU -> Compress -> Restore -> Thaw)."""

from __future__ import annotations

import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from .anticheat_guard import AntiCheatGuard, GuardrailVerdict
from .criu_controller import (
    build_criu_dump_cmd,
    build_criu_restore_cmd,
    compute_restore_clock_offset,
)
from .ipc_client import IpcStatus, LayerIpcClient, LifecycleState, resolve_socket_path
from .snapshot_store import SnapshotSlot, SnapshotStore, StageTimingsMs
from .storage_manager import inspect_storage
from .vram_monitor import query_system_memory
from .wayland_proxy import (
    GameProxyBundle,
    WaylandSocketProxy,
    find_connected_unix_stream_inodes,
    find_tree_connected_unix_stream_inodes,
)
from .x11_window import find_windows_for_pid, hide_windows, show_windows


@dataclass(frozen=True)
class OperationResult:
    ok: bool
    message: str
    slot: Optional[SnapshotSlot] = None
    guardrail: Optional[GuardrailVerdict] = None
    diagnostics: Optional[Dict[str, Any]] = None


class QuickResumeOrchestrator:
    """Coordinates all daemon subsystems for safe, timed game suspension and resumption."""

    def __init__(
        self,
        store: SnapshotStore,
        guard: Optional[AntiCheatGuard] = None,
    ) -> None:
        self.store = store
        self.guard = guard or AntiCheatGuard()

    def suspend_game(
        self,
        pid: int,
        app_id: str,
        title: str,
        game_dir: Optional[Path] = None,
        socket_path: Optional[str] = None,
        wayland_proxy: Optional[WaylandSocketProxy] = None,
        proxy_bundle: Optional[GameProxyBundle] = None,
        display: str = ":0",
        compress: bool = True,
        dry_run: bool = False,
    ) -> OperationResult:
        # 1. Mandatory Anti-Cheat Safety Guardrail
        verdict = self.guard.evaluate(game_dir=game_dir, app_id=app_id)
        if not verdict.allowed:
            return OperationResult(
                ok=False,
                message=f"Blocked by Anti-Cheat Guardrail: {verdict.reason}",
                guardrail=verdict,
            )

        # 2. Check whether game install lives on MicroSD vs internal NVMe
        game_on_microsd = False
        if game_dir is not None and game_dir.exists():
            game_drive = inspect_storage(game_dir)
            game_on_microsd = game_drive.is_microsd

        # 3. Query dynamic memory telemetry
        mem_snap = query_system_memory()

        slot_id = f"app_{app_id}_{int(time.time())}"
        slot = self.store.register_slot(
            slot_id=slot_id,
            app_id=app_id,
            title=title,
            pid=pid,
            size_bytes=0,
            game_on_microsd=game_on_microsd,
        )
        images_dir = Path(slot.images_dir)
        empty_plugins_dir = images_dir.parent / "empty_plugins"
        empty_plugins_dir.mkdir(parents=True, exist_ok=True)

        timings = StageTimingsMs()

        if dry_run:
            return OperationResult(
                ok=True,
                message="Dry-run pre-flight passed",
                slot=slot,
                guardrail=verdict,
                diagnostics={
                    "memory": asdict(mem_snap),
                    "game_on_microsd": game_on_microsd,
                    "snapshot_dir": str(self.store.root_dir),
                },
            )

        # 4. Freeze GPU/VRAM via VK_LAYER_STEAM_QUICK_RESUME
        win_ids = find_windows_for_pid(pid, display=display)
        client = LayerIpcClient(resolve_socket_path(pid=pid, explicit_path=socket_path))
        t0 = time.perf_counter()
        fr = client.freeze()
        timings.freeze_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if fr.status != IpcStatus.OK or fr.layer_status is None or fr.layer_status.open_drm_fds != 0:
            client.abort_freeze()
            self.store.discard_slot(slot_id)
            return OperationResult(
                ok=False,
                message=f"Vulkan layer FREEZE failed: {fr.status.name}",
                guardrail=verdict,
                diagnostics={"freeze_status": fr.status.name, "layer_status": asdict(fr.layer_status) if fr.layer_status else None},
            )

        slot.vram_evicted_bytes = fr.layer_status.evicted_host_bytes
        if win_ids:
            hide_windows(win_ids, display=display)

        # 5. Externalize connected Unix stream socket(s) and pause proxy / bundle
        if proxy_bundle is not None:
            proxy_bundle.pause_all()
            time.sleep(0.05)
            proxied_inodes = set(proxy_bundle.get_all_proxied_client_inodes())
            tree_inodes = set(find_tree_connected_unix_stream_inodes(pid))
            wl_inodes = sorted(proxied_inodes | tree_inodes)
        else:
            wl_inodes = find_connected_unix_stream_inodes(pid)
            if wayland_proxy is not None:
                wayland_proxy.pause_for_checkpoint()
                time.sleep(0.05)

        extra_dump_args = []
        if wl_inodes:
            slot.wayland_inode = wl_inodes[0]
            for ino in wl_inodes:
                extra_dump_args.extend(["--external", f"unix[{ino}]"])

        slot.suspended_at_monotonic = time.monotonic()

        # 6. Run `criu dump` inside the target mount namespace (amdgpu_plugin disabled)
        criu_cmd = [
            "nsenter",
            f"--mount=/proc/{pid}/ns/mnt",
            "--",
            *build_criu_dump_cmd(
                pid=pid,
                images_dir=images_dir,
                empty_plugins_dir=empty_plugins_dir,
                extra_args=extra_dump_args,
            ),
        ]
        t1 = time.perf_counter()
        dump_proc = subprocess.run(criu_cmd, capture_output=True, text=True)
        timings.criu_dump_ms = round((time.perf_counter() - t1) * 1000.0, 2)

        if dump_proc.returncode != 0:
            if proxy_bundle is not None:
                proxy_bundle.resume_all()
            elif wayland_proxy is not None:
                wayland_proxy.resume_after_restore()
            client.thaw()
            if win_ids:
                show_windows(win_ids, display=display)
            self.store.discard_slot(slot_id)
            return OperationResult(
                ok=False,
                message=f"criu dump failed (rc={dump_proc.returncode})",
                guardrail=verdict,
                diagnostics={"stderr": dump_proc.stderr[-1000:]},
            )

        slot.timings = timings
        self.store.save_slot(slot)

        # 7. Stream-compress snapshot to NVMe and enforce quota
        if compress:
            slot = self.store.compress_slot(slot_id, remove_raw_images=True)
        else:
            slot.timings.total_suspend_ms = round(timings.freeze_ms + timings.criu_dump_ms, 2)
            self.store.save_slot(slot)

        return OperationResult(
            ok=True,
            message=f"Suspended {title} ({slot.size_bytes} bytes on disk, ratio {slot.compression_ratio}x)",
            slot=slot,
            guardrail=verdict,
            diagnostics={"timings_ms": asdict(slot.timings)},
        )

    def resume_slot(
        self,
        slot_id: str,
        socket_path: Optional[str] = None,
        wayland_proxy: Optional[WaylandSocketProxy] = None,
        proxy_bundle: Optional[GameProxyBundle] = None,
        display: str = ":0",
    ) -> OperationResult:
        slot = self.store.get_slot(slot_id)
        if slot is None:
            return OperationResult(ok=False, message=f"Snapshot slot not found: {slot_id}")

        # 1. Stream-decompress snapshot archive if compressed
        slot = self.store.decompress_slot(slot_id)
        images_dir = Path(slot.images_dir)
        empty_plugins_dir = images_dir.parent / "empty_plugins"
        empty_plugins_dir.mkdir(parents=True, exist_ok=True)

        # 2. Arm proxy reconnect / exact --inherit-fd and compute CLONE_NEWTIME clock offset
        inherit_socks = {}
        extra_restore_args = []
        pass_fds = []
        if proxy_bundle is not None:
            inherit_socks, extra_restore_args, pass_fds = proxy_bundle.prepare_restore_inherit_fds()
        elif wayland_proxy is not None:
            wayland_proxy.arm_restore_reconnect()

        clock_offset = compute_restore_clock_offset(slot.suspended_at_monotonic)
        restore_cmd = build_criu_restore_cmd(
            images_dir=images_dir,
            clock_offset=clock_offset,
            empty_plugins_dir=empty_plugins_dir,
            extra_args=extra_restore_args,
        )

        wrapped_restore = [
            "unshare",
            "--mount",
            "--propagation",
            "slave",
            "--",
            "bash",
            "-c",
            'umount -l /sys/kernel/tracing 2>/dev/null || true; exec "$@"',
            "_",
            *restore_cmd,
        ]

        t0 = time.perf_counter()
        try:
            restore_proc = subprocess.run(wrapped_restore, capture_output=True, text=True, pass_fds=pass_fds)
        finally:
            for s in inherit_socks.values():
                try:
                    s.close()
                except OSError:
                    pass
        slot.timings.criu_restore_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if restore_proc.returncode != 0:
            return OperationResult(
                ok=False,
                message=f"criu restore failed (rc={restore_proc.returncode})",
                slot=slot,
                diagnostics={"stderr": restore_proc.stderr[-1000:]},
            )

        if proxy_bundle is not None:
            proxy_bundle.resume_all()
            time.sleep(0.05)
        elif wayland_proxy is not None:
            wayland_proxy.resume_after_restore()
            time.sleep(0.05)

        # 3. Send THAW to VK_LAYER_STEAM_QUICK_RESUME to rebuild GPU state & upload VRAM
        client = LayerIpcClient(resolve_socket_path(pid=slot.pid, explicit_path=socket_path))
        t1 = time.perf_counter()
        th = client.thaw()
        slot.timings.thaw_ms = round((time.perf_counter() - t1) * 1000.0, 2)
        slot.timings.total_resume_ms = round(
            slot.timings.decompress_ms + slot.timings.criu_restore_ms + slot.timings.thaw_ms, 2
        )
        self.store.save_slot(slot)

        if th.status != IpcStatus.OK or th.layer_status is None or th.layer_status.lifecycle_state != LifecycleState.RUNNING:
            return OperationResult(
                ok=False,
                message=f"Vulkan layer THAW failed: {th.status.name}",
                slot=slot,
                diagnostics={"timings_ms": asdict(slot.timings)},
            )

        win_ids = find_windows_for_pid(slot.pid, display=display)
        if win_ids:
            show_windows(win_ids, display=display)

        return OperationResult(
            ok=True,
            message=f"Resumed {slot.title} in {slot.timings.total_resume_ms:.1f} ms",
            slot=slot,
            diagnostics={"timings_ms": asdict(slot.timings), "layer_status": asdict(th.layer_status)},
        )
