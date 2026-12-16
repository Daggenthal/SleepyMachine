"""Unit tests for dynamic DRM VRAM sysfs parsing and time namespace offsets."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon" / "src"))

from quick_resume_daemon.criu_controller import compute_restore_clock_offset  # noqa: E402
from quick_resume_daemon.vram_monitor import query_system_memory  # noqa: E402


class TestVramMonitorAndTimeOffset(unittest.TestCase):
    def test_dynamic_drm_vram_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            drm = root / "drm"
            card0_dev = drm / "card0" / "device"
            card0_dev.mkdir(parents=True)
            (card0_dev / "mem_info_vram_used").write_text("2147483648\n", encoding="utf-8")
            (card0_dev / "mem_info_vram_total").write_text("8589934592\n", encoding="utf-8")
            (card0_dev / "mem_info_gtt_used").write_text("536870912\n", encoding="utf-8")
            # Connector directory should be ignored
            (drm / "card0-DP-1").mkdir(parents=True)

            meminfo = root / "meminfo"
            meminfo.write_text(
                "MemTotal:       16384000 kB\nMemAvailable:   10240000 kB\n",
                encoding="utf-8",
            )

            snap = query_system_memory(drm_root=drm, meminfo_path=meminfo)
            self.assertEqual(len(snap.gpus), 1)
            self.assertEqual(snap.gpus[0].card_name, "card0")
            self.assertEqual(snap.total_vram_used_bytes, 2147483648)
            self.assertEqual(snap.total_vram_capacity_bytes, 8589934592)
            self.assertEqual(snap.ram_total_bytes, 16384000 * 1024)
            self.assertEqual(snap.ram_available_bytes, 10240000 * 1024)

    def test_time_namespace_offset_calculation(self) -> None:
        offset = compute_restore_clock_offset(
            suspended_at_monotonic=1000.0,
            resumed_at_monotonic=1360.0,
        )
        self.assertEqual(offset.monotonic_offset_sec, -360)
        self.assertEqual(offset.boottime_offset_sec, -360)
        self.assertEqual(
            offset.format_timens_offsets(),
            "monotonic -360 0\nboottime -360 0\n",
        )


if __name__ == "__main__":
    unittest.main()
