#!/usr/bin/env python3
"""Developer diagnostic probe for live SleepyMachine sessions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.ipc_client import LayerIpcClient  # noqa: E402
from quick_resume_daemon.session_server import (  # noqa: E402
    RemoteCriuSessionClient,
    discover_remote_sessions,
)


def cmd_status() -> int:
    sessions = discover_remote_sessions()
    print(json.dumps(sessions, indent=2))
    for s in sessions:
        sock = Path(s["ipc_socket"])
        if sock.exists() and s.get("state") == "RUNNING":
            try:
                c = LayerIpcClient(sock, timeout_seconds=3.0)
                st1 = c.get_status().layer_status
                time.sleep(1.5)
                st2 = c.get_status().layer_status
                fps = (st2.present_count - st1.present_count) / 1.5
                print(
                    f"LIVE {s['title']}: layer_pid={st2.pid} state={st2.lifecycle_state.name} "
                    f"devs={st2.tracked_devices} allocs={st2.tracked_allocations} "
                    f"sc={st2.tracked_swapchains} drm_fds={st2.open_drm_fds} "
                    f"vram={st2.tracked_vram_bytes/1048576:.1f} MiB "
                    f"presents={st1.present_count}->{st2.present_count} ({fps:.1f} FPS)"
                )
            except Exception as exc:
                print(f"IPC check failed for {s['title']}: {exc}")
    return 0


def cmd_wchan(host_pid: int) -> int:
    p = Path(f"/proc/{host_pid}/task")
    if not p.exists():
        print(f"PID {host_pid} not alive")
        return 1
    for tid_dir in sorted(p.iterdir(), key=lambda x: int(x.name)):
        try:
            comm = (tid_dir / "comm").read_text().strip()
            wchan = (tid_dir / "wchan").read_text().strip()
            state = ""
            for line in (tid_dir / "status").read_text().splitlines():
                if line.startswith("State:"):
                    state = line.split(":", 1)[1].strip()
                    break
            print(f"TID {tid_dir.name:>7} [{comm:<16}] {state:<18} wchan={wchan}")
        except OSError:
            pass
    # Also try gdb batch bt if gdb is present
    gdb = subprocess.run(["which", "gdb"], capture_output=True, text=True)
    if gdb.returncode == 0:
        out = subprocess.run(
            ["gdb", "-batch", "-ex", "thread apply all bt 8", "-p", str(host_pid)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        print("=== GDB BACKTRACE ===")
        print(out.stdout[-4000:])
    return 0


def cmd_bt_layer(host_pid: int) -> int:
    out = subprocess.run(
        ["gdb", "-batch", "-ex", "thread apply all bt 20", "-p", str(host_pid)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    blocks = out.stdout.split("\nThread ")
    for b in blocks:
        if any(k in b for k in ("VkLayer", "vulkan", "xcb", "libX11", "sqr::", "wsi")):
            print("Thread " + b[:2500])
            print("-" * 60)
    return 0


def cmd_bt_poll(host_pid: int) -> int:
    out = subprocess.run(
        [
            "gdb", "-batch",
            "-ex", "thread apply all bt 15",
            "-p", str(host_pid),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    blocks = out.stdout.split("\nThread ")
    for b in blocks:
        if any(k in b for k in ("poll ()", "xcb", "X11", "winex11", "DestroySwapchain")):
            print("Thread " + b[:2000])
            print("-" * 60)
    return 0


def cmd_check_hung(game_pid: int, tid: int, proxy_pid: int) -> int:
    # Check what fd tid is polling via gdb + /proc
    out = subprocess.run(
        [
            "gdb", "-batch",
            "-ex", f"thread find {tid}",
            "-ex", "frame 3",
            "-ex", "p *(struct pollfd*)$rdi",
            "-p", str(game_pid),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    print("=== GDB POLLFD ===")
    print(out.stdout[-1500:])
    # Also inspect proxy_pid threads
    print(f"=== PROXY PID {proxy_pid} THREADS ===")
    p = Path(f"/proc/{proxy_pid}/task")
    if p.exists():
        for td in sorted(p.iterdir(), key=lambda x: int(x.name)):
            try:
                comm = (td / "comm").read_text().strip()
                wchan = (td / "wchan").read_text().strip()
                print(f"  TID {td.name:>7} [{comm:<16}] wchan={wchan}")
            except OSError:
                pass
    else:
        print(f"  proxy_pid {proxy_pid} NOT ALIVE!")
    # Show X11Proxy / game socket fds
    fd_dir = Path(f"/proc/{game_pid}/fd")
    if fd_dir.exists():
        for f in sorted(fd_dir.iterdir(), key=lambda x: int(x.name)):
            try:
                tgt = os.readlink(f)
                if "socket:" in tgt:
                    pass
            except OSError:
                pass
    return 0


def cmd_find_uffd() -> int:
    # 1. Check live post-thaw FPS of current session!
    cmd_status()
    # 2. Check which process inside the Proton tree holds userfaultfd and what env var disables it
    proton_py = Path("/home/deck/.local/share/Steam/steamapps/common/Proton 11.0/proton")
    if proton_py.exists():
        text = proton_py.read_text(errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            if any(k in low for k in ("userfault", "uffd", "write_watch", "ntsync", "fsync", "esync")):
                print(f"proton:{i}: {line.strip()}")
    # 3. Check live /proc/<pid>/fd for userfaultfd
    sessions = discover_remote_sessions()
    if sessions:
        root_pid = sessions[0]["pid"]
        out = subprocess.run(["pstree", "-ap", str(root_pid)], capture_output=True, text=True)
        print("=== LIVE TREE ===")
        print(out.stdout[:1500])
        for p in Path("/proc").iterdir():
            if not p.name.isdigit():
                continue
            fd_dir = p / "fd"
            try:
                for fd in fd_dir.iterdir():
                    tgt = os.readlink(fd)
                    if "userfaultfd" in tgt:
                        cmd = (p / "cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="replace")
                        print(f"UFFD HOLDER: host_pid={p.name} fd={fd.name} -> {tgt} cmd={cmd[:120]}")
            except OSError:
                pass
    return 0


def cmd_check_postthaw(host_pid: int) -> int:
    # 1. Check dmesg for any GPU page faults
    dm = subprocess.run(["journalctl", "-k", "-n", "40", "--no-pager"], capture_output=True, text=True)
    for ln in dm.stdout.splitlines():
        if any(k in ln.lower() for k in ("amdgpu", "fault", "ring", "reset", "gpu")):
            print("DMESG:", ln)
    # 2. Check dxvk / main / UnityGfx threads of host_pid via gdb
    out = subprocess.run(
        ["gdb", "-batch", "-ex", "thread apply all bt 12", "-p", str(host_pid)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    for b in out.stdout.split("\nThread "):
        if any(k in b for k in ("dxvk-", "UnityGfx", "VkLayer", "vkWait", "vkAcquire", "vkQueue")):
            print("Thread " + b[:1600])
            print("-" * 50)
    return 0


def cmd_snap(tag: str = "now") -> int:
    cmd_status()
    out_path = f"/tmp/sqr-snap-{tag}.png"
    subprocess.run(["spectacle", "-b", "-n", "-f", "-o", out_path], capture_output=True, timeout=10)
    print(f"Saved screenshot to {out_path}")
    # Also inspect X11 window info (mapped state, size) for active session
    xwin = subprocess.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"], env={**os.environ, "DISPLAY": ":0"}, capture_output=True, text=True)
    print("ACTIVE X11 WIN:", xwin.stdout.strip())
    # Also inspect latest dump.log lines around files-ext
    store = Path.home() / ".local/share/steam-quick-resume/snapshots"
    logs = sorted(store.glob("*/images/dump.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if logs:
        print("=== LATEST DUMP.LOG AROUND files-ext ===")
        for ln in logs[0].read_text(errors="replace").splitlines():
            if any(k in ln for k in ("files-ext", "244:13", "file[", "ext_file", "chr ", "pid: 35", "pid: 36", "fd=34", "fd 34")):
                print(" ", ln)
    return 0


def cmd_inspect_proton() -> int:
    sessions = discover_remote_sessions()
    if not sessions:
        print("No active sessions")
        return 1
    root_pid = sessions[0]["pid"]
    from quick_resume_daemon.wayland_proxy import _collect_process_tree_pids, find_tree_external_char_devices
    pids = _collect_process_tree_pids(root_pid)
    print(f"Tree PIDs ({len(pids)}): {pids}")
    game_pid = 0
    for pid in pids:
        try:
            cmd = (Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="replace")).strip()
        except OSError:
            continue
        print(f"  PID {pid}: {cmd[:110]}")
        if "TurretGirls.exe" in cmd:
            game_pid = pid
    ext_devs = find_tree_external_char_devices(root_pid)
    print(f"ext_char_devs ({len(ext_devs)}): first 5 = {ext_devs[:5]}")
    # Also check what st_dev is on /dev/hidraw13
    for d in ext_devs:
        if "hidraw13" in str(d["path"]):
            st = os.stat(str(d["path"]))
            print(f"  hidraw13: mnt_id={d['mnt_id']} (0x{int(d['mnt_id']):x}) ino={d['ino']} (0x{int(d['ino']):x}) st_dev=0x{st.st_dev:x} rdev={os.major(st.st_rdev)}:{os.minor(st.st_rdev)}")
    if game_pid:
        print(f"=== ROOT GDB ON TurretGirls.exe ({game_pid}) ===")
        out = subprocess.run(
            ["sudo", "-n", str(REPO_ROOT / "scripts" / "sqr_criu_helper.sh"), "diag", "--pid", str(game_pid), "--bt"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        try:
            data = json.loads(out.stdout)
            for blk in data.get("bt", []):
                print(blk)
                print("-" * 50)
            if data.get("gdb_stderr"):
                print("GDB STDERR:", data["gdb_stderr"])
        except Exception:
            print(out.stdout[-2000:], out.stderr[-500:])
    return 0


def cmd_launch(app_id: str, wait_s: float = 14.0) -> int:
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    subprocess.Popen(
        ["steam", f"steam://rungameid/{app_id}"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(wait_s)
    return cmd_status()


def cmd_suspend(codec: str = "zstd-1") -> int:
    sessions = discover_remote_sessions()
    if not sessions:
        print("No active sessions")
        return 1
    rc = RemoteCriuSessionClient(Path(sessions[0]["sock_path"]))
    res = rc.suspend(codec=codec)
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def cmd_resume() -> int:
    sessions = discover_remote_sessions()
    if not sessions:
        print("No active sessions")
        return 1
    rc = RemoteCriuSessionClient(Path(sessions[0]["sock_path"]))
    res = rc.resume()
    print(json.dumps(res, indent=2))
    if res.get("ok"):
        time.sleep(1.0)
        cmd_status()
    return 0 if res.get("ok") else 1


def cmd_terminate() -> int:
    sessions = discover_remote_sessions()
    for s in sessions:
        try:
            rc = RemoteCriuSessionClient(Path(s["sock_path"]))
            print(rc.terminate())
        except Exception as exc:
            print(f"terminate {s['session_id']}: {exc}")
    return 0


def cmd_sr(app_id: str, codec: str = "zstd-1") -> int:
    sessions = discover_remote_sessions()
    if not sessions:
        print("No active sessions")
        return 1
    sess = sessions[0]
    # Wait 8s for Unity title screen to finish loading so screenshot shows real gameplay/menu!
    time.sleep(8.0)
    print("=== PRE-SUSPEND ===")
    cmd_status()
    # Show process tree under host PID to verify PR_SET_CHILD_SUBREAPER captured wineserver + game.exe
    tree_out = subprocess.run(["pstree", "-ap", str(sess["pid"])], capture_output=True, text=True)
    print("=== SUBREAPER PROCESS TREE ===")
    print(tree_out.stdout[:2000])
    # Capture pre-suspend screenshot to inspect visual rendering
    subprocess.run(["spectacle", "-b", "-n", "-f", "-o", f"/tmp/sqr-pre-{app_id}.png"], capture_output=True, timeout=10)
    print("=== SUSPENDING ===")
    rc = RemoteCriuSessionClient(Path(sess["sock_path"]))
    sres = rc.suspend(codec=codec)
    print(json.dumps(sres, indent=2))

    sess_dirs = sorted(Path("/tmp").glob(f"sleepymachine-sess-{app_id}-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    if sess_dirs:
        wlog = sess_dirs[0] / "wrapper.log"
        glog = sess_dirs[0] / "game.log"
        if wlog.exists():
            print("=== WRAPPER LOG ===")
            print(wlog.read_text(errors="replace")[-2500:])
        if glog.exists():
            print("=== GAME LOG TAIL ===")
            print(glog.read_text(errors="replace")[-2500:])

    if not sres.get("ok"):
        return 1

    time.sleep(1.5)
    print("=== RESUMING ===")
    rres = rc.resume()
    print(json.dumps(rres, indent=2))
    if rres.get("ok"):
        time.sleep(2.0)
        print("=== POST-RESUME ===")
        cmd_status()
        subprocess.run(["spectacle", "-b", "-n", "-f", "-o", f"/tmp/sqr-post-{app_id}.png"], capture_output=True, timeout=10)
    return 0 if rres.get("ok") else 1


def cmd_cycle(app_id: str, wait_s: float = 15.0) -> int:
    # Terminate any previous active sessions cleanly
    cmd_terminate()
    subprocess.run(["pkill", "-9", "-f", "TurretGirls"], capture_output=True)
    time.sleep(1.0)
    # Launch fresh via Steam
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    subprocess.Popen(
        ["steam", f"steam://rungameid/{app_id}"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Poll until session + swapchain are live
    deadline = time.monotonic() + max(wait_s, 30.0)
    sess = None
    while time.monotonic() < deadline:
        sessions = discover_remote_sessions()
        if sessions:
            s = sessions[0]
            sock = Path(s["ipc_socket"])
            if sock.exists():
                try:
                    st = LayerIpcClient(sock, timeout_seconds=2.0).get_status().layer_status
                    if st and st.tracked_swapchains > 0 and st.present_count > 30:
                        sess = s
                        break
                except Exception:
                    pass
        time.sleep(0.5)

    if not sess:
        print("Timed out waiting for active swapchain!")
        cmd_status()
        return 1

    # Wait 8s for Unity title screen to finish loading so screenshot shows real gameplay/menu!
    time.sleep(8.0)
    print("=== PRE-SUSPEND ===")
    cmd_status()
    # Show process tree under host PID to verify PR_SET_CHILD_SUBREAPER captured wineserver + game.exe
    tree_out = subprocess.run(["pstree", "-ap", str(sess["pid"])], capture_output=True, text=True)
    print("=== SUBREAPER PROCESS TREE ===")
    print(tree_out.stdout[:2000])
    # Capture pre-suspend screenshot to inspect visual rendering
    subprocess.run(["spectacle", "-b", "-n", "-f", "-o", f"/tmp/sqr-pre-{app_id}.png"], capture_output=True, timeout=10)
    print("=== SUSPENDING ===")
    rc = RemoteCriuSessionClient(Path(sess["sock_path"]))
    sres = rc.suspend(codec="zstd-1")
    print(json.dumps(sres, indent=2))

    # Print latest wrapper/game log tail
    sess_dirs = sorted(Path("/tmp").glob(f"sleepymachine-sess-{app_id}-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    if sess_dirs:
        wlog = sess_dirs[0] / "wrapper.log"
        glog = sess_dirs[0] / "game.log"
        if wlog.exists():
            print("=== WRAPPER LOG ===")
            print(wlog.read_text(errors="replace")[-2500:])
        if glog.exists():
            print("=== GAME LOG TAIL ===")
            print(glog.read_text(errors="replace")[-2500:])

    if not sres.get("ok"):
        return 1

    time.sleep(1.5)
    print("=== RESUMING ===")
    rres = rc.resume()
    print(json.dumps(rres, indent=2))
    if rres.get("ok"):
        time.sleep(2.0)
        print("=== POST-RESUME ===")
        cmd_status()
        subprocess.run(["spectacle", "-b", "-n", "-f", "-o", f"/tmp/sqr-post-{app_id}.png"], capture_output=True, timeout=10)
    return 0 if rres.get("ok") else 1


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: dev_probe.py status|wchan <pid>|bt-layer <pid>|bt-poll <pid>|check-hung ...|launch <appid>|suspend|resume|terminate|cycle <appid>")
        return 2
    sub = sys.argv[1]
    if sub == "status":
        return cmd_status()
    if sub == "wchan" and len(sys.argv) >= 3:
        return cmd_wchan(int(sys.argv[2]))
    if sub == "bt-layer" and len(sys.argv) >= 3:
        return cmd_bt_layer(int(sys.argv[2]))
    if sub == "bt-poll" and len(sys.argv) >= 3:
        return cmd_bt_poll(int(sys.argv[2]))
    if sub == "check-hung" and len(sys.argv) >= 5:
        return cmd_check_hung(int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    if sub == "find-uffd":
        return cmd_find_uffd()
    if sub == "check-postthaw" and len(sys.argv) >= 3:
        return cmd_check_postthaw(int(sys.argv[2]))
    if sub == "snap":
        return cmd_snap(sys.argv[2] if len(sys.argv) >= 3 else "now")
    if sub == "inspect-proton":
        return cmd_inspect_proton()
    if sub == "launch" and len(sys.argv) >= 3:
        return cmd_launch(sys.argv[2], float(sys.argv[3]) if len(sys.argv) >= 4 else 14.0)
    if sub == "suspend":
        return cmd_suspend(sys.argv[2] if len(sys.argv) >= 3 else "zstd-1")
    if sub == "resume":
        return cmd_resume()
    if sub == "terminate":
        return cmd_terminate()
    if sub == "cycle" and len(sys.argv) >= 3:
        return cmd_cycle(sys.argv[2], float(sys.argv[3]) if len(sys.argv) >= 4 else 15.0)
    if sub == "sr" and len(sys.argv) >= 3:
        return cmd_sr(sys.argv[2], sys.argv[3] if len(sys.argv) >= 4 else "zstd-1")
    print(f"Unknown command: {sub}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
