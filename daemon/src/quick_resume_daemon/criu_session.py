"""Full CRIU Close-and-Reopen game session manager.

Combines:
  - `GameProxyBundle` (Wayland + X11/Xauthority + PipeWire + PulseAudio + D-Bus)
  - `X11WindowController` (withdraw window on suspend, map/raise on resume)
  - `LayerIpcClient` (`VK_LAYER_STEAM_QUICK_RESUME` FREEZE / THAW)
  - `SnapshotStore` (`zstd-1` / `lz4` compressed NVMe slots + quota enforcement)
  - `sqr_criu_helper.sh` (root mount-ns launch, `criu dump`, `criu restore` with
    `CLONE_NEWTIME` and exact 1-to-1 `SCM_RIGHTS` `--inherit-fd fd[N]:socket:[INO]`)
"""

from __future__ import annotations

import fcntl
import json
import os
import queue
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .criu_controller import compute_restore_clock_offset, read_boottime_seconds
from .health_guard import (
    check_resume_memory_headroom,
    check_same_app_conflict,
    check_thermal_and_fan_health,
    get_persistent_log_dir,
    prune_old_logs,
    rotate_persistent_logs,
)
from .ipc_client import IpcStatus, LayerIpcClient, LifecycleState
from .snapshot_store import SnapshotSlot, SnapshotStore, StageTimingsMs, _dir_size_bytes
from .steam_ipc_proxy import SteamIpcProxy
from .wayland_proxy import (
    GameProxyBundle,
    _recv_with_fds,
    find_tree_connected_unix_stream_inodes,
    find_tree_external_char_devices,
    find_tree_nonblock_socket_inodes,
)
from .x11_window import (
    _collect_tree_pids,
    capture_window_thumbnail,
    find_windows_for_pid,
    get_window_pid,
    get_window_wm_state_names,
    hide_windows,
    list_client_windows,
    show_windows,
    tag_windows_steam_game,
    thumbnail_to_data_url,
)


def default_helper_path() -> Path:
    return Path(__file__).resolve().parents[3] / "scripts" / "sqr_criu_helper.sh"


def default_layer_build_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "vk_layer" / "build"


def cold_resume_lock_path(slot_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(slot_id or "slot"))
    return Path(f"/tmp/sleepymachine-cold-{safe_id}.lock")


def acquire_cold_resume_lock(slot_id: str) -> Optional[IO[str]]:
    """Acquire a non-blocking process-exclusive flock for cold-boot resume of `slot_id`.

    Prevents concurrent Steam Play + Decky QAM cold-boot restores on the same snapshot
    slot (which otherwise collide on X11 proxy display, TCP_REPAIR port, ghost remap files,
    and CRIU inet socket bindings). Returns the held file handle or `None` if already locked.
    """
    lock_path = cold_resume_lock_path(slot_id)
    fd = -1
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        try:
            os.chmod(lock_path, 0o666)
        except OSError:
            pass
        fh = os.fdopen(fd, "r+", encoding="utf-8")
        fd = -1
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            fh.close()
        except OSError:
            pass
        return None
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
    except OSError:
        pass
    return fh


def release_cold_resume_lock(lock_fh: Optional[IO[str]]) -> None:
    if lock_fh is None:
        return
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        lock_fh.close()
    except OSError:
        pass


def is_cold_resume_in_progress(slot_id: str) -> bool:
    """Return True if another process currently holds the cold-boot resume lock for `slot_id`."""
    lock_path = cold_resume_lock_path(slot_id)
    if not lock_path.exists():
        return False
    fh = acquire_cold_resume_lock(slot_id)
    if fh is None:
        return True
    release_cold_resume_lock(fh)
    return False


_GIB = 1024 * 1024 * 1024


def estimate_restore_duration(
    *,
    vram_bytes: int = 0,
    raw_bytes: int = 0,
    compressed_bytes: int = 0,
    compression: str = "zstd-fast",
    freeze_ms: float = 0.0,
    criu_dump_ms: float = 0.0,
    thaw_ms: float = 0.0,
    is_cold_boot: bool = False,
) -> Dict[str, Any]:
    """Estimate restore duration range `(min_sec, max_sec, is_heavy)` from VRAM, snapshot size,
    and prior Freeze/Dump/Thaw timings so the UI can warn users ahead of time on heavy titles.
    """
    vram_b = max(0, int(vram_bytes or 0))
    raw_b = max(0, int(raw_bytes or 0))
    comp_b = max(0, int(compressed_bytes or 0))
    vram_gib = vram_b / _GIB
    raw_gib = raw_b / _GIB
    is_compressed = (compression or "zstd-fast") != "none" and (comp_b > 0 or raw_b > 0)

    # 1. Decompression stage (cold boot hits uncached NVMe & possible tight-RAM paging)
    if is_compressed and raw_gib > 0:
        if is_cold_boot:
            decomp_min = raw_gib / 1.5
            decomp_max = raw_gib / 0.42
        else:
            decomp_min = raw_gib / 1.9
            decomp_max = raw_gib / 1.0
    else:
        decomp_min = 0.0
        decomp_max = 0.0

    # 2. CRIU memory restore stage (anchored to measured criu_dump_ms from FREEZE when present)
    dump_s = max(0.0, float(criu_dump_ms or 0.0) / 1000.0)
    restore_min = max(dump_s * 0.70, raw_gib * 0.35, 0.3)
    restore_max = max(dump_s * 1.25, raw_gib * 0.70, 0.8)

    # 3. GPU VRAM refill + pipeline rebuild (THAW) — anchored to prior thaw_ms or freeze_ms
    freeze_s = max(0.0, float(freeze_ms or 0.0) / 1000.0)
    prior_thaw_s = max(0.0, float(thaw_ms or 0.0) / 1000.0)
    if prior_thaw_s > 0.2:
        thaw_min = max(prior_thaw_s * 0.85, vram_gib * 0.45)
        thaw_max = max(prior_thaw_s * 1.40, vram_gib * 0.95)
    else:
        thaw_min = max(freeze_s * 0.80, vram_gib * 0.55, 0.25)
        thaw_max = max(freeze_s * 1.45, vram_gib * 1.15, 0.6)

    # Massive VRAM worlds (>2.5 GiB, e.g. UE5 RS:DW) also spend ~2-4s finishing GPU flush/warmup
    flush_min = 1.5 if vram_gib >= 2.5 else 0.0
    flush_max = 4.0 if vram_gib >= 2.5 else 0.0

    cold_min = 1.0 if is_cold_boot else 0.0
    cold_max = 2.5 if is_cold_boot else 0.0

    min_sec = max(1, int(round(decomp_min + restore_min + thaw_min + flush_min + cold_min)))
    max_sec = max(min_sec + 2, int(round(decomp_max + restore_max + thaw_max + flush_max + cold_max)))
    is_heavy = bool(
        vram_b >= int(1.5 * _GIB)
        or raw_b >= int(3.5 * _GIB)
        or max_sec >= 8
    )
    return {
        "min_sec": min_sec,
        "max_sec": max_sec,
        "is_heavy": is_heavy,
        "vram_bytes": vram_b,
        "raw_bytes": raw_b,
        "is_cold_boot": bool(is_cold_boot),
    }


def cold_resume_status_path(slot_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(slot_id or "slot"))
    return Path(f"/tmp/sleepymachine-cold-{safe_id}.status.json")


def write_cold_resume_status(slot_id: str, payload: Dict[str, Any]) -> None:
    p = cold_resume_status_path(slot_id)
    tmp = p.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, p)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def remove_cold_resume_status(slot_id: str) -> None:
    try:
        cold_resume_status_path(slot_id).unlink(missing_ok=True)
    except OSError:
        pass


def discover_active_cold_resumes() -> List[Dict[str, Any]]:
    """Return all live in-progress cold-boot resume status records from `/tmp` (pruning dead PIDs)."""
    out: List[Dict[str, Any]] = []
    now = time.time()
    for p in sorted(Path("/tmp").glob("sleepymachine-cold-*.status.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        pid = int(data.get("pid") or 0)
        if pid <= 0 or not is_pid_alive(pid):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        started_wall = float(data.get("started_at_wall") or now)
        elapsed = max(0.0, round(now - started_wall, 1))
        data["elapsed_sec"] = elapsed
        out.append(data)
    return out


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Check zombie state
    try:
        stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        rparen = stat_txt.rfind(")")
        if rparen >= 0:
            state = stat_txt[rparen + 2 :].split()[0]
            if state == "Z":
                return False
    except OSError:
        return False
    return True


_EPHEMERAL_PREFIXES = ("/tmp/", "/dev/shm/", "/run/user/")
_MAX_EPHEMERAL_FILE_BYTES = 128 * 1024 * 1024
_MAX_EPHEMERAL_TOTAL_BYTES = 256 * 1024 * 1024


def heal_wine_tmp_dir_permissions(uid: Optional[int] = None) -> bool:
    """Ensure `/tmp/.wine-<uid>` (and `server-*` subdirs) have strict `0700` permissions.

    `wineserver` refuses to start ANY Proton game (`wineserver: /tmp/.wine-1000 must not be
    accessible by other users`) if `/tmp/.wine-<uid>` has any group/other permission bits set.
    """
    eff_uid = os.getuid() if uid is None else int(uid)
    wine_dir = Path(f"/tmp/.wine-{eff_uid}")
    if not wine_dir.is_dir() or wine_dir.is_symlink():
        return False
    healed = False
    try:
        st = wine_dir.stat()
        if st.st_uid == eff_uid and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            os.chmod(wine_dir, 0o700)
            healed = True
        for child in wine_dir.iterdir():
            if child.is_dir() and not child.is_symlink() and child.name.startswith("server-"):
                cst = child.stat()
                if cst.st_uid == eff_uid and (stat.S_IMODE(cst.st_mode) & 0o077) != 0:
                    os.chmod(child, 0o700)
                    healed = True
    except OSError:
        pass
    return healed


def capture_ephemeral_tree_state(
    root_pid: int,
    backup_dir: Path,
    extra_dirs: Sequence[Path] = (),
    extra_listening_paths: Sequence[Path] = (),
) -> Dict[str, Any]:
    """Snapshot open non-deleted ephemeral files & listening AF_UNIX socket parent dirs in `/tmp`, `/dev/shm`, `/run/user`.

    On a full reboot or shutdown+power-on, `tmpfs` mounts (`/tmp`, `/dev/shm`, `/run/user`)
    are wiped. Restoring these tiny files (such as `game.log`, `/tmp/.wine-1000/server-.../lock`,
    `/dev/shm/wine-*`) and socket parent directories before `criu restore` ensures CRIU's path
    + file-size validation and socket re-binding succeed cleanly across boots.
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    pids = _collect_tree_pids(root_pid, include_ns_pids=False) if root_pid > 0 else []

    regular_paths: Set[str] = set()
    dir_paths: Set[str] = set()
    listening_unix_paths: Set[str] = {str(p) for p in extra_listening_paths if str(p)}
    tree_sock_inodes: Set[int] = set()

    for d in extra_dirs:
        if str(d).startswith(_EPHEMERAL_PREFIXES):
            dir_paths.add(str(d))

    for p in pids:
        fd_dir = Path(f"/proc/{p}/fd")
        if fd_dir.is_dir():
            try:
                entries = list(fd_dir.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                try:
                    target = os.readlink(entry)
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    try:
                        tree_sock_inodes.add(int(target[8:-1]))
                    except ValueError:
                        pass
                    continue
                if target.endswith(" (deleted)") or not target.startswith(_EPHEMERAL_PREFIXES):
                    continue
                tp = Path(target)
                try:
                    st = tp.stat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    regular_paths.add(target)
                elif stat.S_ISDIR(st.st_mode):
                    dir_paths.add(target)

        maps_file = Path(f"/proc/{p}/maps")
        if maps_file.is_file():
            try:
                for line in maps_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    parts = line.split(None, 5)
                    if len(parts) < 6:
                        continue
                    mp = parts[5].strip()
                    if not mp.startswith(_EPHEMERAL_PREFIXES) or mp.endswith(" (deleted)"):
                        continue
                    try:
                        if Path(mp).is_file():
                            regular_paths.add(mp)
                    except OSError:
                        pass
            except OSError:
                pass

    # Find listening AF_UNIX socket paths owned by the tree (e.g. wineserver socket, layer-*.sock)
    if tree_sock_inodes:
        try:
            for line in Path("/proc/net/unix").read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
                parts = line.split()
                if len(parts) < 8:
                    continue
                try:
                    ino = int(parts[6])
                except ValueError:
                    continue
                if ino in tree_sock_inodes:
                    spath = parts[7]
                    if spath.startswith(_EPHEMERAL_PREFIXES) and not spath.startswith("@"):
                        listening_unix_paths.add(spath)
                        dir_paths.add(str(Path(spath).parent))
        except OSError:
            pass

    files_manifest: List[Dict[str, Any]] = []
    total_copied = 0
    idx = 0
    for fpath_str in sorted(regular_paths):
        fpath = Path(fpath_str)
        try:
            st = fpath.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > _MAX_EPHEMERAL_FILE_BYTES or (total_copied + st.st_size) > _MAX_EPHEMERAL_TOTAL_BYTES:
            continue
        rel_name = f"f{idx:04d}.bin"
        idx += 1
        dst = backup_dir / rel_name
        try:
            shutil.copyfile(fpath, dst)
            total_copied += st.st_size
        except OSError:
            continue
        files_manifest.append(
            {
                "path": fpath_str,
                "rel_backup": rel_name,
                "mode": int(stat.S_IMODE(st.st_mode)),
                "size": int(st.st_size),
            }
        )
        dir_paths.add(str(fpath.parent))

    # Include EVERY intermediate ancestor directory inside `_EPHEMERAL_PREFIXES`
    # (critical for `/tmp/.wine-1000`, which MUST be restored as `0700`, NOT `0755`!).
    all_dir_paths: Set[str] = set()
    for dpath_str in dir_paths:
        cur = Path(dpath_str)
        while True:
            s_cur = str(cur)
            if not any(s_cur.startswith(pref) and s_cur != pref.rstrip("/") for pref in _EPHEMERAL_PREFIXES):
                break
            all_dir_paths.add(s_cur)
            if cur.parent == cur:
                break
            cur = cur.parent

    dirs_manifest: List[Dict[str, Any]] = []
    for dpath_str in sorted(all_dir_paths, key=lambda s: (len(Path(s).parts), s)):
        mode = 0o700 if Path(dpath_str).name.startswith(".wine-") else 0o755
        try:
            st = Path(dpath_str).stat()
            mode = int(stat.S_IMODE(st.st_mode))
        except OSError:
            pass
        dirs_manifest.append({"path": dpath_str, "mode": mode})

    return {
        "files": files_manifest,
        "dirs": dirs_manifest,
        "listening_unix_paths": sorted(listening_unix_paths),
        "total_bytes": total_copied,
    }


def refresh_ephemeral_tree_files(manifest: Dict[str, Any], backup_dir: Path) -> Dict[str, int]:
    """Re-copy discovered ephemeral files AFTER `criu dump` kills the process tree.

    CRITICAL for Proton/Wine `fsync` (`/dev/shm/wine-<dev>-<ino>-fsync`) and `game.log`:
    Before `criu dump`, `wineserver` is still running and actively mutating `/dev/shm/wine-*-fsync`.
    Once `criu dump` atomically seizes & SIGKILLs the tree, the files on `/dev/shm` and `/tmp`
    are frozen at the exact microsecond of the CRIU memory snapshot, preventing stale fsync
    refcounts (`wineserver: fsync err: shm refcount is 0`) on cold-boot restore!
    """
    refreshed = 0
    total_bytes = 0
    for fspec in manifest.get("files") or []:
        fpath = Path(str(fspec["path"]))
        dst = backup_dir / str(fspec["rel_backup"])
        try:
            st = fpath.stat()
            if stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_EPHEMERAL_FILE_BYTES:
                tmp_dst = dst.with_suffix(".bin.tmp")
                shutil.copyfile(fpath, tmp_dst)
                os.replace(tmp_dst, dst)
                fspec["size"] = int(st.st_size)
                fspec["mode"] = int(stat.S_IMODE(st.st_mode))
                total_bytes += int(st.st_size)
                refreshed += 1
                continue
        except OSError:
            pass
        # Fall back to pre-dump copy if file disappeared
        try:
            if dst.is_file():
                total_bytes += dst.stat().st_size
        except OSError:
            pass
    manifest["total_bytes"] = total_bytes
    return {"refreshed": refreshed, "total_bytes": total_bytes}


def restore_ephemeral_tree_state(manifest: Dict[str, Any], backup_dir: Path) -> Dict[str, int]:
    """Recreate backed-up `/tmp` & `/dev/shm` directories/files and clear stale listening sockets."""
    restored_dirs = 0
    restored_files = 0
    cleared_socks = 0

    raw_dirs = list(manifest.get("dirs") or [])
    raw_dirs.sort(key=lambda d: (len(Path(str(d.get("path", ""))).parts), str(d.get("path", ""))))
    for dspec in raw_dirs:
        dp = Path(str(dspec["path"]))
        if not str(dp).startswith(_EPHEMERAL_PREFIXES):
            continue
        try:
            dp.mkdir(parents=True, exist_ok=True)
            mode = int(dspec.get("mode", 0o755))
            if dp.name.startswith(".wine-") or dp.parent.name.startswith(".wine-"):
                mode = 0o700
            os.chmod(dp, mode)
            restored_dirs += 1
        except OSError:
            pass

    for fspec in manifest.get("files") or []:
        fp = Path(str(fspec["path"]))
        if not str(fp).startswith(_EPHEMERAL_PREFIXES):
            continue
        src = backup_dir / str(fspec["rel_backup"])
        if not src.is_file():
            continue
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            if fp.parent.name.startswith("server-") and fp.parent.parent.name.startswith(".wine-"):
                os.chmod(fp.parent.parent, 0o700)
                os.chmod(fp.parent, 0o700)
            shutil.copyfile(src, fp)
            os.chmod(fp, int(fspec.get("mode", 0o644)))
            restored_files += 1
        except OSError:
            pass

    for spath_str in manifest.get("listening_unix_paths") or []:
        sp = Path(str(spath_str))
        if not str(sp).startswith(_EPHEMERAL_PREFIXES):
            continue
        try:
            sp.parent.mkdir(parents=True, exist_ok=True)
            if sp.parent.name.startswith("server-") and sp.parent.parent.name.startswith(".wine-"):
                os.chmod(sp.parent.parent, 0o700)
                os.chmod(sp.parent, 0o700)
            if sp.exists() or sp.is_symlink():
                sp.unlink(missing_ok=True)
                cleared_socks += 1
        except OSError:
            pass

    # Final safety guard: `/tmp/.wine-<uid>` MUST always be 0700 (even for older snapshots!)
    heal_wine_tmp_dir_permissions()

    return {
        "dirs": restored_dirs,
        "files": restored_files,
        "cleared_socks": cleared_socks,
    }


def discover_live_display_env(
    uid: Optional[int] = None,
    prefer_gaming_mode: bool = False,
) -> Dict[str, str]:
    """Discover the active host X11 / Wayland / Gamescope display env on the current boot.

    Works both inside Steam's launch environment AND when triggered from headless Decky QAM
    or `systemd --user` after a reboot.
    """
    eff_uid = os.getuid() if uid is None else int(uid)
    out: Dict[str, str] = {}
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "GAMESCOPE_WAYLAND_DISPLAY", "XAUTHORITY"):
        val = (os.environ.get(key) or "").strip()
        if val:
            out[key] = val

    run_dir = Path(f"/run/user/{eff_uid}")
    has_gamescope_sock = (run_dir / "gamescope-0").exists()
    # If launched under `systemd --user` or Decky, os.environ often has DISPLAY=:0 WITHOUT
    # GAMESCOPE_WAYLAND_DISPLAY even when SteamOS Gaming Mode is active (where :0 is Steam UI
    # and :1 is the Gamescope game Xwayland display!).
    env_looks_like_systemd_default = (
        has_gamescope_sock
        and not out.get("GAMESCOPE_WAYLAND_DISPLAY")
        and out.get("DISPLAY", ":0").split(".", 1)[0] == ":0"
    )

    # Inspect live Steam / Gamescope / KWin processes owned by `eff_uid` when display env is incomplete
    if "DISPLAY" not in out or "XAUTHORITY" not in out or env_looks_like_systemd_default:
        preferred_comms = ("steam", "steamwebhelper", "gamescope", "kwin_wayland", "Xwayland")
        best_score = -1
        best_env: Dict[str, str] = {}
        try:
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    st = entry.stat()
                    if st.st_uid != eff_uid:
                        continue
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                    if comm not in preferred_comms:
                        continue
                    raw_env = (entry / "environ").read_bytes().split(b"\x00")
                except OSError:
                    continue
                parsed: Dict[str, str] = {}
                for item in raw_env:
                    if b"=" not in item:
                        continue
                    k_b, v_b = item.split(b"=", 1)
                    k = k_b.decode("utf-8", errors="ignore")
                    if k in ("DISPLAY", "WAYLAND_DISPLAY", "GAMESCOPE_WAYLAND_DISPLAY", "XAUTHORITY"):
                        v = v_b.decode("utf-8", errors="ignore").strip()
                        if v:
                            parsed[k] = v
                if "DISPLAY" not in parsed:
                    continue
                # Skip our own proxy displays (:90..:199)
                dnum_s = parsed["DISPLAY"].lstrip(":").split(".", 1)[0]
                if dnum_s.isdigit() and 90 <= int(dnum_s) <= 199:
                    continue
                score = (10 if "GAMESCOPE_WAYLAND_DISPLAY" in parsed else 0) + (
                    5 if comm in ("steam", "gamescope") else 1
                )
                if score > best_score:
                    best_score = score
                    best_env = parsed
        except OSError:
            pass
        for k, v in best_env.items():
            if env_looks_like_systemd_default and k in ("DISPLAY", "GAMESCOPE_WAYLAND_DISPLAY"):
                out[k] = v
            else:
                out.setdefault(k, v)

    # In SteamOS Gaming Mode, Gamescope exposes `gamescope-0` plus :0 (Steam UI) and :1 (games).
    xdir = Path("/tmp/.X11-unix")
    x_nums: List[int] = []
    if xdir.is_dir():
        try:
            for p in xdir.iterdir():
                if p.name.startswith("X") and p.name[1:].isdigit():
                    num = int(p.name[1:])
                    if num < 90:
                        x_nums.append(num)
        except OSError:
            pass

    if has_gamescope_sock:
        out.setdefault("GAMESCOPE_WAYLAND_DISPLAY", "gamescope-0")
        # When both X0 (Steam) and X1 (Gamescope game Xwayland) exist, never place a resumed
        # game onto Steam's :0 UI server unless the caller explicitly came with GAMESCOPE_WAYLAND_DISPLAY + :0!
        if 1 in x_nums and 0 in x_nums and (
            "DISPLAY" not in out or env_looks_like_systemd_default or (prefer_gaming_mode and out.get("DISPLAY") == ":0")
        ):
            out["DISPLAY"] = ":1"

    # Final fallback: pick lowest active non-proxy X11 socket in /tmp/.X11-unix/X*
    if "DISPLAY" not in out:
        if x_nums:
            chosen = 1 if (1 in x_nums and 0 in x_nums and has_gamescope_sock) else min(x_nums)
            out["DISPLAY"] = f":{chosen}"
    out.setdefault("DISPLAY", ":0")
    if "WAYLAND_DISPLAY" not in out:
        for cand in ("wayland-0", "gamescope-0"):
            if (run_dir / cand).exists():
                out["WAYLAND_DISPLAY"] = cand
                break
    return out


def _query_sysfs_dev_identity(dev_path: str, sys_root: Path = Path("/sys")) -> Optional[Dict[str, str]]:
    """Read stable hardware identity (kind, id_str, name, phys) for `/dev/hidrawN` or `/dev/input/eventN`."""
    if dev_path.startswith("/dev/hidraw"):
        dev_name = dev_path[5:]
        uevent = sys_root / "class" / "hidraw" / dev_name / "device" / "uevent"
        try:
            txt = uevent.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        id_str = ""
        name = ""
        phys = ""
        for line in txt.splitlines():
            if line.startswith("HID_ID="):
                id_str = line.split("=", 1)[1].strip()
            elif line.startswith("HID_NAME="):
                name = line.split("=", 1)[1].strip()
            elif line.startswith("HID_PHYS="):
                phys = line.split("=", 1)[1].strip()
        if id_str or name:
            return {"kind": "hidraw", "id_str": id_str, "name": name, "phys": phys}
        return None

    if dev_path.startswith("/dev/input/event"):
        dev_name = dev_path[11:]
        dev_dir = sys_root / "class" / "input" / dev_name / "device"
        if not dev_dir.is_dir():
            return None
        def _r(sub: str) -> str:
            try:
                return (dev_dir / sub).read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""
        name = _r("name")
        phys = _r("phys")
        bus, ven, prod = _r("id/bustype"), _r("id/vendor"), _r("id/product")
        id_str = f"{bus}:{ven}:{prod}" if (bus or ven or prod) else ""
        if id_str or name:
            return {"kind": "event", "id_str": id_str, "name": name, "phys": phys}
        return None

    return None


def _score_dev_identity(want: Dict[str, str], cand: Dict[str, str]) -> int:
    if want.get("kind") != cand.get("kind"):
        return 0
    w_id, c_id = want.get("id_str", ""), cand.get("id_str", "")
    w_nm, c_nm = want.get("name", ""), cand.get("name", "")
    w_ph, c_ph = want.get("phys", ""), cand.get("phys", "")
    id_ok = bool(w_id and c_id and w_id == c_id)
    nm_ok = bool(w_nm and c_nm and w_nm == c_nm)
    ph_ok = bool(w_ph and c_ph and w_ph == c_ph)
    if id_ok and nm_ok and ph_ok:
        return 4
    if id_ok and nm_ok:
        return 3
    if id_ok and ph_ok:
        return 2
    if nm_ok and (not w_id or w_nm.startswith("Microsoft X-Box")):
        return 1
    return 0


def capture_dev_meta_identities(
    images_dir: Path,
    sys_root: Path = Path("/sys"),
    pre_identities: Optional[Dict[str, Dict[str, str]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Capture hardware identities for all `sqr-dev-*.meta` files emitted by `sqr_dev_plugin.so`.

    Uses `pre_identities` (captured before `steam_proxy.pause_and_disconnect_steam()`) as a
    fallback for transient virtual controllers (e.g. Steam Input's virtual Xbox 360 pad) that
    Steam tears down as soon as the sentinel PID exits!
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not images_dir.is_dir():
        return out
    pre_map = pre_identities or {}
    for meta_file in sorted(images_dir.glob("sqr-dev-*.meta")):
        try:
            raw = meta_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        parts = raw.split("\t")
        if len(parts) < 2:
            continue
        flags_s, dev_path = parts[0], parts[1]
        clean_path = dev_path[:-10] if dev_path.endswith(" (deleted)") else dev_path
        ident = _query_sysfs_dev_identity(clean_path, sys_root=sys_root)
        if ident is None:
            ident = pre_map.get(clean_path) or pre_map.get(dev_path)
        if ident is not None:
            out[meta_file.name] = {
                "flags": flags_s,
                "orig_path": clean_path,
                **ident,
            }
        elif clean_path.startswith("/dev/hidraw") or clean_path.startswith("/dev/input/event"):
            # Device disappeared before dump (e.g. transient virtual controller); record an empty
            # identity so cold-boot restore redirects this stale fd to /dev/null instead of opening
            # an unrelated Boot-2 mouse/keyboard that reused the same minor number!
            kind = "hidraw" if clean_path.startswith("/dev/hidraw") else "event"
            out[meta_file.name] = {
                "flags": flags_s,
                "orig_path": clean_path,
                "kind": kind,
                "id_str": "",
                "name": "",
                "phys": "",
            }
    return out


def rewrite_dev_meta_for_current_boot(
    images_dir: Path,
    dev_identities: Dict[str, Dict[str, Any]],
    sys_root: Path = Path("/sys"),
) -> Dict[str, int]:
    """Remap `sqr-dev-*.meta` paths onto the new boot's hardware-matched `/dev/hidraw*` / `/dev/input/event*` nodes.

    Prevents shifted post-reboot device numbers from binding a previous-boot gamepad fd to an
    unrelated mouse/keyboard node! Unmatched previous-boot devices are cleanly redirected to `/dev/null`
    so `winebus.sys` disconnects the stale handle and picks up the live controller via udev.
    """
    stats = {"matched_same": 0, "remapped": 0, "nullified": 0}
    if not dev_identities or not images_dir.is_dir():
        return stats

    # Build candidate table once for the current boot
    live_cands: Dict[str, List[tuple[str, Dict[str, str]]]] = {"hidraw": [], "event": []}
    hid_dir = sys_root / "class" / "hidraw"
    if hid_dir.is_dir():
        for entry in sorted(hid_dir.iterdir()):
            if entry.name.startswith("hidraw"):
                dp = f"/dev/{entry.name}"
                ident = _query_sysfs_dev_identity(dp, sys_root=sys_root)
                if ident:
                    live_cands["hidraw"].append((dp, ident))
    inp_dir = sys_root / "class" / "input"
    if inp_dir.is_dir():
        for entry in sorted(inp_dir.iterdir()):
            if entry.name.startswith("event"):
                dp = f"/dev/input/{entry.name}"
                ident = _query_sysfs_dev_identity(dp, sys_root=sys_root)
                if ident:
                    live_cands["event"].append((dp, ident))

    for meta_name, spec in dev_identities.items():
        meta_file = images_dir / meta_name
        if not meta_file.is_file():
            continue
        kind = str(spec.get("kind") or "")
        if kind not in live_cands:
            continue
        orig_path = str(spec.get("orig_path") or "")
        flags_s = str(spec.get("flags") or "2050")
        want = {
            "kind": kind,
            "id_str": str(spec.get("id_str") or ""),
            "name": str(spec.get("name") or ""),
            "phys": str(spec.get("phys") or ""),
        }
        # Fast path: original path still has matching hardware identity
        cur_ident = _query_sysfs_dev_identity(orig_path, sys_root=sys_root)
        if cur_ident is not None and _score_dev_identity(want, cur_ident) >= 3:
            # Ensure the on-disk meta file never carries a stale " (deleted)" suffix (e.g.
            # when Steam Input recreated its virtual Xbox 360 uinput device during suspend)
            # or missing hardware identity columns!
            try:
                raw_meta = meta_file.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                raw_meta = ""
            raw_parts = raw_meta.split("\t")
            if " (deleted)" in raw_meta or len(raw_parts) < 6 or raw_parts[1] != orig_path:
                try:
                    meta_file.write_text(
                        f"{flags_s}\t{orig_path}\t{kind}\t{want['id_str']}\t{want['name']}\t{want['phys']}\n",
                        encoding="utf-8",
                    )
                except OSError:
                    pass
            stats["matched_same"] += 1
            continue

        best_score = 0
        best_path = ""
        for cand_path, cand_ident in live_cands[kind]:
            sc = _score_dev_identity(want, cand_ident)
            if sc > best_score:
                best_score = sc
                best_path = cand_path
                if best_score >= 4:
                    break

        target_path = best_path if best_score > 0 else "/dev/null"
        try:
            if best_score > 0:
                meta_file.write_text(
                    f"{flags_s}\t{target_path}\t{kind}\t{want['id_str']}\t{want['name']}\t{want['phys']}\n",
                    encoding="utf-8",
                )
            else:
                meta_file.write_text(f"{flags_s}\t{target_path}\n", encoding="utf-8")
            if best_score > 0:
                stats["remapped"] += 1
            else:
                stats["nullified"] += 1
        except OSError:
            pass
    return stats


class PrivilegedCriuRunner:
    """Invokes `sqr_criu_helper.sh` directly as root or passwordlessly via `sudo -n`."""

    def __init__(self, helper_path: Optional[Path] = None) -> None:
        self.helper_path = Path(helper_path or default_helper_path()).resolve()

    def check_availability(self) -> tuple[bool, str]:
        if not self.helper_path.is_file():
            return False, f"CRIU helper not found: {self.helper_path}"
        if os.geteuid() == 0:
            return True, ""
        try:
            # Actually execute `sudo -n <helper> ping` instead of `sudo -n -l <helper>`:
            # on SteamOS, `sudo -n -l <path>` exits 0 whenever the user has `(ALL) ALL`
            # plus ANY unrelated NOPASSWD rule (e.g. steamos-prepare-oobe-test), producing
            # a false positive even when running <helper> still demands a password!
            res = subprocess.run(
                ["sudo", "-n", str(self.helper_path), "ping"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if res.returncode == 0:
                for line in reversed([ln.strip() for ln in res.stdout.splitlines() if ln.strip()]):
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            data = json.loads(line)
                            if isinstance(data, dict) and data.get("ok"):
                                return True, ""
                        except json.JSONDecodeError:
                            pass
            err = res.stderr.strip() or res.stdout.strip() or f"sudo -n ping exited {res.returncode}"
            return False, err
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)

    def is_available(self) -> bool:
        ok, _ = self.check_availability()
        return ok

    def run(self, args: Sequence[str], timeout: float = 120.0) -> Dict[str, Any]:
        cmd: List[str] = []
        if os.geteuid() != 0:
            cmd.extend(["sudo", "-n"])
        cmd.append(str(self.helper_path))
        cmd.extend(args)

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        # Parse last JSON line on stdout
        stdout_lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        for line in reversed(stdout_lines):
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        return data
                except json.JSONDecodeError:
                    pass
        return {
            "ok": False,
            "returncode": res.returncode,
            "error": res.stderr.strip() or res.stdout.strip() or f"helper exited {res.returncode}",
        }


@dataclass
class SuspendOutcome:
    ok: bool
    message: str
    slot: Optional[SnapshotSlot] = None
    process_exited: bool = False
    window_ids_hidden: List[int] = field(default_factory=list)
    dumped_inodes: List[int] = field(default_factory=list)
    vram_evicted_bytes: int = 0
    raw_bytes: int = 0
    compressed_bytes: int = 0
    compression_ratio: float = 1.0
    timings: StageTimingsMs = field(default_factory=StageTimingsMs)
    error_detail: str = ""


@dataclass
class ResumeOutcome:
    ok: bool
    message: str
    pid: int = 0
    first_frame_ms: float = 0.0
    timings: StageTimingsMs = field(default_factory=StageTimingsMs)
    window_ids_shown: List[int] = field(default_factory=list)
    error_detail: str = ""


def is_startup_hang_sample(
    tracked_swapchains: int,
    present_count: int,
    x11_delta_bytes: int,
    pulse_delta_bytes: int,
    cpu_pct: float,
    vram_mib: float,
    prev_vram_mib: Optional[float],
    rss_mib: float,
    prev_rss_mib: Optional[float],
) -> bool:
    """Return True when a freshly launched game appears deadlocked before its first swapchain.

    UE5 / Unity / Proton games typically burn 3–10% CPU on background heartbeat/async-log
    threads even while the main game thread is completely deadlocked, so gating strictly on
    `cpu_pct < 2.0` misses real hangs. Requiring static VRAM, static RSS (<5 MiB delta),
    zero X11/Pulse traffic, `sc == 0`, `pres == 0`, and `cpu_pct < 20.0` reliably catches
    startup deadlocks without false-triggering during active shader compilation or asset loads.
    """
    if tracked_swapchains != 0 or present_count != 0:
        return False
    if x11_delta_bytes != 0 or pulse_delta_bytes != 0:
        return False
    if cpu_pct >= 20.0:
        return False
    if prev_vram_mib is None or vram_mib != prev_vram_mib:
        return False
    if prev_rss_mib is None or abs(rss_mib - prev_rss_mib) >= 5.0:
        return False
    return True


_DIAG_ENV_PREFIXES = (
    "DISPLAY",
    "WAYLAND_",
    "GAMESCOPE_",
    "XAUTHORITY",
    "XDG_",
    "XCURSOR_",
    "XMODIFIERS",
    "GTK_",
    "QT_",
    "MANGOHUD",
    "VK_",
    "ENABLE_VK_",
    "DISABLE_VK_",
    "ENABLE_GAMESCOPE",
    "DISABLE_GAMESCOPE",
    "WINE",
    "PROTON_",
    "SQR_",
    "LD_",
    "PATH",
    "SDL_",
    "STEAM_",
    "Steam",
    "PULSE_",
    "PIPEWIRE_",
    "DBUS_",
    "MESA_",
    "RADV_",
    "DXVK_",
    "VKD3D_",
    "FOSSILIZE_",
    "vk_",
    "LANG",
    "LC_",
)
_DIAG_ENV_REDACT_TOKENS = ("TOKEN", "SECRET", "PASS", "TICKET", "COOKIE", "KEY", "SESSION_ID")


def build_sanitized_launch_env_summary(env: Mapping[str, str]) -> Dict[str, str]:
    """Return a non-secret subset of launch env vars relevant to X11/Vulkan/Proton/Gamescope diagnosis."""
    out: Dict[str, str] = {}
    for k in sorted(env):
        val = str(env[k])
        if not val:
            continue
        if not (k in ("DISPLAY", "XAUTHORITY", "XMODIFIERS", "PATH", "LANG") or k.startswith(_DIAG_ENV_PREFIXES)):
            continue
        ku = k.upper()
        if k != "XAUTHORITY" and any(tok in ku for tok in _DIAG_ENV_REDACT_TOKENS):
            continue
        out[k] = val[:320]
    return out


class CriuGameSession:
    """Manages one game launched inside a CRIU-ready namespace + stateful proxy bundle."""

    def __init__(
        self,
        title: str,
        app_id: str,
        cwd: Path,
        session_dir: Path,
        runner: Optional[PrivilegedCriuRunner] = None,
        layer_build_dir: Optional[Path] = None,
        upstream_display: Optional[str] = None,
        upstream_wayland: Optional[str] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.title = title
        self.app_id = app_id
        self.cwd = Path(cwd)
        self.session_dir = Path(session_dir)
        self.runner = runner or PrivilegedCriuRunner()
        self.layer_build_dir = Path(layer_build_dir or default_layer_build_dir())
        self.upstream_display = upstream_display or os.environ.get("DISPLAY") or ":0"
        self.upstream_wayland = upstream_wayland or os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        self._log_fn = log_fn

        self.uid = os.getuid()
        self.gid = os.getgid()
        self.ipc_socket = self.session_dir / "layer.sock"
        self.layer_socks_dir = self.session_dir / "layer_socks"
        self.game_log = self.session_dir / "game.log"
        self.vk_progress_file = self.session_dir / "vk_progress.json"

        self.bundle = GameProxyBundle(
            session_dir=self.session_dir / "proxies",
            uid=self.uid,
            upstream_display=self.upstream_display,
            upstream_wayland=self.upstream_wayland,
        )
        self.steam_proxy = SteamIpcProxy(
            shim_path=self.layer_build_dir / "libsqr_steam_shim.so",
            on_external_stop=self._handle_steam_stop,
        )

        self.pid: int = 0
        self.ns_pid: int = 2
        self.launcher_pid: int = 0
        self.state: str = "NEW"  # NEW | RUNNING | SUSPENDED | CLOSED
        self.suspended_slot_id: Optional[str] = None
        self.suspended_at_monotonic: float = 0.0
        self.suspended_at_boottime: float = 0.0
        self.active_timens_mono_offset: int = 0
        self.active_timens_boot_offset: int = 0
        self.hidden_window_ids: List[int] = []
        self.saved_wm_state_names: Dict[int, List[str]] = {}
        self.saved_dev_meta_identities: Dict[str, Dict[str, Any]] = {}
        self._is_cold_boot_resume: bool = False
        self._stall_bt_captured: bool = False
        self._pre_launch_windows: Set[int] = set()
        self.dumped_inodes: Set[int] = set()
        self.dumped_nonblock_inodes: Set[int] = set()
        self.dumped_keepalive_inodes: Set[int] = set()
        self.dumped_ext_devs: List[Dict[str, Any]] = []
        self.had_unproxied_sockets: bool = False
        self._frozen_layer_sockets: List[Path] = []
        self.pre_suspend_present_count: int = 0
        self.session_sock_path: Optional[Path] = None
        self.persistent_log_path: Optional[Path] = None
        self.live_logging: bool = False
        self.live_log_path: Optional[Path] = None
        self._live_stop: Optional[threading.Event] = None
        self._live_thread: Optional[threading.Thread] = None
        self._live_poll_lock = threading.Lock()
        self._terminate_lock = threading.Lock()
        self._steam_tag_queue: Optional[queue.Queue[Optional[int]]] = None
        self._steam_tag_thread: Optional[threading.Thread] = None
        self._steam_game_tagged_wids: Set[int] = set()
        self._post_resume_watch_until: float = 0.0
        self._startup_watch_until: float = 0.0
        self._last_stall_diag_ts: float = 0.0
        self._launch_env_summary: Dict[str, str] = {}
        self.last_slot_raw_bytes: int = 0
        self.last_slot_compressed_bytes: int = 0
        self.last_slot_vram_evicted_bytes: int = 0
        self.last_compression_mb_per_sec: float = 0.0
        self.suspended_at_wall: float = 0.0
        self.game_on_microsd: bool = False
        self.used_tcp_close_fallback: bool = False
        self.bg_compressing: bool = False
        self.last_error: str = ""
        self.last_thumbnail_path: Optional[Path] = None
        self.last_thumbnail_data_url: str = ""
        try:
            rotate_persistent_logs()
        except Exception:
            pass
        self._bg_compress_cancel: Optional[threading.Event] = None
        self._bg_compress_thread: Optional[threading.Thread] = None
        self._bg_compress_started_at: float = 0.0
        self._bg_compress_raw_bytes: int = 0
        self._bg_compress_codec: str = ""
        self._bg_compress_slot_dir: Optional[Path] = None
        self._active_images_dir: Optional[Path] = None
        self._active_slot_dir: Optional[Path] = None
        self._cold_status_slot_id: Optional[str] = None
        self._cold_status_base: Dict[str, Any] = {}
        self._op_progress: Dict[str, Any] = {
            "active": False,
            "operation": "",
            "stage": "",
            "stage_label": "",
            "stage_index": 0,
            "stage_total": 3,
            "started_at": 0.0,
            "stage_started_at": 0.0,
            "est_total_sec": 0.0,
            "est_stage_sec": 0.0,
            "est_remaining_after_sec": 0.0,
            "vram_bytes": 0,
            "raw_bytes": 0,
            "compressed_bytes": 0,
            "bytes_done": 0,
            "bytes_total": 0,
            "speed_mb_per_sec": 0.0,
            "compression_mb_per_sec": 0.0,
            "compression_codec": "",
            "compression_ratio": 1.0,
        }

    def _clear_vk_progress_file(self) -> None:
        try:
            self.vk_progress_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _read_vk_progress_file(self, expected_op: str) -> Optional[Dict[str, Any]]:
        try:
            if not self.vk_progress_file.is_file():
                return None
            data = json.loads(self.vk_progress_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict) and data.get("op") == expected_op:
                return data
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return None

    def _measure_tree_rss_bytes(self) -> int:
        """Sum VmRSS across all live processes in the session's process tree."""
        if self.pid <= 0:
            return 0
        total_kb = 0
        for p in _collect_tree_pids(self.pid, include_ns_pids=False):
            try:
                for line in Path(f"/proc/{p}/status").read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            total_kb += int(parts[1])
                        break
            except OSError:
                continue
        return total_kb * 1024

    def _set_progress(
        self,
        *,
        active: bool,
        operation: str = "",
        stage: str = "",
        stage_label: str = "",
        stage_index: int = 0,
        stage_total: int = 3,
        started_at: Optional[float] = None,
        stage_started_at: Optional[float] = None,
        est_total_sec: Optional[float] = None,
        est_stage_sec: Optional[float] = None,
        est_remaining_after_sec: Optional[float] = None,
        vram_bytes: Optional[int] = None,
        raw_bytes: Optional[int] = None,
        compressed_bytes: Optional[int] = None,
        bytes_done: Optional[int] = None,
        bytes_total: Optional[int] = None,
        speed_mb_per_sec: Optional[float] = None,
        compression_mb_per_sec: Optional[float] = None,
        compression_codec: Optional[str] = None,
        compression_ratio: Optional[float] = None,
    ) -> None:
        cur = dict(self._op_progress)
        prev_stage = cur.get("stage")
        cur["active"] = active
        if operation or not active:
            cur["operation"] = operation
        cur["stage"] = stage
        cur["stage_label"] = stage_label
        cur["stage_index"] = stage_index
        cur["stage_total"] = stage_total
        if started_at is not None:
            cur["started_at"] = started_at
        if stage_started_at is not None:
            cur["stage_started_at"] = stage_started_at
        elif active and stage != prev_stage:
            cur["stage_started_at"] = time.monotonic()
        if est_total_sec is not None:
            cur["est_total_sec"] = max(0.5, float(est_total_sec))
        if est_stage_sec is not None:
            cur["est_stage_sec"] = max(0.2, float(est_stage_sec))
        if est_remaining_after_sec is not None:
            cur["est_remaining_after_sec"] = max(0.0, float(est_remaining_after_sec))
        if vram_bytes is not None:
            cur["vram_bytes"] = int(vram_bytes)
        if raw_bytes is not None:
            cur["raw_bytes"] = int(raw_bytes)
        if compressed_bytes is not None:
            cur["compressed_bytes"] = int(compressed_bytes)
        if bytes_done is not None:
            cur["bytes_done"] = int(bytes_done)
        if bytes_total is not None:
            cur["bytes_total"] = int(bytes_total)
        if speed_mb_per_sec is not None:
            cur["speed_mb_per_sec"] = round(float(speed_mb_per_sec), 1)
        if compression_mb_per_sec is not None:
            cur["compression_mb_per_sec"] = round(float(compression_mb_per_sec), 1)
        if compression_codec is not None:
            cur["compression_codec"] = str(compression_codec)
        if compression_ratio is not None:
            cur["compression_ratio"] = round(float(compression_ratio), 2)
        self._op_progress = cur
        if self._cold_status_slot_id and cur.get("operation") == "resume":
            try:
                snap = self.get_progress_snapshot()
                status_payload = dict(self._cold_status_base)
                status_payload.update(
                    {
                        "active": bool(cur.get("active")),
                        "stage": str(cur.get("stage") or ""),
                        "stage_label": str(cur.get("stage_label") or "Restoring from NVMe…"),
                        "stage_index": int(cur.get("stage_index") or 1),
                        "stage_total": int(cur.get("stage_total") or 3),
                        "progress_pct": int(snap.get("progress_pct") or 5),
                        "eta_sec": float(snap.get("eta_sec") or 0.0),
                        "speed_mb_per_sec": float(snap.get("speed_mb_per_sec") or 0.0),
                        "updated_at_wall": time.time(),
                    }
                )
                write_cold_resume_status(self._cold_status_slot_id, status_payload)
            except Exception:
                pass

    def get_bg_compress_progress(self) -> Optional[Dict[str, Any]]:
        """Live progress, MB/s speed, and ETA for active zero-wait background compression."""
        if not self.bg_compressing or self._bg_compress_started_at <= 0:
            return None
        now = time.monotonic()
        elapsed = max(0.05, now - self._bg_compress_started_at)
        raw_b = max(1, self._bg_compress_raw_bytes)
        codec = self._bg_compress_codec or "zstd-fast"
        out_b = 0
        if self._bg_compress_slot_dir is not None:
            tmp_bundle = self._bg_compress_slot_dir / "criu_images.bundle.tmp"
            if tmp_bundle.is_dir():
                out_b = _dir_size_bytes(tmp_bundle)
        est_ratio = 2.6 if codec in ("zstd-fast", "zstd-1") else 1.8
        est_done = min(int(raw_b * 0.98), int(out_b * est_ratio))
        speed_mbps = (est_done / (1024 * 1024)) / elapsed if est_done > 0 else 0.0
        pct = (
            max(2, min(98, int((est_done / raw_b) * 100.0)))
            if est_done > 0
            else min(90, max(5, int((elapsed / max(1.0, raw_b / (1100 * 1024 * 1024))) * 100.0)))
        )
        if speed_mbps >= 20.0:
            eta = max(0.2, ((raw_b - est_done) / (1024 * 1024)) / speed_mbps)
        else:
            est_tot = max(0.8, (raw_b / (1024 * 1024)) / 1100.0)
            eta = max(0.2, est_tot - elapsed)
        return {
            "active": True,
            "codec": codec,
            "raw_bytes": raw_b,
            "compressed_bytes": out_b,
            "progress_pct": pct,
            "speed_mb_per_sec": round(speed_mbps, 1),
            "elapsed_sec": round(elapsed, 1),
            "eta_sec": round(eta, 1),
        }

    def get_progress_snapshot(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot of live Suspend/Resume progress, speed (MB/s), & ETA."""
        snap = dict(self._op_progress)
        if snap.get("active") and snap.get("started_at", 0.0) > 0:
            now = time.monotonic()
            elapsed = max(0.0, now - float(snap["started_at"]))
            stage_started = float(snap.get("stage_started_at") or snap["started_at"])
            stage_elapsed = max(0.05, now - stage_started)
            stage = str(snap.get("stage") or "")
            stage_idx = max(1, int(snap.get("stage_index") or 1))
            stage_tot = max(1, int(snap.get("stage_total") or 3))
            est_stage = max(0.3, float(snap.get("est_stage_sec") or (float(snap.get("est_total_sec") or 3.0) / stage_tot)))
            rem_after = max(0.0, float(snap.get("est_remaining_after_sec") or 0.0))

            stage_frac: Optional[float] = None
            live_speed = float(snap.get("speed_mb_per_sec") or snap.get("compression_mb_per_sec") or 0.0)
            bytes_done = int(snap.get("bytes_done") or 0)
            bytes_total = int(snap.get("bytes_total") or 0)
            stage_eta: Optional[float] = None

            def _fmt_sz(b: int) -> str:
                if b >= 1024 ** 3:
                    return f"{b / (1024 ** 3):.2f} GiB"
                return f"{b / (1024 ** 2):.0f} MiB"

            if stage == "gpu_freeze":
                vkp = self._read_vk_progress_file("evict")
                if vkp and int(vkp.get("total_bytes", 0)) > 0:
                    bytes_done = int(vkp["done_bytes"])
                    bytes_total = int(vkp["total_bytes"])
                    live_speed = float(vkp.get("mb_per_sec") or 0.0)
                    stage_frac = max(0.0, min(0.99, bytes_done / bytes_total))
                    if live_speed >= 5.0 and bytes_done < bytes_total:
                        stage_eta = ((bytes_total - bytes_done) / (1024 * 1024)) / live_speed
                    snap["stage_label"] = f"Saving GPU VRAM ({_fmt_sz(bytes_done)} / {_fmt_sz(bytes_total)})"
            elif stage == "criu_dump":
                if self._active_images_dir is not None and self._active_images_dir.is_dir():
                    bytes_done = _dir_size_bytes(self._active_images_dir)
                    est_raw = max(int(snap.get("raw_bytes") or 0), int(bytes_done * 1.04), 64 * 1024 * 1024)
                    bytes_total = est_raw
                    if bytes_done > 0:
                        live_speed = (bytes_done / (1024 * 1024)) / stage_elapsed
                        stage_frac = max(0.02, min(0.98, bytes_done / est_raw))
                        if live_speed >= 10.0:
                            stage_eta = max(0.1, ((est_raw - bytes_done) / (1024 * 1024)) / live_speed)
                        snap["stage_label"] = f"Writing memory to disk ({_fmt_sz(bytes_done)} / ~{_fmt_sz(est_raw)})"
            elif stage == "compress":
                raw_b = max(1, int(snap.get("raw_bytes") or 0))
                codec = str(snap.get("compression_codec") or "zstd-fast")
                out_b = 0
                if self._active_slot_dir is not None:
                    tmp_b = self._active_slot_dir / "criu_images.bundle.tmp"
                    if tmp_b.is_dir():
                        out_b = _dir_size_bytes(tmp_b)
                est_ratio = 2.6 if codec in ("zstd-fast", "zstd-1") else 1.8
                est_done = min(int(raw_b * 0.98), int(out_b * est_ratio))
                bytes_done = est_done
                bytes_total = raw_b
                if est_done > 0:
                    live_speed = (est_done / (1024 * 1024)) / stage_elapsed
                    stage_frac = max(0.02, min(0.98, est_done / raw_b))
                    if live_speed >= 15.0:
                        stage_eta = max(0.1, ((raw_b - est_done) / (1024 * 1024)) / live_speed)
                    snap["compressed_bytes"] = out_b
                    snap["stage_label"] = f"Compressing ({codec}: {_fmt_sz(est_done)} / {_fmt_sz(raw_b)})"
            elif stage == "decompress":
                raw_b = max(1, int(snap.get("raw_bytes") or 0))
                if self._active_images_dir is not None and self._active_images_dir.is_dir():
                    bytes_done = _dir_size_bytes(self._active_images_dir)
                    bytes_total = raw_b
                    if bytes_done > 0:
                        live_speed = (bytes_done / (1024 * 1024)) / stage_elapsed
                        stage_frac = max(0.02, min(0.99, bytes_done / raw_b))
                        if live_speed >= 15.0:
                            stage_eta = max(0.1, ((raw_b - bytes_done) / (1024 * 1024)) / live_speed)
                        codec = str(snap.get("compression_codec") or "")
                        c_part = f"{codec}: " if codec and codec != "none" else ""
                        snap["stage_label"] = f"Decompressing from disk ({c_part}{_fmt_sz(bytes_done)} / {_fmt_sz(raw_b)})"
            elif stage == "criu_restore":
                raw_b = int(snap.get("raw_bytes") or 0)
                if raw_b > 0:
                    stage_frac = max(0.05, min(0.95, stage_elapsed / est_stage))
                    bytes_total = raw_b
                    bytes_done = int(raw_b * stage_frac)
                    if live_speed <= 0:
                        live_speed = (raw_b / (1024 * 1024)) / max(0.5, est_stage)
                    stage_eta = max(0.1, est_stage - stage_elapsed)
                    snap["stage_label"] = f"Restoring game memory ({_fmt_sz(bytes_done)} / {_fmt_sz(raw_b)})"
            elif stage == "gpu_thaw":
                vkp = self._read_vk_progress_file("upload")
                if vkp and int(vkp.get("total_bytes", 0)) > 0:
                    bytes_done = int(vkp["done_bytes"])
                    bytes_total = int(vkp["total_bytes"])
                    live_speed = float(vkp.get("mb_per_sec") or 0.0)
                    stage_frac = max(0.0, min(0.99, bytes_done / bytes_total))
                    if live_speed >= 5.0 and bytes_done < bytes_total:
                        stage_eta = ((bytes_total - bytes_done) / (1024 * 1024)) / live_speed
                    snap["stage_label"] = f"Restoring GPU VRAM ({_fmt_sz(bytes_done)} / {_fmt_sz(bytes_total)})"

            if stage_frac is None:
                stage_frac = max(0.03, min(0.95, stage_elapsed / est_stage))
            if stage_eta is None:
                stage_eta = max(0.1, est_stage - stage_elapsed)

            stage_span = 100.0 / stage_tot
            pct = int(((stage_idx - 1) + stage_frac) * stage_span)
            eta = max(0.1, stage_eta + rem_after)
            snap["elapsed_sec"] = round(elapsed, 1)
            snap["eta_sec"] = round(eta, 1)
            snap["progress_pct"] = max(1, min(99, pct))
            snap["bytes_done"] = bytes_done
            snap["bytes_total"] = bytes_total
            snap["speed_mb_per_sec"] = round(live_speed, 1)
            if live_speed > 0:
                snap["compression_mb_per_sec"] = round(live_speed, 1)
        else:
            snap["elapsed_sec"] = 0.0
            snap["eta_sec"] = 0.0
            snap["progress_pct"] = 100 if snap.get("stage") == "done" else 0
            snap["speed_mb_per_sec"] = round(float(snap.get("speed_mb_per_sec") or snap.get("compression_mb_per_sec") or 0.0), 1)
        return snap

    def discover_live_layer_sockets(self) -> List[tuple[Path, Any]]:
        """Discover all live VK_LAYER_STEAM_QUICK_RESUME IPC sockets in this session (multi-process Proton safe)."""
        candidates: List[Path] = []
        if self.layer_socks_dir.is_dir():
            candidates.extend(sorted(self.layer_socks_dir.glob("*.sock")))
        if self.ipc_socket.exists() and self.ipc_socket not in candidates:
            candidates.append(self.ipc_socket)

        live: List[tuple[Path, Any]] = []
        for sock_path in candidates:
            try:
                resp = LayerIpcClient(sock_path, timeout_seconds=1.5).get_status()
                if resp.layer_status is not None:
                    live.append((sock_path, resp.layer_status))
                    continue
            except (ConnectionRefusedError, FileNotFoundError):
                # Prune stale sockets from short-lived Wine helper processes that already exited
                if sock_path.parent == self.layer_socks_dir:
                    try:
                        sock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            except OSError:
                # Socket may just be busy (e.g. mid-FREEZE/THAW) — never unlink it!
                pass
        return live

    def refresh_primary_layer_socket(self) -> Path:
        """Select the main rendering process's layer socket (prefers swapchains > devices > VRAM)."""
        live = self.discover_live_layer_sockets()
        if not live:
            return self.ipc_socket
        live.sort(
            key=lambda item: (
                item[1].tracked_swapchains > 0,
                item[1].tracked_devices > 0,
                item[1].tracked_vram_bytes,
                item[1].present_count,
            ),
            reverse=True,
        )
        self.ipc_socket = live[0][0]
        return self.ipc_socket

    def _log(self, msg: str) -> None:
        if self._log_fn:
            self._log_fn(msg)

    def _live_log(self, msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        lp = self.live_log_path
        if lp is not None:
            try:
                lp.parent.mkdir(parents=True, exist_ok=True)
                with lp.open("a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
            except OSError:
                pass

    def _resolve_ns_pid_to_host_pid(self, target_ns_pid: int) -> int:
        if target_ns_pid <= 0 or self.pid <= 0:
            return self.pid
        for hpid in _collect_tree_pids(self.pid, include_ns_pids=False):
            try:
                st_txt = Path(f"/proc/{hpid}/status").read_text(encoding="utf-8", errors="ignore")
                for line in st_txt.splitlines():
                    if line.startswith("NSpid:"):
                        toks = [int(t) for t in line.split()[1:] if t.isdigit()]
                        if toks and toks[-1] == target_ns_pid:
                            return hpid
                        break
            except OSError:
                continue
        return self.pid

    def _get_tree_rss_mib(self) -> tuple[int, float]:
        if self.pid <= 0:
            return (0, 0.0)
        pids = _collect_tree_pids(self.pid, include_ns_pids=False)
        total_kb = 0
        for p in pids:
            try:
                for ln in Path(f"/proc/{p}/status").read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ln.startswith("VmRSS:"):
                        parts = ln.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            total_kb += int(parts[1])
                        break
            except OSError:
                continue
        return (len(pids), round(total_kb / 1024.0, 1))

    def _get_tree_cpu_ticks(self) -> int:
        if self.pid <= 0:
            return 0
        total_ticks = 0
        for p in _collect_tree_pids(self.pid, include_ns_pids=False):
            try:
                raw = Path(f"/proc/{p}/stat").read_text(encoding="utf-8", errors="ignore")
                rparen = raw.rfind(")")
                if rparen < 0:
                    continue
                fields = raw[rparen + 2 :].split()
                # After ')': field[0]=state, ..., field[11]=utime, field[12]=stime
                if len(fields) > 12:
                    total_ticks += int(fields[11]) + int(fields[12])
            except (OSError, ValueError):
                continue
        return total_ticks

    def _find_heaviest_tree_pid(self) -> int:
        if self.pid <= 0:
            return 0
        best_pid = self.pid
        best_rss = -1
        for p in _collect_tree_pids(self.pid, include_ns_pids=False):
            try:
                for ln in Path(f"/proc/{p}/status").read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ln.startswith("VmRSS:"):
                        parts = ln.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            rss = int(parts[1])
                            if rss > best_rss:
                                best_rss = rss
                                best_pid = p
                        break
            except OSError:
                continue
        return best_pid

    def _snapshot_proxy_bytes(self) -> Dict[str, tuple[int, int]]:
        totals: Dict[str, tuple[int, int]] = {}
        for name, prx in self.bundle.proxies.items():
            c2u = 0
            u2c = 0
            try:
                with prx._lock:
                    for ch in prx._channels.values():
                        c2u += int(getattr(ch, "bytes_c2u", 0) or 0)
                        u2c += int(getattr(ch, "bytes_u2c", 0) or 0)
            except Exception:
                pass
            totals[name] = (c2u, u2c)
        try:
            sc2u = 0
            su2c = 0
            with self.steam_proxy._lock:
                for ch in self.steam_proxy._channels.values():
                    sc2u += int(getattr(ch, "bytes_c2u", 0) or 0)
                    su2c += int(getattr(ch, "bytes_u2c", 0) or 0)
            totals["steam"] = (sc2u, su2c)
        except Exception:
            pass
        return totals

    def _snapshot_proxy_diagnostics(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for name, prx in self.bundle.proxies.items():
            try:
                with prx._lock:
                    chans = []
                    for cid, ch in sorted(prx._channels.items()):
                        item: Dict[str, Any] = {
                            "cid": cid,
                            "c2u": int(getattr(ch, "bytes_c2u", 0) or 0),
                            "u2c": int(getattr(ch, "bytes_u2c", 0) or 0),
                            "q_c2u": len(getattr(ch, "buffered_from_client", ())),
                            "q_u2c": len(getattr(ch, "buffered_from_upstream", ())),
                            "cli": ch.client_sock is not None,
                            "up": ch.upstream_sock is not None,
                        }
                        protos = getattr(prx, "_protos", None)
                        if isinstance(protos, dict) and cid in protos:
                            pr = protos[cid]
                            item["seq"] = int(getattr(pr, "client_seq", 0) or 0)
                            item["trans"] = bool(getattr(pr, "translating", False))
                        chans.append(item)
                    out[name] = {"paused": bool(getattr(prx, "_paused", False)), "channels": chans}
            except Exception as exc:
                out[name] = {"error": str(exc)}
        try:
            with self.steam_proxy._lock:
                out["steam"] = {
                    "paused": bool(getattr(self.steam_proxy, "_paused", False)),
                    "sentinel_pid": int(getattr(self.steam_proxy, "sentinel_pid", 0) or 0),
                    "channels": [
                        {
                            "cid": cid,
                            "c2u": int(getattr(ch, "bytes_c2u", 0) or 0),
                            "u2c": int(getattr(ch, "bytes_u2c", 0) or 0),
                        }
                        for cid, ch in sorted(self.steam_proxy._channels.items())
                    ],
                }
        except Exception as exc:
            out["steam"] = {"error": str(exc)}
        return out

    def _snapshot_tree_processes(self, include_syscall: bool = True) -> List[Dict[str, Any]]:
        if self.pid <= 0:
            return []
        rows: List[Dict[str, Any]] = []
        for p in sorted(_collect_tree_pids(self.pid, include_ns_pids=False)):
            try:
                comm = Path(f"/proc/{p}/comm").read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            wchan = ""
            sc_toks: List[str] = []
            if include_syscall:
                try:
                    wchan = Path(f"/proc/{p}/wchan").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    pass
                try:
                    sc_toks = Path(f"/proc/{p}/syscall").read_text(encoding="utf-8", errors="ignore").strip().split()[:3]
                except OSError:
                    pass
            state = ""
            try:
                st_raw = Path(f"/proc/{p}/stat").read_text(encoding="utf-8", errors="ignore")
                rp = st_raw.rfind(")")
                if rp >= 0:
                    state = st_raw[rp + 2 :].split()[0]
            except (OSError, IndexError):
                pass
            rss_kb = 0
            try:
                for ln in Path(f"/proc/{p}/status").read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ln.startswith("VmRSS:"):
                        parts = ln.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            rss_kb = int(parts[1])
                        break
            except OSError:
                pass
            rows.append(
                {
                    "pid": p,
                    "comm": comm,
                    "rss_mib": round(rss_kb / 1024.0, 1),
                    "state": state,
                    "wchan": wchan,
                    "sc": " ".join(sc_toks),
                }
            )
        return rows

    def _capture_live_stall_diag(self, reason: str, proxy_deltas: Dict[str, tuple[int, int]]) -> None:
        now = time.monotonic()
        if (now - self._last_stall_diag_ts) < 12.0:
            return
        self._last_stall_diag_ts = now

        is_startup_hang = reason.startswith("startup hang")
        diag_pid = self.pid
        stem = self.ipc_socket.stem
        if stem.startswith("layer-") and stem[6:].isdigit():
            diag_pid = self._resolve_ns_pid_to_host_pid(int(stem[6:]))
        if is_startup_hang:
            heaviest = self._find_heaviest_tree_pid()
            if heaviest > 0:
                diag_pid = heaviest

        px_str = ", ".join(
            f"{k}(c2u=+{c}B u2c=+{u}B)"
            for k, (c, u) in sorted(proxy_deltas.items())
            if c > 0 or u > 0
        ) or "idle"
        header = (
            f"LIVE STALL DETECTED ({reason}) | primary_host_pid={diag_pid} root_pid={self.pid} "
            f"sock={self.ipc_socket.name} | proxy_activity=[{px_str}]"
        )
        self._log(header)
        self._live_log(header)

        try:
            px_diag = f"LIVE STALL PROXIES: {json.dumps(self._snapshot_proxy_diagnostics())[:4000]}"
            self._log(px_diag)
            self._live_log(px_diag)
        except Exception:
            pass

        tree_rows: List[Dict[str, Any]] = []
        try:
            tree_rows = self._snapshot_tree_processes()
            if tree_rows:
                tree_line = f"LIVE STALL TREE ({len(tree_rows)} procs): {json.dumps(tree_rows)[:4000]}"
                self._log(tree_line)
                self._live_log(tree_line)
        except Exception:
            pass

        if is_startup_hang and self._launch_env_summary:
            try:
                env_line = f"LIVE STALL LAUNCH ENV: {json.dumps(self._launch_env_summary)[:8000]}"
                self._log(env_line)
                self._live_log(env_line)
            except Exception:
                pass

        first_bt_capture = False
        if diag_pid > 0 and is_pid_alive(diag_pid):
            try:
                # Capture gdb backtraces once on the first stall so any future stall report
                # immediately identifies the exact blocked function; subsequent polls stay read-only.
                diag_cmd = ["diag", "--pid", str(diag_pid)]
                diag_timeout = 10.0
                if not self._stall_bt_captured and shutil.which("gdb"):
                    self._stall_bt_captured = True
                    first_bt_capture = True
                    diag_cmd.append("--bt")
                    diag_timeout = 25.0
                diag = self.runner.run(diag_cmd, timeout=diag_timeout)
                if diag.get("x11_lock") or diag.get("key_maps"):
                    lock_payload = {
                        "x11_lock": diag.get("x11_lock") or [],
                        "gdb_threads": diag.get("gdb_threads") or [],
                        "key_maps": diag.get("key_maps") or [],
                    }
                    lock_line = f"LIVE STALL X11 LOCK (PID {diag_pid}): {json.dumps(lock_payload)[:16000]}"
                    self._log(lock_line)
                    self._live_log(lock_line)
                diag_slim = {
                    k: v for k, v in diag.items() if k not in ("x11_lock", "gdb_threads", "key_maps")
                }
                diag_line = f"LIVE STALL DIAG (PID {diag_pid}): {json.dumps(diag_slim)[:32000]}"
                self._log(diag_line)
                self._live_log(diag_line)
            except Exception as exc:
                self._live_log(f"LIVE STALL DIAG warning: {exc}")

        # On a startup hang, also inspect key Wine helper processes (wineserver / explorer.exe /
        # xalia.exe / services.exe) so cross-process Wine/X11 deadlocks are captured in one shot!
        if is_startup_hang and first_bt_capture and tree_rows:
            inspected = 0
            for row in tree_rows:
                spid = int(row.get("pid") or 0)
                scomm = str(row.get("comm") or "").lower()
                if spid <= 0 or spid == diag_pid or not is_pid_alive(spid):
                    continue
                if any(k in scomm for k in ("wineserver", "explorer.exe", "xalia.exe", "services.exe")):
                    try:
                        scmd = ["diag", "--pid", str(spid)]
                        stimeout = 10.0
                        if any(k in scomm for k in ("explorer.exe", "xalia.exe")) and shutil.which("gdb"):
                            scmd.append("--bt")
                            stimeout = 20.0
                        sdiag = self.runner.run(scmd, timeout=stimeout)
                        sline = f"LIVE STALL SIBLING DIAG ({scomm} PID {spid}): {json.dumps(sdiag)[:12000]}"
                        self._log(sline)
                        self._live_log(sline)
                        inspected += 1
                        if inspected >= 3:
                            break
                    except Exception as exc:
                        self._live_log(f"LIVE STALL SIBLING DIAG warning ({scomm} {spid}): {exc}")

        if self.game_log.is_file():
            try:
                tail_lines = self.game_log.read_text(encoding="utf-8", errors="replace").splitlines()[-35:]
                if tail_lines:
                    self._live_log("--- game.log tail at stall ---\n" + "\n".join(tail_lines))
            except OSError:
                pass

    def set_live_logging(self, enabled: bool) -> None:
        self.live_logging = bool(enabled)
        if self.live_logging:
            if self.live_log_path is None:
                plog_dir = get_persistent_log_dir()
                stamp = time.strftime("%Y%m%d-%H%M%S")
                self.live_log_path = plog_dir / f"live-{self.app_id}-{stamp}-{os.getpid()}.log"
            self._live_log(
                f"Live logging ENABLED for {self.title} (AppID {self.app_id}, state={self.state}, pid={self.pid})"
            )
            self._ensure_live_monitor_started()
        else:
            if self.live_log_path is not None:
                self._live_log(f"Live logging DISABLED for {self.title}")

    def _ensure_live_monitor_started(self) -> None:
        if self._live_thread is not None and self._live_thread.is_alive():
            return
        stop_ev = threading.Event()
        self._live_stop = stop_ev

        def _monitor_loop() -> None:
            prev_presents: Optional[int] = None
            prev_cpu_ticks: Optional[int] = None
            prev_vram_mib: Optional[float] = None
            prev_rss_mib: Optional[float] = None
            prev_pcm_total: Optional[int] = None
            prev_pcm_nonzero: Optional[int] = None
            prev_ts = time.monotonic()
            prev_px = self._snapshot_proxy_bytes()
            zero_frame_secs = 0.0
            startup_stall_secs = 0.0
            try:
                clk_tck = float(os.sysconf("SC_CLK_TCK") or 100)
            except (AttributeError, ValueError, OSError):
                clk_tck = 100.0

            while not stop_ev.is_set():
                stop_ev.wait(2.0)
                if stop_ev.is_set():
                    break
                now = time.monotonic()
                watching = (
                    self.live_logging
                    or (now < self._post_resume_watch_until)
                    or (now < self._startup_watch_until)
                )
                if not watching or self.state != "RUNNING" or self.pid <= 0:
                    prev_presents = None
                    prev_cpu_ticks = None
                    prev_vram_mib = None
                    prev_rss_mib = None
                    prev_pcm_total = None
                    prev_pcm_nonzero = None
                    zero_frame_secs = 0.0
                    startup_stall_secs = 0.0
                    prev_ts = now
                    continue

                with self._live_poll_lock:
                    # Double-check state under lock so we NEVER poll layer IPC during SUSPENDING/CRIU dump!
                    if self.state != "RUNNING" or self.pid <= 0:
                        prev_presents = None
                        prev_cpu_ticks = None
                        prev_vram_mib = None
                        prev_rss_mib = None
                        zero_frame_secs = 0.0
                        startup_stall_secs = 0.0
                        continue
                    dt = max(0.1, now - prev_ts)
                    prev_ts = now

                    cur_px = self._snapshot_proxy_bytes()
                    px_deltas: Dict[str, tuple[int, int]] = {}
                    for k, (c, u) in cur_px.items():
                        pc, pu = prev_px.get(k, (0, 0))
                        px_deltas[k] = (max(0, c - pc), max(0, u - pu))
                    prev_px = cur_px

                    layer_st = None
                    try:
                        resp = LayerIpcClient(self.ipc_socket, timeout_seconds=1.0).get_status()
                        layer_st = resp.layer_status
                    except OSError:
                        pass

                    # Multi-process Proton games often register Wine's `explorer.exe` first
                    # (`sc=0`) before the real game executable opens its own layer socket.
                    # Re-select the primary socket whenever `sc == 0` so telemetry & stall
                    # diagnostics always target the real game process!
                    if layer_st is None or layer_st.tracked_swapchains == 0:
                        prev_sock = self.ipc_socket
                        new_sock = self.refresh_primary_layer_socket()
                        if new_sock != prev_sock or layer_st is None:
                            try:
                                resp2 = LayerIpcClient(self.ipc_socket, timeout_seconds=1.0).get_status()
                                if resp2.layer_status is not None:
                                    layer_st = resp2.layer_status
                            except OSError:
                                pass

                    if layer_st is None:
                        if self.live_logging:
                            self._live_log(
                                f"[LIVE] state={self.state} pid={self.pid} layer_ipc=UNREACHABLE ({self.ipc_socket.name})"
                            )
                        continue

                    cur_pres = int(layer_st.present_count)
                    d_pres = 0 if prev_presents is None else max(0, cur_pres - prev_presents)
                    prev_presents = cur_pres
                    fps = d_pres / dt
                    proc_cnt, rss_mib = self._get_tree_rss_mib()
                    cur_cpu_ticks = self._get_tree_cpu_ticks()
                    cpu_pct = (
                        0.0
                        if prev_cpu_ticks is None
                        else (max(0, cur_cpu_ticks - prev_cpu_ticks) / clk_tck) / dt * 100.0
                    )
                    prev_cpu_ticks = cur_cpu_ticks
                    vram_mib = round(int(layer_st.tracked_vram_bytes) / (1024 * 1024), 1)

                    pulse_c, pulse_u = px_deltas.get("pulse", (0, 0))
                    x11_c, x11_u = px_deltas.get("x11", (0, 0))
                    steam_c, steam_u = px_deltas.get("steam", (0, 0))
                    audio_active = (pulse_c + pulse_u) > 0
                    pcm_nz_tag = ""
                    pa_prx = self.bundle.proxies.get("pulse")
                    if pa_prx is not None and hasattr(pa_prx, "get_audio_telemetry"):
                        try:
                            atelem = pa_prx.get_audio_telemetry()
                            cur_pt = int(atelem.get("pcm_total", 0))
                            cur_pnz = int(atelem.get("pcm_nonzero", 0))
                            d_pt = max(0, cur_pt - prev_pcm_total) if prev_pcm_total is not None else 0
                            d_pnz = max(0, cur_pnz - prev_pcm_nonzero) if prev_pcm_nonzero is not None else 0
                            prev_pcm_total = cur_pt
                            prev_pcm_nonzero = cur_pnz
                            if d_pt > 0:
                                pcm_nz_tag = f" nz={d_pnz}/{d_pt}"
                        except Exception:
                            pass

                    if cur_pres > 0:
                        self._startup_watch_until = 0.0
                        startup_stall_secs = 0.0
                        if self.last_error.startswith("Startup hang detected"):
                            self.last_error = ""

                    # Catch-all STEAM_GAME X11 tagging for Gamescope Gaming Mode focus in case
                    # a top-level game window appeared before the proxy window callback armed.
                    app_id_int = self._steam_app_id_int()
                    if app_id_int > 0 and not self._steam_game_tagged_wids:
                        try:
                            found_wids = find_windows_for_pid(
                                self.pid,
                                display=self.upstream_display,
                                extra_pids=[self.ns_pid],
                                only_mapped=False,
                            )
                            untagged = [w for w in found_wids if w not in self._steam_game_tagged_wids]
                            if untagged:
                                n_tag = tag_windows_steam_game(
                                    untagged, app_id_int, display=self.upstream_display
                                )
                                if n_tag > 0:
                                    self._steam_game_tagged_wids.update(untagged)
                                    self._log(
                                        f"Tagged X11 window(s) {[hex(w) for w in untagged]} with "
                                        f"STEAM_GAME={app_id_int} (Gamescope focus ready)"
                                    )
                        except Exception:
                            pass

                    if self.live_logging:
                        self._live_log(
                            f"[LIVE] state={self.state} fps={fps:.1f} pres={cur_pres}(+{d_pres}) "
                            f"sc={layer_st.tracked_swapchains} vram={vram_mib}MiB rss={rss_mib}MiB "
                            f"cpu={cpu_pct:.1f}% procs={proc_cnt} drm_fds={layer_st.open_drm_fds} "
                            f"sock={self.ipc_socket.name} "
                            f"x11=(+{x11_c}/+{x11_u}B) pulse=(+{pulse_c}/+{pulse_u}B{pcm_nz_tag}) steam=(+{steam_c}/+{steam_u}B)"
                        )

                    if layer_st.tracked_swapchains > 0 and d_pres == 0:
                        zero_frame_secs += dt
                        startup_stall_secs = 0.0
                        if zero_frame_secs >= 5.0:
                            reason = (
                                f"0 frames for {zero_frame_secs:.0f}s while audio active (pulse +{pulse_c + pulse_u}B)"
                                if audio_active
                                else f"0 frames for {zero_frame_secs:.0f}s (x11 +{x11_c + x11_u}B)"
                            )
                            self._capture_live_stall_diag(reason, px_deltas)
                    elif is_startup_hang_sample(
                        tracked_swapchains=int(layer_st.tracked_swapchains),
                        present_count=cur_pres,
                        x11_delta_bytes=x11_c + x11_u,
                        pulse_delta_bytes=pulse_c + pulse_u,
                        cpu_pct=cpu_pct,
                        vram_mib=vram_mib,
                        prev_vram_mib=prev_vram_mib,
                        rss_mib=rss_mib,
                        prev_rss_mib=prev_rss_mib,
                    ):
                        zero_frame_secs = 0.0
                        startup_stall_secs += dt
                        if startup_stall_secs >= 10.0:
                            reason = (
                                f"startup hang before swapchain (sc=0, vram={vram_mib}MiB, rss={rss_mib}MiB, "
                                f"cpu={cpu_pct:.1f}%, 0 X11/Pulse activity for {startup_stall_secs:.0f}s)"
                            )
                            self._capture_live_stall_diag(reason, px_deltas)
                            if not self.last_error:
                                self.last_error = (
                                    f"Startup hang detected ({reason}); thread backtraces saved to SleepyMachine logs."
                                )
                    else:
                        zero_frame_secs = 0.0
                        startup_stall_secs = 0.0
                    prev_vram_mib = vram_mib
                    prev_rss_mib = rss_mib

        t = threading.Thread(target=_monitor_loop, name=f"LiveLog-{self.app_id}", daemon=True)
        self._live_thread = t
        t.start()

    def _stop_live_monitor(self) -> None:
        ev = self._live_stop
        th = self._live_thread
        if ev is not None:
            ev.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.5)
        self._live_stop = None
        self._live_thread = None

    def _cancel_bg_compress(self) -> None:
        ev = self._bg_compress_cancel
        th = self._bg_compress_thread
        if ev is not None:
            ev.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=5.0)
        self._bg_compress_cancel = None
        self._bg_compress_thread = None
        self.bg_compressing = False

    def _save_criu_log(self, images_dir: Path, op: str) -> Optional[Path]:
        """Preserve CRIU `dump.log` / `restore.log` into persistent logs for post-mortem diagnosis."""
        src = images_dir / f"{op}.log"
        if not src.is_file():
            return None
        try:
            plog_dir = get_persistent_log_dir()
            stamp = time.strftime("%Y%m%d-%H%M%S")
            dst = plog_dir / f"criu-{self.app_id}-{op}-{stamp}.log"
            shutil.copy2(src, dst)
            try:
                shutil.copy2(src, Path(f"/tmp/sleepymachine-last-criu-{op}.log"))
            except OSError:
                pass
            return dst
        except OSError:
            return None

    def _steam_app_id_int(self) -> int:
        s = str(self.app_id or "").strip()
        if s.isdigit():
            val = int(s)
            if val > 0:
                return val
        return 0

    def _arm_steam_game_window_tagger(self) -> None:
        """Tag newly-created/mapped top-level X11 windows with `STEAM_GAME = CARDINAL(app_id)`.

        Replaces `gameoverlayrenderer.so`'s `XCreateWindow` hook out-of-band so Gamescope in
        SteamOS Gaming Mode immediately switches away from the Steam loading spinner to the
        game window without injecting `gameoverlayrenderer.so` into Wine/Proton.
        """
        app_id_int = self._steam_app_id_int()
        if app_id_int <= 0 or "x11" not in self.bundle.proxies:
            return
        if self._steam_tag_thread is not None and self._steam_tag_thread.is_alive():
            self.bundle.set_x11_window_callback(self._enqueue_steam_game_tag)
            return

        q: queue.Queue[Optional[int]] = queue.Queue(maxsize=256)
        self._steam_tag_queue = q

        def _tag_worker() -> None:
            while True:
                try:
                    wid = q.get(timeout=1.0)
                except queue.Empty:
                    if self.state == "CLOSED":
                        break
                    continue
                if wid is None:
                    break
                if wid in self._steam_game_tagged_wids or self.state == "CLOSED":
                    continue
                # Retry briefly because X11ProtocolProxy notifies as soon as the client's
                # CreateWindow/MapWindow is forwarded to Xwayland (may take a few ms to materialize).
                for delay in (0.0, 0.05, 0.15, 0.35):
                    if self.state == "CLOSED":
                        break
                    if delay > 0:
                        time.sleep(delay)
                    try:
                        tagged = tag_windows_steam_game(
                            [wid], app_id_int, display=self.upstream_display
                        )
                    except Exception:
                        tagged = 0
                    if tagged > 0:
                        first_tag = len(self._steam_game_tagged_wids) == 0
                        self._steam_game_tagged_wids.add(wid)
                        if first_tag:
                            self._log(
                                f"Tagged X11 window {hex(wid)} with STEAM_GAME={app_id_int} "
                                "(Gamescope focus ready)"
                            )
                        break

        th = threading.Thread(target=_tag_worker, name=f"SteamGameTag-{self.app_id}", daemon=True)
        self._steam_tag_thread = th
        th.start()
        self.bundle.set_x11_window_callback(self._enqueue_steam_game_tag)

    def _enqueue_steam_game_tag(self, wid: int) -> None:
        q = self._steam_tag_queue
        if q is None or wid <= 0 or wid in self._steam_game_tagged_wids:
            return
        try:
            q.put_nowait(int(wid))
        except queue.Full:
            pass

    def _stop_steam_game_window_tagger(self) -> None:
        try:
            self.bundle.set_x11_window_callback(None)
        except Exception:
            pass
        q = self._steam_tag_queue
        th = self._steam_tag_thread
        if q is not None:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)
        self._steam_tag_queue = None
        self._steam_tag_thread = None

    def _wait_for_lingering_host_wineserver(self, compat_data_path: str, timeout: float = 5.0) -> None:
        """Wait briefly if an exiting host `wineserver` (e.g. Steam's pre-launch installscript
        running with ntsync) still owns this Proton prefix's `/tmp/.wine-<uid>/server-*` dir."""
        if not compat_data_path:
            return
        pfx = Path(compat_data_path) / "pfx"
        try:
            st = pfx.stat()
        except OSError:
            return
        server_dir = f"/tmp/.wine-{self.uid}/server-{st.st_dev:x}-{st.st_ino:x}"
        if not os.path.isdir(server_dir):
            return

        def _find_host_wineserver_pid() -> int:
            try:
                entries = os.listdir("/proc")
            except OSError:
                return 0
            for name in entries:
                if not name.isdigit():
                    continue
                try:
                    comm = Path(f"/proc/{name}/comm").read_text(encoding="utf-8", errors="ignore").strip()
                    if comm != "wineserver":
                        continue
                    cwd_link = os.readlink(f"/proc/{name}/cwd")
                    if cwd_link == server_dir:
                        return int(name)
                except OSError:
                    continue
            return 0

        ws_pid = _find_host_wineserver_pid()
        if ws_pid <= 0:
            return
        self._log(
            f"Waiting up to {timeout:.1f}s for lingering host wineserver (PID {ws_pid}) "
            f"in {server_dir} to exit before launching isolated Proton…"
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not is_pid_alive(ws_pid) or _find_host_wineserver_pid() <= 0:
                self._log(f"Lingering host wineserver (PID {ws_pid}) exited cleanly.")
                return
            time.sleep(0.15)
        self._log(f"Lingering host wineserver (PID {ws_pid}) still running after {timeout:.1f}s; continuing launch.")

    def _kill_process_tree(self, root_pid: int) -> None:
        if root_pid <= 0:
            return
        pids = sorted(_collect_tree_pids(root_pid, include_ns_pids=False), reverse=True)
        for p in pids:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and any(is_pid_alive(p) for p in pids):
            time.sleep(0.05)
        for p in pids:
            if is_pid_alive(p):
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass

    def _handle_steam_stop(self) -> None:
        """Called when Steam kills our sentinel PID (user clicked 'Stop' in Steam)."""
        if self.state != "RUNNING":
            return
        self._log(f"Steam clicked 'Stop' — closing {self.title} (PID {self.pid}) cleanly…")
        self.terminate()

    def launch(
        self,
        cmd: Sequence[str],
        use_zink: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
        wait_ipc_timeout: float = 20.0,
        is_proton: Optional[bool] = None,
    ) -> int:
        heal_wine_tmp_dir_permissions(self.uid)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.session_dir, 0o755)
        self.layer_socks_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.layer_socks_dir, 0o777)
        for old_s in self.layer_socks_dir.glob("*.sock"):
            try:
                old_s.unlink()
            except OSError:
                pass
        if self.ipc_socket.exists():
            self.ipc_socket.unlink()

        proxy_env = self.bundle.start()
        self._arm_steam_game_window_tagger()
        self._log(
            f"Started GameProxyBundle ({', '.join(sorted(self.bundle.proxies.keys()))}) "
            f"DISPLAY={proxy_env.get('DISPLAY', 'none')}"
        )

        env = os.environ.copy()
        env.update(proxy_env)
        env["VK_ADD_IMPLICIT_LAYER_PATH"] = str(self.layer_build_dir)
        env["STEAM_QUICK_RESUME"] = "1"
        env["STEAM_QUICK_RESUME_SOCK_DIR"] = str(self.layer_socks_dir)
        env["STEAM_QUICK_RESUME_SOCK"] = str(self.ipc_socket)
        env["STEAM_QUICK_RESUME_PROGRESS_FILE"] = str(self.vk_progress_file)
        env.setdefault("STEAM_QUICK_RESUME_LOG", "info")
        if self.app_id and self.app_id != "0":
            env["SteamAppId"] = self.app_id
            env["SteamGameId"] = self.app_id
            env["STEAM_COMPAT_INSTALL_PATH"] = str(self.cwd)
        if use_zink:
            env["__GLX_VENDOR_LIBRARY_NAME"] = "mesa"
            env["MESA_LOADER_DRIVER_OVERRIDE"] = "zink"
        # Route audio through PulseAudio proxy (pipewire-pulse) so audio streams survive CRIU
        # without losing shared pipewire-memfd mappings across checkpoint/restore.
        # IMPORTANT: NEVER set ALSOFT_DRIVERS=pulse or SDL_AUDIODRIVER=pulseaudio for Proton/Wine
        # games! Windows soft_oal.dll (e.g. Stardew Valley) and Windows SDL2.dll only support
        # Windows backends (wasapi/dsound/winmm), which Wine's winepulse.drv already routes to
        # our PulseProxy via PULSE_SERVER. Setting Linux-only names on Proton kills game audio!
        detected_proton = (
            bool(is_proton)
            if is_proton is not None
            else (
                any(Path(str(c)).name in ("proton", "wine", "wine64") for c in cmd)
                or bool(env.get("STEAM_COMPAT_DATA_PATH"))
            )
        )
        if "pulse" in self.bundle.proxies and not detected_proton:
            env.setdefault("ALSOFT_DRIVERS", "pulse")
            env.setdefault("SDL_AUDIODRIVER", "pulseaudio")
        elif detected_proton:
            if env.get("ALSOFT_DRIVERS") == "pulse":
                env.pop("ALSOFT_DRIVERS", None)
            if env.get("SDL_AUDIODRIVER") == "pulseaudio":
                env.pop("SDL_AUDIODRIVER", None)
        if extra_env:
            env.update(extra_env)

        if detected_proton:
            self._wait_for_lingering_host_wineserver(str(env.get("STEAM_COMPAT_DATA_PATH") or ""))

        # Strip Steam's Linux `gameoverlayrenderer.so` from `LD_PRELOAD` whenever Steam's Vulkan
        # overlay is disabled (`DISABLE_VK_LAYER_VALVE_steam_overlay_1=1` is set for CRIU safety).
        # Leaving `gameoverlayrenderer.so` in `LD_PRELOAD` injects `libGLX_mesa.so.0` + `libX11.so.6`
        # and X11 hooks (`XOpenDisplay`/`XCreateWindow`/`XNextEvent`/`XSetErrorHandler`) into every
        # Wine process including `wineserver` and `services.exe`.
        if os.environ.get("SQR_KEEP_STEAM_OVERLAY_PRELOAD") != "1":
            raw_preload = env.get("LD_PRELOAD", "").strip()
            if raw_preload:
                kept_preloads = [
                    tok
                    for tok in raw_preload.split(":")
                    if tok and Path(tok).name != "gameoverlayrenderer.so"
                ]
                if kept_preloads:
                    env["LD_PRELOAD"] = ":".join(kept_preloads)
                else:
                    env.pop("LD_PRELOAD", None)

        # Route Steamworks IPC (`127.0.0.1:57343`) through SteamIpcProxy so Steam stops showing
        # "Playing" / stops counting playtime while suspended and reconnects cleanly on resume!
        if self.steam_proxy.shim_path.is_file() and self.steam_proxy.is_upstream_steam_listening():
            steam_env = self.steam_proxy.start()
            if steam_env:
                env["SQR_STEAM_IPC_PROXY_PORT"] = steam_env["SQR_STEAM_IPC_PROXY_PORT"]
                env["SQR_STEAM_IPC_UPSTREAM_PORT"] = steam_env["SQR_STEAM_IPC_UPSTREAM_PORT"]
                env.setdefault("SQR_REMAP_MONOTONIC_RAW", "1")
                existing_preload = env.get("LD_PRELOAD", "").strip()
                shim_str = steam_env["SQR_STEAM_SHIM_PATH"]
                env["LD_PRELOAD"] = f"{shim_str}:{existing_preload}" if existing_preload else shim_str
                self._log(
                    f"Started SteamIpcProxy on 127.0.0.1:{steam_env['SQR_STEAM_IPC_PROXY_PORT']} "
                    "(ephemeral sentinel PID + clean Steam suspend/reconnect)"
                )

        self._launch_env_summary = build_sanitized_launch_env_summary(env)

        env_file = self.session_dir / "launch_env.json"
        env_file.write_text(json.dumps(env), encoding="utf-8")
        os.chmod(env_file, 0o600)

        self._pre_launch_windows = set(list_client_windows(display=self.upstream_display))

        res = self.runner.run(
            [
                "launch",
                "--uid", str(self.uid),
                "--gid", str(self.gid),
                "--cwd", str(self.cwd),
                "--env-file", str(env_file),
                "--delete-env-file",
                "--log-file", str(self.game_log),
                "--",
                *[str(c) for c in cmd],
            ],
            timeout=15.0,
        )
        if not res.get("ok"):
            self.bundle.stop_all()
            raise RuntimeError(f"Failed to launch {self.title} via CRIU helper: {res.get('error')}")

        self.pid = int(res.get("pid", 0))
        self.ns_pid = int(res.get("ns_pid", 2))
        self.launcher_pid = self.pid
        self._log(
            f"Launched {self.title} in isolated PID+mount ns (host PID {self.pid}, ns PID {self.ns_pid}); "
            "waiting for Vulkan layer IPC…"
        )

        deadline = time.monotonic() + wait_ipc_timeout
        launch_started = time.monotonic()
        exited_early = False
        while time.monotonic() < deadline:
            live = self.discover_live_layer_sockets()
            if live:
                primary_sock = self.refresh_primary_layer_socket()
                st_obj = dict(live).get(primary_sock) or live[0][1]
                self.state = "RUNNING"
                self._startup_watch_until = time.monotonic() + 120.0
                self._ensure_live_monitor_started()
                self._log(
                    f"Connected to {self.title} layer IPC (host PID {self.pid}, ns PID {st_obj.pid}, sock={primary_sock.name})"
                )
                return self.pid
            # Detect early game exit/crash instead of spinning for the full timeout
            if time.monotonic() - launch_started > 0.5 and self.pid > 0 and not is_pid_alive(self.pid):
                exited_early = True
                break
            time.sleep(0.1)

        log_tail = ""
        if self.game_log.is_file():
            log_tail = self.game_log.read_text(encoding="utf-8", errors="replace")[-1500:]
        self.terminate()
        if exited_early:
            raise RuntimeError(
                f"{self.title} (PID {self.pid}) exited before initializing Vulkan layer socket {self.ipc_socket}.\n{log_tail}"
            )
        raise RuntimeError(f"Timed out waiting for Vulkan layer socket {self.ipc_socket}.\n{log_tail}")

    def suspend_to_disk(
        self,
        store: SnapshotStore,
        codec: Optional[str] = None,
        game_on_microsd: bool = False,
        background_compress: Optional[bool] = None,
    ) -> SuspendOutcome:
        if self.state != "RUNNING" or self.pid <= 0:
            return SuspendOutcome(ok=False, message=f"Session is not running (state={self.state})")

        timings = StageTimingsMs()
        live_layers = self.discover_live_layer_sockets()
        if not live_layers:
            return SuspendOutcome(ok=False, message=f"No live Vulkan layer IPC sockets found for {self.title}")
        primary_sock = self.refresh_primary_layer_socket()

        # 1. Discover X11 windows BEFORE freeze/dump (supports both host PID & ALL child PID-ns _NET_WM_PIDs!)
        layer_ns_pids = [int(ls.pid) for _, ls in live_layers if int(getattr(ls, "pid", 0) or 0) > 1]
        win_ids = find_windows_for_pid(
            self.pid,
            display=self.upstream_display,
            extra_pids=[self.ns_pid, *layer_ns_pids],
        )
        if not win_ids:
            # Safe fallback: only include newly-opened windows whose _NET_WM_PID is NOT a live host
            # process outside our game tree (never accidentally withdraw the Desktop Tester, Konsole, etc.!)
            host_tree = _collect_tree_pids(self.pid, include_ns_pids=False)
            now_wins = set(list_client_windows(display=self.upstream_display))
            candidates = sorted(now_wins - self._pre_launch_windows)
            filtered: List[int] = []
            for wid in candidates:
                wpid = get_window_pid(wid, display=self.upstream_display)
                if wpid is not None and wpid not in host_tree and is_pid_alive(wpid):
                    # Verify this isn't a low namespace PID colliding with a system daemon (host PID > 500 is desktop app)
                    if wpid > 500:
                        continue
                filtered.append(wid)
            win_ids = filtered
        self._log(
            f"Detected {len(win_ids)} X11 window(s) for PID {self.pid} (ns={self.ns_pid}): "
            f"{[hex(w) for w in win_ids]} | live Vulkan processes={len(live_layers)}"
        )

        # Capture a small last-frame thumbnail BEFORE FREEZE / hide_windows so suspended game cards
        # show the exact moment the user paused! Never blocks or fails suspend.
        staged_thumb: Optional[Path] = None
        if os.environ.get("SQR_SKIP_THUMBNAIL") != "1":
            try:
                staged_thumb = capture_window_thumbnail(
                    win_ids,
                    self.session_dir / "last_frame_thumb.jpg",
                    display=self.upstream_display,
                    max_width=320,
                )
                if staged_thumb is not None:
                    self._log(f"Captured last-frame thumbnail: {staged_thumb.name} ({staged_thumb.stat().st_size} B)")
            except Exception as exc:
                self._log(f"Thumbnail capture skipped: {exc}")
                staged_thumb = None

        # Mark SUSPENDING BEFORE FREEZE so Desktop Tester / Decky / session_server / live monitor
        # stop polling `layer-*.sock` immediately — eliminating the CRIU "Runaway socket" dump race!
        self.state = "SUSPENDING"
        with self._live_poll_lock:
            pass
        self.game_on_microsd = bool(game_on_microsd)

        # Estimate total suspend duration from live VRAM + process RSS so UI shows live speed, % & ETA
        eff_codec_plan = codec or store.config.compression or "zstd-fast"
        use_bg_plan = (
            background_compress
            if background_compress is not None
            else (store.config.background_compression and os.environ.get("SQR_SYNC_COMPRESS") != "1")
        )
        fg_compress_plan = (eff_codec_plan != "none") and (not use_bg_plan)
        suspend_stages = 3 if fg_compress_plan else 2

        est_vram = sum(int(getattr(ls, "tracked_vram_bytes", 0) or 0) for _, ls in live_layers)
        live_rss = self._measure_tree_rss_bytes()
        est_raw_bytes = max(live_rss + est_vram, int(est_vram * 2.0), 128 * 1024 * 1024)
        est_vram_gb = est_vram / (1024 ** 3)
        est_raw_gb = est_raw_bytes / (1024 ** 3)
        est_freeze_sec = max(0.6, est_vram_gb / 0.35)
        est_dump_sec = max(0.6, est_raw_gb / 1.8)
        est_comp_sec = (max(0.5, est_raw_gb / 1.25)) if fg_compress_plan else 0.0
        est_total_sec = est_freeze_sec + est_dump_sec + est_comp_sec
        op_t0 = time.monotonic()
        self._clear_vk_progress_file()
        self._active_images_dir = None
        self._active_slot_dir = None
        vram_lbl = f" ({est_vram / (1024 ** 3):.2f} GiB)" if est_vram >= 512 * 1024 * 1024 else (
            f" ({est_vram / (1024 ** 2):.0f} MiB)" if est_vram >= 16 * 1024 * 1024 else ""
        )
        self._set_progress(
            active=True,
            operation="suspend",
            stage="gpu_freeze",
            stage_label=f"Saving GPU VRAM{vram_lbl}…",
            stage_index=1,
            stage_total=suspend_stages,
            started_at=op_t0,
            stage_started_at=op_t0,
            est_total_sec=est_total_sec,
            est_stage_sec=est_freeze_sec,
            est_remaining_after_sec=est_dump_sec + est_comp_sec,
            vram_bytes=est_vram,
            raw_bytes=est_raw_bytes,
            compressed_bytes=0,
            bytes_done=0,
            bytes_total=est_vram,
            speed_mb_per_sec=0.0,
            compression_mb_per_sec=0.0,
            compression_codec=eff_codec_plan,
        )

        # 2. FREEZE ALL live Vulkan layer processes in parallel (e.g. Proton helpers + game .exe)
        from concurrent.futures import ThreadPoolExecutor

        t_freeze0 = time.perf_counter()
        frozen_sockets: List[Path] = []
        vram_evicted = 0
        primary_presents = 0

        def _freeze_one(sp: Path) -> Tuple[Path, Any, Optional[str]]:
            c = LayerIpcClient(sp, timeout_seconds=45.0)
            try:
                fr_resp = c.freeze()
                return (sp, fr_resp, None)
            except OSError as exc:
                return (sp, None, str(exc))

        if len(live_layers) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(live_layers))) as pool:
                freeze_results = list(pool.map(lambda pair: _freeze_one(pair[0]), live_layers))
        else:
            freeze_results = [_freeze_one(live_layers[0][0])]

        freeze_err: Optional[str] = None
        for sock_path, fr, err_s in freeze_results:
            if err_s is not None:
                if freeze_err is None:
                    freeze_err = f"Layer FREEZE IPC failed on {sock_path.name}: {err_s}"
                continue
            if fr.status != IpcStatus.OK or fr.layer_status is None or fr.layer_status.open_drm_fds != 0:
                try:
                    LayerIpcClient(sock_path, timeout_seconds=10.0).abort_freeze()
                except OSError:
                    pass
                if freeze_err is None:
                    freeze_err = (
                        f"Layer FREEZE failed on {sock_path.name} "
                        f"(status={fr.status.name}, drm_fds={fr.layer_status.open_drm_fds if fr.layer_status else '?'})"
                    )
                continue
            frozen_sockets.append(sock_path)
            vram_evicted += fr.layer_status.evicted_host_bytes
            if sock_path == primary_sock:
                primary_presents = fr.layer_status.present_count

        if freeze_err is not None:
            for fs in frozen_sockets:
                try:
                    LayerIpcClient(fs, timeout_seconds=30.0).thaw()
                except OSError:
                    pass
            self._set_progress(active=False, stage="failed", stage_label="Suspend failed during GPU save")
            self.state = "RUNNING"
            return SuspendOutcome(ok=False, message=freeze_err, timings=timings)

        timings.freeze_ms = round((time.perf_counter() - t_freeze0) * 1000.0, 2)
        self._clear_vk_progress_file()
        self._frozen_layer_sockets = frozen_sockets
        self.pre_suspend_present_count = primary_presents
        evict_mbps = (
            (vram_evicted / (1024 * 1024)) / (timings.freeze_ms / 1000.0)
            if timings.freeze_ms > 10.0 and vram_evicted > 0
            else 0.0
        )
        self._set_progress(
            active=True,
            operation="suspend",
            stage="criu_dump",
            stage_label="Writing memory to disk…",
            stage_index=2,
            stage_total=suspend_stages,
            stage_started_at=time.monotonic(),
            est_stage_sec=est_dump_sec,
            est_remaining_after_sec=est_comp_sec,
            vram_bytes=vram_evicted,
            raw_bytes=est_raw_bytes,
            bytes_done=0,
            bytes_total=est_raw_bytes,
            speed_mb_per_sec=evict_mbps,
        )

        # 2b. Snapshot live sysfs hardware identities for open input char devices BEFORE
        #     disconnecting Steamworks IPC (because stopping the sentinel PID causes Steam
        #     to immediately destroy its virtual Xbox 360 `/dev/input/event*` node!).
        pre_dev_identities: Dict[str, Dict[str, str]] = {}
        try:
            for drec in find_tree_external_char_devices(self.pid):
                dp = str(drec.get("path") or "")
                clean_dp = dp[:-10] if dp.endswith(" (deleted)") else dp
                if clean_dp and clean_dp not in pre_dev_identities:
                    ident = _query_sysfs_dev_identity(clean_dp)
                    if ident is not None:
                        pre_dev_identities[clean_dp] = ident
        except Exception:
            pass

        # 3. Pause all proxies FIRST (so hide_windows X11 events are buffered in proxy, NOT dropped in old kernel socket queue!)
        proxy_summary = self.bundle.pause_all()
        old_sentinel = self.steam_proxy.pause_and_disconnect_steam()
        if old_sentinel:
            self._log(f"Disconnected Steamworks IPC & stopped sentinel PID {old_sentinel} (Steam -> Not Playing).")
        # Give any in-flight layer IPC status poll 100ms to finish & close before CRIU scans sockets
        time.sleep(0.10)

        # 4. Capture EWMH _NET_WM_STATE atom names (e.g. _NET_WM_STATE_FULLSCREEN) before
        #    withdrawing X11 windows so fullscreen state survives full reboots!
        wm_state_names = get_window_wm_state_names(win_ids, display=self.upstream_display)
        if os.environ.get("SQR_SKIP_HIDE_WINDOW") != "1":
            hidden_count = hide_windows(win_ids, display=self.upstream_display)
            self.hidden_window_ids = list(win_ids)
            if hidden_count:
                self._log(f"Withdrew {hidden_count} X11 window(s) from screen & taskbar.")
        else:
            self.hidden_window_ids = []

        # 5. Gather every connected AF_UNIX SOCK_STREAM inode, O_NONBLOCK flags, & external char devices (/dev/hidraw*)
        #    Include any post-reboot keepalive socketpairs (`_held_idle_peers`) so the 2nd+ suspend/resume
        #    after a reboot passes `--inherit-fd` for them instead of letting CRIU crash trying to
        #    `connect()` to an unnamed peer socket!
        held_idle_inodes = set(self.bundle.get_held_idle_client_inodes())
        proxied_inodes = set(self.bundle.get_all_proxied_client_inodes()) | held_idle_inodes
        tree_inodes = set(find_tree_connected_unix_stream_inodes(self.pid))
        nonblock_inodes = find_tree_nonblock_socket_inodes(self.pid)
        ext_devs = find_tree_external_char_devices(self.pid)
        all_external_inodes = sorted(proxied_inodes | tree_inodes)
        unproxied = sorted(tree_inodes - proxied_inodes)
        self._log(
            f"Paused proxies: { {k: len(v) for k, v in proxy_summary.items() if v} } "
            f"(total external unix sockets={len(all_external_inodes)}, nonblock={len(nonblock_inodes & proxied_inodes)}, "
            f"keepalive={len(held_idle_inodes)}, unproxied={len(unproxied)}, ext_char_devs={len(ext_devs)})"
        )

        # 5. Register SnapshotSlot in NVMe store
        slot_id = f"app_{self.app_id}_{int(time.time())}"
        slot = store.register_slot(
            slot_id=slot_id,
            app_id=self.app_id,
            title=self.title,
            pid=self.pid,
            size_bytes=0,
            game_on_microsd=game_on_microsd,
        )
        slot.vram_evicted_bytes = vram_evicted
        if staged_thumb is not None and staged_thumb.is_file():
            try:
                final_thumb = Path(slot.images_dir).parent / f"thumb{staged_thumb.suffix}"
                shutil.copy2(staged_thumb, final_thumb)
                slot.thumbnail_path = str(final_thumb)
                self.last_thumbnail_path = final_thumb
                self.last_thumbnail_data_url = thumbnail_to_data_url(final_thumb)
            except OSError:
                pass
        if all_external_inodes:
            slot.wayland_inode = all_external_inodes[0]
        images_dir = Path(slot.images_dir)
        self._active_images_dir = images_dir
        self._active_slot_dir = images_dir.parent

        criu_plugins_dir = self.layer_build_dir / "criu_plugins"
        if criu_plugins_dir.is_dir():
            empty_plugins_dir = criu_plugins_dir
        else:
            empty_plugins_dir = images_dir.parent / "empty_plugins"
            empty_plugins_dir.mkdir(parents=True, exist_ok=True)

        # Record the game's ACTUAL virtual CLOCK_MONOTONIC / CLOCK_BOOTTIME (including any active
        # CLONE_NEWTIME offset from previous resumes) so multi-cycle suspends + reboots never drift!
        self.suspended_at_monotonic = time.monotonic() + float(self.active_timens_mono_offset)
        self.suspended_at_boottime = read_boottime_seconds() + float(self.active_timens_boot_offset)
        slot.suspended_at_monotonic = self.suspended_at_monotonic
        slot.suspended_at_boottime = self.suspended_at_boottime

        # 5b. Capture cold-boot recovery state (ephemeral /tmp & /dev/shm files, X11 protocol state,
        #     PulseAudio stream state, and SteamIpcProxy TCP_REPAIR snapshot) BEFORE `criu dump` kills
        #     the process tree (and refresh X11/Pulse/TCP/ephemeral AFTER dump for 100% exact sync!).
        slot_dir = images_dir.parent
        ephemeral_dir = slot_dir / "ephemeral_files"
        ephemeral_manifest: Dict[str, Any] = {}
        x11_state_export: Dict[str, Any] = {}
        pulse_state_export: Dict[str, Any] = {}
        steam_ipc_export: Dict[str, Any] = {}
        tcp_snaps_by_fd: Dict[int, Dict[str, Any]] = {}
        try:
            ephemeral_manifest = capture_ephemeral_tree_state(
                self.pid,
                ephemeral_dir,
                extra_dirs=[self.session_dir, self.layer_socks_dir, self.bundle.session_dir],
                extra_listening_paths=list(self._frozen_layer_sockets),
            )
            x11_state_export = self.bundle.export_x11_state(allowed_inodes=proxied_inodes)
            pulse_state_export = self.bundle.export_pulse_state(allowed_inodes=proxied_inodes)
            steam_fds = self.steam_proxy.get_client_socket_fds()
            if steam_fds:
                snap_args = ["tcp-snapshot", "--pid", str(os.getpid())]
                for _cid, fd_num in steam_fds:
                    snap_args.extend(["--fd", str(fd_num)])
                snap_res = self.runner.run(snap_args, timeout=15.0)
                if snap_res.get("ok"):
                    for item in snap_res.get("sockets") or []:
                        if isinstance(item, dict) and "fd" in item:
                            tcp_snaps_by_fd[int(item["fd"])] = item
                else:
                    self._log(f"Cold-boot TCP_REPAIR snapshot warning: {snap_res.get('error')}")
            steam_ipc_export = self.steam_proxy.export_state(tcp_snapshots_by_fd=tcp_snaps_by_fd)
        except Exception as exc:
            self._log(f"Cold-boot state capture warning (same-boot resume unaffected): {exc}")

        # 6. Run privileged `criu dump` (exits/kills the game process upon success -> 0 RAM, 0 VRAM!)
        dump_args = [
            "dump",
            "--pid", str(self.pid),
            "--ns-pid", str(self.ns_pid),
            "--images-dir", str(images_dir),
            "--empty-plugins-dir", str(empty_plugins_dir),
            "--chown-uid", str(self.uid),
            "--chown-gid", str(self.gid),
        ]
        if unproxied:
            dump_args.append("--ext-unix-sk")
        for ino in all_external_inodes:
            dump_args.extend(["--external", f"unix[{ino}]"])

        dump_res = self.runner.run(dump_args, timeout=120.0)
        timings.criu_dump_ms = float(dump_res.get("criu_dump_ms", 0.0))
        nl_drain = dump_res.get("netlink_drain") or {}
        if nl_drain.get("netlink_sockets"):
            self._log(
                f"Pre-dump netlink drain: sockets={nl_drain.get('netlink_sockets')}, "
                f"packets={nl_drain.get('drained_packets')}, bytes={nl_drain.get('drained_bytes')}, "
                f"attempts={dump_res.get('attempts', 1)}"
            )
        if dump_res.get("used_tcp_close_fallback"):
            self._log("CRIU dump succeeded using --tcp-close fallback for external TCP socket(s).")

        if not dump_res.get("ok"):
            self._active_images_dir = None
            self._active_slot_dir = None
            err_detail = str(dump_res.get("dump_log_errors") or dump_res.get("stderr") or dump_res.get("error") or "")
            saved_log = self._save_criu_log(images_dir, "dump")
            log_hint = f" (full log: {saved_log.name})" if saved_log else ""
            # Clean rollback: discard failed slot first so disk space never leaks, then resume proxies & thaw!
            self.last_error = f"criu dump failed (rc={dump_res.get('returncode', -1)}){log_hint}: {err_detail[-1200:]}"
            self._log(f"criu dump failed (rc={dump_res.get('returncode', -1)}){log_hint}:\n{err_detail[-1500:]}")
            self._log(f"criu dump failed — rolling back and resuming {self.title} cleanly…")
            store.discard_slot(slot_id)
            self.steam_proxy.reconnect_and_resume()
            self.bundle.resume_all()
            for fs in self._frozen_layer_sockets:
                try:
                    LayerIpcClient(fs, timeout_seconds=45.0).thaw()
                except OSError as exc:
                    self._log(f"Rollback THAW IPC warning on {fs.name}: {exc}")
            self._frozen_layer_sockets = []
            try:
                show_windows(
                    self.hidden_window_ids,
                    display=self.upstream_display,
                    app_id=self._steam_app_id_int() or None,
                )
            except Exception as exc:
                self._log(f"Rollback show_windows warning: {exc}")
            self.hidden_window_ids = []
            if self.pid > 0 and is_pid_alive(self.pid):
                self.state = "RUNNING"
            else:
                self._log(f"Game PID {self.pid} exited during rollback — closing session cleanly.")
                self.terminate()
            self._set_progress(active=False, stage="failed", stage_label="Suspend failed — rolled back")
            return SuspendOutcome(
                ok=False,
                message=f"criu dump failed (rc={dump_res.get('returncode', -1)}){log_hint}",
                timings=timings,
                error_detail=err_detail,
            )

        self.used_tcp_close_fallback = bool(dump_res.get("used_tcp_close_fallback", False))
        self.last_error = ""

        # Verify process has genuinely exited (0 RAM / 0 VRAM)
        wait_gone_deadline = time.monotonic() + 2.0
        while is_pid_alive(self.pid) and time.monotonic() < wait_gone_deadline:
            time.sleep(0.02)
        proc_gone = not is_pid_alive(self.pid)

        # CRITICAL: Re-copy ephemeral files (/dev/shm/wine-*-fsync, game.log, wineserver lock)
        # AND re-export X11/PulseAudio/TCP_REPAIR state AFTER `criu dump` atomically froze &
        # SIGKILLed the tree so `client_seq`, Pulse stream indices, TCP `send_seq`/`recv_seq`,
        # and shared memory are 100% bit-for-bit synchronized with the CRIU checkpoint!
        if ephemeral_manifest.get("files"):
            try:
                ref_stats = refresh_ephemeral_tree_files(ephemeral_manifest, ephemeral_dir)
                self._log(
                    f"Post-dump ephemeral sync: refreshed={ref_stats['refreshed']}/{len(ephemeral_manifest['files'])} "
                    f"({ref_stats['total_bytes'] / 1048576:.2f} MiB) "
                    f"[{', '.join(Path(str(f['path'])).name for f in ephemeral_manifest['files'])}]"
                )
            except Exception as exc:
                self._log(f"Post-dump ephemeral sync warning: {exc}")
        try:
            post_x11 = self.bundle.export_x11_state(allowed_inodes=proxied_inodes)
            if post_x11.get("channels"):
                x11_state_export = post_x11
            post_pulse = self.bundle.export_pulse_state(allowed_inodes=proxied_inodes)
            if post_pulse.get("channels"):
                pulse_state_export = post_pulse
            post_steam_fds = self.steam_proxy.get_client_socket_fds()
            if post_steam_fds:
                post_args = ["tcp-snapshot", "--pid", str(os.getpid())]
                for _cid, fd_num in post_steam_fds:
                    post_args.extend(["--fd", str(fd_num)])
                post_snap = self.runner.run(post_args, timeout=15.0)
                if post_snap.get("ok"):
                    for item in post_snap.get("sockets") or []:
                        if isinstance(item, dict) and "fd" in item and int(item.get("state", 1)) == 1:
                            tcp_snaps_by_fd[int(item["fd"])] = item
                steam_ipc_export = self.steam_proxy.export_state(tcp_snapshots_by_fd=tcp_snaps_by_fd)
        except Exception as exc:
            self._log(f"Post-dump protocol state refresh warning: {exc}")

        # 7. Preserve dump.log if verbose logging or debug dir enabled, then compress to NVMe
        dbg_dir_env = os.environ.get("SQR_CRIU_DEBUG_DIR")
        if dbg_dir_env:
            dbg_p = Path(dbg_dir_env)
            dbg_p.mkdir(parents=True, exist_ok=True)
            if (images_dir / "dump.log").is_file():
                shutil.copy2(images_dir / "dump.log", dbg_p / "dump.log")
        elif store.config.verbose_logging:
            self._save_criu_log(images_dir, "dump")

        if codec:
            store.update_config(compression=codec)
        eff_codec = codec or store.config.compression or "zstd-fast"
        slot.compression = eff_codec

        use_bg = (
            background_compress
            if background_compress is not None
            else (store.config.background_compression and os.environ.get("SQR_SYNC_COMPRESS") != "1")
        )

        raw_bytes = _dir_size_bytes(images_dir)
        self.dumped_inodes = proxied_inodes
        self.dumped_nonblock_inodes = nonblock_inodes & proxied_inodes
        self.dumped_keepalive_inodes = (
            set(proxy_summary.get("dbus_session") or ())
            | set(proxy_summary.get("dbus_system") or ())
            | held_idle_inodes
        ) & proxied_inodes
        self.dumped_ext_devs = ext_devs
        self.had_unproxied_sockets = bool(unproxied)
        self.suspended_slot_id = slot.slot_id
        self.suspended_at_wall = time.time()

        # Persist complete cold-boot recovery manifest into `slot_dir/reboot_state.json`
        # so this snapshot can be resumed cleanly even after a full reboot or shutdown + power-on!
        try:
            dev_meta_identities = capture_dev_meta_identities(
                images_dir, pre_identities=pre_dev_identities
            )
            reboot_state = {
                "version": 1,
                "cold_boot_capable": True,
                "slot_id": slot.slot_id,
                "app_id": self.app_id,
                "title": self.title,
                "cwd": str(self.cwd),
                "uid": self.uid,
                "gid": self.gid,
                "ns_pid": self.ns_pid,
                "session_dir": str(self.session_dir),
                "ipc_socket": str(self.ipc_socket),
                "layer_socks_dir": str(self.layer_socks_dir),
                "frozen_layer_sockets": [str(p) for p in self._frozen_layer_sockets],
                "game_log": str(self.game_log),
                "vk_progress_file": str(self.vk_progress_file),
                "proxy_dir": str(self.bundle.session_dir),
                "proxy_display_num": self.bundle.proxy_display_num,
                "upstream_display": self.upstream_display,
                "upstream_wayland": self.upstream_wayland,
                "upstream_gamescope_wayland": os.environ.get("GAMESCOPE_WAYLAND_DISPLAY", ""),
                "dumped_inodes": sorted(int(i) for i in self.dumped_inodes),
                "dumped_nonblock_inodes": sorted(int(i) for i in self.dumped_nonblock_inodes),
                "dumped_keepalive_inodes": sorted(int(i) for i in self.dumped_keepalive_inodes),
                "had_unproxied_sockets": self.had_unproxied_sockets,
                "used_tcp_close_fallback": self.used_tcp_close_fallback,
                "hidden_window_ids": list(self.hidden_window_ids),
                "wm_state_names": {str(k): list(v) for k, v in wm_state_names.items()},
                "dev_meta_identities": dev_meta_identities,
                "suspended_at_monotonic": self.suspended_at_monotonic,
                "suspended_at_boottime": self.suspended_at_boottime,
                "suspended_at_wall": self.suspended_at_wall,
                "game_on_microsd": self.game_on_microsd,
                "x11_state": x11_state_export,
                "pulse_state": pulse_state_export,
                "steam_ipc_state": steam_ipc_export,
                "ephemeral_manifest": ephemeral_manifest,
            }
            reboot_path = images_dir.parent / "reboot_state.json"
            tmp_rb = reboot_path.with_suffix(".json.tmp")
            tmp_rb.write_text(json.dumps(reboot_state), encoding="utf-8")
            os.replace(tmp_rb, reboot_path)
            slot.cold_boot_capable = True
            pulse_ch_cnt = len(pulse_state_export.get("channels") or [])
            pulse_st_cnt = sum(len(c.get("streams") or []) for c in (pulse_state_export.get("channels") or []))
            self._log(
                f"Saved cold-boot recovery manifest (x11_ch={len(x11_state_export.get('channels') or [])}, "
                f"x11_wins={len(x11_state_export.get('windows') or [])}, "
                f"pulse_ch={pulse_ch_cnt}, pulse_streams={pulse_st_cnt}, "
                f"steam_tcp={len(steam_ipc_export.get('channels') or [])}, "
                f"ephemeral_files={len(ephemeral_manifest.get('files') or [])})"
            )
        except Exception as exc:
            self._log(f"Cold-boot manifest save warning: {exc}")

        if eff_codec == "none":
            slot.raw_bytes = raw_bytes
            slot.size_bytes = raw_bytes
            slot.archive_path = None
            timings.compress_ms = 0.0
            timings.total_suspend_ms = round(timings.freeze_ms + timings.criu_dump_ms, 2)
            slot.timings = timings
            store.save_slot(slot)
            store.enforce_quota(incoming_bytes=0, protect_slot_id=slot_id)
            self.last_slot_raw_bytes = raw_bytes
            self.last_slot_compressed_bytes = raw_bytes
            self.last_slot_vram_evicted_bytes = vram_evicted
            self.last_compression_mb_per_sec = 0.0
            self._active_images_dir = None
            self._active_slot_dir = None
            self.state = "SUSPENDED"
            self._set_progress(
                active=False,
                operation="suspend",
                stage="done",
                stage_label=f"Suspended raw ({raw_bytes / 1048576:.1f} MiB, instant)",
                stage_index=3,
                stage_total=3,
                vram_bytes=vram_evicted,
                raw_bytes=raw_bytes,
                compressed_bytes=raw_bytes,
                compression_mb_per_sec=0.0,
            )
            self._log(
                f"SUSPEND COMPLETE (raw/instant): freeze={timings.freeze_ms:.0f}ms dump={timings.criu_dump_ms:.0f}ms "
                f"total={timings.total_suspend_ms:.0f}ms size={raw_bytes / 1048576:.1f} MiB"
            )
        elif use_bg:
            # Zero-wait instant sleep: process is already closed (0 B RAM/VRAM) and raw criu_images/
            # is immediately resumable; compress in background at low priority to reclaim disk space!
            slot.raw_bytes = raw_bytes
            slot.size_bytes = raw_bytes
            timings.compress_ms = 0.0
            timings.total_suspend_ms = round(timings.freeze_ms + timings.criu_dump_ms, 2)
            slot.timings = timings
            store.save_slot(slot)
            self.last_slot_raw_bytes = raw_bytes
            self.last_slot_compressed_bytes = raw_bytes
            self.last_slot_vram_evicted_bytes = vram_evicted
            self.last_compression_mb_per_sec = 0.0
            self.bg_compressing = True
            self._bg_compress_started_at = time.monotonic()
            self._bg_compress_raw_bytes = raw_bytes
            self._bg_compress_codec = eff_codec
            self._bg_compress_slot_dir = images_dir.parent
            self._active_images_dir = None
            self._active_slot_dir = None
            self.state = "SUSPENDED"
            self._set_progress(
                active=False,
                operation="suspend",
                stage="done",
                stage_label=f"Suspended to disk (compressing {raw_bytes / 1048576:.0f} MiB in background…)",
                stage_index=suspend_stages,
                stage_total=suspend_stages,
                vram_bytes=vram_evicted,
                raw_bytes=raw_bytes,
                compressed_bytes=raw_bytes,
                compression_mb_per_sec=0.0,
            )
            self._log(
                f"SUSPEND READY (zero-wait): freeze={timings.freeze_ms:.0f}ms dump={timings.criu_dump_ms:.0f}ms "
                f"total={timings.total_suspend_ms:.0f}ms raw={raw_bytes / 1048576:.1f} MiB "
                f"(starting background {eff_codec} compression…)"
            )

            cancel_ev = threading.Event()
            self._bg_compress_cancel = cancel_ev

            def _bg_worker() -> None:
                try:
                    cslot = store.compress_slot(
                        slot_id,
                        remove_raw_images=True,
                        cancel_event=cancel_ev,
                        low_priority=True,
                    )
                    if not cancel_ev.is_set():
                        mbps = (
                            (cslot.raw_bytes / (1024 * 1024)) / (cslot.timings.compress_ms / 1000.0)
                            if cslot.timings.compress_ms > 0
                            else 0.0
                        )
                        self.last_slot_compressed_bytes = cslot.size_bytes
                        self.last_compression_mb_per_sec = round(mbps, 1)
                        self._log(
                            f"Background {eff_codec} compression done: {cslot.raw_bytes / 1048576:.1f} -> "
                            f"{cslot.size_bytes / 1048576:.1f} MiB ({cslot.compression_ratio:.2f}x) "
                            f"in {cslot.timings.compress_ms:.0f}ms ({mbps:.0f} MB/s)"
                        )
                except InterruptedError:
                    self._log("Background compression cancelled cleanly for immediate resume.")
                except Exception as exc:
                    self._log(f"Background compression warning (raw snapshot remains intact): {exc}")
                finally:
                    self.bg_compressing = False
                    self._bg_compress_started_at = 0.0
                    self._bg_compress_slot_dir = None

            bg_t = threading.Thread(target=_bg_worker, name=f"BgCompress-{self.app_id}", daemon=True)
            self._bg_compress_thread = bg_t
            bg_t.start()
        else:
            self._set_progress(
                active=True,
                operation="suspend",
                stage="compress",
                stage_label=f"Compressing snapshot to disk ({eff_codec})…",
                stage_index=3,
                stage_total=3,
                stage_started_at=time.monotonic(),
                est_stage_sec=max(0.5, (raw_bytes / (1024 ** 3)) / 1.25),
                est_remaining_after_sec=0.0,
                raw_bytes=raw_bytes,
                bytes_done=0,
                bytes_total=raw_bytes,
                compression_codec=eff_codec,
            )
            slot.timings = timings
            store.save_slot(slot)
            slot = store.compress_slot(slot_id, remove_raw_images=True)
            self._active_images_dir = None
            self._active_slot_dir = None
            timings = slot.timings

            comp_mbps = (
                (slot.raw_bytes / (1024 * 1024)) / (timings.compress_ms / 1000.0)
                if timings.compress_ms > 0
                else 0.0
            )
            self.last_slot_raw_bytes = slot.raw_bytes
            self.last_slot_compressed_bytes = slot.size_bytes
            self.last_slot_vram_evicted_bytes = vram_evicted
            self.last_compression_mb_per_sec = round(comp_mbps, 1)
            self.state = "SUSPENDED"
            self._set_progress(
                active=False,
                operation="suspend",
                stage="done",
                stage_label=f"Suspended to disk ({slot.size_bytes / 1048576:.1f} MiB, {comp_mbps:.0f} MB/s)",
                stage_index=3,
                stage_total=3,
                vram_bytes=vram_evicted,
                raw_bytes=slot.raw_bytes,
                compressed_bytes=slot.size_bytes,
                speed_mb_per_sec=comp_mbps,
                compression_mb_per_sec=comp_mbps,
                compression_ratio=slot.compression_ratio,
            )
            self._log(
                f"SUSPEND COMPLETE: freeze={timings.freeze_ms:.0f}ms dump={timings.criu_dump_ms:.0f}ms "
                f"comp={timings.compress_ms:.0f}ms total={timings.total_suspend_ms:.0f}ms "
                f"({slot.raw_bytes / 1048576:.1f} -> {slot.size_bytes / 1048576:.1f} MiB, {comp_mbps:.0f} MB/s)"
            )

        return SuspendOutcome(
            ok=True,
            message=(
                f"Suspended {self.title} to disk ({slot.size_bytes / 1048576:.1f} MiB, "
                f"{slot.compression_ratio:.2f}x {slot.compression}, process_closed={proc_gone})"
            ),
            slot=slot,
            process_exited=proc_gone,
            window_ids_hidden=list(self.hidden_window_ids),
            dumped_inodes=all_external_inodes,
            vram_evicted_bytes=vram_evicted,
            raw_bytes=slot.raw_bytes,
            compressed_bytes=slot.size_bytes,
            compression_ratio=slot.compression_ratio,
            timings=timings,
        )

    @classmethod
    def from_cold_boot_slot(
        cls,
        slot_id: str,
        store: SnapshotStore,
        runner: Optional[PrivilegedCriuRunner] = None,
        layer_build_dir: Optional[Path] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> "CriuGameSession":
        """Reconstruct a `CriuGameSession` from a persistent NVMe slot after a full reboot / power-off.

        Restores ephemeral `/tmp` & `/dev/shm` files, starts `GameProxyBundle` at the exact saved
        paths & X11 proxy display, reconnects & replays `X11ProtocolProxy` onto the new boot's
        Xwayland/Gamescope server, writes `window_remap.json` for `VK_LAYER_STEAM_QUICK_RESUME`,
        and reconstructs `SteamIpcProxy` loopback TCP sockets via kernel `TCP_REPAIR`.
        """
        slot = store.get_slot(slot_id)
        if slot is None:
            raise FileNotFoundError(f"Snapshot slot {slot_id} not found in store {store.root_dir}")
        slot_dir = Path(slot.images_dir).parent
        rb_path = slot_dir / "reboot_state.json"
        if not rb_path.is_file():
            raise FileNotFoundError(
                f"Snapshot slot {slot_id} has no reboot_state.json (created before cold-boot support)"
            )
        rb = json.loads(rb_path.read_text(encoding="utf-8"))
        if not rb.get("cold_boot_capable"):
            raise RuntimeError(f"Snapshot slot {slot_id} is not marked cold-boot recoverable")

        # 1. Discover live post-reboot Gaming Mode / Desktop display environment
        prefer_gs = bool(rb.get("upstream_gamescope_wayland")) or str(rb.get("upstream_display") or "") == ":1"
        live_env = discover_live_display_env(uid=os.getuid(), prefer_gaming_mode=prefer_gs)
        for k, v in live_env.items():
            os.environ[k] = v
        up_display = live_env.get("DISPLAY") or ":0"
        up_wayland = live_env.get("WAYLAND_DISPLAY") or "wayland-0"

        session_dir = Path(str(rb["session_dir"]))
        sess = cls(
            title=str(rb.get("title") or slot.title),
            app_id=str(rb.get("app_id") or slot.app_id),
            cwd=Path(str(rb.get("cwd") or Path.home())),
            session_dir=session_dir,
            runner=runner,
            layer_build_dir=layer_build_dir,
            upstream_display=up_display,
            upstream_wayland=up_wayland,
            log_fn=log_fn,
        )
        sess.ns_pid = int(rb.get("ns_pid") or 2)
        sess.ipc_socket = Path(str(rb.get("ipc_socket") or (session_dir / "layer.sock")))
        sess.layer_socks_dir = Path(str(rb.get("layer_socks_dir") or (session_dir / "layer_socks")))
        sess.game_log = Path(str(rb.get("game_log") or (session_dir / "game.log")))
        sess.vk_progress_file = Path(str(rb.get("vk_progress_file") or (session_dir / "vk_progress.json")))
        sess._frozen_layer_sockets = [Path(p) for p in (rb.get("frozen_layer_sockets") or [])]
        sess.dumped_inodes = {int(i) for i in (rb.get("dumped_inodes") or [])}
        sess.dumped_nonblock_inodes = {int(i) for i in (rb.get("dumped_nonblock_inodes") or [])}
        sess.dumped_keepalive_inodes = {int(i) for i in (rb.get("dumped_keepalive_inodes") or [])}
        sess.had_unproxied_sockets = bool(rb.get("had_unproxied_sockets", False))
        sess.used_tcp_close_fallback = bool(rb.get("used_tcp_close_fallback", False))
        sess.suspended_at_monotonic = float(rb.get("suspended_at_monotonic") or slot.suspended_at_monotonic or 0.0)
        sess.suspended_at_boottime = float(rb.get("suspended_at_boottime") or slot.suspended_at_boottime or 0.0)
        sess.suspended_at_wall = float(rb.get("suspended_at_wall") or slot.created_at_wall or 0.0)
        sess.game_on_microsd = bool(rb.get("game_on_microsd", slot.game_on_microsd))
        sess.live_logging = bool(store.config.live_logging)
        sess.last_slot_raw_bytes = slot.raw_bytes
        sess.last_slot_compressed_bytes = slot.size_bytes
        sess.last_slot_vram_evicted_bytes = slot.vram_evicted_bytes
        if slot.thumbnail_path and Path(slot.thumbnail_path).is_file():
            sess.last_thumbnail_path = Path(slot.thumbnail_path)
            sess.last_thumbnail_data_url = thumbnail_to_data_url(sess.last_thumbnail_path)

        sess._log(
            f"COLD-BOOT RECOVERY starting for {sess.title} (slot={slot_id}, "
            f"live_display={up_display}, live_xauth={live_env.get('XAUTHORITY', 'auto')})"
        )

        # 2. Restore ephemeral `/tmp` & `/dev/shm` files/dirs (game.log, wineserver lock, layer_socks/)
        eph_manifest = rb.get("ephemeral_manifest") or {}
        eph_dir = slot_dir / "ephemeral_files"
        eph_stats = restore_ephemeral_tree_state(eph_manifest, eph_dir)
        sess.session_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sess.session_dir, 0o755)
        sess.layer_socks_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sess.layer_socks_dir, 0o777)
        sess._log(
            f"Cold-boot ephemeral restore: dirs={eph_stats['dirs']}, "
            f"files={eph_stats['files']}, cleared_socks={eph_stats['cleared_socks']}"
        )

        # 3. Start GameProxyBundle at exact saved proxy_dir & X11 proxy display number
        pref_disp_num = rb.get("proxy_display_num")
        live_gs_wl = (
            live_env.get("GAMESCOPE_WAYLAND_DISPLAY")
            or str(rb.get("upstream_gamescope_wayland") or "")
        ).strip()
        sess.bundle = GameProxyBundle(
            session_dir=Path(str(rb.get("proxy_dir") or (session_dir / "proxies"))),
            uid=sess.uid,
            upstream_display=up_display,
            upstream_wayland=up_wayland,
            xauthority=live_env.get("XAUTHORITY"),
            upstream_gamescope_wayland=live_gs_wl,
        )
        proxy_env = sess.bundle.start(
            preferred_x11_display_num=int(pref_disp_num) if pref_disp_num is not None else None
        )
        sess._arm_steam_game_window_tagger()
        sess._log(
            f"Cold-boot GameProxyBundle started ({', '.join(sorted(sess.bundle.proxies.keys()))}) "
            f"DISPLAY={proxy_env.get('DISPLAY', 'none')} (wanted :{pref_disp_num})"
        )

        # 4. Reconnect & replay X11 protocol state onto new boot's Xwayland/Gamescope server
        x11_state = rb.get("x11_state") or {}
        old_hidden = [int(w) for w in (rb.get("hidden_window_ids") or [])]
        window_remap: Dict[int, int] = {}
        if x11_state.get("channels"):
            window_remap = sess.bundle.cold_reconnect_x11(
                x11_state,
                defer_map_windows=set(old_hidden),
                steam_game_id=sess._steam_app_id_int(),
            )
            x11_prx_obj = sess.bundle.proxies.get("x11")
            toff = int(getattr(x11_prx_obj, "_time_offset", 0) or 0)
            sess._log(
                f"Cold-boot X11 reconnect complete: channels={len(x11_state.get('channels') or [])}, "
                f"windows_recreated={len(window_remap)}, deferred_map={len(old_hidden)}, "
                f"time_offset_ms={toff}"
            )
            if window_remap:
                remap_file = sess.session_dir / "window_remap.json"
                remap_payload = {str(old_w): int(new_w) for old_w, new_w in window_remap.items()}
                remap_file.write_text(json.dumps(remap_payload), encoding="utf-8")
                os.chmod(remap_file, 0o644)

        merged_wins: List[int] = [int(window_remap.get(w, w)) for w in old_hidden]
        x11_prx = sess.bundle.proxies.get("x11")
        if x11_prx is not None and hasattr(x11_prx, "get_mapped_top_level_windows"):
            for tw in x11_prx.get_mapped_top_level_windows():
                if tw not in merged_wins:
                    merged_wins.append(tw)
        sess.hidden_window_ids = merged_wins
        raw_wm_states = rb.get("wm_state_names") or {}
        sess.saved_wm_state_names = {
            int(window_remap.get(int(k), int(k))): [str(nm) for nm in v]
            for k, v in raw_wm_states.items()
            if str(k).isdigit() and isinstance(v, list)
        }
        sess.saved_dev_meta_identities = dict(rb.get("dev_meta_identities") or {})
        sess._is_cold_boot_resume = True

        # 4b. Reconnect & replay PulseAudio streams onto new boot's pipewire-pulse server
        #     so winepulse.drv / FMOD / OpenAL resume live audio cleanly without PA_CONTEXT_FAILED!
        pulse_state = rb.get("pulse_state") or {}
        if pulse_state.get("channels"):
            pa_rec = sess.bundle.cold_reconnect_pulse(pulse_state)
            sess._log(
                f"Cold-boot PulseAudio reconnect complete: channels={pa_rec.get('channels', 0)}/"
                f"{len(pulse_state.get('channels') or [])}, streams={pa_rec.get('streams', 0)}"
            )

        # 5. Reconstruct SteamIpcProxy loopback TCP sockets via kernel TCP_REPAIR
        steam_state = rb.get("steam_ipc_state") or {}
        steam_channels = list(steam_state.get("channels") or [])
        saved_port = int(steam_state.get("listen_port") or 0)
        if saved_port > 0 and sess.steam_proxy.shim_path.is_file():
            sess.steam_proxy.start(bind_port=saved_port)
            repair_specs = [
                ch["tcp_repair"] for ch in steam_channels if isinstance(ch.get("tcp_repair"), dict)
            ]
            if repair_specs and len(repair_specs) == len(steam_channels):
                repaired = sess._restore_cold_boot_tcp_channels(repair_specs)
                if len(repaired) == len(steam_channels):
                    attached = sess.steam_proxy.attach_repaired_channels(steam_channels, repaired)
                    sess._log(
                        f"Cold-boot SteamIpcProxy TCP_REPAIR restored {attached}/{len(steam_channels)} "
                        f"channel(s) on 127.0.0.1:{sess.steam_proxy.listen_port}"
                    )
                else:
                    sess._log(
                        f"Cold-boot SteamIpcProxy TCP_REPAIR partial ({len(repaired)}/{len(steam_channels)}); "
                        "enabling --tcp-close fallback for restore."
                    )
                    sess.used_tcp_close_fallback = True
            elif steam_channels:
                sess._log(
                    "Cold-boot SteamIpcProxy had channels without TCP_REPAIR snapshot; "
                    "enabling --tcp-close fallback."
                )
                sess.used_tcp_close_fallback = True

        sess.suspended_slot_id = slot.slot_id
        sess.state = "SUSPENDED"
        return sess

    def _trigger_gamepad_udev_async(self, was_cold_boot: bool = False) -> None:
        """Emit non-destructive gamepad-only udev `add` events so winebus.sys reconnects controllers."""
        def _worker() -> None:
            delays = (0.15, 1.2) if was_cold_boot else (0.25,)
            for d in delays:
                time.sleep(d)
                if self.state not in ("RUNNING", "RESUMING") or self.pid <= 0:
                    return
                try:
                    res = self.runner.run(["trigger-input"], timeout=5.0)
                    if res.get("ok") and was_cold_boot and d == delays[0]:
                        self._log(
                            f"Triggered gamepad udev re-discovery "
                            f"(joysticks={res.get('joystick_triggered', False)}, "
                            f"hidraw={res.get('hidraw_count', 0)})"
                        )
                except Exception:
                    return

        threading.Thread(target=_worker, name=f"UdevGamepad-{self.app_id}", daemon=True).start()

    def _restore_cold_boot_tcp_channels(
        self, repair_specs: List[Dict[str, Any]]
    ) -> Dict[int, socket.socket]:
        """Invoke `sqr_criu_helper.py tcp-restore` and receive repaired loopback TCP fds over SCM_RIGHTS."""
        handoff_path = self.session_dir / "tcp-handoff.sock"
        spec_path = self.session_dir / "tcp-repair-spec.json"
        if handoff_path.exists():
            handoff_path.unlink()
        spec_path.write_text(json.dumps(repair_specs), encoding="utf-8")
        os.chmod(spec_path, 0o600)

        received: Dict[int, socket.socket] = {}
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(handoff_path))
        os.chmod(handoff_path, 0o600)
        srv.listen(1)
        srv.settimeout(15.0)

        def _recv_worker() -> None:
            try:
                conn, _ = srv.accept()
                try:
                    data, fds = _recv_with_fds(conn)
                    meta = json.loads(data.decode("utf-8"))
                    indices = [int(i) for i in meta.get("indices", [])]
                    for idx, fd in zip(indices, fds):
                        received[idx] = socket.socket(fileno=fd)
                finally:
                    conn.close()
            except OSError:
                pass
            finally:
                srv.close()
                try:
                    handoff_path.unlink(missing_ok=True)
                except OSError:
                    pass

        th = threading.Thread(target=_recv_worker, name="TcpHandoffServer", daemon=True)
        th.start()
        try:
            res = self.runner.run(
                [
                    "tcp-restore",
                    "--spec-file",
                    str(spec_path),
                    "--delete-spec-file",
                    "--handoff-sock",
                    str(handoff_path),
                ],
                timeout=20.0,
            )
            if not res.get("ok"):
                self._log(f"Cold-boot tcp-restore warning: {res.get('errors') or res.get('error')}")
        finally:
            th.join(timeout=5.0)
            try:
                spec_path.unlink(missing_ok=True)
            except OSError:
                pass
        return received

    def resume_from_disk(self, store: SnapshotStore, cleanup_slot: bool = True) -> ResumeOutcome:
        if self.state != "SUSPENDED" or not self.suspended_slot_id:
            return ResumeOutcome(ok=False, message=f"No suspended CRIU slot for {self.title}")

        # Cancel any in-flight background compression so raw criu_images/ stays intact (0 ms decompress!)
        self._cancel_bg_compress()

        slot_id = self.suspended_slot_id
        slot = store.get_slot(slot_id)
        if slot is None:
            return ResumeOutcome(ok=False, message=f"Snapshot slot {slot_id} missing from store")

        # 0. Pre-flight safety checkpoints BEFORE decompressing or invoking CRIU restore:
        #    (a) Block same-AppID / shared Proton wineserver lock conflicts
        if os.environ.get("SQR_SKIP_CONFLICT_CHECK") != "1" and self.app_id and self.app_id != "0":
            conflict = check_same_app_conflict(
                app_id=self.app_id,
                exclude_sock_path=self.session_sock_path,
                exclude_pids={os.getpid()},
            )
            if conflict.has_running_conflict:
                self._log(f"RESUME BLOCKED (same-AppID conflict): {conflict.reason}")
                return ResumeOutcome(ok=False, message=conflict.reason, error_detail=conflict.reason)

        #    (b) Block if thermal/fan daemon is dead on SteamOS (prevents hardware thermal shutdown!)
        if os.environ.get("SQR_IGNORE_FAN_HEALTH") != "1":
            tf = check_thermal_and_fan_health()
            for w in tf.warnings:
                self._log(f"HEALTH WARNING: {w}")
            if tf.fan_control_present and not tf.fan_control_healthy:
                msg = (
                    f"Resume blocked for hardware safety: {tf.fan_control_detail}. "
                    "Run `sudo systemctl restart jupiter-fan-control` first."
                )
                self._log(msg)
                return ResumeOutcome(ok=False, message=msg, error_detail="\n".join(tf.warnings))

        #    (c) Block if physical RAM + swap headroom cannot fit this snapshot safely
        if os.environ.get("SQR_SKIP_MEM_CHECK") != "1" and slot.raw_bytes > 0:
            mem_chk = check_resume_memory_headroom(slot.raw_bytes)
            if mem_chk.warning:
                self._log(f"MEMORY WARNING: {mem_chk.warning}")
            if not mem_chk.allowed:
                self._log(f"RESUME BLOCKED (low memory): {mem_chk.reason}")
                return ResumeOutcome(ok=False, message=mem_chk.reason, error_detail=mem_chk.reason)

        t_total0 = time.perf_counter()
        self.state = "RESUMING"
        self._clear_vk_progress_file()
        images_dir = Path(slot.images_dir)
        self._active_images_dir = images_dir
        self._active_slot_dir = images_dir.parent

        needs_decompress = bool(
            slot.archive_path
            and Path(slot.archive_path).exists()
            and not (images_dir.is_dir() and any(images_dir.iterdir()))
        )
        resume_stages = 3 if needs_decompress else 2
        raw_gb = max(0.2, slot.raw_bytes / (1024 ** 3))
        vram_gb = max(0.1, slot.vram_evicted_bytes / (1024 ** 3))
        est_decomp_sec = max(0.4, raw_gb / 2.0) if needs_decompress else 0.0
        est_restore_sec = max(0.5, raw_gb / 2.5)
        est_thaw_sec = max(0.5, vram_gb / 1.0)
        est_resume_sec = est_decomp_sec + est_restore_sec + est_thaw_sec
        op_t0 = time.monotonic()

        if needs_decompress:
            self._set_progress(
                active=True,
                operation="resume",
                stage="decompress",
                stage_label=f"Decompressing from disk ({slot.size_bytes / (1024 ** 2):.0f} MiB {slot.compression})…",
                stage_index=1,
                stage_total=resume_stages,
                started_at=op_t0,
                stage_started_at=op_t0,
                est_total_sec=est_resume_sec,
                est_stage_sec=est_decomp_sec,
                est_remaining_after_sec=est_restore_sec + est_thaw_sec,
                vram_bytes=slot.vram_evicted_bytes,
                raw_bytes=slot.raw_bytes,
                compressed_bytes=slot.size_bytes,
                bytes_done=0,
                bytes_total=slot.raw_bytes,
                speed_mb_per_sec=0.0,
                compression_mb_per_sec=0.0,
                compression_codec=slot.compression,
                compression_ratio=slot.compression_ratio,
            )

        # 1. Stream-decompress checkpoint from disk
        try:
            slot = store.decompress_slot(slot_id)
        except Exception as exc:
            self._active_images_dir = None
            self._active_slot_dir = None
            self.state = "SUSPENDED"
            self._set_progress(active=False, stage="failed", stage_label="Resume failed during decompression")
            return ResumeOutcome(ok=False, message=f"Decompress failed: {exc}", error_detail=str(exc))

        decomp_mbps = (
            (slot.raw_bytes / (1024 * 1024)) / (slot.timings.decompress_ms / 1000.0)
            if slot.timings.decompress_ms > 0
            else 0.0
        )
        self._set_progress(
            active=True,
            operation="resume",
            stage="criu_restore",
            stage_label="Restoring game memory from disk…",
            stage_index=2 if needs_decompress else 1,
            stage_total=resume_stages,
            started_at=op_t0 if not needs_decompress else None,
            stage_started_at=time.monotonic(),
            est_total_sec=est_resume_sec if not needs_decompress else None,
            est_stage_sec=est_restore_sec,
            est_remaining_after_sec=est_thaw_sec,
            vram_bytes=slot.vram_evicted_bytes,
            raw_bytes=slot.raw_bytes,
            compressed_bytes=slot.size_bytes,
            bytes_done=0,
            bytes_total=slot.raw_bytes,
            speed_mb_per_sec=decomp_mbps,
            compression_mb_per_sec=decomp_mbps,
            compression_codec=slot.compression,
            compression_ratio=slot.compression_ratio,
        )
        # 1b. On cold-boot resume, remap `sqr-dev-*.meta` char devices (/dev/hidraw*, /dev/input/event*)
        #     by hardware identity onto the new boot's live sysfs paths BEFORE criu restore opens them!
        if self._is_cold_boot_resume and self.saved_dev_meta_identities:
            dev_stats = rewrite_dev_meta_for_current_boot(images_dir, self.saved_dev_meta_identities)
            self._log(
                f"Cold-boot input device remap: same={dev_stats['matched_same']}, "
                f"remapped={dev_stats['remapped']}, nullified={dev_stats['nullified']}"
            )
            self.saved_dev_meta_identities = {}

        criu_plugins_dir = self.layer_build_dir / "criu_plugins"
        if criu_plugins_dir.is_dir():
            empty_plugins_dir = criu_plugins_dir
        else:
            empty_plugins_dir = images_dir.parent / "empty_plugins"
            empty_plugins_dir.mkdir(parents=True, exist_ok=True)

        # 2-4. Compute exact CLONE_NEWTIME clock offsets and run privileged `criu restore`
        #      with exact `--inherit-fd fd[N]:socket:[INO]`. If an external TCP/inet socket
        #      still fails restore (e.g., port collision or offline network after reboot),
        #      automatically retry once with `--tcp-close`!
        if os.environ.get("SQR_OFFSET_ZERO") == "1":
            offset_sec = 0
            boottime_offset_sec = 0
        else:
            offset = compute_restore_clock_offset(
                self.suspended_at_monotonic or slot.suspended_at_monotonic,
                suspended_at_boottime=self.suspended_at_boottime or None,
            )
            offset_sec = offset.monotonic_offset_sec if offset.monotonic_offset_sec != 0 else -1
            boottime_offset_sec = offset.boottime_offset_sec if offset.boottime_offset_sec != 0 else offset_sec

        use_tcp_close = bool(self.used_tcp_close_fallback)
        restore_res: Dict[str, Any] = {}
        for restore_attempt in (1, 2):
            inode_to_sock, _criu_args, _pass_fds = self.bundle.prepare_restore_inherit_fds(
                allowed_inodes=self.dumped_inodes if self.dumped_inodes else None,
                nonblock_inodes=self.dumped_nonblock_inodes,
                keepalive_inodes=self.dumped_keepalive_inodes if self.dumped_keepalive_inodes else None,
            )
            handoff_path, handoff_thread = self.bundle.start_fd_handoff_server(inode_to_sock)

            restore_args = [
                "restore",
                "--images-dir", str(images_dir),
                "--empty-plugins-dir", str(empty_plugins_dir),
                "--offset-sec", str(offset_sec),
                "--boottime-offset-sec", str(boottime_offset_sec),
                "--ns-pid", str(self.ns_pid),
                "--fd-handoff", str(handoff_path),
                "--chown-uid", str(self.uid),
                "--chown-gid", str(self.gid),
            ]
            if self.had_unproxied_sockets:
                restore_args.append("--ext-unix-sk")
            if use_tcp_close:
                restore_args.append("--tcp-close")
            restore_res = self.runner.run(restore_args, timeout=120.0)
            handoff_thread.join(timeout=3.0)
            slot.timings.criu_restore_ms = float(restore_res.get("criu_restore_ms", 0.0))
            gprep = restore_res.get("ghost_prep") or {}
            if gprep.get("removed_stale") or gprep.get("created_dirs"):
                self._log(
                    f"Pre-restore ghost cleanup: total={gprep.get('total', 0)}, "
                    f"removed_stale={gprep.get('removed_stale', 0)}, "
                    f"created_dirs={gprep.get('created_dirs', 0)}"
                )

            if restore_res.get("ok"):
                if use_tcp_close and not self.used_tcp_close_fallback:
                    self.used_tcp_close_fallback = True
                    self._log("CRIU restore succeeded on retry using --tcp-close fallback.")
                break

            err_probe = str(
                restore_res.get("restore_log_errors")
                or restore_res.get("stderr")
                or restore_res.get("error")
                or ""
            )
            is_inet_tcp_err = any(
                tok in err_probe
                for tok in (
                    "soccr",
                    "sk-inet.c",
                    "sk-tcp.c",
                    "Can't bind inet socket",
                    "Cannot assign requested address",
                    "Address already in use",
                    "Network is unreachable",
                )
            )
            if restore_attempt == 1 and not use_tcp_close and is_inet_tcp_err:
                self._log(
                    "CRIU restore hit external TCP/inet socket error — retrying once with --tcp-close fallback…"
                )
                use_tcp_close = True
                continue
            break

        if not restore_res.get("ok"):
            err_detail = str(
                restore_res.get("restore_log_errors")
                or restore_res.get("stderr")
                or restore_res.get("error")
                or ""
            )
            saved_log = self._save_criu_log(images_dir, "restore")
            log_hint = f" (full log: {saved_log.name})" if saved_log else ""
            self.last_error = f"criu restore failed (rc={restore_res.get('returncode', -1)}){log_hint}: {err_detail[-1200:]}"
            self._log(f"criu restore failed (rc={restore_res.get('returncode', -1)}){log_hint}:\n{err_detail[-1500:]}")
            # Clean up decompressed raw images so failed restores don't leak multi-GiB disk space
            if images_dir.exists() and slot.archive_path and Path(slot.archive_path).exists():
                shutil.rmtree(images_dir, ignore_errors=True)
            self._active_images_dir = None
            self._active_slot_dir = None
            self.state = "SUSPENDED"
            self._set_progress(active=False, stage="failed", stage_label="Resume failed during memory restore")
            return ResumeOutcome(
                ok=False,
                message=f"criu restore failed (rc={restore_res.get('returncode', -1)}){log_hint}",
                timings=slot.timings,
                error_detail=err_detail,
            )

        restored_host_pid = int(restore_res.get("pid", 0))
        if restored_host_pid > 0:
            self.pid = restored_host_pid
        self.active_timens_mono_offset = int(offset_sec)
        self.active_timens_boot_offset = int(boottime_offset_sec)

        # 5. Reconnect Steamworks IPC (spawns fresh sentinel PID & replays setup handshake) and resume proxies
        new_sentinel, recon_cnt = self.steam_proxy.reconnect_and_resume()
        if new_sentinel:
            self._log(
                f"Reconnected Steamworks IPC to Steam (fresh sentinel PID {new_sentinel}, "
                f"{recon_cnt} channel(s) replayed)."
            )
        for prx in self.bundle.proxies.values():
            with prx._lock:
                for ch in prx._channels.values():
                    ch.bytes_c2u = 0
                    ch.bytes_u2c = 0
        self.bundle.resume_all()
        time.sleep(0.03)

        # 6. Send THAW to ALL frozen VK_LAYER_STEAM_QUICK_RESUME processes (rebuilds GPU stack + uploads VRAM)
        self._clear_vk_progress_file()
        self._set_progress(
            active=True,
            operation="resume",
            stage="gpu_thaw",
            stage_label="Restoring GPU VRAM & display…",
            stage_index=resume_stages,
            stage_total=resume_stages,
            stage_started_at=time.monotonic(),
            est_stage_sec=est_thaw_sec,
            est_remaining_after_sec=0.0,
            bytes_done=0,
            bytes_total=slot.vram_evicted_bytes,
        )
        thaw_targets = list(self._frozen_layer_sockets) if self._frozen_layer_sockets else [self.ipc_socket]
        t_thaw0 = time.perf_counter()
        th = None
        def _cleanup_failed_thaw(reason: str, failed_sock: Optional[Path] = None) -> None:
            self.last_error = reason
            alive_now = self.pid > 0 and is_pid_alive(self.pid)
            self._log(f"RESUME THAW FAILED (pid={self.pid}, alive={alive_now}): {reason}")
            # Capture exact blocked syscall + thread backtraces of the actual stuck Vulkan process
            # (not just ns PID 2 proton wrapper!) before killing the stuck restored tree.
            if alive_now:
                diag_pid = self.pid
                if failed_sock is not None:
                    stem = failed_sock.stem  # e.g. "layer-98"
                    if stem.startswith("layer-") and stem[6:].isdigit():
                        diag_pid = self._resolve_ns_pid_to_host_pid(int(stem[6:]))
                try:
                    diag = self.runner.run(["diag", "--pid", str(diag_pid), "--bt"], timeout=20.0)
                    self._log(f"THAW failure diag (PID {diag_pid}, root {self.pid}): {json.dumps(diag)[:3500]}")
                except Exception as dexc:
                    self._log(f"THAW diag warning: {dexc}")
                self._kill_process_tree(self.pid)
                self._log(f"Cleaned up stuck restored process tree (PID {self.pid}) so wineserver/locks do not leak.")
                self.pid = 0
            try:
                self.steam_proxy.pause_and_disconnect_steam()
                self.bundle.pause_all()
            except Exception:
                pass
            if images_dir.exists() and slot.archive_path and Path(slot.archive_path).exists():
                shutil.rmtree(images_dir, ignore_errors=True)
            self._active_images_dir = None
            self._active_slot_dir = None
            self._clear_vk_progress_file()
            self.state = "SUSPENDED"
            self._set_progress(active=False, stage="failed", stage_label="Resume failed during GPU restore")

        from concurrent.futures import ThreadPoolExecutor

        def _thaw_one(sp: Path) -> Tuple[Path, Any, Optional[str]]:
            c = LayerIpcClient(sp, timeout_seconds=45.0)
            try:
                return (sp, c.thaw(), None)
            except OSError as exc:
                return (sp, None, str(exc))

        if len(thaw_targets) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(thaw_targets))) as pool:
                thaw_results = list(pool.map(_thaw_one, thaw_targets))
        else:
            thaw_results = [_thaw_one(thaw_targets[0])]

        for sock_path, resp, err_s in thaw_results:
            if err_s is not None:
                msg = f"Layer THAW IPC failed after restore on {sock_path.name}: {err_s}"
                _cleanup_failed_thaw(msg, failed_sock=sock_path)
                return ResumeOutcome(
                    ok=False,
                    message=msg,
                    timings=slot.timings,
                    error_detail=msg,
                )
            if resp.status != IpcStatus.OK or resp.layer_status is None or resp.layer_status.lifecycle_state != LifecycleState.RUNNING:
                msg = f"Layer THAW failed on {sock_path.name} (status={resp.status.name})"
                _cleanup_failed_thaw(msg, failed_sock=sock_path)
                return ResumeOutcome(
                    ok=False,
                    message=msg,
                    timings=slot.timings,
                    error_detail=msg,
                )
            if sock_path == self.ipc_socket or th is None:
                th = resp
        slot.timings.thaw_ms = round((time.perf_counter() - t_thaw0) * 1000.0, 2)
        self._clear_vk_progress_file()
        self._active_images_dir = None
        self._active_slot_dir = None
        self._frozen_layer_sockets = []
        self.last_thumbnail_path = None
        self.last_thumbnail_data_url = ""
        client = LayerIpcClient(self.ipc_socket, timeout_seconds=45.0)
        assert th is not None and th.layer_status is not None

        # Keep host PID (not ns_pid from layer_status.pid!) so subsequent dumps & /proc checks work
        if self.pid <= 0:
            self.pid = th.layer_status.pid

        # 7. Pop X11 window(s) right back onto screen & raise to foreground!
        was_cold_boot = self._is_cold_boot_resume
        shown_wins = list(self.hidden_window_ids)
        if not shown_wins:
            shown_wins = find_windows_for_pid(self.pid, display=self.upstream_display, extra_pids=[self.ns_pid])
        show_windows(
            shown_wins,
            display=self.upstream_display,
            wm_state_names=self.saved_wm_state_names or None,
            force_input_focus=was_cold_boot,
            app_id=self._steam_app_id_int() or None,
        )
        if shown_wins and self._steam_app_id_int() > 0:
            self._steam_game_tagged_wids.update(shown_wins)
        self.hidden_window_ids = []
        self.saved_wm_state_names = {}
        self._is_cold_boot_resume = False
        self._stall_bt_captured = False

        # 7b. Re-trigger gamepad/joystick udev `add` uevents so Wine's `winebus.sys`
        #     (`udev_monitor` -> Windows.Gaming.Input / XInput / DirectInput / HIDInput)
        #     immediately discovers Steam Input's virtual Xbox 360 controller & connected
        #     gamepads even when they were created before CRIU restore finished!
        self._trigger_gamepad_udev_async(was_cold_boot=was_cold_boot)

        # 8. Measure exact Warm-Up time to the first genuine post-resume rendered frame!
        baseline_frames = th.layer_status.present_count
        first_frame_ms = 0.0
        first_frame_seen = False
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            try:
                cur = client.get_status().layer_status
                if cur is not None and cur.present_count > baseline_frames:
                    first_frame_ms = round((time.perf_counter() - t_total0) * 1000.0, 2)
                    first_frame_seen = True
                    break
            except OSError:
                break
            time.sleep(0.01)
        if not first_frame_seen:
            first_frame_ms = round((time.perf_counter() - t_total0) * 1000.0, 2)
            self._log(
                f"POST-RESUME WARNING: 0 real frames presented within 5s after THAW "
                f"(baseline_presents={baseline_frames}, sock={self.ipc_socket.name})!"
            )

        slot.timings.total_resume_ms = round(
            slot.timings.decompress_ms + slot.timings.criu_restore_ms + slot.timings.thaw_ms,
            2,
        )
        store.save_slot(slot)

        # Clean up raw decompressed directory (and discard slot if requested)
        dbg_dir_env = os.environ.get("SQR_CRIU_DEBUG_DIR")
        if dbg_dir_env:
            dbg_p = Path(dbg_dir_env)
            dbg_p.mkdir(parents=True, exist_ok=True)
            if (images_dir / "restore.log").is_file():
                shutil.copy2(images_dir / "restore.log", dbg_p / "restore.log")
        elif store.config.verbose_logging:
            self._save_criu_log(images_dir, "restore")
        if cleanup_slot:
            store.discard_slot(slot_id, background=True)
        elif images_dir.exists():
            trash_imgs = images_dir.parent / f".trash-imgs-{int(time.time() * 1000)}"
            try:
                images_dir.rename(trash_imgs)
                threading.Thread(
                    target=shutil.rmtree,
                    args=(trash_imgs,),
                    kwargs={"ignore_errors": True},
                    name=f"TrashImgs-{self.app_id}",
                    daemon=True,
                ).start()
            except OSError:
                shutil.rmtree(images_dir, ignore_errors=True)

        self.suspended_slot_id = None
        self.last_error = ""
        self.state = "RUNNING"
        # Watch post-resume frame health for 20s (and immediately capture a stall diag if 0 frames arrived!)
        self._post_resume_watch_until = time.monotonic() + 20.0
        if self.live_logging or store.config.verbose_logging or not first_frame_seen:
            if self.live_log_path is None and (self.live_logging or not first_frame_seen):
                plog_dir = get_persistent_log_dir()
                self.live_log_path = plog_dir / f"live-{self.app_id}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
            self._ensure_live_monitor_started()
            if not first_frame_seen:
                self._capture_live_stall_diag(
                    "0 frames presented in first 5s after THAW",
                    self._snapshot_proxy_bytes(),
                )
        self._set_progress(
            active=False,
            operation="resume",
            stage="done",
            stage_label=f"Resumed from disk in {slot.timings.total_resume_ms / 1000.0:.2f}s",
            stage_index=resume_stages,
            stage_total=resume_stages,
        )
        frame_note = f"{first_frame_ms:.0f}ms" if first_frame_seen else f"NO_FRAME_IN_5S ({first_frame_ms:.0f}ms)"
        self._log(
            f"RESUME COMPLETE: decomp={slot.timings.decompress_ms:.0f}ms "
            f"restore={slot.timings.criu_restore_ms:.0f}ms thaw={slot.timings.thaw_ms:.0f}ms "
            f"total={slot.timings.total_resume_ms:.0f}ms 1st_frame={frame_note}"
        )
        if self.live_logging or store.config.verbose_logging:
            threading.Thread(
                target=self._log_post_resume_audio_snapshot,
                name=f"AudioDiag-{self.app_id}",
                daemon=True,
            ).start()

        return ResumeOutcome(
            ok=True,
            message=(
                f"Resumed {self.title} in {slot.timings.total_resume_ms:.1f} ms "
                f"(1st frame: {first_frame_ms:.1f} ms)"
                if first_frame_seen
                else f"Resumed {self.title} in {slot.timings.total_resume_ms:.1f} ms (WARNING: no frame in 5s — check live logs)"
            ),
            pid=self.pid,
            first_frame_ms=first_frame_ms,
            timings=slot.timings,
            window_ids_shown=shown_wins,
        )

    def _log_post_resume_audio_snapshot(self) -> None:
        """Capture a 1-shot post-resume PulseAudio & top-CPU-thread snapshot (~2.5s after THAW).

        Distinguishes whether silent audio after resume is caused by:
          (a) PipeWire-Pulse sink routing / mute / cork / 0% volume (`pactl list sink-inputs`), OR
          (b) the game's audio engine itself writing all-zero PCM (`nz=0/N`) or spinning a thread.
        When silent PCM (`d_pcm_tot > 0 and d_pcm_nz == 0`) is detected, automatically captures
        a 1-shot `diag --bt` thread backtrace of the spinning / primary game process!
        """
        try:
            time.sleep(2.5)
            if self.state != "RUNNING" or self.pid <= 0:
                return

            # 1. Proxy PCM telemetry (before window)
            pa_before: Dict[str, Any] = {}
            pa_prx = self.bundle.proxies.get("pulse")
            if pa_prx is not None and hasattr(pa_prx, "get_audio_telemetry"):
                pa_before = pa_prx.get_audio_telemetry()

            # 2. Sample per-thread CPU across ALL processes in the game container over 450ms
            top_threads: List[str] = []
            hot_pids: List[int] = []
            try:
                tree_rows = self._snapshot_tree_processes(include_syscall=False)
                proc_list: List[Tuple[int, str]] = [
                    (int(r["pid"]), str(r.get("comm") or ""))
                    for r in tree_rows
                    if int(r.get("pid") or 0) > 0
                ]
                if not proc_list:
                    fallback_pid = self._find_heaviest_tree_pid() or self.pid
                    proc_list = [(fallback_pid, "")]

                t0_map: Dict[Tuple[int, str], Tuple[str, str, int]] = {}
                for ppid, pcomm in proc_list:
                    task_dir = Path(f"/proc/{ppid}/task")
                    if not task_dir.is_dir():
                        continue
                    for td in task_dir.iterdir():
                        try:
                            st = (td / "stat").read_text(encoding="utf-8")
                            rp = st.rfind(")")
                            if rp < 0:
                                continue
                            tcomm = st[st.find("(") + 1 : rp]
                            f = st[rp + 2 :].split()
                            t0_map[(ppid, td.name)] = (pcomm, tcomm, int(f[11]) + int(f[12]))
                        except (OSError, ValueError, IndexError):
                            continue

                sample_dt = 0.45
                time.sleep(sample_dt)
                deltas: List[Tuple[int, int, str, str, str]] = []
                for (ppid, tid), (pcomm, tcomm, c0) in t0_map.items():
                    try:
                        st = Path(f"/proc/{ppid}/task/{tid}/stat").read_text(encoding="utf-8")
                        rp = st.rfind(")")
                        f = st[rp + 2 :].split()
                        c1 = int(f[11]) + int(f[12])
                        dc = c1 - c0
                        if dc > 0:
                            deltas.append((dc, ppid, pcomm, tid, tcomm))
                    except (OSError, ValueError, IndexError):
                        continue
                deltas.sort(reverse=True)
                clk_tck = float(os.sysconf("SC_CLK_TCK") or 100)
                for dc, ppid, pcomm, tid, tcomm in deltas[:8]:
                    pct = (dc / clk_tck) / sample_dt * 100.0
                    label = f"{pcomm}({ppid})/{tcomm}({tid})={pct:.0f}%" if pcomm else f"{tcomm}({tid})={pct:.0f}%"
                    top_threads.append(label)
                    if pct >= 65.0 and ppid not in hot_pids:
                        hot_pids.append(ppid)
            except Exception:
                pass

            # 3. Proxy PCM telemetry (after window) -> exact live delta!
            pa_after: Dict[str, Any] = {}
            if pa_prx is not None and hasattr(pa_prx, "get_audio_telemetry"):
                pa_after = pa_prx.get_audio_telemetry()
            d_pcm_tot = max(0, int(pa_after.get("pcm_total", 0)) - int(pa_before.get("pcm_total", 0)))
            d_pcm_nz = max(0, int(pa_after.get("pcm_nonzero", 0)) - int(pa_before.get("pcm_nonzero", 0)))

            # 4. Live PipeWire-Pulse sink-inputs summary via pactl (best-effort)
            pactl_streams: List[Dict[str, str]] = []
            try:
                res = subprocess.run(
                    ["pactl", "list", "sink-inputs"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if res.returncode == 0 and res.stdout:
                    cur: Optional[Dict[str, str]] = None
                    for raw_line in res.stdout.splitlines():
                        line = raw_line.strip()
                        if line.startswith("Sink Input #"):
                            if cur:
                                pactl_streams.append(cur)
                            cur = {"id": line.split("#", 1)[1].strip()}
                        elif cur is not None:
                            for key in ("Sink:", "State:", "Corked:", "Mute:", "Volume:", "Sample Specification:"):
                                if line.startswith(key):
                                    cur[key[:-1].lower()] = line[len(key):].strip()
                            if line.startswith("application.name ="):
                                cur["app"] = line.split("=", 1)[1].strip().strip('"')
                    if cur:
                        pactl_streams.append(cur)
            except Exception:
                pass

            summary_line = (
                f"AUDIO POST-RESUME: d_pcm={d_pcm_nz}/{d_pcm_tot} "
                f"proxy={json.dumps(pa_after, default=str)} "
                f"| pactl_inputs={json.dumps(pactl_streams)} "
                f"| top_threads={top_threads}"
            )
            self._log(summary_line)
            self._live_log(summary_line)

            # 5. If audio PCM is 100% silent (d_pcm_tot > 0 and d_pcm_nz == 0), capture a 1-shot
            #    thread backtrace + memory map of the hot/primary process so any spinning audio
            #    thread (e.g. Unity FMOD / winepulse / wineserver) is pinpointed to the exact instruction!
            if d_pcm_tot > 0 and d_pcm_nz == 0 and self.state == "RUNNING":
                diag_targets: List[int] = list(hot_pids)
                heaviest = self._find_heaviest_tree_pid() or self.pid
                if heaviest > 0 and heaviest not in diag_targets:
                    diag_targets.append(heaviest)
                for dpid in diag_targets[:2]:
                    if not is_pid_alive(dpid):
                        continue
                    try:
                        cmd = ["diag", "--pid", str(dpid)]
                        timeout_s = 10.0
                        if shutil.which("gdb"):
                            cmd.append("--bt")
                            timeout_s = 25.0
                        diag = self.runner.run(cmd, timeout=timeout_s)
                        compact = {
                            "pid": diag.get("pid"),
                            "comm": diag.get("comm"),
                            "threads": (diag.get("threads") or [])[:48],
                            "gdb_threads": (diag.get("gdb_threads") or [])[:48],
                            "key_maps": diag.get("key_maps") or [],
                            "bt": (diag.get("bt") or [])[:20],
                        }
                        dline = f"AUDIO SILENCE DIAG (PID {dpid}): {json.dumps(compact)[:24000]}"
                        self._log(dline)
                        self._live_log(dline)
                    except Exception as exc:
                        self._log(f"AUDIO SILENCE DIAG warning (PID {dpid}): {exc}")
        except Exception as exc:
            self._log(f"AUDIO POST-RESUME diag warning: {exc}")

    def terminate(self, store: Optional[SnapshotStore] = None, discard_slot: bool = False) -> None:
        with self._terminate_lock:
            if self.state == "CLOSED":
                return
            self.state = "CLOSED"
            self._stop_live_monitor()
            self._stop_steam_game_window_tagger()
            self._cancel_bg_compress()
            if discard_slot and store is not None and self.suspended_slot_id:
                try:
                    store.discard_slot(self.suspended_slot_id)
                except OSError:
                    pass
                self.suspended_slot_id = None
            # Preserve latest logs to BOTH persistent ~/.local/share/steam-quick-resume/logs/
            # and /tmp with independent copyfile() calls so a /tmp permission/metadata error
            # NEVER blocks saving session-*-game.log!
            plog_dir: Optional[Path] = None
            try:
                plog_dir = get_persistent_log_dir()
            except OSError:
                plog_dir = None
            stamp = time.strftime("%Y%m%d-%H%M%S")
            if self.game_log.is_file():
                # Surface fatal game.log tail errors directly in the session log for instant triage
                try:
                    tail = self.game_log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
                    err_lines = [
                        ln.strip()
                        for ln in tail
                        if any(
                            k in ln
                            for k in (
                                "X Error of failed request",
                                "Major opcode of failed request",
                                "Minor opcode of failed request",
                                "Value in failed request",
                                "Segmentation fault",
                                "Assertion `",
                            )
                        )
                    ]
                    if err_lines:
                        self._log("game.log fatal tail: " + " | ".join(err_lines[:6]))
                except OSError:
                    pass
                if plog_dir is not None:
                    try:
                        shutil.copyfile(self.game_log, plog_dir / f"session-{self.app_id}-{stamp}-game.log")
                    except OSError:
                        pass
                try:
                    shutil.copyfile(self.game_log, Path("/tmp/sleepymachine-last-game.log"))
                except OSError:
                    pass
            wlog = self.session_dir / "wrapper.log"
            if wlog.is_file():
                if plog_dir is not None and self.persistent_log_path is None:
                    try:
                        shutil.copyfile(wlog, plog_dir / f"session-{self.app_id}-{stamp}.log")
                    except OSError:
                        pass
                try:
                    shutil.copyfile(wlog, Path("/tmp/sleepymachine-last-wrapper.log"))
                except OSError:
                    pass
            if plog_dir is not None:
                try:
                    prune_old_logs(plog_dir, keep_latest=30)
                except OSError:
                    pass
            if self.pid > 0 and is_pid_alive(self.pid):
                self._kill_process_tree(self.pid)
            self.steam_proxy.stop()
            self.bundle.stop_all()
            if self.session_dir.exists():
                shutil.rmtree(self.session_dir, ignore_errors=True)
