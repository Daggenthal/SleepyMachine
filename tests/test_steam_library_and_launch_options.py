"""Unit tests for Steam library discovery, Anti-Cheat filtering, and safe Launch Options management."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daemon" / "src"))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard  # noqa: E402
from quick_resume_daemon.steam_library import (  # noqa: E402
    LaunchOptionsManager,
    SteamLibraryScanner,
    compose_launch_options,
    has_sleepymachine_wrapper,
    parse_vdf,
    strip_sleepymachine_wrapper,
    vdf_get_ci,
)


def _load_plugin_class():
    spec = importlib.util.spec_from_file_location("decky_plugin_main_test_lib", ROOT / "decky_plugin" / "main.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin


class TestVdfParser(unittest.TestCase):
    def test_parses_libraryfolders_and_escaped_localconfig(self) -> None:
        vdf = r'''
        // Sample Valve localconfig
        "UserLocalConfigStore"
        {
            "Software"
            {
                "Valve"
                {
                    "Steam"
                    {
                        "apps"
                        {
                            "413150"
                            {
                                "LaunchOptions" "WINEDLLOVERRIDES=\"dinput8=n,b\" MANGOHUD=1 %command% -dx11"
                            }
                        }
                    }
                }
            }
        }
        '''
        parsed = parse_vdf(vdf)
        opts = vdf_get_ci(parsed, "userlocalconfigstore", "software", "valve", "steam", "apps", "413150", "launchoptions")
        self.assertEqual(opts, 'WINEDLLOVERRIDES="dinput8=n,b" MANGOHUD=1 %command% -dx11')


class TestLaunchOptionCompositionAndRemoval(unittest.TestCase):
    WRAP = "/home/deck/Documents/VMTest/scripts/sleepymachine-wrap"

    def test_empty_launch_options_roundtrip(self) -> None:
        before, after = compose_launch_options("", self.WRAP)
        self.assertEqual(before, "")
        self.assertEqual(after, f"{self.WRAP} %command%")
        self.assertTrue(has_sleepymachine_wrapper(after))

        restored = strip_sleepymachine_wrapper(after, saved_before=before, saved_after=after)
        self.assertEqual(restored, "")
        self.assertFalse(has_sleepymachine_wrapper(restored))

    def test_bare_game_args_without_command_token(self) -> None:
        before, after = compose_launch_options("-dx11 -novid", self.WRAP)
        self.assertEqual(before, "-dx11 -novid")
        self.assertEqual(after, f"{self.WRAP} %command% -dx11 -novid")

        restored = strip_sleepymachine_wrapper(after, saved_before=before, saved_after=after)
        self.assertEqual(restored, "-dx11 -novid")

    def test_env_vars_and_other_wrappers_with_command_token(self) -> None:
        orig = 'MANGOHUD=1 WINEDLLOVERRIDES="dinput8=n,b" gamemoderun %command% -dx12 --fullscreen'
        before, after = compose_launch_options(orig, self.WRAP)
        self.assertEqual(before, orig)
        self.assertEqual(
            after,
            f'MANGOHUD=1 WINEDLLOVERRIDES="dinput8=n,b" gamemoderun {self.WRAP} %command% -dx12 --fullscreen',
        )

        restored = strip_sleepymachine_wrapper(after, saved_before=before, saved_after=after)
        self.assertEqual(restored, orig)

    def test_never_double_wraps_existing_wrapper(self) -> None:
        manual = f"MANGOHUD=1 {self.WRAP} %command% -vulkan"
        before, after = compose_launch_options(manual, self.WRAP)
        self.assertEqual(before, "MANGOHUD=1 %command% -vulkan")
        self.assertEqual(after, f"MANGOHUD=1 {self.WRAP} %command% -vulkan")
        self.assertEqual(after.count("sleepymachine-wrap"), 1)

    def test_diff_aware_removal_preserves_post_enable_user_edits(self) -> None:
        before, after = compose_launch_options("-dx11", self.WRAP)
        self.assertEqual(after, f"{self.WRAP} %command% -dx11")

        # User later adds MANGOHUD=1 and -novid in Steam Properties while SleepyMachine is enabled
        edited = f"MANGOHUD=1 {self.WRAP} %command% -dx11 -novid"
        restored = strip_sleepymachine_wrapper(edited, saved_before=before, saved_after=after)
        self.assertEqual(restored, "MANGOHUD=1 %command% -dx11 -novid")

        # User only adds another trailing arg without prefix
        edited_trailing = f"{self.WRAP} %command% -dx11 -novid"
        restored_trailing = strip_sleepymachine_wrapper(
            edited_trailing, saved_before=before, saved_after=after
        )
        self.assertEqual(restored_trailing, "-dx11 -novid")

    def test_wrapper_path_with_spaces_is_quoted_and_stripped_cleanly(self) -> None:
        spaced_wrap = "/home/deck/My Scripts/sleepymachine-wrap"
        before, after = compose_launch_options("PROTON_LOG=1 %command%", spaced_wrap)
        self.assertEqual(before, "PROTON_LOG=1 %command%")
        self.assertIn("'/home/deck/My Scripts/sleepymachine-wrap' %command%", after)
        self.assertTrue(has_sleepymachine_wrapper(after))

        restored = strip_sleepymachine_wrapper(after, saved_before=before, saved_after=after)
        self.assertEqual(restored, "PROTON_LOG=1 %command%")


class TestSteamLibraryAndDeckyRPCs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.steam_root = self.root / ".local" / "share" / "Steam"
        self.second_lib = self.root / "MicroSDLibrary"

        # Create libraryfolders.vdf pointing to primary + secondary library
        (self.steam_root / "steamapps" / "common").mkdir(parents=True)
        (self.second_lib / "steamapps" / "common").mkdir(parents=True)
        (self.steam_root / "userdata" / "123456" / "config").mkdir(parents=True)

        (self.steam_root / "steamapps" / "libraryfolders.vdf").write_text(
            f'''"libraryfolders"
{{
    "0"
    {{
        "path" "{self.steam_root}"
    }}
    "1"
    {{
        "path" "{self.second_lib}"
    }}
}}
''',
            encoding="utf-8",
        )

        # 1. Clean single-player game with existing custom launch options
        (self.steam_root / "steamapps" / "common" / "Stardew Valley").mkdir()
        (self.steam_root / "steamapps" / "common" / "Stardew Valley" / "StardewValley").write_text("", encoding="utf-8")
        (self.steam_root / "steamapps" / "appmanifest_413150.acf").write_text(
            '''"AppState"
{
    "appid" "413150"
    "name" "Stardew Valley"
    "installdir" "Stardew Valley"
    "SizeOnDisk" "650000000"
    "LastPlayed" "1700000100"
}
''',
            encoding="utf-8",
        )

        # 2. EAC game detected via files on disk
        eac_dir = self.second_lib / "steamapps" / "common" / "ProtectedShooter"
        (eac_dir / "EasyAntiCheat").mkdir(parents=True)
        (eac_dir / "EasyAntiCheat" / "EasyAntiCheat_EOS.exe").write_text("", encoding="utf-8")
        (self.second_lib / "steamapps" / "appmanifest_999111.acf").write_text(
            '''"AppState"
{
    "appid" "999111"
    "name" "Protected Shooter"
    "installdir" "ProtectedShooter"
    "SizeOnDisk" "5000000000"
    "LastPlayed" "1700000200"
}
''',
            encoding="utf-8",
        )

        # 3. Built-in VAC DB game (Counter-Strike 2, even with empty dir)
        (self.steam_root / "steamapps" / "common" / "Counter-Strike Global Offensive").mkdir()
        (self.steam_root / "steamapps" / "appmanifest_730.acf").write_text(
            '''"AppState"
{
    "appid" "730"
    "name" "Counter-Strike 2"
    "installdir" "Counter-Strike Global Offensive"
    "SizeOnDisk" "35000000000"
    "LastPlayed" "1700000300"
}
''',
            encoding="utf-8",
        )

        # 4. Steam Proton / Runtime tool (must be filtered out)
        (self.steam_root / "steamapps" / "common" / "Proton - Experimental").mkdir()
        (self.steam_root / "steamapps" / "appmanifest_1493710.acf").write_text(
            '''"AppState"
{
    "appid" "1493710"
    "name" "Proton Experimental"
    "installdir" "Proton - Experimental"
    "SizeOnDisk" "1000000000"
}
''',
            encoding="utf-8",
        )

        # localconfig.vdf with existing custom launch options on Stardew Valley
        (self.steam_root / "userdata" / "123456" / "config" / "localconfig.vdf").write_text(
            '''"UserLocalConfigStore"
{
    "Software"
    {
        "Valve"
        {
            "Steam"
            {
                "apps"
                {
                    "413150"
                    {
                        "LaunchOptions" "MANGOHUD=1 %command% --windowed"
                    }
                }
            }
        }
    }
}
''',
            encoding="utf-8",
        )

        self._old_env = {
            k: os.environ.get(k)
            for k in ("STEAM_QUICK_RESUME_STORE", "DECKY_USER_HOME", "STEAM_QUICK_RESUME_STEAM_ROOT")
        }
        os.environ["STEAM_QUICK_RESUME_STORE"] = str(self.root / "store" / "snapshots")
        os.environ["DECKY_USER_HOME"] = str(self.root)
        os.environ["STEAM_QUICK_RESUME_STEAM_ROOT"] = str(self.steam_root)

        PluginCls = _load_plugin_class()
        self.plugin = PluginCls()

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_scanner_classifies_supported_vs_anticheat_and_filters_tools(self) -> None:
        res = asyncio.run(self.plugin.get_installed_games(force_rescan=True))
        games_by_id = {g["app_id"]: g for g in res["games"]}

        # Proton Experimental must be excluded
        self.assertNotIn("1493710", games_by_id)
        self.assertEqual(res["counts"]["total"], 3)
        self.assertEqual(res["counts"]["supported"], 1)
        self.assertEqual(res["counts"]["unsupported"], 2)
        self.assertEqual(res["counts"]["enabled"], 0)

        # Stardew Valley is supported & preserves existing custom options metadata
        stardew = games_by_id["413150"]
        self.assertTrue(stardew["supported"])
        self.assertEqual(stardew["support_status"], "supported")
        self.assertEqual(stardew["current_launch_options"], "MANGOHUD=1 %command% --windowed")
        self.assertTrue(stardew["has_custom_options"])

        # EAC game & CS2 (VAC) are blocked
        eac_game = games_by_id["999111"]
        self.assertFalse(eac_game["supported"])
        self.assertEqual(eac_game["support_status"], "unsupported_anticheat")
        self.assertIn("EasyAntiCheat", eac_game["anticheat_vendors"])

        cs2 = games_by_id["730"]
        self.assertFalse(cs2["supported"])
        self.assertIn("Valve Anti-Cheat (VAC)", cs2["anticheat_vendors"])

    def test_enable_disable_preserves_custom_options_and_saves_before_after_ledger(self) -> None:
        orig_opts = "MANGOHUD=1 %command% --windowed"

        # 1. Enable Stardew Valley -> merges wrapper right before %command%
        en = asyncio.run(self.plugin.prepare_enable_game("413150", orig_opts, "Stardew Valley"))
        self.assertTrue(en["ok"])
        self.assertEqual(en["before_launch_options"], orig_opts)
        self.assertIn("sleepymachine-wrap %command% --windowed", en["after_launch_options"])
        self.assertTrue(en["after_launch_options"].startswith("MANGOHUD=1 "))

        # Ledger persisted on disk
        ledger = asyncio.run(self.plugin.get_launch_options_ledger())
        self.assertIn("413150", ledger["records"])
        self.assertEqual(ledger["records"]["413150"]["before_launch_options"], orig_opts)
        self.assertEqual(ledger["records"]["413150"]["after_launch_options"], en["after_launch_options"])
        self.assertTrue(ledger["records"]["413150"]["enabled"])

        # Dashboard reflects enabled count
        dash = asyncio.run(self.plugin.get_dashboard())
        self.assertEqual(dash["managed_games_summary"]["enabled_count"], 1)

        # 2. Disable Stardew Valley -> restores exact original custom options
        dis = asyncio.run(
            self.plugin.prepare_disable_game("413150", en["after_launch_options"], "Stardew Valley")
        )
        self.assertTrue(dis["ok"])
        self.assertEqual(dis["restored_launch_options"], orig_opts)
        self.assertFalse(dis["enabled"])

        # 3. Rollback restores prior enabled state if SteamClient failed
        ok_rb = asyncio.run(self.plugin.rollback_launch_record("413150", dis["previous_record"]))
        self.assertTrue(ok_rb)
        ledger2 = asyncio.run(self.plugin.get_launch_options_ledger())
        self.assertTrue(ledger2["records"]["413150"]["enabled"])

    def test_anticheat_game_hard_blocked_from_enabling_but_can_strip_manual_wrapper(self) -> None:
        # Attempting to enable EAC or VAC title MUST fail
        en_eac = asyncio.run(self.plugin.prepare_enable_game("999111", "", "Protected Shooter"))
        self.assertFalse(en_eac["ok"])
        self.assertTrue(en_eac["blocked_anticheat"])

        en_cs2 = asyncio.run(self.plugin.prepare_enable_game("730", "-novid", "Counter-Strike 2"))
        self.assertFalse(en_cs2["ok"])
        self.assertTrue(en_cs2["blocked_anticheat"])

        # If user manually put our wrapper on an anti-cheat game, prepare_disable_game safely strips it!
        manual = "/home/deck/Documents/VMTest/scripts/sleepymachine-wrap %command% -novid"
        dis_cs2 = asyncio.run(self.plugin.prepare_disable_game("730", manual, "Counter-Strike 2"))
        self.assertTrue(dis_cs2["ok"])
        self.assertEqual(dis_cs2["restored_launch_options"], "-novid")


if __name__ == "__main__":
    unittest.main()
