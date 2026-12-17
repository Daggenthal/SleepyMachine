#!/usr/bin/env python3
"""Privileged CRIU helper for SteamOS Quick Resume (PID+mount-ns launch, dump, restore).

Runs every managed game inside its own isolated PID + mount namespace:
  - `/sys/kernel/tracing` unmounted (prevents RADV `trace_marker` CRIU mount error).
  - Game runs as PID 2 inside its own PID namespace (reaped by a tiny idle PID 1 bash).
    Benefits:
      1. Zero host PID collisions on `criu restore`, even days later or with multiple
         suspended games.
      2. Steam's host PID tracker sees namespace PID 2 (which maps to host `[kthreadd]`,
         always alive), so Steam does not prematurely tear down `CCrossProcessPipe`
         (`127.0.0.1:57343`) while the game is suspended on disk; closing the game
         still closes the TCP socket cleanly so Steam sees exit normally.
  - `criu dump` runs via `nsenter --mount=... --pid=... --fork -- criu dump --tree <ns_pid>`
    with `--tcp-established` (`TCP_REPAIR` + iptables loopback lock).
  - `criu restore` creates a fresh mount + time (`CLONE_NEWTIME`) + PID namespace,
    receives exact 1-to-1 socketpair fds over `SCM_RIGHTS` (`--inherit-fd fd[N]:socket:[INO]`),
    and restores the game right back at PID 2!
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.wayland_proxy import receive_handoff_fds  # noqa: E402


def _emit(payload: Dict[str, Any], rc: int = 0) -> int:
    print(json.dumps(payload), flush=True)
    return rc


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    if not root.exists():
        return
    try:
        os.chown(root, uid, gid)
    except OSError:
        pass
    for dirpath, _dirnames, filenames in os.walk(root):
        try:
            os.chown(dirpath, uid, gid)
        except OSError:
            pass
        for name in filenames:
            try:
                os.chown(os.path.join(dirpath, name), uid, gid)
            except OSError:
                pass


def _find_child_host_pid(parent_host_pid: int, timeout: float = 5.0) -> Optional[int]:
    """Return the first child host PID of `parent_host_pid` by reading `/proc/<p>/task/*/children`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task_dir = Path(f"/proc/{parent_host_pid}/task")
        if task_dir.is_dir():
            for tid_dir in task_dir.iterdir():
                try:
                    txt = (tid_dir / "children").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    continue
                if txt:
                    for tok in txt.split():
                        if tok.isdigit():
                            return int(tok)
        time.sleep(0.02)
    return None


def _find_game_host_pid_from_unshare(unshare_pid: int, timeout: float = 5.0) -> tuple[int, int]:
    """Walk unshare -> PID-1 reaper -> PID-2 game. Returns (reaper_host_pid, game_host_pid)."""
    reaper_pid = _find_child_host_pid(unshare_pid, timeout=timeout)
    if reaper_pid is None:
        return (0, 0)
    game_pid = _find_child_host_pid(reaper_pid, timeout=timeout)
    return (reaper_pid, game_pid or 0)


def _cmd_launch(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "launch requires root for unshare --mount --pid"}, 1)

    cmd_args: List[str] = list(args.cmd)
    if cmd_args and cmd_args[0] == "--":
        cmd_args = cmd_args[1:]
    if not cmd_args:
        return _emit({"ok": False, "error": "Missing target command after --"}, 1)

    env_map: Dict[str, str] = {}
    if args.env_file:
        env_path = Path(args.env_file)
        env_map = json.loads(env_path.read_text(encoding="utf-8"))
        if args.delete_env_file:
            try:
                env_path.unlink()
            except OSError:
                pass

    log_path = Path(args.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.touch(exist_ok=True)
    try:
        os.chown(log_path, args.uid, args.gid)
    except OSError:
        pass

    child_env = {str(k): str(v) for k, v in env_map.items()}
    if "PATH" not in child_env:
        child_env["PATH"] = "/usr/local/bin:/usr/bin:/bin"

    meta_file = Path(tempfile.mktemp(prefix="sqr-launch-meta-", dir="/tmp"))

    # Outer mount ns unmounts /sys/kernel/tracing FIRST, then execs into a fresh PID ns
    # with --mount-proc so PID 1 = bash reaper and PID 2 = target game (marked PR_SET_CHILD_SUBREAPER
    # so Proton's wineserver, services.exe, and the Windows game .exe all reparent into --tree 2,
    # and given its own child CLONE_NEWIPC namespace so CRIU dumps/restores SysV shmem cleanly!).
    subreaper_trampoline = (
        "import ctypes, os, sys; "
        "uid, gid = sys.argv[1], sys.argv[2]; "
        "os.setsid(); "
        'libc = ctypes.CDLL("libc.so.6"); '
        "libc.prctl(36, 1, 0, 0, 0); "
        "libc.unshare(0x08000000); "
        'os.execvp("setpriv", ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--init-groups", "--", *sys.argv[3:]])'
    )
    inner_pidns_script = (
        'workdir="$1"; logfile="$2"; uid="$3"; gid="$4"; meta="$5"; tramp="$6"; shift 6; '
        'cd "$workdir"; '
        'python3 -c "$tramp" "$uid" "$gid" "$@" </dev/null >"$logfile" 2>&1 & '
        'child=$!; '
        'echo "$child" > "$meta"; '
        'wait "$child"; '
        'for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do '
        '  pgrep -x criu >/dev/null 2>&1 || break; sleep 0.05; '
        'done'
    )

    outer_script = (
        "umount -l /sys/kernel/tracing 2>/dev/null || true; "
        'exec unshare --pid --fork --mount-proc -- bash -c "$1" _ "${@:2}"'
    )

    proc = subprocess.Popen(
        [
            "unshare",
            "--mount",
            "--propagation",
            "slave",
            "--",
            "bash",
            "-c",
            outer_script,
            "_",
            inner_pidns_script,
            str(args.cwd),
            str(log_path),
            str(args.uid),
            str(args.gid),
            str(meta_file),
            subreaper_trampoline,
            *cmd_args,
        ],
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    # Wait briefly for meta_file (ns_pid) and resolve game's host PID
    ns_pid = 2
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if meta_file.is_file():
            txt = meta_file.read_text(encoding="utf-8", errors="ignore").strip()
            if txt.isdigit():
                ns_pid = int(txt)
                break
        time.sleep(0.02)
    try:
        meta_file.unlink(missing_ok=True)
    except OSError:
        pass

    reaper_host_pid, game_host_pid = _find_game_host_pid_from_unshare(proc.pid, timeout=5.0)
    if game_host_pid <= 0:
        return _emit(
            {
                "ok": False,
                "error": f"Launched unshare PID {proc.pid} but failed to resolve game host PID",
            },
            1,
        )

    return _emit(
        {
            "ok": True,
            "pid": game_host_pid,
            "ns_pid": ns_pid,
            "reaper_pid": reaper_host_pid,
            "log_file": str(log_path),
        },
        0,
    )


def _cmd_dump(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "dump requires root"}, 1)

    images_dir = Path(args.images_dir)
    if images_dir.exists():
        shutil.rmtree(images_dir)
    images_dir.mkdir(parents=True, exist_ok=True)

    empty_plugins_dir = Path(args.empty_plugins_dir)
    empty_plugins_dir.mkdir(parents=True, exist_ok=True)

    ns_pid = args.ns_pid
    if ns_pid is not None and ns_pid > 0:
        criu_cmd: List[str] = [
            "nsenter",
            f"--mount=/proc/{args.pid}/ns/mnt",
            f"--pid=/proc/{args.pid}/ns/pid",
            "--",
            "criu",
            "dump",
            "--tree",
            str(ns_pid),
            "--images-dir",
            str(images_dir),
            "--libdir",
            str(empty_plugins_dir),
            "--shell-job",
            "--file-locks",
            "--tcp-established",
            "--ghost-limit",
            "128M",
            "--log-file",
            "dump.log",
            "-v4",
        ]
    else:
        criu_cmd = [
            "nsenter",
            f"--mount=/proc/{args.pid}/ns/mnt",
            "--",
            "criu",
            "dump",
            "--tree",
            str(args.pid),
            "--images-dir",
            str(images_dir),
            "--libdir",
            str(empty_plugins_dir),
            "--shell-job",
            "--file-locks",
            "--tcp-established",
            "--ghost-limit",
            "128M",
            "--log-file",
            "dump.log",
            "-v4",
        ]
    if args.ext_unix_sk:
        criu_cmd.append("--ext-unix-sk")
    for ext in args.external or []:
        criu_cmd.extend(["--external", ext])

    t0 = time.perf_counter()
    res = subprocess.run(criu_cmd, capture_output=True, text=True)
    dump_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if args.chown_uid is not None and args.chown_gid is not None:
        _chown_tree(images_dir, args.chown_uid, args.chown_gid)

    dump_log_tail = ""
    dump_log = images_dir / "dump.log"
    if dump_log.is_file():
        try:
            lines = dump_log.read_text(encoding="utf-8", errors="replace").splitlines()
            err_lines = [ln for ln in lines if "Error" in ln or "Warn" in ln]
            dump_log_tail = "\n".join(err_lines[-25:] if err_lines else lines[-25:])
        except OSError:
            pass

    return _emit(
        {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "criu_dump_ms": dump_ms,
            "stderr": res.stderr[-1500:],
            "dump_log_errors": dump_log_tail,
        },
        0 if res.returncode == 0 else res.returncode,
    )


def _cmd_restore(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "restore requires root"}, 1)

    images_dir = Path(args.images_dir)
    empty_plugins_dir = Path(args.empty_plugins_dir)
    empty_plugins_dir.mkdir(parents=True, exist_ok=True)

    received_fds: List[int] = []
    inherit_args: List[str] = []
    status_file = Path(tempfile.mktemp(prefix="sqr-restore-rc-", dir="/tmp"))
    stderr_file = Path(tempfile.mktemp(prefix="sqr-restore-err-", dir="/tmp"))

    try:
        if args.fd_handoff:
            inodes, received_fds = receive_handoff_fds(Path(args.fd_handoff))
            for ino, fd in zip(inodes, received_fds):
                inherit_args.extend(["--inherit-fd", f"fd[{fd}]:socket:[{ino}]"])

        for dev_spec in args.external_dev or []:
            parts = dev_spec.split(":", 3)
            if len(parts) != 4:
                continue
            mnt_id_s, ino_s, flags_s, dev_path = parts
            orig_flags = int(flags_s)
            open_mode = orig_flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR)
            if orig_flags & os.O_NONBLOCK:
                open_mode |= os.O_NONBLOCK
            try:
                dfd = os.open(dev_path, open_mode)
            except OSError:
                try:
                    dfd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
                except OSError:
                    dfd = os.open("/dev/null", os.O_RDWR)
            os.set_inheritable(dfd, True)
            received_fds.append(dfd)
            inherit_args.extend(["--inherit-fd", f"fd[{dfd}]:file[{int(mnt_id_s):x}:{int(ino_s):x}]"])

        extra_flags = ["--shell-job", "--file-locks", "--tcp-established", "--restore-detached"]
        if args.ext_unix_sk:
            extra_flags.append("--ext-unix-sk")

        offset_sec = int(args.offset_sec)
        ns_pid = int(args.ns_pid) if args.ns_pid else 2

        # Inside the fresh PID namespace:
        #   - PID 1 = bash reaper
        #   - Bump `ns_last_pid` to 20000 so `criu restore` itself runs at PID 20001 and NEVER
        #     collides with any restored game thread TID (2, 3, 4, ..., 100+)!
        #   - `criu restore --restore-detached` restores the game at exact `ns_pid` (PID 2)
        #   - PID 1 writes return code to status_file and stays alive reaping until `ns_pid` exits!
        inner_restore_script = (
            'images="$1"; libdir="$2"; rcfile="$3"; errfile="$4"; nspid="$5"; shift 5; '
            'echo 20000 > /proc/sys/kernel/ns_last_pid 2>/dev/null || true; '
            'criu restore --images-dir "$images" --libdir "$libdir" --log-file restore.log -v4 "$@" 2>"$errfile"; '
            'rc=$?; '
            'echo "$rc" > "$rcfile"; '
            'if [ "$rc" -ne 0 ]; then exit "$rc"; fi; '
            'while kill -0 "$nspid" 2>/dev/null; do sleep 0.5; done; '
            'for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do '
            '  pgrep -x criu >/dev/null 2>&1 || break; sleep 0.05; '
            'done'
        )

        if offset_sec != 0:
            outer_script = (
                "umount -l /sys/kernel/tracing 2>/dev/null || true; "
                'offset="$1"; shift; '
                'exec unshare --time --monotonic "$offset" --boottime "$offset" -- '
                'unshare --pid --fork --mount-proc -- bash -c "$1" _ "${@:2}"'
            )
            cmd = [
                "unshare",
                "--mount",
                "--propagation",
                "slave",
                "--",
                "bash",
                "-c",
                outer_script,
                "_",
                str(offset_sec),
                inner_restore_script,
                str(images_dir),
                str(empty_plugins_dir),
                str(status_file),
                str(stderr_file),
                str(ns_pid),
                *extra_flags,
                *inherit_args,
            ]
        else:
            outer_script = (
                "umount -l /sys/kernel/tracing 2>/dev/null || true; "
                'exec unshare --pid --fork --mount-proc -- bash -c "$1" _ "${@:2}"'
            )
            cmd = [
                "unshare",
                "--mount",
                "--propagation",
                "slave",
                "--",
                "bash",
                "-c",
                outer_script,
                "_",
                inner_restore_script,
                str(images_dir),
                str(empty_plugins_dir),
                str(status_file),
                str(stderr_file),
                str(ns_pid),
                *extra_flags,
                *inherit_args,
            ]

        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=received_fds,
        )

        # Wait until criu restore writes its exit code to status_file (or proc exits)
        rc = -1
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if status_file.is_file():
                txt = status_file.read_text(encoding="utf-8", errors="ignore").strip()
                if txt:
                    try:
                        rc = int(txt)
                        break
                    except ValueError:
                        pass
            if proc.poll() is not None:
                rc = proc.returncode if proc.returncode is not None else -1
                break
            time.sleep(0.01)

        restore_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        reaper_host_pid = 0
        restored_host_pid = 0
        if rc == 0:
            reaper_host_pid, restored_host_pid = _find_game_host_pid_from_unshare(proc.pid, timeout=5.0)
    finally:
        for fd in received_fds:
            try:
                os.close(fd)
            except OSError:
                pass

    stderr_text = ""
    if stderr_file.is_file():
        stderr_text = stderr_file.read_text(encoding="utf-8", errors="replace")[-1500:]
    for p in (status_file, stderr_file):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass

    if args.chown_uid is not None and args.chown_gid is not None:
        _chown_tree(images_dir, args.chown_uid, args.chown_gid)

    restore_log_tail = ""
    restore_log = images_dir / "restore.log"
    if restore_log.is_file():
        try:
            lines = restore_log.read_text(encoding="utf-8", errors="replace").splitlines()
            err_lines = [ln for ln in lines if "Error" in ln or "Warn" in ln]
            restore_log_tail = "\n".join(err_lines[-25:] if err_lines else lines[-25:])
        except OSError:
            pass

    return _emit(
        {
            "ok": rc == 0 and restored_host_pid > 0,
            "returncode": rc,
            "pid": restored_host_pid,
            "ns_pid": int(args.ns_pid) if args.ns_pid else 2,
            "reaper_pid": reaper_host_pid,
            "criu_restore_ms": restore_ms,
            "inherited_sockets": len(received_fds),
            "stderr": stderr_text,
            "restore_log_errors": restore_log_tail,
        },
        0 if (rc == 0 and restored_host_pid > 0) else (rc if rc != 0 else 1),
    )


def _cmd_diag(args: argparse.Namespace) -> int:
    pid = int(args.pid)
    out: Dict[str, Any] = {"ok": True, "pid": pid}
    try:
        sc = Path(f"/proc/{pid}/syscall").read_text(encoding="utf-8", errors="replace").strip()
        out["syscall"] = sc
        parts = sc.split()
        if len(parts) >= 2:
            fd_num = int(parts[1], 16)
            out["arg0_fd"] = fd_num
            try:
                out["arg0_fd_target"] = os.readlink(f"/proc/{pid}/fd/{fd_num}")
            except OSError as exc:
                out["arg0_fd_target"] = f"<err: {exc}>"
    except OSError as exc:
        out["syscall_error"] = str(exc)
    try:
        out["wchan"] = Path(f"/proc/{pid}/wchan").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    if getattr(args, "bt", False):
        g = subprocess.run(
            ["gdb", "-batch", "-ex", "thread apply all bt 12", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=25,
        )
        matched = []
        for blk in g.stdout.split("\nThread "):
            if any(k in blk for k in ("dxvk-", "UnityGfx", "VkLayer", "vkWait", "vkAcquire", "vkQueue", "winevulkan", "xcb")):
                matched.append("Thread " + blk[:1600])
        out["bt"] = matched
        if g.stderr.strip():
            out["gdb_stderr"] = g.stderr[-400:]
    try:
        out["kstack"] = Path(f"/proc/{pid}/stack").read_text(encoding="utf-8", errors="replace").splitlines()[:15]
    except OSError:
        pass
    return _emit(out, 0)


def main() -> int:
    parser = argparse.ArgumentParser(description="SteamOS Quick Resume privileged CRIU helper")
    sub = parser.add_subparsers(dest="action", required=True)

    p_launch = sub.add_parser("launch", help="Launch a game inside isolated PID + mount ns")
    p_launch.add_argument("--uid", type=int, required=True)
    p_launch.add_argument("--gid", type=int, required=True)
    p_launch.add_argument("--cwd", required=True)
    p_launch.add_argument("--env-file", required=True)
    p_launch.add_argument("--delete-env-file", action="store_true")
    p_launch.add_argument("--log-file", required=True)
    p_launch.add_argument("cmd", nargs=argparse.REMAINDER)

    p_dump = sub.add_parser("dump", help="Run criu dump inside target PID + mount namespace")
    p_dump.add_argument("--pid", type=int, required=True)
    p_dump.add_argument("--ns-pid", type=int, default=None)
    p_dump.add_argument("--images-dir", required=True)
    p_dump.add_argument("--empty-plugins-dir", required=True)
    p_dump.add_argument("--external", action="append", default=[])
    p_dump.add_argument("--ext-unix-sk", action="store_true")
    p_dump.add_argument("--chown-uid", type=int, default=None)
    p_dump.add_argument("--chown-gid", type=int, default=None)

    p_restore = sub.add_parser("restore", help="Run criu restore inside fresh PID + time + mount ns")
    p_restore.add_argument("--images-dir", required=True)
    p_restore.add_argument("--empty-plugins-dir", required=True)
    p_restore.add_argument("--offset-sec", type=int, default=-1)
    p_restore.add_argument("--ns-pid", type=int, default=2)
    p_restore.add_argument("--fd-handoff", default=None)
    p_restore.add_argument("--ext-unix-sk", action="store_true")
    p_restore.add_argument("--external-dev", action="append", default=[])
    p_restore.add_argument("--chown-uid", type=int, default=None)
    p_restore.add_argument("--chown-gid", type=int, default=None)

    p_diag = sub.add_parser("diag", help="Read-only syscall/wchan/fd diagnostic for a process")
    p_diag.add_argument("--pid", type=int, required=True)
    p_diag.add_argument("--bt", action="store_true")

    args = parser.parse_args()
    if args.action == "launch":
        return _cmd_launch(args)
    if args.action == "dump":
        return _cmd_dump(args)
    if args.action == "restore":
        return _cmd_restore(args)
    if args.action == "diag":
        return _cmd_diag(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
