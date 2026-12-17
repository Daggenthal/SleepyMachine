"""Live Milestone 4 verification for Linux Time Namespaces (CLONE_NEWTIME)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon" / "src"))

from quick_resume_daemon.criu_controller import (  # noqa: E402
    build_criu_restore_cmd,
    compute_restore_clock_offset,
)


class TestTimeNamespaceLive(unittest.TestCase):
    def test_criu_restore_cmd_wraps_with_unshare_time(self) -> None:
        offset = compute_restore_clock_offset(1000.0, 1125.0)
        cmd = build_criu_restore_cmd(Path("/tmp/images"), clock_offset=offset)
        self.assertEqual(cmd[:6], ["unshare", "--time", "--monotonic", "-125", "--boottime", "-125"])
        self.assertIn("--libdir", cmd)
        self.assertIn("/tmp/images/.empty_plugins", cmd)

    def test_system_sleep_boottime_advances_independently_of_monotonic(self) -> None:
        # Simulate 20s awake + 3600s host Sleep Mode (CLOCK_BOOTTIME advances 3620s, CLOCK_MONOTONIC 20s)
        offset = compute_restore_clock_offset(
            suspended_at_monotonic=1000.0,
            resumed_at_monotonic=1020.0,
            suspended_at_boottime=5000.0,
            resumed_at_boottime=8620.0,
        )
        self.assertEqual(offset.monotonic_offset_sec, -20)
        self.assertEqual(offset.boottime_offset_sec, -3620)
        cmd = build_criu_restore_cmd(Path("/tmp/images"), clock_offset=offset)
        self.assertEqual(cmd[:6], ["unshare", "--time", "--monotonic", "-20", "--boottime", "-3620"])

    def test_live_unshare_time_monotonic_and_boottime_offset(self) -> None:
        if not shutil.which("unshare"):
            self.skipTest("unshare binary not found")

        shift_seconds = 360
        offset = compute_restore_clock_offset(1000.0, 1000.0 + shift_seconds)
        probe_script = (
            "import time; "
            "print(f'{time.clock_gettime(time.CLOCK_MONOTONIC):.6f} "
            "{time.clock_gettime(time.CLOCK_BOOTTIME):.6f}')"
        )
        cmd = [
            *offset.unshare_prefix(user_ns=True),
            sys.executable,
            "-c",
            probe_script,
        ]
        host_mono_before = time.clock_gettime(time.CLOCK_MONOTONIC)
        host_boot_before = time.clock_gettime(time.CLOCK_BOOTTIME)

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            # Inside restricted sandboxes userns creation may return ENOSYS/EPERM
            if "Operation not permitted" in proc.stderr or "Function not implemented" in proc.stderr:
                self.skipTest(f"unshare blocked by sandbox: {proc.stderr.strip()}")
            self.fail(f"unshare --time failed: {proc.stderr}")

        ns_mono, ns_boot = (float(x) for x in proc.stdout.strip().split())
        mono_diff = host_mono_before - ns_mono
        boot_diff = host_boot_before - ns_boot

        # Both clocks inside the time namespace must be shifted back by ~360s
        self.assertAlmostEqual(mono_diff, shift_seconds, delta=2.0)
        self.assertAlmostEqual(boot_diff, shift_seconds, delta=2.0)


if __name__ == "__main__":
    unittest.main()
