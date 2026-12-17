# SleepyMachine — Session Progress & Pickup Guide

**Last Updated:** 2026-12-16 19:02 CST  
**Repository:** `https://github.com/Daggenthal/SleepyMachine`  
**Workspace:** `/home/deck/Documents/VMTest`  
**Target Hardware:** Valve Steam Machine (RADV NAVI33, 8 GiB VRAM + 16 GiB RAM, Micron 2500 512 GB NVMe, Linux 7.2.15-valve1, 4K `3840×2160` 240 Hz Wayland/KWin + Xwayland `:0`). Secondary target: Steam Deck (16 GiB unified APU + optional non-Express MicroSD).

---

## Latest Milestone — Console-Grade Safety Guards + DX12 / VKD3D-Proton / Vulkan 1.4 Hardening

After diagnosing the first real-world **Unreal Engine 5.3 + DirectX 12 (`DragonSword Awakening`, AppID `4570720`, 7.62 GiB RAM + 3.53 GiB VRAM)** live test (which achieved a full **19.83 s** CRIU suspend `7.62 GiB → 3.00 GiB` on Run 2, while uncovering 5 critical real-world safety & DX12 edge cases), we shipped:

1. **System Health, Thermal/Fan, RAM Headroom & Same-AppID Concurrency Guards (`daemon/src/quick_resume_daemon/health_guard.py`, `criu_session.py`, `session_server.py`, `scripts/sleepymachine_wrap.py`):**
   - **Thermal & Fan-Control Health Guard (`check_thermal_and_fan_health`):** Monitors `/var/log/jupiter-fan-control.log` freshness + live `k10temp`/`amdgpu` sensors, surfaces red alerts if SteamOS's `jupiter-fan-control` crashed after an `amdgpu` reset, and blocks multi-GiB restores until fan control is healthy.
   - **RAM + Swap Headroom Pre-Flight (`check_resume_memory_headroom`):** Blocks restores that would exhaust RAM or trigger severe swap thrashing when another heavy game is running.
   - **Same-AppID / Proton `wineserver` Lock Guard + Seamless Steam Play Auto-Resume (`check_same_app_conflict`):** Clicking **Play** in Steam on a game that is already `SUSPENDED ON DISK` now **auto-resumes** the suspended session (or cleanly discards a broken slot before launching fresh), preventing save `.bak` conflicts and `wineserver` POSIX lock deadlocks; `resume_from_disk()` hard-blocks if another copy of that AppID or prefix `wineserver` is active.
   - **Persistent Reboot-Surviving Logs & Orphaned Snapshot Cleanup:** All session logs flush line-by-line to `~/.local/share/steam-quick-resume/logs/` (keeping the latest 30), and startup checks detect/clean stale snapshots from prior boots (`~26.9 GiB` cleaned!).
2. **CRIU Dump Race & Rollback Hardening (`scripts/quick_resume_desktop.py`, `daemon/src/quick_resume_daemon/x11_window.py`, `criu_session.py`, `decky_plugin/main.py`):**
   - Set `state = "SUSPENDING"` *before* `FREEZE` and skip all `layer-*.sock` polling while `_busy` or `SUSPENDING`, eliminating CRIU `Runaway socket` dump failures.
   - Installed a non-fatal `XSetErrorHandler` in `x11_window.py` so destroyed windows (`BadWindow`) during rollback can never crash the session daemon.
   - Added a live **System Health + Background Suspended Sessions** status bar and **Discard Slot** button to `quick_resume_desktop.py`, and wired `health`, `remote_sessions`, `check_resume_preflight()`, `cleanup_orphaned_snapshots()`, and remote session controls into `decky_plugin/main.py`.
3. **DX12 / VKD3D-Proton & Vulkan 1.4 Layer Reconstruction (`vk_layer/src/dispatch_hooks.cpp`, `vram_eviction.cpp`, `layer_entry.cpp`, `handle_table.hpp`, `layer_state.hpp`, `gen_dispatch.py`):**
   - Full capture & `THAW` replay for **`VK_EXT_map_memory_placed`** (`vkMapMemory2`/`vkUnmapMemory2`), **`vkCreateRenderPass2`**, **`VkDescriptorSetLayoutBindingFlagsCreateInfo`** + **`VkMutableDescriptorTypeCreateInfoEXT`** + **`VkDescriptorPoolInlineUniformBlockCreateInfo`** + **`VkDescriptorSetVariableDescriptorCountAllocateInfo`**, **`pTexelBufferView`**, **`VkWriteDescriptorSetInlineUniformBlock`**, **`vkCreateDescriptorUpdateTemplate` / `vkUpdateDescriptorSetWithTemplate`**, **`vkCreatePrivateDataSlot` / `vkSetPrivateData` / `vkGetPrivateData`**, and **`VkPhysicalDeviceVulkan14Features`** (with ABI-compatible fallbacks for the Vulkan 1.3 build container).
   - Rebuilt `libVkLayer_STEAM_QUICK_RESUME.so` cleanly (`0` warnings/errors) and expanded the unit test suite to **`32` passing tests** (`tests/test_health_and_guards.py`).

---

## Previously Verified Breakthrough — Full Proton/DXVK Close-and-Reopen CRIU!

**`TurretGirls` (AppID `3029750`, Windows Unity + DirectX 11 + DXVK + Proton 11.0 at native 4K `3840×2160`) passed 2 consecutive end-to-end close-and-reopen CRIU cycles with full native FPS parity and zero GPU errors:**

| Stage | Live FPS | Tracked VRAM | Suspend (`process_closed=True`) | Resume (1st Frame) | NVMe Snapshot | `amdgpu` Faults |
|---|---:|---:|---:|---:|---:|---:|
| **Pre-Suspend** | **153.3 FPS** | `1636.0 MiB` (`17` allocs) | — | — | — | `0` |
| **Cycle 1** | **150.0 FPS** | `1636.0 MiB` (`17` allocs) | **5.46 s** (`freeze 2.48s`, `dump 1.11s`, `zstd 1.87s`) | **3.15 s** (`3.35 s` 1st frame, `thaw 435ms`) | `617.4 MiB` (`4.46×`) | **0** |
| **Cycle 2** | **152.7 FPS** | `1636.0 MiB` (`16` allocs) | **4.90 s** (`freeze 2.09s`, `dump 1.08s`, `zstd 1.73s`) | **3.13 s** (`3.33 s` 1st frame, `thaw 420ms`) | `611.2 MiB` (`4.53×`) | **0** |

### Fixes Shipped in This Milestone

1. **Zero-Copy Direct DRM GEM VMA Aliasing + 5× Faster VRAM Freeze (`vk_layer/src/vram_eviction.cpp`, `vk_layer/src/dispatch_hooks.cpp`, `vk_layer/include/layer_state.hpp`, `vk_layer/include/vram_eviction.hpp`):**
   - **Zero-copy persistent mapping restoration:** On `THAW`, after uploading persistent host-visible allocations to the new `VkDeviceMemory`, the layer safely probes the owning `/dev/dri/renderD128` fd (without `MAP_FIXED`) and atomically aliases the real hardware GEM BO directly onto each allocation's exact pre-freeze `app_va` (`8/8` aliased on `TurretGirls.exe`, `2/2` on Wine helper). Eliminates per-submit shadow copies, `PM_SOFT_DIRTY` races (`SQC (data)` GPU page faults), and duplicate `host_backup` copies in CRIU checkpoints, while cleanly unmapping to `0` DRM fds / `0` VMAs on `FREEZE`.
   - **5× faster `FREEZE` (`12.79 s` → `2.09–2.48 s`):** Switched `FREEZE` readback staging to prefer `HOST_VISIBLE | HOST_COHERENT | HOST_CACHED` instead of uncached write-combined memory, and routed uncached coherent host-visible allocations (Resizable BAR VRAM / WC GTT) through GPU DMA readback.
   - **Full DXVK / Vulkan 1.4 compatibility:** Fixed `hook_vkCreateGraphicsPipelines` full `pNext` chain walking (`VkPipelineLibraryCreateInfoKHR`), `hook_vkCreateComputePipelines` inline SPIR-V + `VkPipelineCreateFlags2CreateInfoKHR`, `hook_vkQueuePresentKHR` `VkSwapchainPresentFenceInfoEXT/KHR`, `vkReleaseSwapchainImagesKHR`, `vkWaitForPresent2KHR`, GPU VA/descriptor buffer capture & replay, and disabled default `SIGUSR1`/`SIGUSR2` layer handlers (avoiding Wine `SuspendThread` signal conflicts).

2. **Full Proton Process-Tree CRIU Checkpointing (`scripts/sqr_criu_helper.py`, `vk_layer/src/sqr_dev_plugin.c`, `vk_layer/src/steam_ipc_shim.c`, `scripts/sleepymachine_wrap.py`):**
   - **Subreaper + private IPC namespace (`PR_SET_CHILD_SUBREAPER` + `unshare(CLONE_NEWIPC)`):** Captures `wineserver`, `services.exe`, `explorer.exe`, and the Windows `.exe` cleanly under `ns PID 2` (`--tree 2`) and lets CRIU dump/restore Wine SysV IPC shared memory natively.
   - **PID-1 exit guard:** `ns PID 1` waits for `criu` to finish exiting before terminating, preventing Linux from `SIGKILL`ing `criu dump` (`rc=-9`) on completion.
   - **CRIU external device plugin (`vk_layer/src/sqr_dev_plugin.c` -> `sqr_dev_plugin.so`):** Cleanly handles `/dev/hidraw*`, `/dev/input/*`, and `/dev/bus/usb/*` handles opened by Wine (`winebus.sys`).
   - **Multi-process per-PID layer IPC (`STEAM_QUICK_RESUME_SOCK_DIR`):** Each Vulkan process in the Proton tree gets its own socket (`layer-<pid>.sock`) and freezes/thaws in lockstep; Wine OpenGL/GLX helpers auto-route via Mesa Zink (`MESA_LOADER_DRIVER_OVERRIDE=zink`) while DXVK stays native Vulkan.
   - **Proton unwrap & `userfaultfd` shim:** Unwraps `pressure-vessel`/`srt-bwrap`, sets `PROTON_NO_NTSYNC=1` + `SQR_DISABLE_USERFAULTFD=1` (`SYS_userfaultfd` returns `EPERM` so Wine uses CRIU-compatible `mprotect`/`SIGSEGV` write-watches), and tracks `SUSPENDING` state so Steam's cleanup `SIGTERM` never terminates a session mid-dump.

3. **Fullscreen EWMH State Preservation & Multi-Cycle Hardening (`daemon/src/quick_resume_daemon/x11_window.py`, `wayland_proxy.py`, `criu_session.py`, `session_server.py`):**
   - **`hide_windows()` / `show_windows()`:** Snapshots `_NET_WM_STATE` (including `_NET_WM_STATE_FULLSCREEN`) before `XWithdrawWindow` and restores it *before* `XMapRaised` (plus `_NET_WM_STATE_ADD`), preventing KWin from briefly mapping resumed fullscreen games at `3840×2088` and causing Unity/DXVK render-target reallocations (`81.3 → 152.7 FPS` fixed!).
   - **Non-blocking `WaylandSocketProxy`:** 100% non-blocking `EVENT_WRITE` queues + `PermissionError`-safe `/proc/<pid>/fd` scanning for CRIU-restored `<defunct>` zombies (`wineboot.exe`) so Cycle #2+ suspends cleanly.
   - **Socket pruning safety:** `discover_live_layer_sockets()` only unlinks sockets on `ConnectionRefusedError`/`FileNotFoundError`, never on timeout while a process is busy freezing.
   - **Unit test suite:** All `28` tests passing (`python3 -m unittest discover -s tests -v`).

---

## Previously Completed & Verified (All Intact)

- **Full CRIU Close-and-Reopen on Linux Native Games (`Stardew Valley` 4K `3840×2160` via Mesa Zink):**
  - Suspend **1.80–1.83 s** (`859 MiB → 376.4 MiB`, `2.29–2.41× zstd-1`, `0 B RAM / 0 B VRAM`, Steam flips to "Not Playing").
  - Resume **970.5–1056.5 ms** (1st frame **1.11–1.17 s**, **60.0 FPS 100.0% parity**, live audio via `PulseProxy`, Steam flips back to "Playing").
- **Full CRIU on `vkcube`:** **52.2 ms** total compressed resume, **239.9 → 239.9 FPS (100.0%)**.
- **64 MiB Pure `DEVICE_LOCAL` Vulkan 1.3 Integrity Test:** **PASSED** (`VERIFIED_64MIB_VRAM_BIT_EXACT`).
- **Steamworks Playtime & Stop Button (`SteamIpcProxy`):** Verified live; Alt+F4 and Steam Stop work cleanly.

---

## Latest Milestone (2026-12-16)

- **UE5.3 + DX12 / VKD3D-Proton (`DragonSword Awakening`, AppID `4570720`):**
  - **In-game Full CRIU Suspend verified:** `3.63 GiB` VRAM evicted, `7.85 GiB → 2.90 GiB` (`2.59× zstd-1`) at **1,089 MB/s** in **18.58 s** (`0` open DRM fds/VMAs).
  - **`THAW` Steps 1–15 verified live:** Recreated 3 `VkInstance`s, `vkCreateDevice` (65 exts, 41 `pNext` structs), **26/26 zero-copy DRM VMA aliases**, 553 images, 36 buffers, and **all 16,043 UE5.3 pipelines (8,711 graphics + 7,332 compute, 16,005 via `VK_EXT_shader_module_identifier`) in 494.4 ms**.
  - **Fixed Step 17 `THAW` `SIGSEGV`:** Skips recording/replaying `ONE_TIME_SUBMIT` and dynamic-rendering (`vkCmdBeginRendering`) frame command buffers, clears `replay_ops` on `vkQueueSubmit`/`vkQueueSubmit2`, and validates live handles before any replay. Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` cleanly.
- **Safety, Reliability & UX Guardrails (`health_guard.py`, `criu_session.py`, `x11_window.py`, `sleepymachine_wrap.py`, `quick_resume_desktop.py`):**
  - Thermal & `jupiter-fan-control` watchdog, RAM/swap headroom pre-flight, same-AppID/`wineserver` conflict guard, orphaned snapshot detection/cleanup, persistent logs (`~/.local/share/steam-quick-resume/logs/`), and Steam Play auto-resume with safe fallback.
  - Fixed PID-namespace X11 window detection (`NSpid:` + live Vulkan layer ns-PIDs + desktop process exclusion) so `hide_windows()` never hides the Desktop Tester or other desktop windows.
  - Added live Suspend/Resume progress bar + ETA countdown + MB/s throughput, suspended timestamps, Internal NVMe tip, main-thread `SimpleQueue` UI updates, and auto-reconcile when Steam Play resumes/discards a remote slot.
- **Decky Loader Gaming Mode Plugin (`decky_plugin/`, `scripts/install_decky_plugin.sh`):**
  - Built full QAM UI + Steam UI patches (`Play` → `Resume` button relabeling, suspended header pill with timestamp/size, Library tile `🌙 Suspended` badges, `DECKY_USER_HOME` root-mode fix).
  - Zero-sudo Decky ZIP packager (`./scripts/install_decky_plugin.sh --zip` → `dist/SleepyMachine-decky.zip`) ready for **Decky → Settings → Developer → Install Plugin from ZIP**.
  - All `32` Python unit tests pass (`python3 -m unittest discover -s tests -v`) and `decky_plugin` builds with 0 TypeScript errors.

## Next Steps

1. **Test full Suspend → Resume on `DragonSword Awakening`** with the rebuilt `libVkLayer_STEAM_QUICK_RESUME.so` (verifying Step 16–18 completion and live post-resume rendering, both via Desktop Tester and Steam Play Auto-Resume).
2. **Install `dist/SleepyMachine-decky.zip` in Gaming Mode** via **Decky → Settings → Developer → Install Plugin from ZIP** (no `sudo`) and test `Play` → `Resume`, suspended badges, and live progress in Gamescope.
3. **Verify `TurretGirls` (DX11/DXVK) & `Stardew Valley` (Native/Zink) regression** plus MicroSD vs Internal NVMe benchmarks.

---

## Gaming Mode Test Pickup Notes (Where to Check Next Session)

- **Install bundle (zero `sudo`):** `/home/deck/Documents/VMTest/dist/SleepyMachine-decky.zip`
  - Gaming Mode → `...` (QAM) → **Decky** → **Settings** (gear) → **Developer** → **Install Plugin from ZIP**
- **Steam Launch Options for tested games:** `/home/deck/Documents/VMTest/scripts/sleepymachine-wrap %command%`
- **Persistent logs to inspect after Gaming Mode test:**
  - Session & game logs: `~/.local/share/steam-quick-resume/logs/` (`wrap-<appid>.log`, `session-<appid>-*-*.log`, `session-<appid>-*-game.log`)
  - Decky Loader backend/frontend logs: `~/homebrew/logs/SleepyMachine/` (or `journalctl -u plugin_loader --since today`)
  - Snapshots store: `~/.local/share/steam-quick-resume/snapshots/`
- **Things to verify in Gaming Mode (Gamescope):**
  1. **QAM plugin loads cleanly** with System Health bar, Active Games, and Storage/Quota card.
  2. **Suspend in-game** shows the live **In Progress** progress bar, stage label, ETA countdown, and compression speed (`MB/s`), and closes the game cleanly back to Steam.
  3. **Game detail page & Library tiles** relabel `Play` → `Resume`, show the suspended timestamp/size pill, and display `🌙 Suspended` on library tiles.
  4. **Clicking `Resume` (Steam Play button or QAM)** decompresses and restores `DragonSword Awakening` (and/or `Stardew Valley` / `TurretGirls`) directly into Gamescope with live audio, controller input, and FPS parity.
  5. **Watch Gamescope Wayland/XWayland surface & window focus** after resume (check `session-*-*.log` + `game.log` if window visibility or focus needs a Gamescope-specific tweak).
