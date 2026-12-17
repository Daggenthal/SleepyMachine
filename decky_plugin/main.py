"""Decky Loader Python backend bridging QAM UI calls to quick_resume_daemon."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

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
from quick_resume_daemon.health_guard import (
    check_resume_memory_headroom,
    check_same_app_conflict,
    check_thermal_and_fan_health,
    cleanup_orphaned_snapshots,
    find_orphaned_snapshots,
    get_persistent_log_dir,
)
from quick_resume_daemon.ipc_client import LayerIpcClient
from quick_resume_daemon.orchestrator import QuickResumeOrchestrator
from quick_resume_daemon.session_server import RemoteCriuSessionClient, discover_remote_sessions
from quick_resume_daemon.snapshot_store import SnapshotStore
from quick_resume_daemon.storage_manager import benchmark_directory, inspect_storage
from quick_resume_daemon.vram_monitor import query_system_memory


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
        self._store = SnapshotStore(default_root)
        self._guard = AntiCheatGuard()
        self._orchestrator = QuickResumeOrchestrator(store=self._store, guard=self._guard)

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
            if rst.get("state") == "SUSPENDING" and rst.get("ipc_socket"):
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
        slots_out: List[Dict[str, Any]] = []
        for slot in self._store.list_slots():
            item = asdict(slot)
            item["compression_ratio"] = slot.compression_ratio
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

    def _build_health_dict(self) -> Dict[str, Any]:
        tf = check_thermal_and_fan_health()
        orph = find_orphaned_snapshots(self._store.root_dir)
        out = asdict(tf)
        out["orphaned_slots"] = orph.orphaned_slot_ids
        out["orphaned_reclaimable_bytes"] = orph.total_reclaimable_bytes
        out["persistent_log_dir"] = str(get_persistent_log_dir())
        return out

    async def get_dashboard(self) -> Dict[str, Any]:
        """Single-shot state load for the Decky QAM panel."""
        return {
            "memory": self._build_memory_dict(),
            "storage": self._build_storage_dict(),
            "health": self._build_health_dict(),
            "config": asdict(self._store.config),
            "slots": self._build_slots_dict(),
            "remote_sessions": discover_remote_sessions(),
            "running_games": self._discover_running_games_sync(),
        }

    async def get_system_memory(self) -> Dict[str, Any]:
        return self._build_memory_dict()

    async def get_storage_info(self, path: str = "") -> Dict[str, Any]:
        return self._build_storage_dict(path)

    async def run_disk_benchmark(self, sample_mb: int = 64) -> Dict[str, Any]:
        bench = benchmark_directory(self._store.root_dir, sample_mb=sample_mb)
        self._store.update_config(last_benchmark=bench)
        return asdict(bench)

    async def get_config(self) -> Dict[str, Any]:
        return asdict(self._store.config)

    async def set_config(
        self,
        quota_bytes: Optional[int] = None,
        compression: Optional[str] = None,
        developer_options_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        cfg = self._store.update_config(
            quota_bytes=quota_bytes,
            compression=compression,
            developer_options_enabled=developer_options_enabled,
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
        return asdict(rep)

    async def check_resume_preflight(
        self, app_id: str, required_raw_bytes: int = 0, exclude_sock_path: str = ""
    ) -> Dict[str, Any]:
        conflict = check_same_app_conflict(
            app_id=app_id,
            exclude_sock_path=Path(exclude_sock_path) if exclude_sock_path else None,
        )
        mem = check_resume_memory_headroom(required_raw_bytes)
        health = check_thermal_and_fan_health()
        allowed = (not conflict.has_running_conflict) and mem.allowed and health.fan_control_healthy
        reasons: List[str] = []
        if conflict.has_running_conflict:
            reasons.append(conflict.reason)
        if not mem.allowed:
            reasons.append(mem.reason)
        if health.fan_control_present and not health.fan_control_healthy:
            reasons.append(health.fan_control_detail)
        return {
            "allowed": allowed,
            "reasons": reasons,
            "conflict": asdict(conflict),
            "memory": asdict(mem),
            "health": asdict(health),
        }

    async def suspend_remote_session(self, sock_path: str, codec: str = "") -> Dict[str, Any]:
        chosen_codec = codec or self._store.config.compression or "zstd-1"
        return RemoteCriuSessionClient(Path(sock_path)).suspend(codec=chosen_codec)

    async def resume_remote_session(self, sock_path: str) -> Dict[str, Any]:
        return RemoteCriuSessionClient(Path(sock_path)).resume()

    async def discard_remote_session(self, sock_path: str) -> Dict[str, Any]:
        return RemoteCriuSessionClient(Path(sock_path)).discard()

    async def check_game_safety(self, app_id: str, game_dir: str = "") -> Dict[str, Any]:
        verdict = self._guard.evaluate(
            game_dir=Path(game_dir) if game_dir else None,
            app_id=app_id,
        )
        return asdict(verdict)

    async def discard_slot(self, slot_id: str) -> bool:
        return self._store.discard_slot(slot_id)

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
