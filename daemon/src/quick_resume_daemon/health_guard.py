"""System health, thermal/fan safety, RAM headroom, and same-AppID concurrency guards.

Shared by `sleepymachine-wrap`, `CriuGameSession`, `CriuSessionServer`, the Desktop Tester,
and the Decky Loader QAM plugin so every entry point enforces identical safety checkpoints.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

GIB = 1024 * 1024 * 1024
MIB = 1024 * 1024

JUPITER_FAN_LOG = Path("/var/log/jupiter-fan-control.log")


def get_persistent_log_dir(create: bool = True) -> Path:
    """Return persistent log directory under ~/.local/share (survives reboots, unlike /tmp)."""
    user_home = Path(os.environ.get("DECKY_USER_HOME") or str(Path.home()))
    base = Path(
        os.environ.get(
            "STEAM_QUICK_RESUME_LOG_DIR",
            str(user_home / ".local" / "share" / "steam-quick-resume" / "logs"),
        )
    )
    if create:
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            fallback = Path("/tmp/sleepymachine-logs")
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback
    return base


def prune_old_logs(log_dir: Optional[Path] = None, keep_latest: int = 40) -> int:
    """Keep only the `keep_latest` most recent persistent session/CRIU logs."""
    d = log_dir or get_persistent_log_dir()
    if not d.is_dir():
        return 0
    files: List[Path] = []
    for pat in ("session-*.log", "criu-*.log", "live-*.log", "wrap-*.log"):
        files.extend(d.glob(pat))
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for old in files[keep_latest:]:
        try:
            old.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed


def rotate_persistent_logs(
    log_dir: Optional[Path] = None,
    max_file_bytes: int = 4 * MIB,
    max_total_bytes: int = 24 * MIB,
    keep_latest: int = 25,
) -> Dict[str, int]:
    """Enforce per-file & total-directory size caps so everyday gameplay stays disk-friendly.

    - Any single `.log` larger than `max_file_bytes` is trimmed in-place to its newest half
      (preserving recent error context without losing the file handle or blowing up disk usage).
    - Oldest rotated/historical logs are pruned beyond `keep_latest` or `max_total_bytes`.
    """
    d = log_dir or get_persistent_log_dir(create=False)
    stats = {"truncated_files": 0, "removed_files": 0, "freed_bytes": 0}
    if not d.is_dir():
        return stats

    all_logs: List[Path] = [p for p in d.glob("*.log") if p.is_file()]
    keep_half = max(64 * 1024, max_file_bytes // 2)
    for p in all_logs:
        try:
            sz = p.stat().st_size
            if sz > max_file_bytes:
                with p.open("rb") as f:
                    f.seek(max(0, sz - keep_half))
                    tail = f.read()
                nl = tail.find(b"\n")
                if nl >= 0 and nl + 1 < len(tail):
                    tail = tail[nl + 1 :]
                header = b"[SleepyMachine] --- Log auto-rotated to stay within size cap ---\n"
                p.write_bytes(header + tail)
                stats["truncated_files"] += 1
                stats["freed_bytes"] += max(0, sz - (len(header) + len(tail)))
        except OSError:
            continue

    # Prune oldest logs beyond keep_latest or max_total_bytes (protect decky-backend.log)
    prunable = [p for p in d.glob("*.log") if p.is_file() and p.name != "decky-backend.log"]
    prunable.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)

    # First enforce file-count cap
    for old in prunable[keep_latest:]:
        try:
            sz = old.stat().st_size
            old.unlink(missing_ok=True)
            stats["removed_files"] += 1
            stats["freed_bytes"] += sz
        except OSError:
            pass

    # Next enforce total directory byte cap (oldest first)
    remaining = [p for p in d.glob("*.log") if p.is_file()]
    total_sz = 0
    sized: List[tuple[Path, int, float]] = []
    for p in remaining:
        try:
            st = p.stat()
            total_sz += st.st_size
            sized.append((p, st.st_size, st.st_mtime))
        except OSError:
            continue

    if total_sz > max_total_bytes:
        sized.sort(key=lambda item: item[2])  # oldest first
        for p, sz, _ in sized:
            if total_sz <= max_total_bytes:
                break
            if p.name == "decky-backend.log":
                continue
            try:
                p.unlink(missing_ok=True)
                total_sz -= sz
                stats["removed_files"] += 1
                stats["freed_bytes"] += sz
            except OSError:
                pass

    return stats


def list_persistent_logs(
    log_dir: Optional[Path] = None,
    extra_live_logs: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Return metadata for persistent SleepyMachine log files (newest first)."""
    d = log_dir or get_persistent_log_dir(create=False)
    entries: List[Dict[str, Any]] = []
    if d.is_dir():
        for p in sorted(d.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                st = p.stat()
            except OSError:
                continue
            name = p.name
            if name.startswith("criu-"):
                category = "criu"
            elif name.endswith("-game.log"):
                category = "vulkan_game"
            elif name.startswith("live-"):
                category = "live"
            elif name.startswith("session-"):
                category = "session"
            elif name.startswith("decky-"):
                category = "decky"
            elif name.startswith("wrap-"):
                category = "wrapper"
            else:
                category = "other"
            entries.append(
                {
                    "name": name,
                    "path": str(p),
                    "category": category,
                    "size_bytes": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
    if extra_live_logs:
        seen_paths = {e["path"] for e in entries}
        for item in extra_live_logs:
            p = Path(str(item.get("path", "")))
            if not p.is_file() or str(p) in seen_paths:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            entries.append(
                {
                    "name": str(item.get("name") or p.name),
                    "path": str(p),
                    "category": str(item.get("category") or "live_game"),
                    "size_bytes": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
    entries.sort(key=lambda e: float(e.get("mtime", 0.0)), reverse=True)
    return entries


def clear_persistent_logs(
    log_dir: Optional[Path] = None,
    clear_tmp_copies: bool = True,
) -> Dict[str, Any]:
    """Delete persistent SleepyMachine log files so the next session starts with a clean slate.

    Never touches active `/tmp/sleepymachine-sess-*` CRIU session directories so running or
    suspended games can still checkpoint and restore safely.
    """
    d = log_dir or get_persistent_log_dir(create=True)
    removed_files = 0
    freed_bytes = 0
    if d.is_dir():
        for pat in ("*.log", "latest-report.txt", "report-*.txt"):
            for p in list(d.glob(pat)):
                if not p.is_file():
                    continue
                try:
                    sz = p.stat().st_size
                except OSError:
                    sz = 0
                try:
                    p.unlink(missing_ok=True)
                    removed_files += 1
                    freed_bytes += sz
                except OSError:
                    pass
    if clear_tmp_copies:
        for pat in ("sleepymachine-last-*.log",):
            for p in list(Path("/tmp").glob(pat)):
                if not p.is_file():
                    continue
                try:
                    sz = p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed_files += 1
                    freed_bytes += sz
                except OSError:
                    pass
    return {
        "ok": True,
        "removed_files": removed_files,
        "freed_bytes": freed_bytes,
        "log_dir": str(d),
    }


def read_log_tail(
    log_path: Path,
    max_lines: int = 250,
    only_errors: bool = False,
) -> Dict[str, Any]:
    """Read the last `max_lines` lines of a log file (optionally filtered to errors/warnings)."""
    p = Path(log_path)
    if not p.is_file():
        return {"ok": False, "name": p.name, "lines": [], "total_lines": 0, "error_count": 0, "text": ""}
    try:
        raw_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {"ok": False, "name": p.name, "lines": [f"Failed to read log: {exc}"], "total_lines": 0, "error_count": 1, "text": ""}

    err_keywords = ("error", "fail", "fatal", "critical", "blocked", "timeout", "timed out", "sigsegv", "warn", "stall")
    error_lines = [ln for ln in raw_lines if any(k in ln.lower() for k in err_keywords)]
    selected = error_lines[-max_lines:] if only_errors else raw_lines[-max_lines:]
    return {
        "ok": True,
        "name": p.name,
        "path": str(p),
        "lines": selected,
        "total_lines": len(raw_lines),
        "error_count": len(error_lines),
        "last_error": error_lines[-1] if error_lines else "",
        "text": "\n".join(selected),
    }


def find_running_steam_games(
    remote_sessions: Optional[List[Dict[str, Any]]] = None,
    exclude_app_id: str = "",
) -> Dict[str, List[Dict[str, Any]]]:
    """Classify currently running games into SleepyMachine-managed vs unmanaged Steam games.

    Returns:
      {
        "managed_running": [remote session dicts where state == "RUNNING" and app_id != exclude_app_id],
        "unmanaged_running": [{"app_id": ..., "title": ..., "pids": [...]}],
      }
    """
    if remote_sessions is None:
        from .session_server import discover_remote_sessions

        remote_sessions = discover_remote_sessions()

    managed_running: List[Dict[str, Any]] = []
    managed_app_ids: Set[str] = set()
    for s in remote_sessions:
        aid = str(s.get("app_id", "") or "")
        st = str(s.get("state", "") or "")
        if aid and st in ("RUNNING", "SUSPENDING", "RESUMING"):
            managed_app_ids.add(aid)
            if aid != str(exclude_app_id) and st == "RUNNING":
                managed_running.append(s)

    ignore_comms = {
        "steam", "steamwebhelper", "reaper", "steam-launch-wr", "steam-runtime-l",
        "sleepymachine-w", "python3", "python", "bash", "sh", "srt-bwrap",
        "pressure-vessel", "pv-adverb", "gamescope", "gamescope-wl", "mangoapp",
        "fossilize_repla", "wineserver", "services.exe", "winedevice.exe",
        "plugplay.exe", "svchost.exe", "rpcss.exe", "explorer.exe", "conhost.exe",
        "tabtip.exe", "steam.exe", "xalia.exe", "sleep",
    }
    by_app: Dict[str, Dict[str, Any]] = {}
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            comm = _read_proc_comm(pid)
            if not comm or comm.lower() in ignore_comms:
                continue
            env = _read_proc_environ_map(pid)
            aid = (env.get("SteamAppId") or env.get("SteamGameId") or "").strip()
            if not aid or aid == "0" or not aid.isdigit():
                continue
            if aid in managed_app_ids or (exclude_app_id and aid == str(exclude_app_id)):
                continue
            # Ignore Steam internal helper AppIDs (e.g. Steamworks Common Redistributables, Proton runtime)
            if aid in ("228980", "1070560", "1391110", "1628350", "1493710", "1887720", "2348590", "2805730"):
                continue
            install_dir = env.get("STEAM_COMPAT_INSTALL_PATH") or ""
            title = Path(install_dir).name if install_dir and install_dir != "/" else comm
            rec = by_app.setdefault(aid, {"app_id": aid, "title": title, "pids": []})
            if len(rec["pids"]) < 8:
                rec["pids"].append(pid)

    return {
        "managed_running": managed_running,
        "unmanaged_running": sorted(by_app.values(), key=lambda x: x["title"].lower()),
    }


@dataclass
class ThermalFanStatus:
    fan_control_present: bool = False
    fan_control_healthy: bool = True
    fan_control_detail: str = "OK"
    cpu_temp_c: Optional[float] = None
    gpu_jxn_temp_c: Optional[float] = None
    gpu_mem_temp_c: Optional[float] = None
    fan_rpm: Optional[int] = None
    warnings: List[str] = field(default_factory=list)
    critical: bool = False


def _read_hwmon_temps() -> Dict[str, float]:
    temps: Dict[str, float] = {}
    hwmon_root = Path("/sys/class/hwmon")
    if not hwmon_root.is_dir():
        return temps
    for hw in sorted(hwmon_root.iterdir()):
        try:
            name = (hw / "name").read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            continue
        if name == "k10temp":
            for cand in ("temp1_input", "temp3_input"):
                p = hw / cand
                if p.is_file():
                    try:
                        temps["cpu"] = int(p.read_text().strip()) / 1000.0
                        break
                    except (OSError, ValueError):
                        pass
        elif name == "amdgpu":
            for idx in range(1, 5):
                lbl_p = hw / f"temp{idx}_label"
                val_p = hw / f"temp{idx}_input"
                if not val_p.is_file():
                    continue
                try:
                    val = int(val_p.read_text().strip()) / 1000.0
                    lbl = lbl_p.read_text(encoding="utf-8", errors="ignore").strip().lower() if lbl_p.is_file() else ""
                    if "junction" in lbl or idx == 2:
                        temps["gpu_jxn"] = val
                    elif "mem" in lbl or idx == 3:
                        temps["gpu_mem"] = val
                    elif "gpu_jxn" not in temps:
                        temps["gpu_jxn"] = val
                except (OSError, ValueError):
                    pass
    return temps


def check_thermal_and_fan_health(
    fan_log_path: Path = JUPITER_FAN_LOG,
    stale_threshold_sec: float = 45.0,
    warn_temp_c: float = 85.0,
    critical_temp_c: float = 95.0,
) -> ThermalFanStatus:
    """Verify SteamOS fan control daemon health and current CPU/GPU temperatures."""
    st = ThermalFanStatus()

    # 1. Read hardware sensors directly
    hw_temps = _read_hwmon_temps()
    st.cpu_temp_c = hw_temps.get("cpu")
    st.gpu_jxn_temp_c = hw_temps.get("gpu_jxn")
    st.gpu_mem_temp_c = hw_temps.get("gpu_mem")

    # 2. Check SteamOS jupiter-fan-control telemetry freshness (works even without systemd D-Bus)
    if fan_log_path.is_file():
        st.fan_control_present = True
        try:
            age_sec = max(0.0, time.time() - fan_log_path.stat().st_mtime)
            # Parse last CSV telemetry row:
            # TIMESTAMP,CPU_TEMP,CPU_OUT,GPU_JXN_TEMP,GPU_JXN_OUT,GPU_MEM_TEMP,GPU_MEM_OUT,P_GPU,P_GPU_AVG,FAN_SRC,FAN_TARGET,FAN_REAL
            lines = fan_log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            for ln in reversed(lines):
                parts = [x.strip() for x in ln.split(",")]
                if len(parts) >= 12 and parts[0].isdigit():
                    if st.cpu_temp_c is None:
                        st.cpu_temp_c = float(parts[1])
                    if st.gpu_jxn_temp_c is None:
                        st.gpu_jxn_temp_c = float(parts[3])
                    if st.gpu_mem_temp_c is None:
                        st.gpu_mem_temp_c = float(parts[5])
                    try:
                        st.fan_rpm = int(float(parts[11]))
                    except ValueError:
                        pass
                    break

            if age_sec > stale_threshold_sec:
                st.fan_control_healthy = False
                st.critical = True
                st.fan_control_detail = (
                    f"jupiter-fan-control log stale ({age_sec:.0f}s old) — fan daemon may have crashed!"
                )
                st.warnings.append(
                    f"CRITICAL: jupiter-fan-control has not updated for {age_sec:.0f}s "
                    "(can happen after an amdgpu reset). Run `sudo systemctl restart jupiter-fan-control` "
                    "before running heavy games!"
                )
            else:
                st.fan_control_detail = f"Active ({st.fan_rpm} RPM)" if st.fan_rpm is not None else "Active"
        except OSError:
            pass
    else:
        # Check systemd unit directly if available (non-SteamOS or rotated log)
        try:
            res = subprocess.run(
                ["systemctl", "is-active", "jupiter-fan-control.service"],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            out = res.stdout.strip()
            if out in ("active", "failed", "inactive", "activating", "deactivating"):
                st.fan_control_present = True
                if out != "active":
                    st.fan_control_healthy = False
                    st.critical = True
                    st.fan_control_detail = f"jupiter-fan-control is {out}"
                    st.warnings.append(
                        f"CRITICAL: jupiter-fan-control.service is `{out}`! "
                        "Run `sudo systemctl restart jupiter-fan-control` to prevent thermal shutdown."
                    )
        except (OSError, subprocess.SubprocessError):
            pass

    # 3. Check temperature thresholds
    peak_temp = max(
        (t for t in (st.cpu_temp_c, st.gpu_jxn_temp_c, st.gpu_mem_temp_c) if t is not None),
        default=None,
    )
    if peak_temp is not None:
        if peak_temp >= critical_temp_c:
            st.critical = True
            st.warnings.append(
                f"CRITICAL thermal load ({peak_temp:.0f}°C) — let the system cool down before resuming heavy games!"
            )
        elif peak_temp >= warn_temp_c:
            st.warnings.append(f"High temperature detected ({peak_temp:.0f}°C).")

    return st


@dataclass
class MemoryHeadroomResult:
    allowed: bool
    warning: Optional[str] = None
    reason: str = "OK"
    required_bytes: int = 0
    ram_available_bytes: int = 0
    ram_total_bytes: int = 0
    swap_free_bytes: int = 0


def read_meminfo_bytes() -> Dict[str, int]:
    info: Dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line:
                continue
            k, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                info[k.strip()] = int(parts[0]) * 1024
    except OSError:
        pass
    return info


def check_resume_memory_headroom(
    required_raw_bytes: int,
    meminfo: Optional[Dict[str, int]] = None,
    min_safety_margin_bytes: int = 1 * GIB,
) -> MemoryHeadroomResult:
    """Verify there is enough free RAM + swap before restoring a multi-GiB CRIU snapshot."""
    mi = meminfo if meminfo is not None else read_meminfo_bytes()
    ram_total = mi.get("MemTotal", 0)
    ram_avail = mi.get("MemAvailable", 0)
    swap_free = mi.get("SwapFree", 0)

    if required_raw_bytes <= 0 or ram_total <= 0:
        return MemoryHeadroomResult(
            allowed=True,
            required_bytes=required_raw_bytes,
            ram_available_bytes=ram_avail,
            ram_total_bytes=ram_total,
            swap_free_bytes=swap_free,
        )

    total_headroom = ram_avail + swap_free
    req_gib = required_raw_bytes / GIB
    avail_gib = ram_avail / GIB
    swap_gib = swap_free / GIB

    # Hard block if restoring would exhaust RAM + Swap or leave < 1 GiB system safety margin
    if total_headroom < required_raw_bytes + min_safety_margin_bytes:
        return MemoryHeadroomResult(
            allowed=False,
            reason=(
                f"Insufficient memory to resume safely: snapshot requires ~{req_gib:.1f} GiB RAM, "
                f"but only {avail_gib:.1f} GiB RAM + {swap_gib:.1f} GiB swap is free. "
                "Close or suspend another running game first."
            ),
            required_bytes=required_raw_bytes,
            ram_available_bytes=ram_avail,
            ram_total_bytes=ram_total,
            swap_free_bytes=swap_free,
        )

    # Also hard block if a large snapshot (> 3 GiB) has < 40% of its footprint in physical RAM
    # (prevents extreme swap thrashing & UI lockups on 16 GiB systems)
    if required_raw_bytes >= 3 * GIB and ram_avail < int(required_raw_bytes * 0.40):
        return MemoryHeadroomResult(
            allowed=False,
            reason=(
                f"RAM critically low for {req_gib:.1f} GiB snapshot (only {avail_gib:.1f} GiB physical RAM free; "
                f"swap={swap_gib:.1f} GiB). Close or suspend another running game before resuming."
            ),
            required_bytes=required_raw_bytes,
            ram_available_bytes=ram_avail,
            ram_total_bytes=ram_total,
            swap_free_bytes=swap_free,
        )

    warning: Optional[str] = None
    if ram_avail < required_raw_bytes + int(1.0 * GIB):
        warning = (
            f"Tight RAM headroom: snapshot needs ~{req_gib:.1f} GiB with {avail_gib:.1f} GiB RAM free "
            f"(will use swap; {swap_gib:.1f} GiB swap available)."
        )

    return MemoryHeadroomResult(
        allowed=True,
        warning=warning,
        required_bytes=required_raw_bytes,
        ram_available_bytes=ram_avail,
        ram_total_bytes=ram_total,
        swap_free_bytes=swap_free,
    )


@dataclass
class AppConflictResult:
    has_running_conflict: bool = False
    running_sessions: List[Dict[str, Any]] = field(default_factory=list)
    suspended_sessions: List[Dict[str, Any]] = field(default_factory=list)
    external_pids: List[int] = field(default_factory=list)
    wineserver_conflict_pids: List[int] = field(default_factory=list)
    reason: str = ""


def _read_proc_environ_map(pid: int) -> Dict[str, str]:
    env: Dict[str, str] = {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return env
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env


def _read_proc_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _collect_descendant_pids(root_pids: Sequence[int]) -> Set[int]:
    if not root_pids:
        return set()
    children: Dict[int, List[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rp = stat_txt.rfind(")")
            if rp < 0:
                continue
            ppid = int(stat_txt[rp + 2 :].split()[1])
            children.setdefault(ppid, []).append(pid)
        except (OSError, ValueError, IndexError):
            continue
    seen: Set[int] = set()
    stack = [int(p) for p in root_pids if int(p) > 0]
    while stack:
        cur = stack.pop()
        if cur not in seen:
            seen.add(cur)
            stack.extend(children.get(cur, ()))
    return seen


def _find_wineserver_pids_for_prefix(compatdata_pfx: Path, exclude_pids: Set[int]) -> List[int]:
    """Detect any live `wineserver` holding `/tmp/.wine-<uid>/server-<dev>-<ino>/lock` for `compatdata_pfx`."""
    if not compatdata_pfx.exists():
        return []
    try:
        st = compatdata_pfx.stat()
    except OSError:
        return []
    uid = os.getuid()
    lock_sub = f"/tmp/.wine-{uid}/server-{st.st_dev:x}-{st.st_ino:x}"
    matches: List[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in exclude_pids:
            continue
        if _read_proc_comm(pid) != "wineserver":
            continue
        fd_dir = entry / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    target = os.readlink(fd)
                    if lock_sub in target:
                        matches.append(pid)
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return sorted(set(matches))


def check_same_app_conflict(
    app_id: str,
    remote_sessions: Optional[List[Dict[str, Any]]] = None,
    exclude_sock_path: Optional[Path] = None,
    exclude_pids: Optional[Set[int]] = None,
    compatdata_pfx: Optional[Path] = None,
) -> AppConflictResult:
    """Check whether another instance of `app_id` (or its Proton prefix `wineserver`) is active.

    Prevents:
      1. Launching a duplicate copy of a game while another copy is RUNNING or SUSPENDED.
      2. Resuming a suspended Proton game while another copy holds the same `wineserver`
         POSIX lock (which causes CRIU restore to deadlock waiting on `fcntl(F_SETLKW)`)
         or writes to the same save files / Steam AutoCloud `.bak` files.
    """
    res = AppConflictResult()
    if not app_id or app_id == "0":
        return res

    excl_sock_str = str(exclude_sock_path) if exclude_sock_path else ""
    excl_pids: Set[int] = set(exclude_pids or ())
    excl_pids.add(os.getpid())

    if remote_sessions is None:
        from .session_server import discover_remote_sessions

        remote_sessions = discover_remote_sessions()

    for sess in remote_sessions:
        if str(sess.get("app_id", "")) != str(app_id):
            continue
        if excl_sock_str and str(sess.get("sock_path", "")) == excl_sock_str:
            continue
        state = str(sess.get("state", ""))
        if state in ("RUNNING", "SUSPENDING", "RESUMING"):
            res.running_sessions.append(sess)
        elif state == "SUSPENDED":
            res.suspended_sessions.append(sess)

    # Also scan /proc for any non-wrapped (or external) game processes with the same SteamAppId
    # Ignore Steam launcher/wrapper supervisors (`sleepymachine-wrap`, `reaper`, `steam`, `python3`)
    ignore_comms = {
        "steam", "reaper", "steam-launch-wr", "steam-runtime-l", "sleepymachine-w",
        "python3", "python", "bash", "sh", "srt-bwrap",
    }
    my_uid = os.getuid()
    excl_tree = _collect_descendant_pids(list(excl_pids))
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in excl_tree:
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
        except OSError:
            continue
        comm = _read_proc_comm(pid)
        if not comm or comm.lower() in ignore_comms:
            continue
        env = _read_proc_environ_map(pid)
        proc_app = env.get("SteamAppId") or env.get("SteamGameId") or ""
        if proc_app == str(app_id):
            res.external_pids.append(pid)

    # Check Proton prefix wineserver lock conflict
    pfx = compatdata_pfx
    if pfx is None:
        cand_pfx = Path.home() / ".local" / "share" / "Steam" / "steamapps" / "compatdata" / str(app_id) / "pfx"
        if cand_pfx.exists():
            pfx = cand_pfx
    if pfx is not None:
        res.wineserver_conflict_pids = _find_wineserver_pids_for_prefix(pfx, excl_tree)

    if res.running_sessions or res.external_pids or res.wineserver_conflict_pids:
        res.has_running_conflict = True
        details: List[str] = []
        if res.running_sessions:
            pids = [str(s.get("pid", "?")) for s in res.running_sessions]
            details.append(f"active SleepyMachine session (PID {', '.join(pids)})")
        if res.wineserver_conflict_pids:
            details.append(f"active Proton wineserver (PID {', '.join(str(p) for p in res.wineserver_conflict_pids)})")
        if res.external_pids and not res.running_sessions:
            details.append(f"running process (PID {', '.join(str(p) for p in res.external_pids[:4])})")
        res.reason = (
            f"Another instance of AppID {app_id} is currently running ({'; '.join(details)}). "
            "Close the running instance first to avoid save corruption and wineserver lock deadlock."
        )

    return res


@dataclass
class OrphanedSnapshotReport:
    orphaned_slot_ids: List[str] = field(default_factory=list)
    total_reclaimable_bytes: int = 0
    reboot_stale_count: int = 0
    cold_boot_recoverable_count: int = 0
    recoverable_slot_ids: List[str] = field(default_factory=list)
    orphaned_details: List[Dict[str, Any]] = field(default_factory=list)


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


def _read_current_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def find_orphaned_snapshots(
    store_dir: Path,
    active_slot_ids: Optional[Set[str]] = None,
) -> OrphanedSnapshotReport:
    """Identify snapshot directories on disk whose live session host no longer exists (e.g. after reboot)."""
    import json

    report = OrphanedSnapshotReport()
    if not store_dir.is_dir():
        return report

    live_slots: Set[str] = set(active_slot_ids or ())
    if active_slot_ids is None:
        from .session_server import discover_remote_sessions

        for s in discover_remote_sessions():
            sid = s.get("suspended_slot_id")
            if sid:
                live_slots.add(str(sid))

    cur_boot_id = _read_current_boot_id()
    for d in sorted(store_dir.glob("app_*")):
        if not d.is_dir():
            continue
        if d.name not in live_slots:
            sz = _dir_size_bytes(d)
            meta: Dict[str, Any] = {}
            meta_file = d / "slot.json"
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    meta = {}
            slot_boot_id = str(meta.get("boot_id", "") or "")
            from_previous_boot = bool(cur_boot_id and (not slot_boot_id or slot_boot_id != cur_boot_id))
            reboot_state_file = d / "reboot_state.json"
            is_cold_recoverable = False
            if reboot_state_file.is_file():
                try:
                    rb = json.loads(reboot_state_file.read_text(encoding="utf-8"))
                    is_cold_recoverable = bool(rb.get("cold_boot_capable", False))
                except (OSError, json.JSONDecodeError):
                    is_cold_recoverable = False
            if is_cold_recoverable:
                report.cold_boot_recoverable_count += 1
                report.recoverable_slot_ids.append(d.name)
                continue
            if from_previous_boot:
                report.reboot_stale_count += 1
            report.orphaned_slot_ids.append(d.name)
            report.total_reclaimable_bytes += sz
            report.orphaned_details.append(
                {
                    "slot_id": d.name,
                    "app_id": str(meta.get("app_id", "")),
                    "title": str(meta.get("title") or d.name),
                    "size_bytes": sz,
                    "created_at_wall": float(meta.get("created_at_wall", 0.0) or 0.0),
                    "from_previous_boot": from_previous_boot,
                    "reason": "previous_boot" if from_previous_boot else "session_ended",
                }
            )
    return report


def reconcile_boot_state(
    store_dir: Path,
    sock_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Reconcile `/tmp/sleepymachine-sessions` vs persistent NVMe snapshots (e.g. after a reboot).

    Removes stale/dead session sockets and reports both cold-boot-recoverable snapshots
    and any legacy unresumable snapshots left on disk.
    """
    from .session_server import SESSION_SOCK_DIR, discover_remote_sessions

    sdir = sock_dir or SESSION_SOCK_DIR
    live_sessions = discover_remote_sessions(sock_dir=sdir)
    active_slots = {
        str(s["suspended_slot_id"])
        for s in live_sessions
        if s.get("suspended_slot_id")
    }
    orph = find_orphaned_snapshots(store_dir, active_slot_ids=active_slots)
    return {
        "boot_id": _read_current_boot_id(),
        "live_session_count": len(live_sessions),
        "orphaned_slot_ids": orph.orphaned_slot_ids,
        "orphaned_details": orph.orphaned_details,
        "reboot_stale_count": orph.reboot_stale_count,
        "cold_boot_recoverable_count": orph.cold_boot_recoverable_count,
        "recoverable_slot_ids": orph.recoverable_slot_ids,
        "total_reclaimable_bytes": orph.total_reclaimable_bytes,
    }


def cleanup_orphaned_snapshots(
    store_dir: Path,
    active_slot_ids: Optional[Set[str]] = None,
) -> OrphanedSnapshotReport:
    """Remove orphaned snapshot directories whose session host no longer exists."""
    report = find_orphaned_snapshots(store_dir, active_slot_ids=active_slot_ids)
    for slot_id in report.orphaned_slot_ids:
        shutil.rmtree(store_dir / slot_id, ignore_errors=True)
    return report
