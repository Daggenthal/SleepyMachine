"""Unit tests for storage detection, quota bounds, streaming Zstd/LZ4 compression, and orchestrator."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon" / "src"))

from quick_resume_daemon.orchestrator import QuickResumeOrchestrator  # noqa: E402
from quick_resume_daemon.snapshot_store import (  # noqa: E402
    SnapshotStore,
    compress_images_dir,
    decompress_images_archive,
)
from quick_resume_daemon.storage_manager import (  # noqa: E402
    GIB,
    MIN_QUOTA_BYTES,
    DriveInfo,
    clamp_quota_bytes,
    classify_block_device,
)


class TestStorageAndCompression(unittest.TestCase):
    def test_block_device_classification_nvme_and_microsd(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sys_block = Path(tmpdir)
            (sys_block / "nvme0n1" / "queue").mkdir(parents=True)
            (sys_block / "nvme0n1" / "queue" / "rotational").write_text("0\n", encoding="utf-8")
            (sys_block / "mmcblk0" / "queue").mkdir(parents=True)
            (sys_block / "mmcblk0" / "queue" / "rotational").write_text("0\n", encoding="utf-8")

            media_nvme, rot_nvme = classify_block_device("/dev/nvme0n1p8", sys_block_root=sys_block)
            self.assertEqual(media_nvme, "nvme")
            self.assertFalse(rot_nvme)

            media_sd, rot_sd = classify_block_device("/dev/mmcblk0p1", sys_block_root=sys_block)
            self.assertEqual(media_sd, "microsd")
            self.assertFalse(rot_sd)

    def test_quota_clamping_min_and_max(self) -> None:
        drive = DriveInfo(
            path="/home/deck/.local/share/steam-quick-resume/snapshots",
            mountpoint="/home",
            device="/dev/nvme0n1p8",
            media_type="nvme",
            is_microsd=False,
            is_rotational=False,
            total_bytes=500 * GIB,
            free_bytes=100 * GIB,
            min_quota_bytes=MIN_QUOTA_BYTES,
            max_quota_bytes=90 * GIB,
            recommended_for_snapshots=True,
        )
        # Below minimum clamps up to 4 GiB
        self.assertEqual(clamp_quota_bytes(1 * GIB, drive), MIN_QUOTA_BYTES)
        # Within range stays exact
        self.assertEqual(clamp_quota_bytes(32 * GIB, drive), 32 * GIB)
        # Above maximum clamps down to 90 GiB
        self.assertEqual(clamp_quota_bytes(250 * GIB, drive), 90 * GIB)

    def test_streaming_zstd_and_lz4_roundtrip(self) -> None:
        for codec in ("zstd-1", "lz4"):
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                src = root / "images"
                src.mkdir()
                # Create a 2 MiB semi-compressible fake pages-1.img
                payload = (b"VULKAN_VRAM_PAGE_0123456789ABCDEF" * 1024 + b"\x00" * 32768) * 32
                (src / "pages-1.img").write_bytes(payload)
                (src / "core-100.img").write_bytes(b"CRIU_CORE_HEADER_DATA")

                archive = root / f"checkpoint.{codec}"
                raw_bytes, comp_bytes, comp_ms = compress_images_dir(src, archive, codec=codec)
                self.assertEqual(raw_bytes, len(payload) + len(b"CRIU_CORE_HEADER_DATA"))
                self.assertLess(comp_bytes, raw_bytes)
                self.assertGreaterEqual(comp_ms, 0.0)

                dst = root / "restored"
                decomp_ms = decompress_images_archive(archive, dst, codec=codec)
                self.assertGreaterEqual(decomp_ms, 0.0)
                self.assertEqual((dst / "pages-1.img").read_bytes(), payload)
                self.assertEqual((dst / "core-100.img").read_bytes(), b"CRIU_CORE_HEADER_DATA")

    def test_snapshot_store_compress_quota_eviction_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store_dir = Path(tmpdir) / "snapshots"
            store = SnapshotStore(store_dir, max_quota_bytes=100_000)

            s1 = store.register_slot("slot_old", "100", "Old Game", 1001, size_bytes=60_000)
            time.sleep(0.02)
            s2 = store.register_slot("slot_new", "200", "New Game", 1002, size_bytes=60_000)
            self.assertEqual(len(store.list_slots()), 2)

            evicted = store.enforce_quota(incoming_bytes=0, protect_slot_id=s2.slot_id)
            self.assertEqual(evicted, [s1.slot_id])
            self.assertEqual([s.slot_id for s in store.list_slots()], [s2.slot_id])

            cfg = store.update_config(compression="lz4", developer_options_enabled=True)
            self.assertEqual(cfg.compression, "lz4")
            self.assertTrue(cfg.developer_options_enabled)

            reloaded = SnapshotStore(store_dir)
            self.assertEqual(reloaded.config.compression, "lz4")
            self.assertTrue(reloaded.config.developer_options_enabled)

    def test_orchestrator_blocks_anticheat_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            game_dir = root / "mp_game"
            (game_dir / "EasyAntiCheat").mkdir(parents=True)
            (game_dir / "EasyAntiCheat" / "EasyAntiCheat_EOS.exe").write_text("", encoding="utf-8")

            store = SnapshotStore(root / "snapshots")
            orch = QuickResumeOrchestrator(store=store)
            res = orch.suspend_game(pid=99999, app_id="77777", title="AntiCheat Game", game_dir=game_dir)
            self.assertFalse(res.ok)
            self.assertIsNotNone(res.guardrail)
            assert res.guardrail is not None
            self.assertFalse(res.guardrail.allowed)
            self.assertEqual(store.list_slots(), [])


if __name__ == "__main__":
    unittest.main()
