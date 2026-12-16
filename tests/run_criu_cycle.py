#!/usr/bin/env python3
"""End-to-end Milestone 2 + 3 + 4 CRIU dump/restore verification on vkcube.

Orchestrates:
  1. Stateful WaylandSocketProxy forwarding bytes + SCM_RIGHTS fds to wayland-0.
  2. Launches `vkcube` inside a root-owned mount ns with `/sys/kernel/tracing`
     unmounted (no userns) and privileges dropped to `deck`.
  3. Sends FREEZE to VK_LAYER_STEAM_QUICK_RESUME (evicts VRAM, 0 DRM fds/VMAs).
  4. Pauses Wayland proxy and runs `criu dump --external unix[<wl_ino>]` inside
     vkcube's mount namespace with amdgpu_plugin disabled via empty `--libdir`.
  5. Sleeps `SQR_CRIU_PAUSE_SEC` seconds while vkcube is checkpointed on disk.
  6. Prepares replacement socketpair fd wired to the still-live upstream
     wayland-0 connection and runs `criu restore` inside a fresh mount ns +
     `CLONE_NEWTIME` clock offset with `--inherit-fd fd[<N>]:socket[<wl_ino>]`.
  7. Resumes Wayland proxy, sends THAW to restored vkcube, and verifies frames
     keep rendering on RADV NAVI33!
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.ipc_client import (  # noqa: E402
    IpcStatus,
    LayerIpcClient,
    LifecycleState,
)
from quick_resume_daemon.snapshot_store import (  # noqa: E402
    compress_images_dir,
    decompress_images_archive,
)
from quick_resume_daemon.wayland_proxy import (  # noqa: E402
    WaylandSocketProxy,
    find_connected_unix_stream_inodes,
)


def _chmod_tree_readable(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        try:
            os.chmod(dirpath, 0o755)
        except OSError:
            pass
        for name in filenames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o644)
            except OSError:
                pass


def _measure_fps(client: LayerIpcClient, duration_sec: float = 1.2) -> tuple[float, int]:
    """Measure steady-state vkQueuePresentKHR FPS over `duration_sec`."""
    st0 = client.get_status()
    assert st0.layer_status is not None
    t0 = time.perf_counter()
    c0 = st0.layer_status.present_count

    time.sleep(duration_sec)

    st1 = client.get_status()
    assert st1.layer_status is not None
    t1 = time.perf_counter()
    c1 = st1.layer_status.present_count

    elapsed = max(1e-6, t1 - t0)
    frames = c1 - c0
    return (frames / elapsed, frames)


def main() -> int:
    if os.geteuid() != 0:
        print("Please run as root (needed by criu dump/restore): sudo ./tests/run_criu_cycle.sh", file=sys.stderr)
        return 1

    target_user = os.environ.get("SUDO_USER") or "deck"
    pw = pwd.getpwnam(target_user)
    target_uid = pw.pw_uid
    target_gid = pw.pw_gid

    wayland_name = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
    upstream_wayland = (
        Path(wayland_name)
        if wayland_name.startswith("/")
        else Path(f"/run/user/{target_uid}") / wayland_name
    )

    run_dir = Path("/tmp/sqr-criu-latest")
    images_dir = run_dir / "images"
    empty_plugins_dir = run_dir / "empty_plugins"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    images_dir.mkdir(parents=True)
    empty_plugins_dir.mkdir(parents=True)

    run_log_path = run_dir / "run.log"
    vkcube_log_path = run_dir / "vkcube.log"
    ipc_sock_path = Path(f"/tmp/sqr-criu-vkcube-{os.getpid()}.sock")
    wl_proxy_path = Path(f"/tmp/sqr-wayland-{os.getpid()}.sock")
    pause_seconds = float(os.environ.get("SQR_CRIU_PAUSE_SEC", "3"))
    present_mode = os.environ.get("SQR_PRESENT_MODE", "")
    vkcube_extra = f"--present_mode {present_mode}" if present_mode else ""

    log_file = run_log_path.open("w", encoding="utf-8")

    def log(msg: str) -> None:
        print(msg, flush=True)
        log_file.write(msg + "\n")
        log_file.flush()

    proxy = WaylandSocketProxy(upstream_path=upstream_wayland, listen_path=wl_proxy_path)
    vkcube_pid: Optional[int] = None
    restore_client_sock = None

    try:
        log(f"[1/6] Starting WaylandSocketProxy ({wl_proxy_path} -> {upstream_wayland})...")
        proxy.start(mode=0o666)

        log(f"      Launching vkcube as {target_user} inside mount ns (/sys/kernel/tracing unmounted, no userns)...")
        launch_script = (
            "umount -l /sys/kernel/tracing 2>/dev/null || true; "
            "cd /tmp; "
            'exec </dev/null >"$7" 2>&1; '
            'exec setpriv --reuid="$1" --regid="$2" --init-groups '
            'env HOME="/home/$3" USER="$3" WAYLAND_DISPLAY="$4" '
            'XDG_RUNTIME_DIR="/run/user/$1" VK_ADD_IMPLICIT_LAYER_PATH="$5" '
            'STEAM_QUICK_RESUME=1 STEAM_QUICK_RESUME_SOCK="$6" '
            f"STEAM_QUICK_RESUME_LOG=info vkcube {vkcube_extra}"
        )
        subprocess.Popen(
            [
                "unshare",
                "--mount",
                "--propagation",
                "slave",
                "--",
                "bash",
                "-c",
                launch_script,
                "_",
                str(target_uid),
                str(target_gid),
                target_user,
                str(wl_proxy_path),
                str(REPO_ROOT / "vk_layer" / "build"),
                str(ipc_sock_path),
                str(vkcube_log_path),
            ]
        )

        deadline = time.monotonic() + 5.0
        while not ipc_sock_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not ipc_sock_path.exists():
            log(f"ERROR: IPC socket {ipc_sock_path} did not appear. vkcube.log:")
            if vkcube_log_path.exists():
                log(vkcube_log_path.read_text(encoding="utf-8", errors="replace"))
            return 1

        time.sleep(0.4)
        client = LayerIpcClient(ipc_sock_path, timeout_seconds=15.0)
        st_before = client.get_status()
        assert st_before.layer_status is not None
        vkcube_pid = st_before.layer_status.pid
        fps_before, sample_frames_before = _measure_fps(client, duration_sec=1.2)
        st_before = client.get_status()
        assert st_before.layer_status is not None
        frames_before = st_before.layer_status.present_count
        log(
            f"      vkcube PID={vkcube_pid}, pre-suspend FPS={fps_before:.1f} "
            f"({sample_frames_before} frames / 1.2s, total={frames_before})"
        )

        log("[2/6] Sending FREEZE to VK_LAYER_STEAM_QUICK_RESUME (evicting VRAM & closing /dev/dri/renderD128)...")
        t_freeze0 = time.perf_counter()
        fr = client.freeze()
        freeze_ms = (time.perf_counter() - t_freeze0) * 1000.0
        assert fr.layer_status is not None
        log(json.dumps({"command": fr.command.name, "status": fr.status.name, "layer_status": asdict(fr.layer_status)}, indent=2))
        log(f"      [timing] FREEZE (GPU drain + VRAM eviction + DRM teardown): {freeze_ms:.1f} ms")
        if fr.status != IpcStatus.OK or fr.layer_status.open_drm_fds != 0:
            log("ERROR: FREEZE did not cleanly close all DRM resources!")
            return 2

        wl_inodes = find_connected_unix_stream_inodes(vkcube_pid)
        log(f"      Detected connected Wayland stream socket inode(s): {wl_inodes}")
        if not wl_inodes:
            log("ERROR: Could not locate vkcube's connected Wayland Unix socket inode!")
            return 3
        wl_inode = wl_inodes[0]

        proxy.pause_for_checkpoint()
        time.sleep(0.05)
        suspended_mono = time.monotonic()

        log(f"[3/6] Running criu dump (external unix[{wl_inode}], amdgpu_plugin disabled) -> {images_dir}...")
        dump_cmd = [
            "nsenter",
            f"--mount=/proc/{vkcube_pid}/ns/mnt",
            "--",
            "criu",
            "dump",
            "--tree",
            str(vkcube_pid),
            "--images-dir",
            str(images_dir),
            "--libdir",
            str(empty_plugins_dir),
            "--shell-job",
            "--external",
            f"unix[{wl_inode}]",
            "--log-file",
            "dump.log",
            "-v4",
        ]
        t_dump0 = time.perf_counter()
        dump_res = subprocess.run(dump_cmd, capture_output=True, text=True)
        dump_ms = (time.perf_counter() - t_dump0) * 1000.0
        if dump_res.returncode != 0:
            log(f"ERROR: criu dump failed (rc={dump_res.returncode}):\n{dump_res.stderr}")
            return 4
        log(f"      criu dump SUCCEEDED in {dump_ms:.1f} ms!")

        archive_path = run_dir / "checkpoint.tar.zst"
        raw_bytes, comp_bytes, comp_ms = compress_images_dir(images_dir, archive_path, codec="zstd-1")
        ratio = raw_bytes / max(1, comp_bytes)
        shutil.rmtree(images_dir)
        log(
            f"      [timing] zstd-1 compress: {comp_ms:.1f} ms "
            f"({raw_bytes / 1048576:.2f} MiB -> {comp_bytes / 1048576:.2f} MiB, {ratio:.2f}x ratio)"
        )

        log(f"[4/6] Sleeping {pause_seconds:.1f}s while vkcube is checkpointed on disk (0 RAM/VRAM resident)...")
        time.sleep(pause_seconds)

        decomp_ms = decompress_images_archive(archive_path, images_dir, codec="zstd-1")
        log(f"      [timing] zstd-1 decompress: {decomp_ms:.1f} ms")

        offset_sec = -max(1, int(round(time.monotonic() - suspended_mono)))
        inode_to_sock = proxy.prepare_restore_inherit_fds(allowed_inodes={wl_inode})
        inherit_args: list[str] = []
        pass_fds: list[int] = []
        for ino, cli_sock in inode_to_sock.items():
            fd = cli_sock.fileno()
            inherit_args.extend(["--inherit-fd", f"fd[{fd}]:socket:[{ino}]"])
            pass_fds.append(fd)

        log(
            f"[5/6] Running criu restore inside mount ns + CLONE_NEWTIME (offset={offset_sec}s, "
            f"exact --inherit-fd re-attach for unix[{wl_inode}])..."
        )
        restore_script = (
            "umount -l /sys/kernel/tracing 2>/dev/null || true; "
            'offset="$1"; images="$2"; libdir="$3"; shift 3; '
            'exec unshare --time --monotonic "$offset" --boottime "$offset" -- '
            'criu restore --images-dir "$images" --libdir "$libdir" '
            "--shell-job --restore-detached "
            '--log-file restore.log -v4 "$@"'
        )
        t_restore0 = time.perf_counter()
        restore_res = subprocess.run(
            [
                "unshare",
                "--mount",
                "--propagation",
                "slave",
                "--",
                "bash",
                "-c",
                restore_script,
                "_",
                str(offset_sec),
                str(images_dir),
                str(empty_plugins_dir),
                *inherit_args,
            ],
            capture_output=True,
            text=True,
            pass_fds=pass_fds,
        )
        for cli_sock in inode_to_sock.values():
            try:
                cli_sock.close()
            except OSError:
                pass
        restore_ms = (time.perf_counter() - t_restore0) * 1000.0

        if restore_res.returncode != 0:
            log(f"ERROR: criu restore failed (rc={restore_res.returncode}):\n{restore_res.stderr}")
            return 5
        log(f"      criu restore SUCCEEDED in {restore_ms:.1f} ms!")

        proxy.resume_after_restore()
        time.sleep(0.05)

        log("[6/6] Sending THAW to restored vkcube and verifying rendering resumes...")
        t_thaw0 = time.perf_counter()
        th = client.thaw()
        thaw_ms = (time.perf_counter() - t_thaw0) * 1000.0
        assert th.layer_status is not None
        log(json.dumps({"command": th.command.name, "status": th.status.name, "layer_status": asdict(th.layer_status)}, indent=2))
        log(
            f"      [timing] THAW (VkInstance/VkDevice rebuild + VRAM upload): {thaw_ms:.1f} ms "
            f"(total resume incl. zstd-1 decompress: {decomp_ms + restore_ms + thaw_ms:.1f} ms)"
        )
        if th.status != IpcStatus.OK or th.layer_status.lifecycle_state != LifecycleState.RUNNING:
            log("ERROR: THAW failed on restored vkcube!")
            return 6

        # Let swapchain settle for 0.3s, then measure steady-state post-resume FPS
        time.sleep(0.3)
        fps_after, sample_frames_after = _measure_fps(client, duration_sec=1.2)
        st_after = client.get_status()
        assert st_after.layer_status is not None
        frames_after = st_after.layer_status.present_count
        delta = frames_after - frames_before
        fps_ratio = (fps_after / fps_before * 100.0) if fps_before > 0 else 0.0
        log(
            f"      post-resume FPS={fps_after:.1f} ({sample_frames_after} frames / 1.2s, "
            f"parity={fps_ratio:.1f}% of pre-suspend {fps_before:.1f} FPS, +{delta} total frames)"
        )
        if delta <= 0:
            log("ERROR: vkcube did not render new frames after CRIU restore + thaw!")
            return 7

        log("SUCCESS: Full CRIU dump -> time-namespace restore -> Wayland re-attach -> Vulkan THAW verified!")
        return 0
    finally:
        if restore_client_sock is not None:
            try:
                restore_client_sock.close()
            except OSError:
                pass
        if vkcube_pid is not None:
            try:
                os.kill(vkcube_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proxy.stop()
        if ipc_sock_path.exists():
            try:
                ipc_sock_path.unlink()
            except OSError:
                pass
        log_file.close()
        _chmod_tree_readable(run_dir)


if __name__ == "__main__":
    sys.exit(main())
