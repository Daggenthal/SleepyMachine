"""Unit tests for the mandatory Anti-Cheat Safety Guardrail."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon" / "src"))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard  # noqa: E402


class TestAntiCheatGuard(unittest.TestCase):
    def test_allows_clean_singleplayer_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            game_dir = Path(tmpdir)
            (game_dir / "game.exe").write_text("", encoding="utf-8")
            (game_dir / "data").mkdir()
            (game_dir / "data" / "textures.pak").write_text("", encoding="utf-8")

            guard = AntiCheatGuard()
            verdict = guard.evaluate(game_dir=game_dir, app_id="12345")
            self.assertTrue(verdict.allowed)
            self.assertEqual(verdict.matched_signatures, [])

    def test_blocks_easyanticheat_and_battleye_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            game_dir = Path(tmpdir)
            (game_dir / "EasyAntiCheat").mkdir()
            (game_dir / "EasyAntiCheat" / "EasyAntiCheat_EOS.exe").write_text("", encoding="utf-8")
            (game_dir / "BEService_x64.exe").write_text("", encoding="utf-8")

            guard = AntiCheatGuard()
            verdict = guard.evaluate(game_dir=game_dir)
            self.assertFalse(verdict.allowed)
            self.assertTrue(any("EasyAntiCheat" in s for s in verdict.matched_signatures))
            self.assertTrue(any("BattlEye" in s for s in verdict.matched_signatures))

    def test_blocks_awacy_flagged_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "games.json"
            db_path.write_text(
                json.dumps(
                    [
                        {
                            "name": "Example Online Shooter",
                            "status": "Supported",
                            "anticheats": ["Easy Anti-Cheat"],
                            "storeIds": {"steam": "999999"},
                        }
                    ]
                ),
                encoding="utf-8",
            )
            guard = AntiCheatGuard(awacy_db_path=db_path)
            verdict = guard.evaluate(app_id="999999")
            self.assertFalse(verdict.allowed)
            self.assertIn("AreWeAntiCheatYet", verdict.reason)

    def test_blocklist_overrides_allowlist(self) -> None:
        guard = AntiCheatGuard(
            blocklist_app_ids=["555"],
            allowlist_app_ids=["555"],
        )
        verdict = guard.evaluate(app_id="555")
        self.assertFalse(verdict.allowed)


if __name__ == "__main__":
    unittest.main()
