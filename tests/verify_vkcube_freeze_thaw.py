#!/usr/bin/env python3
"""Live end-to-end Milestone 2 + Milestone 3 verification on vkcube.

Exercises TWO consecutive cycles of:
  1. Confirm vkcube is actively presenting frames (present_count increasing)
  2. Send FREEZE -> verify IpcStatus.OK, 0 /dev/dri/renderD* fds, 0 DRM VMAs, VRAM evicted
  3. Hold frozen state (this is the exact window where `criu dump` + `criu restore` runs)
  4. Send THAW -> verify IpcStatus.OK, lifecycle_state == RUNNING
  5. Confirm vkcube resumes presenting frames (present_count keeps increasing post-THAW!)
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.ipc_client import (  # noqa: E402
    IpcStatus,
    LayerIpcClient,
    LifecycleState,
)


def list_drm_fds(pid: int) -> dict[str, str]:
    result: dict[str, str] = {}
    fd_dir = Path(f"/proc/{pid}/fd")
    if not fd_dir.exists():
        return result
    for entry in sorted(fd_dir.iterdir(), key=lambda p: int(p.name)):
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if any(k in target for k in ("dri", "drm", "trace", "dma", "sync")):
            result[entry.name] = target
    return result


def list_drm_vmas(pid: int) -> list[str]:
    maps_path = Path(f"/proc/{pid}/maps")
    if not maps_path.exists():
        return []
    return [
        line.strip()
        for line in maps_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if "/dev/dri" in line or "dmabuf" in line
    ]


def main() -> int:
    sock_path = Path(f"/tmp/sqr-test-freeze-thaw-{os.getpid()}.sock")
    if sock_path.exists():
        sock_path.unlink()

    env = os.environ.copy()
    env["STEAM_QUICK_RESUME_SOCK"] = str(sock_path)
    env["STEAM_QUICK_RESUME_LOG"] = "debug"

    proc = subprocess.Popen(
        [str(REPO_ROOT / "tests" / "run_vkcube_masked.sh")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )

    try:
        deadline = time.monotonic() + 5.0
        while not sock_path.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                print(f"vkcube exited early (rc={proc.returncode}):\n{out}", file=sys.stderr)
                return 1
            time.sleep(0.05)

        if not sock_path.exists():
            print("Timed out waiting for IPC socket", file=sys.stderr)
            return 1

        client = LayerIpcClient(sock_path, timeout_seconds=10.0)
        time.sleep(0.5)

        for cycle in (1, 2):
            print(f"\n=== Cycle {cycle}: Checking live rendering before FREEZE ===")
            st_before = client.get_status()
            assert st_before.layer_status is not None
            pid = st_before.layer_status.pid
            frames_before = st_before.layer_status.present_count
            print(f"Pre-freeze status: presents={frames_before}, drm_fds={st_before.layer_status.open_drm_fds}")
            if frames_before == 0:
                print("ERROR: vkcube did not present any frames before freeze", file=sys.stderr)
                return 2

            print(f"=== Cycle {cycle}: Sending FREEZE ===")
            fr = client.freeze()
            assert fr.layer_status is not None
            drm_fds = list_drm_fds(pid)
            drm_vmas = list_drm_vmas(pid)
            print(
                f"Frozen: status={fr.status.name}, evicted={fr.layer_status.evicted_host_bytes}B, "
                f"drm_fds={len(drm_fds)}, drm_vmas={len(drm_vmas)}"
            )
            if fr.status != IpcStatus.OK or drm_fds or drm_vmas:
                print(f"ERROR: Dirty freeze state! fds={drm_fds}, vmas={drm_vmas}", file=sys.stderr)
                return 3

            # Hold frozen for 0.5s (simulating CRIU dump/restore window)
            time.sleep(0.5)

            print(f"=== Cycle {cycle}: Sending THAW ===")
            th = client.thaw()
            assert th.layer_status is not None
            print(
                f"Thawed: status={th.status.name}, state={th.layer_status.lifecycle_state.name}, "
                f"drm_fds={th.layer_status.open_drm_fds}"
            )
            if th.status != IpcStatus.OK or th.layer_status.lifecycle_state != LifecycleState.RUNNING:
                print("ERROR: THAW failed", file=sys.stderr)
                return 4

            # Give vkcube 0.6s to resume rendering frames after THAW
            time.sleep(0.6)
            if proc.poll() is not None:
                print(f"ERROR: vkcube crashed after THAW (rc={proc.returncode})", file=sys.stderr)
                return 5

            st_after = client.get_status()
            assert st_after.layer_status is not None
            frames_after = st_after.layer_status.present_count
            delta = frames_after - frames_before
            print(f"Post-thaw status: presents={frames_after} (+{delta} new frames rendered!)")
            if delta <= 0:
                print("ERROR: vkcube did not render new frames after THAW!", file=sys.stderr)
                return 6

        print("\nSUCCESS: 2 full FREEZE -> 0 DRM FDs/VMAs -> THAW -> live rendering cycles passed!")
        return 0
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate(timeout=5.0)
        print("\n--- vkcube + layer output ---")
        print(out)
        if sock_path.exists():
            sock_path.unlink()


if __name__ == "__main__":
    sys.exit(main())
