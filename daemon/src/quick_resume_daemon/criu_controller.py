"""Bubblewrap mount-namespace launcher and CRIU dump/restore controller.

Encodes the empirically verified SteamOS findings from HANDOFF.md:
  1. Launch resumable games inside `bwrap` with `/sys/kernel/tracing` masked
     so Mesa/RADV never opens `trace_marker` (fixes CRIU `Can't lookup mount=49`).
  2. Disable CRIU's stock `amdgpu_plugin` (incompatible with Vulkan/RADV);
     GPU/VRAM eviction is performed by VK_LAYER_STEAM_QUICK_RESUME beforehand.
  3. Compute and apply Linux Time Namespace (`CLONE_NEWTIME`) clock offsets on
     restore so CLOCK_MONOTONIC and CLOCK_BOOTTIME do not fast-forward.
"""

from __future__ import annotations

import math
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence


@dataclass(frozen=True)
class TimeNamespaceOffset:
    """Offsets applied via `unshare --time` or `/proc/self/timens_offsets` on restore."""

    monotonic_offset_sec: int
    boottime_offset_sec: int

    def format_timens_offsets(self) -> str:
        return (
            f"monotonic {self.monotonic_offset_sec} 0\n"
            f"boottime {self.boottime_offset_sec} 0\n"
        )

    def unshare_prefix(self, user_ns: bool = False) -> List[str]:
        cmd = ["unshare"]
        if user_ns:
            cmd.extend(["--user", "--map-root-user"])
        cmd.extend([
            "--time",
            "--monotonic", str(self.monotonic_offset_sec),
            "--boottime", str(self.boottime_offset_sec),
            "--",
        ])
        return cmd


def read_boottime_seconds() -> float:
    """Return CLOCK_BOOTTIME seconds (which advances across system S3/s2idle sleep)."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


def compute_restore_clock_offset(
    suspended_at_monotonic: float,
    resumed_at_monotonic: Optional[float] = None,
    suspended_at_boottime: Optional[float] = None,
    resumed_at_boottime: Optional[float] = None,
) -> TimeNamespaceOffset:
    """Return signed clock shifts for CLOCK_MONOTONIC and CLOCK_BOOTTIME.

    - Same-boot suspend/resume (including S3/s2idle sleep): `now >= suspended_at`,
      so offsets are negative to prevent clocks from fast-forwarding.
    - Cold-boot / post-reboot resume: the new kernel's clocks reset near 0
      (`now < suspended_at`), so offsets are POSITIVE (`suspended_at - now`) to
      ensure monotonic/boottime clocks resume seamlessly without going backwards!
    """
    now_mono = time.monotonic() if resumed_at_monotonic is None else resumed_at_monotonic
    # Always use math.ceil so `now + offset >= suspended_at` (monotonic NEVER goes backwards
    # even by a fraction of a second on either same-boot or cold-boot restore!).
    mono_offset = int(math.ceil(suspended_at_monotonic - now_mono))
    if suspended_at_boottime is not None and suspended_at_boottime > 0.0:
        now_boot = read_boottime_seconds() if resumed_at_boottime is None else resumed_at_boottime
        boot_offset = int(math.ceil(suspended_at_boottime - now_boot))
        # On same-boot sleep, CLOCK_BOOTTIME advances at least as much as CLOCK_MONOTONIC
        if mono_offset <= 0 and boot_offset > mono_offset:
            boot_offset = mono_offset
    else:
        boot_offset = mono_offset
    return TimeNamespaceOffset(
        monotonic_offset_sec=mono_offset,
        boottime_offset_sec=boot_offset,
    )


def build_bwrap_launch_cmd(
    target_cmd: Sequence[str],
    layer_manifest_dir: Optional[Path] = None,
    socket_path: Optional[Path] = None,
) -> tuple[List[str], Dict[str, str]]:
    """Build a `bwrap` command that masks /sys/kernel/tracing and enables the layer."""
    cmd: List[str] = [
        "bwrap",
        "--dev-bind", "/", "/",
        "--tmpfs", "/sys/kernel/tracing",
        "--",
        *target_cmd,
    ]

    env = os.environ.copy()
    env["STEAM_QUICK_RESUME"] = "1"
    env.pop("STEAM_QUICK_RESUME_DISABLE", None)
    if layer_manifest_dir is not None:
        existing = env.get("VK_ADD_IMPLICIT_LAYER_PATH", "")
        layer_dir_str = str(layer_manifest_dir.resolve())
        env["VK_ADD_IMPLICIT_LAYER_PATH"] = f"{layer_dir_str}:{existing}" if existing else layer_dir_str
    if socket_path is not None:
        env["STEAM_QUICK_RESUME_SOCK"] = str(socket_path)

    return cmd, env


def build_criu_dump_cmd(
    pid: int,
    images_dir: Path,
    empty_plugins_dir: Optional[Path] = None,
    extra_args: Sequence[str] = (),
) -> List[str]:
    """Build `criu dump` invocation with amdgpu_plugin disabled via empty --libdir."""
    plugins_dir = empty_plugins_dir or (images_dir / ".empty_plugins")
    return [
        "criu",
        "dump",
        "--tree", str(pid),
        "--images-dir", str(images_dir),
        "--libdir", str(plugins_dir),
        "--shell-job",
        "--tcp-established",
        "--ext-unix-sk",
        "--enable-external-masters",
        "--log-file", "dump.log",
        "-v4",
        *extra_args,
    ]


def build_criu_restore_cmd(
    images_dir: Path,
    clock_offset: Optional[TimeNamespaceOffset] = None,
    empty_plugins_dir: Optional[Path] = None,
    extra_args: Sequence[str] = (),
) -> List[str]:
    """Build `criu restore` invocation, optionally wrapped in a Linux Time Namespace."""
    plugins_dir = empty_plugins_dir or (images_dir / ".empty_plugins")
    cmd: List[str] = []
    if clock_offset is not None and (
        clock_offset.monotonic_offset_sec != 0 or clock_offset.boottime_offset_sec != 0
    ):
        cmd.extend(clock_offset.unshare_prefix(user_ns=False))

    cmd.extend([
        "criu",
        "restore",
        "--images-dir", str(images_dir),
        "--libdir", str(plugins_dir),
        "--shell-job",
        "--tcp-established",
        "--ext-unix-sk",
        "--restore-detached",
        "--log-file", "restore.log",
        "-v4",
        *extra_args,
    ])
    return cmd


class CriuController:
    """Process wrapper around bwrap, unshare --time, and CRIU."""

    def launch_masked(
        self,
        target_cmd: Sequence[str],
        layer_manifest_dir: Optional[Path] = None,
        socket_path: Optional[Path] = None,
    ) -> subprocess.Popen[bytes]:
        cmd, env = build_bwrap_launch_cmd(
            target_cmd=target_cmd,
            layer_manifest_dir=layer_manifest_dir,
            socket_path=socket_path,
        )
        return subprocess.Popen(cmd, env=env)

    def dump(self, pid: int, images_dir: Path, dry_run: bool = False) -> List[str]:
        images_dir.mkdir(parents=True, exist_ok=True)
        empty_plugins = images_dir / ".empty_plugins"
        empty_plugins.mkdir(parents=True, exist_ok=True)
        cmd = build_criu_dump_cmd(pid=pid, images_dir=images_dir, empty_plugins_dir=empty_plugins)
        if not dry_run:
            subprocess.run(cmd, check=True)
        return cmd

    def restore(
        self,
        images_dir: Path,
        clock_offset: Optional[TimeNamespaceOffset] = None,
        dry_run: bool = False,
    ) -> List[str]:
        empty_plugins = images_dir / ".empty_plugins"
        empty_plugins.mkdir(parents=True, exist_ok=True)
        cmd = build_criu_restore_cmd(
            images_dir=images_dir,
            clock_offset=clock_offset,
            empty_plugins_dir=empty_plugins,
        )
        if not dry_run:
            subprocess.run(cmd, check=True)
        return cmd
