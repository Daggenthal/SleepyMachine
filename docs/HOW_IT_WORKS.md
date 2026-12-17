# 🌙 SleepyMachine — Complete Engineering Guide & Architecture Reference

> **Repository:** [https://github.com/Daggenthal/SleepyMachine](https://github.com/Daggenthal/SleepyMachine)  
> **Goal:** Bring Xbox Series X-style **Quick Resume** to SteamOS (Steam Deck & Steam Machine) on **stock, locked-down read-only SteamOS** — freezing a running game's CPU, RAM, and GPU/VRAM state to compressed NVMe storage, completely closing the game process (0 B RAM, 0 B VRAM, window gone, Steam flipped to Not Playing), and resuming it later right where you left off (even mid-action!) at 100% FPS parity with zero visual corruption.

---

## Table of Contents
1. [How It Works End-to-End](#1-how-it-works-end-to-end)
2. [Why We Built Each Subsystem This Way](#2-why-we-built-each-subsystem-this-way)
   - [2.1 Userspace Vulkan Implicit Layer (`VK_LAYER_STEAM_QUICK_RESUME`)](#21-userspace-vulkan-implicit-layer-vk_layer_steam_quick_resume)
   - [2.2 Zero-Overhead Direct `vkMapMemory` + `mmap(MAP_FIXED)`](#22-zero-overhead-direct-vkmapmemory--mmapmap_fixed)
   - [2.3 Exact 64-Bit GPU Virtual Address & Descriptor Buffer Replay](#23-exact-64-bit-gpu-virtual-address--descriptor-buffer-replay)
   - [2.4 Open Command-Buffer Recording & Timeline Semaphores](#24-open-command-buffer-recording--timeline-semaphores)
   - [2.5 Preserving RADV DCC Texture Compression Metadata](#25-preserving-radv-dcc-texture-compression-metadata)
   - [2.6 CRIU Checkpointing & Isolated PID + Mount + Time Namespaces](#26-criu-checkpointing--isolated-pid--mount--time-namespaces)
   - [2.7 Multi-Channel Stateful Socket Proxying (`GameProxyBundle`)](#27-multi-channel-stateful-socket-proxying-gameproxybundle)
   - [2.8 X11 Window Withdrawal & Audio Continuity](#28-x11-window-withdrawal--audio-continuity)
   - [2.9 NVMe Streaming Compression, Dynamic Quota & MicroSD Awareness](#29-nvme-streaming-compression-dynamic-quota--microsd-awareness)
   - [2.10 Anti-Cheat Guardrail & Stock Read-Only SteamOS Compatibility](#210-anti-cheat-guardrail--stock-read-only-steamos-compatibility)
   - [2.11 Safety Checkpoints, Thermal/RAM Guards & Same-AppID Protection](#211-safety-checkpoints-thermalram-guards--same-appid-protection)
3. [Measured Benchmark Stats](#3-measured-benchmark-stats)
4. [Dead Ends, Bugs Caught & Performance Breakthroughs](#4-dead-ends-bugs-caught--performance-breakthroughs)
5. [Steamworks Playtime & Reconnect (`SteamIpcProxy`)](#5-steamworks-playtime--reconnect-steamipcproxy)
6. [Credits & Open-Source Attributions](#6-credits--open-source-attributions)
7. [License](#7-license)

---

## 1. How It Works End-to-End

Linux already has **CRIU** (Checkpoint/Restore in Userspace) to freeze a CPU process's registers, threads, file descriptors, and RAM to disk. The hard problem for **games** is everything CRIU *cannot* natively checkpoint:
1. **Live GPU / VRAM state** (`/dev/dri/renderD128` DRM GEM buffers, Vulkan pipelines, swapchains, command buffers, GPU virtual addresses).
2. **External desktop/audio IPC sockets** (X11/XWayland, Wayland, PipeWire/PulseAudio, D-Bus, Steamworks).
3. **Monotonic game clocks** (if a game sleeps for 3 hours and `CLOCK_MONOTONIC` jumps +10,800 seconds, physics, animations, and timers explode).
4. **Desktop window presence** (the user expects the suspended game to disappear from screen and taskbar, then pop right back on resume).

SteamOS Quick Resume solves all four in a coordinated pipeline:

```text
SUSPEND TO DISK (CLOSE):
  1. Anti-Cheat Guardrail  -> Refuse multiplayer/kernel anti-cheat titles before hooking.
  2. Vulkan Layer FREEZE   -> Pause GPU submissions -> vkDeviceWaitIdle() -> copy all
                              device-local VRAM to host RAM -> snapshot GPU VAs, timeline
                              semaphores, open cmdbuf streams -> convert mapped GPU buffers
                              in-place to host RAM via mmap(MAP_FIXED) -> vkDestroyDevice()
                              + vkDestroyInstance() -> 0 open /dev/dri/renderD* fds & VMAs!
  3. Pause Proxies & Hide  -> Pause GameProxyBundle (buffer X11/Wayland/Pulse/D-Bus events),
                              withdraw game X11 window from screen & taskbar, record every
                              client socket's peer inode + O_NONBLOCK flag.
  4. CRIU Dump             -> nsenter into game's mount+PID namespace -> `criu dump --tree 2`
                              (amdgpu_plugin disabled, --tcp-established, --external unix[INO]).
                              Game process exits completely -> 0 B RAM, 0 B VRAM!
  5. NVMe Compression      -> Stream-compress CRIU images via `zstd -1 -T0` (or `lz4 -1`)
                              into internal NVMe SnapshotStore; enforce dynamic disk quota.

RESUME FROM DISK (REOPEN):
  1. NVMe Decompression    -> Stream-decompress snapshot archive back to temp images dir.
  2. Exact 1-to-1 Sockets  -> Create inheritable socketpair() per proxied channel matched by
                              exact client inode, restoring O_NONBLOCK flags, and hand off
                              over SCM_RIGHTS to the CRIU restore helper.
  3. CRIU Restore          -> Launch fresh mount + CLONE_NEWTIME (-elapsed sec) + PID namespace,
                              bump ns_last_pid=20000, run `criu restore --inherit-fd fd[N]:socket:[INO]`
                              -> restores game at PID 2 with exact frozen clock & live sockets!
  4. Resume Proxies & THAW -> Flush buffered compositor/audio events -> send THAW to Vulkan layer
                              -> rebuild VkInstance/VkDevice/pipelines -> reserve exact captured
                              GPU VAs -> upload VRAM -> replay open command buffers -> rebuild
                              swapchain -> map & raise X11 window -> rendering resumes mid-action!
```

---

## 2. Why We Built Each Subsystem This Way

### 2.1 Userspace Vulkan Implicit Layer (`VK_LAYER_STEAM_QUICK_RESUME`)
**Why a Vulkan Implicit Layer instead of a kernel DRM plugin?**
- CRIU ships an `amdgpu_plugin`, but it was built for **ROCm/KFD compute workloads**, not Mesa RADV graphics/WSI swapchains. On SteamOS, `amdgpu_plugin` aborts on Vulkan graphics contexts.
- More importantly, **SteamOS has a locked-down read-only root filesystem (`steamos-readonly`)**. Requiring custom kernel modules or patching Mesa/CRIU in `/usr` breaks on every SteamOS update and violates stock SteamOS usability.
- A **Vulkan Implicit Layer** installs purely in user space (`~/.local/share/vulkan/implicit_layer.d/`), works on **every Vulkan game** (native Vulkan, Proton via DXVK / VKD3D-Proton, and OpenGL games via Mesa **Zink**), and cleanly closes every `/dev/dri/renderD*` fd and DRM VMA before CRIU ever touches the process.

**How Handle Virtualization Works:**
- Every Vulkan object (`VkDevice`, `VkQueue`, `VkCommandBuffer`, `VkDeviceMemory`, `VkBuffer`, `VkImage`, `VkImageView`, `VkSampler`, `VkPipeline`, `VkSwapchainKHR`, `VkSemaphore`, etc.) is wrapped in a stable virtual handle owned by our layer.
- The game holds our stable virtual handles forever. On `FREEZE`, we destroy the *real* RADV objects underneath; on `THAW`, we recreate brand-new RADV objects and update the virtual-to-real handle tables transparently.
- A Python code generator (`vk_layer/scripts/gen_dispatch.py`) parses Khronos's official `vk.xml` to auto-generate **491 dispatch hooks** + **40 struct translators** + **~175 `VkDeviceCreateInfo::pNext` struct snapshots** + Vulkan 1.4 promoted core aliases (`vkMapMemory2`, `vkCmdBindIndexBuffer2`, etc.), alongside ~90 hand-written stateful hooks (~580 total Vulkan 1.0–1.4 functions wrapped).

### 2.2 Zero-Overhead Direct `vkMapMemory` + `mmap(MAP_FIXED)`
**Why we switched from shadow-copying to direct GPU mapping + `MAP_FIXED`:**
- Initially, our layer returned a CPU `malloc()` shadow buffer from `vkMapMemory` and copied dirty ranges to VRAM on `vkQueueSubmit`. On Stardew Valley (Mesa Zink), that copied 50–100 MiB per frame (cutting FPS from 60 to 36 FPS) and introduced a multi-threaded upload race that corrupted the player's farmer sprite into a pink/white rectangle.
- **The breakthrough:** During normal gameplay, `hook_vkMapMemory` returns the **real RADV mapped GPU pointer directly** (**0% CPU overhead, 0% FPS loss, zero upload races**).
- During `FREEZE`, once `vkDeviceWaitIdle()` finishes and all GPU threads are paused behind our freeze gate:
  1. We copy the contents of every mapped allocation into a host RAM vector.
  2. We call `vkDestroyDevice()` (which unmaps the kernel DRM GEM VMAs).
  3. We immediately call `mmap(exact_old_va, size, PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANONYMOUS|MAP_FIXED, -1, 0)` and `memcpy` the backup right back to the **exact same virtual address**!
- CRIU checkpoints plain anonymous host RAM at that exact address. On `THAW`, after uploading the data into the newly allocated RADV `VkDeviceMemory`, `alias_drm_vma_to_app_va()` safely probes the owning `/dev/dri/renderD128` fd (without `MAP_FIXED`) and atomically aliases the real hardware GEM BO directly onto each allocation's exact pre-freeze `app_va` via `mmap(app_va, len, PROT_READ|PROT_WRITE, MAP_SHARED|MAP_FIXED, owning_fd, map_off)`. This achieves **zero-copy direct GPU mapping after resume** with zero per-submit shadow copies, zero `PM_SOFT_DIRTY` races, and full `VK_EXT_map_memory_placed` (`vkMapMemory2`) fallback support for VKD3D-Proton (DirectX 12).

### 2.3 Exact 64-Bit GPU Virtual Address & Descriptor Buffer Replay
Modern Vulkan engines (including Mesa Zink, VKD3D-Proton, and DXVK) use `VK_KHR_buffer_device_address` (BDA) and `VK_EXT_descriptor_buffer`, embedding raw 64-bit GPU virtual addresses directly inside uniform buffers and descriptor buffers in RAM/VRAM.
- If a buffer moves to a *different* 64-bit GPU address after `THAW`, the GPU immediately triggers an `amdgpu` `[gfxhub] page fault`.
- On `vkCreateDevice`, our layer automatically queries and enables `bufferDeviceAddressCaptureReplay` and `descriptorBufferCaptureReplay` on RADV.
- During `FREEZE`, we snapshot every allocation/buffer's opaque capture address and every resource's capture descriptor data.
- During `THAW`, we recreate all tracked allocations and buffers with `VK_MEMORY_ALLOCATE_DEVICE_ADDRESS_CAPTURE_REPLAY_BIT` / `VK_BUFFER_CREATE_DEVICE_ADDRESS_CAPTURE_REPLAY_BIT` **before** allocating any temporary staging buffers, guaranteeing every single GPU pointer stays 100% identical!

### 2.4 Open Command-Buffer Recording & Timeline Semaphores
- Modern drivers like Zink keep multiple command buffers **actively open in the `RECORDING` state** across frame boundaries (Stardew Valley had **5 of 12** command buffers mid-recording at `FREEZE`).
- If recreated empty/unbegun on `THAW`, the next `vkCmd*` or `vkEndCommandBuffer` immediately crashes or submits corrupt GPU packets.
- Our layer records generic `replay_ops` across both hand-written and auto-generated `vkCmd*` hooks, replays both closed and open command buffers on `THAW`, and leaves previously recording command buffers **open and ready** for subsequent commands.
- Similarly, `VK_SEMAPHORE_TYPE_TIMELINE` semaphores snapshot their exact 64-bit counter via `vkGetSemaphoreCounterValue()` on `FREEZE` and recreate at that exact `initialValue` on `THAW`.

### 2.5 Preserving RADV DCC Texture Compression Metadata
- On AMD RDNA3 (NAVI33 / RADV), large textures use **DCC (Delta Color Compression)** metadata stored alongside texels inside `VkDeviceMemory`.
- When we evict and restore raw `VkDeviceMemory` byte-for-byte, the DCC metadata is **already intact**.
- Running a post-restore layout barrier with `oldLayout = VK_IMAGE_LAYOUT_UNDEFINED` tells RADV "discard old contents" — which triggers a fast-clear/DCC wipe that turned Stardew Valley's background sky and mountains completely transparent! Removing that destructive barrier restored **100% pixel-perfect** visuals.

### 2.6 CRIU Checkpointing & Isolated PID + Mount + Time Namespaces
Every Quick Resume game is launched inside three Linux namespaces (requiring zero root privileges inside the game itself, dropping cleanly back to `deck` via `setpriv`):
1. **Mount Namespace (`unshare --mount --propagation slave`):** Unmounts `/sys/kernel/tracing` before launch so Mesa/RADV never opens `trace_marker` (preventing CRIU's `Can't lookup mount=49` failure).
2. **PID Namespace (`unshare --pid --fork --mount-proc`):** Runs the game as `ns PID 2` (with `setsid` as its own session leader inside the namespace, reaped by a tiny idle PID 1 bash). On restore, we bump `/proc/sys/kernel/ns_last_pid` to `20000` so `criu restore` runs at PID `20001` and never collides with any restored thread TID (`2, 3, 4, ...`). This also guarantees **zero host PID collisions forever**, even when restoring multiple games days later.
3. **Time Namespace (`CLONE_NEWTIME` on restore):** Shifts `CLOCK_MONOTONIC` and `CLOCK_BOOTTIME` backwards by the exact wall-clock seconds spent suspended, so the game wakes up believing **0.0 seconds** elapsed — preventing physics explosions, animation jumps, or timer timeouts.

### 2.7 Multi-Channel Stateful Socket Proxying (`GameProxyBundle`)
Games open **multiple simultaneous connections** to desktop and audio services (e.g., 2 X11 sockets, 2 PulseAudio/PipeWire sockets, 1–3 D-Bus sockets). CRIU cannot dump half of an external Unix socket whose server lives outside the checkpoint tree.
- `GameProxyBundle` runs as the user (`uid=1000`, so `SO_PEERCRED` matches Wayland/X11/Pulse/D-Bus natively) and proxies every `AF_UNIX SOCK_STREAM` connection (forwarding both raw bytes and `SCM_RIGHTS` file descriptors like DRI3 DMA-BUFs).
- **Mirrored `XAUTHORITY`:** Automatically parses binary MIT-MAGIC-COOKIE entries from `:0` and mirrors them onto a free per-game proxy display (`:90..:199`) so multiple suspended games can coexist cleanly.
- **Exact 1-to-1 Re-Attach (No Connection Swapping):** Uses Linux `NETLINK_SOCK_DIAG` (`UDIAG_SHOW_PEER`) to map every proxy channel to its exact client-side kernel socket inode, and reads `/proc/<pid>/fdinfo/*` to snapshot every socket's `O_NONBLOCK` flag. On restore, creates an exact `socketpair()` per channel (preserving `O_NONBLOCK`!), transfers the fds over `SCM_RIGHTS` to the root CRIU helper, and injects them via `--inherit-fd fd[N]:socket:[INO]`.

### 2.8 X11 Window Withdrawal & Audio Continuity
- **Window Hide/Reopen (`x11_window.py`):** Because `X11Proxy` keeps the upstream Xwayland connection open across suspend, the window won't disappear on its own. Right after pausing proxies (so `UnmapNotify` is buffered in Python instead of dropped in the old kernel socket queue), we call `XWithdrawWindow` + `XUnmapWindow` via `libX11.so.6` — removing the window immediately from screen and taskbar. On resume, `XMapRaised` + `_NET_ACTIVE_WINDOW` pops it right back into focus.
- **Audio Continuity (`PulseProxy`):** Native PipeWire clients share `pipewire-memfd` ring buffers with the PipeWire daemon; CRIU clones those `memfd`s as private on restore, causing silent audio. Routing audio via `ALSOFT_DRIVERS=pulse` + `SDL_AUDIODRIVER=pulseaudio` streams audio cleanly over our stateful `PulseProxy` socket (verified streaming **2.7+ MiB** of live audio immediately after CRIU restore!).

### 2.9 NVMe Streaming Compression, Dynamic Quota & MicroSD Awareness
- **Why `zstd -1 -T0` (default) with `lz4 -1` option:**
  - Uncompressed game RAM + evicted VRAM checkpoints are heavily compressible (~2.2–2.4× on Stardew Valley, ~10× on `vkcube`).
  - `zstd -1 -T0` uses all CPU cores in parallel, cutting NVMe writes by more than half (~859 MiB → ~376 MiB in ~540 ms) and decompressing at ~1.3+ GB/s (~640 ms), saving NVMe wear and allowing more suspended game slots in the same quota.
  - `lz4 -1` is offered as a user-selectable ultra-low-latency alternative.
- **Dynamic Quota Bounds:** Users can allocate a snapshot disk budget with dynamically enforced `[min, max]` bounds (leaving a safety floor of free NVMe space) and automatic oldest-slot eviction when exceeded.
- **MicroSD Awareness:** Steam Deck users often install games on slower non-Express MicroSD cards (~30–90 MB/s). Our `storage_manager` inspects `/sys/block/*/queue/rotational` & `mmcblk*` device paths, flags MicroSD-hosted titles in the UI, and **always stores Quick Resume snapshots on internal NVMe** so resume speed stays sub-second/multi-second regardless of where the game's assets live. A built-in **64 MiB disk speed check** measures live sequential write/read MB/s and estimates 8 GiB resume time.

### 2.10 Anti-Cheat Guardrail & Stock Read-Only SteamOS Compatibility
- **Anti-Cheat Safety Guardrail (`anticheat_guard.py`):** Before hooking or suspending any game, checks an AreWeAntiCheatYet (AWACY) list + scans game directories/command lines for EAC, BattlEye, Vanguard, Ricochet, Javelin, GameGuard, and XignCode3 binaries. Flagged titles are hard-blocked to protect users from account bans.
- **Immutable SteamOS Preserved:** Never disables `steamos-readonly` or writes to `/usr`. C++ compilation happens in a reproducible Podman container (`vk_layer/Containerfile` on Ubuntu 24.04, ABI-compatible with SteamOS's glibc 2.43). The Decky plugin lives in `~/homebrew/plugins/` (`"flags": ["root"]` natively in Game Mode).

### 2.11 Safety Checkpoints, Thermal/RAM Guards & Same-AppID Protection
Real-world testing on heavy **Unreal Engine 5.3 + DirectX 12 (`DragonSword Awakening`, 7.6 GiB RAM + 3.5 GiB VRAM)** exposed critical console-readiness edge cases that are now enforced across `sleepymachine-wrap`, `CriuGameSession`, `CriuSessionServer`, the Desktop Tester, and the Decky QAM backend (`daemon/src/quick_resume_daemon/health_guard.py`):

1. **SteamOS Fan-Control & Thermal Pre-Flight (`check_thermal_and_fan_health`):**
   - After an `amdgpu` GPU reset, `amdgpu` hwmon sysfs temporarily returns `EBUSY` (`Errno 16`), which can cause SteamOS's `jupiter-fan-control.service` to hit systemd's `start-limit-hit` and stay dead silently — leading to an EC emergency thermal shutdown under heavy load.
   - SleepyMachine monitors `/var/log/jupiter-fan-control.log` freshness and live `k10temp`/`amdgpu` sensors, displays a live health indicator, and **blocks multi-GiB restores** when `jupiter-fan-control` is inactive with exact recovery instructions (`sudo systemctl restart jupiter-fan-control`).
2. **RAM + Swap Headroom Guard (`check_resume_memory_headroom`):**
   - Before decompressing or calling `criu restore`, compares the snapshot's `raw_bytes` against `MemAvailable` and `SwapFree`, blocking restores that would exhaust RAM or induce severe swap thrashing on 16 GiB systems.
3. **Same-AppID & Proton `wineserver` Lock Guard + Seamless Steam Play Auto-Resume (`check_same_app_conflict`):**
   - Two copies of the same Proton title share `/tmp/.wine-<uid>/server-<dev>-<ino>/lock` and the same save directory (including active-session `.bak` files synced by Steam AutoCloud). Launching a second copy while the first is suspended on disk caused `criu restore` (`wineserver`) to deadlock on `fcntl(F_SETLKW)` until the running copy exited.
   - `sleepymachine-wrap` now detects an existing `SUSPENDED` session for the same `app_id` when the user clicks **Play** in Steam and **automatically resumes it** (or cleanly discards a broken suspended slot before launching fresh). `resume_from_disk()` also hard-blocks if any active session, process, or `wineserver` already holds that AppID/prefix.
4. **CRIU Dump IPC Isolation & Non-Fatal X11 Error Handling:**
   - Sessions transition to `state = "SUSPENDING"` *before* `FREEZE`, and all UI/Decky/server pollers skip `layer-*.sock` while `SUSPENDING` or busy — preventing external status polls from creating a CRIU `Runaway socket` mid-dump.
   - `x11_window.py` installs a non-fatal `XSetErrorHandler` so a vanished window (`BadWindow`) during rollback can never `exit(1)` the session server.
5. **Persistent Reboot-Surviving Logs & Orphaned Snapshot Cleanup:**
   - Session logs mirror to `~/.local/share/steam-quick-resume/logs/` (flushed line-by-line, rotated to keep the latest 30) so diagnostics survive crashes and hard reboots (unlike `/tmp`).
   - Startup checks detect and offer 1-click cleanup of orphaned snapshot directories from prior boots or crashed sessions, and both the Desktop Tester and Decky QAM backend prominently surface all background `[SUSPENDED ON DISK ★]` games with a 1-click **Discard Slot** action.

---

## 3. Measured Benchmark Stats

**Test Hardware:** Valve Steam Machine (`RADV NAVI33` 8 GiB dedicated VRAM + 16 GiB RAM, Micron 2500 512 GB NVMe, Linux 7.2.15-valve1, glibc 2.43, 4K `3840×2160` / 240 Hz Wayland/KWin + Xwayland).

### A. `vkcube` (240 Hz Native Wayland Vulkan Baseline — `tests/run_criu_cycle.sh`)
| Stage | Measured Result |
|---|---|
| Pre-Suspend FPS | **239.9 FPS** |
| Vulkan Layer `FREEZE` (VRAM evict + DRM close) | **8.3 ms** (`0` open DRM fds, `0` VMAs) |
| `criu dump` | **28.0 ms** |
| `zstd -1 -T0` Compress | **7.7 ms** (`3.03 MiB → 0.30 MiB`, **9.97×** ratio) |
| `zstd -1` Decompress | **7.2 ms** |
| `criu restore` (`CLONE_NEWTIME -3s` + `--inherit-fd`) | **27.4 ms** |
| Vulkan Layer `THAW` | **17.5 ms** |
| **Total Compressed Resume Time** | **52.2 ms** |
| **Post-Resume FPS** | **239.9 FPS (100.0% parity)** |

### B. `vk13_vram_integrity_test` (64 MiB Bit-Exact Device-Local VRAM)
- Verified **16,777,216 / 16,777,216** 32-bit words (`67,108,864` bytes) bit-exact across eviction and restore (`0` byte mismatches).

### C. Stardew Valley (4K `3840×2160`, Linux Native `.NET CoreCLR` + SDL2 + OpenAL + Mesa Zink + Steamworks)
#### Full CRIU Close-and-Reopen (2 Consecutive Cycles — `tests/run_stardew_criu.py`)
| Metric | Cycle 1 | Cycle 2 |
|---|---|---|
| Pre-Suspend Steady-State FPS | **60.0 FPS** | **60.0 FPS** |
| Vulkan `FREEZE` (187.4 MiB VRAM evicted, 0 DRM fds) | **837.9 ms** | ~830 ms |
| `criu dump` (Process exits -> 0 B RAM / 0 B VRAM) | **438.6 ms** | ~440 ms |
| `zstd -1 -T0` Compress to NVMe | **545.2 ms** (`859.3 → 376.7 MiB`, **2.29×**) | **376.5 MiB** (**2.41×**) |
| **Total Suspend Time** | **1,813.8 ms** | **1,832.0 ms** |
| `zstd -1` Decompress | **642.5 ms** | ~680 ms |
| `criu restore` (PID+Mount+`CLONE_NEWTIME` + 6 `--inherit-fd` sockets) | **244.0 ms** | ~260 ms |
| Vulkan `THAW` (61 exts, 40 `pNext`, 187 MiB VRAM upload, 6 pipelines, 12 cmdbufs) | **87.4 ms** | ~88 ms |
| **Total Resume Time (Decompress + Restore + Thaw)** | **991.1 ms** | **1,056.5 ms** |
| **Time to 1st Rendered Frame on Screen** | **1,113.5 ms** | **1,170.8 ms** |
| **Post-Resume Steady-State FPS** | **60.0–60.5 FPS (100.0–100.8% parity)** | **60.0 FPS (100.0% parity)** |
| Live Audio Streamed Post-Resume (`PulseProxy`) | **2.7+ MiB** (continuous) | Continuous |
| `amdgpu` GPU Page Faults in `dmesg` | **0** | **0** |
| Live Gameplay Verification (Mid-Action Suspend → Resume) | Passed (window closed & reopened, action completed seamlessly) | Passed |

### D. `TurretGirls` (4K `3840×2160`, Windows Unity + DirectX 11 + DXVK + Proton 11.0)
| Stage | Live FPS | Tracked VRAM | Suspend (`process_closed=True`) | Resume (1st Frame) | NVMe Snapshot | `amdgpu` Faults |
|---|---:|---:|---:|---:|---:|---:|
| **Pre-Suspend** | **153.3 FPS** | `1636.0 MiB` (`17` allocs) | — | — | — | `0` |
| **Cycle 1** | **150.0 FPS** | `1636.0 MiB` (`17` allocs) | **5.46 s** (`freeze 2.48s`, `dump 1.11s`, `zstd 1.87s`) | **3.15 s** (`3.35 s` 1st frame, `thaw 435ms`) | `617.4 MiB` (`4.46×`) | **0** |
| **Cycle 2** | **152.7 FPS** | `1636.0 MiB` (`16` allocs) | **4.90 s** (`freeze 2.09s`, `dump 1.08s`, `zstd 1.73s`) | **3.13 s** (`3.33 s` 1st frame, `thaw 420ms`) | `611.2 MiB` (`4.53×`) | **0** |

---

## 4. Dead Ends, Bugs Caught & Performance Breakthroughs

Every major snag we hit and how we overcame it:

1. **Dead End — CRIU's stock `amdgpu_plugin`:** Incompatible with RADV Vulkan graphics/WSI.
   - *Fix:* Disabled via empty `--libdir` and moved all GPU/VRAM eviction into `VK_LAYER_STEAM_QUICK_RESUME`.
2. **Dead End — `bwrap` (Bubblewrap) user namespace vs CRIU:** `bwrap` creates an unprivileged user namespace that prevented root `criu dump` from inspecting mountinfo cleanly, while running without masking `/sys/kernel/tracing` triggered `Can't lookup mount=49`.
   - *Fix:* Replaced `bwrap` with a root-owned `unshare --mount --propagation slave` that runs `umount -l /sys/kernel/tracing` and immediately drops privileges back to `deck` (`setpriv --reuid --regid --init-groups`).
3. **Bug Caught — Unwrapped Vulkan extensions & Vulkan 1.4 promoted core aliases:** Mesa 26.1 Zink requested 61 device extensions + 19 Vulkan 1.4 promoted names (`vkMapMemory2`, `vkCmdBindIndexBuffer2`, etc.). Any unwrapped function returned a raw RADV function pointer and segfaulted when passed our `WrappedDevice*`.
   - *Fix:* Expanded `gen_dispatch.py` from 33 extensions to all ~320 Linux-compatible extensions in `vk.xml` (491 auto hooks + 40 struct translators + nested `VkDescriptorGetInfoEXT` / `VkPushDescriptorSetInfoKHR` translators + Vulkan 1.4 alias routing).
4. **Bug Caught — `vkMapMemory` CPU shadow copy race (36 FPS drop + corrupted farmer sprite):** Copying 50–100 MiB of shadow memory on `vkQueueSubmit` and syncing GPU→shadow on `vkWaitForFences` clobbered Zink's concurrent multi-threaded CPU texture uploads.
   - *Fix:* Direct zero-overhead GPU pointer return during gameplay + in-place `mmap(..., MAP_FIXED)` conversion during `FREEZE` + restricting post-thaw GPU→shadow sync to `HOST_CACHED` readback memory. Restored full **60.0 FPS** and crystal-clear sprites.
5. **Bug Caught — `VK_IMAGE_LAYOUT_UNDEFINED` barrier wiping RADV DCC metadata:** Post-thaw image transitions wiped RADV's compressed DCC color data on large textures, leaving only small sprites (purple birds) visible while the background disappeared.
   - *Fix:* Removed destructive `UNDEFINED` layout barriers after raw `VkDeviceMemory` upload.
6. **Bug Caught — Post-thaw `amdgpu` `[gfxhub] page fault` (`0 FPS`):** Caused by three stacked issues: (a) timeline semaphores recreated at `0`, (b) 64-bit GPU VAs shifting after `THAW`, and (c) 5 of Zink's 12 command buffers being actively in the `RECORDING` state at `FREEZE`.
   - *Fix:* Added timeline counter snapshot/restore, `bufferDeviceAddressCaptureReplay` + `descriptorBufferCaptureReplay` VA pinning, and generic `vkCmd*` recording/replay leaving open command buffers open on `THAW`.
7. **Bug Caught — CRIU `--inherit-fd` colon syntax typo in CRIU's own `--help`:** `criu --help` documents `socket[inode]`, whereas the compiled format string in `criu/sk-unix.c` is `socket:[%u]` (with a colon!). Without the colon, CRIU silently fell back to `connect()`.
   - *Fix:* Verified with `strings $(which criu)` and switched to `--inherit-fd fd[N]:socket:[INO]`.
8. **Bug Caught — CRIU drops `O_NONBLOCK` on `--inherit-fd` sockets (0 FPS main-thread hang):** After CRIU restore, Stardew Valley rendered 1 frame and hung permanently in `recvmsg(fd=31, flags=0)` (`unix_stream_read_generic`) because `libxcb`/`SDL_PollEvent` expects `O_NONBLOCK` to return `-EAGAIN`.
   - *Fix:* Snapshot `/proc/<pid>/fdinfo/*` flags before `criu dump` and apply `client_end.setblocking(False)` on every `O_NONBLOCK` socketpair before restore.
9. **Bug Caught — `criu restore` TID collision inside fresh PID namespace (`-17 / -EEXIST`):** Inside a fresh PID namespace, `criu restore` took PID 3, colliding with Stardew Valley's first background thread TID 3.
   - *Fix:* Write `20000` to `/proc/sys/kernel/ns_last_pid` inside the PID namespace right before `criu restore`, giving `criu restore` PID `20001` and leaving TIDs `2..20000` completely free.
10. **Bug Caught — PipeWire shared `memfd` audio silence across CRIU:** PipeWire shares `pipewire-memfd` ring buffers with the audio server; CRIU restores them as private copies.
    - *Fix:* Route audio through `PulseProxy` via `ALSOFT_DRIVERS=pulse` + `SDL_AUDIODRIVER=pulseaudio`.
11. **Bug Caught — `criu dump` `Runaway socket` caused by Desktop Tester polling `layer-*.sock` mid-dump:** During `DragonSword Awakening` Run 1, `quick_resume_desktop.py`'s 500 ms timer polled `layer-113.sock` while `criu dump` was running, creating an untracked external Unix socket (`ino 2000359`).
    - *Fix:* Set `state = "SUSPENDING"` before `FREEZE`, skip all `layer-*.sock` polling whenever `_busy` or `SUSPENDING`, and drain 100 ms before scanning socket inodes.
12. **Bug Caught — Unhandled X11 `BadWindow` killing the session server on crash rollback:** When a game crashed before `show_windows()` ran, `libX11`'s default error handler called `exit(1)` and orphaned root-owned `unshare`/`wineserver` helpers.
    - *Fix:* Installed a non-fatal `XSetErrorHandler` callback in `x11_window.py` and guarded rollback `show_windows()` + slot cleanup.
13. **Bug Caught — Concurrent same-AppID launch deadlocking Proton `wineserver` POSIX lock (`46.85 s` stall) & Steam AutoCloud `.bak` save warnings:** Launching a fresh copy of a suspended game held `/tmp/.wine-1000/server-.../lock`, blocking CRIU's `wineserver` restore in `fcntl(F_SETLKW)` while two 4K UE5 instances consumed ~14+ GiB RAM.
    - *Fix:* Added `check_same_app_conflict()` + `check_resume_memory_headroom()` + automatic seamless resume when clicking **Play** in Steam on a suspended AppID + visible background suspended-session indicator & **Discard Slot** button.
14. **Hazard Caught — SteamOS `jupiter-fan-control` crashing silently on `EBUSY` after `amdgpu` GPU resets:** A prior GPU reset left `jupiter-fan-control.service` in `start-limit-hit` (dead), causing an EC thermal shutdown 33 minutes later under heavy UE5 load.
    - *Fix:* Added live `check_thermal_and_fan_health()` monitoring, Desktop/Decky health alerts, and pre-resume thermal/fan safety gating.
15. **Bug Caught — DX12 / VKD3D-Proton & Vulkan 1.4 `THAW` gaps (`DSClient.exe` `GameThread` `SIGSEGV`):** VKD3D-Proton uses `VK_EXT_map_memory_placed` (`vkMapMemory2`), `vkCreateRenderPass2`, `vkCreateDescriptorUpdateTemplate`, `vkCreatePrivateDataSlot`, bindless/mutable descriptor `pNext` chains (`VkMutableDescriptorTypeCreateInfoEXT`, `VkDescriptorSetLayoutBindingFlagsCreateInfo`, `VkDescriptorSetVariableDescriptorCountAllocateInfo`, `pTexelBufferView`, `VkWriteDescriptorSetInlineUniformBlock`), and `VkPhysicalDeviceVulkan14Features`.
    - *Fix:* Implemented full capture/replay for all of the above in `vk_layer` (including ABI-compatible Vulkan 1.4 / `VK_EXT_map_memory_placed` fallbacks when building in the Ubuntu 24.04 Vulkan 1.3 container).

---

## 5. Steamworks Playtime & Reconnect (`SteamIpcProxy`)

### The Problem We Solved
When a game initializes Steamworks (`steamclient.so`), it opens a loopback TCP IPC pipe (`CCrossProcessPipe`) to the Steam client at `127.0.0.1:57343` and registers its PID (`getpid()`) in handshake frame `0x09`:
- In the **host PID namespace**, as soon as `criu dump` closed the game process, Steam's `CGameProcessTracker` immediately detected the PID exiting (`no longer tracking PID ... exit code -1`), stopped counting playtime, **and closed its server end of `127.0.0.1:57343`**. Upon resume, `steamclient.so` hit `EPIPE` (`Broken pipe`) and triggered Valve's `Fatal assert; application exiting`.
- In an isolated **PID namespace (`ns PID 2`)** *without* a Steam IPC proxy, host PID `2` (`[kthreadd]`) never exits — preventing the crash, but causing Steam to keep showing "Playing" and racking up fake playtime while suspended (and even after quitting).

### How `SteamIpcProxy` Solves Both Cleanly (`steam_ipc_proxy.py` + `libsqr_steam_shim.so`)
1. **Tiny `LD_PRELOAD` Redirector (`vk_layer/src/steam_ipc_shim.c`):** Intercepts `connect()` only for `127.0.0.1:57343` and transparently redirects it to our per-session loopback `SteamIpcProxy` port — zero modifications to SteamOS `/usr`.
2. **Ephemeral Host-PID Sentinel & Frame Rewriting:** `SteamIpcProxy` parses Steamworks' length-prefixed frames (`[uint32_le len][type][payload]`), spawns a tiny host-namespace sentinel process (`/bin/sleep infinity`, ~400 KiB RAM), and rewrites both `uint32_le` PID fields in handshake frame `0x09` from `ns PID 2` to the sentinel's real host PID. It also records the deterministic session setup frames (`0x09` handshake, `0x03` `ConnectToGlobalUser`, `0x01` `SetAppId` & `RegisterInterfaceVersion`).
3. **On `SUSPEND`:** `SteamIpcProxy` pauses client reads while **keeping the game-facing TCP socket OPEN** (so CRIU `--tcp-established` checkpoints/restores it with zero `EPIPE`), **closes its upstream TCP connection to Steam (`127.0.0.1:57343`), and terminates the host sentinel PID**. Steam immediately detects the sentinel exit, marks the game **Not Playing**, stops counting playtime, and allows Steam Cloud sync & switching to another game.
4. **On `RESUME` (~30–80 ms reconnect):** Before `THAW` unpauses rendering, `SteamIpcProxy` spawns a fresh host sentinel, opens a new upstream connection to `127.0.0.1:57343`, replays the recorded setup frames with the new sentinel PID, and resumes live bidirectional forwarding. Total Stardew Valley resume including Steamworks reconnect: **970.5 ms** (**60.0 FPS / 100.0% parity**, zero `CCrossProcessPipe` errors!).
5. **On Normal Game Quit:** Client TCP EOF immediately closes upstream and terminates the sentinel → Steam cleanly marks the game closed with zero leaked processes.

---

## 6. Credits & Open-Source Attributions

SteamOS Quick Resume stands on the shoulders of extraordinary open-source projects and specifications:

- **[CRIU (Checkpoint/Restore in Userspace)](https://criu.org/)** (GPLv2 / LGPLv2.1, invoked as an external system binary) — Process checkpoint/restore, `TCP_REPAIR` (`--tcp-established`), and `--inherit-fd` restoration.
- **[Khronos Group Vulkan API & `vk.xml` Registry](https://github.com/KhronosGroup/Vulkan-Docs)** (Apache 2.0) — Vulkan headers, layer loader ABI, and XML specification used by `vk_layer/scripts/gen_dispatch.py` to generate dispatch wrappers and struct translators.
- **[Mesa 3D — RADV & Zink](https://mesa3d.org/)** (MIT) — Open-source AMD Vulkan driver (RADV) and OpenGL-over-Vulkan translation layer (Zink) that enabled testing Linux-native OpenGL titles seamlessly on Vulkan.
- **[Decky Loader (`@decky/api`, `@decky/ui`, `@decky/rollup`)](https://github.com/SteamDeckHomebrew/decky-loader)** (GPLv3 / MIT) — SteamOS Gaming Mode Quick Access Menu plugin framework and UI component library.
- **[Zstandard (`zstd`)](https://github.com/facebook/zstd)** (BSD / GPLv2) & **[LZ4](https://github.com/lz4/lz4)** (BSD 2-Clause) — High-speed multi-threaded checkpoint compression invoked as external host utilities.
- **[AreWeAntiCheatYet (AWACY)](https://areweanticheatyet.com/)** (MIT) — Inspiration and community data model for our mandatory Anti-Cheat Safety Guardrail.
- **[Linux Kernel](https://kernel.org/)** (GPLv2) — Mount, PID, and Time (`CLONE_NEWTIME`) namespaces, `NETLINK_SOCK_DIAG`, `SCM_RIGHTS`, and `mmap(MAP_FIXED)`.
- **[Podman](https://podman.io/)** (Apache 2.0) — Rootless container builds keeping SteamOS's immutable filesystem intact.
- **Valve SteamOS** — Target platform and test hardware (Steam Machine / Steam Deck).

*(All original C++, Python, TypeScript, and shell code in this repository was written from scratch under the MIT License.)*

---

## 7. License

This project is licensed under the **MIT License** — see [LICENSE](../LICENSE) for the full text.
