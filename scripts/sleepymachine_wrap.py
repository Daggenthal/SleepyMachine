#!/usr/bin/env python3
"""SleepyMachine Steam Launch Wrapper (`sleepymachine-wrap %command%`).

Put this in ANY Steam game's Launch Options (Native Linux OR Proton!):
    /home/deck/Documents/VMTest/scripts/sleepymachine-wrap %command%

What it does:
  1. Preserves Steam's full launch environment: Steam Overlay (`gameoverlayrenderer.so`),
     Steam Input, Steam Game Recording, and Proton / Steam Linux Runtime!
  2. Checks the mandatory Anti-Cheat Guardrail first — if a game uses EAC/BattlEye/etc.,
     execs `%command%` completely untouched so accounts stay 100% safe.
  3. Spawns a detached SleepyMachine session host (`GameProxyBundle` + `SteamIpcProxy` +
     isolated PID+mount namespace + `VK_LAYER_STEAM_QUICK_RESUME`) and exposes a local
     session control socket at `/tmp/sleepymachine-sessions/*.sock` so both the
     SleepyMachine Desktop Tester and Decky Loader QAM plugin auto-detect it as
     `[CRIU READY ★]`!
  4. Waits briefly until `SteamIpcProxy` registers its ephemeral host sentinel PID with
     Steam, then exits 0 so Steam tracks ONLY the sentinel PID — meaning Steam cleanly
     flips to "Not Playing" on Suspend, "Playing" on Resume, and closes cleanly on Stop!
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
DAEMON_SRC = REPO_ROOT / "daemon" / "src"
LAYER_BUILD = REPO_ROOT / "vk_layer" / "build"
sys.path.insert(0, str(DAEMON_SRC))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard  # noqa: E402
from quick_resume_daemon.criu_session import CriuGameSession, PrivilegedCriuRunner  # noqa: E402
from quick_resume_daemon.session_server import CriuSessionServer, SESSION_SOCK_DIR  # noqa: E402
from quick_resume_daemon.snapshot_store import SnapshotStore  # noqa: E402

# Native OpenGL games that benefit from automatic Mesa Zink routing when launched via Steam
_AUTO_ZINK_APPIDS = {"413150"}  # Stardew Valley


def _exec_untouched(cmd: List[str]) -> int:
    os.execvp(cmd[0], cmd)
    return 127


def _serve_session(spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    try:
        spec_path.unlink(missing_ok=True)
    except OSError:
        pass

    cmd: List[str] = list(spec["cmd"])
    cwd = Path(spec["cwd"])
    title = str(spec["title"])
    app_id = str(spec["app_id"])
    use_zink = bool(spec.get("use_zink", False))
    ready_file = Path(spec["ready_file"])
    extra_env: Dict[str, str] = dict(spec.get("env", {}))

    store_dir = Path(
        os.environ.get(
            "STEAM_QUICK_RESUME_STORE",
            str(Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"),
        )
    )
    store = SnapshotStore(store_dir)
    sess_dir = Path(f"/tmp/sleepymachine-sess-{app_id}-{os.getpid()}")
    log_path = sess_dir / "wrapper.log"
    sess_dir.mkdir(parents=True, exist_ok=True)

    def _log(msg: str) -> None:
        with log_path.open("a", encoding="utf-8") as lf:
            lf.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")

    session = CriuGameSession(
        title=title,
        app_id=app_id,
        cwd=cwd,
        session_dir=sess_dir,
        runner=PrivilegedCriuRunner(),
        layer_build_dir=LAYER_BUILD,
        log_fn=_log,
    )

    try:
        # Preserve Steam's launch env (Steam Overlay LD_PRELOAD, Steam Input, Proton, etc.)
        # while allowing CriuGameSession to override proxies + prepend libsqr_steam_shim.so
        for k, v in extra_env.items():
            os.environ[k] = v

        session.launch(cmd=cmd, use_zink=use_zink, wait_ipc_timeout=35.0)

        # Wait up to 6s for SteamIpcProxy to register the sentinel PID with Steam
        deadline = time.monotonic() + 6.0
        while session.steam_proxy.sentinel_pid == 0 and time.monotonic() < deadline:
            time.sleep(0.1)

        server = CriuSessionServer(session=session, store=store, sock_dir=SESSION_SOCK_DIR)
        ready_file.write_text(
            json.dumps(
                {
                    "ok": True,
                    "pid": session.pid,
                    "sentinel_pid": session.steam_proxy.sentinel_pid,
                    "sock_path": str(server.sock_path),
                }
            ),
            encoding="utf-8",
        )
        server.serve_forever()
        return 0
    except Exception as exc:
        _log(f"ERROR: {exc}")
        try:
            ready_file.write_text(json.dumps({"ok": False, "error": str(exc)}), encoding="utf-8")
        except OSError:
            pass
        session.terminate()
        return 1


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--serve-session":
        return _serve_session(Path(sys.argv[2]))

    cmd = sys.argv[1:]
    if not cmd:
        print("Usage: sleepymachine-wrap %command%", file=sys.stderr)
        return 2

    cwd = Path.cwd()
    app_id = os.environ.get("SteamAppId") or os.environ.get("SteamGameId") or "0"
    install_dir = Path(os.environ.get("STEAM_COMPAT_INSTALL_PATH") or str(cwd))
    title = install_dir.name if install_dir.name and str(install_dir) != "/" else Path(cmd[0]).name

    # 1. Mandatory Anti-Cheat Guardrail — never hook protected multiplayer titles
    guard = AntiCheatGuard()
    verdict = guard.evaluate(
        game_dir=install_dir if install_dir.exists() else None,
        app_id=app_id if app_id != "0" else None,
        cmdline=" ".join(cmd),
    )
    if not verdict.allowed:
        return _exec_untouched(cmd)

    # 2. If Full CRIU helper isn't authorized yet, fall back to GPU-only layer injection
    runner = PrivilegedCriuRunner()
    if not runner.is_available():
        os.environ["VK_ADD_IMPLICIT_LAYER_PATH"] = str(LAYER_BUILD)
        os.environ["STEAM_QUICK_RESUME"] = "1"
        if os.environ.get("SQR_USE_ZINK") == "1" or app_id in _AUTO_ZINK_APPIDS:
            os.environ["__GLX_VENDOR_LIBRARY_NAME"] = "mesa"
            os.environ["MESA_LOADER_DRIVER_OVERRIDE"] = "zink"
        return _exec_untouched(cmd)

    # 3. Hand off to detached SleepyMachine session host so Steam Overlay/Proton/Input are preserved
    #    and Steam tracks only SteamIpcProxy's ephemeral sentinel PID!
    use_zink = os.environ.get("SQR_USE_ZINK") == "1" or (
        app_id in _AUTO_ZINK_APPIDS and os.environ.get("SQR_USE_ZINK") != "0"
    )
    ready_file = Path(tempfile.mktemp(prefix="sleepymachine-ready-", dir="/tmp"))
    spec_file = Path(tempfile.mktemp(prefix="sleepymachine-spec-", dir="/tmp"))
    spec_file.write_text(
        json.dumps(
            {
                "cmd": cmd,
                "cwd": str(cwd),
                "title": title,
                "app_id": app_id,
                "use_zink": use_zink,
                "ready_file": str(ready_file),
                "env": dict(os.environ),
            }
        ),
        encoding="utf-8",
    )
    os.chmod(spec_file, 0o600)

    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--serve-session", str(spec_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    # Wait until the session host has launched the game & registered the sentinel with Steam
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        if ready_file.is_file():
            try:
                info = json.loads(ready_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                info = {}
            try:
                ready_file.unlink(missing_ok=True)
            except OSError:
                pass
            if info.get("ok"):
                return 0
            # If CRIU session failed for any reason, transparently fall back to running directly!
            return _exec_untouched(cmd)
        time.sleep(0.1)

    try:
        ready_file.unlink(missing_ok=True)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
