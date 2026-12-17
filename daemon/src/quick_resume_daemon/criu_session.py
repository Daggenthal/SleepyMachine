"""Full CRIU Close-and-Reopen game session manager.

Combines:
  - `GameProxyBundle` (Wayland + X11/Xauthority + PipeWire + PulseAudio + D-Bus)
  - `X11WindowController` (withdraw window on suspend, map/raise on resume)
  - `LayerIpcClient` (`VK_LAYER_STEAM_QUICK_RESUME` FREEZE / THAW)
  - `SnapshotStore` (`zstd-1` / `lz4` compressed NVMe slots + quota enforcement)
  - `sqr_criu_helper.sh` (root mount-ns launch, `criu dump`, `criu restore` with
    `CLONE_NEWTIME` and exact 1-to-1 `SCM_RIGHTS` `--inherit-fd fd[N]:socket:[INO]`)
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

from .criu_controller import compute_restore_clock_offset
from .health_guard import (
    check_resume_memory_headroom,
    check_same_app_conflict,
    check_thermal_and_fan_health,
    get_persistent_log_dir,
    prune_old_logs,
)
from .ipc_client import IpcStatus, LayerIpcClient, LifecycleState
from .snapshot_store import SnapshotSlot, SnapshotStore, StageTimingsMs
from .steam_ipc_proxy import SteamIpcProxy
from .wayland_proxy import (
    GameProxyBundle,
    find_tree_connected_unix_stream_inodes,
    find_tree_external_char_devices,
    find_tree_nonblock_socket_inodes,
)
from .x11_window import (
    _collect_tree_pids,
    find_windows_for_pid,
    get_window_pid,
    hide_windows,
    list_client_windows,
    show_windows,
)


def default_helper_path() -> Path:
    return Path(__file__).resolve().parents[3] / "scripts" / "sqr_criu_helper.sh"


def default_layer_build_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "vk_layer" / "build"


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Check zombie state
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        rparen = stat.rfind(")")
        if rparen >= 0:
            state = stat[rparen + 2 :].split()[0]
            if state == "Z":
                return False
    except OSError:
        return False
    return True


class PrivilegedCriuRunner:
    """Invokes `sqr_criu_helper.sh` directly as root or passwordlessly via `sudo -n`."""

    def __init__(self, helper_path: Optional[Path] = None) -> None:
        self.helper_path = Path(helper_path or default_helper_path()).resolve()

    def is_available(self) -> bool:
        if not self.helper_path.is_file():
            return False
        if os.geteuid() == 0:
            return True
        try:
            res = subprocess.run(
                ["sudo", "-n", "-l", str(self.helper_path)],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def run(self, args: Sequence[str], timeout: float = 120.0) -> Dict[str, Any]:
        cmd: List[str] = []
        if os.geteuid() != 0:
            cmd.extend(["sudo", "-n"])
        cmd.append(str(self.helper_path))
        cmd.extend(args)

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        # Parse last JSON line on stdout
        stdout_lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        for line in reversed(stdout_lines):
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        return data
                except json.JSONDecodeError:
                    pass
        return {
            "ok": False,
            "returncode": res.returncode,
            "error": res.stderr.strip() or res.stdout.strip() or f"helper exited {res.returncode}",
        }


@dataclass
class SuspendOutcome:
    ok: bool
    message: str
    slot: Optional[SnapshotSlot] = None
    process_exited: bool = False
    window_ids_hidden: List[int] = field(default_factory=list)
    dumped_inodes: List[int] = field(default_factory=list)
    vram_evicted_bytes: int = 0
    raw_bytes: int = 0
    compressed_bytes: int = 0
    compression_ratio: float = 1.0
    timings: StageTimingsMs = field(default_factory=StageTimingsMs)
    error_detail: str = ""


@dataclass
class ResumeOutcome:
    ok: bool
    message: str
    pid: int = 0
    first_frame_ms: float = 0.0
    timings: StageTimingsMs = field(default_factory=StageTimingsMs)
    window_ids_shown: List[int] = field(default_factory=list)
    error_detail: str = ""


class CriuGameSession:
    """Manages one game launched inside a CRIU-ready namespace + stateful proxy bundle."""

    def __init__(
        self,
        title: str,
        app_id: str,
        cwd: Path,
        session_dir: Path,
        runner: Optional[PrivilegedCriuRunner] = None,
        layer_build_dir: Optional[Path] = None,
        upstream_display: Optional[str] = None,
        upstream_wayland: Optional[str] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.title = title
        self.app_id = app_id
        self.cwd = Path(cwd)
        self.session_dir = Path(session_dir)
        self.runner = runner or PrivilegedCriuRunner()
        self.layer_build_dir = Path(layer_build_dir or default_layer_build_dir())
        self.upstream_display = upstream_display or os.environ.get("DISPLAY") or ":0"
        self.upstream_wayland = upstream_wayland or os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        self._log_fn = log_fn

        self.uid = os.getuid()
        self.gid = os.getgid()
        self.ipc_socket = self.session_dir / "layer.sock"
        self.layer_socks_dir = self.session_dir / "layer_socks"
        self.game_log = self.session_dir / "game.log"

        self.bundle = GameProxyBundle(
            session_dir=self.session_dir / "proxies",
            uid=self.uid,
            upstream_display=self.upstream_display,
            upstream_wayland=self.upstream_wayland,
        )
        self.steam_proxy = SteamIpcProxy(
            shim_path=self.layer_build_dir / "libsqr_steam_shim.so",
            on_external_stop=self._handle_steam_stop,
        )

        self.pid: int = 0
        self.ns_pid: int = 2
        self.launcher_pid: int = 0
        self.state: str = "NEW"  # NEW | RUNNING | SUSPENDED | CLOSED
        self.suspended_slot_id: Optional[str] = None
        self.suspended_at_monotonic: float = 0.0
        self.hidden_window_ids: List[int] = []
        self._pre_launch_windows: Set[int] = set()
        self.dumped_inodes: Set[int] = set()
        self.dumped_nonblock_inodes: Set[int] = set()
        self.dumped_ext_devs: List[Dict[str, Any]] = []
        self.had_unproxied_sockets: bool = False
        self._frozen_layer_sockets: List[Path] = []
        self.pre_suspend_present_count: int = 0
        self.session_sock_path: Optional[Path] = None
        self.persistent_log_path: Optional[Path] = None
        self.last_slot_raw_bytes: int = 0
        self.last_slot_compressed_bytes: int = 0
        self.last_slot_vram_evicted_bytes: int = 0
        self.last_compression_mb_per_sec: float = 0.0
        self.suspended_at_wall: float = 0.0
        self.game_on_microsd: bool = False
        self._op_progress: Dict[str, Any] = {
            "active": False,
            "operation": "",
            "stage": "",
            "stage_label": "",
            "stage_index": 0,
            "stage_total": 3,
            "started_at": 0.0,
            "est_total_sec": 0.0,
            "vram_bytes": 0,
            "raw_bytes": 0,
            "compressed_bytes": 0,
            "compression_mb_per_sec": 0.0,
        }

    def _set_progress(
        self,
        *,
        active: bool,
        operation: str = "",
        stage: str = "",
        stage_label: str = "",
        stage_index: int = 0,
        stage_total: int = 3,
        started_at: Optional[float] = None,
        est_total_sec: Optional[float] = None,
        vram_bytes: Optional[int] = None,
        raw_bytes: Optional[int] = None,
        compressed_bytes: Optional[int] = None,
        compression_mb_per_sec: Optional[float] = None,
    ) -> None:
        cur = dict(self._op_progress)
        cur["active"] = active
        if operation or not active:
            cur["operation"] = operation
        cur["stage"] = stage
        cur["stage_label"] = stage_label
        cur["stage_index"] = stage_index
        cur["stage_total"] = stage_total
        if started_at is not None:
            cur["started_at"] = started_at
        if est_total_sec is not None:
            cur["est_total_sec"] = max(0.5, float(est_total_sec))
        if vram_bytes is not None:
            cur["vram_bytes"] = int(vram_bytes)
        if raw_bytes is not None:
            cur["raw_bytes"] = int(raw_bytes)
        if compressed_bytes is not None:
            cur["compressed_bytes"] = int(compressed_bytes)
        if compression_mb_per_sec is not None:
            cur["compression_mb_per_sec"] = round(float(compression_mb_per_sec), 1)
        self._op_progress = cur

    def get_progress_snapshot(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot of live Suspend/Resume progress & ETA."""
        snap = dict(self._op_progress)
        if snap.get("active") and snap.get("started_at", 0.0) > 0:
            elapsed = max(0.0, time.monotonic() - float(snap["started_at"]))
            est = max(1.0, float(snap.get("est_total_sec") or 1.0))
            stage_idx = int(snap.get("stage_index") or 1)
            stage_tot = max(1, int(snap.get("stage_total") or 3))
            # Blend time-based progress with stage floor so the bar advances smoothly without stalling at 100%
            time_pct = min(96.0, (elapsed / est) * 100.0)
            stage_floor = ((stage_idx - 1) / stage_tot) * 90.0
            stage_ceil = min(97.0, (stage_idx / stage_tot) * 96.0)
            pct = int(max(stage_floor + 3.0, min(stage_ceil, time_pct)))
            eta = max(0.0, est - elapsed)
            snap["elapsed_sec"] = round(elapsed, 1)
            snap["eta_sec"] = round(eta, 1)
            snap["progress_pct"] = max(1, min(99, pct))
        else:
            snap["elapsed_sec"] = 0.0
            snap["eta_sec"] = 0.0
            snap["progress_pct"] = 100 if snap.get("stage") == "done" else 0
        return snap

    def discover_live_layer_sockets(self) -> List[tuple[Path, Any]]:
        """Discover all live VK_LAYER_STEAM_QUICK_RESUME IPC sockets in this session (multi-process Proton safe)."""
        candidates: List[Path] = []
        if self.layer_socks_dir.is_dir():
            candidates.extend(sorted(self.layer_socks_dir.glob("*.sock")))
        if self.ipc_socket.exists() and self.ipc_socket not in candidates:
            candidates.append(self.ipc_socket)

        live: List[tuple[Path, Any]] = []
        for sock_path in candidates:
            try:
                resp = LayerIpcClient(sock_path, timeout_seconds=1.5).get_status()
                if resp.layer_status is not None:
                    live.append((sock_path, resp.layer_status))
                    continue
            except (ConnectionRefusedError, FileNotFoundError):
                # Prune stale sockets from short-lived Wine helper processes that already exited
                if sock_path.parent == self.layer_socks_dir:
                    try:
                        sock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            except OSError:
                # Socket may just be busy (e.g. mid-FREEZE/THAW) — never unlink it!
                pass
        return live

    def refresh_primary_layer_socket(self) -> Path:
        """Select the main rendering process's layer socket (prefers swapchains > devices > VRAM)."""
        live = self.discover_live_layer_sockets()
        if not live:
            return self.ipc_socket
        live.sort(
            key=lambda item: (
                item[1].tracked_swapchains > 0,
                item[1].tracked_devices > 0,
                item[1].tracked_vram_bytes,
                item[1].present_count,
            ),
            reverse=True,
        )
        self.ipc_socket = live[0][0]
        return self.ipc_socket

    def _log(self, msg: str) -> None:
        if self._log_fn:
            self._log_fn(msg)

    def _handle_steam_stop(self) -> None:
        """Called when Steam kills our sentinel PID (user clicked 'Stop' in Steam)."""
        if self.state != "RUNNING":
            return
        self._log(f"Steam clicked 'Stop' — closing {self.title} (PID {self.pid}) cleanly…")
        self.terminate()

    def launch(
        self,
        cmd: Sequence[str],
        use_zink: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
        wait_ipc_timeout: float = 20.0,
    ) -> int:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.session_dir, 0o755)
        self.layer_socks_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.layer_socks_dir, 0o777)
        for old_s in self.layer_socks_dir.glob("*.sock"):
            try:
                old_s.unlink()
            except OSError:
                pass
        if self.ipc_socket.exists():
            self.ipc_socket.unlink()

        proxy_env = self.bundle.start()
        self._log(
            f"Started GameProxyBundle ({', '.join(sorted(self.bundle.proxies.keys()))}) "
            f"DISPLAY={proxy_env.get('DISPLAY', 'none')}"
        )

        env = os.environ.copy()
        env.update(proxy_env)
        env["VK_ADD_IMPLICIT_LAYER_PATH"] = str(self.layer_build_dir)
        env["STEAM_QUICK_RESUME"] = "1"
        env["STEAM_QUICK_RESUME_SOCK_DIR"] = str(self.layer_socks_dir)
        env["STEAM_QUICK_RESUME_SOCK"] = str(self.ipc_socket)
        env.setdefault("STEAM_QUICK_RESUME_LOG", "info")
        if self.app_id and self.app_id != "0":
            env["SteamAppId"] = self.app_id
            env["SteamGameId"] = self.app_id
            env["STEAM_COMPAT_INSTALL_PATH"] = str(self.cwd)
        if use_zink:
            env["__GLX_VENDOR_LIBRARY_NAME"] = "mesa"
            env["MESA_LOADER_DRIVER_OVERRIDE"] = "zink"
        # Route audio through PulseAudio proxy (pipewire-pulse) so audio streams survive CRIU
        # without losing shared pipewire-memfd mappings across checkpoint/restore.
        if "pulse" in self.bundle.proxies:
            env.setdefault("ALSOFT_DRIVERS", "pulse")
            env.setdefault("SDL_AUDIODRIVER", "pulseaudio")
        # Route Steamworks IPC (`127.0.0.1:57343`) through SteamIpcProxy so Steam stops showing
        # "Playing" / stops counting playtime while suspended and reconnects cleanly on resume!
        if self.steam_proxy.shim_path.is_file() and self.steam_proxy.is_upstream_steam_listening():
            steam_env = self.steam_proxy.start()
            if steam_env:
                env["SQR_STEAM_IPC_PROXY_PORT"] = steam_env["SQR_STEAM_IPC_PROXY_PORT"]
                env["SQR_STEAM_IPC_UPSTREAM_PORT"] = steam_env["SQR_STEAM_IPC_UPSTREAM_PORT"]
                existing_preload = env.get("LD_PRELOAD", "").strip()
                shim_str = steam_env["SQR_STEAM_SHIM_PATH"]
                env["LD_PRELOAD"] = f"{shim_str}:{existing_preload}" if existing_preload else shim_str
                self._log(
                    f"Started SteamIpcProxy on 127.0.0.1:{steam_env['SQR_STEAM_IPC_PROXY_PORT']} "
                    "(ephemeral sentinel PID + clean Steam suspend/reconnect)"
                )
        if extra_env:
            env.update(extra_env)

        env_file = self.session_dir / "launch_env.json"
        env_file.write_text(json.dumps(env), encoding="utf-8")
        os.chmod(env_file, 0o600)

        self._pre_launch_windows = set(list_client_windows(display=self.upstream_display))

        res = self.runner.run(
            [
                "launch",
                "--uid", str(self.uid),
                "--gid", str(self.gid),
                "--cwd", str(self.cwd),
                "--env-file", str(env_file),
                "--delete-env-file",
                "--log-file", str(self.game_log),
                "--",
                *[str(c) for c in cmd],
            ],
            timeout=15.0,
        )
        if not res.get("ok"):
            self.bundle.stop_all()
            raise RuntimeError(f"Failed to launch {self.title} via CRIU helper: {res.get('error')}")

        self.pid = int(res.get("pid", 0))
        self.ns_pid = int(res.get("ns_pid", 2))
        self.launcher_pid = self.pid
        self._log(
            f"Launched {self.title} in isolated PID+mount ns (host PID {self.pid}, ns PID {self.ns_pid}); "
            "waiting for Vulkan layer IPC…"
        )

        deadline = time.monotonic() + wait_ipc_timeout
        while time.monotonic() < deadline:
            live = self.discover_live_layer_sockets()
            if live:
                primary_sock = self.refresh_primary_layer_socket()
                st_obj = dict(live).get(primary_sock) or live[0][1]
                self.state = "RUNNING"
                self._log(
                    f"Connected to {self.title} layer IPC (host PID {self.pid}, ns PID {st_obj.pid}, sock={primary_sock.name})"
                )
                return self.pid
            time.sleep(0.1)

        log_tail = ""
        if self.game_log.is_file():
            log_tail = self.game_log.read_text(encoding="utf-8", errors="replace")[-1500:]
        self.terminate()
        raise RuntimeError(f"Timed out waiting for Vulkan layer socket {self.ipc_socket}.\n{log_tail}")

    def suspend_to_disk(
        self,
        store: SnapshotStore,
        codec: Optional[str] = None,
        game_on_microsd: bool = False,
    ) -> SuspendOutcome:
        if self.state != "RUNNING" or self.pid <= 0:
            return SuspendOutcome(ok=False, message=f"Session is not running (state={self.state})")

        timings = StageTimingsMs()
        live_layers = self.discover_live_layer_sockets()
        if not live_layers:
            return SuspendOutcome(ok=False, message=f"No live Vulkan layer IPC sockets found for {self.title}")
        primary_sock = self.refresh_primary_layer_socket()

        # 1. Discover X11 windows BEFORE freeze/dump (supports both host PID & ALL child PID-ns _NET_WM_PIDs!)
        layer_ns_pids = [int(ls.pid) for _, ls in live_layers if int(getattr(ls, "pid", 0) or 0) > 1]
        win_ids = find_windows_for_pid(
            self.pid,
            display=self.upstream_display,
            extra_pids=[self.ns_pid, *layer_ns_pids],
        )
        if not win_ids:
            # Safe fallback: only include newly-opened windows whose _NET_WM_PID is NOT a live host
            # process outside our game tree (never accidentally withdraw the Desktop Tester, Konsole, etc.!)
            host_tree = _collect_tree_pids(self.pid, include_ns_pids=False)
            now_wins = set(list_client_windows(display=self.upstream_display))
            candidates = sorted(now_wins - self._pre_launch_windows)
            filtered: List[int] = []
            for wid in candidates:
                wpid = get_window_pid(wid, display=self.upstream_display)
                if wpid is not None and wpid not in host_tree and is_pid_alive(wpid):
                    # Verify this isn't a low namespace PID colliding with a system daemon (host PID > 500 is desktop app)
                    if wpid > 500:
                        continue
                filtered.append(wid)
            win_ids = filtered
        self._log(
            f"Detected {len(win_ids)} X11 window(s) for PID {self.pid} (ns={self.ns_pid}): "
            f"{[hex(w) for w in win_ids]} | live Vulkan processes={len(live_layers)}"
        )

        # Mark SUSPENDING BEFORE FREEZE so Desktop Tester / Decky / session_server stop polling
        # `layer-*.sock` immediately — eliminating the CRIU "Runaway socket" dump race!
        self.state = "SUSPENDING"
        self.game_on_microsd = bool(game_on_microsd)

        # Estimate total suspend duration from live VRAM + RSS so UI can show a live countdown
        est_vram = sum(int(getattr(ls, "tracked_vram_bytes", 0) or 0) for _, ls in live_layers)
        est_ram_gb = max(0.5, (est_vram * 2.1) / (1024 ** 3))
        est_vram_gb = est_vram / (1024 ** 3)
        est_total_sec = max(1.8, (est_vram_gb / 0.42) + (est_ram_gb / 1.9) + (est_ram_gb / 1.15))
        op_t0 = time.monotonic()
        vram_lbl = f" ({est_vram / (1024 ** 3):.1f} GiB VRAM)" if est_vram >= 100 * 1024 * 1024 else ""
        self._set_progress(
            active=True,
            operation="suspend",
            stage="gpu_freeze",
            stage_label=f"Saving GPU state{vram_lbl}…",
            stage_index=1,
            stage_total=3,
            started_at=op_t0,
            est_total_sec=est_total_sec,
            vram_bytes=est_vram,
            raw_bytes=0,
            compressed_bytes=0,
            compression_mb_per_sec=0.0,
        )

        # 2. FREEZE ALL live Vulkan layer processes in this session (e.g. Proton helper + game .exe)
        t_freeze0 = time.perf_counter()
        frozen_sockets: List[Path] = []
        vram_evicted = 0
        primary_presents = 0
        for sock_path, _ls in live_layers:
            c = LayerIpcClient(sock_path, timeout_seconds=45.0)
            try:
                fr = c.freeze()
            except OSError as exc:
                for fs in frozen_sockets:
                    try:
                        LayerIpcClient(fs, timeout_seconds=30.0).thaw()
                    except OSError:
                        pass
                self._set_progress(active=False, stage="failed", stage_label="Suspend failed during GPU save")
                self.state = "RUNNING"
                return SuspendOutcome(ok=False, message=f"Layer FREEZE IPC failed on {sock_path.name}: {exc}")

            if fr.status != IpcStatus.OK or fr.layer_status is None or fr.layer_status.open_drm_fds != 0:
                try:
                    c.abort_freeze()
                except OSError:
                    pass
                for fs in frozen_sockets:
                    try:
                        LayerIpcClient(fs, timeout_seconds=30.0).thaw()
                    except OSError:
                        pass
                self._set_progress(active=False, stage="failed", stage_label="Suspend failed during GPU save")
                self.state = "RUNNING"
                return SuspendOutcome(
                    ok=False,
                    message=(
                        f"Layer FREEZE failed on {sock_path.name} "
                        f"(status={fr.status.name}, drm_fds={fr.layer_status.open_drm_fds if fr.layer_status else '?'})"
                    ),
                    timings=timings,
                )
            frozen_sockets.append(sock_path)
            vram_evicted += fr.layer_status.evicted_host_bytes
            if sock_path == primary_sock:
                primary_presents = fr.layer_status.present_count

        timings.freeze_ms = round((time.perf_counter() - t_freeze0) * 1000.0, 2)
        self._frozen_layer_sockets = frozen_sockets
        self.pre_suspend_present_count = primary_presents
        self._set_progress(
            active=True,
            operation="suspend",
            stage="criu_dump",
            stage_label="Saving game memory to NVMe…",
            stage_index=2,
            stage_total=3,
            vram_bytes=vram_evicted,
        )

        # 3. Pause all proxies FIRST (so hide_windows X11 events are buffered in proxy, NOT dropped in old kernel socket queue!)
        proxy_summary = self.bundle.pause_all()
        old_sentinel = self.steam_proxy.pause_and_disconnect_steam()
        if old_sentinel:
            self._log(f"Disconnected Steamworks IPC & stopped sentinel PID {old_sentinel} (Steam -> Not Playing).")
        # Give any in-flight layer IPC status poll 100ms to finish & close before CRIU scans sockets
        time.sleep(0.10)

        # 4. Withdraw X11 window(s) so the game vanishes immediately from screen & taskbar
        if os.environ.get("SQR_SKIP_HIDE_WINDOW") != "1":
            hidden_count = hide_windows(win_ids, display=self.upstream_display)
            self.hidden_window_ids = list(win_ids)
            if hidden_count:
                self._log(f"Withdrew {hidden_count} X11 window(s) from screen & taskbar.")
        else:
            self.hidden_window_ids = []

        # 5. Gather every connected AF_UNIX SOCK_STREAM inode, O_NONBLOCK flags, & external char devices (/dev/hidraw*)
        proxied_inodes = set(self.bundle.get_all_proxied_client_inodes())
        tree_inodes = set(find_tree_connected_unix_stream_inodes(self.pid))
        nonblock_inodes = find_tree_nonblock_socket_inodes(self.pid)
        ext_devs = find_tree_external_char_devices(self.pid)
        all_external_inodes = sorted(proxied_inodes | tree_inodes)
        unproxied = sorted(tree_inodes - proxied_inodes)
        self._log(
            f"Paused proxies: { {k: len(v) for k, v in proxy_summary.items() if v} } "
            f"(total external unix sockets={len(all_external_inodes)}, nonblock={len(nonblock_inodes & proxied_inodes)}, "
            f"unproxied={len(unproxied)}, ext_char_devs={len(ext_devs)})"
        )

        # 5. Register SnapshotSlot in NVMe store
        slot_id = f"app_{self.app_id}_{int(time.time())}"
        slot = store.register_slot(
            slot_id=slot_id,
            app_id=self.app_id,
            title=self.title,
            pid=self.pid,
            size_bytes=0,
            game_on_microsd=game_on_microsd,
        )
        slot.vram_evicted_bytes = vram_evicted
        if all_external_inodes:
            slot.wayland_inode = all_external_inodes[0]
        images_dir = Path(slot.images_dir)
        criu_plugins_dir = self.layer_build_dir / "criu_plugins"
        if criu_plugins_dir.is_dir():
            empty_plugins_dir = criu_plugins_dir
        else:
            empty_plugins_dir = images_dir.parent / "empty_plugins"
            empty_plugins_dir.mkdir(parents=True, exist_ok=True)

        self.suspended_at_monotonic = time.monotonic()
        slot.suspended_at_monotonic = self.suspended_at_monotonic

        # 6. Run privileged `criu dump` (exits/kills the game process upon success -> 0 RAM, 0 VRAM!)
        dump_args = [
            "dump",
            "--pid", str(self.pid),
            "--ns-pid", str(self.ns_pid),
            "--images-dir", str(images_dir),
            "--empty-plugins-dir", str(empty_plugins_dir),
            "--chown-uid", str(self.uid),
            "--chown-gid", str(self.gid),
        ]
        if unproxied:
            dump_args.append("--ext-unix-sk")
        for ino in all_external_inodes:
            dump_args.extend(["--external", f"unix[{ino}]"])

        dump_res = self.runner.run(dump_args, timeout=120.0)
        timings.criu_dump_ms = float(dump_res.get("criu_dump_ms", 0.0))

        if not dump_res.get("ok"):
            err_detail = str(dump_res.get("dump_log_errors") or dump_res.get("stderr") or dump_res.get("error") or "")
            # Clean rollback: discard failed slot first so disk space never leaks, then resume proxies & thaw!
            self._log(f"criu dump failed (rc={dump_res.get('returncode', -1)}): {err_detail[-600:]}")
            self._log(f"criu dump failed — rolling back and resuming {self.title} cleanly…")
            store.discard_slot(slot_id)
            self.steam_proxy.reconnect_and_resume()
            self.bundle.resume_all()
            for fs in self._frozen_layer_sockets:
                try:
                    LayerIpcClient(fs, timeout_seconds=45.0).thaw()
                except OSError as exc:
                    self._log(f"Rollback THAW IPC warning on {fs.name}: {exc}")
            self._frozen_layer_sockets = []
            try:
                show_windows(self.hidden_window_ids, display=self.upstream_display)
            except Exception as exc:
                self._log(f"Rollback show_windows warning: {exc}")
            self.hidden_window_ids = []
            if self.pid > 0 and is_pid_alive(self.pid):
                self.state = "RUNNING"
            else:
                self._log(f"Game PID {self.pid} exited during rollback — closing session cleanly.")
                self.terminate()
            self._set_progress(active=False, stage="failed", stage_label="Suspend failed — rolled back")
            return SuspendOutcome(
                ok=False,
                message=f"criu dump failed (rc={dump_res.get('returncode', -1)})",
                timings=timings,
                error_detail=err_detail,
            )

        # Verify process has genuinely exited (0 RAM / 0 VRAM)
        wait_gone_deadline = time.monotonic() + 2.0
        while is_pid_alive(self.pid) and time.monotonic() < wait_gone_deadline:
            time.sleep(0.02)
        proc_gone = not is_pid_alive(self.pid)

        # 7. Stream-compress CRIU checkpoint images to NVMe & enforce quota
        dbg_dir_env = os.environ.get("SQR_CRIU_DEBUG_DIR")
        if dbg_dir_env:
            dbg_p = Path(dbg_dir_env)
            dbg_p.mkdir(parents=True, exist_ok=True)
            if (images_dir / "dump.log").is_file():
                shutil.copy2(images_dir / "dump.log", dbg_p / "dump.log")
        if codec:
            store.update_config(compression=codec)
        eff_codec = codec or store.config.compression or "zstd-1"
        self._set_progress(
            active=True,
            operation="suspend",
            stage="compress",
            stage_label=f"Compressing snapshot to NVMe ({eff_codec})…",
            stage_index=3,
            stage_total=3,
        )
        slot.timings = timings
        store.save_slot(slot)
        slot = store.compress_slot(slot_id, remove_raw_images=True)
        timings = slot.timings

        comp_mbps = (
            (slot.raw_bytes / (1024 * 1024)) / (timings.compress_ms / 1000.0)
            if timings.compress_ms > 0
            else 0.0
        )
        self.dumped_inodes = proxied_inodes
        self.dumped_nonblock_inodes = nonblock_inodes & proxied_inodes
        self.dumped_ext_devs = ext_devs
        self.had_unproxied_sockets = bool(unproxied)
        self.suspended_slot_id = slot.slot_id
        self.last_slot_raw_bytes = slot.raw_bytes
        self.last_slot_compressed_bytes = slot.size_bytes
        self.last_slot_vram_evicted_bytes = vram_evicted
        self.last_compression_mb_per_sec = round(comp_mbps, 1)
        self.suspended_at_wall = time.time()
        self.state = "SUSPENDED"
        self._set_progress(
            active=False,
            operation="suspend",
            stage="done",
            stage_label=f"Suspended ({slot.size_bytes / 1048576:.1f} MiB, {comp_mbps:.0f} MB/s)",
            stage_index=3,
            stage_total=3,
            vram_bytes=vram_evicted,
            raw_bytes=slot.raw_bytes,
            compressed_bytes=slot.size_bytes,
            compression_mb_per_sec=comp_mbps,
        )

        return SuspendOutcome(
            ok=True,
            message=(
                f"Suspended {self.title} to NVMe ({slot.size_bytes / 1048576:.1f} MiB, "
                f"{slot.compression_ratio:.2f}x {slot.compression}, process_closed={proc_gone})"
            ),
            slot=slot,
            process_exited=proc_gone,
            window_ids_hidden=list(self.hidden_window_ids),
            dumped_inodes=all_external_inodes,
            vram_evicted_bytes=vram_evicted,
            raw_bytes=slot.raw_bytes,
            compressed_bytes=slot.size_bytes,
            compression_ratio=slot.compression_ratio,
            timings=timings,
        )

    def resume_from_disk(self, store: SnapshotStore, cleanup_slot: bool = True) -> ResumeOutcome:
        if self.state != "SUSPENDED" or not self.suspended_slot_id:
            return ResumeOutcome(ok=False, message=f"No suspended CRIU slot for {self.title}")

        slot_id = self.suspended_slot_id
        slot = store.get_slot(slot_id)
        if slot is None:
            return ResumeOutcome(ok=False, message=f"Snapshot slot {slot_id} missing from store")

        # 0. Pre-flight safety checkpoints BEFORE decompressing or invoking CRIU restore:
        #    (a) Block same-AppID / shared Proton wineserver lock conflicts
        if os.environ.get("SQR_SKIP_CONFLICT_CHECK") != "1" and self.app_id and self.app_id != "0":
            conflict = check_same_app_conflict(
                app_id=self.app_id,
                exclude_sock_path=self.session_sock_path,
                exclude_pids={os.getpid()},
            )
            if conflict.has_running_conflict:
                self._log(f"RESUME BLOCKED (same-AppID conflict): {conflict.reason}")
                return ResumeOutcome(ok=False, message=conflict.reason, error_detail=conflict.reason)

        #    (b) Block if thermal/fan daemon is dead on SteamOS (prevents hardware thermal shutdown!)
        if os.environ.get("SQR_IGNORE_FAN_HEALTH") != "1":
            tf = check_thermal_and_fan_health()
            for w in tf.warnings:
                self._log(f"HEALTH WARNING: {w}")
            if tf.fan_control_present and not tf.fan_control_healthy:
                msg = (
                    f"Resume blocked for hardware safety: {tf.fan_control_detail}. "
                    "Run `sudo systemctl restart jupiter-fan-control` first."
                )
                self._log(msg)
                return ResumeOutcome(ok=False, message=msg, error_detail="\n".join(tf.warnings))

        #    (c) Block if physical RAM + swap headroom cannot fit this snapshot safely
        if os.environ.get("SQR_SKIP_MEM_CHECK") != "1" and slot.raw_bytes > 0:
            mem_chk = check_resume_memory_headroom(slot.raw_bytes)
            if mem_chk.warning:
                self._log(f"MEMORY WARNING: {mem_chk.warning}")
            if not mem_chk.allowed:
                self._log(f"RESUME BLOCKED (low memory): {mem_chk.reason}")
                return ResumeOutcome(ok=False, message=mem_chk.reason, error_detail=mem_chk.reason)

        t_total0 = time.perf_counter()
        raw_gb = max(0.2, slot.raw_bytes / (1024 ** 3))
        vram_gb = max(0.1, slot.vram_evicted_bytes / (1024 ** 3))
        est_resume_sec = max(1.2, (raw_gb / 0.95) + (raw_gb / 0.85) + (vram_gb / 0.90))
        self._set_progress(
            active=True,
            operation="resume",
            stage="decompress",
            stage_label=f"Decompressing snapshot ({slot.size_bytes / (1024 ** 2):.0f} MiB)…",
            stage_index=1,
            stage_total=3,
            started_at=time.monotonic(),
            est_total_sec=est_resume_sec,
            vram_bytes=slot.vram_evicted_bytes,
            raw_bytes=slot.raw_bytes,
            compressed_bytes=slot.size_bytes,
        )

        # 1. Stream-decompress checkpoint from NVMe
        slot = store.decompress_slot(slot_id)
        decomp_mbps = (
            (slot.raw_bytes / (1024 * 1024)) / (slot.timings.decompress_ms / 1000.0)
            if slot.timings.decompress_ms > 0
            else 0.0
        )
        self._set_progress(
            active=True,
            operation="resume",
            stage="criu_restore",
            stage_label="Restoring game memory…",
            stage_index=2,
            stage_total=3,
            compression_mb_per_sec=decomp_mbps,
        )
        images_dir = Path(slot.images_dir)
        criu_plugins_dir = self.layer_build_dir / "criu_plugins"
        if criu_plugins_dir.is_dir():
            empty_plugins_dir = criu_plugins_dir
        else:
            empty_plugins_dir = images_dir.parent / "empty_plugins"
            empty_plugins_dir.mkdir(parents=True, exist_ok=True)

        # 2. Prepare exact 1-to-1 socketpairs (preserving O_NONBLOCK!) & start SCM_RIGHTS fd handoff server
        inode_to_sock, _criu_args, _pass_fds = self.bundle.prepare_restore_inherit_fds(
            allowed_inodes=self.dumped_inodes if self.dumped_inodes else None,
            nonblock_inodes=self.dumped_nonblock_inodes,
        )
        handoff_path, handoff_thread = self.bundle.start_fd_handoff_server(inode_to_sock)

        # 3. Compute exact CLONE_NEWTIME clock offset
        if os.environ.get("SQR_OFFSET_ZERO") == "1":
            offset_sec = 0
        else:
            offset = compute_restore_clock_offset(self.suspended_at_monotonic or slot.suspended_at_monotonic)
            offset_sec = offset.monotonic_offset_sec if offset.monotonic_offset_sec != 0 else -1

        # 4. Run privileged `criu restore` with exact `--inherit-fd fd[N]:socket:[INO]`
        restore_args = [
            "restore",
            "--images-dir", str(images_dir),
            "--empty-plugins-dir", str(empty_plugins_dir),
            "--offset-sec", str(offset_sec),
            "--ns-pid", str(self.ns_pid),
            "--fd-handoff", str(handoff_path),
            "--chown-uid", str(self.uid),
            "--chown-gid", str(self.gid),
        ]
        if self.had_unproxied_sockets:
            restore_args.append("--ext-unix-sk")
        restore_res = self.runner.run(restore_args, timeout=120.0)
        handoff_thread.join(timeout=3.0)
        slot.timings.criu_restore_ms = float(restore_res.get("criu_restore_ms", 0.0))

        if not restore_res.get("ok"):
            err_detail = str(
                restore_res.get("restore_log_errors")
                or restore_res.get("stderr")
                or restore_res.get("error")
                or ""
            )
            # Clean up decompressed raw images so failed restores don't leak multi-GiB disk space
            if images_dir.exists() and slot.archive_path and Path(slot.archive_path).is_file():
                shutil.rmtree(images_dir, ignore_errors=True)
            self._set_progress(active=False, stage="failed", stage_label="Resume failed during memory restore")
            return ResumeOutcome(
                ok=False,
                message=f"criu restore failed (rc={restore_res.get('returncode', -1)})",
                timings=slot.timings,
                error_detail=err_detail,
            )

        restored_host_pid = int(restore_res.get("pid", 0))
        if restored_host_pid > 0:
            self.pid = restored_host_pid

        # 5. Reconnect Steamworks IPC (spawns fresh sentinel PID & replays setup handshake) and resume proxies
        new_sentinel, recon_cnt = self.steam_proxy.reconnect_and_resume()
        if new_sentinel:
            self._log(
                f"Reconnected Steamworks IPC to Steam (fresh sentinel PID {new_sentinel}, "
                f"{recon_cnt} channel(s) replayed)."
            )
        for prx in self.bundle.proxies.values():
            with prx._lock:
                for ch in prx._channels.values():
                    ch.bytes_c2u = 0
                    ch.bytes_u2c = 0
        self.bundle.resume_all()
        time.sleep(0.03)

        # 6. Send THAW to ALL frozen VK_LAYER_STEAM_QUICK_RESUME processes (rebuilds GPU stack + uploads VRAM)
        self._set_progress(
            active=True,
            operation="resume",
            stage="gpu_thaw",
            stage_label="Restoring GPU state & display…",
            stage_index=3,
            stage_total=3,
        )
        thaw_targets = list(self._frozen_layer_sockets) if self._frozen_layer_sockets else [self.ipc_socket]
        t_thaw0 = time.perf_counter()
        th = None
        for sock_path in thaw_targets:
            c = LayerIpcClient(sock_path, timeout_seconds=45.0)
            try:
                resp = c.thaw()
            except OSError as exc:
                if images_dir.exists() and slot.archive_path and Path(slot.archive_path).is_file():
                    shutil.rmtree(images_dir, ignore_errors=True)
                self._set_progress(active=False, stage="failed", stage_label="Resume failed during GPU restore")
                return ResumeOutcome(
                    ok=False,
                    message=f"Layer THAW IPC failed after restore on {sock_path.name}: {exc}",
                    timings=slot.timings,
                )
            if resp.status != IpcStatus.OK or resp.layer_status is None or resp.layer_status.lifecycle_state != LifecycleState.RUNNING:
                if images_dir.exists() and slot.archive_path and Path(slot.archive_path).is_file():
                    shutil.rmtree(images_dir, ignore_errors=True)
                self._set_progress(active=False, stage="failed", stage_label="Resume failed during GPU restore")
                return ResumeOutcome(
                    ok=False,
                    message=f"Layer THAW failed on {sock_path.name} (status={resp.status.name})",
                    timings=slot.timings,
                )
            if sock_path == self.ipc_socket or th is None:
                th = resp
        slot.timings.thaw_ms = round((time.perf_counter() - t_thaw0) * 1000.0, 2)
        self._frozen_layer_sockets = []
        client = LayerIpcClient(self.ipc_socket, timeout_seconds=45.0)
        assert th is not None and th.layer_status is not None

        # Keep host PID (not ns_pid from layer_status.pid!) so subsequent dumps & /proc checks work
        if self.pid <= 0:
            self.pid = th.layer_status.pid

        # 7. Pop X11 window(s) right back onto screen & raise to foreground!
        shown_wins = list(self.hidden_window_ids)
        if not shown_wins:
            shown_wins = find_windows_for_pid(self.pid, display=self.upstream_display, extra_pids=[self.ns_pid])
        show_windows(shown_wins, display=self.upstream_display)
        self.hidden_window_ids = []

        # 8. Measure exact Warm-Up time to the first post-resume rendered frame!
        baseline_frames = th.layer_status.present_count
        first_frame_ms = round((time.perf_counter() - t_total0) * 1000.0, 2)
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            try:
                cur = client.get_status().layer_status
                if cur is not None and cur.present_count > baseline_frames:
                    first_frame_ms = round((time.perf_counter() - t_total0) * 1000.0, 2)
                    break
            except OSError:
                break
            time.sleep(0.005)

        slot.timings.total_resume_ms = round(
            slot.timings.decompress_ms + slot.timings.criu_restore_ms + slot.timings.thaw_ms,
            2,
        )
        store.save_slot(slot)

        # Clean up raw decompressed directory (and discard slot if requested)
        dbg_dir_env = os.environ.get("SQR_CRIU_DEBUG_DIR")
        if dbg_dir_env:
            dbg_p = Path(dbg_dir_env)
            dbg_p.mkdir(parents=True, exist_ok=True)
            if (images_dir / "restore.log").is_file():
                shutil.copy2(images_dir / "restore.log", dbg_p / "restore.log")
        if cleanup_slot:
            store.discard_slot(slot_id)
        elif images_dir.exists():
            shutil.rmtree(images_dir, ignore_errors=True)

        self.suspended_slot_id = None
        self.state = "RUNNING"
        self._set_progress(
            active=False,
            operation="resume",
            stage="done",
            stage_label=f"Resumed in {slot.timings.total_resume_ms / 1000.0:.2f}s",
            stage_index=3,
            stage_total=3,
        )

        return ResumeOutcome(
            ok=True,
            message=f"Resumed {self.title} in {slot.timings.total_resume_ms:.1f} ms (1st frame: {first_frame_ms:.1f} ms)",
            pid=self.pid,
            first_frame_ms=first_frame_ms,
            timings=slot.timings,
            window_ids_shown=shown_wins,
        )

    def terminate(self, store: Optional[SnapshotStore] = None, discard_slot: bool = False) -> None:
        if self.state == "CLOSED":
            return
        self.state = "CLOSED"
        if discard_slot and store is not None and self.suspended_slot_id:
            try:
                store.discard_slot(self.suspended_slot_id)
            except OSError:
                pass
            self.suspended_slot_id = None
        # Preserve latest logs to BOTH /tmp and persistent ~/.local/share/steam-quick-resume/logs/
        # so diagnostics survive unexpected crashes and hard reboots!
        try:
            plog_dir = get_persistent_log_dir()
            stamp = time.strftime("%Y%m%d-%H%M%S")
            if self.game_log.is_file():
                shutil.copy2(self.game_log, Path("/tmp/sleepymachine-last-game.log"))
                shutil.copy2(self.game_log, plog_dir / f"session-{self.app_id}-{stamp}-game.log")
            wlog = self.session_dir / "wrapper.log"
            if wlog.is_file():
                shutil.copy2(wlog, Path("/tmp/sleepymachine-last-wrapper.log"))
                if self.persistent_log_path is None:
                    shutil.copy2(wlog, plog_dir / f"session-{self.app_id}-{stamp}.log")
            prune_old_logs(plog_dir, keep_latest=30)
        except OSError:
            pass
        if self.pid > 0 and is_pid_alive(self.pid):
            try:
                os.kill(self.pid, signal.SIGTERM)
                deadline = time.monotonic() + 2.0
                while is_pid_alive(self.pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if is_pid_alive(self.pid):
                    os.kill(self.pid, signal.SIGKILL)
            except OSError:
                pass
        self.steam_proxy.stop()
        self.bundle.stop_all()
        if self.session_dir.exists():
            shutil.rmtree(self.session_dir, ignore_errors=True)
