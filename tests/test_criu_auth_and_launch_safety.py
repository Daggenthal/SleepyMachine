"""Unit tests for CRIU helper sudoers sync, passwordless ping check, and launch reliability."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daemon" / "src"))

from quick_resume_daemon.criu_session import PrivilegedCriuRunner  # noqa: E402
from quick_resume_daemon.steam_library import (  # noqa: E402
    extract_wrapper_path,
    is_wrapper_path_stale,
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCriuHelperAuth(unittest.TestCase):
    def test_is_available_uses_sudo_ping_not_list(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-runner-") as td:
            helper = Path(td) / "sqr_criu_helper.sh"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)
            runner = PrivilegedCriuRunner(helper_path=helper)

            with mock.patch("os.geteuid", return_value=1000):
                with mock.patch("subprocess.run") as mrun:
                    mrun.return_value = subprocess.CompletedProcess(
                        args=[], returncode=1, stdout="", stderr="sudo: a password is required\n"
                    )
                    ok, err = runner.check_availability()
                    self.assertFalse(ok)
                    self.assertIn("password is required", err)
                    called_cmd = mrun.call_args[0][0]
                    self.assertEqual(called_cmd, ["sudo", "-n", str(helper.resolve()), "ping"])

                with mock.patch("subprocess.run") as mrun:
                    mrun.return_value = subprocess.CompletedProcess(
                        args=[], returncode=0, stdout='{"ok": true, "euid": 0}\n', stderr=""
                    )
                    self.assertTrue(runner.is_available())

    def test_helper_ping_subcommand_reports_non_root_cleanly(self) -> None:
        res = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sqr_criu_helper.py"), "ping"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        data = json.loads(res.stdout.strip().splitlines()[-1])
        if os.geteuid() == 0:
            self.assertEqual(res.returncode, 0)
            self.assertTrue(data["ok"])
        else:
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(data["ok"])

    def test_decky_ensure_criu_helper_sudoers_syncs_and_is_idempotent(self) -> None:
        decky_main = _load_module("decky_main_sudoers_test", ROOT / "decky_plugin" / "main.py")
        with tempfile.TemporaryDirectory(prefix="sqr-ut-sudoers-") as td:
            td_p = Path(td)
            repo = td_p / "SleepyMachine"
            (repo / "scripts").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            helper = repo / "scripts" / "sqr_criu_helper.sh"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)
            cycle = repo / "tests" / "run_criu_cycle.sh"
            cycle.write_text("#!/bin/sh\n", encoding="utf-8")
            cycle.chmod(0o755)

            sudoers_file = td_p / "sudoers.d" / "z-sqr-test"
            sudoers_file.parent.mkdir(parents=True)
            # Pre-populate with stale VMTest path
            sudoers_file.write_text(
                "deck ALL=(root) NOPASSWD: /home/deck/Documents/VMTest/scripts/sqr_criu_helper.sh\n",
                encoding="utf-8",
            )

            res1 = decky_main.ensure_criu_helper_sudoers(
                helper_path=helper,
                user_home=td_p,
                sudoers_path=sudoers_file,
                validate_visudo=False,
                require_root=False,
            )
            self.assertTrue(res1["ok"], res1)
            self.assertTrue(res1["updated"])
            content = sudoers_file.read_text(encoding="utf-8")
            self.assertIn(f"NOPASSWD: {helper.resolve()}", content)
            self.assertIn(f"NOPASSWD: {cycle.resolve()}", content)
            self.assertNotIn("VMTest", content)
            self.assertEqual(sudoers_file.stat().st_mode & 0o777, 0o440)

            # Second call is a no-op
            res2 = decky_main.ensure_criu_helper_sudoers(
                helper_path=helper,
                user_home=td_p,
                sudoers_path=sudoers_file,
                validate_visudo=False,
                require_root=False,
            )
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["updated"])

            # Refuses world-writable helper
            helper.chmod(0o777)
            res3 = decky_main.ensure_criu_helper_sudoers(
                helper_path=helper,
                user_home=td_p,
                sudoers_path=sudoers_file,
                validate_visudo=False,
                require_root=False,
            )
            self.assertFalse(res3["ok"])
            self.assertIn("world-writable", res3["error"])


class TestProtonSetupAndWrapperSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.wrap = _load_module("sleepymachine_wrap_test", ROOT / "scripts" / "sleepymachine_wrap.py")

    def test_needs_direct_proton_setup_detects_missing_prefix_version_mismatch_and_installers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-proton-") as td:
            td_p = Path(td)
            proton = td_p / "Proton 11.0" / "proton"
            proton.parent.mkdir(parents=True)
            proton.write_text('#!/usr/bin/env python3\nCURRENT_PREFIX_VERSION="11.0-100"\n', encoding="utf-8")
            compat = td_p / "compatdata" / "4570720"
            compat.mkdir(parents=True)

            game_cmd = ["reaper", "--", str(proton), "waitforexitandrun", "/games/DSA.exe"]
            env = {"STEAM_COMPAT_DATA_PATH": str(compat)}

            # 1. Missing pfx/system.reg -> pass through for first-run creation
            r_missing = self.wrap._needs_direct_proton_setup(game_cmd, env)
            self.assertIsNotNone(r_missing)
            self.assertIn("not initialized", r_missing)

            # 2. Prefix exists, version file missing/old -> pass through for upgrade
            (compat / "pfx").mkdir()
            (compat / "pfx" / "system.reg").write_text("WINE REGISTRY", encoding="utf-8")
            (compat / "version").write_text("10.0-1\n", encoding="utf-8")
            r_upgrade = self.wrap._needs_direct_proton_setup(game_cmd, env)
            self.assertIsNotNone(r_upgrade)
            self.assertIn("version upgrade", r_upgrade)

            # 3. Prefix initialized & version matches -> ready for CRIU!
            (compat / "version").write_text("11.0-100\n", encoding="utf-8")
            self.assertIsNone(self.wrap._needs_direct_proton_setup(game_cmd, env))

            # 4. Installscript / runinprefix still pass through even with healthy prefix
            inst_cmd = ["reaper", "--", str(proton), "waitforexitandrun", "C:\\iscriptevaluator.exe"]
            self.assertIsNotNone(self.wrap._needs_direct_proton_setup(inst_cmd, env))

            verb_cmd = ["reaper", "--", str(proton), "runinprefix", "foo.exe"]
            self.assertIsNotNone(self.wrap._needs_direct_proton_setup(verb_cmd, env))

            # 5. SQR_FORCE_UNWRAP=1 overrides
            self.assertIsNone(
                self.wrap._needs_direct_proton_setup(inst_cmd, {**env, "SQR_FORCE_UNWRAP": "1"})
            )

    def test_write_json_atomic_leaves_no_temp_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-atomic-") as td:
            target = Path(td) / "ready.json"
            self.wrap._write_json_atomic(target, {"ok": True, "pid": 42})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True, "pid": 42})
            self.assertEqual(list(Path(td).iterdir()), [target])

    def test_stale_wrapper_path_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-stale-") as td:
            active = Path(td) / "SleepyMachine" / "scripts" / "sleepymachine-wrap"
            active.parent.mkdir(parents=True)
            active.write_text("#!/bin/sh\n", encoding="utf-8")

            stale_opts = "/home/deck/Documents/VMTest/scripts/sleepymachine-wrap %command%"
            self.assertEqual(
                extract_wrapper_path(stale_opts),
                "/home/deck/Documents/VMTest/scripts/sleepymachine-wrap",
            )
            self.assertTrue(is_wrapper_path_stale(stale_opts, str(active)))

            active_opts = f'MANGOHUD=1 "{active}" %command% -dx12'
            self.assertEqual(extract_wrapper_path(active_opts), str(active))
            self.assertFalse(is_wrapper_path_stale(active_opts, str(active)))


if __name__ == "__main__":
    unittest.main()
