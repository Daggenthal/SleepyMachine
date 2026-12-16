# Quick Resume Daemon (`daemon/`)

Coordinates the SteamOS Quick Resume lifecycle between the Decky Loader UI, `VK_LAYER_STEAM_QUICK_RESUME`, `bwrap`, and `criu`.

## Modules

- `ipc_client.py` — Binary AF_UNIX client speaking the protocol defined in `common/ipc_protocol.h`.
- `vram_monitor.py` — Dynamically queries `/sys/class/drm/card*/device/mem_info_vram_used` and `/proc/meminfo` (no hardcoded VRAM budgets).
- `anticheat_guard.py` — Mandatory pre-flight anti-cheat signature scanner + allowlist/blocklist (blocks EAC, BattlEye, Vanguard, GameGuard, nProtect, XignCode, and AreWeAntiCheatYet flagged titles).
- `criu_controller.py` — Launches games in a `bwrap` mount namespace with `/sys/kernel/tracing` masked, drives `criu dump` / `criu restore` (explicitly disabling `amdgpu_plugin`), and calculates `CLONE_NEWTIME` monotonic/boottime offsets.
- `snapshot_store.py` — Manages suspended game slots, NVMe disk quota enforcement, and streaming LZ4/Zstd level-1 compression.
- `cli.py` — Command-line interface for testing and Decky backend invocation.

## Example CLI Usage

```bash
PYTHONPATH=daemon/src python3 -m quick_resume_daemon.cli vram-status
PYTHONPATH=daemon/src python3 -m quick_resume_daemon.cli check-anticheat /path/to/game_dir
PYTHONPATH=daemon/src python3 -m quick_resume_daemon.cli ping --pid 12345
```
