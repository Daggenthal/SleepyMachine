#!/usr/bin/env python3
"""Live integration probe for Milestone 2 against vkcube on SteamOS."""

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

from quick_resume_daemon.ipc_client import IpcStatus, LayerIpcClient  # noqa: E402


def list_interesting_fds(pid: int) -> dict[str, str]:
    result: dict[str, str] = {}
    fd_dir = Path(f"/proc/{pid}/fd")
    if not fd_dir.exists():
        return result
    for entry in sorted(fd_dir.iterdir(), key=lambda p: int(p.name)):
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if any(k in target for k in ("dri", "drm", "trace", "dma", "sync", "wayland", "X11", "quick-resume")):
            result[entry.name] = target
    return result


def list_drm_mappings(pid: int) -> list[str]:
    maps_path = Path(f"/proc/{pid}/maps")
    if not maps_path.exists():
        return []
    hits: list[str] = []
    for line in maps_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if any(k in line for k in ("/dev/dri", "dmabuf")):
            hits.append(line.strip())
    return hits


def main() -> int:
    sock_path = Path(f"/tmp/sqr-test-vkcube-{os.getpid()}.sock")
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

        time.sleep(0.5)

        client = LayerIpcClient(sock_path, timeout_seconds=10.0)

        ping_resp = client.ping()
        print("PING:", ping_resp.status.name)

        status_resp = client.get_status()
        assert status_resp.layer_status is not None
        print("STATUS BEFORE FREEZE:", json.dumps(asdict(status_resp.layer_status), indent=2))
        target_pid = status_resp.layer_status.pid
        print("FDs BEFORE FREEZE:", json.dumps(list_interesting_fds(target_pid), indent=2))
        print("DRM MAPS BEFORE FREEZE:", len(list_drm_mappings(target_pid)))

        freeze_resp = client.freeze()
        assert freeze_resp.layer_status is not None
        print("FREEZE RESPONSE STATUS:", freeze_resp.status.name)
        print("STATUS AFTER FREEZE:", json.dumps(asdict(freeze_resp.layer_status), indent=2))
        fds_after = list_interesting_fds(target_pid)
        maps_after = list_drm_mappings(target_pid)
        print("FDs AFTER FREEZE:", json.dumps(fds_after, indent=2))
        print("DRM MAPS AFTER FREEZE:", len(maps_after), maps_after[:5])

        if freeze_resp.status != IpcStatus.OK:
            return 2
        if freeze_resp.layer_status.open_drm_fds != 0:
            return 3
        if freeze_resp.layer_status.evicted_host_bytes < freeze_resp.layer_status.tracked_vram_bytes:
            return 4
        return 0
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate(timeout=5.0)
        print("\n--- vkcube + layer stderr/stdout ---")
        print(out)
        if sock_path.exists():
            sock_path.unlink()


if __name__ == "__main__":
    sys.exit(main())
