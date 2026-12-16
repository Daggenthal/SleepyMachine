cat << 'EOF' > HANDOFF.md
# Project Specification: SteamOS Quick Resume (Decky Plugin + Daemon + Vulkan Layer)

## 1. Objective
Build an Xbox Series X-style **Quick Resume** feature for SteamOS that snapshots a running game's CPU, system RAM, and GPU/VRAM state to NVMe disk, frees memory so another game can run, and restores the game later without triggering anti-cheat or causing clock/physics desync.

## 2. Target Hardware & Memory Constraints
* **Valve Steam Machine (Primary Dev Target):** 8GB dedicated VRAM + 16GB system RAM (up to 24GB total state).
* **Steam Deck (Secondary Target):** 16GB unified APU memory (dynamically split, up to 8GB VRAM / 8GB system RAM).
* **Requirement:** Dynamically query `/sys/class/drm/card*/device/mem_info_vram_used` instead of hardcoding VRAM limits. Use streaming compression (LZ4 or Zstd level 1) to minimize NVMe write time and disk footprint.

## 3. Verified SteamOS Environment Findings (Already Tested)
Do not re-test or assume these are blockers—these were empirically verified on the target Steam Machine:
1. **Kernel CRIU Support:** `sudo criu check --extra` passes (`Looks good.`) on the stock SteamOS kernel. `CONFIG_CHECKPOINT_RESTORE` is enabled; no custom kernel is required.
2. **Ftrace Blocker (`trace_marker`):** SteamOS sets `/sys/kernel/tracing/trace_marker` as world-writable, causing Mesa/RADV to open it and CRIU to fail (`Can't lookup mount=49`).
   * **Fix:** Launch resumable games inside a mount namespace (`bwrap` or `unshare`) with `/sys/kernel/tracing` masked so Mesa never opens `trace_marker`.
3. **Stock `amdgpu_plugin` Incompatible:** CRIU's built-in `amdgpu_plugin` fails on Vulkan/RADV graphics (`Failed to find valid gpu_id for the device = 0`) because `/dev/kfd` exposes `No KFD topology` for graphics queues.
   * **Conclusion:** Do **not** rely on `amdgpu_plugin` or KFD. We must handle GPU/VRAM eviction in userspace via a custom Vulkan Implicit Layer.
4. **Installed ICDs:** SteamOS ships `radeon` (RADV), `intel`, `nouveau`, and `virtio` ICDs by default (no `vulkan-swrast`/Lavapipe or `glxgears` pre-installed).

## 4. Target Architecture
1. **Custom Vulkan Implicit Layer (`vk_layer/` — C/C++):**
   * Intercepts `vkCreateDevice`, `vkAllocateMemory`, `vkFreeMemory`, `vkQueueSubmit`, and swapchain creation.
   * **On Freeze Signal (IPC from daemon):** Drains the GPU (`vkDeviceWaitIdle`), copies active `VkDeviceMemory` (VRAM) into host RAM/staging buffer, records live Vulkan object state, and tears down `VkDevice` so `/dev/dri/renderD128` is completely closed.
   * **On Thaw Signal:** Reopens `/dev/dri/renderD128`, recreates `VkDevice` and swapchain, and uploads VRAM back from host RAM.
2. **Checkpoint/Restore Daemon (`daemon/` — Rust or Python/C):**
   * Coordinates freeze/thaw lifecycle with the Vulkan layer via Unix domain socket.
   * Runs `criu dump` (disabling `amdgpu_plugin`) once `/dev/dri/renderD128` is closed.
   * Manages **Linux Time Namespaces (`CLONE_NEWTIME`)**: offsets `CLOCK_MONOTONIC` and `CLOCK_BOOTTIME` on `criu restore` by the exact suspension duration so Proton/game timers and physics do not fast-forward or desync.
   * Handles Wayland/XWayland socket re-attachment (nested Gamescope or socket proxy) and PipeWire audio reconnects.
   * Enforces an NVMe snapshot quota (e.g., max disk space / slot eviction).
3. **Anti-Cheat Safety Guardrail (Mandatory):**
   * Pre-flight scanner + allowlist/blocklist before allowing a game to be hooked or frozen.
   * Automatically block titles containing kernel/user-space anti-cheat signatures (EasyAntiCheat, BattlEye, BEService, GameGuard, nProtect, Vanguard, XignCode) or flagged via AreWeAntiCheatYet metadata to prevent account bans.
4. **Decky Loader Plugin (`decky_plugin/` — TypeScript/React + Python backend):**
   * UI for viewing suspended game slots, disk usage, and triggering Save/Resume/Discard.

## 5. Immediate Next Milestones (Start Here)
1. **Scaffold the repo** (`vk_layer/`, `daemon/`, `decky_plugin/`, `tests/`).
2. **Build MVP Vulkan Implicit Layer (`VK_LAYER_STEAM_QUICK_RESUME`):**
   * Start with `vkcube` as the test target.
   * Implement basic Vulkan dispatch table + IPC listener (Unix socket or `SIGUSR1`).
   * Implement VRAM eviction to host RAM and clean `/dev/dri/renderD128` teardown on freeze, then verify `criu dump` succeeds cleanly on `vkcube` with `/sys/kernel/tracing` masked.
3. **Verify Full Dump + Restore Cycle:**
   * Restore `vkcube` with `criu restore`, trigger the layer's thaw path, and confirm rendering resumes.
4. **Verify Time Namespace Offset:**
   * Confirm `CLOCK_MONOTONIC` shifts cleanly across a CRIU dump/restore cycle.
EOF