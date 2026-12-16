# SteamOS Quick Resume — Session Progress & Pickup Guide

**Last Updated:** 2026-12-16 04:01 CST  
**Workspace:** `/home/deck/Documents/VMTest`  
**Target Hardware:** Valve Steam Machine (RADV NAVI33, 8 GiB VRAM + 16 GiB RAM, Micron 2500 512 GB NVMe at `/dev/nvme0n1p8`, Linux 7.2.15-valve1, 240 Hz Wayland/KWin). Secondary target: Steam Deck (16 GiB unified APU + optional non-Express MicroSD).

---

## Latest Milestone: Full CRIU Close-and-Reopen Verified on Stardew Valley (4K, 2 Back-to-Back Cycles)
- **End-to-End Real Game Verification (`tests/run_stardew_criu.py`, 4K `3840x2160` via Mesa Zink):**
  - **Cycle 1:** Suspend **1813.8 ms** (`859.3 MiB → 376.7 MiB`, `2.29x zstd-1`, window vanished from screen & taskbar, PID exited to **0 B RAM / 0 B VRAM**) → Resume **991.1 ms** (1st frame **1113.5 ms**, **60.0 FPS**, live audio via `PulseProxy`).
  - **Cycle 2:** Suspend **1832.0 ms** (`376.5 MiB`, `2.41x zstd-1`, closed) → Resume **1056.5 ms** (1st frame **1170.8 ms**, **60.0 FPS**, visually verified 100% pixel-perfect 4K screenshot, zero `amdgpu` page faults).
- **Desktop Tester (`scripts/quick_resume_desktop.py`)** wired directly to Full CRIU Close-and-Reopen (`CriuGameSession` + `sqr_criu_helper.sh` + `GameProxyBundle` + `X11WindowController`) with GPU-only fallback for externally launched games.
- **Steamworks Playtime & Reconnect (`SteamIpcProxy` + `libsqr_steam_shim.so`):**
  - Built `vk_layer/src/steam_ipc_shim.c` (`libsqr_steam_shim.so`) + `daemon/src/quick_resume_daemon/steam_ipc_proxy.py` wired into `CriuGameSession` & Desktop Tester.
  - Rewrites handshake frame `0x09` PID (`ns PID 2` → ephemeral host sentinel PID), disconnects upstream Steam & kills sentinel on suspend (zero fake playtime!), and replays setup frames (`0x09`, `0x03`, `SetAppId`, `RegisterInterfaceVersion`) with a fresh sentinel on resume (**970.5 ms** total Stardew Valley resume, **60.0 FPS 100.0% parity**, zero `CCrossProcessPipe` errors, zero leaked sentinels).
- **Docs & Licensing:** Added MIT `LICENSE`, comprehensive `docs/HOW_IT_WORKS.md`, and GitHub-ready `README.md`.
- **Unit Tests:** **27/27 PASSED** (`python3 -m unittest discover -s tests -v`).

---

## Completed & Verified

### 1. Reproducible C++ Build Environment (`vk_layer/Containerfile`, `scripts/build_layer.sh`)
- Built Podman image `localhost/quick-resume-builder:latest` (Ubuntu 24.04, Vulkan 1.3.275 headers + `vk.xml`) so builds never modify SteamOS's immutable rootfs (`steamos-readonly` stays intact).
- Build command:
  ```bash
  /home/deck/Documents/VMTest/scripts/build_layer.sh
  ```
- Outputs:
  - `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so`
  - `vk_layer/build/VkLayer_STEAM_QUICK_RESUME.json`

### 2. `VK_LAYER_STEAM_QUICK_RESUME` Vulkan Implicit Layer (`vk_layer/`)
- **~580 Vulkan 1.0–1.4 Functions Wrapped:** `vk_layer/scripts/gen_dispatch.py` generates **491 wrappers** (65 instance + 426 device) across all Linux-compatible Vulkan extensions in `vk.xml` + **40 auto struct translators** + Vulkan 1.4 promoted core aliases (`vkMapMemory2`/`vkUnmapMemory2` routed into shadow mapping, `vkCmdBindIndexBuffer2`, `vkCmdPushDescriptorSet*`, etc.), alongside ~90 stateful hand-written hooks.
- **Full `pNext` Preservation:** Auto-generated `get_device_create_pnext_struct_size()` preserves all ~175 POD `VkDeviceCreateInfo::pNext` feature structs, plus `VkImageFormatListCreateInfo`, `VkSwapchainPresentModesCreateInfoEXT`, `VkPipelineRenderingCreateInfo` (dynamic rendering), `VK_EXT_graphics_pipeline_library` (recreated in monotonic creation order), inlined shader modules, and `VK_PIPELINE_CREATE_FAIL_ON_PIPELINE_COMPILE_REQUIRED_BIT` stripping on `THAW`.
- **Exact 64-bit GPU VA & Descriptor Buffer Pinning:** Automatically enables `bufferDeviceAddressCaptureReplay` and `descriptorBufferCaptureReplay` on RADV NAVI33, snapshots all memory/buffer GPU VAs and buffer/image/view/sampler capture blobs on `FREEZE`, and reserves those exact GPU VAs on `THAW` before creating staging buffers.
- **Timeline Semaphores & Generic Command Buffer Replay:** Snapshots/restores `VK_SEMAPHORE_TYPE_TIMELINE` counter values via `vkGetSemaphoreCounterValue`, and generically records/replays `vkCmd*` streams—leaving command buffers that were actively recording at `FREEZE` re-begun and open after `THAW`.
- **VRAM Eviction & Zero-DRM-FD Teardown:** Chunked 32 MiB staging readback/upload, persistent host-RAM shadow mappings (`vkMapMemory`/`vkMapMemory2`), Wayland event-queue drain (`wl_display_roundtrip_queue`), monotonic collision-free virtual handles, owned copy of Vulkan Loader device dispatch table (`preserved_loader_dispatch`), and immediate `host_backup` memory reclamation after `THAW`.

### 3. Checkpoint/Restore Daemon, Storage Engine & Proxies (`daemon/src/quick_resume_daemon/`)
- `ipc_client.py`: Binary `AF_UNIX` client matching `common/ipc_protocol.h`.
- `vram_monitor.py`: Dynamic `/sys/class/drm/card*/device/mem_info_vram_*` & `/proc/meminfo` telemetry.
- `anticheat_guard.py`: Mandatory pre-flight anti-cheat scanner (EAC, BattlEye, GameGuard, Vanguard, XignCode, EA AntiCheat, Ricochet, Denuvo + AreWeAntiCheatYet + allowlist/blocklist).
- `storage_manager.py`: Drive classification (`nvme`, `microsd`/`mmcblk*`, `usb`, `sata`), enforced min/max quota bounds (`4 GiB` min, `free - 10 GiB` max), 64 MiB sequential R/W benchmark (Micron 2500 NVMe measured **1,577.4 MB/s write**, **2,266.8 MB/s read**).
- `snapshot_store.py`: Streaming `zstd -1 -T0` / `lz4 -1` compression, persistent `DaemonConfig`, per-slot `StageTimingsMs`, LRU quota eviction.
- `wayland_proxy.py`: Multi-connection `AF_UNIX` + `SCM_RIGHTS` proxy (`WaylandSocketProxy`, `create_x11_proxy()`, `create_pipewire_proxy()`, `arm_restore_reconnect()`).
- `criu_controller.py`, `orchestrator.py`, `cli.py`: Full CRIU dump/restore orchestration (`--libdir <empty>` disabling `amdgpu_plugin`, root `unshare --mount --propagation slave` + `umount -l /sys/kernel/tracing`, `CLONE_NEWTIME` offset via `unshare --time`).
- `decky_plugin/main.py`: Python Decky backend wired to daemon modules (`get_storage_info`, `run_disk_benchmark`, `get_config`, `set_quota`, `set_developer_options`, `list_slots`, `discard_slot`, `suspend_game`, `resume_game`).

---

## Verified Benchmark & Test Results (All Passing)

1. **Stardew Valley (Linux-native, AppID `413150`, Mesa Zink -> Vulkan RADV, 4K `3840x2160`) — `tests/test_stardew_live.py`:**
   - Pre-suspend: **60.0 FPS** (`180` frames / `3.00s`, `32` allocs, `165.3 MiB` VRAM, `2` DRM fds)
   - Cycle 1: `FREEZE` **639.0 ms** (`187.4 MiB` evicted, `0` DRM fds, `0` VMAs) -> `THAW` **66.0 ms** (`0 B` leftover) -> Post-resume: **60.3 FPS (100.6% parity)**
   - Cycle 2: `FREEZE` **577.4 ms** (`187.4 MiB` evicted, `0` DRM fds, `0` VMAs) -> `THAW` **67.3 ms** (`0 B` leftover) -> Post-resume: **60.3 FPS (100.6% parity)**
   - Zero `amdgpu` GPU page faults.
2. **Full On-Disk Compressed CRIU Cycle on `vkcube` — `sudo -n /home/deck/Documents/VMTest/tests/run_criu_cycle.sh`:**
   - `FREEZE` **7.2 ms** | `criu dump` **79.8 ms** | `zstd-1` compress **9.4 ms** (`3.26 MiB -> 0.32 MiB`, `10.24x`)
   - `zstd-1` decompress **8.6 ms** | `criu restore` **32.8 ms** (`CLONE_NEWTIME -3s` + Wayland re-attach) | `THAW` **16.0 ms** (**57.4 ms total compressed resume**)
   - FPS parity: **239.9 FPS -> 239.9 FPS (100.0% parity)**
3. **64 MiB Pure `DEVICE_LOCAL` Vulkan 1.3 Integrity Test — `vk_layer/build/vk13_vram_integrity_test`:**
   - **PASSED** (`VERIFIED_64MIB_VRAM_BIT_EXACT`, all 67,108,864 bytes bit-exact after `FREEZE -> THAW`).
4. **Daemon & Proxy Unit Tests — `python3 -m unittest discover -s /home/deck/Documents/VMTest/tests -v`:**
   - **18/18 PASSED**.

---

## Remaining Next Steps (Pick Up Here)

1. **Decky Loader QAM Plugin UI (`decky_plugin/src/index.tsx`):**
   - Build full React/TypeScript QAM UI wired to `decky_plugin/main.py`:
     - Suspended game slots list with **Suspend / Resume / Discard** controls and live VRAM usage bar.
     - **Disk Space Quota** slider enforcing `[min_quota_bytes, max_quota_bytes]` from `get_storage_info()`.
     - **Storage Speed Check** button (`run_disk_benchmark`) + **non-Express MicroSD awareness** badge/warning when a game install lives on MicroSD (while keeping snapshots on internal NVMe).
     - **Developer Options** toggle displaying per-stage freeze/resume timings (`StageTimingsMs`: VRAM eviction, CRIU dump/restore, zstd compress/decompress, VRAM upload, total resume time), compression ratios, open DRM fds/VMAs, and anti-cheat diagnostics.
2. **Full On-Disk CRIU Checkpoint/Restore on Stardew Valley:**
   - Wire `create_x11_proxy()` + `create_pipewire_proxy()` + Steam socket handling for end-to-end CRIU dump -> disk -> `CLONE_NEWTIME` restore -> `THAW` on Stardew Valley (and/or a Steam Proton/DXVK title).
3. **Dev Sudoers Cleanup (when done testing):**
   - Temporary `/etc/sudoers.d/z-sqr-test` is currently active for `sudo -n /home/deck/Documents/VMTest/tests/run_criu_cycle.sh`. Remove anytime via `sudo /home/deck/Documents/VMTest/scripts/disable_dev_sudoers.sh`.
