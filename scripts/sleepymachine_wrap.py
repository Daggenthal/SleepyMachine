#!/usr/bin/env python3
"""SleepyMachine Steam Launch Wrapper (`sleepymachine-wrap %command%`).

Put this in ANY Steam game's Launch Options (Native Linux OR Proton!):
    /home/deck/Documents/SleepyMachine/scripts/sleepymachine-wrap %command%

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
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DAEMON_SRC = REPO_ROOT / "daemon" / "src"
LAYER_BUILD = REPO_ROOT / "vk_layer" / "build"
sys.path.insert(0, str(DAEMON_SRC))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard  # noqa: E402
from quick_resume_daemon.criu_session import (
    CriuGameSession,
    PrivilegedCriuRunner,
    acquire_cold_resume_lock,
    estimate_restore_duration,
    heal_wine_tmp_dir_permissions,
    is_cold_resume_in_progress,
    is_pid_alive,
    release_cold_resume_lock,
    remove_cold_resume_status,
    write_cold_resume_status,
)  # noqa: E402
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

_PROTON_PREFIX_VER_RE = re.compile(r'CURRENT_PREFIX_VERSION\s*=\s*["\']([^"\']+)["\']')
_NON_GAME_PROTON_VERBS = {"runinprefix", "getcompatpath", "getnativepath"}
_INSTALLER_EXE_RE = re.compile(
    r"(?:^|[\\/])(?:iscriptevaluator|vc_?redist[^\\/]*|dxsetup|ue\d*prereqsetup[^\\/]*|dotnetfx[^\\/]*)\.exe$",
    re.IGNORECASE,
)


def _write_json_atomic(path: Path, payload: Dict[str, object]) -> None:
    """Atomically write JSON via temp sibling + os.replace so pollers never read a partial file."""
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _append_wrap_log(app_id: str, msg: str) -> None:
    try:
        plog = get_persistent_log_dir() / f"wrap-{app_id}.log"
        with plog.open("a", encoding="utf-8") as lf:
            lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def _is_explicitly_disabled_in_ledger(
    app_id: str,
    ledger_path: Optional[Path] = None,
) -> bool:
    """Return True if SleepyMachine's persistent ledger explicitly marks `app_id` as disabled.

    Guarantees that once a user toggles a game OFF in SleepyMachine, launching it in Steam
    immediately bypasses the wrapper even if Steam's async `SetAppLaunchOptions("")` lagged,
    failed, or Steam reverted `localconfig.vdf` after a reboot.
    """
    if not app_id or app_id == "0" or os.environ.get("SQR_IGNORE_LEDGER") == "1":
        return False
    if ledger_path is None:
        store_dir = Path(
            os.environ.get(
                "STEAM_QUICK_RESUME_STORE",
                str(Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"),
            )
        )
        ledger_path = store_dir.parent / "managed_launch_options.json"
    if not ledger_path.is_file():
        return False
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(raw, dict):
        return False
    records = raw.get("records")
    if not isinstance(records, dict):
        return False
    rec = records.get(str(app_id))
    return isinstance(rec, dict) and rec.get("enabled") is False


def _read_proton_expected_prefix_version(proton_script: Path) -> Optional[str]:
    try:
        with proton_script.open("r", encoding="utf-8", errors="ignore") as f:
            head = f.read(8192)
    except OSError:
        return None
    m = _PROTON_PREFIX_VER_RE.search(head)
    return m.group(1).strip() if m else None


def _needs_direct_proton_setup(cmd: List[str], env: Mapping[str, str]) -> Optional[str]:
    """Return a reason string if this Proton invocation should run directly via Steam's runtime.

    Unwrapping `pressure-vessel`/`SteamLinuxRuntime_sniper` works cleanly once a game's
    Proton prefix is initialized, but first-time prefix creation, Proton version upgrades,
    and Steam installscript/redistributable helpers (`iscriptevaluator.exe`, `runinprefix`)
    can fail or time out without the Steam Linux Runtime container. Passing those setup runs
    through untouched lets Steam initialize the prefix cleanly so the next launch (and every
    subsequent launch) works with full CRIU Quick Resume automatically!
    """
    if env.get("SQR_FORCE_UNWRAP") == "1":
        return None

    proton_idx = -1
    proton_path: Optional[Path] = None
    for idx, arg in enumerate(cmd):
        p = Path(arg)
        if p.name == "proton" and p.is_file():
            proton_idx = idx
            proton_path = p
            break

    if proton_path is None:
        return None

    verb = cmd[proton_idx + 1] if proton_idx + 1 < len(cmd) else ""
    if verb in _NON_GAME_PROTON_VERBS:
        return f"Proton helper verb '{verb}' (passing through to Steam runtime)"

    for arg in cmd[proton_idx + 2 :]:
        if _INSTALLER_EXE_RE.search(arg):
            return f"Steam first-time setup/redist helper '{Path(arg).name}' (passing through to Steam runtime)"

    compat_data = (env.get("STEAM_COMPAT_DATA_PATH") or "").strip()
    if compat_data:
        compat_dir = Path(compat_data)
        pfx_reg = compat_dir / "pfx" / "system.reg"
        if not pfx_reg.is_file():
            return (
                f"Proton prefix not initialized yet ({pfx_reg} missing) — letting Steam create "
                "the prefix cleanly on this first launch"
            )
        expected_ver = _read_proton_expected_prefix_version(proton_path)
        ver_file = compat_dir / "version"
        if expected_ver:
            current_ver = ""
            if ver_file.is_file():
                try:
                    current_ver = ver_file.read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    current_ver = ""
            if current_ver != expected_ver:
                return (
                    f"Proton prefix version upgrade needed ({current_ver or 'none'} -> {expected_ver}) — "
                    "letting Steam upgrade the prefix cleanly on this launch"
                )

    return None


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

    # Native Linux: strip leading `reaper ... --`, `steam-launch-wrapper --`, and
    # Steam Linux Runtime pressure-vessel wrappers (`_v2-entry-point`,
    # `scout-on-soldier-entry-point-v2`, `run`, etc.) so CRIU isn't blocked by bwrap!
    out = list(cmd)
    for _ in range(6):
        if not out:
            break
        head = Path(out[0]).name
        is_slr_wrapper = (
            head in ("reaper", "steam-launch-wrapper", "_v2-entry-point", "run", "pressure-vessel-wrap")
            or head.endswith("-entry-point-v2")
            or head.endswith("-entry-point")
        )
        if is_slr_wrapper and "--" in out:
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

    # Preserve Steam's launch env (DISPLAY, WAYLAND_DISPLAY, GAMESCOPE_WAYLAND_DISPLAY,
    # XAUTHORITY, STEAM_QUICK_RESUME_STORE, Steam Overlay LD_PRELOAD, Steam Input, Proton, etc.)
    # BEFORE constructing SnapshotStore or CriuGameSession so both store paths and
    # GameProxyBundle bind to the caller's exact environment!
    # Clear any stale `systemd --user` display/overlay variables that were NOT present in
    # Steam's launch environment (e.g. leftover Desktop DISPLAY when switching to Gaming Mode).
    for stale_k in (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "GAMESCOPE_WAYLAND_DISPLAY",
        "XAUTHORITY",
        "ENABLE_GAMESCOPE_WSI",
        "ENABLE_VK_LAYER_VALVE_steam_overlay_1",
    ):
        if stale_k not in extra_env:
            os.environ.pop(stale_k, None)
    for k, v in extra_env.items():
        os.environ[k] = v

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

        # Disable Steam's Vulkan overlay implicit layer for ALL CRIU-wrapped games (Native Linux
        # AND Proton): inside an isolated PID namespace, `steamoverlayvulkanlayer.so` crashes with
        # SIGSEGV (null deref at offset 0x230 during Vulkan init/present) when stacked with
        # `VK_LAYER_STEAM_QUICK_RESUME`.
        if os.environ.get("SQR_KEEP_STEAM_VK_OVERLAY") != "1":
            os.environ["DISABLE_VK_LAYER_VALVE_steam_overlay_1"] = "1"
            os.environ.pop("ENABLE_VK_LAYER_VALVE_steam_overlay_1", None)

        launch_cmd, is_proton = _unwrap_for_criu(cmd)
        if is_proton:
            # CRIU natively checkpoints fsync (futex/shm) & esync (eventfd), but Linux 6.14+
            # /dev/ntsync char devices do not yet have a CRIU kernel dump plugin.
            os.environ.setdefault("PROTON_NO_NTSYNC", "1")
            # Disable Proton's direct userspace RDTSC fast-path for QueryPerformanceCounter()
            # and remap CLOCK_MONOTONIC_RAW -> CLOCK_MONOTONIC in libsqr_steam_shim.so so
            # Linux CLONE_NEWTIME shifts ALL Windows QPC/Unity/Unreal timers seamlessly across
            # full reboots (hardware TSC & CLOCK_MONOTONIC_RAW reset to 0 on reboot!).
            os.environ.setdefault("WINE_DISABLE_QPC_TSC", "1")
            os.environ.setdefault("SQR_REMAP_MONOTONIC_RAW", "1")
            # Wine's ntdll opens anon_inode:[userfaultfd] for write-watch acceleration, which
            # CRIU cannot dump; returning EPERM via libsqr_steam_shim makes Wine fall back
            # cleanly to standard mprotect/SIGSEGV write-watches (100% CRIU-compatible).
            os.environ.setdefault("SQR_DISABLE_USERFAULTFD", "1")
            # Route any Wine helper (explorer.exe / xalia.exe) or OpenGL Windows game through
            # Mesa Zink -> Vulkan so ALL /dev/dri/renderD* fds & VMAs are tracked and closed
            # cleanly on FREEZE (DXVK/VKD3D-Proton already use Vulkan directly at zero cost).
            if os.environ.get("SQR_USE_ZINK") != "0":
                use_zink = True
            _log(
                f"Unwrapped Proton from pressure-vessel/srt-bwrap for CRIU "
                f"(PROTON_NO_NTSYNC=1, WINE_DISABLE_QPC_TSC=1, zink={use_zink}): {launch_cmd[0]}"
            )
        elif launch_cmd != cmd:
            if os.environ.get("SQR_USE_ZINK") != "0":
                use_zink = True
            _log(f"Stripped Steam launcher wrapper(s) for CRIU (zink={use_zink}): {launch_cmd[0]}")
        elif os.environ.get("SQR_USE_ZINK") != "0":
            use_zink = True

        session.launch(cmd=launch_cmd, use_zink=use_zink, wait_ipc_timeout=60.0, is_proton=is_proton)
        if store.config.live_logging:
            session.set_live_logging(True)

        # Wait briefly for SteamIpcProxy to register the sentinel PID with Steam
        # (skip if SteamIpcProxy isn't running or the game exited early).
        if session.steam_proxy._running:
            deadline = time.monotonic() + 8.0
            while (
                session.steam_proxy.sentinel_pid == 0
                and time.monotonic() < deadline
                and is_pid_alive(session.pid)
            ):
                time.sleep(0.1)

        server = CriuSessionServer(session=session, store=store, sock_dir=SESSION_SOCK_DIR)
        _write_json_atomic(
            ready_file,
            {
                "ok": True,
                "pid": session.pid,
                "sentinel_pid": session.steam_proxy.sentinel_pid,
                "sock_path": str(server.sock_path),
            },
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
        # Terminate the failed CRIU session tree BEFORE signaling ready_file=False so
        # `main()`'s fallback `_exec_untouched(cmd)` never races with a dying wineserver lock!
        session.terminate()
        try:
            _write_json_atomic(ready_file, {"ok": False, "error": str(exc)})
        except OSError:
            pass
        return 1


def _cold_resume_slot(slot_id: str, ready_file: Optional[Path] = None) -> int:
    """Host a cold-boot / post-reboot resumed game session from a persistent NVMe snapshot slot."""
    store_dir = Path(
        os.environ.get(
            "STEAM_QUICK_RESUME_STORE",
            str(Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"),
        )
    )
    store = SnapshotStore(store_dir)
    slot = store.get_slot(slot_id)
    app_id = slot.app_id if slot is not None else "0"
    plog_dir = get_persistent_log_dir()
    persistent_log_path = plog_dir / f"session-{app_id}-cold-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
    prune_old_logs(plog_dir, keep_latest=30)

    def _log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        try:
            with persistent_log_path.open("a", encoding="utf-8") as lf:
                lf.write(line)
                lf.flush()
        except OSError:
            pass

    lock_fh = acquire_cold_resume_lock(slot_id)
    if lock_fh is None:
        msg = f"Cold-boot resume already in progress for {slot_id}"
        _log(f"COLD-BOOT SKIPPED (concurrent lock held): {msg}")
        if ready_file is not None:
            try:
                _write_json_atomic(ready_file, {"ok": False, "in_progress": True, "message": msg})
            except OSError:
                pass
        return 2

    session: Optional[CriuGameSession] = None
    cold_status_base: Dict[str, object] = {}
    if slot is not None:
        est = estimate_restore_duration(
            vram_bytes=slot.vram_evicted_bytes,
            raw_bytes=slot.raw_bytes,
            compressed_bytes=slot.size_bytes,
            compression=slot.compression,
            freeze_ms=slot.timings.freeze_ms,
            criu_dump_ms=slot.timings.criu_dump_ms,
            thaw_ms=slot.timings.thaw_ms,
            is_cold_boot=True,
        )
        cold_status_base = {
            "slot_id": slot_id,
            "app_id": str(slot.app_id),
            "title": str(slot.title),
            "pid": os.getpid(),
            "started_at_wall": time.time(),
            "updated_at_wall": time.time(),
            "active": True,
            "stage": "prepare",
            "stage_label": f"Preparing cold-boot restore ({slot.raw_bytes / (1024 ** 3):.1f} GiB)…"
            if slot.raw_bytes > 0
            else "Preparing cold-boot restore…",
            "stage_index": 1,
            "stage_total": 3,
            "progress_pct": 3,
            "eta_sec": float(est["max_sec"]),
            "speed_mb_per_sec": 0.0,
            "vram_bytes": int(slot.vram_evicted_bytes),
            "raw_bytes": int(slot.raw_bytes),
            "compressed_bytes": int(slot.size_bytes),
            "compression": str(slot.compression),
            "est_min_sec": int(est["min_sec"]),
            "est_max_sec": int(est["max_sec"]),
            "is_heavy": bool(est["is_heavy"]),
        }
        write_cold_resume_status(slot_id, cold_status_base)

    try:
        session = CriuGameSession.from_cold_boot_slot(
            slot_id=slot_id,
            store=store,
            runner=PrivilegedCriuRunner(),
            layer_build_dir=LAYER_BUILD,
            log_fn=_log,
        )
        session.persistent_log_path = persistent_log_path
        if cold_status_base:
            session._cold_status_slot_id = slot_id
            session._cold_status_base = dict(cold_status_base)
        res = session.resume_from_disk(store=store, cleanup_slot=True)
        if not res.ok:
            _log(f"COLD-BOOT RESUME FAILED: {res.message} | {res.error_detail[:800]}")
            session.terminate()
            remove_cold_resume_status(slot_id)
            release_cold_resume_lock(lock_fh)
            lock_fh = None
            if ready_file is not None:
                _write_json_atomic(
                    ready_file,
                    {
                        "ok": False,
                        "message": res.message,
                        "error": res.error_detail or res.message,
                    },
                )
            return 1

        if store.config.live_logging:
            session.set_live_logging(True)

        server = CriuSessionServer(session=session, store=store, sock_dir=SESSION_SOCK_DIR)
        remove_cold_resume_status(slot_id)
        release_cold_resume_lock(lock_fh)
        lock_fh = None
        if ready_file is not None:
            _write_json_atomic(
                ready_file,
                {
                    "ok": True,
                    "pid": session.pid,
                    "sentinel_pid": session.steam_proxy.sentinel_pid,
                    "sock_path": str(server.sock_path),
                    "message": res.message,
                    "first_frame_ms": res.first_frame_ms,
                },
            )
        server.serve_forever()
        return 0
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        _log(f"COLD-BOOT FATAL: {exc}\n{tb}")
        if session is not None:
            session.terminate()
        remove_cold_resume_status(slot_id)
        release_cold_resume_lock(lock_fh)
        lock_fh = None
        if ready_file is not None:
            try:
                _write_json_atomic(ready_file, {"ok": False, "message": str(exc), "error": tb[-1200:]})
            except OSError:
                pass
        return 1
    finally:
        remove_cold_resume_status(slot_id)
        release_cold_resume_lock(lock_fh)


def _find_cold_boot_slot_for_app(store: SnapshotStore, app_id: str) -> Optional[str]:
    """Return the newest cold-boot-recoverable slot_id on NVMe for `app_id`, if any."""
    for slot in store.list_slots():
        if str(slot.app_id) != str(app_id):
            continue
        rb_path = Path(slot.images_dir).parent / "reboot_state.json"
        if not rb_path.is_file():
            continue
        try:
            rb = json.loads(rb_path.read_text(encoding="utf-8"))
            if rb.get("cold_boot_capable"):
                return slot.slot_id
        except (OSError, json.JSONDecodeError):
            continue
    return None


def main() -> int:
    heal_wine_tmp_dir_permissions()
    if len(sys.argv) >= 3 and sys.argv[1] == "--serve-session":
        return _serve_session(Path(sys.argv[2]))
    if len(sys.argv) >= 3 and sys.argv[1] == "--cold-resume-slot":
        slot_id = sys.argv[2]
        ready_file: Optional[Path] = None
        if len(sys.argv) >= 5 and sys.argv[3] == "--ready-file":
            ready_file = Path(sys.argv[4])
        return _cold_resume_slot(slot_id=slot_id, ready_file=ready_file)

    cmd = sys.argv[1:]
    if not cmd:
        print("Usage: sleepymachine-wrap %command%", file=sys.stderr)
        return 2

    cwd = Path.cwd()
    app_id = os.environ.get("SteamAppId") or os.environ.get("SteamGameId") or "0"
    install_dir = Path(os.environ.get("STEAM_COMPAT_INSTALL_PATH") or str(cwd))
    title = install_dir.name if install_dir.name and str(install_dir) != "/" else Path(cmd[0]).name

    # 0. Explicit Ledger Disable Bypass — if the user toggled this game OFF in SleepyMachine,
    #    launch `%command%` completely untouched even if Steam still holds a stale wrapper string!
    if _is_explicitly_disabled_in_ledger(app_id):
        _append_wrap_log(
            app_id,
            f"Bypassing wrapper for {title} (AppID {app_id}): explicitly disabled in SleepyMachine ledger.",
        )
        return _exec_untouched(cmd)

    # 1. Mandatory Anti-Cheat Guardrail — never hook protected multiplayer titles
    guard = AntiCheatGuard()
    verdict = guard.evaluate(
        game_dir=install_dir if install_dir.exists() else None,
        app_id=app_id if app_id != "0" else None,
        cmdline=" ".join(cmd),
    )
    if not verdict.allowed:
        return _exec_untouched(cmd)

    # 1b. Pass through Proton first-run prefix creation, Proton version upgrades, and
    #     Steam installscript/redistributable helpers cleanly via Steam Linux Runtime.
    direct_setup_reason = _needs_direct_proton_setup(cmd, os.environ)
    if direct_setup_reason:
        _append_wrap_log(app_id, f"Direct launch pass-through for {title}: {direct_setup_reason}")
        return _exec_untouched(cmd)

    # 2. If Full CRIU helper isn't authorized yet, log clearly and fall back to GPU-only layer injection
    runner = PrivilegedCriuRunner()
    criu_ok, criu_err = runner.check_availability()
    if not criu_ok:
        _append_wrap_log(
            app_id,
            f"CRIU helper unavailable ({criu_err}); falling back to direct launch without Full CRIU. "
            "Reinstall SleepyMachine in Decky or run `sudo ./scripts/enable_dev_sudoers.sh`.",
        )
        os.environ["VK_ADD_IMPLICIT_LAYER_PATH"] = str(LAYER_BUILD)
        os.environ["STEAM_QUICK_RESUME"] = "1"
        if os.environ.get("SQR_USE_ZINK") != "0":
            os.environ["__GLX_VENDOR_LIBRARY_NAME"] = "mesa"
            os.environ["MESA_LOADER_DRIVER_OVERRIDE"] = "zink"
        return _exec_untouched(cmd)

    # 2b. Same-AppID Concurrency Guard & Automatic Seamless Quick Resume!
    #     If the user clicked "Play" in Steam for a game that is already SUSPENDED ON DISK
    #     under SleepyMachine, auto-resume it instead of launching a colliding second copy
    #     (which would clobber save files and deadlock Proton's wineserver lock)!
    import signal as _sig

    stop_requested = False

    def _on_sig(_signo: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    _sig.signal(_sig.SIGTERM, _on_sig)
    _sig.signal(_sig.SIGINT, _on_sig)

    sess_sock_path: Path | None = None
    if app_id != "0":
        existing_sessions = discover_remote_sessions(SESSION_SOCK_DIR)
        conflict = check_same_app_conflict(app_id=app_id, remote_sessions=existing_sessions)
        live_running = [
            s
            for s in conflict.running_sessions
            if s.get("state") == "RUNNING" and is_pid_alive(int(s.get("pid") or 0))
        ]
        if live_running:
            # Already running under SleepyMachine — attach supervisor to the existing session
            sess_sock_path = Path(str(live_running[0]["sock_path"]))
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
        elif not conflict.has_running_conflict:
            # Post-reboot / cold-boot recovery: check persistent NVMe store for a cold-boot-recoverable
            # snapshot of this AppID even when `/tmp/sleepymachine-sessions/` is empty after reboot!
            store_dir = Path(
                os.environ.get(
                    "STEAM_QUICK_RESUME_STORE",
                    str(Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"),
                )
            )
            store = SnapshotStore(store_dir)
            cold_slot_id = _find_cold_boot_slot_for_app(store, app_id)
            if cold_slot_id:
                def _wait_in_progress_cold(timeout_s: float = 95.0) -> Optional[Path]:
                    w_deadline = time.monotonic() + timeout_s
                    while time.monotonic() < w_deadline and not stop_requested:
                        for s in discover_remote_sessions(SESSION_SOCK_DIR):
                            if str(s.get("app_id", "")) == str(app_id) and s.get("state") == "RUNNING":
                                sp = s.get("sock_path")
                                if sp:
                                    return Path(str(sp))
                        if not is_cold_resume_in_progress(cold_slot_id):
                            # Check once more right after lock release
                            for s in discover_remote_sessions(SESSION_SOCK_DIR):
                                if str(s.get("app_id", "")) == str(app_id) and s.get("state") == "RUNNING":
                                    sp = s.get("sock_path")
                                    if sp:
                                        return Path(str(sp))
                            break
                        time.sleep(0.15)
                    return None

                if is_cold_resume_in_progress(cold_slot_id):
                    _append_wrap_log(
                        app_id,
                        f"Cold-boot resume already in progress for {cold_slot_id} — waiting for active restore instead of spawning duplicate.",
                    )
                    sess_sock_path = _wait_in_progress_cold(95.0)
                    if stop_requested:
                        return 0
                else:
                    _append_wrap_log(
                        app_id,
                        f"Steam Play detected cold-boot-recoverable NVMe slot {cold_slot_id} after reboot — auto-resuming...",
                    )
                    switch_failed = False
                    try:
                        if store.config.auto_suspend_on_switch:
                            other = find_running_steam_games(remote_sessions=existing_sessions, exclude_app_id=app_id)
                            for other_sess in other.get("managed_running", []):
                                osock = Path(str(other_sess["sock_path"]))
                                _append_wrap_log(
                                    app_id,
                                    f"Quick Switch (cold-boot): auto-suspending {other_sess.get('title')}...",
                                )
                                sres = RemoteCriuSessionClient(osock, timeout=120.0).suspend(codec=store.config.compression)
                                if not sres.get("ok"):
                                    switch_failed = True
                                    _append_wrap_log(
                                        app_id,
                                        f"Quick Switch (cold-boot) aborted: {sres.get('message')}",
                                    )
                                    break
                    except Exception as exc:
                        _append_wrap_log(app_id, f"Quick Switch (cold-boot) warning: {exc}")

                    if switch_failed:
                        return 0

                    cold_ready = Path(tempfile.mktemp(prefix="sleepymachine-cold-ready-", dir="/tmp"))
                    cold_cmd = [
                        sys.executable,
                        str(Path(__file__).resolve()),
                        "--cold-resume-slot",
                        cold_slot_id,
                        "--ready-file",
                        str(cold_ready),
                    ]
                    unit_name = f"sleepymachine-cold-{app_id}-{os.getpid()}"
                    sd_cold_cmd: list[str] = [
                        "systemd-run",
                        "--user",
                        "--quiet",
                        "--collect",
                        f"--unit={unit_name}",
                        "--description=SleepyMachine Cold-Boot Resume Session",
                    ]
                    for ek in (
                        "HOME",
                        "DISPLAY",
                        "WAYLAND_DISPLAY",
                        "GAMESCOPE_WAYLAND_DISPLAY",
                        "XAUTHORITY",
                        "STEAM_QUICK_RESUME_STORE",
                        "XDG_RUNTIME_DIR",
                        "DBUS_SESSION_BUS_ADDRESS",
                        "PULSE_SERVER",
                    ):
                        ev = os.environ.get(ek)
                        if ev:
                            sd_cold_cmd.append(f"--setenv={ek}={ev}")
                    sd_cold_cmd.append("--")
                    sd_cold_cmd.extend(cold_cmd)

                    launched_sd = False
                    cold_proc: Optional[subprocess.Popen[bytes]] = None
                    try:
                        res_sd = subprocess.run(
                            sd_cold_cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                        )
                        launched_sd = res_sd.returncode == 0
                    except (OSError, subprocess.SubprocessError):
                        launched_sd = False
                    if not launched_sd:
                        cold_proc = subprocess.Popen(
                            cold_cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                            close_fds=True,
                        )

                    c_deadline = time.monotonic() + 100.0
                    cold_in_progress = False
                    while time.monotonic() < c_deadline:
                        if stop_requested:
                            _append_wrap_log(
                                app_id,
                                f"Steam cancelled cold-boot resume for {cold_slot_id}; stopping in-flight restore and preserving NVMe snapshot.",
                            )
                            if launched_sd:
                                try:
                                    subprocess.run(
                                        ["systemctl", "--user", "stop", unit_name],
                                        stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        timeout=5.0,
                                    )
                                except (OSError, subprocess.SubprocessError):
                                    pass
                            elif cold_proc is not None and cold_proc.poll() is None:
                                try:
                                    cold_proc.terminate()
                                except OSError:
                                    pass
                            try:
                                cold_ready.unlink(missing_ok=True)
                            except OSError:
                                pass
                            return 0
                        if cold_ready.is_file():
                            try:
                                cinfo = json.loads(cold_ready.read_text(encoding="utf-8"))
                            except (OSError, json.JSONDecodeError):
                                time.sleep(0.05)
                                continue
                            try:
                                cold_ready.unlink(missing_ok=True)
                            except OSError:
                                pass
                            if cinfo.get("ok") and cinfo.get("sock_path"):
                                _append_wrap_log(app_id, f"Cold-boot auto-resume succeeded: {cinfo.get('message')}")
                                sess_sock_path = Path(str(cinfo["sock_path"]))
                            elif cinfo.get("in_progress"):
                                cold_in_progress = True
                                _append_wrap_log(
                                    app_id,
                                    f"Cold-boot auto-resume coalesced with in-flight restore for {cold_slot_id}...",
                                )
                                sess_sock_path = _wait_in_progress_cold(95.0)
                                if stop_requested:
                                    return 0
                            else:
                                _append_wrap_log(
                                    app_id,
                                    f"Cold-boot auto-resume failed for {cold_slot_id} ({cinfo.get('message')}); "
                                    "discarding stale snapshot and launching fresh session.",
                                )
                                try:
                                    store.discard_slot(cold_slot_id)
                                except Exception:
                                    pass
                            break
                        time.sleep(0.1)
                    if sess_sock_path is None and not cold_in_progress and not is_cold_resume_in_progress(cold_slot_id):
                        # Also discard on timeout before falling back to a fresh instance so Decky
                        # never displays a stale phantom snapshot after the fresh game exits.
                        try:
                            store.discard_slot(cold_slot_id)
                        except Exception:
                            pass
                    try:
                        cold_ready.unlink(missing_ok=True)
                    except OSError:
                        pass

    # 3. Hand off to detached SleepyMachine session host so Steam Overlay/Proton/Input are preserved
    #    and Steam tracks only SteamIpcProxy's ephemeral sentinel PID!
    if sess_sock_path is None:
        # Enable Mesa Zink by default for ALL wrapped games (Native Linux AND Proton) unless
        # explicitly opted out via SQR_USE_ZINK=0. Native Vulkan games completely ignore Mesa
        # GLX/EGL overrides, while Native OpenGL games (e.g. Unity OpenGLCore like Tricky Madness,
        # Stardew Valley, Godot/SDL OpenGL titles) transparently route through Vulkan so
        # VK_LAYER_STEAM_QUICK_RESUME attaches and full CRIU Quick Resume works out-of-the-box!
        use_zink = os.environ.get("SQR_USE_ZINK") != "0"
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
        # (must comfortably exceed wait_ipc_timeout + sentinel wait + terminate cleanup)
        deadline = time.monotonic() + 80.0
        while time.monotonic() < deadline:
            if ready_file.is_file():
                try:
                    info = json.loads(ready_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    # Atomic os.replace makes partial reads impossible, but retry briefly just in case
                    time.sleep(0.05)
                    continue
                try:
                    ready_file.unlink(missing_ok=True)
                except OSError:
                    pass
                if info.get("ok") and info.get("sock_path"):
                    sess_sock_path = Path(info["sock_path"])
                    break
                # If CRIU session failed for any reason, log it and transparently fall back to running directly!
                _append_wrap_log(
                    app_id,
                    f"CRIU session launch failed for {title} ({info.get('error', 'unknown error')}); "
                    "falling back to direct Steam launch.",
                )
                return _exec_untouched(cmd)
            time.sleep(0.1)

        try:
            ready_file.unlink(missing_ok=True)
        except OSError:
            pass

    if sess_sock_path is None:
        # Check if a live session appeared right at the deadline before falling back
        if app_id != "0":
            for s in discover_remote_sessions(SESSION_SOCK_DIR):
                if str(s.get("app_id", "")) == str(app_id) and s.get("state") == "RUNNING":
                    sess_sock_path = Path(str(s["sock_path"]))
                    break
        if sess_sock_path is None:
            _append_wrap_log(
                app_id,
                f"Timed out waiting for SleepyMachine session host for {title}; falling back to direct Steam launch.",
            )
            return _exec_untouched(cmd)

    # Stay alive while the game is RUNNING so `steam-runtime-supervisor` does NOT kill our
    # sentinel or game! Exit 0 cleanly the instant the game transitions to SUSPENDED (so Steam
    # immediately flips to "Not Playing" with 0 fake playtime!) or CLOSED!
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
