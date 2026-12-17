"""Unit tests for Phase 1 X11 dedupe & Phase 2 Console-Feel UX/Reliability features."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from quick_resume_daemon.health_guard import (
    find_orphaned_snapshots,
    reconcile_boot_state,
    rotate_persistent_logs,
)
from quick_resume_daemon.power_guard import (
    get_power_hook_status,
    install_power_hooks,
    read_battery_status,
)
from quick_resume_daemon.snapshot_store import SnapshotStore
from quick_resume_daemon.x11_window import (
    _dedupe_win_ids,
    _encode_rgb_png,
    thumbnail_to_data_url,
)


class TestPhase2UxFeatures(unittest.TestCase):
    def test_x11_window_dedupe_and_png_thumbnail_data_url(self) -> None:
        self.assertEqual(_dedupe_win_ids([0x10, 0x20, 0x10, 0, -5, 0x20, 0x30]), [0x10, 0x20, 0x30])
        with tempfile.TemporaryDirectory() as tmp:
            # 4x2 RGB image -> pure-stdlib PNG -> base64 data URL
            rgb = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0] * 2)
            png_bytes = _encode_rgb_png(4, 2, rgb)
            self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
            thumb = Path(tmp) / "thumb.png"
            thumb.write_bytes(png_bytes)
            url = thumbnail_to_data_url(thumb)
            self.assertTrue(url.startswith("data:image/png;base64,"))
            self.assertGreater(len(url), 40)

    def test_everyday_logging_defaults_and_log_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp) / "snaps")
            # Everyday play defaults: both verbose and live logging opt-in (False)
            self.assertFalse(store.config.verbose_logging)
            self.assertFalse(store.config.live_logging)
            self.assertTrue(store.config.auto_lru_eviction)
            self.assertTrue(store.config.auto_suspend_on_power_event)
            self.assertFalse(store.config.controller_quick_suspend)

            log_dir = Path(tmp) / "logs"
            log_dir.mkdir()
            big = log_dir / "session-big.log"
            big.write_bytes((b"line of verbose log data\n") * 20000)  # ~500 KiB
            for i in range(6):
                f = log_dir / f"criu-old-{i}.log"
                f.write_bytes(b"x" * (80 * 1024))
                os.utime(f, (1000 + i, 1000 + i))

            stats = rotate_persistent_logs(
                log_dir,
                max_file_bytes=200 * 1024,
                max_total_bytes=300 * 1024,
                keep_latest=4,
            )
            self.assertEqual(stats["truncated_files"], 1)
            self.assertGreaterEqual(stats["removed_files"], 2)
            self.assertLessEqual(big.stat().st_size, 200 * 1024)
            self.assertIn(b"auto-rotated", big.read_bytes()[:200])

    def test_auto_lru_quota_toggle_and_check_incoming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp) / "snaps", max_quota_bytes=1000)
            s1 = store.register_slot("app_1_100", "1", "OldGame", 101, size_bytes=600)
            s1.created_at_wall = 100.0
            store.save_slot(s1)
            s2 = store.register_slot("app_2_200", "2", "NewGame", 102, size_bytes=350)
            s2.created_at_wall = 200.0
            store.save_slot(s2)

            # Turn off auto-LRU eviction: enforce_quota must NOT silently delete slots
            store.update_config(auto_lru_eviction=False)
            qcheck = store.check_quota_for_incoming(incoming_bytes=300)
            self.assertFalse(qcheck["within_quota"])
            self.assertFalse(qcheck["auto_lru_eviction"])
            self.assertEqual([c["slot_id"] for c in qcheck["evictable_slots"]], ["app_1_100"])

            self.assertEqual(store.enforce_quota(incoming_bytes=300), [])
            self.assertEqual(len(store.list_slots()), 2)

            # Force eviction (user clicked "Discard Oldest & Suspend") evicts oldest slot
            evicted = store.enforce_quota(incoming_bytes=300, force=True)
            self.assertEqual(evicted, ["app_1_100"])
            self.assertEqual([s.slot_id for s in store.list_slots()], ["app_2_200"])

    def test_boot_reconciliation_detects_previous_boot_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "snaps"
            sock_dir = Path(tmp) / "socks"
            sock_dir.mkdir()
            store = SnapshotStore(root)
            slot = store.register_slot("app_555_1", "555", "RebootedGame", 999, size_bytes=4096)
            slot.boot_id = "00000000-0000-0000-0000-000000000000"
            store.save_slot(slot)
            (Path(slot.images_dir) / "pages-1.img").write_bytes(b"\x01" * 4096)

            rep = find_orphaned_snapshots(root, active_slot_ids=set())
            self.assertEqual(rep.orphaned_slot_ids, ["app_555_1"])
            self.assertEqual(rep.reboot_stale_count, 1)
            self.assertTrue(rep.orphaned_details[0]["from_previous_boot"])
            self.assertEqual(rep.orphaned_details[0]["title"], "RebootedGame")

            rec = reconcile_boot_state(root, sock_dir=sock_dir)
            self.assertEqual(rec["reboot_stale_count"], 1)
            self.assertEqual(rec["live_session_count"], 0)

    def test_battery_status_and_power_hook_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ps = Path(tmp) / "power_supply"
            bat = ps / "BAT1"
            bat.mkdir(parents=True)
            (bat / "capacity").write_text("4\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")

            st = read_battery_status(critical_pct=5, power_supply_root=ps)
            self.assertTrue(st.has_battery)
            self.assertEqual(st.capacity_pct, 4)
            self.assertTrue(st.discharging)
            self.assertTrue(st.critical)

            (bat / "status").write_text("Charging\n", encoding="utf-8")
            st2 = read_battery_status(critical_pct=5, power_supply_root=ps)
            self.assertFalse(st2.critical)

            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            hook_script = Path(tmp) / "hook.py"
            hook_script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with mock.patch("quick_resume_daemon.power_guard.subprocess.run") as mrun:
                mrun.return_value = mock.Mock(returncode=0, stdout="enabled\n", stderr="")
                res = install_power_hooks(hook_script, enable=True, user_home=fake_home)
                self.assertTrue(res["ok"])
                self.assertTrue(res["installed"])
                st_hooks = get_power_hook_status(user_home=fake_home)
                self.assertTrue(st_hooks["shutdown_hook_installed"])
                self.assertTrue(st_hooks["battery_watch_installed"])

    def test_decky_plugin_quota_full_prompt_and_new_config_flags(self) -> None:
        import importlib.util

        plugin_main = Path(__file__).resolve().parents[1] / "decky_plugin" / "main.py"
        spec = importlib.util.spec_from_file_location("decky_main_p2", plugin_main)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "STEAM_QUICK_RESUME_STORE": str(Path(tmp) / "snaps"),
                "STEAM_QUICK_RESUME_LOG_DIR": str(Path(tmp) / "logs"),
                "DECKY_USER_HOME": tmp,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                plugin = mod.Plugin()
                cfg = asyncio.run(
                    plugin.set_config(
                        auto_lru_eviction=False,
                        controller_quick_suspend=True,
                        critical_battery_pct=7,
                    )
                )
                self.assertFalse(cfg["auto_lru_eviction"])
                self.assertTrue(cfg["controller_quick_suspend"])
                self.assertEqual(cfg["critical_battery_pct"], 7)

                # Fill quota directly in store so suspend triggers quota_full prompt
                plugin._store._config.quota_bytes = 1000
                s1 = plugin._store.register_slot("app_99_1", "99", "OlderGame", 10, size_bytes=900)
                s1.created_at_wall = 10.0
                plugin._store.save_slot(s1)

                with mock.patch.object(mod, "RemoteCriuSessionClient") as mcli:
                    mcli.return_value.get_status.return_value = {"slot_compressed_bytes": 500}
                    res = asyncio.run(plugin.suspend_remote_session("/tmp/fake.sock"))
                    self.assertFalse(res["ok"])
                    self.assertTrue(res.get("quota_full"))
                    self.assertEqual(res["evictable_games"][0]["title"], "OlderGame")


if __name__ == "__main__":
    unittest.main()
