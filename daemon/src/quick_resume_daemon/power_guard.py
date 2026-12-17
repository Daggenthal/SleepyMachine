"""Power-event & critical-battery auto-suspend guard for SleepyMachine.

Provides:
  - `read_battery_status()`: inspects `/sys/class/power_supply/BAT*` (Steam Deck / laptops).
  - `suspend_all_running_sessions()`: gracefully suspends every active SleepyMachine game
    before system shutdown, reboot, or critical-battery power-off so progress is never lost.
  - `get_power_hook_status()` / `install_power_hooks()`: manages lightweight user systemd
    units in `~/.config/systemd/user/` (works cleanly on SteamOS immutable rootfs).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .session_server import SESSION_SOCK_DIR, RemoteCriuSessionClient, discover_remote_sessions

PRE_SHUTDOWN_UNIT = "sleepymachine-pre-shutdown.service"
BATTERY_WATCH_SERVICE = "sleepymachine-battery-watch.service"
BATTERY_WATCH_TIMER = "sleepymachine-battery-watch.timer"
_UNIT_SCHEMA_MARKER = "# sleepymachine-power-hook-v2"


def resolve_python3_executable() -> str:
    """Return a real standalone `python3` executable path.

    CRITICAL: Inside Decky Loader (a PyInstaller single-file binary), `sys.executable`
    points to `/home/deck/homebrew/services/PluginLoader` rather than `/usr/bin/python3`!
    Writing `PluginLoader` into systemd units or spawning it with script args causes
    rogue Decky Loader instances to launch on every timer tick and hang system reboot.
    """
    if not getattr(sys, "frozen", False):
        exe = sys.executable or ""
        name = Path(exe).name.lower() if exe else ""
        if exe and (name == "python" or name.startswith("python3")) and os.access(exe, os.X_OK):
            return exe
    for cand in ("/usr/bin/python3", "/usr/local/bin/python3", shutil.which("python3") or ""):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return "/usr/bin/python3"


def _unit_exec_is_valid(unit_path: Path) -> bool:
    """Verify a generated systemd unit has the current schema and executes a real python binary."""
    if not unit_path.is_file():
        return False
    try:
        text = unit_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _UNIT_SCHEMA_MARKER not in text:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("ExecStart=", "ExecStop=")):
            val = stripped.split("=", 1)[1].strip()
            if val == "/usr/bin/true":
                continue
            exe = val.split()[0] if val else ""
            exe_name = Path(exe).name.lower() if exe else ""
            if "pluginloader" in exe_name or "_mei" in exe.lower():
                return False
            if not (exe_name == "python" or exe_name.startswith("python3")):
                return False
    return True


@dataclass
class BatteryStatus:
    has_battery: bool = False
    capacity_pct: Optional[int] = None
    status: str = "Unknown"  # "Charging", "Discharging", "Full", "Not charging", "Unknown"
    discharging: bool = False
    critical: bool = False
    threshold_pct: int = 5
    device_name: str = ""


def read_battery_status(
    critical_pct: int = 5,
    power_supply_root: Path = Path("/sys/class/power_supply"),
) -> BatteryStatus:
    """Read battery percentage & charging status from Linux sysfs."""
    threshold = max(2, min(25, int(critical_pct)))
    st = BatteryStatus(threshold_pct=threshold)
    if not power_supply_root.is_dir():
        return st

    candidates = sorted(
        p for p in power_supply_root.iterdir()
        if p.is_dir() and (p.name.startswith("BAT") or p.name.lower().startswith("battery"))
    )
    for bat in candidates:
        cap_file = bat / "capacity"
        stat_file = bat / "status"
        if not cap_file.is_file():
            continue
        try:
            cap = int(cap_file.read_text(encoding="utf-8", errors="ignore").strip())
        except (OSError, ValueError):
            continue
        status_txt = "Unknown"
        if stat_file.is_file():
            try:
                status_txt = stat_file.read_text(encoding="utf-8", errors="ignore").strip() or "Unknown"
            except OSError:
                pass
        discharging = status_txt.lower() == "discharging"
        st.has_battery = True
        st.capacity_pct = max(0, min(100, cap))
        st.status = status_txt
        st.discharging = discharging
        st.critical = discharging and (st.capacity_pct <= threshold)
        st.device_name = bat.name
        break
    return st


@dataclass
class AutoSuspendAllResult:
    ok: bool = True
    suspended_games: List[str] = field(default_factory=list)
    failed_games: List[Dict[str, str]] = field(default_factory=list)
    skipped_count: int = 0
    message: str = ""


def suspend_all_running_sessions(
    codec: str = "",
    timeout: float = 90.0,
    sock_dir: Path = SESSION_SOCK_DIR,
) -> AutoSuspendAllResult:
    """Suspend every currently RUNNING SleepyMachine session cleanly to NVMe."""
    res = AutoSuspendAllResult()
    sessions = discover_remote_sessions(sock_dir=sock_dir)
    running = [s for s in sessions if s.get("state") == "RUNNING" and s.get("sock_path")]
    if not running:
        res.message = "No running SleepyMachine games to suspend."
        return res

    for sess in running:
        title = str(sess.get("title") or sess.get("app_id") or "Game")
        sp = Path(str(sess["sock_path"]))
        try:
            out = RemoteCriuSessionClient(sp, timeout=timeout).suspend(
                codec=codec or "zstd-fast",
                background_compress=False,
            )
            if out.get("ok"):
                res.suspended_games.append(title)
            else:
                res.ok = False
                res.failed_games.append({"title": title, "error": str(out.get("message") or "Suspend failed")})
        except OSError as exc:
            res.ok = False
            res.failed_games.append({"title": title, "error": str(exc)})

    if res.suspended_games and not res.failed_games:
        res.message = f"Auto-suspended {len(res.suspended_games)} game(s): {', '.join(res.suspended_games)}"
    elif res.suspended_games and res.failed_games:
        res.message = (
            f"Suspended {', '.join(res.suspended_games)}; failed on "
            f"{', '.join(f['title'] for f in res.failed_games)}"
        )
    else:
        res.message = f"Failed to suspend: {', '.join(f['title'] for f in res.failed_games)}"
    return res


def _user_systemd_dir(user_home: Optional[Path] = None) -> Path:
    home = user_home or Path(os.environ.get("DECKY_USER_HOME") or str(Path.home()))
    return home / ".config" / "systemd" / "user"


def _resolve_target_user_context(user_home: Optional[Path] = None) -> tuple[Optional[int], Optional[int], Dict[str, str]]:
    """Return `(uid, gid, env)` for running `systemctl --user` even when invoked as root (Decky)."""
    home = user_home or Path(os.environ.get("DECKY_USER_HOME") or str(Path.home()))
    env = dict(os.environ)
    env["HOME"] = str(home)
    uid: Optional[int] = None
    gid: Optional[int] = None
    if os.geteuid() == 0:
        try:
            st = home.stat()
            if st.st_uid != 0:
                uid = int(st.st_uid)
                gid = int(st.st_gid)
        except OSError:
            pass
    eff_uid = uid if uid is not None else os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{eff_uid}")
    bus_path = Path(env["XDG_RUNTIME_DIR"]) / "bus"
    if bus_path.exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
    return (uid, gid, env)


def _run_systemctl_user(
    args: List[str],
    user_home: Optional[Path] = None,
    timeout: float = 4.0,
) -> subprocess.CompletedProcess[str]:
    uid, gid, env = _resolve_target_user_context(user_home)
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "env": env,
    }
    if uid is not None and gid is not None:
        kwargs["user"] = uid
        kwargs["group"] = gid
    return subprocess.run(["systemctl", "--user", *args], **kwargs)


def get_power_hook_status(user_home: Optional[Path] = None) -> Dict[str, Any]:
    """Check whether the user systemd shutdown & critical-battery auto-suspend hooks are installed."""
    unit_dir = _user_systemd_dir(user_home)
    shutdown_unit = unit_dir / PRE_SHUTDOWN_UNIT
    battery_service = unit_dir / BATTERY_WATCH_SERVICE
    battery_timer = unit_dir / BATTERY_WATCH_TIMER
    installed = shutdown_unit.is_file() and battery_timer.is_file()
    units_valid = _unit_exec_is_valid(shutdown_unit) and _unit_exec_is_valid(battery_service)

    def _is_enabled(unit_name: str) -> bool:
        try:
            proc = _run_systemctl_user(["is-enabled", unit_name], user_home=user_home, timeout=2.0)
            return proc.returncode == 0 and proc.stdout.strip() == "enabled"
        except (OSError, subprocess.SubprocessError):
            return False

    return {
        "installed": installed,
        "units_valid": units_valid,
        "shutdown_hook_installed": shutdown_unit.is_file(),
        "battery_watch_installed": battery_timer.is_file(),
        "shutdown_hook_enabled": _is_enabled(PRE_SHUTDOWN_UNIT) if shutdown_unit.is_file() else False,
        "battery_watch_enabled": _is_enabled(BATTERY_WATCH_TIMER) if battery_timer.is_file() else False,
        "unit_dir": str(unit_dir),
    }


def install_power_hooks(
    hook_script: Path,
    enable: bool = True,
    user_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install (or disable) user systemd pre-shutdown & critical-battery auto-suspend hooks."""
    unit_dir = _user_systemd_dir(user_home)
    unit_dir.mkdir(parents=True, exist_ok=True)
    py = resolve_python3_executable()
    script_abs = str(Path(hook_script).resolve())

    pre_shutdown_content = f"""{_UNIT_SCHEMA_MARKER}
[Unit]
Description=SleepyMachine Auto-Suspend Running Games Before Shutdown/Reboot
DefaultDependencies=no
Conflicts=shutdown.target exit.target
Before=shutdown.target exit.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/true
ExecStop={py} {script_abs} --action suspend-all --timeout 35
TimeoutStartSec=10
TimeoutStopSec=45

[Install]
WantedBy=default.target
"""

    battery_service_content = f"""{_UNIT_SCHEMA_MARKER}
[Unit]
Description=SleepyMachine Critical Battery Auto-Suspend Check

[Service]
Type=oneshot
ExecStart={py} {script_abs} --action check-battery
TimeoutStartSec=20
"""

    battery_timer_content = f"""{_UNIT_SCHEMA_MARKER}
[Unit]
Description=SleepyMachine Critical Battery Watchdog (every 45s)

[Timer]
OnBootSec=60s
OnUnitActiveSec=45s
AccuracySec=5s

[Install]
WantedBy=timers.target
"""

    written_paths = [
        unit_dir / PRE_SHUTDOWN_UNIT,
        unit_dir / BATTERY_WATCH_SERVICE,
        unit_dir / BATTERY_WATCH_TIMER,
    ]
    written_paths[0].write_text(pre_shutdown_content, encoding="utf-8")
    written_paths[1].write_text(battery_service_content, encoding="utf-8")
    written_paths[2].write_text(battery_timer_content, encoding="utf-8")

    # Ensure deck owns the unit files & ~/.config/systemd/user when installed by root Decky backend
    uid, gid, _env = _resolve_target_user_context(user_home)
    if uid is not None and gid is not None:
        for p in (unit_dir.parent.parent, unit_dir.parent, unit_dir, *written_paths):
            try:
                os.chown(p, uid, gid)
            except OSError:
                pass

    # Best-effort systemctl --user enable/disable (runs under target user context when invoked as root)
    systemctl_ok = False
    systemctl_err = ""
    try:
        # Stop any stuck battery-watch service left over from older broken v1 units first
        try:
            _run_systemctl_user(["stop", BATTERY_WATCH_SERVICE], user_home=user_home, timeout=4.0)
            _run_systemctl_user(
                ["reset-failed", PRE_SHUTDOWN_UNIT, BATTERY_WATCH_SERVICE, BATTERY_WATCH_TIMER],
                user_home=user_home,
                timeout=3.0,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        _run_systemctl_user(["daemon-reload"], user_home=user_home, timeout=4.0)
        action = "enable" if enable else "disable"
        p1 = _run_systemctl_user(
            [action, "--now", PRE_SHUTDOWN_UNIT, BATTERY_WATCH_TIMER],
            user_home=user_home,
            timeout=5.0,
        )
        systemctl_ok = p1.returncode == 0
        if not systemctl_ok:
            systemctl_err = (p1.stderr or p1.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        systemctl_err = str(exc)

    status = get_power_hook_status(user_home=user_home)
    status["ok"] = True
    status["systemctl_applied"] = systemctl_ok
    if systemctl_err:
        status["systemctl_note"] = systemctl_err
    return status
