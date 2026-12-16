#!/usr/bin/env python3
"""Live end-to-end FPS + FREEZE -> THAW test on Linux-native Stardew Valley via Mesa Zink."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daemon" / "src"))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard
from quick_resume_daemon.ipc_client import LayerIpcClient

GAME_DIR = Path("/home/deck/.local/share/Steam/steamapps/common/Stardew Valley")
APP_ID = 413150


def main() -> int:
    guard = AntiCheatGuard()
    verdict = guard.evaluate(game_dir=GAME_DIR, app_id=str(APP_ID))
    print(f"[0/5] AntiCheatGuard: allowed={verdict.allowed} reason={verdict.reason}")
    if not verdict.allowed:
        print("ABORTING: anti-cheat detected")
        return 1

    sock = Path(f"/tmp/sqr-stardew-live-{os.getpid()}.sock")
    log_path = Path(f"/tmp/sqr-stardew-live-{os.getpid()}.log")
    for p in (sock, log_path):
        if p.exists():
            p.unlink()

    env = os.environ.copy()
    env.update(
        {
            "DISPLAY": ":0",
            "__GLX_VENDOR_LIBRARY_NAME": "mesa",
            "MESA_LOADER_DRIVER_OVERRIDE": "zink",
            "VK_ADD_IMPLICIT_LAYER_PATH": str(ROOT / "vk_layer" / "build"),
            "STEAM_QUICK_RESUME": "1",
            "STEAM_QUICK_RESUME_SOCK": str(sock),
        }
    )

    print("[1/5] Launching Stardew Valley via Mesa Zink + VK_LAYER_STEAM_QUICK_RESUME...")
    logf = log_path.open("wb")
    proc = subprocess.Popen(
        ["./Stardew Valley"],
        cwd=str(GAME_DIR),
        env=env,
        stdout=logf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    try:
        # Wait for IPC socket
        t0 = time.monotonic()
        while not sock.exists():
            if proc.poll() is not None:
                print(f"ERROR: Stardew Valley exited early with rc={proc.returncode}")
                return 1
            if time.monotonic() - t0 > 15.0:
                print("ERROR: Timed out waiting for layer IPC socket")
                return 1
            time.sleep(0.1)

        cli = LayerIpcClient(sock, timeout_seconds=30.0)

        # Wait until game reaches steady rendering (>= 90 frames)
        t_wait = time.monotonic()
        while time.monotonic() - t_wait < 20.0:
            if proc.poll() is not None:
                print(f"ERROR: Stardew Valley exited during startup with rc={proc.returncode}")
                return 1
            st = cli.get_status().layer_status
            assert st is not None
            if st.present_count >= 90:
                break
            time.sleep(0.25)

        # Measure pre-suspend FPS over 3.0s
        s1 = cli.get_status().layer_status
        t1 = time.monotonic()
        assert s1 is not None
        time.sleep(3.0)
        s2 = cli.get_status().layer_status
        t2 = time.monotonic()
        assert s2 is not None
        pre_frames = s2.present_count - s1.present_count
        pre_dt = t2 - t1
        pre_fps = pre_frames / pre_dt if pre_dt > 0 else 0.0
        print(
            f"[2/5] Pre-suspend:  {pre_fps:.1f} FPS ({pre_frames} frames in {pre_dt:.2f}s) | "
            f"allocs={s2.tracked_allocations}, vram={s2.tracked_vram_bytes / (1024*1024):.1f} MiB, "
            f"swapchains={s2.tracked_swapchains}, drm_fds={s2.open_drm_fds}"
        )

        # Run 2 back-to-back FREEZE -> THAW cycles to verify multi-cycle stability
        cycles = int(os.environ.get("SQR_STARDEW_CYCLES", "2"))
        for cycle in range(1, cycles + 1):
            print(f"[3/5] Cycle {cycle}/{cycles}: Sending FREEZE...")
            tf0 = time.monotonic()
            f_resp = cli.freeze()
            freeze_ms = (time.monotonic() - tf0) * 1000.0
            fs = f_resp.layer_status
            assert fs is not None
            print(
                f"      FREEZE {f_resp.status.name} in {freeze_ms:.1f} ms | "
                f"state={fs.lifecycle_state.name}, drm_fds={fs.open_drm_fds}, "
                f"evicted={fs.evicted_host_bytes / (1024*1024):.1f} MiB"
            )
            if f_resp.status.name != "OK" or fs.open_drm_fds != 0:
                return 1

            time.sleep(1.5)

            print(f"[4/5] Cycle {cycle}/{cycles}: Sending THAW...")
            tt0 = time.monotonic()
            t_resp = cli.thaw()
            thaw_ms = (time.monotonic() - tt0) * 1000.0
            ts = t_resp.layer_status
            assert ts is not None
            print(
                f"      THAW   {t_resp.status.name} in {thaw_ms:.1f} ms | "
                f"state={ts.lifecycle_state.name}, drm_fds={ts.open_drm_fds}, "
                f"evicted={ts.evicted_host_bytes} B"
            )
            if t_resp.status.name != "OK" or ts.evicted_host_bytes != 0:
                return 1

            time.sleep(1.0)
            if proc.poll() is not None:
                print(f"ERROR: Stardew Valley exited after THAW cycle {cycle} with rc={proc.returncode}")
                return 1
            s3 = cli.get_status().layer_status
            t3 = time.monotonic()
            assert s3 is not None
            time.sleep(3.0)
            if proc.poll() is not None:
                print(f"ERROR: Stardew Valley exited during post-resume cycle {cycle} with rc={proc.returncode}")
                return 1
            s4 = cli.get_status().layer_status
            t4 = time.monotonic()
            assert s4 is not None
            post_frames = s4.present_count - s3.present_count
            post_dt = t4 - t3
            post_fps = post_frames / post_dt if post_dt > 0 else 0.0
            parity = (post_fps / pre_fps * 100.0) if pre_fps > 0 else 0.0
            print(
                f"[5/5] Cycle {cycle}/{cycles} Post-resume:  {post_fps:.1f} FPS ({post_frames} frames in {post_dt:.2f}s) | "
                f"parity={parity:.1f}%"
            )
            if post_frames <= 0:
                return 1
        return 0
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        logf.close()
        print("\n--- LAYER / GAME LOG ---")
        print(log_path.read_text(errors="replace"))


if __name__ == "__main__":
    raise SystemExit(main())
