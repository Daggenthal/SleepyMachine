#!/usr/bin/env python3
"""SleepyMachine Power-Event & Critical-Battery Auto-Suspend Hook.

Invoked by user systemd units (`sleepymachine-pre-shutdown.service` and
`sleepymachine-battery-watch.timer`) or manually:
  - `--action suspend-all`   : Gracefully suspend all RUNNING SleepyMachine games before
                               shutdown / reboot / power-off.
  - `--action check-battery` : Check `/sys/class/power_supply/BAT*`; if discharging at or
                               below `critical_battery_pct`, auto-suspend all running games.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DAEMON_SRC = _REPO_ROOT / "daemon" / "src"
if _DAEMON_SRC.is_dir() and str(_DAEMON_SRC) not in sys.path:
    sys.path.insert(0, str(_DAEMON_SRC))

from quick_resume_daemon.health_guard import get_persistent_log_dir, rotate_persistent_logs
from quick_resume_daemon.power_guard import read_battery_status, suspend_all_running_sessions
from quick_resume_daemon.snapshot_store import SnapshotStore


def _log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [power-hook] {msg}"
    print(line, flush=True)
    try:
        log_dir = get_persistent_log_dir(create=True)
        with (log_dir / "power-hook.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        rotate_persistent_logs(log_dir)
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="SleepyMachine power-event auto-suspend hook")
    parser.add_argument(
        "--action",
        choices=("suspend-all", "check-battery"),
        default="suspend-all",
    )
    parser.add_argument("--force", action="store_true", help="Ignore config toggle")
    parser.add_argument("--timeout", type=float, default=35.0, help="Per-session suspend timeout seconds")
    args = parser.parse_args()

    user_home = Path(os.environ.get("DECKY_USER_HOME") or str(Path.home()))
    store_root = Path(
        os.environ.get(
            "STEAM_QUICK_RESUME_STORE",
            str(user_home / ".local" / "share" / "steam-quick-resume" / "snapshots"),
        )
    )
    store = SnapshotStore(store_root)
    cfg = store.config

    if not args.force and not cfg.auto_suspend_on_power_event:
        return 0

    if args.action == "check-battery":
        bat = read_battery_status(critical_pct=cfg.critical_battery_pct)
        if not bat.has_battery or not bat.critical:
            return 0
        _log(
            f"Critical battery detected ({bat.capacity_pct}% {bat.status}, threshold={bat.threshold_pct}%) — "
            "auto-suspending running SleepyMachine games!"
        )

    res = suspend_all_running_sessions(
        codec=cfg.compression or "zstd-fast",
        timeout=max(5.0, float(args.timeout)),
    )
    if res.suspended_games or res.failed_games:
        _log(res.message)
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
