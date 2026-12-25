"""Decky Loader Python backend bridging QAM UI calls to quick_resume_daemon."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_PLUGIN_DIR = Path(__file__).resolve().parent
_CANDIDATE_DAEMON_SRCS = [
    _PLUGIN_DIR / "py_modules",
    _PLUGIN_DIR.parent / "daemon" / "src",
    Path(os.environ.get("STEAM_QUICK_RESUME_REPO", "")) / "daemon" / "src"
    if os.environ.get("STEAM_QUICK_RESUME_REPO")
    else None,
]
for _cand in _CANDIDATE_DAEMON_SRCS:
    if _cand and _cand.exists() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard
from quick_resume_daemon.criu_session import PrivilegedCriuRunner
from quick_resume_daemon.health_guard import (
    check_resume_memory_headroom,
    check_same_app_conflict,
    check_thermal_and_fan_health,
    cleanup_orphaned_snapshots,
    clear_persistent_logs,
    find_orphaned_snapshots,
    find_running_steam_games,
    get_persistent_log_dir,
    list_persistent_logs,
    read_log_tail,
    reconcile_boot_state,
    rotate_persistent_logs,
)
from quick_resume_daemon.ipc_client import LayerIpcClient
from quick_resume_daemon.orchestrator import QuickResumeOrchestrator
from quick_resume_daemon.power_guard import (
    get_power_hook_status,
    install_power_hooks,
    read_battery_status,
    resolve_python3_executable,
    suspend_all_running_sessions,
)
from quick_resume_daemon.session_server import RemoteCriuSessionClient, discover_remote_sessions
from quick_resume_daemon.snapshot_store import SnapshotStore, read_boot_id
from quick_resume_daemon.steam_library import (
    LaunchOptionsManager,
    ManagedLaunchRecord,
    SteamLibraryScanner,
    resolve_wrapper_path,
)
from quick_resume_daemon.storage_manager import benchmark_directory, inspect_storage
from quick_resume_daemon.vram_monitor import query_system_memory
from quick_resume_daemon.x11_window import thumbnail_to_data_url


def _read_proc_environ(pid: int) -> Dict[str, str]:
    env: Dict[str, str] = {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return env
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env


def _read_proc_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return " ".join(p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p)
    except OSError:
        return ""


def _read_proc_cwd(pid: int) -> str:
    try:
        return str(Path(f"/proc/{pid}/cwd").resolve())
    except OSError:
        return ""


def _iter_layer_sockets() -> List[Path]:
    sockets: List[Path] = []
    seen: set[str] = set()
    candidates: List[Path] = []

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidates.append(Path(runtime_dir) / "steam-quick-resume")
    # Also scan /run/user/*/steam-quick-resume when running as root (Decky flags=["root"])
    run_user = Path("/run/user")
    if run_user.exists():
        for udir in run_user.glob("*/steam-quick-resume"):
            candidates.append(udir)

    for directory in candidates:
        if not directory.exists():
            continue
        for sock in sorted(directory.glob("*.sock")):
            key = str(sock)
            if key not in seen:
                seen.add(key)
                sockets.append(sock)

    for sock in sorted(Path("/tmp").glob("steam-quick-resume-*.sock")):
        key = str(sock)
        if key not in seen:
            seen.add(key)
            sockets.append(sock)

    return sockets


_VALID_USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_DEFAULT_SUDOERS_PATH = Path("/etc/sudoers.d/z-sqr-test")


def _resolve_target_user(user_home: Path) -> Optional[Tuple[str, int]]:
    """Resolve the desktop/Gaming Mode username and UID owning `user_home`."""
    try:
        st = user_home.stat()
        pw = pwd.getpwuid(st.st_uid)
        if pw.pw_name and _VALID_USERNAME_RE.match(pw.pw_name):
            return pw.pw_name, st.st_uid
    except (OSError, KeyError):
        pass
    env_user = os.environ.get("DECKY_USER") or os.environ.get("SUDO_USER") or ""
    if env_user and _VALID_USERNAME_RE.match(env_user):
        try:
            pw = pwd.getpwnam(env_user)
            return pw.pw_name, pw.pw_uid
        except KeyError:
            pass
    return None


def resolve_criu_helper_path(wrapper_path: str, plugin_dir: Path = _PLUGIN_DIR) -> Optional[Path]:
    """Locate `sqr_criu_helper.sh` matching the active `sleepymachine-wrap` installation."""
    candidates: List[Path] = []
    if wrapper_path and "/" in wrapper_path:
        candidates.append(Path(wrapper_path).resolve().parent / "sqr_criu_helper.sh")
    candidates.append(plugin_dir.parent / "scripts" / "sqr_criu_helper.sh")
    for cand in candidates:
        if cand.is_file():
            try:
                return cand.resolve()
            except OSError:
                return cand
    return None


def ensure_criu_helper_sudoers(
    helper_path: Optional[Path],
    user_home: Path,
    sudoers_path: Path = _DEFAULT_SUDOERS_PATH,
    validate_visudo: bool = True,
    require_root: bool = True,
) -> Dict[str, Any]:
    """Ensure `/etc/sudoers.d/z-sqr-test` authorizes the active `sqr_criu_helper.sh` path.

    Runs automatically when Decky Loader starts this plugin as root (`flags: ["root"]`),
    preventing `sudo: a password is required` failures after fresh ZIP installs or moving
    the SleepyMachine directory (e.g. `VMTest` -> `SleepyMachine`).
    """
    if require_root and os.geteuid() != 0:
        return {"ok": False, "updated": False, "error": "Root privileges required to update sudoers"}
    if helper_path is None or not Path(helper_path).is_file():
        return {"ok": False, "updated": False, "error": f"CRIU helper not found: {helper_path}"}

    helper = Path(helper_path).resolve()
    target = _resolve_target_user(user_home)
    if target is None:
        return {"ok": False, "updated": False, "error": f"Could not resolve user for {user_home}"}
    target_user, target_uid = target

    # Safety check: refuse to authorize a world-writable or foreign-owned script
    try:
        st_helper = helper.stat()
    except OSError as exc:
        return {"ok": False, "updated": False, "error": str(exc)}
    if st_helper.st_mode & 0o002:
        return {"ok": False, "updated": False, "error": f"Refusing to authorize world-writable helper: {helper}"}
    if st_helper.st_uid not in (0, target_uid):
        return {"ok": False, "updated": False, "error": f"Refusing to authorize helper owned by uid {st_helper.st_uid}"}

    rules: List[str] = []
    cycle_script = helper.parent.parent / "tests" / "run_criu_cycle.sh"
    if cycle_script.is_file():
        try:
            st_cyc = cycle_script.stat()
            if not (st_cyc.st_mode & 0o002) and st_cyc.st_uid in (0, target_uid):
                rules.append(f"{target_user} ALL=(root) NOPASSWD: {cycle_script.resolve()}")
        except OSError:
            pass
    rules.append(f"{target_user} ALL=(root) NOPASSWD: {helper}")
    desired_content = "\n".join(rules) + "\n"

    try:
        if sudoers_path.is_file():
            existing = sudoers_path.read_text(encoding="utf-8", errors="replace")
            cur_mode = sudoers_path.stat().st_mode & 0o777
            if existing == desired_content and cur_mode == 0o440:
                return {"ok": True, "updated": False, "path": str(sudoers_path), "helper_path": str(helper)}
    except OSError:
        pass

    tmp_path: Optional[Path] = None
    try:
        sudoers_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".z-sqr-test-", dir=str(sudoers_path.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(desired_content)
        os.chmod(tmp_path, 0o440)
        if os.geteuid() == 0:
            os.chown(tmp_path, 0, 0)

        if validate_visudo:
            visudo_bin = shutil.which("visudo") or ("/usr/sbin/visudo" if Path("/usr/sbin/visudo").is_file() else None)
            if visudo_bin:
                chk = subprocess.run([visudo_bin, "-cf", str(tmp_path)], capture_output=True, text=True, timeout=5.0)
                if chk.returncode != 0:
                    tmp_path.unlink(missing_ok=True)
                    return {
                        "ok": False,
                        "updated": False,
                        "error": f"visudo validation failed: {(chk.stderr or chk.stdout).strip()}",
                    }

        os.replace(tmp_path, sudoers_path)
        tmp_path = None
        if sudoers_path == _DEFAULT_SUDOERS_PATH:
            try:
                Path("/etc/sudoers.d/sqr-test").unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": True, "updated": True, "path": str(sudoers_path), "helper_path": str(helper)}
    except (OSError, subprocess.SubprocessError) as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": False, "updated": False, "error": str(exc)}


def check_criu_helper_auth(helper_path: Optional[Path], user_home: Path) -> Tuple[bool, str]:
    """Verify the target Gaming Mode user can invoke `sqr_criu_helper.sh ping` passwordlessly."""
    if helper_path is None or not Path(helper_path).is_file():
        return False, f"CRIU helper script not found ({helper_path})"
    helper = Path(helper_path).resolve()
    if os.geteuid() != 0:
        return PrivilegedCriuRunner(helper).check_availability()

    target = _resolve_target_user(user_home)
    if target is None:
        return False, f"Could not resolve user for {user_home}"
    target_user, _ = target
    try:
        res = subprocess.run(
            ["sudo", "-u", target_user, "--", "sudo", "-n", str(helper), "ping"],
            capture_output=True,
            text=True,
            timeout=4.0,
        )
        if res.returncode == 0 and '"ok": true' in res.stdout.lower():
            return True, ""
        err = res.stderr.strip() or res.stdout.strip() or f"helper ping exited {res.returncode}"
        return False, err
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


class Plugin:
    """Decky Loader backend entrypoint."""

    def __init__(self) -> None:
        user_home = Path(os.environ.get("DECKY_USER_HOME") or str(Path.home()))
        default_root = Path(
            os.environ.get(
                "STEAM_QUICK_RESUME_STORE",
                str(user_home / ".local" / "share" / "steam-quick-resume" / "snapshots"),
            )
        )
        self._user_home = user_home
        self._store = SnapshotStore(default_root)
        awacy_path = self._store.root_dir.parent / "awacy_games.json"
        self._guard = AntiCheatGuard(
            awacy_db_path=awacy_path if awacy_path.is_file() else None
        )
        self._orchestrator = QuickResumeOrchestrator(store=self._store, guard=self._guard)
        self._launch_manager = LaunchOptionsManager(
            ledger_path=self._store.root_dir.parent / "managed_launch_options.json",
            user_home=user_home,
        )
        self._wrapper_path = resolve_wrapper_path(
            plugin_dir=_PLUGIN_DIR,
            user_home=user_home,
        )
        self._criu_helper_path = resolve_criu_helper_path(
            wrapper_path=self._wrapper_path,
            plugin_dir=_PLUGIN_DIR,
        )
        self._library_scanner = SteamLibraryScanner(
            guard=self._guard,
            launch_manager=self._launch_manager,
            user_home=user_home,
            wrapper_path=self._wrapper_path,
        )
        self._log_dir = get_persistent_log_dir(create=True)
        self._backend_log = self._log_dir / "decky-backend.log"
        self._dlog_writes = 0
        # TTL caches to prevent Decky QAM's 2s dashboard poll from spawning nested sudo/systemctl
        # subprocesses or re-reading PNG thumbnails on every single tick!
        self._criu_auth_cache: Tuple[float, bool, str] = (0.0, False, "")
        self._power_hooks_cache: Tuple[float, Dict[str, Any]] = (0.0, {})
        self._thumb_cache: Dict[str, Tuple[int, int, str]] = {}
        try:
            rotate_persistent_logs(self._log_dir)
        except Exception:
            pass
        # Auto-heal `/tmp/.wine-<uid>` permissions (must be 0700 or wineserver refuses ALL Proton games!)
        try:
            from quick_resume_daemon.criu_session import heal_wine_tmp_dir_permissions
            target_uid = None
            try:
                target_uid = int(self._user_home.stat().st_uid)
            except OSError:
                target_uid = None
            if heal_wine_tmp_dir_permissions(uid=target_uid):
                self._dlog(f"Auto-healed /tmp/.wine-{target_uid or os.getuid()} permissions to 0700")
        except Exception as exc:
            self._dlog(f"Wine tmp dir check warning: {exc}")

        if os.geteuid() == 0 and self._criu_helper_path is not None:
            sync_res = ensure_criu_helper_sudoers(
                helper_path=self._criu_helper_path,
                user_home=self._user_home,
            )
            if sync_res.get("updated"):
                self._dlog(
                    f"Auto-authorized CRIU helper sudoers rule at {sync_res.get('path')} -> {sync_res.get('helper_path')}"
                )
            elif not sync_res.get("ok"):
                self._dlog(f"CRIU helper sudoers sync warning: {sync_res.get('error')}")
        try:
            cur_hooks = get_power_hook_status(user_home=self._user_home)
            want_power_hooks = bool(self._store.config.auto_suspend_on_power_event)
            needs_repair = cur_hooks.get("installed") and not cur_hooks.get("units_valid")
            needs_enable = want_power_hooks and (
                not cur_hooks.get("installed")
                or not cur_hooks.get("shutdown_hook_enabled")
                or not cur_hooks.get("units_valid")
            )
            if needs_repair or needs_enable:
                hook_candidates = [
                    _PLUGIN_DIR.parent / "scripts" / "sleepymachine-power-hook.py",
                    Path(self._wrapper_path).resolve().parent / "sleepymachine-power-hook.py",
                ]
                hook_script = next((p for p in hook_candidates if p.is_file()), None)
                if hook_script is not None:
                    hres = install_power_hooks(
                        hook_script,
                        enable=want_power_hooks,
                        user_home=self._user_home,
                    )
                    self._dlog(
                        f"Auto-synced power auto-suspend hooks (repair={needs_repair}): "
                        f"installed={hres.get('installed')} units_valid={hres.get('units_valid')} "
                        f"shutdown_enabled={hres.get('shutdown_hook_enabled')}"
                    )
        except Exception as exc:
            self._dlog(f"Power hook auto-sync warning: {exc}")
        self._dlog("SleepyMachine Decky backend initialized")

    def _dlog(self, msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            with self._backend_log.open("a", encoding="utf-8") as lf:
                lf.write(line)
                lf.flush()
            self._dlog_writes += 1
            if self._dlog_writes % 200 == 0:
                rotate_persistent_logs(self._log_dir)
            # Keep backend log readable by normal user when Decky runs as root
            if os.geteuid() == 0:
                try:
                    st = self._user_home.stat()
                    os.chown(self._backend_log, st.st_uid, st.st_gid)
                except OSError:
                    pass
        except OSError:
            pass

    async def _main(self) -> None:
        pass

    async def _unload(self) -> None:
        pass

    def _discover_running_games_sync(self) -> List[Dict[str, Any]]:
        discovered: List[Dict[str, Any]] = []
        # Never poll raw layer sockets belonging to a session that is currently SUSPENDING
        # (connecting mid-`criu dump` creates an external runaway Unix socket).
        suspending_socks: set[str] = set()
        for rst in discover_remote_sessions():
            if rst.get("state") in ("SUSPENDING", "RESUMING") and rst.get("ipc_socket"):
                suspending_socks.add(str(rst["ipc_socket"]))

        for sock in _iter_layer_sockets():
            if str(sock) in suspending_socks:
                continue
            try:
                client = LayerIpcClient(sock, timeout_seconds=1.0)
                resp = client.get_status()
            except OSError:
                continue
            if not resp.layer_status:
                continue

            st = resp.layer_status
            pid = st.pid
            env = _read_proc_environ(pid)
            cmdline = _read_proc_cmdline(pid)
            cwd = _read_proc_cwd(pid)

            app_id = env.get("SteamAppId") or env.get("SteamGameId") or "0"
            game_dir = env.get("STEAM_COMPAT_INSTALL_PATH") or cwd
            title = Path(game_dir).name if game_dir and game_dir != "/" else f"PID {pid}"

            verdict = self._guard.evaluate(
                game_dir=Path(game_dir) if game_dir else None,
                app_id=app_id if app_id != "0" else None,
                cmdline=cmdline or None,
            )

            game_on_microsd = False
            game_media_type = "unknown"
            game_storage_warning: Optional[str] = None
            if game_dir and Path(game_dir).exists():
                drive = inspect_storage(Path(game_dir))
                game_on_microsd = drive.is_microsd
                game_media_type = drive.media_type
                game_storage_warning = drive.warning

            discovered.append(
                {
                    "pid": pid,
                    "socket_path": str(sock),
                    "app_id": app_id,
                    "title": title,
                    "game_dir": game_dir,
                    "lifecycle_state": st.lifecycle_state.name,
                    "tracked_devices": st.tracked_devices,
                    "tracked_allocations": st.tracked_allocations,
                    "tracked_swapchains": st.tracked_swapchains,
                    "open_drm_fds": st.open_drm_fds,
                    "tracked_vram_bytes": st.tracked_vram_bytes,
                    "evicted_host_bytes": st.evicted_host_bytes,
                    "present_count": st.present_count,
                    "anticheat_allowed": verdict.allowed,
                    "anticheat_reason": verdict.reason,
                    "anticheat_matches": list(verdict.matched_signatures),
                    "game_on_microsd": game_on_microsd,
                    "game_media_type": game_media_type,
                    "game_storage_warning": game_storage_warning,
                }
            )
        return discovered

    def _build_storage_dict(self, path: str = "") -> Dict[str, Any]:
        target = Path(path) if path else self._store.root_dir
        info = inspect_storage(target, existing_snapshot_usage_bytes=self._store.total_usage_bytes())
        result = asdict(info)
        result["configured_quota_bytes"] = self._store.max_quota_bytes
        result["current_snapshot_usage_bytes"] = self._store.total_usage_bytes()
        return result

    def _build_slots_dict(self) -> Dict[str, Any]:
        cur_boot_id = read_boot_id()
        slots_out: List[Dict[str, Any]] = []
        for slot in self._store.list_slots():
            item = asdict(slot)
            item["compression_ratio"] = slot.compression_ratio
            item["from_previous_boot"] = bool(
                cur_boot_id and (not slot.boot_id or slot.boot_id != cur_boot_id)
            )
            rb_file = Path(slot.images_dir).parent / "reboot_state.json"
            cold_rec = False
            if rb_file.is_file():
                try:
                    rb_data = json.loads(rb_file.read_text(encoding="utf-8"))
                    cold_rec = bool(rb_data.get("cold_boot_capable", False))
                except (OSError, json.JSONDecodeError):
                    cold_rec = False
            item["cold_boot_recoverable"] = cold_rec
            from quick_resume_daemon.criu_session import estimate_restore_duration
            item["restore_estimate"] = estimate_restore_duration(
                vram_bytes=slot.vram_evicted_bytes,
                raw_bytes=slot.raw_bytes,
                compressed_bytes=slot.size_bytes,
                compression=slot.compression,
                freeze_ms=slot.timings.freeze_ms,
                criu_dump_ms=slot.timings.criu_dump_ms,
                thaw_ms=slot.timings.thaw_ms,
                is_cold_boot=bool(cold_rec and item.get("from_previous_boot")),
            )
            thumb_url = ""
            if slot.thumbnail_path:
                tp = Path(slot.thumbnail_path)
                try:
                    st_t = tp.stat()
                    cached = self._thumb_cache.get(str(tp))
                    if cached and cached[0] == st_t.st_mtime_ns and cached[1] == st_t.st_size:
                        thumb_url = cached[2]
                    else:
                        thumb_url = thumbnail_to_data_url(tp)
                        self._thumb_cache[str(tp)] = (st_t.st_mtime_ns, st_t.st_size, thumb_url)
                        if len(self._thumb_cache) > 64:
                            self._thumb_cache.clear()
                except OSError:
                    thumb_url = ""
            item["thumbnail_data_url"] = thumb_url
            slots_out.append(item)
        return {
            "total_usage_bytes": self._store.total_usage_bytes(),
            "max_quota_bytes": self._store.max_quota_bytes,
            "developer_options_enabled": self._store.config.developer_options_enabled,
            "slots": slots_out,
        }

    def _build_memory_dict(self) -> Dict[str, Any]:
        snap = query_system_memory()
        out = asdict(snap)
        out["total_vram_used_bytes"] = snap.total_vram_used_bytes
        out["total_vram_capacity_bytes"] = snap.total_vram_capacity_bytes
        return out

    def _get_power_hooks_cached(self, force: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        ts, cached = self._power_hooks_cache
        if not force and cached and (now - ts) < 30.0:
            return dict(cached)
        fresh = get_power_hook_status(user_home=self._user_home)
        self._power_hooks_cache = (now, dict(fresh))
        return fresh

    def _get_criu_auth_cached(self, force: bool = False) -> Tuple[bool, str]:
        now = time.monotonic()
        ts, ok_val, err_val = self._criu_auth_cache
        ttl = 30.0 if ok_val else 5.0
        if not force and ts > 0.0 and (now - ts) < ttl:
            return ok_val, err_val
        ok, err = check_criu_helper_auth(self._criu_helper_path, self._user_home)
        self._criu_auth_cache = (now, ok, err)
        return ok, err

    def _build_health_dict(self) -> Dict[str, Any]:
        tf = check_thermal_and_fan_health()
        orph = find_orphaned_snapshots(self._store.root_dir)
        bat = read_battery_status(critical_pct=self._store.config.critical_battery_pct)
        hooks = self._get_power_hooks_cached()
        out = asdict(tf)
        out["orphaned_slots"] = orph.orphaned_slot_ids
        out["orphaned_details"] = orph.orphaned_details
        out["reboot_stale_count"] = orph.reboot_stale_count
        out["cold_boot_recoverable_count"] = orph.cold_boot_recoverable_count
        out["orphaned_reclaimable_bytes"] = orph.total_reclaimable_bytes
        out["persistent_log_dir"] = str(get_persistent_log_dir())
        out["battery"] = asdict(bat)
        out["power_hooks"] = hooks
        return out

    def _get_dashboard_sync(self) -> Dict[str, Any]:
        managed_records = self._launch_manager.list_records()
        enabled_app_ids = sorted(aid for aid, r in managed_records.items() if r.enabled)
        enabled_managed = len(enabled_app_ids)
        remote_sessions = discover_remote_sessions()
        running_cls = find_running_steam_games(remote_sessions=remote_sessions)
        criu_ok, criu_err = self._get_criu_auth_cached()
        from quick_resume_daemon.criu_session import discover_active_cold_resumes
        active_cold_resumes = discover_active_cold_resumes()
        return {
            "memory": self._build_memory_dict(),
            "storage": self._build_storage_dict(),
            "health": self._build_health_dict(),
            "config": asdict(self._store.config),
            "slots": self._build_slots_dict(),
            "remote_sessions": remote_sessions,
            "active_cold_resumes": active_cold_resumes,
            "running_games": self._discover_running_games_sync(),
            "unmanaged_running_games": running_cls["unmanaged_running"],
            "managed_games_summary": {
                "enabled_count": enabled_managed,
                "tracked_count": len(managed_records),
                "enabled_app_ids": enabled_app_ids,
                "wrapper_path": self._wrapper_path,
                "wrapper_exists": Path(self._wrapper_path).is_file(),
                "criu_helper_path": str(self._criu_helper_path) if self._criu_helper_path else "",
                "criu_helper_authorized": criu_ok,
                "criu_helper_error": criu_err,
            },
        }

    async def repair_criu_helper_auth(self) -> Dict[str, Any]:
        """Re-sync `/etc/sudoers.d/z-sqr-test` for the active `sqr_criu_helper.sh` path."""
        res = await asyncio.to_thread(
            ensure_criu_helper_sudoers,
            self._criu_helper_path,
            self._user_home,
        )
        ok, err = await asyncio.to_thread(self._get_criu_auth_cached, True)
        res["criu_helper_authorized"] = ok
        res["criu_helper_error"] = err
        self._dlog(f"CRIU helper auth repair: ok={ok} updated={res.get('updated')} err={err or res.get('error', '')}")
        return res

    async def get_dashboard(self) -> Dict[str, Any]:
        """Single-shot state load for the Decky QAM panel (offloaded so polls never stall)."""
        return await asyncio.to_thread(self._get_dashboard_sync)

    async def get_system_memory(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self._build_memory_dict)

    async def get_storage_info(self, path: str = "") -> Dict[str, Any]:
        return await asyncio.to_thread(self._build_storage_dict, path)

    async def run_disk_benchmark(self, sample_mb: int = 64) -> Dict[str, Any]:
        bench = await asyncio.to_thread(benchmark_directory, self._store.root_dir, sample_mb)
        self._store.update_config(last_benchmark=bench)
        return asdict(bench)

    async def get_config(self) -> Dict[str, Any]:
        return asdict(self._store.config)

    async def set_config(
        self,
        quota_bytes: Optional[int] = None,
        compression: Optional[str] = None,
        developer_options_enabled: Optional[bool] = None,
        background_compression: Optional[bool] = None,
        auto_suspend_on_switch: Optional[bool] = None,
        verbose_logging: Optional[bool] = None,
        live_logging: Optional[bool] = None,
        auto_lru_eviction: Optional[bool] = None,
        auto_suspend_on_power_event: Optional[bool] = None,
        critical_battery_pct: Optional[int] = None,
        controller_quick_suspend: Optional[bool] = None,
    ) -> Dict[str, Any]:
        cfg = self._store.update_config(
            quota_bytes=quota_bytes,
            compression=compression,
            developer_options_enabled=developer_options_enabled,
            background_compression=background_compression,
            auto_suspend_on_switch=auto_suspend_on_switch,
            auto_lru_eviction=auto_lru_eviction,
            auto_suspend_on_power_event=auto_suspend_on_power_event,
            critical_battery_pct=critical_battery_pct,
            controller_quick_suspend=controller_quick_suspend,
            verbose_logging=verbose_logging,
            live_logging=live_logging,
        )
        if live_logging is not None:
            for sess in discover_remote_sessions():
                sp = sess.get("sock_path")
                if not sp:
                    continue
                try:
                    RemoteCriuSessionClient(Path(str(sp)), timeout=3.0).set_live_logging(bool(live_logging))
                except OSError:
                    pass
        self._dlog(
            f"Config updated: compression={cfg.compression} bg_comp={cfg.background_compression} "
            f"auto_switch={cfg.auto_suspend_on_switch} auto_lru={cfg.auto_lru_eviction} "
            f"power_auto={cfg.auto_suspend_on_power_event} chord={cfg.controller_quick_suspend} "
            f"verbose={cfg.verbose_logging} live={cfg.live_logging} dev={cfg.developer_options_enabled}"
        )
        return asdict(cfg)

    async def list_slots(self) -> Dict[str, Any]:
        return self._build_slots_dict()

    async def discover_running_games(self) -> List[Dict[str, Any]]:
        return self._discover_running_games_sync()

    async def get_diagnostics(self) -> Dict[str, Any]:
        layer_candidates = [
            _PLUGIN_DIR.parent / "vk_layer" / "build" / "libVkLayer_STEAM_QUICK_RESUME.so",
            Path("/usr/local/lib/libVkLayer_STEAM_QUICK_RESUME.so"),
            Path.home() / ".local" / "lib" / "libVkLayer_STEAM_QUICK_RESUME.so",
        ]
        layer_so = next((str(p) for p in layer_candidates if p.exists()), None)
        return {
            "layer_so_path": layer_so,
            "layer_installed": layer_so is not None,
            "tools": {
                "criu": shutil.which("criu"),
                "zstd": shutil.which("zstd"),
                "lz4": shutil.which("lz4"),
                "unshare": shutil.which("unshare"),
                "findmnt": shutil.which("findmnt"),
            },
            "snapshot_dir": str(self._store.root_dir),
            "health": self._build_health_dict(),
            "memory": self._build_memory_dict(),
            "storage": self._build_storage_dict(),
            "remote_sessions": discover_remote_sessions(),
            "running_games": self._discover_running_games_sync(),
        }

    async def get_health(self) -> Dict[str, Any]:
        return self._build_health_dict()

    async def cleanup_orphaned_snapshots(self) -> Dict[str, Any]:
        rep = cleanup_orphaned_snapshots(self._store.root_dir)
        self._dlog(
            f"Cleaned {len(rep.orphaned_slot_ids)} orphaned snapshot(s) "
            f"({rep.total_reclaimable_bytes} B freed; preserved {rep.cold_boot_recoverable_count} cold-boot recoverable)"
        )
        return asdict(rep)

    async def check_resume_preflight(
        self, app_id: str, required_raw_bytes: int = 0, exclude_sock_path: str = ""
    ) -> Dict[str, Any]:
        remote_sessions = discover_remote_sessions()
        conflict = check_same_app_conflict(
            app_id=app_id,
            remote_sessions=remote_sessions,
            exclude_sock_path=Path(exclude_sock_path) if exclude_sock_path else None,
        )
        other = find_running_steam_games(remote_sessions=remote_sessions, exclude_app_id=app_id)
        other_managed = other["managed_running"]
        other_unmanaged = other["unmanaged_running"]
        mem = check_resume_memory_headroom(required_raw_bytes)
        health = check_thermal_and_fan_health()

        reasons: List[str] = []
        if conflict.has_running_conflict:
            reasons.append(conflict.reason)
        if other_unmanaged:
            titles = ", ".join(g["title"] for g in other_unmanaged[:2])
            reasons.append(
                f"{titles} is currently running without Quick Resume enabled. "
                "Close it first before resuming (or enable Quick Resume for it in Supported Games)."
            )
        if not mem.allowed and not other_managed:
            # If another managed game is running, auto-suspending it will free its RAM first!
            reasons.append(mem.reason)
        if health.fan_control_present and not health.fan_control_healthy:
            reasons.append(health.fan_control_detail)

        allowed = (
            (not conflict.has_running_conflict)
            and (not other_unmanaged)
            and (mem.allowed or bool(other_managed))
            and health.fan_control_healthy
        )
        will_auto_suspend = bool(other_managed) and self._store.config.auto_suspend_on_switch
        needs_switch_confirm = bool(other_managed) and not self._store.config.auto_suspend_on_switch
        if needs_switch_confirm:
            titles = ", ".join(str(s.get("title", "active game")) for s in other_managed[:2])
            reasons.append(
                f"{titles} is currently running. Sleep it first before resuming, or enable Auto-Sleep on Switch."
            )

        return {
            "allowed": allowed,
            "reasons": reasons,
            "will_auto_suspend": will_auto_suspend,
            "needs_switch_confirm": needs_switch_confirm,
            "other_managed_running": [
                {"app_id": s.get("app_id"), "title": s.get("title"), "sock_path": s.get("sock_path")}
                for s in other_managed
            ],
            "other_unmanaged_running": other_unmanaged,
            "conflict": asdict(conflict),
            "memory": asdict(mem),
            "health": asdict(health),
        }

    def _evict_lru_for_incoming(
        self,
        incoming_bytes: int,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Check NVMe quota and optionally discard oldest suspended game(s) (both live proxy + disk)."""
        qcheck = self._store.check_quota_for_incoming(incoming_bytes=incoming_bytes)
        if qcheck["within_quota"]:
            return {"ok": True, "quota_full": False, "evicted_games": [], "quota_check": qcheck}

        if not force and not self._store.config.auto_lru_eviction:
            evict_names = [str(c.get("title") or c.get("slot_id")) for c in qcheck["evictable_slots"]]
            return {
                "ok": False,
                "quota_full": True,
                "evicted_games": [],
                "evictable_games": qcheck["evictable_slots"],
                "quota_check": qcheck,
                "message": (
                    f"NVMe snapshot quota is full ({qcheck['used_bytes'] / (1024**3):.1f} / "
                    f"{qcheck['quota_bytes'] / (1024**3):.1f} GiB). "
                    f"Discard oldest suspended game ({', '.join(evict_names[:2])}) or expand quota to continue."
                ),
            }

        remote_by_slot = {
            str(s["suspended_slot_id"]): s
            for s in discover_remote_sessions()
            if s.get("suspended_slot_id") and s.get("state") == "SUSPENDED"
        }
        evicted_games: List[str] = []
        for cand in qcheck["evictable_slots"]:
            sid = str(cand["slot_id"])
            title = str(cand.get("title") or sid)
            rsess = remote_by_slot.get(sid)
            if rsess and rsess.get("sock_path"):
                try:
                    RemoteCriuSessionClient(Path(str(rsess["sock_path"])), timeout=15.0).discard()
                    evicted_games.append(title)
                    continue
                except OSError:
                    pass
            if self._store.discard_slot(sid):
                evicted_games.append(title)
        if evicted_games:
            self._dlog(f"Auto-LRU quota eviction discarded oldest snapshot(s): {', '.join(evicted_games)}")
        return {"ok": True, "quota_full": False, "evicted_games": evicted_games, "quota_check": qcheck}

    async def suspend_remote_session(
        self,
        sock_path: str,
        codec: str = "",
        force_evict_lru: bool = False,
    ) -> Dict[str, Any]:
        chosen_codec = codec or self._store.config.compression or "zstd-fast"
        self._dlog(
            f"SUSPEND request: sock={Path(sock_path).name} codec={chosen_codec} force_lru={force_evict_lru}"
        )
        # Estimate incoming snapshot size (~2 GiB conservative estimate if quota is near-full)
        est_incoming = 0
        try:
            st = await asyncio.to_thread(lambda: RemoteCriuSessionClient(Path(sock_path), timeout=2.0).get_status())
            est_incoming = max(int(st.get("slot_compressed_bytes") or 0), 512 * 1024 * 1024)
        except OSError:
            est_incoming = 512 * 1024 * 1024

        lru_res = await asyncio.to_thread(self._evict_lru_for_incoming, est_incoming, bool(force_evict_lru))
        if not lru_res["ok"]:
            self._dlog(f"SUSPEND blocked (quota full): {lru_res['message']}")
            return {
                "ok": False,
                "quota_full": True,
                "evictable_games": lru_res.get("evictable_games", []),
                "message": lru_res["message"],
                "error_detail": lru_res["message"],
            }

        res = await asyncio.to_thread(
            lambda: RemoteCriuSessionClient(Path(sock_path)).suspend(codec=chosen_codec)
        )
        if lru_res.get("evicted_games"):
            res["evicted_games"] = lru_res["evicted_games"]
        self._dlog(
            f"SUSPEND result ({Path(sock_path).name}): ok={res.get('ok')} msg={res.get('message')} "
            f"evicted={lru_res.get('evicted_games', [])} err={str(res.get('error_detail', ''))[:300]}"
        )
        return res

    async def quick_suspend_active(self, force_evict_lru: bool = False) -> Dict[str, Any]:
        """One-press / controller-chord action to suspend the currently running SleepyMachine game."""
        sessions = await asyncio.to_thread(discover_remote_sessions)
        running = [s for s in sessions if s.get("state") == "RUNNING" and s.get("sock_path")]
        if not running:
            return {"ok": False, "message": "No running SleepyMachine game to suspend."}
        target = running[0]
        res = await self.suspend_remote_session(
            str(target["sock_path"]),
            codec=self._store.config.compression or "zstd-fast",
            force_evict_lru=force_evict_lru,
        )
        res["title"] = str(target.get("title") or "Game")
        res["sock_path"] = str(target["sock_path"])
        return res

    async def suspend_all_running(self) -> Dict[str, Any]:
        """Suspend every currently running SleepyMachine game (e.g. before shutdown/sleep)."""
        chosen_codec = self._store.config.compression or "zstd-fast"
        out = await asyncio.to_thread(suspend_all_running_sessions, chosen_codec)
        self._dlog(f"SUSPEND_ALL result: ok={out.ok} msg={out.message}")
        return asdict(out)

    async def get_power_hook_status(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_power_hooks_cached, True)

    async def install_power_hooks(self, enable: bool = True) -> Dict[str, Any]:
        hook_candidates = [
            _PLUGIN_DIR.parent / "scripts" / "sleepymachine-power-hook.py",
            Path(self._wrapper_path).resolve().parent / "sleepymachine-power-hook.py",
        ]
        hook_script = next((p for p in hook_candidates if p.is_file()), hook_candidates[0])
        res = await asyncio.to_thread(install_power_hooks, hook_script, bool(enable), self._user_home)
        self._power_hooks_cache = (0.0, {})
        self._store.update_config(auto_suspend_on_power_event=bool(enable))
        self._dlog(f"Power hooks updated (enable={enable}): {res}")
        return res

    async def reconcile_boot(self) -> Dict[str, Any]:
        return await asyncio.to_thread(reconcile_boot_state, self._store.root_dir)

    async def cold_resume_slot(self, slot_id: str) -> Dict[str, Any]:
        """Resume a persistent cold-boot-recoverable NVMe snapshot after a full reboot / shutdown."""
        self._dlog(f"COLD_RESUME request: slot_id={slot_id}")

        def _do_cold_resume() -> Dict[str, Any]:
            import tempfile
            from quick_resume_daemon.criu_session import (
                discover_live_display_env,
                is_cold_resume_in_progress,
            )

            slot = self._store.get_slot(slot_id)
            if slot is None:
                return {"ok": False, "message": f"Snapshot slot {slot_id} not found"}

            def _wait_in_progress_cold_decky(timeout_s: float = 60.0) -> Dict[str, Any]:
                w_deadline = time.monotonic() + timeout_s
                while time.monotonic() < w_deadline:
                    for rs in discover_remote_sessions():
                        if str(rs.get("app_id", "")) == str(slot.app_id) and rs.get("state") == "RUNNING":
                            return {
                                "ok": True,
                                "message": f"Resumed {slot.title}",
                                "pid": int(rs.get("pid") or 0),
                                "sock_path": str(rs.get("sock_path") or ""),
                                "auto_suspended_games": [],
                            }
                    if not is_cold_resume_in_progress(slot_id):
                        for rs in discover_remote_sessions():
                            if str(rs.get("app_id", "")) == str(slot.app_id) and rs.get("state") == "RUNNING":
                                return {
                                    "ok": True,
                                    "message": f"Resumed {slot.title}",
                                    "pid": int(rs.get("pid") or 0),
                                    "sock_path": str(rs.get("sock_path") or ""),
                                    "auto_suspended_games": [],
                                }
                        return {
                            "ok": False,
                            "in_progress": False,
                            "message": f"Previous cold-boot resume for {slot.title} did not complete — try resuming again.",
                        }
                    time.sleep(0.2)
                return {
                    "ok": False,
                    "in_progress": True,
                    "message": f"Cold-boot resume is still in progress for {slot.title} — please wait.",
                }

            if is_cold_resume_in_progress(slot_id):
                self._dlog(
                    f"COLD_RESUME coalesced: {slot_id} already resuming — waiting for active restore…"
                )
                return _wait_in_progress_cold_decky(60.0)

            # Respect Xbox Quick Switch: auto-suspend any currently running managed game first
            auto_suspended: List[str] = []
            if self._store.config.auto_suspend_on_switch:
                existing = discover_remote_sessions()
                other = find_running_steam_games(remote_sessions=existing, exclude_app_id=slot.app_id)
                if other.get("unmanaged_running"):
                    names = ", ".join(g.get("title", "Game") for g in other["unmanaged_running"])
                    return {
                        "ok": False,
                        "message": f"Close unmanaged running game ({names}) before resuming {slot.title}.",
                    }
                for rs in other.get("managed_running", []):
                    sres = RemoteCriuSessionClient(Path(str(rs["sock_path"])), timeout=120.0).suspend(
                        codec=self._store.config.compression or "zstd-fast"
                    )
                    if not sres.get("ok"):
                        return {
                            "ok": False,
                            "message": f"Could not auto-suspend {rs.get('title')}: {sres.get('message')}",
                        }
                    auto_suspended.append(str(rs.get("title") or rs.get("app_id")))

            wrap_py = Path(self._wrapper_path).resolve().parent / "sleepymachine_wrap.py"
            if not wrap_py.is_file():
                wrap_py = _PLUGIN_DIR.parent / "scripts" / "sleepymachine_wrap.py"
            if not wrap_py.is_file():
                return {"ok": False, "message": f"sleepymachine_wrap.py not found at {wrap_py}"}

            uid: Optional[int] = None
            gid: Optional[int] = None
            if os.geteuid() == 0:
                try:
                    st = self._user_home.stat()
                    if st.st_uid != 0:
                        uid = int(st.st_uid)
                        gid = int(st.st_gid)
                except OSError:
                    pass
            eff_uid = uid if uid is not None else os.getuid()
            env = dict(os.environ)
            env["HOME"] = str(self._user_home)
            env["XDG_RUNTIME_DIR"] = f"/run/user/{eff_uid}"
            bus_p = Path(f"/run/user/{eff_uid}/bus")
            if bus_p.exists():
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_p}"
            env["STEAM_QUICK_RESUME_STORE"] = str(self._store.root_dir)
            for k, v in discover_live_display_env(uid=eff_uid).items():
                env[k] = v

            ready_file = Path(tempfile.mktemp(prefix="sleepymachine-cold-ready-", dir="/tmp"))
            py_exe = resolve_python3_executable()
            cold_cmd = [
                py_exe,
                str(wrap_py),
                "--cold-resume-slot",
                slot_id,
                "--ready-file",
                str(ready_file),
            ]
            unit_name = f"sleepymachine-cold-{slot.app_id}-{int(time.time())}"
            sd_cmd: List[str] = [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                f"--unit={unit_name}",
                "--description=SleepyMachine Cold-Boot Resume Session",
            ]
            for ek in (
                "HOME",
                "XDG_RUNTIME_DIR",
                "DBUS_SESSION_BUS_ADDRESS",
                "STEAM_QUICK_RESUME_STORE",
                "DISPLAY",
                "WAYLAND_DISPLAY",
                "GAMESCOPE_WAYLAND_DISPLAY",
                "XAUTHORITY",
            ):
                ev = env.get(ek)
                if ev:
                    sd_cmd.append(f"--setenv={ek}={ev}")
            sd_cmd.append("--")
            sd_cmd.extend(cold_cmd)

            run_kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "timeout": 5.0,
                "env": env,
            }
            if uid is not None and gid is not None:
                run_kwargs["user"] = uid
                run_kwargs["group"] = gid

            launched_sd = False
            try:
                res_sd = subprocess.run(sd_cmd, **run_kwargs)
                launched_sd = res_sd.returncode == 0
            except (OSError, subprocess.SubprocessError):
                launched_sd = False

            if not launched_sd:
                popen_kwargs: Dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "start_new_session": True,
                    "close_fds": True,
                    "env": env,
                }
                if uid is not None and gid is not None:
                    popen_kwargs["user"] = uid
                    popen_kwargs["group"] = gid
                subprocess.Popen(cold_cmd, **popen_kwargs)

            deadline = time.monotonic() + 110.0
            while time.monotonic() < deadline:
                if ready_file.is_file():
                    try:
                        info = json.loads(ready_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        time.sleep(0.05)
                        continue
                    try:
                        ready_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if info.get("in_progress"):
                        return _wait_in_progress_cold_decky(60.0)
                    info["auto_suspended_games"] = auto_suspended
                    return info
                time.sleep(0.1)
            try:
                ready_file.unlink(missing_ok=True)
            except OSError:
                pass
            return {
                "ok": False,
                "message": f"Timed out waiting for cold-boot resume of {slot.title}",
                "error_detail": "Cold-boot session host did not report ready within 110s",
            }

        res = await asyncio.to_thread(_do_cold_resume)
        self._dlog(
            f"COLD_RESUME result ({slot_id}): ok={res.get('ok')} msg={res.get('message')} "
            f"err={str(res.get('error') or res.get('error_detail') or '')[:300]}"
        )
        return res

    async def resume_remote_session(self, sock_path: str) -> Dict[str, Any]:
        self._dlog(f"RESUME request: sock={Path(sock_path).name}")
        res = await asyncio.to_thread(
            lambda: RemoteCriuSessionClient(Path(sock_path)).resume()
        )
        self._dlog(
            f"RESUME result ({Path(sock_path).name}): ok={res.get('ok')} msg={res.get('message')} "
            f"err={str(res.get('error_detail', ''))[:300]}"
        )
        return res

    async def switch_and_resume_session(
        self,
        sock_path: str,
        auto_suspend_running: bool = True,
    ) -> Dict[str, Any]:
        """Auto-suspend any other active SleepyMachine game(s) first, then resume `sock_path`."""
        target = Path(sock_path)
        remote_sessions = await asyncio.to_thread(discover_remote_sessions)
        target_sess = next((s for s in remote_sessions if str(s.get("sock_path")) == str(target)), None)
        target_app = str(target_sess.get("app_id", "")) if target_sess else ""
        target_title = str(target_sess.get("title", target.name)) if target_sess else target.name

        other = await asyncio.to_thread(
            find_running_steam_games, remote_sessions, target_app
        )
        if other["unmanaged_running"]:
            titles = ", ".join(g["title"] for g in other["unmanaged_running"][:2])
            msg = f"Cannot resume {target_title} while unmanaged game {titles} is running. Close {titles} first."
            self._dlog(f"SWITCH BLOCKED: {msg}")
            return {"ok": False, "message": msg, "error_detail": msg}

        suspended_games: List[str] = []
        if auto_suspend_running and other["managed_running"]:
            chosen_codec = self._store.config.compression or "zstd-fast"
            for active in other["managed_running"]:
                asock = Path(str(active["sock_path"]))
                atitle = str(active.get("title", asock.name))
                self._dlog(f"QUICK SWITCH: auto-suspending {atitle} before resuming {target_title}…")
                sres = await asyncio.to_thread(
                    lambda s=asock, c=chosen_codec: RemoteCriuSessionClient(s, timeout=120.0).suspend(codec=c)
                )
                if not sres.get("ok"):
                    msg = f"Quick Switch failed while suspending {atitle}: {sres.get('message')}"
                    self._dlog(f"QUICK SWITCH ERROR: {msg} | {str(sres.get('error_detail', ''))[:300]}")
                    return {
                        "ok": False,
                        "message": msg,
                        "error_detail": str(sres.get("error_detail") or sres.get("message") or ""),
                    }
                suspended_games.append(atitle)

        self._dlog(f"QUICK SWITCH: resuming {target_title} (auto-suspended={suspended_games})…")
        rres = await asyncio.to_thread(
            lambda: RemoteCriuSessionClient(target, timeout=120.0).resume()
        )
        self._dlog(
            f"QUICK SWITCH resume result ({target_title}): ok={rres.get('ok')} msg={rres.get('message')}"
        )
        rres["auto_suspended_games"] = suspended_games
        return rres

    async def discard_remote_session(self, sock_path: str) -> Dict[str, Any]:
        self._dlog(f"DISCARD request: sock={Path(sock_path).name}")
        res = await asyncio.to_thread(
            lambda: RemoteCriuSessionClient(Path(sock_path)).discard()
        )
        self._dlog(f"DISCARD result ({Path(sock_path).name}): ok={res.get('ok')} msg={res.get('message')}")
        return res

    def _collect_active_live_game_logs(self) -> List[Dict[str, Any]]:
        """Return live game.log paths for currently active/suspended remote sessions."""
        extras: List[Dict[str, Any]] = []
        for sess in discover_remote_sessions():
            gpath = str(sess.get("game_log_path") or "")
            if gpath and Path(gpath).is_file():
                app_id = str(sess.get("app_id") or "0")
                sid = str(sess.get("session_id") or "session")
                extras.append(
                    {
                        "name": f"LIVE-{sid}-game.log",
                        "path": gpath,
                        "category": "live_game",
                        "app_id": app_id,
                    }
                )
        return extras

    async def list_logs(self) -> Dict[str, Any]:
        """List all persistent SleepyMachine logs plus live active game.log streams."""
        logs = list_persistent_logs(
            self._log_dir,
            extra_live_logs=self._collect_active_live_game_logs(),
        )
        latest_error = ""
        for entry in logs[:8]:
            tail = read_log_tail(Path(entry["path"]), max_lines=40, only_errors=True)
            if tail.get("last_error"):
                latest_error = f"[{entry['name']}] {tail['last_error']}"
                break
        return {
            "log_dir": str(self._log_dir),
            "logs": logs[:45],
            "latest_error": latest_error,
            "live_logging": bool(self._store.config.live_logging),
        }

    async def read_log(
        self,
        filename: str = "",
        max_lines: int = 250,
        only_errors: bool = False,
    ) -> Dict[str, Any]:
        """Read the tail of a persistent or live session log file."""
        live_extras = self._collect_active_live_game_logs()
        logs = list_persistent_logs(self._log_dir, extra_live_logs=live_extras)
        target_path: Optional[Path] = None
        if filename:
            safe_name = Path(filename).name
            live_match = next((e["path"] for e in live_extras if e["name"] == safe_name), None)
            if live_match and Path(live_match).is_file():
                target_path = Path(live_match)
            else:
                cand = self._log_dir / safe_name
                if cand.is_file():
                    target_path = cand
        if target_path is None and logs:
            target_path = Path(logs[0]["path"])
        if target_path is None:
            return {
                "ok": False,
                "name": "",
                "lines": ["No SleepyMachine logs found yet."],
                "total_lines": 0,
                "error_count": 0,
                "last_error": "",
                "text": "",
            }
        return read_log_tail(target_path, max_lines=max(20, min(1000, int(max_lines))), only_errors=bool(only_errors))

    async def clear_logs(self) -> Dict[str, Any]:
        """Clear all persistent log files so the current session starts with clean logs."""
        res = clear_persistent_logs(self._log_dir, clear_tmp_copies=True)
        self._dlog(
            f"Logs cleared by user (removed {res['removed_files']} file(s), "
            f"freed {res['freed_bytes']} bytes) — fresh session log started."
        )
        res["message"] = (
            f"Cleared {res['removed_files']} log file(s). Ready for fresh session logging."
        )
        return res

    async def export_diagnostic_report(self) -> Dict[str, Any]:
        """Bundle hardware, CRIU, session, Vulkan, live telemetry, and Decky logs into one text file."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        remote_sessions = discover_remote_sessions()
        sections: List[str] = []
        sections.append(f"=== SleepyMachine Diagnostic Report ({time.strftime('%Y-%m-%d %H:%M:%S')}) ===")
        sections.append(f"Kernel/Platform: {platform.platform()}")
        sections.append(f"Config: {json.dumps(asdict(self._store.config), indent=2)}")
        sections.append(f"Health: {json.dumps(self._build_health_dict(), indent=2)}")
        sections.append(f"Memory: {json.dumps(self._build_memory_dict(), indent=2)}")
        sections.append(f"Storage: {json.dumps(self._build_storage_dict(), indent=2)}")
        sections.append(f"Remote Sessions: {json.dumps(remote_sessions, indent=2)}")

        # Include tails of the latest live game.log, live telemetry, CRIU, session, game, wrapper, and decky logs
        logs = list_persistent_logs(
            self._log_dir,
            extra_live_logs=self._collect_active_live_game_logs(),
        )
        seen_cats: Dict[str, int] = {}
        included_paths: set[str] = set()
        for entry in logs:
            cat = entry["category"]
            limit = 3 if cat in ("live", "live_game") else 2
            if seen_cats.get(cat, 0) >= limit:
                continue
            seen_cats[cat] = seen_cats.get(cat, 0) + 1
            included_paths.add(str(entry["path"]))
            tail = read_log_tail(
                Path(entry["path"]),
                max_lines=220 if cat in ("live", "live_game", "session") else 140,
                only_errors=False,
            )
            sections.append(f"\n--- LOG: {entry['name']} ({entry['size_bytes']} bytes, errors={tail['error_count']}) ---")
            sections.append(tail["text"])

        # Always include the latest cold-boot recovery session log so it is never pushed out by newer logs
        for entry in logs:
            if "-cold-" in str(entry.get("name", "")) and str(entry["path"]) not in included_paths:
                tail = read_log_tail(Path(entry["path"]), max_lines=120, only_errors=False)
                sections.append(f"\n--- LOG: {entry['name']} ({entry['size_bytes']} bytes, errors={tail['error_count']}) ---")
                sections.append(tail["text"])
                break

        report_text = "\n".join(sections) + "\n"
        latest_path = self._log_dir / "latest-report.txt"
        latest_path.write_text(report_text, encoding="utf-8")

        desktop_dir = self._user_home / "Desktop"
        export_path = (desktop_dir / f"SleepyMachine-Report-{stamp}.txt") if desktop_dir.is_dir() else (self._log_dir / f"report-{stamp}.txt")
        try:
            export_path.write_text(report_text, encoding="utf-8")
        except OSError:
            export_path = latest_path

        if os.geteuid() == 0:
            try:
                st = self._user_home.stat()
                for p in (latest_path, export_path):
                    os.chown(p, st.st_uid, st.st_gid)
            except OSError:
                pass

        self._dlog(f"Exported diagnostic report to {export_path}")
        return {
            "ok": True,
            "path": str(export_path),
            "latest_path": str(latest_path),
            "size_bytes": len(report_text.encode("utf-8")),
            "text": report_text[-24000:],
        }

    async def copy_text_to_clipboard(self, text: str) -> Dict[str, Any]:
        """Copy text to Wayland/X11 clipboard using host clipboard utilities as fallback for Gaming Mode."""
        payload = str(text or "")
        if not payload:
            return {"ok": False, "method": "none", "message": "Nothing to copy"}

        # Detect active user env for wl-copy / xclip
        env = os.environ.copy()
        uid = 1000
        try:
            uid = self._user_home.stat().st_uid
        except OSError:
            pass
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DISPLAY", ":0")

        for tool, args in (
            ("wl-copy", ["wl-copy"]),
            ("xclip", ["xclip", "-selection", "clipboard"]),
            ("xsel", ["xsel", "--clipboard", "--input"]),
        ):
            if not shutil.which(tool):
                continue
            try:
                proc = subprocess.run(
                    args,
                    input=payload.encode("utf-8"),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                )
                if proc.returncode == 0:
                    return {"ok": True, "method": tool, "message": f"Copied via {tool}"}
            except (OSError, subprocess.SubprocessError):
                continue

        return {"ok": False, "method": "none", "message": "No system clipboard utility available"}

    async def check_game_safety(self, app_id: str, game_dir: str = "") -> Dict[str, Any]:
        verdict = self._guard.evaluate(
            game_dir=Path(game_dir) if game_dir else None,
            app_id=app_id,
        )
        return asdict(verdict)

    async def discard_slot(self, slot_id: str) -> bool:
        ok = self._store.discard_slot(slot_id)
        self._dlog(f"DISCARD slot_id={slot_id} ok={ok}")
        return ok

    async def suspend_game(
        self,
        pid: int,
        app_id: str,
        title: str,
        game_dir: str = "",
        socket_path: str = "",
    ) -> Dict[str, Any]:
        res = self._orchestrator.suspend_game(
            pid=pid,
            app_id=app_id,
            title=title,
            game_dir=Path(game_dir) if game_dir else None,
            socket_path=socket_path or None,
        )
        return asdict(res)

    async def resume_slot(self, slot_id: str) -> Dict[str, Any]:
        res = self._orchestrator.resume_slot(slot_id=slot_id)
        return asdict(res)

    async def get_installed_games(
        self,
        force_rescan: bool = False,
        live_launch_options: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Scan installed Steam libraries, classify Anti-Cheat safety, and merge ledger state."""
        games = self._library_scanner.scan_installed_games(
            force_rescan=bool(force_rescan),
            live_launch_options=live_launch_options,
        )
        supported_count = sum(1 for g in games if g.supported)
        enabled_count = sum(1 for g in games if g.enabled)
        unsupported_count = sum(1 for g in games if not g.supported)
        return {
            "wrapper_path": self._wrapper_path,
            "wrapper_exists": Path(self._wrapper_path).is_file(),
            "ledger_path": str(self._launch_manager.ledger_path),
            "counts": {
                "total": len(games),
                "supported": supported_count,
                "enabled": enabled_count,
                "unsupported": unsupported_count,
            },
            "games": [asdict(g) for g in games],
        }

    async def prepare_enable_game(
        self,
        app_id: str,
        current_launch_options: str = "",
        title: str = "",
    ) -> Dict[str, Any]:
        """Validate anti-cheat safety, merge wrapper non-destructively, and save Before/After."""
        aid = str(app_id).strip()
        if not aid or not aid.isdigit():
            return {"ok": False, "app_id": aid, "message": f"Invalid Steam AppID: {aid!r}"}

        game = self._library_scanner.find_game_by_appid(aid)
        if game is not None and not game.supported:
            return {
                "ok": False,
                "app_id": aid,
                "title": game.title,
                "enabled": False,
                "blocked_anticheat": True,
                "anticheat_vendors": list(game.anticheat_vendors),
                "message": game.support_reason,
            }

        # Double-check AppID directly against AntiCheatGuard even if game manifest wasn't found
        verdict = self._guard.evaluate(
            game_dir=Path(game.install_dir) if game and game.install_dir else None,
            app_id=aid,
        )
        if not verdict.allowed:
            return {
                "ok": False,
                "app_id": aid,
                "title": title or (game.title if game else f"AppID {aid}"),
                "enabled": False,
                "blocked_anticheat": True,
                "message": verdict.reason,
            }

        prev = self._launch_manager.get_record(aid)
        resolved_title = title or (game.title if game else f"AppID {aid}")
        rec = self._launch_manager.prepare_enable(
            app_id=aid,
            title=resolved_title,
            current_launch_options=current_launch_options or "",
            wrapper_path=self._wrapper_path,
        )
        self._dlog(
            f"ENABLE game {rec.title} (AppID {aid}): before={rec.before_launch_options!r} "
            f"after={rec.after_launch_options!r}"
        )
        return {
            "ok": True,
            "app_id": aid,
            "title": rec.title,
            "enabled": True,
            "before_launch_options": rec.before_launch_options,
            "after_launch_options": rec.after_launch_options,
            "previous_record": asdict(prev) if prev else None,
            "message": (
                f"Enabled Quick Resume for {rec.title} (existing launch options preserved)."
                if rec.before_launch_options.strip()
                else f"Enabled Quick Resume for {rec.title}."
            ),
        }

    async def prepare_disable_game(
        self,
        app_id: str,
        current_launch_options: str = "",
        title: str = "",
    ) -> Dict[str, Any]:
        """Remove ONLY SleepyMachine's wrapper and restore user's original/custom launch options."""
        aid = str(app_id).strip()
        if not aid or not aid.isdigit():
            return {"ok": False, "app_id": aid, "message": f"Invalid Steam AppID: {aid!r}"}

        prev = self._launch_manager.get_record(aid)
        game = self._library_scanner.find_game_by_appid(aid)
        resolved_title = title or (game.title if game else (prev.title if prev else f"AppID {aid}"))

        restored, rec = self._launch_manager.prepare_disable(
            app_id=aid,
            title=resolved_title,
            current_launch_options=current_launch_options or "",
        )
        self._dlog(
            f"DISABLE game {rec.title} (AppID {aid}): cur={current_launch_options!r} "
            f"restored={restored!r}"
        )
        return {
            "ok": True,
            "app_id": aid,
            "title": rec.title,
            "enabled": False,
            "restored_launch_options": restored,
            "before_launch_options": rec.before_launch_options,
            "after_launch_options": rec.after_launch_options,
            "previous_record": asdict(prev) if prev else None,
            "message": (
                f"Disabled Quick Resume for {rec.title} and restored your custom launch options."
                if restored.strip()
                else f"Disabled Quick Resume for {rec.title}."
            ),
        }

    async def rollback_launch_record(
        self,
        app_id: str,
        previous_record: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Roll back ledger state if SteamClient.Apps.SetAppLaunchOptions failed."""
        aid = str(app_id).strip()
        prev_obj: Optional[ManagedLaunchRecord] = None
        if isinstance(previous_record, dict):
            prev_obj = ManagedLaunchRecord(
                app_id=str(previous_record.get("app_id", aid)),
                title=str(previous_record.get("title", "")),
                enabled=bool(previous_record.get("enabled", False)),
                before_launch_options=str(previous_record.get("before_launch_options", "")),
                after_launch_options=str(previous_record.get("after_launch_options", "")),
                last_restored_launch_options=previous_record.get("last_restored_launch_options"),
                updated_at=float(previous_record.get("updated_at", 0.0)),
            )
        self._launch_manager.restore_record_snapshot(aid, prev_obj)
        self._dlog(
            f"ROLLBACK launch record for AppID {aid}: restored_enabled="
            f"{prev_obj.enabled if prev_obj is not None else None}"
        )
        return True

    async def get_launch_options_ledger(self) -> Dict[str, Any]:
        """Return all saved Before & After launch-option records."""
        records = self._launch_manager.list_records()
        return {
            "wrapper_path": self._wrapper_path,
            "wrapper_exists": Path(self._wrapper_path).is_file(),
            "ledger_path": str(self._launch_manager.ledger_path),
            "records": {aid: asdict(rec) for aid, rec in records.items()},
        }
