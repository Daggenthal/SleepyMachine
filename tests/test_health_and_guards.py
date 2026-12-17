"""Unit tests for thermal/fan health guard, RAM headroom check, same-AppID conflict guard, and orphan cleanup."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.health_guard import (
    GIB,
    check_resume_memory_headroom,
    check_same_app_conflict,
    check_thermal_and_fan_health,
    cleanup_orphaned_snapshots,
    find_orphaned_snapshots,
)


class TestHealthAndConcurrencyGuards(unittest.TestCase):
    def test_fan_control_healthy_and_stale_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "jupiter-fan-control.log"
            now_ts = int(time.time())
            log_p.write_text(
                "TIMESTAMP,CPU_TEMP,CPU_OUT,GPU_JXN_TEMP,GPU_JXN_OUT,GPU_MEM_TEMP,GPU_MEM_OUT,P_GPU,P_GPU_AVG,FAN_SRC,FAN_TARGET,FAN_REAL\n"
                f"{now_ts},52,300,55,310,58,0,16.00,16.00,GPU_JXN,580,560\n",
                encoding="utf-8",
            )
            ok = check_thermal_and_fan_health(fan_log_path=log_p, stale_threshold_sec=30.0)
            self.assertTrue(ok.fan_control_present)
            self.assertTrue(ok.fan_control_healthy)
            self.assertEqual(ok.fan_rpm, 560)
            self.assertFalse(ok.critical)

            # Backdate mtime by 120 seconds to simulate jupiter-fan-control crashing after amdgpu reset
            old_t = time.time() - 120.0
            os.utime(log_p, (old_t, old_t))
            stale = check_thermal_and_fan_health(fan_log_path=log_p, stale_threshold_sec=30.0)
            self.assertTrue(stale.fan_control_present)
            self.assertFalse(stale.fan_control_healthy)
            self.assertTrue(stale.critical)
            self.assertTrue(any("jupiter-fan-control" in w for w in stale.warnings))

    def test_resume_memory_headroom_guards(self) -> None:
        # Plenty of RAM (11 GiB free for 7.6 GiB snapshot) -> allowed, no warning
        mi_ok = {"MemTotal": 16 * GIB, "MemAvailable": 11 * GIB, "SwapTotal": 8 * GIB, "SwapFree": 8 * GIB}
        r1 = check_resume_memory_headroom(int(7.6 * GIB), meminfo=mi_ok)
        self.assertTrue(r1.allowed)
        self.assertIsNone(r1.warning)

        # Tight RAM (6 GiB free, 8 GiB swap for 7.6 GiB snapshot) -> allowed with swap warning
        mi_warn = {"MemTotal": 16 * GIB, "MemAvailable": 6 * GIB, "SwapTotal": 8 * GIB, "SwapFree": 8 * GIB}
        r2 = check_resume_memory_headroom(int(7.6 * GIB), meminfo=mi_warn)
        self.assertTrue(r2.allowed)
        self.assertIsNotNone(r2.warning)

        # Critically low physical RAM (< 40% of 7.6 GiB snapshot) -> blocked!
        mi_low = {"MemTotal": 16 * GIB, "MemAvailable": 2 * GIB, "SwapTotal": 8 * GIB, "SwapFree": 7 * GIB}
        r3 = check_resume_memory_headroom(int(7.6 * GIB), meminfo=mi_low)
        self.assertFalse(r3.allowed)
        self.assertIn("RAM critically low", r3.reason)

        # Exhausted RAM + swap -> blocked!
        mi_oom = {"MemTotal": 16 * GIB, "MemAvailable": 3 * GIB, "SwapTotal": 4 * GIB, "SwapFree": 2 * GIB}
        r4 = check_resume_memory_headroom(int(7.6 * GIB), meminfo=mi_oom)
        self.assertFalse(r4.allowed)
        self.assertIn("Insufficient memory", r4.reason)

    def test_same_app_conflict_detection(self) -> None:
        fake_sessions = [
            {
                "app_id": "4570720",
                "state": "RUNNING",
                "pid": 999999,
                "sock_path": "/tmp/sleepymachine-sessions/wrap-4570720-run.sock",
            },
            {
                "app_id": "4570720",
                "state": "SUSPENDED",
                "pid": 0,
                "sock_path": "/tmp/sleepymachine-sessions/wrap-4570720-susp.sock",
            },
        ]
        # Resuming the suspended session should detect the RUNNING session as a hard conflict!
        res = check_same_app_conflict(
            app_id="4570720",
            remote_sessions=fake_sessions,
            exclude_sock_path=Path("/tmp/sleepymachine-sessions/wrap-4570720-susp.sock"),
        )
        self.assertTrue(res.has_running_conflict)
        self.assertEqual(len(res.running_sessions), 1)
        self.assertIn("wineserver lock deadlock", res.reason)

        # Excluding the running session leaves only the suspended session -> no running conflict
        res2 = check_same_app_conflict(
            app_id="4570720",
            remote_sessions=[fake_sessions[1]],
            exclude_sock_path=Path("/tmp/sleepymachine-sessions/wrap-4570720-other.sock"),
        )
        self.assertFalse(res2.has_running_conflict)
        self.assertEqual(len(res2.suspended_sessions), 1)

    def test_orphaned_snapshot_detection_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live_dir = root / "app_413150_1001"
            dead_dir = root / "app_4570720_1002"
            live_dir.mkdir()
            dead_dir.mkdir()
            (live_dir / "checkpoint.tar.zst").write_bytes(b"a" * 4096)
            (dead_dir / "checkpoint.tar.zst").write_bytes(b"b" * 8192)

            rep = find_orphaned_snapshots(root, active_slot_ids={"app_413150_1001"})
            self.assertEqual(rep.orphaned_slot_ids, ["app_4570720_1002"])
            self.assertEqual(rep.total_reclaimable_bytes, 8192)

            cleaned = cleanup_orphaned_snapshots(root, active_slot_ids={"app_413150_1001"})
            self.assertEqual(cleaned.orphaned_slot_ids, ["app_4570720_1002"])
            self.assertTrue(live_dir.exists())
            self.assertFalse(dead_dir.exists())


if __name__ == "__main__":
    unittest.main()
