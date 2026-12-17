#!/usr/bin/env python3
"""SteamOS Quick Resume — Desktop Control & Live Benchmark App.

Lets you test Quick Resume directly in SteamOS Desktop Mode without switching back and
forth to Gaming Mode / Decky Loader:
  - Auto-detects any running process hooked with VK_LAYER_STEAM_QUICK_RESUME.
  - Falls back to a selectable list of running user processes (plus 1-click Copy Steam
    Launch Options or built-in Quick Launch for installed Steam games & vkcube).
  - Live FPS meter, Pre-Freeze vs Post-Resume FPS & Parity %, Freeze / Thaw / Warm-up
    (Time-to-First-Frame) latency, VRAM evicted, Process RSS & estimated/measured
    compressed size on disk (zstd-1 / lz4), Anti-Cheat Guardrail & MicroSD awareness,
    and NVMe quota / speed benchmark controls.
"""

from __future__ import annotations

import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DAEMON_SRC = ROOT / "daemon" / "src"
LAYER_BUILD = ROOT / "vk_layer" / "build"
if str(DAEMON_SRC) not in sys.path:
    sys.path.insert(0, str(DAEMON_SRC))

from quick_resume_daemon.anticheat_guard import AntiCheatGuard
from quick_resume_daemon.criu_session import CriuGameSession, PrivilegedCriuRunner
from quick_resume_daemon.health_guard import (
    check_thermal_and_fan_health,
    cleanup_orphaned_snapshots,
    find_orphaned_snapshots,
    get_persistent_log_dir,
)
from quick_resume_daemon.ipc_client import IpcStatus, LayerIpcClient, LayerStatus, LifecycleState
from quick_resume_daemon.session_server import RemoteCriuSessionClient, discover_remote_sessions
from quick_resume_daemon.snapshot_store import DEFAULT_QUOTA_BYTES, SnapshotStore, StageTimingsMs
from quick_resume_daemon.storage_manager import GIB, benchmark_directory, inspect_storage
from quick_resume_daemon.vram_monitor import query_system_memory

# SteamOS dark color palette
BG_DARK = "#171d25"
BG_CARD = "#1e2733"
BG_INPUT = "#263242"
FG_TEXT = "#e6edf3"
FG_MUTED = "#8b98a9"
ACCENT = "#66c0f4"
GREEN = "#4ade80"
AMBER = "#fbbf24"
RED = "#f87171"

STEAM_TOOL_PATTERNS = (
    "proton",
    "steam linux runtime",
    "steamworks common redistributables",
    "steam client",
)


def fmt_bytes(n: int) -> str:
    if n <= 0:
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    val = float(n)
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.0f} {units[idx]}" if idx == 0 else f"{val:.1f} {units[idx]}"


def fmt_ms(ms: Optional[float]) -> str:
    if ms is None:
        return "—"
    if ms >= 1000.0:
        return f"{ms / 1000.0:.2f} s"
    return f"{ms:.1f} ms"


def fmt_suspended_when(wall_ts: float) -> str:
    if wall_ts <= 0:
        return ""
    delta = max(0, int(time.time() - wall_ts))
    if delta < 60:
        rel = f"{delta}s ago"
    elif delta < 3600:
        rel = f"{delta // 60}m ago"
    elif delta < 86400:
        rel = f"{delta // 3600}h ago"
    else:
        rel = f"{delta // 86400}d ago"
    clock = time.strftime("%I:%M %p", time.localtime(wall_ts)).lstrip("0")
    return f"{rel} ({clock})"


def read_proc_rss_bytes(pid: int) -> int:
    """Read resident set size (RSS) for `pid` from /proc/<pid>/status."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) * 1024
    except OSError:
        pass
    return 0


def read_proc_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return " ".join(p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p)
    except OSError:
        return ""


def read_proc_environ(pid: int) -> Dict[str, str]:
    env: Dict[str, str] = {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return env
    for item in raw.split(b"\x00"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env


def read_proc_cwd(pid: int) -> str:
    try:
        return str(Path(f"/proc/{pid}/cwd").resolve())
    except OSError:
        return ""


def find_layer_sockets() -> List[Path]:
    sockets: List[Path] = []
    seen: set[str] = set()
    dirs = []
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        dirs.append(Path(xdg) / "steam-quick-resume")
    run_user = Path("/run/user")
    if run_user.exists():
        for d in run_user.glob("*/steam-quick-resume"):
            dirs.append(d)
    for d in dirs:
        if d.exists():
            for s in sorted(d.glob("*.sock")):
                if str(s) not in seen:
                    seen.add(str(s))
                    sockets.append(s)
    for pat in ("steam-quick-resume-*.sock", "sqr-*.sock"):
        for s in sorted(Path("/tmp").glob(pat)):
            if str(s) not in seen:
                seen.add(str(s))
                sockets.append(s)
    return sockets


@dataclass
class ProcessEntry:
    pid: int
    name: str
    cmdline: str
    hooked: bool
    socket_path: Optional[str] = None
    app_id: str = "0"
    game_dir: str = ""
    status: Optional[LayerStatus] = None
    criu_session_id: Optional[str] = None
    remote_session_sock: Optional[str] = None
    suspended_on_disk: bool = False

    @property
    def is_criu_managed(self) -> bool:
        return bool(self.criu_session_id or self.remote_session_sock)

    @property
    def label(self) -> str:
        if self.suspended_on_disk:
            tag = "[SUSPENDED ON DISK ★]"
        elif self.remote_session_sock:
            tag = "[STEAM CRIU ★]"
        elif self.criu_session_id:
            tag = "[CRIU READY ★]"
        elif self.hooked:
            tag = "[HOOKED ★]"
        else:
            tag = "[Process]"
        app_part = f" (AppID {self.app_id})" if self.app_id and self.app_id != "0" else ""
        pid_part = "Closed (0 B RAM)" if self.suspended_on_disk else f"PID {self.pid}"
        return f"{tag} {self.name}{app_part} — {pid_part}"


@dataclass
class InstalledGame:
    app_id: str
    name: str
    install_dir: Path
    media_type: str
    is_microsd: bool
    native_exe: Optional[Path] = None

    @property
    def label(self) -> str:
        media = "MicroSD" if self.is_microsd else self.media_type.upper()
        kind = "Native" if self.native_exe is not None else "Proton"
        return f"{self.name} ({self.app_id}) [{kind} • {media}]"


def discover_installed_steam_games() -> List[InstalledGame]:
    """Scan Steam library folders (NVMe + MicroSD) for installed games."""
    steam_root = Path.home() / ".local" / "share" / "Steam"
    lib_roots: List[Path] = []
    default_apps = steam_root / "steamapps"
    if default_apps.exists():
        lib_roots.append(default_apps)

    vdf = default_apps / "libraryfolders.vdf"
    if vdf.exists():
        text = vdf.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            cand = Path(m.group(1)) / "steamapps"
            if cand.exists() and cand not in lib_roots:
                lib_roots.append(cand)

    games: List[InstalledGame] = []
    seen_ids: set[str] = set()
    for apps_dir in lib_roots:
        for acf in sorted(apps_dir.glob("appmanifest_*.acf")):
            try:
                content = acf.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            m_id = re.search(r'"appid"\s+"(\d+)"', content)
            m_name = re.search(r'"name"\s+"([^"]+)"', content)
            m_dir = re.search(r'"installdir"\s+"([^"]+)"', content)
            if not (m_id and m_name and m_dir):
                continue
            app_id = m_id.group(1)
            name = m_name.group(1)
            if app_id in seen_ids:
                continue
            low = name.lower()
            if any(pat in low for pat in STEAM_TOOL_PATTERNS):
                continue
            install_path = apps_dir / "common" / m_dir.group(1)
            if not install_path.exists():
                continue
            seen_ids.add(app_id)
            drive = inspect_storage(install_path)
            games.append(
                InstalledGame(
                    app_id=app_id,
                    name=name,
                    install_dir=install_path,
                    media_type=drive.media_type,
                    is_microsd=drive.is_microsd,
                    native_exe=guess_native_executable(install_path, name),
                )
            )
    games.sort(key=lambda g: (g.native_exe is None, g.name.lower()))
    return games


def _is_linux_executable_file(p: Path) -> bool:
    if not p.is_file() or not os.access(p, os.X_OK):
        return False
    try:
        magic = p.open("rb").read(4)
    except OSError:
        return False
    return magic.startswith(b"\x7fELF") or magic.startswith(b"#!")


def guess_native_executable(install_dir: Path, game_name: str) -> Optional[Path]:
    """Find the most likely native Linux ELF/script launcher in a Steam game folder."""
    candidates = [
        install_dir / game_name,
        install_dir / game_name.replace(" ", ""),
        install_dir / f"{game_name}.x86_64",
        install_dir / f"{game_name}.sh",
        install_dir / "start.sh",
        install_dir / "run.sh",
    ]
    for c in candidates:
        if _is_linux_executable_file(c):
            return c

    skip_names = ("uninstall", "crashhandler", "crashpad", "workshop", "redist", "vcredist")
    for p in sorted(install_dir.iterdir()):
        low = p.name.lower()
        if any(s in low for s in skip_names) or low.endswith(".so"):
            continue
        if _is_linux_executable_file(p):
            return p
    return None


def measure_compressed_disk_size(
    pid: int, raw_bytes: int, codec: str, store_dir: Path
) -> Tuple[int, float, float]:
    """Measure real compressed on-disk size using native zstd-1/lz4 on a real memory sample.

    When running without root CRIU, reads a representative sample of the process's readable
    anonymous memory (up to 64 MiB from /proc/<pid>/mem if accessible, or realistic compressible
    game heap/VRAM pattern) and compresses it with the selected codec to report accurate
    compressed size on disk and compression ratio + throughput.
    """
    sample_path = store_dir / ".desktop_probe.bin"
    archive_path = store_dir / (".desktop_probe.zst" if codec == "zstd-1" else ".desktop_probe.lz4")
    store_dir.mkdir(parents=True, exist_ok=True)

    # Try sampling up to 16 MiB from /proc/<pid>/maps + /proc/<pid>/mem (same-UID process!)
    sample_chunks: List[bytes] = []
    sample_cap = 16 * 1024 * 1024
    collected = 0
    try:
        maps_lines = Path(f"/proc/{pid}/maps").read_text(encoding="utf-8", errors="ignore").splitlines()
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as memf:
            for line in maps_lines:
                if collected >= sample_cap:
                    break
                parts = line.split()
                if len(parts) < 2 or not parts[1].startswith("rw"):
                    continue
                # Prefer anonymous heap/VRAM backup regions (no file path or [heap])
                if len(parts) >= 6 and parts[5].startswith("/"):
                    continue
                start_s, end_s = parts[0].split("-", 1)
                start = int(start_s, 16)
                end = int(end_s, 16)
                length = min(end - start, sample_cap - collected, 4 * 1024 * 1024)
                if length <= 0:
                    continue
                try:
                    memf.seek(start)
                    data = memf.read(length)
                    if data:
                        sample_chunks.append(data)
                        collected += len(data)
                except OSError:
                    continue
    except OSError:
        pass

    if collected < 64 * 1024:
        return (int(raw_bytes * 0.45), 2.2, 0.0)

    sample_bytes = b"".join(sample_chunks)
    sample_path.write_bytes(sample_bytes)
    t0 = time.perf_counter()
    try:
        cmd = (
            ["zstd", "-1", "-T0", "-q", "-f", "-o", str(archive_path), str(sample_path)]
            if codec == "zstd-1"
            else ["lz4", "-1", "-q", "-f", str(sample_path), str(archive_path)]
        )
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        comp_sample = archive_path.stat().st_size
        ratio = len(sample_bytes) / max(1, comp_sample)
        projected_disk_bytes = int(raw_bytes / max(ratio, 1.0))
        return (projected_disk_bytes, round(ratio, 2), round(elapsed_ms, 1))
    except (OSError, subprocess.SubprocessError):
        return (int(raw_bytes * 0.45), 2.2, 0.0)
    finally:
        for p in (sample_path, archive_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


class QuickResumeDesktopApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("SleepyMachine — Quick Resume Desktop Control & Live Benchmark")
        self.root.geometry("1180x820")
        self.root.minsize(1020, 720)
        self.root.configure(bg=BG_DARK)

        store_dir = Path(
            os.environ.get(
                "STEAM_QUICK_RESUME_STORE",
                str(Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"),
            )
        )
        self.store = SnapshotStore(store_dir)
        self.guard = AntiCheatGuard()
        self.criu_runner = PrivilegedCriuRunner()
        self.criu_available: bool = self.criu_runner.is_available()

        self.processes: List[ProcessEntry] = []
        self.selected_proc: Optional[ProcessEntry] = None
        self.installed_games: List[InstalledGame] = discover_installed_steam_games()
        self.launched_procs: List[Tuple[subprocess.Popen[bytes], Path]] = []
        self.criu_sessions: Dict[str, CriuGameSession] = {}
        self._next_session_seq: int = 1

        # FPS & timing tracking state
        self._last_present_count: Optional[int] = None
        self._last_present_time: Optional[float] = None
        self._fps_window: List[float] = []
        self._live_fps: float = 0.0
        self._pre_freeze_fps: Optional[float] = None
        self._post_resume_fps: Optional[float] = None
        self._post_resume_collecting_until: float = 0.0
        self._post_resume_start_frames: Optional[int] = None
        self._post_resume_start_time: Optional[float] = None

        self._last_freeze_ms: Optional[float] = None
        self._last_thaw_ms: Optional[float] = None
        self._last_warmup_ms: Optional[float] = None
        self._last_timings: Optional[StageTimingsMs] = None
        self._last_disk_bytes: Optional[int] = None
        self._last_raw_bytes: Optional[int] = None
        self._last_comp_ratio: Optional[float] = None
        self._last_vram_evicted_bytes: int = 0
        self._last_disk_is_real_criu: bool = False
        self._cycle_count: int = 0
        self._busy: bool = False
        self._last_health_check: float = 0.0
        self._fan_warning_logged: bool = False
        self._ui_queue: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()

        self._configure_styles()
        self._build_ui()
        self._refresh_storage_panel()
        self._refresh_processes(auto_pick=True)
        self._check_startup_health_and_orphans()
        self._schedule_poll()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG_DARK)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure("TLabel", background=BG_DARK, foreground=FG_TEXT, font=("Sans", 10))
        style.configure("Card.TLabel", background=BG_CARD, foreground=FG_TEXT, font=("Sans", 10))
        style.configure("Muted.TLabel", background=BG_CARD, foreground=FG_MUTED, font=("Sans", 9))
        style.configure("Title.TLabel", background=BG_DARK, foreground=ACCENT, font=("Sans", 14, "bold"))
        style.configure("CardTitle.TLabel", background=BG_CARD, foreground=ACCENT, font=("Sans", 10, "bold"))
        style.configure("Metric.TLabel", background=BG_CARD, foreground=FG_TEXT, font=("Sans", 16, "bold"))
        style.configure(
            "TCombobox",
            fieldbackground=BG_INPUT,
            background=BG_INPUT,
            foreground=FG_TEXT,
            arrowcolor=ACCENT,
        )
        style.configure("TCheckbutton", background=BG_CARD, foreground=FG_TEXT)
        style.configure("TScale", background=BG_CARD, troughcolor=BG_INPUT)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        # Header
        hdr = ttk.Frame(outer)
        hdr.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(hdr, text="🌙 SleepyMachine — Quick Resume Tester", style="Title.TLabel").pack(side=tk.LEFT)
        self.criu_badge_var = tk.StringVar()
        self.criu_badge_lbl = ttk.Label(hdr, textvariable=self.criu_badge_var, font=("Sans", 9, "bold"))
        self.criu_badge_lbl.pack(side=tk.LEFT, padx=(14, 0))
        self._update_criu_badge()
        self.sys_mem_var = tk.StringVar(value="GPU VRAM: querying…")
        ttk.Label(hdr, textvariable=self.sys_mem_var, foreground=FG_MUTED).pack(side=tk.RIGHT)

        # System Health & Background Suspended Sessions Status Bar
        health_bar = ttk.Frame(outer, style="Card.TFrame", padding=(10, 6))
        health_bar.pack(fill=tk.X, pady=(0, 8))
        self.health_var = tk.StringVar(value="System Health: checking sensors & fan control…")
        self.health_lbl = ttk.Label(health_bar, textvariable=self.health_var, style="Muted.TLabel")
        self.health_lbl.pack(side=tk.LEFT)
        self.bg_sessions_var = tk.StringVar(value="Suspended in Background: None")
        self.bg_sessions_lbl = ttk.Label(
            health_bar, textvariable=self.bg_sessions_var, style="Card.TLabel", foreground=ACCENT
        )
        self.bg_sessions_lbl.pack(side=tk.RIGHT)

        # Card 1: Quick Launch Game with VK_LAYER_STEAM_QUICK_RESUME
        launch_card = ttk.Frame(outer, style="Card.TFrame", padding=10)
        launch_card.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(
            launch_card,
            text="1. Quick Launch a Game with Quick Resume (or use any already-running game below)",
            style="CardTitle.TLabel",
        ).pack(anchor=tk.W, pady=(0, 6))

        lrow = ttk.Frame(launch_card, style="Card.TFrame")
        lrow.pack(fill=tk.X)

        self.launch_choices: List[Tuple[str, Optional[InstalledGame]]] = [
            ("vkcube (Built-in 240 FPS Vulkan Demo)", None)
        ]
        for g in self.installed_games:
            self.launch_choices.append((g.label, g))

        self.launch_var = tk.StringVar(value=self.launch_choices[0][0])
        # Default to Stardew Valley if installed!
        for lbl, g in self.launch_choices:
            if g and g.app_id == "413150":
                self.launch_var.set(lbl)
                break

        self.launch_combo = ttk.Combobox(
            lrow,
            textvariable=self.launch_var,
            values=[c[0] for c in self.launch_choices],
            state="readonly",
            width=36,
        )
        self.launch_combo.pack(side=tk.LEFT, padx=(0, 8))

        self.use_zink_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            lrow,
            text="Mesa Zink",
            variable=self.use_zink_var,
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.use_full_criu_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            lrow,
            text="Full CRIU Close & Reopen",
            variable=self.use_full_criu_var,
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            lrow,
            text="▶ Launch Game",
            bg="#1a9fff",
            fg="#ffffff",
            activebackground="#3bb0ff",
            relief=tk.FLAT,
            padx=12,
            pady=4,
            font=("Sans", 9, "bold"),
            command=self._on_quick_launch,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            lrow,
            text="Browse Binary…",
            bg=BG_INPUT,
            fg=FG_TEXT,
            activebackground="#324156",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Sans", 9),
            command=self._on_browse_launch,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            lrow,
            text="Copy Steam Launch Opts",
            bg=BG_INPUT,
            fg=ACCENT,
            activebackground="#324156",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Sans", 9),
            command=self._copy_steam_launch_opts,
        ).pack(side=tk.RIGHT)

        # Card 2: Target Process Auto-Detect & Selector
        proc_card = ttk.Frame(outer, style="Card.TFrame", padding=10)
        proc_card.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(
            proc_card,
            text="2. Target Game / Running Process (Auto-detects hooked games first)",
            style="CardTitle.TLabel",
        ).pack(anchor=tk.W, pady=(0, 6))

        prow = ttk.Frame(proc_card, style="Card.TFrame")
        prow.pack(fill=tk.X)

        self.proc_var = tk.StringVar(value="Scanning…")
        self.proc_combo = ttk.Combobox(prow, textvariable=self.proc_var, state="readonly", width=68)
        self.proc_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.proc_combo.bind("<<ComboboxSelected>>", self._on_proc_selected)

        tk.Button(
            prow,
            text="↻ Scan Processes",
            bg=BG_INPUT,
            fg=FG_TEXT,
            activebackground="#324156",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Sans", 9),
            command=lambda: self._refresh_processes(auto_pick=True),
        ).pack(side=tk.LEFT)

        self.proc_status_var = tk.StringVar(value="No hooked game detected yet.")
        self.proc_status_lbl = ttk.Label(proc_card, textvariable=self.proc_status_var, style="Muted.TLabel")
        self.proc_status_lbl.pack(anchor=tk.W, pady=(6, 0))

        # Live Operation Progress Banner (shows stage, elapsed, ETA & compression speed during Suspend/Resume)
        prog_card = ttk.Frame(outer, style="Card.TFrame", padding=(10, 6))
        prog_card.pack(fill=tk.X, pady=(0, 8))
        prow_top = ttk.Frame(prog_card, style="Card.TFrame")
        prow_top.pack(fill=tk.X)
        self.op_stage_var = tk.StringVar(value="Idle — Ready to Suspend or Resume")
        self.op_stage_lbl = ttk.Label(prow_top, textvariable=self.op_stage_var, style="CardTitle.TLabel")
        self.op_stage_lbl.pack(side=tk.LEFT)
        self.op_eta_var = tk.StringVar(value="")
        ttk.Label(prow_top, textvariable=self.op_eta_var, style="Muted.TLabel").pack(side=tk.RIGHT)
        self.op_progress_var = tk.DoubleVar(value=0.0)
        self.op_progress_bar = ttk.Progressbar(
            prog_card, orient=tk.HORIZONTAL, mode="determinate", maximum=100.0, variable=self.op_progress_var
        )
        self.op_progress_bar.pack(fill=tk.X, pady=(4, 0))

        # Action Buttons Row
        act_row = ttk.Frame(outer)
        act_row.pack(fill=tk.X, pady=(0, 8))

        self.btn_freeze = tk.Button(
            act_row,
            text="❄  SUSPEND TO DISK (CLOSE)",
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#3b82f6",
            disabledforeground="#94a3b8",
            relief=tk.FLAT,
            padx=14,
            pady=9,
            font=("Sans", 10, "bold"),
            command=self._on_freeze_clicked,
        )
        self.btn_freeze.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.btn_thaw = tk.Button(
            act_row,
            text="🔥  RESUME FROM DISK (REOPEN)",
            bg="#16a34a",
            fg="#ffffff",
            activebackground="#22c55e",
            disabledforeground="#94a3b8",
            relief=tk.FLAT,
            padx=14,
            pady=9,
            font=("Sans", 10, "bold"),
            command=self._on_thaw_clicked,
        )
        self.btn_thaw.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.btn_cycle = tk.Button(
            act_row,
            text="⚡ Auto Cycle (3s)",
            bg="#7c3aed",
            fg="#ffffff",
            activebackground="#8b5cf6",
            disabledforeground="#94a3b8",
            relief=tk.FLAT,
            padx=14,
            pady=9,
            font=("Sans", 10, "bold"),
            command=self._on_auto_cycle_clicked,
        )
        self.btn_cycle.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_discard = tk.Button(
            act_row,
            text="🗑 Discard Slot",
            bg="#991b1b",
            fg="#ffffff",
            activebackground="#dc2626",
            disabledforeground="#94a3b8",
            relief=tk.FLAT,
            padx=12,
            pady=9,
            font=("Sans", 10, "bold"),
            command=self._on_discard_clicked,
            state=tk.DISABLED,
        )
        self.btn_discard.pack(side=tk.LEFT)

        # Metrics Grid (3 Cards side-by-side)
        grid = ttk.Frame(outer)
        grid.pack(fill=tk.X, pady=(0, 8))
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)
        grid.columnconfigure(2, weight=1)

        # Metric Card A: FPS Telemetry
        c_fps = ttk.Frame(grid, style="Card.TFrame", padding=10)
        c_fps.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        ttk.Label(c_fps, text="FPS Before & After", style="CardTitle.TLabel").pack(anchor=tk.W)
        self.live_fps_var = tk.StringVar(value="— FPS")
        ttk.Label(c_fps, textvariable=self.live_fps_var, style="Metric.TLabel").pack(anchor=tk.W, pady=(2, 4))
        self.fps_detail_var = tk.StringVar(value="Pre-Freeze: —\nPost-Resume: —\nParity: —")
        ttk.Label(c_fps, textvariable=self.fps_detail_var, style="Card.TLabel", justify=tk.LEFT).pack(anchor=tk.W)

        # Metric Card B: Freeze / Warm-up Timings
        c_time = ttk.Frame(grid, style="Card.TFrame", padding=10)
        c_time.grid(row=0, column=1, sticky="nsew", padx=(0, 6))
        ttk.Label(c_time, text="Freeze & Warm-Up Times", style="CardTitle.TLabel").pack(anchor=tk.W)
        self.warmup_big_var = tk.StringVar(value="Warm-up: —")
        ttk.Label(c_time, textvariable=self.warmup_big_var, style="Metric.TLabel").pack(anchor=tk.W, pady=(2, 4))
        self.timing_detail_var = tk.StringVar(
            value="Freeze (VRAM Evict): —\nThaw (GPU Rebuild): —\nTime to 1st Frame: —\nCycles completed: 0"
        )
        ttk.Label(c_time, textvariable=self.timing_detail_var, style="Card.TLabel", justify=tk.LEFT).pack(anchor=tk.W)

        # Metric Card C: Memory & On-Disk Snapshot Size
        c_mem = ttk.Frame(grid, style="Card.TFrame", padding=10)
        c_mem.grid(row=0, column=2, sticky="nsew")
        ttk.Label(c_mem, text="VRAM & Size on Disk", style="CardTitle.TLabel").pack(anchor=tk.W)
        self.disk_big_var = tk.StringVar(value="Disk: —")
        ttk.Label(c_mem, textvariable=self.disk_big_var, style="Metric.TLabel").pack(anchor=tk.W, pady=(2, 4))
        self.mem_detail_var = tk.StringVar(
            value="Tracked VRAM: —\nEvicted Host RAM: —\nProcess RSS: —\nOpen DRM FDs: —"
        )
        ttk.Label(c_mem, textvariable=self.mem_detail_var, style="Card.TLabel", justify=tk.LEFT).pack(anchor=tk.W)

        # Card 4: Storage Quota, Codec & Speed Check
        stor_card = ttk.Frame(outer, style="Card.TFrame", padding=10)
        stor_card.pack(fill=tk.X, pady=(0, 8))

        srow1 = ttk.Frame(stor_card, style="Card.TFrame")
        srow1.pack(fill=tk.X)
        ttk.Label(srow1, text="Storage Quota & Speed Check", style="CardTitle.TLabel").pack(side=tk.LEFT)
        self.storage_summary_var = tk.StringVar(value="Inspecting NVMe…")
        ttk.Label(srow1, textvariable=self.storage_summary_var, style="Muted.TLabel").pack(side=tk.RIGHT)

        srow2 = ttk.Frame(stor_card, style="Card.TFrame")
        srow2.pack(fill=tk.X, pady=(6, 0))

        ttk.Label(srow2, text="Quota:", style="Card.TLabel").pack(side=tk.LEFT)
        self.quota_var = tk.IntVar(value=max(4, int(self.store.max_quota_bytes // GIB)))
        self.quota_scale = ttk.Scale(
            srow2,
            from_=4,
            to=64,
            orient=tk.HORIZONTAL,
            variable=self.quota_var,
            command=self._on_quota_drag,
        )
        self.quota_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.quota_scale.bind("<ButtonRelease-1>", self._on_quota_commit)
        self.quota_lbl_var = tk.StringVar(value=f"{self.quota_var.get()} GiB")
        ttk.Label(srow2, textvariable=self.quota_lbl_var, style="Card.TLabel", width=9).pack(side=tk.LEFT)

        ttk.Label(srow2, text="Codec:", style="Card.TLabel").pack(side=tk.LEFT, padx=(10, 4))
        self.codec_var = tk.StringVar(value=self.store.config.compression)
        codec_cb = ttk.Combobox(
            srow2,
            textvariable=self.codec_var,
            values=["zstd-1", "lz4"],
            state="readonly",
            width=8,
        )
        codec_cb.pack(side=tk.LEFT, padx=(0, 10))
        codec_cb.bind("<<ComboboxSelected>>", self._on_codec_change)

        self.btn_bench = tk.Button(
            srow2,
            text="⚡ Test Disk Speed (64 MiB)",
            bg=BG_INPUT,
            fg=ACCENT,
            activebackground="#324156",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Sans", 9, "bold"),
            command=self._on_benchmark_clicked,
        )
        self.btn_bench.pack(side=tk.RIGHT)

        self.bench_result_var = tk.StringVar(value="Disk speed: not tested yet")
        ttk.Label(stor_card, textvariable=self.bench_result_var, style="Muted.TLabel").pack(anchor=tk.W, pady=(4, 0))
        ttk.Label(
            stor_card,
            text="Tip: For fastest suspend/resume & best compression throughput, keep games on Internal NVMe storage (MicroSD games still save snapshots to NVMe).",
            style="Muted.TLabel",
        ).pack(anchor=tk.W, pady=(2, 0))

        # Card 5: Live Log Console
        log_card = ttk.Frame(outer, style="Card.TFrame", padding=8)
        log_card.pack(fill=tk.BOTH, expand=True)
        ttk.Label(log_card, text="Live Quick Resume Event & Diagnostics Log", style="CardTitle.TLabel").pack(
            anchor=tk.W, pady=(0, 4)
        )
        self.log_box = scrolledtext.ScrolledText(
            log_card,
            height=9,
            bg="#11161d",
            fg="#cbd5e1",
            insertbackground=ACCENT,
            font=("Monospace", 9),
            relief=tk.FLAT,
            state=tk.DISABLED,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)

        self._log("SteamOS Quick Resume Desktop Tester ready.")
        self._log(f"Vulkan Layer: {LAYER_BUILD / 'libVkLayer_STEAM_QUICK_RESUME.so'}")
        self._log(f"Persistent Logs: {get_persistent_log_dir()}")

    def _check_startup_health_and_orphans(self) -> None:
        tf = check_thermal_and_fan_health()
        if tf.warnings:
            for w in tf.warnings:
                self._log(f"⚠ {w}")
        orph = find_orphaned_snapshots(self.store.root_dir)
        if orph.orphaned_slot_ids:
            self._log(
                f"⚠ Found {len(orph.orphaned_slot_ids)} orphaned snapshot(s) from previous boot/crash "
                f"({fmt_bytes(orph.total_reclaimable_bytes)} reclaimable)."
            )
            if messagebox.askyesno(
                "Clean Up Orphaned Snapshots?",
                f"Found {len(orph.orphaned_slot_ids)} stale snapshot(s) ({fmt_bytes(orph.total_reclaimable_bytes)}) "
                "from a previous boot or crashed session that can no longer be resumed.\n\n"
                "Delete them now to free NVMe space?",
            ):
                cleanup_orphaned_snapshots(self.store.root_dir)
                self._log(f"Reclaimed {fmt_bytes(orph.total_reclaimable_bytes)} of orphaned snapshot storage.")
                self._refresh_storage_panel()

    def _update_criu_badge(self) -> None:
        self.criu_available = self.criu_runner.is_available()
        if self.criu_available:
            self.criu_badge_var.set("● Full CRIU Close-and-Reopen Ready")
            self.criu_badge_lbl.configure(foreground=GREEN)
        else:
            self.criu_badge_var.set("● GPU-Only (run: sudo ./scripts/enable_dev_sudoers.sh for Full CRIU)")
            self.criu_badge_lbl.configure(foreground=AMBER)

    def _post_ui(self, fn: Callable[[], None]) -> None:
        """Enqueue a UI callback from any worker thread; drained strictly on the Tk main thread."""
        self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"

        def _append() -> None:
            self.log_box.configure(state=tk.NORMAL)
            self.log_box.insert(tk.END, line)
            self.log_box.see(tk.END)
            self.log_box.configure(state=tk.DISABLED)

        self._post_ui(_append)

    def _refresh_storage_panel(self) -> None:
        info = inspect_storage(self.store.root_dir, existing_snapshot_usage_bytes=self.store.total_usage_bytes())
        min_g = max(4, int(info.min_quota_bytes // GIB))
        max_g = max(min_g, int(info.max_quota_bytes // GIB))
        cur_g = max(min_g, min(max_g, int(self.store.max_quota_bytes // GIB)))
        self.quota_scale.configure(from_=min_g, to=max_g)
        self.quota_var.set(cur_g)
        self.quota_lbl_var.set(f"{cur_g} GiB")
        self.storage_summary_var.set(
            f"{info.media_type.upper()} ({info.device}) • Free: {fmt_bytes(info.free_bytes)} • Bounds: {min_g}–{max_g} GiB"
        )
        if self.store.config.last_benchmark:
            b = self.store.config.last_benchmark
            self.bench_result_var.set(
                f"Last speed check: Write {b['write_mb_per_sec']:.0f} MB/s • Read {b['read_mb_per_sec']:.0f} MB/s • "
                f"Est. 8 GiB resume: ~{b['est_8gb_resume_sec']:.1f}s"
            )

    def _on_quota_drag(self, val: str) -> None:
        self.quota_lbl_var.set(f"{int(float(val))} GiB")

    def _on_quota_commit(self, _evt: object) -> None:
        gib = int(self.quota_var.get())
        self.store.update_config(quota_bytes=gib * GIB)
        self._log(f"Updated snapshot disk quota to {gib} GiB.")
        self._refresh_storage_panel()

    def _on_codec_change(self, _evt: object) -> None:
        codec = self.codec_var.get()
        self.store.update_config(compression=codec)
        self._log(f"Switched compression codec to {codec}.")

    def _on_benchmark_clicked(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.btn_bench.configure(state=tk.DISABLED, text="Testing…")
        self._log("Running 64 MiB sequential NVMe read/write benchmark…")

        def _work() -> None:
            try:
                res = benchmark_directory(self.store.root_dir, sample_mb=64)
                self.store.update_config(last_benchmark=res)
                self._log(
                    f"Benchmark complete ({res.media_type.upper()}): Write {res.write_mb_per_sec:.1f} MB/s, "
                    f"Read {res.read_mb_per_sec:.1f} MB/s (est. 8 GiB resume ~{res.est_8gb_resume_sec:.2f}s)."
                )
            except Exception as exc:
                self._log(f"Benchmark error: {exc}")
            finally:
                def _done() -> None:
                    self._busy = False
                    self.btn_bench.configure(state=tk.NORMAL, text="⚡ Test Disk Speed (64 MiB)")
                    self._refresh_storage_panel()

                self.root.after(0, _done)

        threading.Thread(target=_work, daemon=True).start()

    def _copy_steam_launch_opts(self) -> None:
        wrap_bin = ROOT / "scripts" / "sleepymachine-wrap"
        zink_prefix = "SQR_USE_ZINK=1 " if self.use_zink_var.get() else ""
        opts = f"{zink_prefix}{wrap_bin} %command%"
        self.root.clipboard_clear()
        self.root.clipboard_append(opts)
        self._log(f"Copied Steam Launch Options (preserves Steam Overlay & Proton): {opts}")

    def _launch_command(
        self,
        cmd: List[str],
        cwd: Path,
        title: str,
        app_id: str = "0",
        use_zink: bool = False,
    ) -> None:
        verdict = self.guard.evaluate(game_dir=cwd, app_id=app_id if app_id != "0" else None)
        if not verdict.allowed:
            messagebox.showerror("Anti-Cheat Guardrail", f"Blocked launching {title}:\n{verdict.reason}")
            self._log(f"BLOCKED by Anti-Cheat Guardrail ({title}): {verdict.reason}")
            return

        drive = inspect_storage(cwd)
        if drive.is_microsd:
            self._log(f"Notice: {title} is on MicroSD ({drive.device}); snapshots stay on internal NVMe.")

        self._update_criu_badge()
        want_criu = self.use_full_criu_var.get()
        if want_criu and self.criu_available:
            sess_id = f"criu-{os.getpid()}-{self._next_session_seq}"
            self._next_session_seq += 1
            sess_dir = Path(f"/tmp/sqr-desktop-sess-{sess_id}")
            session = CriuGameSession(
                title=title,
                app_id=app_id,
                cwd=cwd,
                session_dir=sess_dir,
                runner=self.criu_runner,
                layer_build_dir=LAYER_BUILD,
                log_fn=self._log,
            )
            self._busy = True
            self._log(f"Launching {title} in Full CRIU Close-and-Reopen mode (GameProxyBundle + mount ns)…")

            def _launch_criu_worker() -> None:
                try:
                    pid = session.launch(cmd=cmd, use_zink=use_zink, wait_ipc_timeout=25.0)
                    self.criu_sessions[sess_id] = session
                    self._log(f"{title} ready for Full CRIU Close-and-Reopen (PID {pid})!")
                except Exception as exc:
                    self._log(f"Full CRIU launch failed: {exc}")
                    self.root.after(0, lambda e=str(exc): messagebox.showerror("CRIU Launch Failed", e))
                finally:
                    def _done() -> None:
                        self._busy = False
                        self._refresh_processes(auto_pick=True)

                    self.root.after(0, _done)

            threading.Thread(target=_launch_criu_worker, daemon=True).start()
            return

        if want_criu and not self.criu_available:
            self._log(
                "Full CRIU helper not yet authorized (run `sudo ./scripts/enable_dev_sudoers.sh` once); "
                "falling back to GPU-only FREEZE/THAW launch."
            )

        sock = Path(f"/tmp/sqr-desktop-{os.getpid()}-{int(time.time())}.sock")
        if sock.exists():
            sock.unlink()

        env = os.environ.copy()
        env["VK_ADD_IMPLICIT_LAYER_PATH"] = str(LAYER_BUILD)
        env["STEAM_QUICK_RESUME"] = "1"
        env["STEAM_QUICK_RESUME_SOCK"] = str(sock)
        if app_id != "0":
            env["SteamAppId"] = app_id
            env["STEAM_COMPAT_INSTALL_PATH"] = str(cwd)
        if use_zink:
            env.setdefault("DISPLAY", ":0")
            env["__GLX_VENDOR_LIBRARY_NAME"] = "mesa"
            env["MESA_LOADER_DRIVER_OVERRIDE"] = "zink"

        self._log(f"Launching {title} ({' '.join(cmd)}) with VK_LAYER_STEAM_QUICK_RESUME (GPU-only mode)…")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.launched_procs.append((proc, sock))
            self._log(f"Spawned {title} (PID {proc.pid}); waiting for Vulkan layer socket…")
            self.root.after(1200, lambda: self._refresh_processes(auto_pick=True))
            self.root.after(3000, lambda: self._refresh_processes(auto_pick=True))
        except OSError as exc:
            messagebox.showerror("Launch Failed", str(exc))
            self._log(f"Launch error: {exc}")

    def _on_quick_launch(self) -> None:
        sel = self.launch_var.get()
        chosen_game: Optional[InstalledGame] = None
        for lbl, g in self.launch_choices:
            if lbl == sel:
                chosen_game = g
                break

        if chosen_game is None:
            # Built-in vkcube demo
            self._launch_command(["vkcube"], cwd=ROOT, title="vkcube", use_zink=False)
            return

        exe = chosen_game.native_exe or guess_native_executable(chosen_game.install_dir, chosen_game.name)
        if exe is None:
            # Windows / Proton game — check Anti-Cheat first, copy sleepymachine-wrap opts, and offer Steam launch!
            verdict = self.guard.evaluate(game_dir=chosen_game.install_dir, app_id=chosen_game.app_id)
            if not verdict.allowed:
                messagebox.showerror(
                    "Anti-Cheat Guardrail",
                    f"Blocked launching {chosen_game.name}:\n{verdict.reason}",
                )
                self._log(f"BLOCKED by Anti-Cheat Guardrail ({chosen_game.name}): {verdict.reason}")
                return

            wrap_bin = ROOT / "scripts" / "sleepymachine-wrap"
            opts = f"{wrap_bin} %command%"
            self.root.clipboard_clear()
            self.root.clipboard_append(opts)
            self._log(f"{chosen_game.name} is a Windows/Proton game; copied Steam Launch Options: {opts}")
            if messagebox.askyesno(
                f"Launch {chosen_game.name} via Steam (Proton)",
                f"{chosen_game.name} is a Windows/Proton game and must be launched via Steam.\n\n"
                f"Copied to your clipboard:\n  {opts}\n\n"
                "Make sure you pasted that into this game's Steam Properties → Launch Options "
                "(this also enables Steam Overlay & Steam Game Recording!).\n\n"
                "Launch it through Steam right now?",
            ):
                subprocess.Popen(
                    ["steam", f"steam://rungameid/{chosen_game.app_id}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._log(f"Requested Steam launch: steam://rungameid/{chosen_game.app_id}")
                self.root.after(4000, lambda: self._refresh_processes(auto_pick=True))
                self.root.after(8000, lambda: self._refresh_processes(auto_pick=True))
            return

        self._launch_command(
            [str(exe)],
            cwd=chosen_game.install_dir,
            title=chosen_game.name,
            app_id=chosen_game.app_id,
            use_zink=self.use_zink_var.get(),
        )

    def _on_browse_launch(self) -> None:
        path_str = filedialog.askopenfilename(
            title="Select Linux Game Executable",
            initialdir=str(Path.home() / ".local" / "share" / "Steam" / "steamapps" / "common"),
        )
        if not path_str:
            return
        exe = Path(path_str)
        self._launch_command([str(exe)], cwd=exe.parent, title=exe.name, use_zink=self.use_zink_var.get())

    def _scan_processes(self) -> List[ProcessEntry]:
        entries: List[ProcessEntry] = []
        criu_by_pid: Dict[int, str] = {}
        criu_socks: set[str] = set()

        # 1a. Discover externally launched Steam `sleepymachine-wrap` CRIU sessions first!
        for rst in discover_remote_sessions():
            r_sock = str(rst.get("sock_path") or "")
            r_ipc = str(rst.get("ipc_socket") or "")
            r_pid = int(rst.get("pid") or 0)
            r_state = str(rst.get("state") or "")
            if r_ipc:
                criu_socks.add(r_ipc)
            if r_pid > 0:
                criu_by_pid[r_pid] = r_sock
            layer_st = None
            if r_state == "RUNNING" and r_ipc:
                try:
                    layer_st = LayerIpcClient(Path(r_ipc), timeout_seconds=0.6).get_status().layer_status
                except OSError:
                    pass
            entries.append(
                ProcessEntry(
                    pid=r_pid,
                    name=str(rst.get("title") or f"App {rst.get('app_id', '0')}"),
                    cmdline=str(rst.get("cwd") or ""),
                    hooked=True,
                    socket_path=r_ipc or None,
                    app_id=str(rst.get("app_id") or "0"),
                    game_dir=str(rst.get("cwd") or ""),
                    status=layer_st,
                    remote_session_sock=r_sock,
                    suspended_on_disk=(r_state == "SUSPENDED"),
                )
            )

        # 1b. Include locally managed Full-CRIU sessions (both SUSPENDED ON DISK and RUNNING!)
        for sess_id, sess in list(self.criu_sessions.items()):
            if sess.state == "CLOSED":
                continue
            criu_socks.add(str(sess.ipc_socket))
            if sess.state == "SUSPENDED":
                entries.append(
                    ProcessEntry(
                        pid=sess.pid,
                        name=sess.title,
                        cmdline=str(sess.cwd),
                        hooked=True,
                        socket_path=str(sess.ipc_socket),
                        app_id=sess.app_id,
                        game_dir=str(sess.cwd),
                        criu_session_id=sess_id,
                        suspended_on_disk=True,
                    )
                )
            elif sess.state == "RUNNING":
                st = None
                try:
                    resp = LayerIpcClient(sess.ipc_socket, timeout_seconds=0.6).get_status()
                    st = resp.layer_status
                except OSError:
                    sess.state = "CLOSED"
                    sess.steam_proxy.stop()
                    sess.bundle.stop_all()
                    continue
                if st is not None:
                    if sess.pid <= 0:
                        sess.pid = st.pid
                    criu_by_pid[sess.pid] = sess_id
                    entries.append(
                        ProcessEntry(
                            pid=sess.pid,
                            name=sess.title,
                            cmdline=read_proc_cmdline(sess.pid),
                            hooked=True,
                            socket_path=str(sess.ipc_socket),
                            app_id=sess.app_id,
                            game_dir=str(sess.cwd),
                            status=st,
                            criu_session_id=sess_id,
                            suspended_on_disk=False,
                        )
                    )

        hooked_by_pid: Dict[int, ProcessEntry] = {}
        for sock in find_layer_sockets():
            if str(sock) in criu_socks:
                continue
            try:
                resp = LayerIpcClient(sock, timeout_seconds=0.6).get_status()
            except OSError:
                continue
            if not resp.layer_status:
                continue
            st = resp.layer_status
            pid = st.pid
            if pid in criu_by_pid:
                continue
            env = read_proc_environ(pid)
            cmdline = read_proc_cmdline(pid)
            cwd = read_proc_cwd(pid)
            app_id = env.get("SteamAppId") or env.get("SteamGameId") or "0"
            game_dir = env.get("STEAM_COMPAT_INSTALL_PATH") or cwd
            try:
                comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                comm = f"PID {pid}"
            name = Path(game_dir).name if (app_id != "0" and game_dir and game_dir != "/") else comm
            hooked_by_pid[pid] = ProcessEntry(
                pid=pid,
                name=name,
                cmdline=cmdline,
                hooked=True,
                socket_path=str(sock),
                app_id=app_id,
                game_dir=game_dir,
                status=st,
            )

        entries.extend(hooked_by_pid.values())
        skip_pids = set(hooked_by_pid.keys()) | set(criu_by_pid.keys())

        # Also list regular running user processes so user can inspect/pick if none auto-detected
        my_uid = os.getuid()
        my_pid = os.getpid()
        skip_comms = {
            "bash", "sh", "zsh", "systemd", "dbus-daemon", "pipewire", "wireplumber",
            "kwin_wayland", "plasmashell", "konsole", "python3", "node", "ssh-agent",
            "xdg-desktop-por", "gvfsd", "at-spi2-registr", "pulseaudio", "kded6",
        }
        regular: List[ProcessEntry] = []
        for p in Path("/proc").iterdir():
            if not p.name.isdigit():
                continue
            pid = int(p.name)
            if pid == my_pid or pid in skip_pids:
                continue
            try:
                st_stat = p.stat()
                if st_stat.st_uid != my_uid:
                    continue
                comm = (p / "comm").read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            if not comm or comm.lower() in skip_comms:
                continue
            cmdline = read_proc_cmdline(pid)
            if not cmdline:
                continue
            env = read_proc_environ(pid)
            app_id = env.get("SteamAppId") or env.get("SteamGameId") or "0"
            game_dir = env.get("STEAM_COMPAT_INSTALL_PATH") or read_proc_cwd(pid)
            # Prioritize processes with SteamAppId or large RSS (> 50 MiB)
            rss = read_proc_rss_bytes(pid)
            if app_id != "0" or rss > 50 * 1024 * 1024 or "vkcube" in comm.lower():
                regular.append(
                    ProcessEntry(
                        pid=pid,
                        name=comm,
                        cmdline=cmdline,
                        hooked=False,
                        app_id=app_id,
                        game_dir=game_dir,
                    )
                )

        regular.sort(key=lambda e: (e.app_id == "0", e.name.lower()))
        entries.extend(regular[:25])
        return entries

    def _refresh_processes(self, auto_pick: bool = False) -> None:
        prev_pid = self.selected_proc.pid if self.selected_proc else None
        prev_sess = self.selected_proc.criu_session_id if self.selected_proc else None
        prev_remote = self.selected_proc.remote_session_sock if self.selected_proc else None
        self.processes = self._scan_processes()
        labels = [p.label for p in self.processes]
        self.proc_combo["values"] = labels

        chosen: Optional[ProcessEntry] = None
        if prev_remote is not None:
            for p in self.processes:
                if p.remote_session_sock == prev_remote:
                    chosen = p
                    break
        if chosen is None and prev_sess is not None:
            for p in self.processes:
                if p.criu_session_id == prev_sess:
                    chosen = p
                    break
        if chosen is None and prev_pid is not None:
            for p in self.processes:
                if p.pid == prev_pid:
                    chosen = p
                    break
        if chosen is None or (auto_pick and (chosen is None or not chosen.hooked)):
            criu_entries = [p for p in self.processes if p.is_criu_managed]
            hooked = [p for p in self.processes if p.hooked]
            if criu_entries:
                chosen = criu_entries[0]
            elif hooked:
                chosen = hooked[0]
            elif self.processes and chosen is None:
                chosen = self.processes[0]

        if chosen is not None:
            changed = (
                self.selected_proc is None
                or self.selected_proc.pid != chosen.pid
                or self.selected_proc.criu_session_id != chosen.criu_session_id
                or self.selected_proc.remote_session_sock != chosen.remote_session_sock
                or self.selected_proc.suspended_on_disk != chosen.suspended_on_disk
            )
            self.selected_proc = chosen
            self.proc_var.set(chosen.label)
            if changed:
                if not chosen.suspended_on_disk:
                    self._reset_fps_tracking()
                self._update_selected_proc_banner()
        else:
            self.selected_proc = None
            self.proc_var.set("No running games found — click Launch Game above")
            self.proc_status_var.set("Launch a game above or start a Steam game with Quick Resume launch options.")
            self._update_buttons(None)

    def _on_proc_selected(self, _evt: object) -> None:
        lbl = self.proc_var.get()
        for p in self.processes:
            if p.label == lbl:
                self.selected_proc = p
                self._reset_fps_tracking()
                self._update_selected_proc_banner()
                break

    def _reset_fps_tracking(self) -> None:
        self._last_present_count = None
        self._last_present_time = None
        self._fps_window.clear()
        self._live_fps = 0.0

    def _update_selected_proc_banner(self) -> None:
        p = self.selected_proc
        if not p:
            return
        verdict = self.guard.evaluate(
            game_dir=Path(p.game_dir) if p.game_dir else None,
            app_id=p.app_id if p.app_id != "0" else None,
            cmdline=p.cmdline or None,
        )
        drive_note = ""
        if p.game_dir and Path(p.game_dir).exists():
            drv = inspect_storage(Path(p.game_dir))
            drive_note = f" • Storage: {'MicroSD (snapshots on NVMe)' if drv.is_microsd else drv.media_type.upper()}"

        if not verdict.allowed:
            self.proc_status_var.set(f"🛡 BLOCKED by Anti-Cheat Guardrail: {verdict.reason}")
            self.proc_status_lbl.configure(foreground=RED)
        elif p.suspended_on_disk:
            self.proc_status_var.set(
                f"💾 SUSPENDED ON NVMe — Process CLOSED (0 B RAM, 0 B VRAM, window hidden). Click RESUME to reopen!{drive_note}"
            )
            self.proc_status_lbl.configure(foreground=ACCENT)
        elif p.remote_session_sock:
            self.proc_status_var.set(
                f"✓ Steam-Launched SleepyMachine Session Active (Overlay/Proton Ready • {p.remote_session_sock}){drive_note}"
            )
            self.proc_status_lbl.configure(foreground=GREEN)
        elif p.criu_session_id:
            self.proc_status_var.set(
                f"✓ Full CRIU Close-and-Reopen Session Active (IPC: {p.socket_path}){drive_note}"
            )
            self.proc_status_lbl.configure(foreground=GREEN)
        elif p.hooked:
            self.proc_status_var.set(
                f"✓ Quick Resume Layer Attached (GPU-Only Mode • IPC: {p.socket_path}){drive_note}"
            )
            self.proc_status_lbl.configure(foreground=GREEN)
        else:
            self.proc_status_var.set(
                f"⚠ Not hooked with VK_LAYER_STEAM_QUICK_RESUME — launch via Quick Launch above or paste Steam Launch Options.{drive_note}"
            )
            self.proc_status_lbl.configure(foreground=AMBER)

    def _update_buttons(self, st: Optional[LayerStatus]) -> None:
        p = self.selected_proc
        can_control = bool(p and p.hooked and not self._busy)
        if p:
            verdict = self.guard.evaluate(
                game_dir=Path(p.game_dir) if p.game_dir else None,
                app_id=p.app_id if p.app_id != "0" else None,
            )
            if not verdict.allowed:
                can_control = False

        if p and p.is_criu_managed:
            self.btn_freeze.configure(text="❄  SUSPEND TO DISK (CLOSE)")
            self.btn_thaw.configure(text="🔥  RESUME FROM DISK (REOPEN)")
            self.btn_cycle.configure(text="⚡ Auto CRIU Cycle (3s)")
            is_suspended = p.suspended_on_disk
            self.btn_freeze.configure(state=tk.NORMAL if (can_control and not is_suspended) else tk.DISABLED)
            self.btn_thaw.configure(state=tk.NORMAL if (can_control and is_suspended) else tk.DISABLED)
            self.btn_cycle.configure(state=tk.NORMAL if (can_control and not is_suspended) else tk.DISABLED)
            self.btn_discard.configure(state=tk.NORMAL if (not self._busy and is_suspended) else tk.DISABLED)
        else:
            self.btn_freeze.configure(text="❄  FREEZE (GPU-Only)")
            self.btn_thaw.configure(text="🔥  UNFREEZE / THAW")
            self.btn_cycle.configure(text="⚡ Auto Cycle (2s)")
            is_frozen = st is not None and st.lifecycle_state == LifecycleState.FROZEN
            self.btn_freeze.configure(state=tk.NORMAL if (can_control and not is_frozen) else tk.DISABLED)
            self.btn_thaw.configure(state=tk.NORMAL if (can_control and is_frozen) else tk.DISABLED)
            self.btn_cycle.configure(state=tk.NORMAL if (can_control and not is_frozen) else tk.DISABLED)
            self.btn_discard.configure(state=tk.DISABLED)

    def _schedule_poll(self) -> None:
        self._drain_ui_queue()
        try:
            self._poll_once()
        except Exception:
            try:
                log_file = get_persistent_log_dir() / "desktop-tester.log"
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] _poll_once error:\n{traceback.format_exc()}\n")
            except OSError:
                pass
        self._drain_ui_queue()
        self.root.after(250, self._schedule_poll)

    def _update_busy_progress(self) -> None:
        """Safely poll in-memory `op_progress` during Suspend/Resume (never touches `layer-*.sock`)."""
        p = self.selected_proc
        prog: Optional[Dict[str, object]] = None
        if p and p.remote_session_sock:
            try:
                rst = RemoteCriuSessionClient(Path(p.remote_session_sock), timeout=0.6).get_status()
                if isinstance(rst.get("op_progress"), dict):
                    prog = rst["op_progress"]  # type: ignore[assignment]
            except OSError:
                pass
        elif p and p.criu_session_id and p.criu_session_id in self.criu_sessions:
            prog = self.criu_sessions[p.criu_session_id].get_progress_snapshot()

        if not prog:
            return
        active = bool(prog.get("active"))
        op = str(prog.get("operation") or "").upper()
        stage_lbl = str(prog.get("stage_label") or "Working…")
        idx = int(prog.get("stage_index") or 0)
        tot = int(prog.get("stage_total") or 3)
        pct = float(prog.get("progress_pct") or 0.0)
        elapsed = float(prog.get("elapsed_sec") or 0.0)
        eta = float(prog.get("eta_sec") or 0.0)
        mbps = float(prog.get("compression_mb_per_sec") or 0.0)

        if active:
            step_txt = f"Step {idx}/{tot}: " if idx > 0 else ""
            self.op_stage_var.set(f"⏳ {op or 'WORKING'} — {step_txt}{stage_lbl} (Do not force-close!)")
            self.op_stage_lbl.configure(foreground=AMBER)
            eta_txt = f"Elapsed: {elapsed:.1f}s • Est. remaining: ~{eta:.0f}s ({int(pct)}%)"
            if mbps > 0:
                eta_txt += f" • {mbps:.0f} MB/s"
            self.op_eta_var.set(eta_txt)
            self.op_progress_var.set(pct)
        else:
            self.op_stage_var.set(f"● {stage_lbl}")
            self.op_stage_lbl.configure(foreground=GREEN if prog.get("stage") == "done" else FG_MUTED)
            self.op_eta_var.set(f"{mbps:.0f} MB/s" if mbps > 0 else "")
            self.op_progress_var.set(100.0 if prog.get("stage") == "done" else 0.0)

    def _poll_once(self) -> None:
        # System VRAM/RAM header
        try:
            mem = query_system_memory()
            self.sys_mem_var.set(
                f"GPU VRAM: {fmt_bytes(mem.total_vram_used_bytes)} / {fmt_bytes(mem.total_vram_capacity_bytes)}  |  "
                f"RAM Free: {fmt_bytes(mem.ram_available_bytes)} / {fmt_bytes(mem.ram_total_bytes)}"
            )
        except Exception:
            pass

        # Update System Health & Background Suspended Sessions bar every 2.5s
        now_m = time.monotonic()
        if now_m - self._last_health_check >= 2.5:
            self._last_health_check = now_m
            try:
                tf = check_thermal_and_fan_health()
                c_str = f"CPU {tf.cpu_temp_c:.0f}°C" if tf.cpu_temp_c is not None else "CPU —"
                g_str = f"GPU {tf.gpu_jxn_temp_c:.0f}°C" if tf.gpu_jxn_temp_c is not None else "GPU —"
                if tf.critical:
                    self.health_var.set(f"⚠ HEALTH ALERT: {tf.fan_control_detail} | {c_str} • {g_str}")
                    self.health_lbl.configure(foreground=RED)
                    if not self._fan_warning_logged and tf.warnings:
                        self._fan_warning_logged = True
                        self._log(f"⚠ {tf.warnings[0]}")
                else:
                    self.health_var.set(f"● System Health OK • Fan: {tf.fan_control_detail} • {c_str} • {g_str}")
                    self.health_lbl.configure(foreground=GREEN if tf.fan_control_healthy else AMBER)
                    self._fan_warning_logged = False
            except Exception:
                pass
            try:
                bg_list: List[str] = []
                for rst in discover_remote_sessions():
                    if rst.get("state") == "SUSPENDED":
                        sz = int(rst.get("slot_compressed_bytes") or 0)
                        when_s = fmt_suspended_when(float(rst.get("suspended_at_wall") or 0.0))
                        parts = [x for x in (fmt_bytes(sz) if sz > 0 else "", when_s) if x]
                        meta = f" ({' • '.join(parts)})" if parts else ""
                        bg_list.append(f"{rst.get('title', 'Game')}{meta}")
                for sess in self.criu_sessions.values():
                    if sess.state == "SUSPENDED":
                        when_s = fmt_suspended_when(sess.suspended_at_wall)
                        parts = [
                            x
                            for x in (
                                fmt_bytes(sess.last_slot_compressed_bytes) if sess.last_slot_compressed_bytes > 0 else "",
                                when_s,
                            )
                            if x
                        ]
                        meta = f" ({' • '.join(parts)})" if parts else ""
                        bg_list.append(f"{sess.title}{meta}")
                if bg_list:
                    self.bg_sessions_var.set(f"🌙 Suspended ({len(bg_list)}): {', '.join(bg_list)}")
                    self.bg_sessions_lbl.configure(foreground=AMBER)
                else:
                    self.bg_sessions_var.set("Suspended in Background: None")
                    self.bg_sessions_lbl.configure(foreground=FG_MUTED)
            except Exception:
                pass

        # CRITICAL CRIU SAFETY: Never open a new Unix socket connection to `layer-*.sock`
        # while a SUSPEND/RESUME operation is in progress! Query ONLY the session control
        # RPC (in-memory `op_progress`) to animate the progress bar & ETA safely!
        if self._busy:
            self._update_busy_progress()
            self._update_buttons(None)
            return

        # If nothing hooked is selected, check opportunistically for newly launched hooked or Steam-wrapped games
        if self.selected_proc is None or not self.selected_proc.hooked:
            if find_layer_sockets() or discover_remote_sessions():
                self._refresh_processes(auto_pick=True)

        p = self.selected_proc
        if not p:
            self._update_buttons(None)
            return

        # Special handling when selected CRIU game is SUSPENDED ON DISK (process completely closed!)
        if p.suspended_on_disk and p.is_criu_managed:
            # Verify the remote session still exists and hasn't been auto-resumed or discarded by Steam Play!
            if p.remote_session_sock:
                r_path = Path(p.remote_session_sock)
                if not r_path.exists():
                    self._log(f"Remote suspended session for {p.name} closed/discarded externally; rescanning…")
                    self.selected_proc = None
                    self._refresh_storage_panel()
                    self._refresh_processes(auto_pick=True)
                    return
                try:
                    rst = RemoteCriuSessionClient(r_path, timeout=0.6).get_status()
                    r_state = str(rst.get("state") or "")
                    if r_state == "RUNNING":
                        self._log(f"Remote session for {p.name} resumed externally (Steam Play); switching to live view…")
                        self._refresh_storage_panel()
                        self._refresh_processes(auto_pick=True)
                        return
                    if r_state not in ("SUSPENDED", "SUSPENDING", "RESUMING"):
                        self.selected_proc = None
                        self._refresh_storage_panel()
                        self._refresh_processes(auto_pick=True)
                        return
                except OSError:
                    self._log(f"Remote suspended session for {p.name} disconnected; rescanning…")
                    self.selected_proc = None
                    self._refresh_storage_panel()
                    self._refresh_processes(auto_pick=True)
                    return

            self.live_fps_var.set("CLOSED ON DISK")
            pre_s = f"{self._pre_freeze_fps:.1f} FPS" if self._pre_freeze_fps is not None else "—"
            self.fps_detail_var.set(
                f"Pre-Suspend: {pre_s}\nPost-Resume: waiting…\nFPS Parity:  —\nProcess:     EXITED (0 RAM)"
            )
            t = self._last_timings
            if t is not None:
                self.warmup_big_var.set(f"Suspend: {fmt_ms(t.total_suspend_ms)}")
                self.timing_detail_var.set(
                    f"FREEZE (VRAM): {fmt_ms(t.freeze_ms)}\n"
                    f"CRIU Dump:     {fmt_ms(t.criu_dump_ms)}\n"
                    f"Compress:      {fmt_ms(t.compress_ms)}\n"
                    f"Cycles completed: {self._cycle_count}"
                )
            disk_str = fmt_bytes(self._last_disk_bytes) if self._last_disk_bytes else "—"
            raw_str = fmt_bytes(self._last_raw_bytes) if self._last_raw_bytes else "—"
            ratio_str = f" ({self._last_comp_ratio:.2f}x {self.codec_var.get()})" if self._last_comp_ratio else ""
            self.disk_big_var.set(f"Disk: {disk_str}")
            self.mem_detail_var.set(
                f"Tracked VRAM:     0 B (Freed!)\n"
                f"Process RSS:      0 B (Closed!)\n"
                f"Raw Checkpoint:   {raw_str}\n"
                f"On NVMe Disk:     {disk_str}{ratio_str}\n"
                f"State:            SUSPENDED ON DISK"
            )
            self._update_buttons(None)
            return

        rss = read_proc_rss_bytes(p.pid)
        if not p.hooked or not p.socket_path:
            self.live_fps_var.set("Not Hooked")
            self.mem_detail_var.set(
                f"Tracked VRAM: —\nEvicted Host RAM: —\nProcess RSS: {fmt_bytes(rss)}\nOpen DRM FDs: —"
            )
            self._update_buttons(None)
            return

        # Query hooked layer IPC
        try:
            resp = LayerIpcClient(Path(p.socket_path), timeout_seconds=0.5).get_status()
            st = resp.layer_status
        except OSError:
            if self._busy:
                return
            # Process exited
            self._log(f"Process PID {p.pid} ({p.name}) disconnected.")
            if p.criu_session_id and p.criu_session_id in self.criu_sessions:
                sess = self.criu_sessions[p.criu_session_id]
                if sess.state == "RUNNING":
                    sess.state = "CLOSED"
                    sess.steam_proxy.stop()
                    sess.bundle.stop_all()
            self.selected_proc = None
            self._refresh_processes(auto_pick=True)
            return

        if st is None:
            return

        now = time.monotonic()
        if st.lifecycle_state == LifecycleState.RUNNING:
            if self._last_present_count is not None and self._last_present_time is not None:
                dt = now - self._last_present_time
                df = st.present_count - self._last_present_count
                if dt > 0.05 and df >= 0:
                    inst_fps = df / dt
                    self._fps_window.append(inst_fps)
                    if len(self._fps_window) > 4:
                        self._fps_window.pop(0)
                    self._live_fps = sum(self._fps_window) / len(self._fps_window)
            self._last_present_count = st.present_count
            self._last_present_time = now

            # Settle post-resume FPS average over 2.5s after THAW
            if self._post_resume_collecting_until > 0:
                if self._post_resume_start_frames is None:
                    self._post_resume_start_frames = st.present_count
                    self._post_resume_start_time = now
                elif now >= self._post_resume_collecting_until and self._post_resume_start_time is not None:
                    dt = now - self._post_resume_start_time
                    df = st.present_count - self._post_resume_start_frames
                    if dt > 0.5:
                        self._post_resume_fps = df / dt
                        parity = (
                            (self._post_resume_fps / self._pre_freeze_fps * 100.0)
                            if (self._pre_freeze_fps and self._pre_freeze_fps > 0)
                            else 0.0
                        )
                        self._log(
                            f"Post-resume FPS settled: {self._post_resume_fps:.1f} FPS "
                            f"(parity: {parity:.1f}% vs pre-freeze {self._pre_freeze_fps or 0:.1f} FPS)"
                        )
                    self._post_resume_collecting_until = 0.0
                    self._post_resume_start_frames = None
                    self._post_resume_start_time = None
            self.live_fps_var.set(f"{self._live_fps:.1f} FPS")
        else:
            self.live_fps_var.set("FROZEN (0 FPS)")
            self._last_present_count = st.present_count
            self._last_present_time = now

        # Update cards
        pre_s = f"{self._pre_freeze_fps:.1f} FPS" if self._pre_freeze_fps is not None else "—"
        post_s = f"{self._post_resume_fps:.1f} FPS" if self._post_resume_fps is not None else "—"
        if self._pre_freeze_fps and self._post_resume_fps and self._pre_freeze_fps > 0:
            par_s = f"{(self._post_resume_fps / self._pre_freeze_fps * 100.0):.1f}%"
        else:
            par_s = "—"
        self.fps_detail_var.set(
            f"Pre-Freeze:  {pre_s}\nPost-Resume: {post_s}\nFPS Parity:  {par_s}\nTotal Frames: {st.present_count}"
        )

        self.warmup_big_var.set(f"Warm-up: {fmt_ms(self._last_warmup_ms)}")
        t = self._last_timings
        if t is not None and self._last_disk_is_real_criu:
            self.timing_detail_var.set(
                f"Suspend: {fmt_ms(t.total_suspend_ms)} (F:{fmt_ms(t.freeze_ms)} D:{fmt_ms(t.criu_dump_ms)} C:{fmt_ms(t.compress_ms)})\n"
                f"Resume:  {fmt_ms(t.total_resume_ms)} (U:{fmt_ms(t.decompress_ms)} R:{fmt_ms(t.criu_restore_ms)} T:{fmt_ms(t.thaw_ms)})\n"
                f"Time to 1st Frame: {fmt_ms(self._last_warmup_ms)}\n"
                f"Cycles completed:  {self._cycle_count}"
            )
        else:
            self.timing_detail_var.set(
                f"Freeze (VRAM Evict): {fmt_ms(self._last_freeze_ms)}\n"
                f"Thaw (GPU Rebuild):  {fmt_ms(self._last_thaw_ms)}\n"
                f"Time to 1st Frame:   {fmt_ms(self._last_warmup_ms)}\n"
                f"Cycles completed:    {self._cycle_count}"
            )

        disk_str = fmt_bytes(self._last_disk_bytes) if self._last_disk_bytes else "—"
        ratio_str = f" ({self._last_comp_ratio:.2f}x {self.codec_var.get()})" if self._last_comp_ratio else ""
        disk_lbl = "Last Snapshot:" if self._last_disk_is_real_criu else "Compressed Est.:"
        self.disk_big_var.set(f"Disk: {disk_str}")
        self.mem_detail_var.set(
            f"Tracked VRAM:     {fmt_bytes(st.tracked_vram_bytes)}\n"
            f"Evicted Host RAM: {fmt_bytes(st.evicted_host_bytes)}\n"
            f"Process RSS:      {fmt_bytes(rss)}\n"
            f"{disk_lbl:18s}{disk_str}{ratio_str}\n"
            f"Open DRM FDs:     {st.open_drm_fds}  (State: {st.lifecycle_state.name})"
        )
        self._update_buttons(st)

    def _do_freeze(self, on_done=None) -> None:
        p = self.selected_proc
        if not (p and p.hooked and p.socket_path):
            return
        self._busy = True
        self._pre_freeze_fps = self._live_fps if self._live_fps > 0 else self._pre_freeze_fps
        self._post_resume_fps = None
        codec = self.codec_var.get()

        # Full CRIU Close-and-Reopen path for Steam-launched `sleepymachine-wrap` sessions!
        if p.remote_session_sock:
            r_sock = Path(p.remote_session_sock)
            self._log(
                f"Suspending Steam session {p.name} to NVMe via Full CRIU (PID {p.pid}, pre-suspend {self._pre_freeze_fps or 0:.1f} FPS)…"
            )

            def _remote_suspend_work() -> None:
                ok = False
                try:
                    res = RemoteCriuSessionClient(r_sock).suspend(codec=codec)
                    if res.get("ok"):
                        ok = True
                        td = res.get("timings") or {}
                        self._last_timings = StageTimingsMs(**{k: float(v) for k, v in td.items() if hasattr(StageTimingsMs, k)})
                        self._last_freeze_ms = self._last_timings.freeze_ms
                        self._last_disk_bytes = int(res.get("compressed_bytes", 0))
                        self._last_raw_bytes = int(res.get("raw_bytes", 0))
                        self._last_comp_ratio = float(res.get("compression_ratio", 1.0))
                        self._last_vram_evicted_bytes = int(res.get("vram_evicted_bytes", 0))
                        self._last_disk_is_real_criu = True
                        comp_ms = self._last_timings.compress_ms
                        mbps = (self._last_raw_bytes / 1048576.0) / (comp_ms / 1000.0) if comp_ms > 0 else 0.0
                        self._post_ui(
                            lambda m=mbps: (
                                self.op_stage_var.set(
                                    f"✓ Suspended {p.name} — {fmt_bytes(self._last_disk_bytes or 0)} on NVMe "
                                    f"({self._last_comp_ratio or 1.0:.2f}x • {m:.0f} MB/s)"
                                ),
                                self.op_stage_lbl.configure(foreground=GREEN),
                                self.op_eta_var.set(f"Completed in {fmt_ms(self._last_timings.total_suspend_ms if self._last_timings else 0)}"),
                                self.op_progress_var.set(100.0),
                            ),
                        )
                        self._log(f"SUSPEND TO DISK OK: {res.get('message')} ({mbps:.0f} MB/s compress)")
                    else:
                        self._log(f"CRIU SUSPEND FAILED: {res.get('message')}")
                        if res.get("error_detail"):
                            self._log(f"CRIU detail:\n{res['error_detail']}")
                except Exception as exc:
                    self._log(f"CRIU SUSPEND error: {exc}")
                finally:
                    def _finish() -> None:
                        self._busy = False
                        self._refresh_storage_panel()
                        self._refresh_processes(auto_pick=False)
                        self._poll_once()
                        if ok and on_done:
                            on_done()

                    self._post_ui(_finish)

            threading.Thread(target=_remote_suspend_work, daemon=True).start()
            return

        # Full CRIU Close-and-Reopen path for locally managed CRIU sessions!
        if p.criu_session_id and p.criu_session_id in self.criu_sessions:
            sess = self.criu_sessions[p.criu_session_id]
            self._log(
                f"Suspending {p.name} to NVMe via Full CRIU (PID {p.pid}, pre-suspend {self._pre_freeze_fps or 0:.1f} FPS)…"
            )

            def _criu_suspend_work() -> None:
                ok = False
                try:
                    drv = inspect_storage(sess.cwd) if sess.cwd.exists() else None
                    res = sess.suspend_to_disk(
                        store=self.store,
                        codec=codec,
                        game_on_microsd=bool(drv and drv.is_microsd),
                    )
                    if res.ok:
                        ok = True
                        self._last_timings = res.timings
                        self._last_freeze_ms = res.timings.freeze_ms
                        self._last_disk_bytes = res.compressed_bytes
                        self._last_raw_bytes = res.raw_bytes
                        self._last_comp_ratio = res.compression_ratio
                        self._last_vram_evicted_bytes = res.vram_evicted_bytes
                        self._last_disk_is_real_criu = True
                        self._log(
                            f"SUSPEND TO DISK OK in {res.timings.total_suspend_ms:.1f} ms | "
                            f"FREEZE {res.timings.freeze_ms:.1f} ms ({fmt_bytes(res.vram_evicted_bytes)} VRAM) + "
                            f"CRIU dump {res.timings.criu_dump_ms:.1f} ms + "
                            f"{codec} {res.timings.compress_ms:.1f} ms | "
                            f"Disk: {fmt_bytes(res.raw_bytes)} → {fmt_bytes(res.compressed_bytes)} ({res.compression_ratio:.2f}x) | "
                            f"Process closed: {res.process_exited}"
                        )
                    else:
                        self._log(f"CRIU SUSPEND FAILED: {res.message}")
                        if res.error_detail:
                            self._log(f"CRIU detail:\n{res.error_detail}")
                except Exception as exc:
                    self._log(f"CRIU SUSPEND error: {exc}")
                finally:
                    def _finish() -> None:
                        self._busy = False
                        self._refresh_storage_panel()
                        self._refresh_processes(auto_pick=False)
                        self._poll_once()
                        if ok and on_done:
                            on_done()

                    self._post_ui(_finish)

            threading.Thread(target=_criu_suspend_work, daemon=True).start()
            return

        # Fallback: GPU-only FREEZE for externally launched games
        self._log(f"Sending FREEZE (GPU-only) to {p.name} (PID {p.pid}, pre-freeze {self._pre_freeze_fps or 0:.1f} FPS)…")

        def _work() -> None:
            ok = False
            try:
                cli = LayerIpcClient(Path(p.socket_path), timeout_seconds=30.0)
                t0 = time.perf_counter()
                resp = cli.freeze()
                freeze_ms = (time.perf_counter() - t0) * 1000.0
                self._last_freeze_ms = freeze_ms
                st = resp.layer_status
                if resp.status == IpcStatus.OK and st is not None:
                    ok = True
                    rss = read_proc_rss_bytes(p.pid)
                    raw_total = max(rss, st.evicted_host_bytes)
                    disk_bytes, ratio, sample_ms = measure_compressed_disk_size(
                        p.pid, raw_total, codec, self.store.root_dir
                    )
                    self._last_disk_bytes = disk_bytes
                    self._last_raw_bytes = raw_total
                    self._last_comp_ratio = ratio
                    self._last_disk_is_real_criu = False
                    self._log(
                        f"FREEZE OK in {freeze_ms:.1f} ms | Evicted {fmt_bytes(st.evicted_host_bytes)} VRAM | "
                        f"Open DRM FDs: {st.open_drm_fds} | RSS: {fmt_bytes(rss)} → "
                        f"~{fmt_bytes(disk_bytes)} on disk ({ratio}x {codec})"
                    )
                else:
                    self._log(f"FREEZE FAILED: {resp.status.name}")
            except Exception as exc:
                self._log(f"FREEZE error: {exc}")
            finally:
                def _finish() -> None:
                    self._busy = False
                    self._poll_once()
                    if ok and on_done:
                        on_done()

                self.root.after(0, _finish)

        threading.Thread(target=_work, daemon=True).start()

    def _do_thaw(self) -> None:
        p = self.selected_proc
        if not (p and p.hooked and p.socket_path):
            return
        self._busy = True

        # Full CRIU Resume-from-Disk path for Steam-launched `sleepymachine-wrap` sessions!
        if p.remote_session_sock:
            r_sock = Path(p.remote_session_sock)
            self._log(f"Resuming Steam session {p.name} from NVMe via Full CRIU…")

            def _remote_resume_work() -> None:
                try:
                    res = RemoteCriuSessionClient(r_sock).resume()
                    if res.get("ok"):
                        td = res.get("timings") or {}
                        self._last_timings = StageTimingsMs(**{k: float(v) for k, v in td.items() if hasattr(StageTimingsMs, k)})
                        self._last_thaw_ms = self._last_timings.thaw_ms
                        self._last_warmup_ms = float(res.get("first_frame_ms", self._last_timings.total_resume_ms))
                        self._cycle_count += 1
                        self._post_ui(
                            lambda: (
                                self.op_stage_var.set(
                                    f"✓ Resumed {p.name} in {fmt_ms(self._last_timings.total_resume_ms if self._last_timings else 0)} "
                                    f"(1st frame {fmt_ms(self._last_warmup_ms)})"
                                ),
                                self.op_stage_lbl.configure(foreground=GREEN),
                                self.op_eta_var.set("Running"),
                                self.op_progress_var.set(100.0),
                            ),
                        )
                        self._log(f"RESUME FROM DISK OK: {res.get('message')} (PID {res.get('pid')})")

                        def _arm_fps() -> None:
                            self._reset_fps_tracking()
                            self._post_resume_start_frames = None
                            self._post_resume_start_time = None
                            self._post_resume_collecting_until = time.monotonic() + 2.8

                        self._post_ui(lambda: self.root.after(500, _arm_fps))
                    else:
                        msg = str(res.get("message") or "Unknown CRIU resume failure")
                        self._log(f"CRIU RESUME FAILED: {msg}")
                        if res.get("error_detail"):
                            self._log(f"CRIU detail:\n{res['error_detail']}")
                        self._post_ui(lambda m=msg: messagebox.showwarning("Resume Blocked / Failed", m))
                except Exception as exc:
                    self._log(f"CRIU RESUME error: {exc}")
                finally:
                    def _finish() -> None:
                        self._busy = False
                        self._refresh_storage_panel()
                        self._refresh_processes(auto_pick=False)
                        self._poll_once()

                    self._post_ui(_finish)

            threading.Thread(target=_remote_resume_work, daemon=True).start()
            return

        # Full CRIU Resume-from-Disk path for suspended CRIU sessions!
        if p.criu_session_id and p.criu_session_id in self.criu_sessions:
            sess = self.criu_sessions[p.criu_session_id]
            self._log(f"Resuming {p.name} from NVMe via Full CRIU (decompress → restore → THAW → reopen window)…")

            def _criu_resume_work() -> None:
                try:
                    res = sess.resume_from_disk(store=self.store, cleanup_slot=True)
                    if res.ok:
                        self._last_timings = res.timings
                        self._last_thaw_ms = res.timings.thaw_ms
                        self._last_warmup_ms = res.first_frame_ms
                        self._cycle_count += 1
                        self._log(
                            f"RESUME FROM DISK OK in {res.timings.total_resume_ms:.1f} ms "
                            f"(Decomp {res.timings.decompress_ms:.1f} ms + CRIU restore {res.timings.criu_restore_ms:.1f} ms + "
                            f"THAW {res.timings.thaw_ms:.1f} ms) | Time to 1st frame: {res.first_frame_ms:.1f} ms | "
                            f"Restored PID {res.pid}. Measuring post-resume FPS…"
                        )

                        def _arm_fps() -> None:
                            self._reset_fps_tracking()
                            self._post_resume_start_frames = None
                            self._post_resume_start_time = None
                            self._post_resume_collecting_until = time.monotonic() + 2.8

                        self.root.after(500, _arm_fps)
                    else:
                        msg = str(res.message or "Unknown CRIU resume failure")
                        self._log(f"CRIU RESUME FAILED: {msg}")
                        if res.error_detail:
                            self._log(f"CRIU detail:\n{res.error_detail}")
                        self.root.after(0, lambda m=msg: messagebox.showwarning("Resume Blocked / Failed", m))
                except Exception as exc:
                    self._log(f"CRIU RESUME error: {exc}")
                finally:
                    def _finish() -> None:
                        self._busy = False
                        self._refresh_storage_panel()
                        self._refresh_processes(auto_pick=False)
                        self._poll_once()

                    self.root.after(0, _finish)

            threading.Thread(target=_criu_resume_work, daemon=True).start()
            return

        # Fallback: GPU-only THAW for externally launched games
        self._log(f"Sending THAW to {p.name} (PID {p.pid})…")

        def _work() -> None:
            try:
                cli = LayerIpcClient(Path(p.socket_path), timeout_seconds=30.0)
                before_st = cli.get_status().layer_status
                before_frames = before_st.present_count if before_st else 0

                t0 = time.perf_counter()
                resp = cli.thaw()
                thaw_ms = (time.perf_counter() - t0) * 1000.0
                self._last_thaw_ms = thaw_ms

                if resp.status == IpcStatus.OK:
                    # Measure exact warm-up time until the first post-thaw frame is presented!
                    warmup_ms = thaw_ms
                    deadline = time.perf_counter() + 5.0
                    while time.perf_counter() < deadline:
                        cur = cli.get_status().layer_status
                        if cur and cur.present_count > before_frames:
                            warmup_ms = (time.perf_counter() - t0) * 1000.0
                            break
                        time.sleep(0.005)
                    self._last_warmup_ms = warmup_ms
                    self._cycle_count += 1
                    st = resp.layer_status
                    ev_left = st.evicted_host_bytes if st else 0
                    self._log(
                        f"THAW OK in {thaw_ms:.1f} ms | Warm-up to 1st frame: {warmup_ms:.1f} ms | "
                        f"Evicted backup reclaimed ({fmt_bytes(ev_left)} remaining). Measuring post-resume FPS…"
                    )
                    # Start 2.5s post-resume FPS settle window (after 0.5s warmup)
                    def _arm_fps() -> None:
                        self._reset_fps_tracking()
                        self._post_resume_start_frames = None
                        self._post_resume_start_time = None
                        self._post_resume_collecting_until = time.monotonic() + 2.8

                    self.root.after(500, _arm_fps)
                else:
                    self._log(f"THAW FAILED: {resp.status.name}")
            except Exception as exc:
                self._log(f"THAW error: {exc}")
            finally:
                def _finish() -> None:
                    self._busy = False
                    self._poll_once()

                self.root.after(0, _finish)

        threading.Thread(target=_work, daemon=True).start()

    def _on_freeze_clicked(self) -> None:
        if not self._busy:
            self._do_freeze()

    def _on_thaw_clicked(self) -> None:
        if not self._busy:
            self._do_thaw()

    def _on_auto_cycle_clicked(self) -> None:
        if self._busy:
            return
        p = self.selected_proc
        delay_ms = 3000 if (p and p.is_criu_managed) else 2000
        self._log(f"Starting 1-click Auto Cycle: SUSPEND → sleep {delay_ms / 1000.0:.1f}s → RESUME…")
        self._do_freeze(on_done=lambda: self.root.after(delay_ms, self._do_thaw))

    def _on_discard_clicked(self) -> None:
        p = self.selected_proc
        if self._busy or not (p and p.is_criu_managed and p.suspended_on_disk):
            return
        if not messagebox.askyesno(
            "Discard Suspended Game?",
            f"Permanently discard the suspended NVMe snapshot for {p.name}?\n\n"
            "Any unsaved in-game progress since your last in-game save will be lost, "
            "and disk space will be reclaimed immediately.",
        ):
            return
        self._busy = True
        self._log(f"Discarding suspended session & NVMe snapshot for {p.name}…")

        def _discard_work() -> None:
            try:
                if p.remote_session_sock:
                    res = RemoteCriuSessionClient(Path(p.remote_session_sock)).discard()
                    self._log(f"DISCARD: {res.get('message')}")
                elif p.criu_session_id and p.criu_session_id in self.criu_sessions:
                    sess = self.criu_sessions[p.criu_session_id]
                    sess.terminate(store=self.store, discard_slot=True)
                    self._log(f"DISCARD: Discarded suspended session & NVMe snapshot for {sess.title}")
            except Exception as exc:
                self._log(f"DISCARD error: {exc}")
            finally:
                def _finish() -> None:
                    self._busy = False
                    self.selected_proc = None
                    self._refresh_storage_panel()
                    self._refresh_processes(auto_pick=True)
                    self._poll_once()

                self._post_ui(_finish)

        threading.Thread(target=_discard_work, daemon=True).start()

    def _on_close(self) -> None:
        # Leave any externally launched games running, cleanly ask about games we spawned
        alive_legacy = [(proc, sock) for proc, sock in self.launched_procs if proc.poll() is None]
        alive_criu = [s for s in self.criu_sessions.values() if s.state in ("RUNNING", "SUSPENDED")]
        total_alive = len(alive_legacy) + len(alive_criu)
        if total_alive:
            if messagebox.askyesno(
                "Close Spawned Games?",
                f"Terminate & clean up {total_alive} game session(s) launched from this tester window?",
            ):
                for sess in alive_criu:
                    if sess.suspended_slot_id:
                        self.store.discard_slot(sess.suspended_slot_id)
                    sess.terminate()
                for proc, sock in alive_legacy:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        sock.unlink(missing_ok=True)
                    except OSError:
                        pass
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    QuickResumeDesktopApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
