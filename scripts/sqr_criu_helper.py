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
import ctypes
import errno
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.wayland_proxy import _send_with_fds, receive_handoff_fds  # noqa: E402

# Linux TCP_REPAIR ABI constants (stable UAPI since Linux 3.5)
_TCP_INFO = getattr(socket, "TCP_INFO", 11)
_TCP_REPAIR = getattr(socket, "TCP_REPAIR", 19)
_TCP_REPAIR_QUEUE = getattr(socket, "TCP_REPAIR_QUEUE", 20)
_TCP_QUEUE_SEQ = getattr(socket, "TCP_QUEUE_SEQ", 21)
_TCP_REPAIR_OPTIONS = getattr(socket, "TCP_REPAIR_OPTIONS", 22)
_TCP_TIMESTAMP = getattr(socket, "TCP_TIMESTAMP", 24)
_TCP_REPAIR_WINDOW = getattr(socket, "TCP_REPAIR_WINDOW", 29)
_TCP_REPAIR_OFF = 0
_TCP_REPAIR_ON = 1
_TCP_REPAIR_OFF_NO_WP = -1
_TCP_NO_QUEUE = 0
_TCP_RECV_QUEUE = 1
_TCP_SEND_QUEUE = 2
_TCPOPT_MSS = 2
_TCPOPT_WINDOW = 3
_TCPOPT_SACK_PERM = 4
_TCPOPT_TIMESTAMP = 8
_TCPI_OPT_TIMESTAMPS = 1
_TCPI_OPT_SACK = 2
_TCPI_OPT_WSCALE = 4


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


def _build_userfaultfd_seccomp_snippet() -> str:
    """Return a compact Python snippet that installs a kernel SECCOMP_MODE_FILTER blocking
    `SYS_userfaultfd` on BOTH x86_64 (323) and i386/compat (374) with EPERM.

    64-bit `LD_PRELOAD` shims (`libsqr_steam_shim.so`) cannot load into 32-bit (`compat` /
    WoW64) Wine helper processes, allowing 32-bit Wine tasks to open `anon_inode:[userfaultfd]`
    and abort `criu dump`. A kernel seccomp filter is inherited across ALL 64-bit and 32-bit
    descendants and cleanly checkpointed/restored by CRIU 4.2+.
    """
    return (
        "\nimport ctypes as _c\n"
        "class _F(_c.Structure): _fields_=[('c',_c.c_uint16),('t',_c.c_uint8),('f',_c.c_uint8),('k',_c.c_uint32)]\n"
        "class _P(_c.Structure): _fields_=[('l',_c.c_uint16),('p',_c.POINTER(_F))]\n"
        "_ins=[_F(0x20,0,0,4),_F(0x15,1,0,0xC000003E),_F(0x15,3,5,0x40000003),"
        "_F(0x20,0,0,0),_F(0x15,4,3,323),_F(0x06,0,0,0x7FFF0000),"
        "_F(0x20,0,0,0),_F(0x15,1,0,374),_F(0x06,0,0,0x7FFF0000),_F(0x06,0,0,0x00050001)]\n"
        "_a=(_F*len(_ins))(*_ins)\n"
        "_p=_P(len(_ins),_a)\n"
        "libc.prctl(22, 2, _c.byref(_p), 0, 0)\n"
    )


def _read_sysctl(path: str) -> Optional[str]:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None


def _write_sysctl(path: str, value: str) -> bool:
    try:
        Path(path).write_text(f"{value}\n", encoding="utf-8")
        return True
    except OSError:
        return False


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
    seccomp_part = (
        _build_userfaultfd_seccomp_snippet()
        if child_env.get("SQR_DISABLE_USERFAULTFD") == "1"
        else ""
    )
    subreaper_trampoline = (
        "import ctypes, os, sys; "
        "uid, gid = sys.argv[1], sys.argv[2]; "
        "os.setsid(); "
        'libc = ctypes.CDLL("libc.so.6"); '
        "libc.prctl(36, 1, 0, 0, 0); "
        "libc.unshare(0x08000000); "
        + seccomp_part
        + 'os.execvp("setpriv", ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--init-groups", "--", *sys.argv[3:]])'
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


def _collect_tree_pids(root_pid: int) -> List[int]:
    """Return `root_pid` and all descendant host PIDs."""
    children: Dict[int, List[int]] = {}
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return [root_pid]
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            ppid = int(stat_text[rparen + 2 :].split()[1])
            children.setdefault(ppid, []).append(pid)
        except (OSError, ValueError, IndexError):
            continue
    out: List[int] = []
    seen: Set[int] = set()
    q: Deque[int] = deque([root_pid])
    while q:
        cur = q.popleft()
        if cur not in seen:
            seen.add(cur)
            out.append(cur)
            q.extend(children.get(cur, ()))
    return out


def _read_netlink_inodes() -> Set[int]:
    """Parse `/proc/net/netlink` and return all open AF_NETLINK socket inodes."""
    inodes: Set[int] = set()
    try:
        lines = Path("/proc/net/netlink").read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return inodes
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 10 and parts[9].isdigit():
            inodes.add(int(parts[9]))
        elif len(parts) >= 9 and parts[-1].isdigit():
            inodes.add(int(parts[-1]))
    return inodes


def _drain_tree_netlink_sockets(root_pid: int) -> Dict[str, int]:
    """Drain unread packets from all AF_NETLINK sockets in `root_pid`'s process tree.

    In SteamOS Gaming Mode, Steam Input / Gamescope / udev emit `NETLINK_KOBJECT_UEVENT`
    hotplug broadcasts (virtual controllers, uinput, action-set switches). Wine's
    `winebus.sys` / `services.exe` and SDL2 keep AF_NETLINK sockets open; any unread
    bytes in their kernel receive queue cause CRIU (`criu/sk-netlink.c:77`) to abort with:
        `Error (criu/sk-netlink.c:77): netlink: The socket has data to read`

    Using Linux `pidfd_open(2)` + `pidfd_getfd(2)` (kernel 5.6+), root duplicates each
    target AF_NETLINK fd and drains queued packets non-blockingly (`MSG_DONTWAIT`)
    while leaving the socket open and intact for CRIU to dump & restore natively.
    """
    stats = {"netlink_sockets": 0, "drained_packets": 0, "drained_bytes": 0, "errors": 0}
    netlink_inodes = _read_netlink_inodes()
    if not netlink_inodes:
        return stats

    # Linux x86_64 syscall numbers for pidfd_open(434) and pidfd_getfd(438)
    SYS_PIDFD_OPEN = 434
    SYS_PIDFD_GETFD = 438
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.syscall.restype = ctypes.c_long
    except OSError:
        return stats

    pids = _collect_tree_pids(root_pid)
    drained_inodes: Set[int] = set()
    for pid in pids:
        fd_dir = Path(f"/proc/{pid}/fd")
        try:
            fd_entries = list(fd_dir.iterdir())
        except OSError:
            continue

        matching_fds: List[tuple[int, int]] = []
        for entry in fd_entries:
            if not entry.name.isdigit():
                continue
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if not (target.startswith("socket:[") and target.endswith("]")):
                continue
            try:
                ino = int(target[8:-1])
            except ValueError:
                continue
            if ino in netlink_inodes and ino not in drained_inodes:
                matching_fds.append((int(entry.name), ino))

        if not matching_fds:
            continue

        pidfd = int(libc.syscall(ctypes.c_long(SYS_PIDFD_OPEN), ctypes.c_int(pid), ctypes.c_uint(0)))
        if pidfd < 0:
            stats["errors"] += 1
            continue
        try:
            for fd_num, ino in matching_fds:
                if ino in drained_inodes:
                    continue
                dup_fd = int(
                    libc.syscall(
                        ctypes.c_long(SYS_PIDFD_GETFD),
                        ctypes.c_int(pidfd),
                        ctypes.c_int(fd_num),
                        ctypes.c_uint(0),
                    )
                )
                if dup_fd < 0:
                    stats["errors"] += 1
                    continue
                drained_inodes.add(ino)
                stats["netlink_sockets"] += 1
                try:
                    sock_obj = socket.socket(fileno=dup_fd)
                    try:
                        for _ in range(2048):
                            try:
                                data = sock_obj.recv(65536, socket.MSG_DONTWAIT)
                            except OSError as exc:
                                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                                    break
                                stats["errors"] += 1
                                break
                            if not data:
                                break
                            stats["drained_packets"] += 1
                            stats["drained_bytes"] += len(data)
                    finally:
                        sock_obj.close()
                except OSError:
                    try:
                        os.close(dup_fd)
                    except OSError:
                        pass
                    stats["errors"] += 1
        finally:
            try:
                os.close(pidfd)
            except OSError:
                pass

    return stats


def _cmd_dump(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "dump requires root"}, 1)

    images_dir = Path(args.images_dir)
    empty_plugins_dir = Path(args.empty_plugins_dir)
    empty_plugins_dir.mkdir(parents=True, exist_ok=True)

    ns_pid = args.ns_pid
    if ns_pid is not None and ns_pid > 0:
        base_cmd: List[str] = [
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
            "--skip-in-flight",
            "--link-remap",
            "--ghost-limit",
            "128M",
            "--log-file",
            "dump.log",
            "-v4",
        ]
    else:
        base_cmd = [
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
            "--skip-in-flight",
            "--link-remap",
            "--ghost-limit",
            "128M",
            "--log-file",
            "dump.log",
            "-v4",
        ]
    if args.ext_unix_sk:
        base_cmd.append("--ext-unix-sk")
    for ext in args.external or []:
        base_cmd.extend(["--external", ext])

    total_drain = {"netlink_sockets": 0, "drained_packets": 0, "drained_bytes": 0, "errors": 0}
    max_attempts = 3
    attempts = 0
    res: Optional[subprocess.CompletedProcess[str]] = None
    dump_ms = 0.0
    dump_log_tail = ""
    used_tcp_close = False

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        if images_dir.exists():
            shutil.rmtree(images_dir)
        images_dir.mkdir(parents=True, exist_ok=True)

        # Drain AF_NETLINK receive queues right before `criu dump` (fixes Gaming Mode uevent error)
        dstat = _drain_tree_netlink_sockets(args.pid)
        total_drain["netlink_sockets"] = max(total_drain["netlink_sockets"], dstat["netlink_sockets"])
        total_drain["drained_packets"] += dstat["drained_packets"]
        total_drain["drained_bytes"] += dstat["drained_bytes"]
        total_drain["errors"] += dstat["errors"]

        criu_cmd = list(base_cmd)
        if used_tcp_close:
            # Replace --tcp-established with --tcp-close only on fallback for broken external TCP sockets
            criu_cmd = [("--tcp-close" if tok == "--tcp-established" else tok) for tok in criu_cmd]

        t0 = time.perf_counter()
        res = subprocess.run(criu_cmd, capture_output=True, text=True)
        dump_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        dump_log_tail = ""
        dump_log = images_dir / "dump.log"
        if dump_log.is_file():
            try:
                lines = dump_log.read_text(encoding="utf-8", errors="replace").splitlines()
                err_lines = [ln for ln in lines if "Error" in ln or "Warn" in ln]
                dump_log_tail = "\n".join(err_lines[-45:] if err_lines else lines[-45:])
            except OSError:
                pass

        if res.returncode == 0:
            break

        # Retry automatically if a netlink uevent arrived during the dump window
        if "sk-netlink.c" in dump_log_tail or "netlink: The socket has data to read" in dump_log_tail:
            if attempt < max_attempts:
                time.sleep(0.05)
                continue

        # Retry once with --tcp-close if an external remote TCP socket failed TCP_REPAIR
        if (
            not used_tcp_close
            and attempt < max_attempts
            and ("sk-inet.c" in dump_log_tail or "sk-tcp.c" in dump_log_tail)
            and "57343" not in dump_log_tail
        ):
            used_tcp_close = True
            time.sleep(0.05)
            continue

        break

    assert res is not None
    if args.chown_uid is not None and args.chown_gid is not None:
        _chown_tree(images_dir, args.chown_uid, args.chown_gid)

    return _emit(
        {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "criu_dump_ms": dump_ms,
            "attempts": attempts,
            "netlink_drain": total_drain,
            "used_tcp_close_fallback": used_tcp_close,
            "stderr": res.stderr[-2500:],
            "dump_log_errors": dump_log_tail,
        },
        0 if res.returncode == 0 else res.returncode,
    )


_CRIU_IMG_COMMON = 0x54564319
_CRIU_IMG_SERVICE = 0x55105940


def _read_pb_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, pos
        shift += 7
        if shift > 63:
            raise ValueError("malformed protobuf varint")
    raise ValueError("truncated protobuf varint")


def _parse_pb_fields(payload: bytes) -> Dict[int, List[Any]]:
    """Minimal zero-dependency protobuf wire-format decoder for CRIU `.img` entries."""
    out: Dict[int, List[Any]] = {}
    pos = 0
    n = len(payload)
    while pos < n:
        tag, pos = _read_pb_varint(payload, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_pb_varint(payload, pos)
            out.setdefault(field_num, []).append(val)
        elif wire_type == 1:
            if pos + 8 > n:
                break
            out.setdefault(field_num, []).append(payload[pos : pos + 8])
            pos += 8
        elif wire_type == 2:
            ln, pos = _read_pb_varint(payload, pos)
            if pos + ln > n:
                break
            out.setdefault(field_num, []).append(payload[pos : pos + ln])
            pos += ln
        elif wire_type == 5:
            if pos + 4 > n:
                break
            out.setdefault(field_num, []).append(payload[pos : pos + 4])
            pos += 4
        else:
            break
    return out


def _read_criu_pb_entries(img_path: Path) -> List[bytes]:
    """Read raw protobuf entry payloads from a CRIU v1.0 or v1.1 `.img` file."""
    if not img_path.is_file():
        return []
    raw = img_path.read_bytes()
    if len(raw) < 4:
        return []
    pos = 4
    magic0 = struct.unpack_from("<I", raw, 0)[0]
    if magic0 in (_CRIU_IMG_COMMON, _CRIU_IMG_SERVICE):
        if len(raw) < 8:
            return []
        pos = 8
    entries: List[bytes] = []
    n = len(raw)
    while pos + 4 <= n:
        sz = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        if pos + sz > n:
            break
        entries.append(raw[pos : pos + sz])
        pos += sz
    return entries


def _collect_ghost_remap_paths(images_dir: Path) -> List[Path]:
    """Return exact host `<orig_path>.cr.<hex_remap_id>.ghost` paths CRIU will create on restore."""
    remap_img = images_dir / "remap-fpath.img"
    files_img = images_dir / "files.img"
    reg_img = images_dir / "reg-files.img"
    if not remap_img.is_file() or (not files_img.is_file() and not reg_img.is_file()):
        return []

    ghost_remaps: List[tuple[int, int]] = []
    needed_orig_ids: Set[int] = set()
    try:
        for payload in _read_criu_pb_entries(remap_img):
            fields = _parse_pb_fields(payload)
            orig_ids = fields.get(1)
            remap_ids = fields.get(2)
            rtypes = fields.get(3)
            if not orig_ids or not remap_ids:
                continue
            # remap_type: 0=LINKED, 1=GHOST, 2=PROCFS
            rtype = int(rtypes[0]) if rtypes else 0
            if rtype == 1:
                oid = int(orig_ids[0])
                rid = int(remap_ids[0])
                ghost_remaps.append((oid, rid))
                needed_orig_ids.add(oid)
    except Exception:
        return []

    if not ghost_remaps:
        return []

    orig_names: Dict[int, str] = {}
    # CRIU 3.x/4.x stores regular files in `files.img` as `file_entry { 1:type=1(REG), 2:id, 3:reg { 6:name } }`
    if files_img.is_file():
        try:
            for payload in _read_criu_pb_entries(files_img):
                fields = _parse_pb_fields(payload)
                ftypes = fields.get(1)
                ids = fields.get(2)
                regs = fields.get(3)
                if not ftypes or int(ftypes[0]) != 1 or not ids or not regs:
                    continue
                fid = int(ids[0])
                if fid not in needed_orig_ids or not isinstance(regs[0], (bytes, bytearray)):
                    continue
                reg_fields = _parse_pb_fields(bytes(regs[0]))
                names = reg_fields.get(6)
                if names and isinstance(names[0], (bytes, bytearray)):
                    orig_names[fid] = bytes(names[0]).decode("utf-8", errors="surrogateescape")
        except Exception:
            pass

    # Fallback for legacy `reg-files.img`
    if len(orig_names) < len(needed_orig_ids) and reg_img.is_file():
        try:
            for payload in _read_criu_pb_entries(reg_img):
                fields = _parse_pb_fields(payload)
                ids = fields.get(1)
                names = fields.get(6)
                if not ids or not names:
                    continue
                fid = int(ids[0])
                if fid in needed_orig_ids and fid not in orig_names and isinstance(names[0], (bytes, bytearray)):
                    orig_names[fid] = bytes(names[0]).decode("utf-8", errors="surrogateescape")
        except Exception:
            pass

    out: List[Path] = []
    seen: Set[str] = set()
    for oid, rid in ghost_remaps:
        name = orig_names.get(oid, "")
        if not name or name in (".", "/"):
            continue
        rel = name
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if not rel or ".." in Path(rel).parts:
            continue
        abs_orig = Path("/") / rel
        ghost_path = Path(f"{abs_orig}.cr.{rid:x}.ghost")
        key = str(ghost_path)
        if key not in seen:
            seen.add(key)
            out.append(ghost_path)
    return out


def _prepare_ghost_remap_paths(
    images_dir: Path,
    chown_uid: Optional[int] = None,
    chown_gid: Optional[int] = None,
) -> Dict[str, Any]:
    """Clear stale `.cr.<hex>.ghost` leftovers and ensure ghost parent dirs exist before `criu restore`.

    Prevents CRIU `files-reg.c:467: Can't create ghost regfile: File exists` (when an earlier
    crashed/killed restore left `<path>.cr.<id>.ghost` on persistent storage such as Steam's
    Fossilize `shadercache/.../fozpipelinesv6/` directory) as well as `ENOENT` when a temp
    bucket/subdir was removed between suspend and restore.
    """
    ghost_paths = _collect_ghost_remap_paths(images_dir)
    removed: List[str] = []
    created_dirs: List[str] = []
    for gp in ghost_paths:
        if ".cr." not in gp.name or not gp.name.endswith(".ghost"):
            continue
        try:
            if gp.is_symlink() or (gp.exists() and not gp.is_dir()):
                gp.unlink()
                removed.append(str(gp))
        except OSError:
            pass
        parent = gp.parent
        if not parent.exists():
            try:
                # Find nearest existing ancestor so newly recreated directories inherit proper ownership
                missing_chain: List[Path] = []
                cur = parent
                while not cur.exists() and cur != cur.parent:
                    missing_chain.append(cur)
                    cur = cur.parent
                anc_uid = chown_uid
                anc_gid = chown_gid
                if cur.exists():
                    try:
                        st = cur.stat()
                        anc_uid = st.st_uid
                        anc_gid = st.st_gid
                    except OSError:
                        pass
                parent.mkdir(parents=True, exist_ok=True)
                if anc_uid is not None and anc_gid is not None:
                    for d in reversed(missing_chain):
                        try:
                            os.chown(d, anc_uid, anc_gid)
                        except OSError:
                            pass
                created_dirs.append(str(parent))
            except OSError:
                pass
    return {
        "ghost_paths": [str(p) for p in ghost_paths],
        "removed_stale_ghosts": removed,
        "created_parent_dirs": created_dirs,
    }


def _cleanup_ghost_remap_paths(ghost_paths: Sequence[str]) -> int:
    """Remove any leftover `.cr.<hex>.ghost` files after a failed/killed `criu restore`."""
    cleaned = 0
    for s in ghost_paths:
        gp = Path(s)
        if ".cr." not in gp.name or not gp.name.endswith(".ghost"):
            continue
        try:
            if gp.is_symlink() or (gp.exists() and not gp.is_dir()):
                gp.unlink()
                cleaned += 1
        except OSError:
            pass
    return cleaned


def _cmd_restore(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "restore requires root"}, 1)

    images_dir = Path(args.images_dir)
    empty_plugins_dir = Path(args.empty_plugins_dir)
    empty_plugins_dir.mkdir(parents=True, exist_ok=True)

    ghost_prep = _prepare_ghost_remap_paths(
        images_dir,
        chown_uid=args.chown_uid,
        chown_gid=args.chown_gid,
    )

    received_fds: List[int] = []
    inherit_args: List[str] = []
    status_file = Path(tempfile.mktemp(prefix="sqr-restore-rc-", dir="/tmp"))
    stderr_file = Path(tempfile.mktemp(prefix="sqr-restore-err-", dir="/tmp"))
    saved_nonlocal_sysctls: List[tuple[str, str]] = []

    try:
        # Temporarily enable IPv4/IPv6 ip_nonlocal_bind during `--tcp-established` restore so
        # dead pre-reboot internet sockets (e.g. rotated RFC 4941 IPv6 privacy addresses or
        # changed Wi-Fi DHCP IPs) don't abort `soccr` with EADDRNOTAVAIL while preserving
        # live `127.0.0.1` SteamIpcProxy TCP sockets!
        if not getattr(args, "tcp_close", False):
            for spath in (
                "/proc/sys/net/ipv4/ip_nonlocal_bind",
                "/proc/sys/net/ipv6/ip_nonlocal_bind",
            ):
                orig_val = _read_sysctl(spath)
                if orig_val is not None and orig_val != "1":
                    if _write_sysctl(spath, "1"):
                        saved_nonlocal_sysctls.append((spath, orig_val))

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

        extra_flags = [
            "--shell-job",
            "--file-locks",
            "--link-remap",
            "--tcp-close" if getattr(args, "tcp_close", False) else "--tcp-established",
            "--restore-detached",
        ]
        if args.ext_unix_sk:
            extra_flags.append("--ext-unix-sk")

        offset_sec = int(args.offset_sec)
        boottime_offset_sec = (
            int(args.boottime_offset_sec)
            if args.boottime_offset_sec is not None
            else offset_sec
        )
        ns_pid = int(args.ns_pid) if args.ns_pid else 2

        # Inside the fresh PID namespace:
        #   - PID 1 = bash reaper
        #   - Dynamically pick `criu_start_pid` ABOVE every restored PID/TID in `images_dir`
        #     (`core-<tid>.img`) so `criu restore` NEVER collides with or runs below restored
        #     PIDs even across repeated multi-cycle suspends & resumes!
        #   - `criu restore --restore-detached` restores the game at exact `ns_pid` (PID 2)
        #   - PID 1 writes return code to status_file and stays alive reaping until `ns_pid` exits!
        max_img_pid = 2000
        try:
            for cf in images_dir.glob("core-*.img"):
                tok = cf.stem[5:]
                if tok.isdigit():
                    max_img_pid = max(max_img_pid, int(tok))
        except OSError:
            pass
        criu_start_pid = max(20000, max_img_pid + 500)
        if criu_start_pid > 3500000:
            criu_start_pid = 20000

        inner_restore_script = (
            'images="$1"; libdir="$2"; rcfile="$3"; errfile="$4"; nspid="$5"; startpid="$6"; shift 6; '
            'echo "$startpid" > /proc/sys/kernel/ns_last_pid 2>/dev/null || true; '
            'criu restore --images-dir "$images" --libdir "$libdir" --log-file restore.log -v4 "$@" 2>"$errfile"; '
            'rc=$?; '
            'echo "$rc" > "$rcfile"; '
            'if [ "$rc" -ne 0 ]; then exit "$rc"; fi; '
            'while kill -0 "$nspid" 2>/dev/null; do sleep 0.5; done; '
            'for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do '
            '  pgrep -x criu >/dev/null 2>&1 || break; sleep 0.05; '
            'done'
        )

        if offset_sec != 0 or boottime_offset_sec != 0:
            outer_script = (
                "umount -l /sys/kernel/tracing 2>/dev/null || true; "
                'mono_offset="$1"; boot_offset="$2"; shift 2; '
                'exec unshare --time --monotonic "$mono_offset" --boottime "$boot_offset" -- '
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
                str(boottime_offset_sec),
                inner_restore_script,
                str(images_dir),
                str(empty_plugins_dir),
                str(status_file),
                str(stderr_file),
                str(ns_pid),
                str(criu_start_pid),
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
                str(criu_start_pid),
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
        else:
            # Never leak a hung `criu restore` process tree in RAM if restore failed or timed out!
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
            # Sweep any `.cr.<hex>.ghost` files left behind if criu restore crashed/was killed
            _cleanup_ghost_remap_paths(ghost_prep.get("ghost_paths") or [])
    finally:
        for spath, orig_val in saved_nonlocal_sysctls:
            _write_sysctl(spath, orig_val)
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
            restore_log_tail = "\n".join(err_lines[-45:] if err_lines else lines[-45:])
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
            "ghost_prep": {
                "total": len(ghost_prep.get("ghost_paths") or []),
                "removed_stale": len(ghost_prep.get("removed_stale_ghosts") or []),
                "created_dirs": len(ghost_prep.get("created_parent_dirs") or []),
            },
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
        out["comm"] = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    try:
        out["wchan"] = Path(f"/proc/{pid}/wchan").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    # Collect per-thread comm + wchan + syscall (prioritizing main/graphics/audio/IO threads over idle worker pools!)
    threads_summary: List[Dict[str, str]] = []
    worker_summary: List[Dict[str, str]] = []
    task_dir = Path(f"/proc/{pid}/task")
    total_threads = 0
    if task_dir.is_dir():
        for tdir in sorted(task_dir.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 9999999):
            if not tdir.name.isdigit():
                continue
            total_threads += 1
            try:
                tcomm = (tdir / "comm").read_text(encoding="utf-8", errors="replace").strip()
                twchan = (tdir / "wchan").read_text(encoding="utf-8", errors="replace").strip()
                tsc = (tdir / "syscall").read_text(encoding="utf-8", errors="replace").strip().split()[:4]
                tstate = ""
                try:
                    st_raw = (tdir / "stat").read_text(encoding="utf-8", errors="ignore")
                    rp = st_raw.rfind(")")
                    if rp >= 0:
                        tstate = st_raw[rp + 2 :].split()[0]
                except (OSError, IndexError):
                    pass
                item = {"tid": tdir.name, "comm": tcomm, "state": tstate, "wchan": twchan, "sc": " ".join(tsc)}
                is_worker_pool = (
                    tstate != "R"
                    and tcomm.startswith(("Job.Worker", "Background Job", "AssetGarbageCol", "dxvk-shader-", "Background Work", "Foreground Work"))
                    and twchan in ("futex_do_wait", "futex_wait_multiple")
                )
                if is_worker_pool:
                    if len(worker_summary) < 8:
                        worker_summary.append(item)
                else:
                    if tstate == "R":
                        threads_summary.insert(0, item)
                    elif len(threads_summary) < 96:
                        threads_summary.append(item)
            except OSError:
                continue
    out["total_threads"] = total_threads
    combined_threads = threads_summary + worker_summary
    if combined_threads:
        out["threads"] = combined_threads
    if getattr(args, "bt", False):
        # If target runs in a child PID namespace, enter its PID+mount ns so gdb resolves all threads reliably!
        ns_pid_val = pid
        try:
            for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("NSpid:"):
                    toks = [int(t) for t in line.split()[1:] if t.isdigit()]
                    if len(toks) >= 2:
                        ns_pid_val = toks[-1]
                    break
        except OSError:
            pass
        gdb_exprs = [
            "set pagination off",
            'printf "SQR_LOCK_BEGIN\\n"',
            'printf "SQR_GDI_DISP=%p\\n", *(void**)&gdi_display',
            'printf "SQR_GDI_LOCK=%p\\n", *(void**)((char*)(*(void**)&gdi_display) + 0x950)',
            'printf "SQR_LOCK_LEVEL=%d SQR_LOCK_THREAD=0x%lx SQR_LOCK_MUTEX_OWNER=%d\\n", '
            '*(int*)(*(char**)((char*)(*(void**)&gdi_display) + 0x950) + 0x34), '
            '*(unsigned long*)(*(char**)((char*)(*(void**)&gdi_display) + 0x950) + 0x38), '
            '*(int*)(*(char**)(*(char**)((char*)(*(void**)&gdi_display) + 0x950)) + 8)',
            'printf "SQR_WIN_DATA_LOCK=%d SQR_WIN_DATA_COUNT=%u SQR_WIN_DATA_OWNER=%d\\n", '
            '*(int*)&win_data_mutex, '
            '*(unsigned int*)((char*)&win_data_mutex + 4), '
            '*(int*)((char*)&win_data_mutex + 8)',
            'printf "SQR_ERR_MUTEX_OWNER=%d SQR_ERR_LOCKED=%d SQR_ERR_CB=%p SQR_ERR_DISP=%p\\n", '
            '*(int*)((char*)&error_mutex + 8), '
            '*(int*)&err_locked_display, '
            '*(void**)&err_callback, '
            '*(void**)&err_callback_display',
            'printf "SQR_DPY_STATE req=%lu last_req=%lu in_ifevent=%d ifevent_thr=0x%lx err_thrs=%p\\n", '
            '*(unsigned long*)((char*)(*(void**)&gdi_display) + 0x98), '
            '*(unsigned long*)((char*)(*(void**)&gdi_display) + 0x90), '
            '*(int*)((char*)(*(void**)&gdi_display) + 0x1260), '
            '*(unsigned long*)((char*)(*(void**)&gdi_display) + 0x1268), '
            '*(void**)((char*)(*(void**)&gdi_display) + 0x1248)',
            'printf "SQR_XLOCK_SEQ=%u\\n", *(unsigned int*)&sqr_xlock_seq',
            'printf "SQR_XLOCK_RING_BEGIN\\n"',
            "x/128gx &sqr_xlock_ring",
            'printf "SQR_XLOCK_RING_END\\n"',
            'printf "SQR_THREADS_BEGIN\\n"',
            "info threads",
            'printf "SQR_BT_BEGIN\\n"',
            "thread apply all bt 16",
        ]
        gdb_base: List[str] = ["gdb", "-batch"]
        for expr in gdb_exprs:
            gdb_base.extend(["-ex", expr])
        if ns_pid_val != pid:
            gdb_cmd = [
                "nsenter",
                f"--pid=/proc/{pid}/ns/pid",
                f"--mount=/proc/{pid}/ns/mnt",
                "--",
                *gdb_base,
                "-p",
                str(ns_pid_val),
            ]
        else:
            gdb_cmd = [*gdb_base, "-p", str(pid)]
        g = subprocess.run(
            gdb_cmd,
            capture_output=True,
            text=True,
            timeout=25,
        )
        stdout_text = g.stdout or ""
        x11_lock_lines = [
            ln.strip()
            for ln in stdout_text.splitlines()
            if ln.strip().startswith(
                ("SQR_GDI_", "SQR_LOCK_", "SQR_WIN_DATA_", "SQR_ERR_", "SQR_DPY_", "SQR_XLOCK_SEQ=")
            )
            and ln.strip() != "SQR_LOCK_BEGIN"
        ]
        if "SQR_XLOCK_RING_BEGIN\n" in stdout_text and "SQR_XLOCK_RING_END\n" in stdout_text:
            ring_raw = stdout_text.split("SQR_XLOCK_RING_BEGIN\n", 1)[1].split("SQR_XLOCK_RING_END\n", 1)[0]
            qwords: List[int] = []
            for rln in ring_raw.splitlines():
                if ":" not in rln:
                    continue
                rhs = rln.split(":", 1)[1]
                for tok in rhs.split():
                    if tok.startswith("0x"):
                        try:
                            qwords.append(int(tok, 16))
                        except ValueError:
                            pass
            ring_entries: List[tuple[int, str]] = []
            for idx_e in range(min(32, len(qwords) // 4)):
                q0, q1, q2, q3 = qwords[idx_e * 4 : idx_e * 4 + 4]
                seq_v = q0 & 0xFFFFFFFF
                if seq_v == 0:
                    continue
                tid_v = (q0 >> 32) & 0xFFFFFFFF
                op_c = chr(q1 & 0xFF) if 32 <= (q1 & 0xFF) < 127 else "?"
                lvl_u = (q1 >> 32) & 0xFFFFFFFF
                lvl_v = lvl_u - 0x100000000 if lvl_u >= 0x80000000 else lvl_u
                ring_entries.append(
                    (seq_v, f"SQR_XLOCK[{seq_v}] tid={tid_v} op={op_c} lvl={lvl_v} dpy=0x{q2:x} ret=0x{q3:x}")
                )
            for _sq, fmt in sorted(ring_entries)[-24:]:
                x11_lock_lines.append(fmt)
        if x11_lock_lines:
            out["x11_lock"] = x11_lock_lines
        if "SQR_THREADS_BEGIN\n" in stdout_text:
            th_part = stdout_text.split("SQR_THREADS_BEGIN\n", 1)[1]
            if "SQR_BT_BEGIN\n" in th_part:
                th_part = th_part.split("SQR_BT_BEGIN\n", 1)[0]
            gdb_th_lines = [
                ln.strip()[:160]
                for ln in th_part.splitlines()
                if "LWP " in ln
            ]
            if gdb_th_lines:
                out["gdb_threads"] = gdb_th_lines[:96]
        bt_section = (
            stdout_text.split("SQR_BT_BEGIN\n", 1)[1]
            if "SQR_BT_BEGIN\n" in stdout_text
            else stdout_text
        )
        priority_bt: List[str] = []
        secondary_bt: List[str] = []
        blocks = bt_section.split("\nThread ")
        for idx_blk, blk in enumerate(blocks):
            if idx_blk == 0:
                continue
            is_main = blk.startswith("1 ")
            is_idle_pool = (
                not is_main
                and any(
                    idle_k in blk
                    for idle_k in ("\"dxvk-shader-", "\"Background Work", "\"Foreground Work", "\"IOThreadPool", "\"BinkAsy")
                )
                and ("NtWaitForAlertByThreadId" in blk or "fsync_wait_objects" in blk)
            )
            is_hot = (
                is_main
                or any(
                    hot_k in blk
                    for hot_k in (
                        "winex11",
                        "win32u",
                        "libX11",
                        "libxcb",
                        "XOpenIM",
                        "xim",
                        "XIM",
                        "libdbus",
                        "libudev",
                        "winebus",
                        "server_call",
                        "FT_",
                        "FcConfig",
                        "pthread_mutex_lock",
                        "VkLayer",
                        "dxvk-submit",
                        "vkWait",
                        "vkAcquire",
                        "vkQueue",
                        "winevulkan",
                        "wsi_",
                        "CreateSwapchain",
                        "SqrIpc",
                        "RenderThread",
                        "RHIThread",
                        "UnityGfx",
                        "winepulse",
                        "libpulse",
                        "pa_mainloop",
                        "FMOD",
                        "audio_client",
                        "mmdevapi",
                    )
                )
                or (
                    not is_idle_pool
                    and not any(
                        sleep_k in blk
                        for sleep_k in (
                            "NtWaitForAlertByThreadId",
                            "fsync_wait_objects",
                            "pthread_cond_wait",
                            "poll (",
                            "__poll",
                            "epoll_wait",
                        )
                    )
                )
            )
            entry = "Thread " + blk[:1600]
            if is_hot:
                if len(priority_bt) < 20:
                    priority_bt.append(entry)
            elif not is_idle_pool and any(
                k in blk for k in ("audio_client", "winepulse", "FMOD", "steamclient", "GameThread")
            ):
                if len(secondary_bt) < 8:
                    secondary_bt.append(entry)
        out["bt"] = (priority_bt + secondary_bt)[:24]
        if g.stderr.strip():
            out["gdb_stderr"] = g.stderr[-400:]
    try:
        out["kstack"] = Path(f"/proc/{pid}/stack").read_text(encoding="utf-8", errors="replace").splitlines()[:15]
    except OSError:
        pass
    try:
        special_fds: List[str] = []
        fd_dir = Path(f"/proc/{pid}/fd")
        if fd_dir.is_dir():
            for entry in sorted(fd_dir.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 999999):
                try:
                    tgt = os.readlink(entry)
                except OSError:
                    continue
                if tgt.startswith(("socket:", "pipe:", "anon_inode:", "/dev/")) and tgt != "/dev/null":
                    special_fds.append(f"{entry.name}->{tgt}")
                    if len(special_fds) >= 32:
                        break
        if special_fds:
            out["special_fds"] = special_fds
    except OSError:
        pass
    try:
        key_maps: List[str] = []
        seen_paths: set[str] = set()
        for line in Path(f"/proc/{pid}/maps").read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split(None, 5)
            if len(parts) < 6:
                continue
            mpath = parts[5].strip()
            if not mpath.startswith("/") or mpath in seen_paths:
                continue
            low = mpath.lower()
            if any(
                tok in low
                for tok in (
                    "libx11",
                    "libxcb",
                    "winex11",
                    "win32u",
                    "mangohud",
                    "gameoverlay",
                    "fossilize",
                    "libsqr_",
                    "vk_layer",
                    "gamescope",
                    "pressure-vessel",
                    "steamrt",
                    "libglx",
                    "libvulkan_radeon",
                    "winepulse",
                    "libpulse",
                    "mmdevapi",
                    "unityplayer",
                    "fmod",
                    "ntdll",
                )
            ):
                seen_paths.add(mpath)
                key_maps.append(f"{parts[0].split('-')[0]}:{mpath}")
                if len(key_maps) >= 48:
                    break
        if key_maps:
            out["key_maps"] = key_maps
    except OSError:
        pass
    return _emit(out, 0)


def _cmd_ping(_args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        return _emit({"ok": False, "euid": os.geteuid(), "error": "helper requires root"}, 1)
    return _emit({"ok": True, "euid": 0}, 0)


_GAMEPAD_HID_VENDORS = {
    "000028DE",  # Valve (Steam Controller / Steam Deck / Steam Virtual)
    "00002DC8",  # 8BitDo
    "0000045E",  # Microsoft (Xbox controllers)
    "0000054C",  # Sony (DualShock / DualSense)
    "0000057E",  # Nintendo (Switch Pro / Joy-Con)
    "00000F0D",  # Hori
    "000020D6",  # PowerA
    "00000E6F",  # PDP
}
_GAMEPAD_NAME_TOKENS = (
    "controller",
    "gamepad",
    "xbox",
    "x-box",
    "joystick",
    "dualsense",
    "dualshock",
    "8bitdo",
    "pro controller",
    "steam virtual",
)
_NON_GAMEPAD_TOKENS = ("mouse", "keyboard", "kbd", "touchpad", "headset", "audio")


def _find_gamepad_hidraw_syspaths() -> List[str]:
    """Return `/sys/class/hidraw/hidrawN` paths belonging to gamepads/controllers (never mice/keyboards)."""
    out: List[str] = []
    hid_root = Path("/sys/class/hidraw")
    if not hid_root.is_dir():
        return out
    for entry in sorted(hid_root.iterdir()):
        if not entry.name.startswith("hidraw"):
            continue
        uevent = entry / "device" / "uevent"
        try:
            txt = uevent.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        hid_id = ""
        hid_name = ""
        for line in txt.splitlines():
            if line.startswith("HID_ID="):
                hid_id = line.split("=", 1)[1].strip().upper()
            elif line.startswith("HID_NAME="):
                hid_name = line.split("=", 1)[1].strip()
        low_name = hid_name.lower()
        if any(tok in low_name for tok in _NON_GAMEPAD_TOKENS):
            continue
        vendor = hid_id.split(":")[1] if hid_id.count(":") >= 2 else ""
        if vendor in _GAMEPAD_HID_VENDORS or any(tok in low_name for tok in _GAMEPAD_NAME_TOKENS):
            try:
                out.append(str(entry.resolve()))
            except OSError:
                out.append(str(entry))
    return out


def _cmd_trigger_input(_args: argparse.Namespace) -> int:
    """Re-emit udev `add` events ONLY for joysticks/gamepads so winebus.sys reconnects controllers."""
    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "trigger-input requires root"}, 1)

    joystick_ok = False
    hidraw_paths = _find_gamepad_hidraw_syspaths()
    errors: List[str] = []

    try:
        r = subprocess.run(
            [
                "udevadm",
                "trigger",
                "--action=add",
                "--subsystem-match=input",
                "--property-match=ID_INPUT_JOYSTICK=1",
            ],
            capture_output=True,
            text=True,
            timeout=4.0,
        )
        joystick_ok = r.returncode == 0
        if r.returncode != 0 and r.stderr.strip():
            errors.append(r.stderr.strip()[:200])
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(str(exc))

    hidraw_triggered = 0
    if hidraw_paths:
        try:
            r2 = subprocess.run(
                ["udevadm", "trigger", "--action=add", *hidraw_paths],
                capture_output=True,
                text=True,
                timeout=4.0,
            )
            if r2.returncode == 0:
                hidraw_triggered = len(hidraw_paths)
            elif r2.stderr.strip():
                errors.append(r2.stderr.strip()[:200])
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))

    return _emit(
        {
            "ok": joystick_ok or hidraw_triggered > 0 or not errors,
            "joystick_triggered": joystick_ok,
            "hidraw_count": hidraw_triggered,
            "errors": errors,
        },
        0,
    )


def _cmd_tcp_snapshot(args: argparse.Namespace) -> int:
    """Capture kernel TCP_REPAIR state of established loopback sockets owned by `--pid`."""
    import struct as _struct

    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "tcp-snapshot requires root"}, 1)

    pid = int(args.pid)
    fds = [int(x) for x in (args.fd or [])]
    if pid <= 0 or not fds:
        return _emit({"ok": True, "sockets": []}, 0)

    SYS_PIDFD_OPEN = 434
    SYS_PIDFD_GETFD = 438
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.syscall.restype = ctypes.c_long

    pidfd = int(libc.syscall(ctypes.c_long(SYS_PIDFD_OPEN), ctypes.c_int(pid), ctypes.c_uint(0)))
    if pidfd < 0:
        return _emit({"ok": False, "error": f"pidfd_open({pid}) failed: errno={ctypes.get_errno()}"}, 1)

    out_sockets: List[Dict[str, Any]] = []
    errors: List[str] = []
    try:
        for fd_num in fds:
            dup_fd = int(
                libc.syscall(
                    ctypes.c_long(SYS_PIDFD_GETFD),
                    ctypes.c_int(pidfd),
                    ctypes.c_int(fd_num),
                    ctypes.c_uint(0),
                )
            )
            if dup_fd < 0:
                errors.append(f"fd {fd_num}: pidfd_getfd errno={ctypes.get_errno()}")
                continue
            sock_obj = socket.socket(fileno=dup_fd)
            repair_on = False
            try:
                local_ip, local_port = sock_obj.getsockname()[:2]
                peer_ip, peer_port = sock_obj.getpeername()[:2]
                info = sock_obj.getsockopt(socket.IPPROTO_TCP, _TCP_INFO, 256)
                tcp_state, _ca, _ret, _prb, _back, opts, wscales = _struct.unpack_from("=BBBBBBB", info, 0)
                snd_wscale = wscales & 0x0F
                rcv_wscale = (wscales >> 4) & 0x0F
                _rto, _ato, snd_mss, _rcv_mss = _struct.unpack_from("=IIII", info, 8)

                sock_obj.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, _TCP_REPAIR_ON)
                repair_on = True

                sock_obj.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_QUEUE, _TCP_SEND_QUEUE)
                send_seq = int(_struct.unpack("=I", sock_obj.getsockopt(socket.IPPROTO_TCP, _TCP_QUEUE_SEQ, 4))[0])

                sock_obj.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_QUEUE, _TCP_RECV_QUEUE)
                recv_seq = int(_struct.unpack("=I", sock_obj.getsockopt(socket.IPPROTO_TCP, _TCP_QUEUE_SEQ, 4))[0])

                sock_obj.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_QUEUE, _TCP_NO_QUEUE)

                win_raw = sock_obj.getsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_WINDOW, 20)
                snd_wl1, snd_wnd, max_window, rcv_wnd, rcv_wup = _struct.unpack("=5I", win_raw)

                ts_val = 0
                try:
                    ts_val = int(_struct.unpack("=I", sock_obj.getsockopt(socket.IPPROTO_TCP, _TCP_TIMESTAMP, 4))[0])
                except OSError:
                    ts_val = 0

                out_sockets.append(
                    {
                        "fd": fd_num,
                        "state": int(tcp_state),
                        "local_ip": str(local_ip),
                        "local_port": int(local_port),
                        "peer_ip": str(peer_ip),
                        "peer_port": int(peer_port),
                        "send_seq": send_seq,
                        "recv_seq": recv_seq,
                        "snd_wl1": int(snd_wl1),
                        "snd_wnd": int(snd_wnd),
                        "max_window": int(max_window),
                        "rcv_wnd": int(rcv_wnd),
                        "rcv_wup": int(rcv_wup),
                        "timestamp": ts_val,
                        "mss_clamp": int(snd_mss) if snd_mss > 0 else 32768,
                        "snd_wscale": int(snd_wscale),
                        "rcv_wscale": int(rcv_wscale),
                        "opts": int(opts),
                    }
                )
            except OSError as exc:
                errors.append(f"fd {fd_num}: {exc}")
            finally:
                if repair_on:
                    try:
                        # Exit repair WITHOUT firing a window probe (avoids spurious packets during dump)
                        sock_obj.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, _TCP_REPAIR_OFF_NO_WP)
                    except OSError:
                        try:
                            sock_obj.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, _TCP_REPAIR_OFF)
                        except OSError:
                            pass
                try:
                    sock_obj.close()
                except OSError:
                    pass
    finally:
        try:
            os.close(pidfd)
        except OSError:
            pass

    return _emit({"ok": True, "sockets": out_sockets, "errors": errors}, 0)


def _cmd_tcp_restore(args: argparse.Namespace) -> int:
    """Reconstruct ESTABLISHED loopback TCP sockets via TCP_REPAIR and hand fds over SCM_RIGHTS."""
    import struct as _struct

    if os.geteuid() != 0:
        return _emit({"ok": False, "error": "tcp-restore requires root"}, 1)

    spec_path = Path(args.spec_file)
    handoff_path = Path(args.handoff_sock)
    specs: List[Dict[str, Any]] = json.loads(spec_path.read_text(encoding="utf-8"))
    if args.delete_spec_file:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass

    repaired_socks: List[socket.socket] = []
    restored_indices: List[int] = []
    errors: List[str] = []

    try:
        for idx, sp in enumerate(specs):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, 1)

                s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_QUEUE, _TCP_SEND_QUEUE)
                s.setsockopt(
                    socket.IPPROTO_TCP,
                    _TCP_QUEUE_SEQ,
                    _struct.pack("=I", int(sp["send_seq"]) & 0xFFFFFFFF),
                )

                s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_QUEUE, _TCP_RECV_QUEUE)
                s.setsockopt(
                    socket.IPPROTO_TCP,
                    _TCP_QUEUE_SEQ,
                    _struct.pack("=I", int(sp["recv_seq"]) & 0xFFFFFFFF),
                )

                s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_QUEUE, _TCP_NO_QUEUE)

                s.bind((str(sp["local_ip"]), int(sp["local_port"])))
                s.connect((str(sp["peer_ip"]), int(sp["peer_port"])))

                opts_flags = int(sp.get("opts", 0))
                opt_pairs: List[bytes] = []
                mss = int(sp.get("mss_clamp", 32768))
                if mss > 0:
                    opt_pairs.append(_struct.pack("=II", _TCPOPT_MSS, mss))
                if opts_flags & _TCPI_OPT_SACK:
                    opt_pairs.append(_struct.pack("=II", _TCPOPT_SACK_PERM, 0))
                if opts_flags & _TCPI_OPT_WSCALE:
                    ws_val = (int(sp.get("snd_wscale", 0)) & 0xFFFF) | ((int(sp.get("rcv_wscale", 0)) & 0xFFFF) << 16)
                    opt_pairs.append(_struct.pack("=II", _TCPOPT_WINDOW, ws_val))
                if opts_flags & _TCPI_OPT_TIMESTAMPS:
                    opt_pairs.append(_struct.pack("=II", _TCPOPT_TIMESTAMP, 0))
                if opt_pairs:
                    try:
                        s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_OPTIONS, b"".join(opt_pairs))
                    except OSError:
                        pass

                win_packed = _struct.pack(
                    "=5I",
                    int(sp.get("snd_wl1", 0)) & 0xFFFFFFFF,
                    int(sp.get("snd_wnd", 65535)) & 0xFFFFFFFF,
                    int(sp.get("max_window", 65535)) & 0xFFFFFFFF,
                    int(sp.get("rcv_wnd", 65535)) & 0xFFFFFFFF,
                    int(sp.get("rcv_wup", 0)) & 0xFFFFFFFF,
                )
                try:
                    s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR_WINDOW, win_packed)
                except OSError:
                    pass

                ts_val = int(sp.get("timestamp", 0))
                if ts_val:
                    try:
                        s.setsockopt(
                            socket.IPPROTO_TCP,
                            _TCP_TIMESTAMP,
                            _struct.pack("=I", ts_val & 0xFFFFFFFF),
                        )
                    except OSError:
                        pass

                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                # CRITICAL: Use TCP_REPAIR_OFF_NO_WP (-1) so exiting repair mode does NOT
                # immediately send a window probe to the not-yet-restored CRIU peer socket
                # (which would otherwise elicit an immediate loopback RST -> ECONNRESET!).
                try:
                    s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, _TCP_REPAIR_OFF_NO_WP)
                except OSError:
                    s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, _TCP_REPAIR_OFF)
                s.setblocking(False)
                repaired_socks.append(s)
                restored_indices.append(idx)
            except OSError as exc:
                errors.append(f"idx {idx}: {exc}")
                try:
                    s.close()
                except OSError:
                    pass

        cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cli.settimeout(10.0)
        cli.connect(str(handoff_path))
        try:
            payload = json.dumps({"indices": restored_indices}).encode("utf-8")
            _send_with_fds(cli, payload, [s.fileno() for s in repaired_socks])
            try:
                cli.recv(16)
            except OSError:
                pass
        finally:
            cli.close()
    finally:
        for s in repaired_socks:
            try:
                s.close()
            except OSError:
                pass

    return _emit(
        {
            "ok": len(repaired_socks) == len(specs),
            "restored": len(repaired_socks),
            "total": len(specs),
            "errors": errors,
        },
        0 if len(repaired_socks) == len(specs) else 1,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="SteamOS Quick Resume privileged CRIU helper")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("ping", help="Verify passwordless root authorization for the CRIU helper")

    p_tcp_snap = sub.add_parser("tcp-snapshot", help="Capture TCP_REPAIR state of loopback sockets")
    p_tcp_snap.add_argument("--pid", type=int, required=True)
    p_tcp_snap.add_argument("--fd", type=int, action="append", default=[])

    p_tcp_rest = sub.add_parser("tcp-restore", help="Reconstruct loopback TCP sockets via TCP_REPAIR")
    p_tcp_rest.add_argument("--spec-file", required=True)
    p_tcp_rest.add_argument("--delete-spec-file", action="store_true")
    p_tcp_rest.add_argument("--handoff-sock", required=True)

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
    p_restore.add_argument("--boottime-offset-sec", type=int, default=None)
    p_restore.add_argument("--ns-pid", type=int, default=2)
    p_restore.add_argument("--fd-handoff", default=None)
    p_restore.add_argument("--ext-unix-sk", action="store_true")
    p_restore.add_argument("--tcp-close", action="store_true")
    p_restore.add_argument("--external-dev", action="append", default=[])
    p_restore.add_argument("--chown-uid", type=int, default=None)
    p_restore.add_argument("--chown-gid", type=int, default=None)

    p_diag = sub.add_parser("diag", help="Read-only syscall/wchan/fd diagnostic for a process")
    p_diag.add_argument("--pid", type=int, required=True)
    p_diag.add_argument("--bt", action="store_true")

    sub.add_parser("trigger-input", help="Re-trigger udev add events for gamepads/joysticks")

    args = parser.parse_args()
    if args.action == "ping":
        return _cmd_ping(args)
    if args.action == "trigger-input":
        return _cmd_trigger_input(args)
    if args.action == "tcp-snapshot":
        return _cmd_tcp_snapshot(args)
    if args.action == "tcp-restore":
        return _cmd_tcp_restore(args)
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
