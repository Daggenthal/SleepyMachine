"""End-to-end async RPC tests for decky_plugin/main.py."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_plugin_class():
    spec = importlib.util.spec_from_file_location("decky_plugin_main", ROOT / "decky_plugin" / "main.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin


class TestDeckyPluginBackend(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_store = os.environ.get("STEAM_QUICK_RESUME_STORE")
        self._old_log_dir = os.environ.get("STEAM_QUICK_RESUME_LOG_DIR")
        os.environ["STEAM_QUICK_RESUME_STORE"] = str(Path(self._tmp.name) / "snapshots")
        os.environ["STEAM_QUICK_RESUME_LOG_DIR"] = str(Path(self._tmp.name) / "logs")
        PluginCls = _load_plugin_class()
        self.plugin = PluginCls()

    def tearDown(self) -> None:
        if self._old_store is None:
            os.environ.pop("STEAM_QUICK_RESUME_STORE", None)
        else:
            os.environ["STEAM_QUICK_RESUME_STORE"] = self._old_store
        if self._old_log_dir is None:
            os.environ.pop("STEAM_QUICK_RESUME_LOG_DIR", None)
        else:
            os.environ["STEAM_QUICK_RESUME_LOG_DIR"] = self._old_log_dir
        self._tmp.cleanup()

    def test_dashboard_and_storage_quota_bounds(self) -> None:
        dash = asyncio.run(self.plugin.get_dashboard())
        self.assertIn("memory", dash)
        self.assertIn("storage", dash)
        self.assertIn("config", dash)
        self.assertIn("slots", dash)
        self.assertIn("running_games", dash)

        st = dash["storage"]
        self.assertGreaterEqual(st["min_quota_bytes"], 4 * 1024**3)
        self.assertGreaterEqual(st["max_quota_bytes"], st["min_quota_bytes"])
        self.assertGreater(dash["memory"]["ram_total_bytes"], 0)

    def test_set_config_clamps_quota_and_persists_dev_options(self) -> None:
        # Attempt below minimum -> clamped up to min_quota_bytes
        cfg_low = asyncio.run(self.plugin.set_config(quota_bytes=1024, compression="lz4", developer_options_enabled=True))
        self.assertGreaterEqual(cfg_low["quota_bytes"], 4 * 1024**3)
        self.assertEqual(cfg_low["compression"], "lz4")
        self.assertTrue(cfg_low["developer_options_enabled"])

        # Re-read config
        cfg_read = asyncio.run(self.plugin.get_config())
        self.assertTrue(cfg_read["developer_options_enabled"])
        self.assertEqual(cfg_read["compression"], "lz4")

    def test_disk_benchmark_persists_and_returns_speeds(self) -> None:
        bench = asyncio.run(self.plugin.run_disk_benchmark(sample_mb=8))
        self.assertGreater(bench["write_mb_per_sec"], 0.0)
        self.assertGreater(bench["read_mb_per_sec"], 0.0)
        self.assertGreater(bench["est_8gb_resume_sec"], 0.0)
        cfg = asyncio.run(self.plugin.get_config())
        self.assertIsNotNone(cfg["last_benchmark"])
        self.assertEqual(cfg["last_benchmark"]["sample_bytes"], bench["sample_bytes"])

    def test_diagnostics_and_anticheat_safety_rpc(self) -> None:
        diag = asyncio.run(self.plugin.get_diagnostics())
        self.assertTrue(diag["layer_installed"])
        self.assertIsNotNone(diag["layer_so_path"])
        self.assertIn("criu", diag["tools"])
        self.assertIn("zstd", diag["tools"])

        # Create a fake EAC directory and ensure safety check blocks it
        eac_dir = Path(self._tmp.name) / "fake_eac_game"
        eac_dir.mkdir()
        (eac_dir / "EasyAntiCheat_EOS.dll").write_bytes(b"test")
        verdict = asyncio.run(self.plugin.check_game_safety("999999", str(eac_dir)))
        self.assertFalse(verdict["allowed"])
        self.assertTrue(len(verdict["matched_signatures"]) > 0)

    def test_verbose_logs_viewer_and_diagnostic_report_export(self) -> None:
        # Write a synthetic CRIU error log into the temp log dir
        log_dir = Path(self._tmp.name) / "logs"
        (log_dir / "criu-3029750-dump-test.log").write_text(
            "(00.100) Info: starting dump\n"
            "(00.200) Error (criu/sk-netlink.c:77): netlink: The socket has data to read\n",
            encoding="utf-8",
        )
        listed = asyncio.run(self.plugin.list_logs())
        self.assertGreaterEqual(len(listed["logs"]), 2)
        self.assertIn("sk-netlink.c", listed["latest_error"])

        tail_err = asyncio.run(self.plugin.read_log("criu-3029750-dump-test.log", 100, True))
        self.assertTrue(tail_err["ok"])
        self.assertEqual(tail_err["error_count"], 1)
        self.assertIn("sk-netlink.c", tail_err["text"])

        exp = asyncio.run(self.plugin.export_diagnostic_report())
        self.assertTrue(exp["ok"])
        self.assertTrue(Path(exp["latest_path"]).is_file())
        self.assertIn("SleepyMachine Diagnostic Report", exp["text"])

    def test_set_config_new_speed_and_switch_options(self) -> None:
        cfg = asyncio.run(
            self.plugin.set_config(
                compression="zstd-fast",
                background_compression=True,
                auto_suspend_on_switch=False,
                verbose_logging=True,
                live_logging=True,
            )
        )
        self.assertEqual(cfg["compression"], "zstd-fast")
        self.assertTrue(cfg["background_compression"])
        self.assertFalse(cfg["auto_suspend_on_switch"])
        self.assertTrue(cfg["verbose_logging"])
        self.assertTrue(cfg["live_logging"])

        listed = asyncio.run(self.plugin.list_logs())
        self.assertTrue(listed["live_logging"])

    def test_clear_logs_removes_old_files_and_starts_fresh(self) -> None:
        log_dir = Path(self._tmp.name) / "logs"
        (log_dir / "criu-4570720-dump-old.log").write_text("old dump\n", encoding="utf-8")
        (log_dir / "session-4570720-old.log").write_text("old session\n", encoding="utf-8")
        (log_dir / "live-4570720-old.log").write_text("old live\n", encoding="utf-8")

        cleared = asyncio.run(self.plugin.clear_logs())
        self.assertTrue(cleared["ok"])
        self.assertGreaterEqual(cleared["removed_files"], 3)
        self.assertFalse((log_dir / "criu-4570720-dump-old.log").exists())
        self.assertFalse((log_dir / "session-4570720-old.log").exists())
        self.assertFalse((log_dir / "live-4570720-old.log").exists())

        # decky-backend.log should now exist with a single fresh marker entry
        listed = asyncio.run(self.plugin.list_logs())
        names = [e["name"] for e in listed["logs"]]
        self.assertIn("decky-backend.log", names)
        tail = asyncio.run(self.plugin.read_log("decky-backend.log", 50, False))
        self.assertIn("Logs cleared by user", tail["text"])

    def test_live_progress_speed_eta_pct_and_async_dashboard_nonblocking(self) -> None:
        import json
        import time
        from unittest.mock import patch
        from quick_resume_daemon.criu_session import CriuGameSession

        sess_dir = Path(self._tmp.name) / "prog_sess"
        sess_dir.mkdir(parents=True, exist_ok=True)
        sess = CriuGameSession(
            title="HeavyVRAMGame",
            app_id="4570720",
            cwd=Path(self._tmp.name),
            session_dir=sess_dir,
        )

        # 1. Live VRAM eviction progress from vk_progress.json
        t0 = time.monotonic() - 2.0
        sess._set_progress(
            active=True,
            operation="suspend",
            stage="gpu_freeze",
            stage_label="Saving GPU VRAM…",
            stage_index=1,
            stage_total=2,
            started_at=t0,
            stage_started_at=t0,
            est_total_sec=8.0,
            est_stage_sec=5.0,
            est_remaining_after_sec=3.0,
            vram_bytes=2 * 1024 ** 3,
            compression_codec="zstd-fast",
        )
        sess.vk_progress_file.write_text(
            json.dumps(
                {
                    "op": "evict",
                    "done_bytes": 1024 ** 3,
                    "total_bytes": 2 * 1024 ** 3,
                    "mb_per_sec": 512.0,
                    "allocs_done": 10,
                    "allocs_total": 20,
                }
            ),
            encoding="utf-8",
        )
        snap = sess.get_progress_snapshot()
        self.assertTrue(snap["active"])
        self.assertEqual(snap["progress_pct"], 25)
        self.assertAlmostEqual(snap["speed_mb_per_sec"], 512.0, places=1)
        self.assertGreater(snap["eta_sec"], 3.5)
        self.assertIn("1.00 GiB / 2.00 GiB", snap["stage_label"])

        # 2. Live VRAM upload progress on resume (THAW)
        sess._set_progress(
            active=True,
            operation="resume",
            stage="gpu_thaw",
            stage_label="Restoring GPU VRAM…",
            stage_index=3,
            stage_total=3,
            started_at=t0,
            stage_started_at=time.monotonic() - 1.0,
            est_stage_sec=2.0,
            est_remaining_after_sec=0.0,
        )
        sess.vk_progress_file.write_text(
            json.dumps(
                {
                    "op": "upload",
                    "done_bytes": 1536 * 1024 * 1024,
                    "total_bytes": 2048 * 1024 * 1024,
                    "mb_per_sec": 1536.0,
                }
            ),
            encoding="utf-8",
        )
        rsnap = sess.get_progress_snapshot()
        self.assertEqual(rsnap["operation"], "resume")
        self.assertGreaterEqual(rsnap["progress_pct"], 90)
        self.assertAlmostEqual(rsnap["speed_mb_per_sec"], 1536.0, places=1)
        self.assertIn("Restoring GPU VRAM", rsnap["stage_label"])

        # 3. Verify Decky async backend does NOT block get_dashboard() during a slow suspend IPC
        from quick_resume_daemon.session_server import RemoteCriuSessionClient

        def _slow_suspend(self_client, codec="zstd-fast"):
            time.sleep(0.35)
            return {"ok": True, "message": "Suspended to disk"}

        async def _run_concurrent():
            with patch.object(RemoteCriuSessionClient, "suspend", _slow_suspend):
                t_start = time.monotonic()
                susp_task = asyncio.create_task(self.plugin.suspend_remote_session("/tmp/fake.sock", "zstd-fast"))
                await asyncio.sleep(0.05)
                dash = await self.plugin.get_dashboard()
                dash_elapsed = time.monotonic() - t_start
                sres = await susp_task
                return dash, dash_elapsed, sres

        dash, dash_elapsed, sres = asyncio.run(_run_concurrent())
        self.assertTrue(sres["ok"])
        self.assertIn("config", dash)
        # get_dashboard() must finish well before the 0.35s slow suspend completes!
        self.assertLess(dash_elapsed, 0.30)


if __name__ == "__main__":
    unittest.main()
