#!/usr/bin/env python3
"""End-to-end Full CRIU Close-and-Reopen test on Stardew Valley (Linux Native + Mesa Zink).

Verifies the complete SteamOS Quick Resume user experience on a real game:
  1. Launches Stardew Valley inside a CRIU mount ns (/sys/kernel/tracing unmounted)
     with `GameProxyBundle` (X11 + Xauthority + PipeWire + D-Bus) and
     `VK_LAYER_STEAM_QUICK_RESUME`.
  2. Measures Pre-Suspend steady-state FPS (and captures optional before screenshot).
  3. Suspends to NVMe via `CriuGameSession.suspend_to_disk()`:
     - Evicts VRAM & closes all DRM render fds (`open_drm_fds == 0`)
     - Withdraws the game's X11 window from screen & taskbar
     - Runs `criu dump` (exiting the process completely -> 0 RAM, 0 VRAM!)
     - Compresses checkpoint with `zstd-1` to NVMe
     - Verifies Stardew Valley PID is genuinely GONE!
  4. Waits 3 seconds while Stardew Valley is completely closed on disk.
  5. Resumes from NVMe via `CriuGameSession.resume_from_disk()`:
     - Decompresses `zstd-1` archive
     - Runs `criu restore` with `CLONE_NEWTIME` + exact 1-to-1 `--inherit-fd`
     - Sends `THAW` to rebuild Vulkan/VRAM
     - Re-maps & raises the game window onto screen
  6. Measures Post-Resume steady-state FPS & parity % (and captures after screenshot).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.criu_session import CriuGameSession, PrivilegedCriuRunner, is_pid_alive  # noqa: E402
from quick_resume_daemon.ipc_client import LayerIpcClient  # noqa: E402
from quick_resume_daemon.snapshot_store import SnapshotStore  # noqa: E402


def _measure_fps(client: LayerIpcClient, duration_sec: float = 2.0) -> tuple[float, int]:
    st0 = client.get_status()
    assert st0.layer_status is not None
    t0 = time.perf_counter()
    c0 = st0.layer_status.present_count
    time.sleep(duration_sec)
    st1 = client.get_status()
    assert st1.layer_status is not None
    t1 = time.perf_counter()
    c1 = st1.layer_status.present_count
    frames = c1 - c0
    return frames / max(1e-6, t1 - t0), frames


def main() -> int:
    if os.geteuid() == 0:
        print(
            "Run this script as your normal user (deck), NOT with sudo! "
            "It keeps GameProxyBundle under your UID and invokes sqr_criu_helper.sh via sudo -n.",
            file=sys.stderr,
        )
        return 1

    runner = PrivilegedCriuRunner()
    if not runner.is_available():
        print(
            "Privileged CRIU helper is not authorized yet.\n"
            "Run once:  sudo ./scripts/enable_dev_sudoers.sh",
            file=sys.stderr,
        )
        return 2

    stardew_dir = Path.home() / ".local" / "share" / "Steam" / "steamapps" / "common" / "Stardew Valley"
    stardew_bin = stardew_dir / "Stardew Valley"
    if not stardew_bin.is_file():
        print(f"Stardew Valley not found at {stardew_bin}", file=sys.stderr)
        return 3

    run_dir = Path(f"/tmp/sqr-stardew-criu-{os.getpid()}")
    store = SnapshotStore(run_dir / "store")
    session = CriuGameSession(
        title="Stardew Valley",
        app_id="413150",
        cwd=stardew_dir,
        session_dir=run_dir / "session",
        runner=runner,
        log_fn=lambda m: print(f"  [session] {m}", flush=True),
    )

    try:
        print("[1/6] Launching Stardew Valley inside CRIU mount ns + GameProxyBundle + Zink...", flush=True)
        pid = session.launch([str(stardew_bin)], use_zink=True, wait_ipc_timeout=25.0)
        client = LayerIpcClient(session.ipc_socket, timeout_seconds=30.0)

        # Wait until title screen is smoothly rendering
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            st = client.get_status().layer_status
            if st and st.present_count >= 60:
                break
            time.sleep(0.1)

        fps_before, frames_before = _measure_fps(client, duration_sec=2.0)
        print(f"[2/6] Pre-Suspend steady-state: PID={pid}, FPS={fps_before:.1f} ({frames_before} frames / 2.0s)", flush=True)

        print("[3/6] Suspending Stardew Valley to NVMe (FREEZE -> hide window -> criu dump -> zstd-1)...", flush=True)
        susp = session.suspend_to_disk(store=store, codec="zstd-1")
        if not susp.ok:
            print(f"ERROR: Suspend failed: {susp.message}\n{susp.error_detail}", file=sys.stderr)
            return 4

        print(
            f"      SUSPEND OK!\n"
            f"        FREEZE (VRAM evict): {susp.timings.freeze_ms:.1f} ms ({susp.vram_evicted_bytes / 1048576:.1f} MiB)\n"
            f"        CRIU dump:           {susp.timings.criu_dump_ms:.1f} ms\n"
            f"        zstd-1 compress:     {susp.timings.compress_ms:.1f} ms "
            f"({susp.raw_bytes / 1048576:.1f} MiB -> {susp.compressed_bytes / 1048576:.1f} MiB, {susp.compression_ratio:.2f}x)\n"
            f"        Total suspend:       {susp.timings.total_suspend_ms:.1f} ms\n"
            f"        Process exited:      {susp.process_exited} (PID {pid} alive={is_pid_alive(pid)})",
            flush=True,
        )
        if not susp.process_exited:
            print("ERROR: Expected Stardew Valley process to exit after criu dump!", file=sys.stderr)
            return 5

        print("[4/6] Sleeping 3.0s while Stardew Valley is completely closed on disk (0 RAM / 0 VRAM)...", flush=True)
        time.sleep(3.0)

        print("[5/6] Resuming Stardew Valley from NVMe (zstd-1 decompress -> criu restore -> THAW -> show window)...", flush=True)
        res = session.resume_from_disk(store=store, cleanup_slot=False)
        dbg_dir = Path("/tmp/sqr-stardew-debug")
        dbg_dir.mkdir(parents=True, exist_ok=True)
        for p in (run_dir / "store").rglob("*.log"):
            shutil.copy2(p, dbg_dir / p.name)
        if not res.ok:
            print(f"ERROR: Resume failed: {res.message}\n{res.error_detail}", file=sys.stderr)
            return 6

        print(
            f"      RESUME OK! (Restored PID={res.pid})\n"
            f"        zstd-1 decompress:   {res.timings.decompress_ms:.1f} ms\n"
            f"        CRIU restore:        {res.timings.criu_restore_ms:.1f} ms\n"
            f"        Vulkan THAW:         {res.timings.thaw_ms:.1f} ms\n"
            f"        Total resume:        {res.timings.total_resume_ms:.1f} ms\n"
            f"        Time to 1st frame:   {res.first_frame_ms:.1f} ms",
            flush=True,
        )

        # Let swapchain settle 0.5s, then measure steady-state FPS
        time.sleep(0.5)
        fps_after, frames_after = _measure_fps(client, duration_sec=2.0)
        parity = (fps_after / fps_before * 100.0) if fps_before > 0 else 0.0
        print(
            f"[6/6] Post-Resume steady-state: FPS={fps_after:.1f} ({frames_after} frames / 2.0s, "
            f"parity={parity:.1f}% vs {fps_before:.1f} FPS)",
            flush=True,
        )
        if frames_after <= 10:
            # Diagnostic: inspect proxy stats + ss Recv-Q/Send-Q
            print(f"--- Proxy & socket diagnostic for host PID {res.pid} ---", flush=True)
            for pname, prx in session.bundle.proxies.items():
                chs = [(cid, ch.client_peer_inode, ch.bytes_c2u, ch.bytes_u2c, len(ch.buffered_from_upstream)) for cid, ch in prx._channels.items()]
                if chs:
                    print(f"  proxy {pname}: paused={prx._paused} channels(id,ino,c2u,u2c,buf)={chs}", flush=True)
            ss_out = subprocess.run(["ss", "-a", "-x", "-p"], capture_output=True, text=True).stdout
            for line in ss_out.splitlines():
                if f"pid={res.pid}," in line:
                    print("  SS:", line, flush=True)
            print("ERROR: Stardew Valley did not resume rendering smoothly!", file=sys.stderr)
            return 7

        print("SUCCESS: Full CRIU Close-and-Reopen on Stardew Valley verified end-to-end!", flush=True)
        return 0
    finally:
        if session.game_log.is_file():
            log_text = session.game_log.read_text(encoding="utf-8", errors="replace")
            if log_text.strip():
                print("=== game.log tail ===", flush=True)
                print(log_text[-2500:], flush=True)
        session.terminate()
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
