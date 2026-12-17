# SleepyMachine — Session Progress & Pickup Guide

**Last Updated:** 2026-12-16 18:24 CST  
**Repository:** `https://github.com/Daggenthal/SleepyMachine`  
**Workspace:** `/home/deck/Documents/VMTest`  
**Target Hardware:** Valve Steam Machine (RADV NAVI33, 8 GiB VRAM + 16 GiB RAM, Micron 2500 512 GB NVMe, Linux 7.2.15-valve1, 4K `3840×2160` 240 Hz Wayland/KWin + Xwayland `:0`). Secondary target: Steam Deck (16 GiB unified APU + optional non-Express MicroSD).

---

## Latest Breakthroughs — Full Proton/DXVK Close-and-Reopen CRIU Verified!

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

## Next Steps

1. **User live manual test in Desktop Mode** via `scripts/quick_resume_desktop.py` (verify gameplay input, audio, suspend/resume feel, and multi-cycle switching).
2. **Decky Loader QAM Plugin UI Flow (`decky_plugin/`):** Wire and test the Decky QAM plugin in Gaming Mode (Gamescope), including active session discovery, Suspend/Resume/Discard cards, storage quota indicator, and anti-cheat guardrail status.
3. **Broaden Game Coverage & Docs:**
   - Test a second Proton game (e.g. `Torchlight II` / DX12 VKD3D-Proton title) and re-verify `Stardew Valley` native regression.
   - Update `docs/HOW_IT_WORKS.md` with the Proton CRIU + zero-copy DRM VMA aliasing architecture and push to GitHub when ready.
