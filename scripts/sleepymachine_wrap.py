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
from quick_resume_daemon.health_guard import (  # noqa: E402
    check_same_app_conflict,
    check_thermal_and_fan_health,
    find_running_steam_games,
    get_persistent_log_dir,
    prune_old_logs,
)
from quick_resume_daemon.session_server import (  # noqa: E402
    CriuSessionServer,
    RemoteCriuSessionClient,
    SESSION_SOCK_DIR,
    discover_remote_sessions,
)
from quick_resume_daemon.snapshot_store import SnapshotStore  # noqa: E402

# Native OpenGL games that benefit from automatic Mesa Zink routing when launched via Steam
_AUTO_ZINK_APPIDS = {"413150"}  # Stardew Valley


def _unwrap_for_criu(cmd: List[str]) -> tuple[List[str], bool]:
    """Strip Steam's reaper / steam-launch-wrapper / pressure-vessel (srt-bwrap) for CRIU.

    CRIU cannot checkpoint a nested unprivileged user namespace (`srt-bwrap`), and
    `reaper` / `steam-launch-wrapper` only duplicate lifecycle supervision that
    `sleepymachine-wrap` + `SteamIpcProxy` already handle cleanly. Steam's full
    environment (`LD_PRELOAD` Steam Overlay, Steam Input, Steam Game Recording,
    `STEAM_COMPAT_*`) is preserved intact.
    """
    if os.environ.get("SQR_KEEP_BWRAP") == "1":
        return list(cmd), any(Path(a).name == "proton" for a in cmd)

    # Proton: jump straight to `<Proton>/proton waitforexitandrun <game.exe> ...`
    for idx, arg in enumerate(cmd):
        if Path(arg).name == "proton" and Path(arg).is_file():
            return list(cmd[idx:]), True

    # Native Linux: strip leading `reaper ... --` and `steam-launch-wrapper --` wrappers
    # (and `SteamLinuxRuntime*/_v2-entry-point ... --` if present)
    out = list(cmd)
    for _ in range(4):
        if not out:
            break
        head = Path(out[0]).name
        if head in ("reaper", "steam-launch-wrapper", "_v2-entry-point", "run") and "--" in out:
            sep = out.index("--")
            if sep + 1 < len(out):
                out = out[sep + 1 :]
                continue
        break
    return out, False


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
    plog_dir = get_persistent_log_dir()
    persistent_log_path = plog_dir / f"session-{app_id}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
    prune_old_logs(plog_dir, keep_latest=30)

    def _log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        for lp in (log_path, persistent_log_path):
            try:
                with lp.open("a", encoding="utf-8") as lf:
                    lf.write(line)
                    lf.flush()
            except OSError:
                pass

    # Pre-flight thermal/fan health check recorded into persistent log
    tf = check_thermal_and_fan_health()
    _log(
        f"Session host starting for {title} (AppID {app_id}) | "
        f"fan={tf.fan_control_detail} cpu={tf.cpu_temp_c}C gpu={tf.gpu_jxn_temp_c}C"
    )
    for w in tf.warnings:
        _log(f"HEALTH WARNING: {w}")

    # Preserve Steam's launch env (DISPLAY, WAYLAND_DISPLAY, GAMESCOPE_WAYLAND_DISPLAY,
    # XAUTHORITY, Steam Overlay LD_PRELOAD, Steam Input, Proton, etc.) BEFORE constructing
    # CriuGameSession so GameProxyBundle binds to Steam's exact upstream display!
    for k, v in extra_env.items():
        os.environ[k] = v

    session = CriuGameSession(
        title=title,
        app_id=app_id,
        cwd=cwd,
        session_dir=sess_dir,
        runner=PrivilegedCriuRunner(),
        layer_build_dir=LAYER_BUILD,
        log_fn=_log,
    )
    session.persistent_log_path = persistent_log_path

    try:
        os.environ.setdefault("DXVK_LOG_LEVEL", "warn")
        os.environ.setdefault("DXVK_LOG_PATH", "none")
        if store.config.verbose_logging or store.config.live_logging:
            os.environ.setdefault("STEAM_QUICK_RESUME_LOG", "debug")
        if store.config.live_logging:
            os.environ["STEAM_QUICK_RESUME_LIVE_LOG"] = "1"
            os.environ.setdefault("VKD3D_DEBUG", "warn")
            _log("Live-logging mode ENABLED (STEAM_QUICK_RESUME_LIVE_LOG=1, STEAM_QUICK_RESUME_LOG=debug, VKD3D_DEBUG=warn)")
        if Path("/tmp/sqr-wine-debug").exists():
            os.environ["WINEDEBUG"] = "+err,+seh"

        # Disable Gamescope's optional XWayland-bypass WSI layer by default so Gaming Mode
        # renders cleanly via Gamescope XWayland DRI3 and never deadlocks inside
        # Gamescope WSI's `CreateXlibSurfaceKHR` (`xcb_get_property_reply`) during THAW!
        if os.environ.get("SQR_KEEP_GAMESCOPE_WSI") != "1":
            os.environ["DISABLE_GAMESCOPE_WSI"] = "1"
            os.environ.pop("ENABLE_GAMESCOPE_WSI", None)

        launch_cmd, is_proton = _unwrap_for_criu(cmd)
        if is_proton:
            # CRIU natively checkpoints fsync (futex/shm) & esync (eventfd), but Linux 6.14+
            # /dev/ntsync char devices do not yet have a CRIU kernel dump plugin.
            os.environ.setdefault("PROTON_NO_NTSYNC", "1")
            # Wine's ntdll opens anon_inode:[userfaultfd] for write-watch acceleration, which
            # CRIU cannot dump; returning EPERM via libsqr_steam_shim makes Wine fall back
            # cleanly to standard mprotect/SIGSEGV write-watches (100% CRIU-compatible).
            os.environ.setdefault("SQR_DISABLE_USERFAULTFD", "1")
            # Steam's Vulkan overlay layer disables its own IPC across PID namespaces and
            # crashes inside vkQueuePresentKHR when stacked below our layer on host Proton.
            os.environ.setdefault("DISABLE_VK_LAYER_VALVE_steam_overlay_1", "1")
            # Route any Wine helper (explorer.exe / xalia.exe) or OpenGL Windows game through
            # Mesa Zink -> Vulkan so ALL /dev/dri/renderD* fds & VMAs are tracked and closed
            # cleanly on FREEZE (DXVK/VKD3D-Proton already use Vulkan directly at zero cost).
            if os.environ.get("SQR_USE_ZINK") != "0":
                use_zink = True
            _log(
                f"Unwrapped Proton from pressure-vessel/srt-bwrap for CRIU "
                f"(PROTON_NO_NTSYNC=1, zink={use_zink}): {launch_cmd[0]}"
            )
        elif launch_cmd != cmd:
            _log(f"Stripped Steam launcher wrapper(s) for CRIU: {launch_cmd[0]}")

        session.launch(cmd=launch_cmd, use_zink=use_zink, wait_ipc_timeout=35.0)
        if store.config.live_logging:
            session.set_live_logging(True)

        # Wait up to 15s for SteamIpcProxy to register the sentinel PID with Steam
        # (Proton games take several seconds to boot wineserver + steam.exe + Game.exe)
        deadline = time.monotonic() + 15.0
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
        import traceback
        tb = traceback.format_exc()
        print(f"[sleepymachine-wrap] FATAL: {exc}\n{tb}", file=sys.stderr, flush=True)
        try:
            _log(f"ERROR: {exc}\n{tb}")
        except OSError:
            pass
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

    # 2b. Same-AppID Concurrency Guard & Automatic Seamless Quick Resume!
    #     If the user clicked "Play" in Steam for a game that is already SUSPENDED ON DISK
    #     under SleepyMachine, auto-resume it instead of launching a colliding second copy
    #     (which would clobber save files and deadlock Proton's wineserver lock)!
    sess_sock_path: Path | None = None
    if app_id != "0":
        existing_sessions = discover_remote_sessions(SESSION_SOCK_DIR)
        conflict = check_same_app_conflict(app_id=app_id, remote_sessions=existing_sessions)
        if conflict.running_sessions:
            # Already running under SleepyMachine — attach supervisor to the existing session
            sess_sock_path = Path(str(conflict.running_sessions[0]["sock_path"]))
        elif conflict.suspended_sessions and not conflict.has_running_conflict:
            susp_sock = Path(str(conflict.suspended_sessions[0]["sock_path"]))
            plog = get_persistent_log_dir() / f"wrap-{app_id}.log"

            def _wlog(msg: str) -> None:
                try:
                    with plog.open("a", encoding="utf-8") as lf:
                        lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
                except OSError:
                    pass

            _wlog(f"Steam Play detected existing SUSPENDED session {susp_sock.name} for AppID {app_id} — auto-resuming...")
            # Xbox Series X style Quick Switch: if another SleepyMachine-managed game is running,
            # automatically put it to sleep on disk BEFORE resuming this game!
            switch_failed = False
            try:
                store_dir = Path(
                    os.environ.get(
                        "STEAM_QUICK_RESUME_STORE",
                        str(Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"),
                    )
                )
                cfg = SnapshotStore(store_dir).config
                if cfg.auto_suspend_on_switch:
                    other = find_running_steam_games(remote_sessions=existing_sessions, exclude_app_id=app_id)
                    for other_sess in other.get("managed_running", []):
                        osock = Path(str(other_sess["sock_path"]))
                        _wlog(
                            f"Quick Switch: auto-suspending active game {other_sess.get('title')} "
                            f"(AppID {other_sess.get('app_id')}) before resuming AppID {app_id}..."
                        )
                        sres = RemoteCriuSessionClient(osock, timeout=120.0).suspend(codec=cfg.compression)
                        _wlog(f"Quick Switch auto-suspend result: ok={sres.get('ok')} msg={sres.get('message')}")
                        if not sres.get("ok"):
                            switch_failed = True
                            _wlog(
                                f"Quick Switch aborted: could not suspend {other_sess.get('title')} "
                                f"({sres.get('message')}). Leaving {app_id} safely suspended on disk."
                            )
                            break
            except Exception as exc:
                _wlog(f"Quick Switch pre-suspend warning: {exc}")

            if switch_failed:
                return 0

            try:
                rcli = RemoteCriuSessionClient(susp_sock, timeout=120.0)
                rres = rcli.resume()
                if rres.get("ok"):
                    _wlog(f"Auto-resume succeeded: {rres.get('message')}")
                    sess_sock_path = susp_sock
                else:
                    # Cleanly discard the failed suspended session so the fresh launch has no conflict
                    _wlog(
                        f"Auto-resume failed ({rres.get('message')}); discarding stale session and launching fresh."
                    )
                    try:
                        rcli.discard()
                    except OSError:
                        pass
            except OSError as exc:
                _wlog(f"Auto-resume IPC error: {exc}")

    # 3. Hand off to detached SleepyMachine session host so Steam Overlay/Proton/Input are preserved
    #    and Steam tracks only SteamIpcProxy's ephemeral sentinel PID!
    if sess_sock_path is None:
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

        # Spawn session host in its own independent `systemd --user` transient service so
        # Steam's `steam-runtime-supervisor` cgroup/subreaper NEVER kills X11Proxy / sessiond
        # when `sleepymachine-wrap` returns 0 after handoff!
        serve_cmd = [sys.executable, str(Path(__file__).resolve()), "--serve-session", str(spec_file)]
        unit_name = f"sleepymachine-{app_id}-{os.getpid()}"
        launched_via_systemd = False
        try:
            res_sd = subprocess.run(
                [
                    "systemd-run",
                    "--user",
                    "--quiet",
                    "--collect",
                    f"--unit={unit_name}",
                    "--description=SleepyMachine Quick Resume Session",
                    "--",
                    *serve_cmd,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
            )
            launched_via_systemd = res_sd.returncode == 0
        except (OSError, subprocess.SubprocessError):
            launched_via_systemd = False

        if not launched_via_systemd:
            subprocess.Popen(
                serve_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )

        # Wait until the session host has launched the game & opened its session control socket
        deadline = time.monotonic() + 55.0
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
                if info.get("ok") and info.get("sock_path"):
                    sess_sock_path = Path(info["sock_path"])
                    break
                # If CRIU session failed for any reason, transparently fall back to running directly!
                return _exec_untouched(cmd)
            time.sleep(0.1)

        try:
            ready_file.unlink(missing_ok=True)
        except OSError:
            pass

    if sess_sock_path is None:
        return 0

    # Stay alive while the game is RUNNING so `steam-runtime-supervisor` does NOT kill our
    # sentinel or game! Exit 0 cleanly the instant the game transitions to SUSPENDED (so Steam
    # immediately flips to "Not Playing" with 0 fake playtime!) or CLOSED!
    import signal as _sig

    stop_requested = False

    def _on_sig(_signo: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    _sig.signal(_sig.SIGTERM, _on_sig)
    _sig.signal(_sig.SIGINT, _on_sig)

    client = RemoteCriuSessionClient(sess_sock_path, timeout=3.0)
    while True:
        if stop_requested:
            try:
                # Only terminate if the game is actively RUNNING (user clicked Stop in Steam).
                # If state is SUSPENDING/SUSPENDED, Steam is just cleaning up after sentinel exit!
                client.terminate(only_if_running=True)
            except OSError:
                pass
            return 0
        try:
            st = client.get_status()
            state = str(st.get("state") or "")
            if state != "RUNNING":
                # SUSPENDING / SUSPENDED on disk (handoff complete; Steam flips to Not Playing!) or CLOSED
                return 0
        except OSError:
            return 0
        time.sleep(0.25)


if __name__ == "__main__":
    raise SystemExit(main())
