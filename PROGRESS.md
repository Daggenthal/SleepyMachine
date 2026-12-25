# SleepyMachine — Session Progress & Pickup Guide

**Last Updated:** 2026-12-25 14:48 CST  
**Repository:** `https://github.com/Daggenthal/SleepyMachine`  
**Workspace:** `/home/deck/Documents/SleepyMachine`  
**Target Hardware:** Valve Steam Machine (RADV NAVI33, 8 GiB VRAM + 16 GiB RAM, Micron 2500 512 GB NVMe, Linux 7.3.9-valve1, 4K `3840×2160` 240 Hz Wayland/KWin + Xwayland `:0` / Gamescope `:1`). Secondary target: Steam Deck (16 GiB unified APU + optional non-Express MicroSD).

---

## Latest Update (2026-12-25 14:48 CST) — Fix `Playrooms` `wineserver /dmabuf:` CRIU Dump Error & Enable Mesa Zink by Default for All Native Linux OpenGL Games (`Tricky Madness`)

### Root Causes Proven (from `SleepyMachine-Report-20261225-144212.txt`, `criu-5037510-dump-*.log`, & `Tricky Madness/Player.log`):
1. **`Playrooms` (`AppID 5037510`, Proton/DXVK — 6.20 GiB VRAM):**
   - `VK_LAYER_STEAM_QUICK_RESUME` cleanly froze all 3 Vulkan processes (`6.20 GiB VRAM`, 2 `VkDevice`s, 731 pipelines, `open /dev/dri/renderD* fds: 0, VMAs: 0`) and rolled back cleanly in `908 ms` (`86.5 FPS`), **but `criu dump` failed on `pid 6` (`wineserver`)**:
     `Error (criu/files-ext.c:94): Can't dump file 652 of that type [600] (unknown /dmabuf:)`
   - Cause: DXVK/Wine shared resources (`D3D11_RESOURCE_MISC_SHARED` / `vkGetMemoryFdKHR`) pass an exported `/dmabuf:` fd into `wineserver`'s Win32 handle table. `sqr_dev_plugin.c` previously rejected non-`S_ISCHR` fds with `-ENOTSUP`.
2. **`Tricky Madness` (`AppID 2743850`, Native Linux Unity 2022.3.62f3):**
   - `Player.log` proved the game defaulted to raw Mesa RadeonSI **OpenGL 4.6** (`Renderer: AMD Steam Machine (radeonsi, navi33, ...)`), so Vulkan (`VK_LAYER_STEAM_QUICK_RESUME`) never loaded and `session.launch()` timed out waiting 60 s for `layer.sock`.
   - Cause: `scripts/sleepymachine_wrap.py` only auto-enabled Mesa Zink (`use_zink=True`) for Proton games and hardcoded `AppID 413150` (`Stardew Valley`), leaving all other Native Linux OpenGL games unhooked.

### Fixes Implemented & Verified:
1. **`/dmabuf:` & `sync_file` Support in CRIU Plugin (`vk_layer/src/sqr_dev_plugin.c`):**
   - Detects Linux `dmabuf` (`DMA_BUF_MAGIC = 0x444d4142`, `/dmabuf:*`, `anon_inode:dmabuf`) and `anon_inode:sync_file` fds during `sqr_dump_file()`, recording flags + `st_size` in `sqr-dev-<id>.meta`.
   - Restores them in `sqr_restore_file()` as sparse `S_IFREG` `memfd_create("sqr-dmabuf", 0)` handles (0 physical RAM, exact `st_size` preserved for `wineserver` `fstat()`/`dup()`/`close()`, and natively checkpointable on subsequent cycles).
   - Rebuilt `vk_layer/build/criu_plugins/sqr_dev_plugin.so`.
2. **Universal Default Mesa Zink for Native Linux Games (`scripts/sleepymachine_wrap.py`):**
   - Enabled `use_zink = os.environ.get("SQR_USE_ZINK") != "0"` for **all** wrapped games (Native Linux and Proton). Native Linux Vulkan games ignore GLX/EGL overrides at zero cost, while Native Linux OpenGL games (`Tricky Madness`, Unity OpenGLCore, Godot/SDL/FNA OpenGL) automatically route through Vulkan so `VK_LAYER_STEAM_QUICK_RESUME` attaches immediately.
3. **Verification & Packaging:**
   - Rebuilt `vk_layer` (`cmake --build vk_layer/build --target sqr_dev_plugin`), added regression test `test_dmabuf_plugin_handling_and_universal_native_linux_zink`, ran the full test suite (**113 tests, OK**, 1 sandbox-only skip), and rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 14:25 CST) — Isolate SteamUI Patches from `MainMenu_uid*` CEF Overlay Popups & Clean Up Post-Resume Yama `ptrace` Noise

### Verified Audio Fix & Root Cause of Rapid-Menu GameMode Freeze (`SleepyMachine-Report-20261225-141439.txt` + Steam CEF Logs):
- **Confirmed fixed:** `Old School Rally` (`AppID 2824660`) warm-resumed (`1.08 s`) and cold-boot reboot-resumed (`1.29 s`, `1st_frame=1.49 s`) with **working audio & controller** (`AUDIO POST-RESUME: d_pcm=27/27, pcm_nonzero=191/191, req_b=11328`).
- **Root cause of GameMode UI freeze (`14:12:53`–`14:14:16`):**
  - Steam's `webhelper.txt`, `webhelper_js.txt`, `steamui_html.txt`, and `journalctl` proved `steamwebhelper` renderer `PID 2842` (hosting `SharedJSContext` + `SP` + `MainMenu_uid2`) deadlocked right when `MainMenu_uid2` (`about:blank?browserviewpopup=1&requestid=1&parentpopup=2`) opened at `14:12:53` and the game exited rapidly at `14:12:56`, until Steam's 80 s watchdog killed it at `14:14:16` (`clienthandler.cpp:6523: killing unresponsive browser for URL about:blank?browserviewpopup=1&requestid=1&parentpopup=2`).
  - At `14:12:53`, `getSteamUIDocuments()` in `decky_plugin/src/steamPatches.tsx` walked all `g_PopupManager.m_mapPopups` / `GetPopups()` / `BrowserWindowInstances` — attaching `MutationObserver({ childList: true, subtree: true })`, forcing layout flushes (`getBoundingClientRect()`), and calling `navigator.getGamepads()` every `150 ms` across **every** transient CEF `browserviewpopup=1` overlay (`MainMenu_uid2`, `QuickAccess_uid2`, `notificationtoasts_uid2`) at the exact moment `MainMenu_uid2` opened and `trigger-input` / Steam Input virtual gamepad reset fired.

### Fixes Implemented & Verified:
1. **Strict Main-Window Isolation (`decky_plugin/src/steamPatches.tsx`):**
   - Added `isMainSteamLibraryDocument()` (`OVERLAY_POPUP_NAME_RE` + `browserviewpopup=1` filter) so `getSteamUIDocuments()` targets **only** `SP` / `GamepadUIMainWindowInstance` / `MainWindowInstance` and **never** touches `MainMenu_uid*`, `QuickAccess_uid*`, `notificationtoasts_uid*`, `contextmenu_*`, or `SharedJSContext`.
   - Scoped `pollGamepadQuickSuspendChord()` to at most `SharedJSContext` + primary `SP` `navigator` (200 ms interval, never calling `getGamepads()` on overlay popups).
   - Skipped idle `ensureObserversAttached()` / `PopupManager` traversal in `periodicSyncTimer` and `suspendedStore.subscribe()` when no games are suspended and no UI is injected.
2. **Eliminated Post-Resume Yama `ptrace attach` Kernel Warnings (`daemon/src/quick_resume_daemon/criu_session.py`):**
   - Added `include_syscall: bool = True` to `_snapshot_tree_processes()` and passed `include_syscall=False` in `_log_post_resume_audio_snapshot()` so reading container thread CPU no longer triggers `/proc/<pid>/syscall` Yama ptrace warnings on CRIU-restored processes.
3. **Verification & Packaging:**
   - Verified `npm --prefix decky_plugin run typecheck`, rebuilt `dist/SleepyMachine-decky.zip`, and ran the full Python unit test suite (**112 tests, OK**, 1 sandbox-only skip).

---

## Earlier Update (2026-12-25 14:02 CST) — Fixed Permanent Post-Resume Silence Bug (`libpulse` Signed `s->requested_bytes < 0` Catchup Trap in `winepulse.so`)

### Root Cause Proven (from `SleepyMachine-Report-20261225-135242.txt` + `libpulse.so.0` & `winepulse.so` Disassembly):
- `AUDIO SILENCE DIAG` proved PipeWire-Pulse (`sidx=325`, uncorked, unmuted, 100%), `audio_client_ma` (`winepulse.so`), and all FMOD threads were alive — yet right after same-boot resume `[13:52:31]` emitted `pulse=(+620913/+0B)`, followed forever by `pulse=(+401024/+28406B nz=0/204)` (`d_pcm=0/50`).
- Disassembling `/usr/lib/libpulse.so.0` and Proton 11.0 `winepulse.so` revealed the exact 3-instruction trap:
  1. In `libpulse.so.0`, `s->requested_bytes` (`0x138(s)`) is a **signed `int64_t`**: `pa_stream_write_ext_free` (`0x32800`) unconditionally subtracts `length` (`sub %rax, 0x138(%rbx)`), while `pa_stream_writable_size` (`0x29d09`) clamps `< 0` to `0` (`test %rax,%rax; cmovs %rdx,%rax`).
  2. In `winepulse.so`, `pulse_write()` checks `pa_stream_writable_size()` before writing real game audio from `local_buffer`, whereas `pulse_write_index_catchup()` (`0x4d40`, run on every 10 ms `GET_PLAYBACK_LATENCY` reply whenever `read_index > write_index`) calls `pa_stream_write(silence_buf, read_index - write_index)` **without** checking `pa_stream_writable_size()`.
  3. On **same-boot sleep**, upstream `pipewire-pulse` stayed uncorked and kept advancing `read_index` (`+620 KB` over 11s); on **cold-boot resume**, `cold_reconnect_from_state()` uncorked the recreated stream *before* `criu restore` + `THAW` (`~700 ms`), so Boot 2's `pipewire-pulse` also ran `read_index` far ahead of `write_index`.
  4. On wake, `pulse_write_index_catchup()` wrote a massive silence burst (`+620,913 B`), driving `s->requested_bytes` deeply negative (`~ -604 KB`). Every 10 ms thereafter, `pipewire-pulse` sent `+1920 B` `PA_COMMAND_REQUEST` and `pulse_write_index_catchup()` consumed `-1920 B` — locking `s->requested_bytes < 0` (`pa_stream_writable_size() == 0`) permanently so **100% of real game audio was discarded forever** while only `silence_buf` packets (`202–204/2s`) went out!

### Three-Layer Fix Implemented & Verified (`daemon/src/quick_resume_daemon/pulse_protocol.py`):
1. **Same-Boot Auto-Cork on Pause & Auto-Uncork on Resume:**
   - `pause_for_checkpoint()` sends proxy-internal `PA_COMMAND_CORK_PLAYBACK_STREAM(srv_ch, True)` (using private tags `>= 0x7F100001` whose `REPLY`/`ERROR` are intercepted & swallowed) for every uncorked playback stream, freezing `read_index` during sleep (whether 5s or 5 days!) without altering the game's tracked `st.corked` state.
   - `resume_after_restore()` auto-uncorks those streams right as the restored process wakes up and restores any pre-cork dropped `REQUEST` credits.
2. **Cold-Boot Deferred Uncork (`force_start_corked=True`):**
   - `cold_reconnect_from_state()` creates recreated playback streams with `start_corked=True` (forcing item 5 -> `1` in `_sanitize_create_stream_args()`) and defers uncorking until `resume_after_restore()`, so Boot 2's `pipewire-pulse` never advances `read_index` during `criu restore`.
3. **Exact `s->requested_bytes` Negative-Credit Recovery Guard:**
   - Tracks `st.est_requested_bytes` across `CREATE_PLAYBACK_STREAM` (`missing`), delivered `PA_COMMAND_REQUEST`s (`+nbytes`), and client PCM writes (`-len`, persisted in `export_state()`). If any catchup burst (`pulse_write_index_catchup()`) ever drives `est_requested_bytes < 0`, `PulseProtocolProxy` immediately injects a compensatory `PA_COMMAND_REQUEST(old_ch, -est_requested_bytes)` on the next clean frame boundary to lift `s->requested_bytes` back to `0` (never inflating normal headroom).
4. **Verification & Packaging:**
   - Added end-to-end socket regression test `test_pulse_proxy_auto_cork_on_pause_deferred_cold_uncork_and_negative_credit_guard` in `tests/test_cold_boot_reboot_recovery.py`; full suite passed (**111 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 13:50 CST) — Proven Root Cause Scope for Unity `Old School Rally` Post-Resume Silence (`nz=0/203` + `+100%` CPU Spin) & Automatic Silent-PCM Thread Stack Capture

### Smoking-Gun Proof (from `SleepyMachine-Report-20261225-133706.txt` + `winepulse.so` / `UnityPlayer.dll` Disassembly):
- **PipeWire-Pulse routing/volume/mute is NOT the issue:**
  - Pre-suspend: `cpu=88.6% pulse=(+400260/+28366B nz=216/216)` — 100% non-zero PCM with ~7% `local_buffer` ring-buffer wrap splits (`214–216` packets/2s).
  - Post-resume: `cpu=190.2% pulse=(+402112/+28549B nz=0/203)` for 32+ seconds — **100% all-zero PCM**, **202–203** packets/2s (exact `10ms` `pulse_write_index_catchup()` `silence_buf` writes with zero `local_buffer` wraps), AND **exact `+100%` CPU** (one thread pegged at 100% CPU while the game renders at 240 FPS with working input!).
- This proves Unity `2022.3.62f1`'s built-in FMOD WASAPI feeder stopped calling `IAudioRenderClient::ReleaseBuffer` after CRIU restore while one thread in the game container entered a 100% CPU spin.

### Fixes Implemented & Verified:
1. **Fixed Cold-Boot Audio Diagnostic Propagation & Automatic Silent-PCM Backtrace (`daemon/src/quick_resume_daemon/criu_session.py`, `scripts/sqr_criu_helper.py`):**
   - `prepare_cold_boot_resume()` now propagates `store.config.live_logging` onto the resumed session (and `resume()` triggers `_log_post_resume_audio_snapshot()` whenever `live_logging` or `verbose_logging` is enabled).
   - Fixed `_log_post_resume_audio_snapshot()` to scan per-thread CPU across **all** processes in the container (`_snapshot_tree_processes()` + `_find_heaviest_tree_pid()`, removing the broken `_find_primary_game_host_pid()` call), measure exact live PCM non-zero deltas (`d_pcm=nz/tot`), and automatically invoke `sqr_criu_helper.py diag --pid <hot_pid> --bt` when silent PCM (`d_pcm_tot > 0 and d_pcm_nz == 0`) is detected.
   - Updated `scripts/sqr_criu_helper.py` `_cmd_diag` to prioritize `winepulse`/`libpulse`/`pa_mainloop`/`FMOD`/`audio_client`/`mmdevapi` threads and include `UnityPlayer.dll`/`winepulse.so`/`mmdevapi`/`ntdll` load bases in `key_maps`.
2. **Verification & Packaging:**
   - Added regression test `test_post_resume_audio_diag_triggers_on_cold_boot_and_captures_silent_pcm_bt` in `tests/test_cold_boot_reboot_recovery.py`; full suite passed (**110 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 13:15 CST) — Fix Unity `--link-remap` Suspend Failure (`Old School Rally`), SteamOS Menu Flicker/Decky Crash, & Laggy Thaw Hint

### Root Causes Proven (from `SleepyMachine-Report-20261225-130414.txt`):
- **Verified win:** `RS:Dragonwilds` (4.37 GiB VRAM, 1,942 pipelines) recreated pipelines on `11/12` auto-detected threads in **`308.5 ms`** (down from `985.2 ms`) and finished full THAW in **`1.69 s`**!
1. **Unity `Old School Rally` (`2824660`) CRIU Dump Failure (`criu/files-reg.c:1122`):**
   - Unity rotated/unlinked `AppData/LocalLow/.../Player.log (deleted)` while keeping fd `440` open; CRIU refused without `--link-remap` (`Can't create link remap for .../Player.log. Use link-remap option.`).
2. **SteamOS Menu Flicker & Decky Crash (`decky_plugin/src/steamPatches.tsx`):**
   - Calling `@decky/ui`'s `wrapReactType(overviewNode)` inside `afterPatch(routeNode.props, "renderFunc")` created a brand-new `element.type` object identity on every render, forcing React to unmount/remount Steam's Game Details tree continuously and thrashing `FocusNavController` until Decky crashed.
3. **Laggy Thaw Hint on Steam Game Details (`decky_plugin/src/steamPatches.tsx`):**
   - Hardcoded `[class*="appdetailsplaysection_"]` / `[class*="sharedappdetailsheader_"]` selectors didn't match Valve's hashed CSS module class names in SteamOS GamepadUI, falling back to `doc.body` with `position: fixed` + `getBoundingClientRect()` polled every 300–1500 ms.

### Fixes Implemented & Verified:
1. **Added `--link-remap` to CRIU Dump & Restore (`scripts/sqr_criu_helper.py`):**
   - Enables CRIU to safely checkpoint & restore unlinked/rotated regular files (such as Unity `Player.log (deleted)`) on both same-boot and cold-boot resumes.
2. **Restored Strictly Read-Only Route Patch & In-Flow Hashed-Class Anchoring (`decky_plugin/src/steamPatches.tsx`):**
   - Removed all React component-type wrapping (`wrapReactType` / `afterPatch` on `AppDetails`), eliminating SteamOS menu flicker & Decky crashes completely.
   - Resolved Valve's live hashed CSS module class names via `@decky/ui` (`basicAppDetailsSectionStylerClasses.PlaySection` / `ActionRow`, `appActionButtonClasses.PlayButtonContainer`, `appDetailsClasses.Header`, `appDetailsHeaderClasses.TopCapsule`) to inject the transparent thaw hint **in normal CSS document flow (`position: static`)** directly beneath Play/Resume — zero grey box, zero scroll lag, and complete thaw time + VRAM + disk size shown directly at a glance (`pointer-events: none`, no unreachable mouse-only button).

---

## Earlier Update (2026-12-25 11:50 CST) — Freeze/Thaw Speed Optimizations, Transparent Steam Thaw Hint, & QAM UI/QoL Polish

### Performance Optimizations (Faster Freezes, Thaws, & Regaining Control):
1. **Transparent Hugepages (`MADV_HUGEPAGE`) for VRAM Backup Buffers (`vk_layer/include/layer_state.hpp`):**
   - Advises `MADV_HUGEPAGE` on `RawByteBuffer` allocations `>= 2 MiB` so multi-gigabyte VRAM backups (e.g. `RS:Dragonwilds` 4.37 GiB) incur 512× fewer page faults during FREEZE allocation and CRIU dump/restore.
2. **4-Thread Parallel VRAM Copy + 2-Wave Parallel Pipeline Recreation (`vk_layer/src/vram_eviction.cpp`):**
   - Added 4-thread `parallel_memcpy()` for `>= 16 MiB` staging chunks in `evict_device_local_allocation()` (FREEZE) and `upload_device_local_allocation()` (THAW) to remove single-core page-fault bottlenecks on PCIe DMA readback/upload.
   - Parallelized THAW Step 15 pipeline recreation (previously `985.2 ms` single-threaded for `2,379` pipelines on `RS:Dragonwilds`) across up to 8 worker threads in two dependency-safe waves (Wave 1: standalone graphics, compute, and GPL library pipelines; Wave 2: linked GPL pipelines referencing Wave 1 handles).
3. **Parallel Multi-Process FREEZE/THAW & Concurrent `meta.tar` Extraction (`criu_session.py`, `snapshot_store.py`):**
   - Overlaps `FREEZE` and `THAW` IPC commands across sibling Vulkan processes (`ThreadPoolExecutor`) so helper processes (`xalia.exe`, `explorer.exe`) don't stall returning window focus & control.
   - Extracts `meta.tar` concurrently with large compressed `.zst`/`.lz4` memory blobs in `decompress_images_bundle()`.
4. **Instant Non-Blocking Post-Resume Slot Cleanup (`snapshot_store.py`, `criu_session.py`):**
   - Added `SnapshotStore.discard_slot(..., background=True)` (atomic rename to `.trash-*` + background daemon `rmtree`, hidden from `list_slots()`) and async raw-image cleanup so deleting 3–8 GiB after resume returns control immediately.

### UI Polish & QoL (`decky_plugin/src/steamPatches.tsx`, `decky_plugin/src/index.tsx`):
1. **Fixed Steam Game Details Thaw-Time Hint Styling:**
   - Replaced the `<button>` inside Steam's `appactionbutton_` wrapper (which inherited Steam's grey pill/connector styling) with a completely transparent `<div role="note">` (`background: transparent; border: none; box-shadow: none;`) anchored in `[class*="appdetailsplaysection_"]` directly beneath Play/Resume — zero background or visual connector, while still clickable for the detailed breakdown toast.
2. **Collapsed-by-Default "Recent Games (Quick Toggle)" in QAM:**
   - Lazy-loads on expand and lists only the top 5 recently played supported games (sorted by `last_played`) with 1-tap ON/OFF toggles using the full verified launch-option & rollback flow.
3. **Cleaner QAM Layout & QoL:**
   - Added a compact top 3-pill **Live Status Strip** (`NVMe Pool`, clickable `Sleeping` count, `GPU / Fan` temp + RPM).
   - Added a 1-tap **Suspend All Running** button when multiple games are running.
   - Made **Storage, Compression & Behavior Settings** collapsible (collapsed by default while keeping the compact NVMe usage bar always visible).

---

## Earlier Update (2026-12-25 10:50 CST) — Fix Long-Sleep PulseAudio `memblock.c:236` Crash (`34.8 MB` Backlog) & D-Bus Signal Floods

### Root Cause Proven (from `SleepyMachine-Report-20261225-103947.txt`):
- After `RS:Dragonwilds` slept for **77 minutes** (`09:21:55`–`10:39:22`) on the same boot while other games ran, `THAW` completed cleanly (`2.27s`, `246+665+427` torn-frame queries completed), and then `GameThread` aborted 3 seconds later with:
  ```
  Assertion 'pa_atomic_load(&b->pool->stat.allocated_size) >= (int) b->length' failed at ../pulseaudio/src/pulsecore/memblock.c:236, function stat_remove(). Aborting.
  ```
- `LIVE STALL PROXIES` revealed the exact cause: `pulse(u2c=+34,867,860B, q_u2c=489)` and `dbus_system(u2c=+4,861,687B)`. While the game slept for 77 minutes, `PulseProtocolProxy` kept buffering continuous record-stream PCM chunks + `PA_COMMAND_REQUEST` / `UNDERFLOW` / `SUBSCRIBE_EVENT` spam from `pipewire-pulse` into `buffered_from_upstream`, then blasted **34.8 MiB** at once into `libpulse` on wake, overflowing `libpulse`'s `pa_mempool` accounting.

### Fixes Implemented & Verified:
1. **Paused Frame Filtering in `PulseProtocolProxy` (`daemon/src/quick_resume_daemon/pulse_protocol.py`):**
   - While `_paused == True`, parses exact 20-byte `pstream` frames (preserving mid-frame `u2c_already_sent` split boundaries), drops all non-control record PCM frames (`chan != 0xFFFFFFFF`) and unsolicited streaming/subscription spam (`REQUEST`, `UNDERFLOW`, `OVERFLOW`, `SUBSCRIBE_EVENT`, `STARTED`), while keeping 100% of `REPLY`/`ERROR` frames and structural notifications.
   - On `resume_after_restore()`, injects **one** clean `PA_COMMAND_REQUEST` (`16384` bytes) per uncorked playback stream so audio resumes immediately with zero `pa_mempool` burst even after multi-hour/multi-day sleeps.
2. **D-Bus Paused Signal Filtering (`daemon/src/quick_resume_daemon/wayland_proxy.py`):**
   - Added `DbusStreamProxy` for `dbus_session` and `dbus_system` proxies to drop unsolicited `SIGNAL` (`msg_type == 4`) broadcasts while paused on disk while preserving `METHOD_RETURN`, `ERROR`, `METHOD_CALL`, and exact D-Bus binary framing.
3. **Verification & Packaging:**
   - Added end-to-end socket regression test `test_pulse_and_dbus_proxies_drop_unsolicited_backlog_during_long_sleep`; full suite passed (**108 tests, OK**, 1 sandbox-only skip); rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 07:45 CST) — Heavy-VRAM / Freeze-Thaw ETA Toasts, Mid-Restore Reassurance Alerts, & Steam-Play Cold-Resume Progress Bridge

### Features Added:
1. **Freeze/Thaw + VRAM-Aware Restore Estimator (`daemon/src/quick_resume_daemon/criu_session.py`, `decky_plugin/src/types.ts`):**
   - Added `estimate_restore_duration()` (Python + mirrored TypeScript helper) using measured `freeze_ms`, `criu_dump_ms`, prior `thaw_ms`, `vram_evicted_bytes`, `raw_bytes`, compression codec, and warm vs. cold-boot NVMe page-cache overhead to compute realistic `(min_sec, max_sec, is_heavy)` ranges (e.g. `RS:Dragonwilds` 4.5 GiB VRAM / 8.1 GiB cold-boot → `~15–35s`, `is_heavy=True`; `Pathogenic` 0.8 GiB VRAM → `~2–4s`, `is_heavy=False`).
   - Added `buildSuspendToast()` / `buildRestoreToast()` so heavy games show longer, explicit toasts (*"⏳ Large Restore — RSDragonwilds: 4.5 GiB VRAM / 8.1 GiB — refilling GPU VRAM may take ~15–35s. Please wait, do not force-close."*) instead of generic short toasts.
2. **Live Cold-Boot Status Bridge for Steam Play Auto-Resume (`criu_session.py`, `sleepymachine_wrap.py`, `decky_plugin/main.py`):**
   - `_cold_resume_slot()` writes & updates `/tmp/sleepymachine-cold-<slot_id>.status.json` across `prepare → decompress → criu_restore → gpu_thaw`, surfaced in `dashboard["active_cold_resumes"]` (with dead-PID auto-pruning).
   - `SuspendedSessionStore` in `decky_plugin/src/steamPatches.tsx` monitors ALL warm & cold restores globally (even when QAM is closed and the user launched via Steam's Play button!), firing:
     - Immediate heavy-VRAM warning toast (`9.5s` duration, deduplicated with QAM clicks).
     - Mid-restore reassurance toast at `≥12s` elapsed (*"⏳ Still Restoring … — still working normally, hang tight!"*).
     - Completion toast with post-thaw VRAM flush hint for `≥2.5 GiB` VRAM titles.
3. **Decky QAM Live Progress & Upfront Badges (`decky_plugin/src/index.tsx`):**
   - Renders active Steam-Play cold-boot restores in the top **In Progress** `LiveProgressCard` banner and displays upfront `⏳ Large VRAM (4.5 GiB) • est. ~15–35s to restore` hints on heavy suspended game cards.
4. **Verification & Packaging:**
   - TypeScript check (`npm run typecheck`) + Rollup frontend bundle build (`npm run build`) clean.
   - Added `test_restore_duration_estimator_and_active_cold_status_discovery`; full test suite passed (**107 tests, OK**, 1 sandbox-only skip); rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 07:35 CST) — Fix Cold-Boot `BadCursor` Crash (Torchlight III), Evdev `(deleted)` Controller Loss (Pathogenic), & Concurrent Cold-Resume Lock Collision (RS:Dragonwilds)

### Root Causes Proven (from `SleepyMachine-Report-20261225-071838.txt`, Steam `controller.txt` / `gameprocess_log.txt`, & `journalctl -k`):
- **Major milestone verified:** `RS:Dragonwilds` (`1374490`, 4.5 GiB VRAM UE5 world) survived a full cold reboot cleanly (`529 + 870` dropped torn-frame query slots completed on GPU in 10.6s with immediate movement and much faster VRAM flush).
1. **Torchlight III (`1030210`) Crash on Post-Reboot Resume (`X Error: BadCursor`, `Major opcode 2 (X_ChangeWindowAttributes)`, `Resource 0x5400075`):**
   - `winex11.so` / `libXcursor` created cursor `0x5400075` on Boot 1 via `RENDER CreateCursor` / `CreateGlyphCursor`, which `X11ProtocolProxy.cold_reconnect_from_state()` does not replay (only core `op=93 CreateCursor` is replayed). When Torchlight III applied cursor `0x5400075` via `ChangeWindowAttributes` after thaw, Boot 2's Xwayland returned `BadCursor` and aborted the process.
2. **Pathogenic (`3808690`, Godot 4.7.2) Lost Controller Input After Reboot (`fd 8` Silently Restored as `/dev/null`):**
   - `journalctl -b -1 -k` proved that at the exact second Pathogenic suspended (`07:15:54`), stopping the Steam sentinel caused Steam Input to destroy `input37` (`Microsoft X-Box 360 pad 0`, `/dev/input/event22`) and immediately recreate `input38` at the same path.
   - `sqr_dev_plugin.c` dumped `readlink(/proc/self/fd/8)` verbatim as `"/dev/input/event22 (deleted)"` with empty hardware identity columns. On Boot 2 cold-boot resume (`07:17:34`), `rewrite_dev_meta_for_current_boot()` matched `/dev/input/event22` (`matched_same=1`) and took its fast-path `continue` without rewriting `sqr-dev-*.meta` — leaving `" (deleted)"` on disk so `sqr_dev_plugin.so` hit `ENOENT` and silently opened `/dev/null`! Because `read(/dev/null)` returns `0` (EOF, not `ENODEV`), Godot's `JoypadLinux` kept `/dev/input/event22` in `attached_devices` and ignored `udevadm trigger --action=add`.
3. **RS:Dragonwilds (`1374490`) Post-Reboot Restore Failure (`sk-inet.c:1059: Can't bind inet socket (id 1615): Address already in use`):**
   - `gameprocess_log.txt` proved that Steam Play launched cold-boot restore Attempt 1 (`07:17:51`, PID `4781`, 25s decompression of 8.09 GiB). At `07:18:20`, the user cancelled the Steam launch (`SIGTERM`, exit 143), leaving the detached systemd unit `4781` still mid-`criu restore` (`07:18:16`–`07:18:25`). When the user clicked Resume in Decky QAM 4 seconds later (`07:18:24`, PID `5033`), both restores collided on `DISPLAY=:90`, `127.0.0.1:45119`, `.cr.1.ghost`, and UDP port `50592` (`id 1615`).

### Fixes Implemented & Verified:
1. **Stale Cursor Sanitization in `X11ProtocolProxy` (`daemon/src/quick_resume_daemon/x11_protocol.py`):**
   - Persisted `self._recreated_cursors` (populated from replayed `op=93` cursors + newly created post-reconnect core/RENDER cursors).
   - Translated any un-recreated Boot-1 cursor XID to `0` (`None`) in `CreateWindow`, `ChangeWindowAttributes`, `GrabPointer`, `GrabButton`, `ChangeActivePointerGrab`, `XIGrabDevice`, and `XIPassiveGrabDevice`, and rewrote `FreeCursor`/`RecolorCursor`/`XFixesSetCursorName`/`XFixesChangeCursor`/`RENDER CreateAnimCursor` referencing stale cursors in-place to equal-length `NoOperation` (`op=127`) so sequence numbers stay exact and Xwayland never emits `BadCursor`.
2. **Strip ` (deleted)` Suffix in Both `sqr_dev_plugin.c` & `criu_session.py` (`vk_layer/src/sqr_dev_plugin.c`, `daemon/src/quick_resume_daemon/criu_session.py`):**
   - Added `strip_deleted_suffix()` in both `sqr_dump_file()` and `sqr_restore_file()` and rebuilt `vk_layer/build/criu_plugins/sqr_dev_plugin.so` inside `localhost/quick-resume-builder`.
   - Updated `rewrite_dev_meta_for_current_boot()` so even on `matched_same`, any `sqr-dev-*.meta` containing ` (deleted)` or missing 6-column identity metadata is rewritten cleanly with the live device path & hardware identity.
3. **Exclusive Per-Slot Cold-Resume Lock & Cancel Safety (`daemon/src/quick_resume_daemon/criu_session.py`, `scripts/sleepymachine_wrap.py`, `decky_plugin/main.py`):**
   - Added non-blocking `fcntl.flock` lock helpers (`acquire_cold_resume_lock`, `release_cold_resume_lock`, `is_cold_resume_in_progress`) at `/tmp/sleepymachine-cold-<slot_id>.lock`.
   - Enforced the lock in `_cold_resume_slot()`, coalesced concurrent Steam Play / Decky `COLD_RESUME` requests onto the active restore, and handled `SIGTERM` cancellation cleanly in `sleepymachine_wrap.py` (stopping the in-flight restore unit without discarding the NVMe snapshot).
4. **Verification & Packaging:**
   - Added 3 regression tests (`test_x11_protocol_proxy_sanitizes_unrecreated_cursors_after_cold_boot`, `test_cold_resume_slot_lock_prevents_concurrent_collision`, `test_dev_meta_strips_deleted_suffix_on_same_path_match_and_plugin_source`).
   - Full suite passed (**106 tests, OK**, 1 sandbox-only skip); rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 07:10 CST) — Fix Cold-Boot UE5 Occlusion Query Stall (`kMaxRecordedQueries` 512 Truncation + Adaptive Fast-Burst Unblock)

### Root Cause Proven (from `SleepyMachine-Report-20261225-070050.txt` + Live `gdb` Backtrace):
- **Major milestone verified:** Same-boot freeze + thaw inside a loaded `RS:Dragonwilds` single-player world (4.5 GiB VRAM / 8.0 GiB total state) worked immediately (`40–50 FPS`, full audio/controller), AND post-reboot cold-boot recovery restored the entire stack in **11.5s** (`decomp=5.37s, restore=3.54s, thaw=2.61s`, 21 X11 channels / 23 windows, PulseAudio live, Steam TCP_REPAIR 1/1, 2,340 Vulkan pipelines in 1.08s, 4.5 GiB VRAM zero-copy aliased).
- **Exact cause of post-reboot black screen (`RenderThread 0` spinning in `hook_vkGetQueryPoolResults`):**
  - On warm resume (`06:57:27`), the two dropped torn-frame occlusion command buffers had `418` and `372` queries (`< 512`), so all dropped queries completed cleanly on GPU.
  - On cold-boot resume (`06:59:44`), both dropped torn-frame occlusion command buffers hit the `WrappedCommandBuffer::kMaxRecordedQueries = 512` cap (`Completed 512 dropped torn-frame VkQueryPool slot(s) on GPU` × 2), silently truncating queries `#513+`.
  - `RenderThread 0` then polled ~80 truncated queries one-by-one; each hit `hook_vkGetQueryPoolResults`'s `400 ms` stranded-query timeout (`~32s`), causing the `30s` post-THAW grace window to expire at `07:00:14` while queries were still left — hanging `RenderThread 0` forever at 100% CPU. (Also `query_unblock_log_budget` was unsigned `uint32_t`, wrapping on `fetch_sub(1)`.)

### Fixes Implemented & Verified:
1. **Eliminate Torn-Frame Query Truncation (`vk_layer/include/handle_table.hpp`, `vk_layer/src/vram_eviction.cpp`):**
   - Raised `WrappedCommandBuffer::kMaxRecordedQueries` from `512` → `32768` (2× UE5's 16,384-slot occlusion query pool).
   - Replaced $O(N^2)$ nested deduplication in `complete_dropped_query_slots()` with an $O(N)$ `std::unordered_set<uint64_t>` so completing thousands of dropped torn-frame queries takes `< 0.5 ms`.
2. **Adaptive Fast-Burst Stranded Query Unblock (`vk_layer/include/layer_state.hpp`, `vk_layer/src/dispatch_hooks.cpp`):**
   - Lowered initial stranded-query timeout from `400 ms` → `150 ms`, dropped burst timeout to `10 ms` after any unblock within 2s (and extended the grace window by 5s per unblock), raised `query_not_ready_since` cap to `4096`, and changed `query_unblock_log_budget` to signed `int32_t`.
3. **Verification & Packaging:**
   - Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` cleanly in `localhost/quick-resume-builder`.
   - Added regression test `test_vk_layer_query_pool_cap_and_adaptive_burst_unblock`; full suite passed (**103 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 06:28 CST) — Fix CRIU Ghost Regfile `EEXIST` (`files-reg.c:467`) on Fossilize Shader Cache Restore

### Root Cause Proven (from `SleepyMachine-Report-20261225-061905.txt` + Live CRIU 4.2.1 Repro):
- **Milestone verified:** Both Gaming Mode fixes from `1bf98fe` worked cleanly (`STEAM_GAME=1374490` tagged automatically, `MIT-SHM` hidden cleanly); first suspend + resume succeeded in 4.3s at 60 FPS, and second suspend inside a loaded `RS:Dragonwilds` single-player world (4.4 GiB VRAM / 8.0 GiB total state) froze & dumped cleanly in 7.45s (compressed `7.99 → 3.14 GiB` at `1473 MB/s`).
- **Restore failure (`criu/files-reg.c:467: Can't create ghost regfile: File exists`):**
  - Steam's Fossilize shader cache unlinked `steamapprun_pipeline_cache.8501efbf47cc3e0b.1.foz` while `RS:Dragonwilds` held an open handle, so CRIU dumped it as ghost remap `0x70a -> 0x1`.
  - Live CRIU 4.2.1 testing proved that `files-reg.c:467` (`open(..., O_CREAT | O_EXCL)`) succeeds when the original `.foz` path exists, and fails with `EEXIST` specifically when a stale `<orig_path>.cr.<hex_remap_id>.ghost` file already exists on persistent NVMe (left behind by an earlier crashed/killed `criu restore`).

### Fixes Implemented & Verified:
1. **Zero-Dependency Pre- & Post-Restore Ghost Remap Hygiene (`scripts/sqr_criu_helper.py`, `daemon/src/quick_resume_daemon/criu_session.py`):**
   - Added pure-stdlib CRIU v1.0/v1.1 protobuf parsers (`_read_criu_pb_entries`, `_parse_pb_fields`, `_collect_ghost_remap_paths`) reading `remap-fpath.img` + `files.img` (and legacy `reg-files.img`).
   - Added `_prepare_ghost_remap_paths()` before `criu restore`: unlinks any stale `<orig_path>.cr.<hex>.ghost` files blocking `O_CREAT | O_EXCL`, and recreates any deleted ghost parent directories (inheriting ancestor ownership) so rotated Fossilize buckets or cleared `/tmp` subdirs never cause `ENOENT`.
   - Added `_cleanup_ghost_remap_paths()` on failed/killed `criu restore` so crashed restores never poison persistent NVMe with leftover `.cr.*.ghost` files, and surfaced `ghost_prep` counts in session logs.
2. **Verification:**
   - Live-verified against real CRIU 4.2.1 via `sqr_criu_helper.sh` for BOTH Case 1 (pre-existing stale `.cr.1.ghost` → `removed_stale=1`, restore `ok=True`) and Case 2 (deleted parent directory → `created_dirs=1`, restore `ok=True`).
   - Added regression test `test_criu_helper_ghost_remap_prep_clears_stale_ghost_and_recreates_missing_parent`; full suite passed (**102 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 06:10 CST) — Fix Gamescope `STEAM_GAME` Focus Tagging, Hide `MIT-SHM` Across `CLONE_NEWIPC`, Wait on Lingering `wineserver`, & Fix `terminate()` Log-Save Race

### Root Causes Proven (from `SleepyMachine-Report-20261225-054905.txt`, `055246.txt`, & `/tmp/sleepymachine-sess-*/game.log`):
- **Milestone verified:** Stripping `gameoverlayrenderer.so` completely eliminated the `RS:Dragonwilds` AB-BA X11 startup deadlock — both `05:46:37` and `05:51:45` booted in ~2s and ran smoothly at `60.2–60.3 fps` with full audio (`pulse=+1.58 MB/2s`).
1. **Stuck on Steam Loading Spinner in Gaming Mode while Game Audio Played in Background:**
   - Disassembly of `gameoverlayrenderer.so` (`XCreateWindow`) + `winex11.so` confirmed that `winex11.so` never sets the `STEAM_GAME` X11 property; only `gameoverlayrenderer.so`'s `XCreateWindow` hook stamps `STEAM_GAME = CARDINAL(app_id)`.
   - Gamescope keeps the Steam loading spinner on top until a top-level X11 window advertises `STEAM_GAME = CARDINAL(app_id)`.
2. **Repeatable `t=+4s` Crash on Reboot/Relaunch (`X Error of failed request: BadValue, Major opcode 130 (MIT-SHM), Minor opcode 3 (X_ShmPutImage), Value 0x300`):**
   - Found verbatim in `/tmp/sleepymachine-sess-1374490-3792/game.log` and `4999/game.log`.
   - Because CRIU games run inside `CLONE_NEWIPC`, `shmget()` allocates low SysV `shmid`s in the child IPC namespace while Xwayland resolves `X_ShmAttach(shmid)` in the host IPC namespace. Whenever a smaller host SHM segment shares that `shmid` (common right after boot/relaunch), `X_ShmAttach` silently attaches the wrong host segment and `X_ShmPutImage` aborts the game with `BadValue (0x300)`.
   - Additionally, Steam's pre-launch Proton helper (`ntsync: up and running.`) lingered for 3s right before `sleepymachine-wrap` launched with `PROTON_NO_NTSYNC=1`.
3. **Missing `session-*-game.log` & Leaked `/tmp/sleepymachine-sess-*` on Early Exit:**
   - `CriuSessionServer._status_payload()` (on a daemon worker thread) and `serve_forever()` (on the main thread) raced into `CriuGameSession.terminate()`: the main thread saw `state == "CLOSED"` immediately and exited the process while the worker thread was still finishing `_stop_live_monitor()` before copying `game.log` and removing `session_dir`.

### Fixes Implemented & Verified:
1. **Out-of-Band `STEAM_GAME = CARDINAL(app_id)` Tagging (`x11_window.py`, `x11_protocol.py`, `wayland_proxy.py`, `criu_session.py`):**
   - Added `tag_windows_steam_game()` and optional `app_id` stamping inside `show_windows()` BEFORE `XMapRaised`.
   - Added `X11ProtocolProxy.set_window_callback()` firing outside `self._lock` on top-level non-InputOnly `CreateWindow`/`MapWindow`/`MapSubwindows`, plus `steam_game_id` property replay inside `cold_reconnect_from_state()`.
   - Wired a non-blocking `SteamGameTag` worker + `_live_monitor_loop` catch-all in `CriuGameSession` so Gamescope immediately switches focus on launch, warm resume, and cold-boot resume with zero `gameoverlayrenderer.so` preload.
2. **Mask `MIT-SHM` in `X11ProtocolProxy` (`x11_protocol.py`):**
   - Masked `QueryExtension("MIT-SHM")` replies as `present=0` (overridable via `SQR_KEEP_MIT_SHM=1`) in both observation mode (preserving split/coalesced Unix stream framing) and cold-boot translating mode, cleanly eliminating cross-`CLONE_NEWIPC` `X_ShmPutImage` `BadValue` crashes with zero Vulkan/DXVK/VKD3D performance impact.
3. **Lingering Host `wineserver` Wait + Serialized `terminate()` Log Saving (`criu_session.py`, `session_server.py`):**
   - Added `_wait_for_lingering_host_wineserver()` (up to 5s, ~1ms no-op when none exists) before Proton launches.
   - Serialized `CriuGameSession.terminate()` with `_terminate_lock`, replaced `shutil.copy2` with isolated `shutil.copyfile` calls (saving persistent `session-*-game.log` first), surfaced fatal `game.log` error lines into the session log, and made `CriuSessionServer.serve_forever()` wait for in-flight `terminate()` completion before exiting.
4. **Verification:**
   - Live-verified against the real Xwayland server (`MIT-SHM=0`, `DRI3=1`, `STEAM_GAME(CARDINAL)=[1374490]` automatically stamped on `XCreateSimpleWindow`).
   - Added regression tests `test_x11_proxy_hides_mit_shm_and_tags_steam_game_windows` and `test_terminate_serializes_concurrent_callers_and_saves_game_log_independently`; full suite passed (**101 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-25 05:38 CST) — Fix 2nd Post-Reboot CRIU `SIGSEGV` (PID 13 Keepalive Handoff), Strip `gameoverlayrenderer.so` Preload, & Add `XLockDisplay` Ring Buffer

### Root Causes Proven (from `SleepyMachine-Report-20261225-050415.txt` + CRIU logs):
- **Milestone verified:** `RS:Dragonwilds` (`1374490`) suspended & resumed twice in Gaming Mode AND survived a full system reboot (`RESUME COMPLETE: total=4317ms 1st_frame=4490ms`, running at `59.7 fps`).
1. **2nd Post-Reboot Resume Freeze (`2: Error (criu/cr-restore.c:1269): 13 killed by signal 11: Segmentation fault`):**
   - After a cold-boot resume (`05:02:09`), the 3 unproxied D-Bus sockets from Boot 1 are kept alive as unnamed `socketpair(AF_UNIX, SOCK_STREAM)` peers in `GameProxyBundle._held_idle_peers` (`ino 66625 <-> peer 66626, name 0 bytes`).
   - On the **2nd suspend after reboot** (`05:02:18`), `get_all_proxied_client_inodes()` only scanned `self.proxies` (`x11` + `pulse`), omitting `_held_idle_peers` (`unproxied=3`), so `66625` was dumped as external (`peer 66626, name 0 bytes`) but excluded from `self.dumped_inodes` and `self.dumped_keepalive_inodes`.
   - On the **2nd warm resume** (`05:02:35`), `prepare_restore_inherit_fds()` did not pass `--inherit-fd` for `66625`, causing CRIU to crash (`SIGSEGV`) in `unix: Connect 66625 to 66626` on PID 13 (`winedevice.exe`).
2. **Gaming Mode Startup Deadlock (`RS:Dragonwilds`, `05:02:50` & `05:03:45`):**
   - New `LIVE STALL X11 LOCK` dump proved an exact AB-BA deadlock: Thread 1 (`LWP 103/113`) held `gdi_display->lock` (`SQR_LOCK_LEVEL=1`, `SQR_LOCK_THREAD=Thread 1`, `SQR_ERR_LOCKED=0`) while waiting for `win_data_mutex` (owned by Thread 30 `LWP 153/154`), while Thread 30 held `win_data_mutex` waiting for `gdi_display->lock`.
   - `LIVE STALL LAUNCH ENV` + `key_maps` also showed Steam's `gameoverlayrenderer.so` remained in `LD_PRELOAD` despite `DISABLE_VK_LAYER_VALVE_steam_overlay_1=1`, injecting `libGLX_mesa.so.0` + `libX11.so.6` and X11 hooks (`XOpenDisplay`/`XCreateWindow`/`XNextEvent`/`XSetErrorHandler`) into every Wine process including `wineserver` and `services.exe`.

### Fixes Implemented & Verified:
1. **Post-Reboot Multi-Cycle Keepalive Handoff (`wayland_proxy.py`, `criu_session.py`):**
   - Added `GameProxyBundle.get_held_idle_client_inodes()` (using `NETLINK_SOCK_DIAG` `peer_map`) to resolve client-side inodes for all live sockets in `_held_idle_peers`.
   - Merged `held_idle_inodes` into `proxied_inodes` and `dumped_keepalive_inodes` on every suspend, closed stale `_held_idle_peers` cleanly when creating fresh keepalive pairs on restore, and passed `keepalive_inodes=self.dumped_keepalive_inodes` unconditionally on both warm and cold resumes.
2. **Strip `gameoverlayrenderer.so` from `LD_PRELOAD` (`criu_session.py`):**
   - Stripped `gameoverlayrenderer.so` entries from `LD_PRELOAD` (overridable with `SQR_KEEP_STEAM_OVERLAY_PRELOAD=1`) before prepending `libsqr_steam_shim.so`, keeping `wineserver`/Wine processes clean of Steam's GLX/X11 preload hooks.
3. **Zero-Overhead `XLockDisplay`/`XUnlockDisplay` Ring Buffer (`vk_layer/src/steam_ipc_shim.c`, `scripts/sqr_criu_helper.py`):**
   - Added a 32-entry in-RAM ring buffer (`sqr_xlock_ring` + `sqr_xlock_seq`) transparently wrapping `XLockDisplay`/`XUnlockDisplay` in `libsqr_steam_shim.so`, and updated `diag --bt` to dump `dpy->request`/`last_request_read`/`in_ifevent`/`ifevent_thread`/`error_threads` plus the decoded `SQR_XLOCK[...]` ring via atomic `x/128gx &sqr_xlock_ring`.
   - Rebuilt `vk_layer/build/libsqr_steam_shim.so` in `localhost/quick-resume-builder`.
4. **Verification:**
   - Live-verified against `RS:Dragonwilds` (`GDB_STDERR: None`, `gameoverlayrenderer.so` absent from `key_maps`, all `SQR_DPY_STATE` and `SQR_XLOCK[...]` entries cleanly decoded).
   - Added regression test `test_post_reboot_second_cycle_keepalive_handoff_and_overlay_preload_strip`; full suite passed (**99 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-24 20:18 CST) — Deep X11 Lock-Owner, Thread Table, Lib Maps & Gaming Mode Env Diagnostics (`RS:Dragonwilds` Startup Deadlock)

### Root Cause Narrowed (from `SleepyMachine-Report-20261224-193651.txt` + `libX11.so.6` / `winex11.so` Disassembly):
- **Confirmed exact Gaming Mode deadlock in `RS:Dragonwilds` (`1374490`):**
  - Main thread (`LWP 116`): `NtUserCreateWindowEx` → `get_window_surface` → `X11DRV_WindowPosChanging` → blocked in `pthread_mutex_lock(&win_data_mutex)`.
  - Worker thread (`LWP 154`): `NtUserPeekMessage` → `X11DRV_GetWindowStateUpdates` (holding `win_data_mutex`) → `XFindContext(gdi_display)` → `_XLockDisplay` → `_XDisplayLockWait` → blocked in `pthread_cond_wait` waiting for `gdi_display->lock->locking_level == 0`.
  - All 17 X11 proxy channels were completely idle (`q_c2u=0, q_u2c=0, trans=false`), ruling out the X11 proxy itself; 9/9 local launches (Desktop `:0`, headless `gamescope`, and `sleepymachine-wrap` + `systemd-run --user`) booted cleanly in ~4s, proving the trigger is Gaming Mode-specific (env var, injected library, or lock-holder thread).
  - The prior report missed `LIVE STALL TREE` and `LIVE STALL SIBLING DIAG` because `_snapshot_tree_processes()` aborted each process row when `/proc/<p>/syscall` raised `PermissionError`, and `LIVE STALL LAUNCH ENV` only logged 11 fixed keys.

### Diagnostic Upgrade Implemented & Live-Verified:
1. **`scripts/sqr_criu_helper.py` (`_cmd_diag --bt`):**
   - Evaluates live `gdb` lock-state expressions before `thread apply all bt 16`: `gdi_display`, `gdi_display->lock`, `locking_level` (`+0x34`), `locking_thread` (`+0x38`), `lock->mutex.__owner`, `win_data_mutex` (`__lock`/`__count`/`__owner`), `error_mutex.__owner`, `err_locked_display`, `err_callback`, and `err_callback_display`.
   - Captures `info threads` (`pthread_t` ↔ `LWP` ↔ thread name) and filtered `/proc/<pid>/maps` (`key_maps`) covering X11/Vulkan/overlay/Proton/MangoHud/Gamescope/SteamRT `.so` libraries.
2. **`daemon/src/quick_resume_daemon/criu_session.py`:**
   - Isolated `/proc/<p>/wchan` and `/proc/<p>/syscall` reads inside `_snapshot_tree_processes()` so `PermissionError` on `/proc/<p>/syscall` never drops process rows — restoring `LIVE STALL TREE` and `LIVE STALL SIBLING DIAG` (`wineserver`/`explorer.exe`/`xalia.exe`).
   - Added `build_sanitized_launch_env_summary(env)` to capture all non-secret X11/Vulkan/Proton/Wine/MangoHud/Gamescope/LD_*/Steam env vars while redacting tokens/secrets/cookies/keys.
   - Emits `LIVE STALL X11 LOCK (PID ...)` on its own dedicated non-truncated log line (`[:16000]`) and raised `LIVE STALL LAUNCH ENV` (`[:8000]`) and `LIVE STALL DIAG` (`[:32000]`) caps.
3. **Verification:**
   - **Live-verified** `diag --bt` and `_snapshot_tree_processes()` against a live `RS:Dragonwilds` launch (`TREE COUNT: 15`, `GDB_STDERR: None`, clean resolution of all `SQR_GDI_*`/`SQR_LOCK_*`/`SQR_WIN_DATA_*`/`SQR_ERR_*` fields, `gdb_threads`, and `key_maps`).
   - Added regression test `test_x11_lock_diag_tree_permission_resilience_and_env_redaction`; full test suite passed (**98 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-24 15:50 CST) — Fix Thumbnail `SIGSEGV` Crash on DS:A/Torchlight III & Stranded Post-Thaw `VkQueryPool` Black Screen on Aero GPX

### Root Causes Proven (from persistent logs + `coredumpctl` + live `gdb` stall backtrace):
- **Milestone verified from `ae73215`:** TurretGirls (`3029750`) cold-boot resumed cleanly after full reboot (`time_offset_ms=1407254`, `deferred_map=1`, `pulse=(+398444/+28342B)` at 140 FPS) with **working audio AND left-joystick menu navigation**!
1. **DS:A (`4570720`) & Torchlight III (`1030210`) Suspend Crash (`Empty response from SleepyMachine session` -> `SIGSEGV` in `python3.14`):**
   - `coredumpctl` + `journalctl` proved `sleepymachine-4570720-*.service` died with `status=11/SEGV` milliseconds after `Detected 1 X11 window(s)` (inside `capture_window_thumbnail()`).
   - **Exact bug in `x11_window.py`:** `_XImage._fields_` declared `("data", ctypes.c_char_p)` instead of `ctypes.c_void_p`! Reading `img.data` caused Python `ctypes` to `strlen()` raw BGRA pixel memory up to the first `0x00` byte (returning a 0–3 byte Python `bytes` object on dark/black pixels), and `ctypes.string_at(img.data, total_bytes)` then read 15–33 MiB past the end of that tiny Python heap buffer -> instant `SIGSEGV`! Additionally, `lib.XDestroyImage = None` clobbered libX11's exported `XDestroyImage` symbol (leaking 15–33 MiB per capture), and a duplicate copy of `capture_window_thumbnail()` existed at the bottom of the file.
2. **Aero GPX (`2160360`) Cold-Boot Black Screen & Looped Audio (`0 FPS`, `RenderThread 1` 100% CPU Spin):**
   - Live `gdb` stall backtrace proved all 4 DXVK worker threads were idle while UE4's `RenderThread 1` spun forever inside `vkGetQueryPoolResults(queryPool, firstQuery=114, queryCount=1, dataSize=88, stride=88, flags=1)` (`VK_QUERY_TYPE_PIPELINE_STATISTICS`).
   - **Exact cause:** `THAW` initialized all 17,408 `VkQueryPool` slots (`15:37:57.059`), then 4 ms later (`15:37:57.063`) `hook_vkQueueSubmit2` detected a torn frame (`1/3 stale pre-freeze CBs`) and dropped 4 submits — dropping the `vkCmdEndQuery(114)` for a query slot already reset to unavailable, permanently stranding slot `114` at `VK_NOT_READY` and freezing `RenderThread 1` -> `GameThread` (while PulseAudio continued streaming at full rate `+789 KB/+28 KB`, producing frozen/looping audio).

### Fixes Implemented & Verified:
1. **Fixed `x11_window.py` `_XImage.data` `SIGSEGV` & Memory Leak:**
   - Changed `_XImage.data` from `ctypes.c_char_p` to `ctypes.c_void_p` with `bpl`/`total_bytes` validation and `ctypes.string_at(int(img.data), total_bytes)`.
   - Resolved real `XDestroyImage` cleanly without clobbering `lib.XDestroyImage = None`, and removed the duplicate copy of `capture_window_thumbnail()` / `_encode_rgb_png()` at the bottom of `x11_window.py`.
2. **Two-Layer Post-Thaw Stranded `VkQueryPool` Protection (`vk_layer`):**
   - **Layer 1 (Exact GPU Completion on Dropped Torn-Frame CBs):** Added `hook_vkCmdEndQuery`, `hook_vkCmdWriteTimestamp`, and `hook_vkCmdWriteTimestamp2` to record `(app_pool, query)` on each `WrappedCommandBuffer`. Whenever `hook_vkQueueSubmit` / `hook_vkQueueSubmit2` drops a torn-frame batch, `complete_dropped_query_slots()` immediately resets & completes ONLY those exact dropped query slots on the GPU without clobbering any other in-flight frame.
   - **Layer 2 (Post-Thaw Stranded-Query Watchdog in `hook_vkGetQueryPoolResults`):** Zero overhead outside the 30s post-THAW window; inside the 30s window, any `VK_QUERY_RESULT_WAIT_BIT` or repeated `VK_NOT_READY` poll on the same `(queryPool, firstQuery)` that stalls for `>= 400 ms` cleanly synthesizes zeroed available results (setting availability=1 when `VK_QUERY_RESULT_WITH_AVAILABILITY_BIT` is requested) and returns `VK_SUCCESS`, guaranteeing no engine can ever deadlock `RenderThread` on a stranded query.
   - Rebuilt `libVkLayer_STEAM_QUICK_RESUME.so` and `criu_plugins/sqr_dev_plugin.so` inside `localhost/quick-resume-builder`.
3. **Verification:**
   - Added 2 regression tests in `tests/test_cold_boot_reboot_recovery.py`; full suite passed (**90 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-24 15:30 CST) — Fix Cold-Boot PulseAudio Paused-Reply Crackling & X11 Monotonic `Time` / Focus Rejection (`UnityEngine.InputSystem`)

### Root Causes Proven (from `SleepyMachine-Report-20261224-150819.txt` + Proton 11.0 `winepulse.so` / `winex11.so` disassembly):
- **Milestone verified in `150819`:** Zero freeze / zero stall on TurretGirls after a full system reboot (`2.27s` cold-boot resume -> rock-solid 146–147 FPS continuously, plus second suspend/resume at 145 FPS; zero Decky/SteamOS UI crashes; `Player.log` confirmed `Joystick reconnected ("Controller (XBOX 360 For Windows)")`).
1. **TurretGirls Cold-Boot Audio Crackling (`pulse=(+387980/+7560B)` vs Boot 1 `+400576/+28223B`):**
   - Disassembly of Proton 11.0 `winepulse.so` (`pa_streams_timer_cb` + `pulse_update_timing_cb`) proved `pa_streams_timer_cb` gates `pa_stream_update_timing_info()` on `stream->timing_update_in_progress` (`0x1f8(%r15)`).
   - During `suspend_to_disk()`, `pause_for_checkpoint()` drained an in-flight `GET_PLAYBACK_LATENCY (tag = T)` to Boot 1's `pipewire-pulse`. Boot 1 immediately replied `PA_COMMAND_REPLY (tag = T)` while `self._paused == True`, which popped `tag = T` from `proto.pending_inflight` and buffered the reply in `ch.buffered_from_upstream` (never delivered to the frozen game and never exported by `export_state()`).
   - On cold-boot resume, Boot 2 neither delivered nor re-issued `tag = T` -> `timing_update_in_progress` stayed `1` forever -> `pulse_write_index_catchup()` stopped advancing -> crackling audio only.
2. **TurretGirls Cold-Boot Left-Stick VirtualMouse Cursor Frozen (`winex11.so` `window_should_take_focus()` + pre-THAW `MapWindow`):**
   - TurretGirls uses `UnityEngine.InputSystem` (`VirtualMouseInput` + `<Gamepad>/leftStick`), which disables non-background gamepads whenever `Application.isFocused == false` (explaining why UE5 DS:A & SDL2 Stardew Valley still worked while TurretGirls ignored `<Gamepad>/leftStick` despite logging `Joystick reconnected`).
   - **Cause A (X11 Server `Time` Reset Across Reboot):** Disassembly of Proton 11.0 `winex11.so` (`window_should_take_focus` + `set_input_focus.part.0`) proved Wine stores Boot 1's Xwayland `Time` (ms) in `focus_time_prop` and rejects `WM_TAKE_FOCUS` whenever unsigned `focus_time_prop >= new_timestamp`. After reboot, fresh Xwayland `Time` resets near `0` (~25s vs Boot 1's ~1500s), so Wine rejected every Boot 2 `WM_TAKE_FOCUS`, while Boot 2's Xwayland silently rejected Wine's `XSetInputFocus` carrying Boot 1's higher timestamp!
   - **Cause B (Pre-Mapping Hidden Top-Level Windows Before `criu restore`):** `hide_windows()` bypassed `X11ProtocolProxy`, leaving `wst.mapped == True`. `cold_reconnect_from_state()` immediately called `MapWindow` before `criu restore` and discarded the initial `MapNotify`/`WM_TAKE_FOCUS`/`FocusIn` during Phase 3 sync, making post-THAW `show_windows()` (`XMapRaised` + `XSetInputFocus`) a silent no-op and leaving `last_frame_thumb.png` blank (728 B).
3. **Pre-Disconnect Input Device Identity Loss & Dead Duplicate Block (`criu_session.py`):**
   - `steam_proxy.pause_and_disconnect_steam()` caused Steam to tear down its virtual Xbox 360 `/dev/input/event*` node *before* post-dump `capture_dev_meta_identities()` ran, causing `Cold-boot input device remap` to miss vanished virtual controllers.

### Fixes Implemented & Verified:
1. **PulseAudio Paused-Reply Preservation (`pulse_protocol.py`):**
   - Tracked `paused_inflight` (for `GET_PLAYBACK_LATENCY`/`GET_RECORD_LATENCY` replies arriving while `_paused == True`) and `paused_u2c_replies` (for all other replies arriving while `_paused == True`), cleared cleanly on `resume_after_restore()`.
   - Exported paused latency tags into `pending_inflight` so Boot 2 re-issues them fresh against Boot 2's `pipewire-pulse` stream with exact `sym_bias` and exact original client `tag`, and re-queued non-latency `buffered_u2c_replies` directly into Boot 2's `buffered_from_upstream`.
2. **X11 Monotonic `Time` Bridge, Deferred Top-Level Mapping, & Paused-Reply Preservation (`x11_protocol.py`, `wayland_proxy.py`, `x11_window.py`, `criu_session.py`):**
   - Observed `last_server_time` across X11 core/PropertyNotify/Selection/WM_TAKE_FOCUS/XI2 events and timestamped client requests; during `cold_reconnect_from_state()`, probed Boot 2's live Xwayland `CurrentTime` via a zero-timeout ICCCM `ChangeProperty(Append)` -> `PropertyNotify` roundtrip and applied a monotonic `_time_offset` bidirectionally (`map_time_s2c` shifting Boot 2 events strictly above Boot 1's `focus_time_prop`; `map_time_c2s` mapping Wine's `SetInputFocus`/`GrabPointer`/`GrabKeyboard`/`XIGrabDevice` timestamps back to Boot 2 server time with safe future-clamp to `CurrentTime`).
   - Added `defer_map_windows` to `cold_reconnect_from_state()` so withdrawn top-level game windows stay unmapped until `show_windows()` runs *after* `THAW` — delivering fresh live `MapNotify` + `WM_TAKE_FOCUS` + `FocusIn` when the game is awake.
   - Updated `show_windows()` to send `_NET_ACTIVE_WINDOW` and `XSetInputFocus` strictly to the primary (largest) game window so auxiliary Wine windows never steal focus.
   - Preserved any X11 Reply/Error arriving while `_paused == True` across cold boot (`buffered_u2c_replies`).
3. **Pre-Disconnect Input Identity Snapshot (`criu_session.py`):**
   - Captured live sysfs identities for open char devices *before* `steam_proxy.pause_and_disconnect_steam()` and passed them as `pre_identities` fallback to `capture_dev_meta_identities()` (plus sentinel entries for vanished `/dev/hidraw*` / `/dev/input/event*` nodes so Boot 2 always redirects stale fds to `/dev/null`). Removed dead duplicate `rewrite_dev_meta_for_current_boot` block inside `suspend_to_disk()`.
4. **Verification:**
   - Added 3 regression unit tests in `tests/test_cold_boot_reboot_recovery.py`; full suite passed (**88 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-24 09:00 CST) — Fix Cold-Boot PulseAudio In-Flight Latency Hang, Proton OpenAL/SDL2 Audio Poisoning, Cross-Reboot Gamepad Discovery, & `scout-on-soldier` Unwrap

### Root Causes Diagnosed (from `SleepyMachine-Report-20261217-125531.txt` + persistent logs):
- **Milestone verified from previous build (`12ddb40`):** DragonSword: Awakening (6.6 GiB UE5/VKD3D-Proton) resumed cleanly after a **full system reboot** in 9.7s at 65–75 FPS **with working audio AND controller**; TurretGirls and Stardew Valley both resumed without crashing.
1. **TurretGirls (`3029750`) No Audio & Post-Resume Stall After Cold Boot (`pulse_protocol.py`):**
   - Logs proved Boot 1 TurretGirls had `pulse=(+398,728 / +28,263 B)` (`GET_PLAYBACK_LATENCY` polling every 10ms) whereas Boot 2 TurretGirls dropped to `pulse=(+390,360 / +7,520 B)` (`7,520 = 188 * 40 B` = ONLY `PA_COMMAND_REQUEST`, zero `GET_PLAYBACK_LATENCY` requests/replies; meanwhile DS:A kept `u2c=+28,366 B` and played audio cleanly).
   - **Cause A:** When `criu dump` froze TurretGirls while a `GET_PLAYBACK_LATENCY` request was in-flight, `PulseProtocolProxy` did not save/replay `pending_inflight` requests on cold boot — leaving `libpulse` waiting forever on the orphaned tag and freezing `winepulse.drv` / FMOD timing.
   - **Cause B:** Asymmetric `latency_bias` (`w_bias = last_write_index + pcm_bytes_since_latency > r_bias = last_read_index`) permanently inflated `write_index - read_index` (phantom buffer fill) after cold boot.
2. **Stardew Valley (`413150`) Zero Audio on Proton 11.0 (`criu_session.py`) + Native `scout-on-soldier` Crash (`sleepymachine_wrap.py`):**
   - `CriuGameSession.launch()` set `ALSOFT_DRIVERS=pulse` and `SDL_AUDIODRIVER=pulseaudio` unconditionally — even for Proton/Wine launches! Windows `soft_oal.dll` (Stardew Valley) and Windows `SDL2.dll` only recognize Windows backends (`wasapi`/`dsound`/`winmm`, which `winepulse.drv` already routes through `PULSE_SERVER`), so setting Linux-only driver names killed audio completely (`pulse=(+0/+0B)`, zero `mmdevapi`/`winepulse` load).
   - `_unwrap_for_criu()` did not strip `scout-on-soldier-entry-point-v2`, leaving Steam Linux Runtime's `bwrap` container inside the isolated PID namespace on native Linux launches.
3. **TurretGirls (`3029750`) Lost Controller Across Reboot (`criu_session.py`, `sqr_criu_helper.py`, `sqr_dev_plugin.c`):**
   - TurretGirls uses `Windows.Gaming.Input` (`winebus.sys` -> `udev_monitor` + `inotify`). `Player-prev.log` showed `Joystick disconnected ("Controller (XBOX 360 For Windows)")` on suspend, while Boot 2's `Player.log` never saw `Joystick reconnected`: `sqr-dev-*.meta` saved only raw numeric paths (`/dev/hidraw*`, `/dev/input/event*`) that shift across reboots, and Steam Input's virtual Xbox 360 controller was created before `criu restore` finished so `winebus.sys` missed the `udev` `add` event.
4. **Stall Diagnostic `gdb` Capture Failed (`sqr_criu_helper.py`):**
   - `_cmd_diag()` passed invalid `--fork` to `nsenter` (`nsenter` forks by default with `--pid=`).

### Fixes Implemented & Verified:
1. **PulseAudio In-Flight Replay & Symmetric Latency Bias (`pulse_protocol.py`):**
   - Tracked all in-flight client control requests (`pending_inflight: tag -> (cmd, payload)`), exported them in `export_state()`, and re-issued them (translated to new channel/stream IDs, preserving exact original client tags) during `cold_reconnect_from_state()` so `libpulse`/`winepulse` never stalls on an orphaned tag.
   - Switched to symmetric `sym_bias = max(last_write_index + pcm_bytes_since_latency, last_read_index)` for both `write_index` and `read_index` so both remain strictly monotonic while `write_index - read_index` matches exact true new-stream buffer fill.
2. **Proton Audio Env Guard & Native `scout-on-soldier` Unwrap (`criu_session.py`, `sleepymachine_wrap.py`):**
   - Restricted `ALSOFT_DRIVERS=pulse` and `SDL_AUDIODRIVER=pulseaudio` strictly to native Linux games (`not detected_proton`) and stripped them if inherited on Proton launches.
   - Extended `_unwrap_for_criu()` to strip `*-entry-point*` (including `scout-on-soldier-entry-point-v2`) and `pressure-vessel-wrap`.
3. **Cross-Reboot Hardware-Identity Input Remapping & Post-Thaw Gamepad `udev` Re-Trigger (`criu_session.py`, `sqr_criu_helper.py`, `sqr_dev_plugin.c`):**
   - Added `capture_dev_meta_identities()` (post-dump) and `rewrite_dev_meta_for_current_boot()` (pre-restore on cold boot) to remap `sqr-dev-*.meta` `/dev/hidraw*` and `/dev/input/event*` nodes by sysfs hardware identity (`HID_ID`/`HID_NAME`/`HID_PHYS` and `bustype:vendor:product`/`name`/`phys`), redirecting vanished devices to `/dev/null` rather than binding unrelated mouse/keyboard nodes. Also upgraded `sqr_dev_plugin.c` with native C hardware-identity matching.
   - Added `sqr_criu_helper.py trigger-input` (`udevadm trigger --action=add` scoped strictly to `ID_INPUT_JOYSTICK=1` and gamepad `hidraw` devices — never mice/keyboards), invoked asynchronously right after `THAW` + `show_windows()` (and again at +1.2s on cold boot) so `winebus.sys` immediately reconnects Steam Virtual Gamepad & physical controllers.
4. **Fixed `nsenter` Diagnostic Invocation (`sqr_criu_helper.py`):**
   - Removed invalid `--fork` from `nsenter` in `_cmd_diag()` so gdb backtraces work cleanly if a stall ever occurs.
5. **Pre-Release Code Audit Fixes & Optimizations (`x11_protocol.py`, `steam_ipc_proxy.py`, `pulse_protocol.py`, `decky_plugin/main.py`, `session_server.py`, `sleepymachine_wrap.py`):**
   - **X11 Root-Window Input & Cursor Fixes (`x11_protocol.py`):** Recorded and replayed root-window `XISelectEvents` (`XI_RawMotion`/`XI_RawButtonPress`/`XI_RawKeyPress`), `RRSelectInput`, and core `ChangeWindowAttributes(CWEventMask)` onto `new_root_window` across cold boot (preserving Wine/SDL2 raw mouse input after reboot); added `recreated_cursors` guard so un-recreated `CreateGlyphCursor` (`op=94`) XIDs never cause `BadCursor`; extended XI2 event XID translation to touch events (`18..20`).
   - **SteamIpcProxy Hardening (`steam_ipc_proxy.py`):** Enabled `TCP_NODELAY` on repaired & reconnected sockets (eliminating 40ms Nagle stalls after resume), bounded `sendall()` with a 2s timeout + `finally: setblocking(False)`, and added 3-attempt reconnect retries (250ms backoff) on cold boot.
   - **PulseProtocolProxy Polish (`pulse_protocol.py`):** Reset `pcm_bytes_since_latency` on `PA_COMMAND_FLUSH_PLAYBACK_STREAM`, excluded fire-and-forget `PA_COMMAND_EXIT` from `pending_inflight`, and capped `pending_inflight` at 64 entries.
   - **Decky QAM Polling Optimization (`decky_plugin/main.py`):** Added TTL caches for `check_criu_helper_auth()` (30s ok / 5s fail), `get_power_hook_status()` (30s), and PNG thumbnails (by `mtime_ns`/`size`), eliminating 5+ subprocess spawns (`sudo` PAM spam & `systemctl --user`) and disk re-reads on every 2s QAM poll.
   - **Session Shutdown & Cold-Boot Env (`session_server.py`, `sleepymachine_wrap.py`):** Drained active RPC worker threads briefly on `serve_forever()` exit so `TERMINATE`/`DISCARD` replies don't drop; forwarded `HOME`, `DBUS_SESSION_BUS_ADDRESS`, and `PULSE_SERVER` into `systemd-run --user` on cold-boot auto-resume.
6. **Verification:**
   - Added 7 regression tests in `tests/test_cold_boot_reboot_recovery.py`; full suite passed (**85 tests, OK**, 1 sandbox-only skip).
   - Live-verified `sqr_criu_helper.sh trigger-input` on SteamOS (`joystick_triggered=true, hidraw_count=5`).
   - Rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-17 12:40 CST) — Fix Cold-Boot `TCP_REPAIR` Loopback `RST`, Add Stateful PulseAudio Reconnect Proxy, & Eliminate Post-Dump Protocol Races

### Root Causes Diagnosed & Empirically Verified (from `SleepyMachine-Report-20261217-120628.txt`):
1. **`SteamIpcProxy` `TCP_REPAIR` Premature Window Probe -> Instant Loopback `RST` (`ECONNRESET`):**
   - `_cmd_tcp_restore()` in `scripts/sqr_criu_helper.py` called `setsockopt(IPPROTO_TCP, TCP_REPAIR, 0)` (`TCP_REPAIR_OFF`) *before* `criu restore` brought up the game's client-side TCP socket (`127.0.0.1:<peer_port>`). On Linux `7.2.15-valve1`, `tcp_setsockopt` immediately fires `tcp_send_window_probe(sk)` on `TCP_REPAIR_OFF`; the loopback peer port didn't exist yet, so the kernel replied with `TCP RST`, killing `SteamIpcProxy`'s restored socket (`state=7 TCP_CLOSE, SO_ERROR=104 ECONNRESET`) before `criu restore` even started.
   - Empirically reproduced live on SteamOS kernel `7.2.15-valve1` and verified fixed with `TCP_REPAIR_OFF_NO_WP (-1)`.
2. **Dead PulseAudio Connection on Cold Boot (`PA_CONTEXT_FAILED` / `audio_client_ma` Blocked Forever):**
   - Cold-boot resume gave `PulseProxy`'s Unix socket (`ino 206006`/`226404`) a synthesized closed-peer EOF socket (`wayland_proxy.py`), pushing `winepulse.drv`'s `audio_client_ma` thread into `PA_CONTEXT_FAILED` (`poll(nfds=1, timeout=-1)`, `pulse=(+0/+0B)` vs same-boot `pulse=(+1490158/+10437B)`), killing all audio permanently and risking WASAPI/FMOD deadlocks (`NtWaitForAlertByThreadId`).
3. **Pre-Dump Protocol State Races (`x11_state`, `pulse_state`, `tcp-snapshot`):**
   - X11 state, PulseAudio state, and `SteamIpcProxy` TCP sequence numbers were captured *before* `criu dump` while non-Vulkan Wine threads (X11/audio/Steamworks) were still running, risking `client_seq`, stream-index, or TCP `send_seq`/`recv_seq` drift vs the frozen CRIU image.
4. **Gaming Mode Cold-Boot Display/Focus & Fractional Monotonic Offset Hazards:**
   - `GameProxyBundle` skipped `gamescope_wayland` when `WAYLAND_DISPLAY == gamescope-0`; X11 cold-boot restore didn't apply deferred cursor/pixmap attributes, didn't preserve `_NET_WM_STATE` (e.g. `_NET_WM_STATE_FULLSCREEN`) across reboots by atom name, and didn't issue an explicit `XSetInputFocus` (`FocusIn`) to mapped game windows; `compute_restore_clock_offset()` used `round()` instead of `math.ceil()`, allowing fractional diffs to step `CLOCK_MONOTONIC` backwards by up to 0.5s.

### Fixes Implemented & Verified:
1. **`TCP_REPAIR_OFF_NO_WP` (`scripts/sqr_criu_helper.py`):**
   - Switched `_cmd_tcp_restore()` and `_cmd_tcp_snapshot()` exit path from `0` (`TCP_REPAIR_OFF`) to `-1` (`TCP_REPAIR_OFF_NO_WP`), preventing premature window probes on loopback sockets before `criu restore` finishes. Also recorded TCP socket `state` in `_cmd_tcp_snapshot()`.
   - Live-verified on SteamOS `7.2.15-valve1`: both server & client sockets remain `TCP_ESTABLISHED (SO_ERROR=0)` across a 100ms staggered restore and `+1,000,000 ms` timestamp shift, passing bidirectional traffic cleanly.
2. **Full Stateful Reconnecting `PulseProtocolProxy` (`daemon/src/quick_resume_daemon/pulse_protocol.py`, `wayland_proxy.py`):**
   - Zero-modification passthrough on same-boot; non-invasively tracks `AUTH`, `SET_CLIENT_NAME`, `SUBSCRIBE`, playback/record stream creation/deletion, cork, sink-input volume/mute, and `GET_PLAYBACK_LATENCY` (`write_index`/`read_index`, verified against SteamOS `libpipewire-module-protocol-pulse.so` including `PA_TAG_S64 = 'r'`).
   - On cold boot, reconnects to the new boot's `pipewire-pulse` using the fresh `~/.config/pulse/cookie`, strips SHM/MEMFD flags, sanitizes stale sink/source indices (`0xFFFFFFFF`), replays streams + cork/volume/mute, translates channel/stream IDs bidirectionally on PCM frames (including `PA_SEEK_ABSOLUTE`) and control packets, maintains strictly monotonic latency indices, and emits a `PA_COMMAND_REQUEST` kick so `winepulse.drv` resumes streaming immediately.
   - Wired into `GameProxyBundle` with `pulse-client.conf` (`enable-shm = no`, `enable-memfd = no`) exported via `PULSE_CLIENTCONFIG`. Live-verified against real SteamOS `pipewire-pulse` + `libpulse-simple.so.0` (`w1=19200 -> cold reconnect -> +9600B -> w2=28800`).
3. **Post-Dump Atomic Protocol State Synchronization (`criu_session.py`):**
   - `x11_state`, `pulse_state`, and `SteamIpcProxy` `tcp-snapshot` (for `state == 1` sockets) are now refreshed *after* `criu dump` atomically freezes & kills the process tree, guaranteeing exact synchronization with the CRIU image.
   - Explicitly ensured `SQR_REMAP_MONOTONIC_RAW=1` in `CriuGameSession.launch()` when `libsqr_steam_shim.so` is preloaded.
4. **Gaming Mode Display, X11 Focus/Fullscreen, Clock Ceiling, & Upgraded Stall Diagnostics (`wayland_proxy.py`, `x11_protocol.py`, `x11_window.py`, `criu_controller.py`, `criu_session.py`, `sqr_criu_helper.py`):**
   - Preserved `gamescope_wayland` via explicit `upstream_gamescope_wayland`; applied deferred X11 window attributes; persisted `_NET_WM_STATE` by atom name; added `XSetInputFocus` (`force_input_focus`) across all mapped top-level windows on cold boot.
   - Switched `compute_restore_clock_offset()` to `math.ceil()` so `CLOCK_MONOTONIC` never moves backwards.
   - Added `steam=(+c/+uB)` counters to `[LIVE]` telemetry, raised stall diagnostic limit to 24,000 chars, and enabled one-shot `--bt` gdb thread capture on first post-thaw stall.
5. **Verification:**
   - Added 3 regression tests in `tests/test_cold_boot_reboot_recovery.py`; full test suite passed (**78 tests, OK**, 1 sandbox-only skip).
   - Rebuilt `dist/SleepyMachine-decky.zip` via `scripts/install_decky_plugin.sh --zip`.

---

## Earlier Update (2026-12-17 11:58 CST) — Fix `/tmp/.wine-1000` `0700` Permissions Bug + Cold-Boot QPC/TSC Clock Stall

### Root Causes Diagnosed (from `SleepyMachine-Report-20261217-114837.txt`):
- Verified from previous fix: **zero Decky crashes, zero SteamOS UI crashes, zero reboot hangs** (`power_hooks.units_valid=true`), controller quick-suspend chord & thumbnails working, same-boot resume working (~2.0s), and cold-boot `wineserver` fsync crash completely eliminated (`drm_fds=3`, `rss=1083.9 MiB`, `procs=15`).
1. **Why ALL Proton Games Stopped Launching After Cold-Boot Resume (`wineserver: /tmp/.wine-1000 must not be accessible by other users`):**
   - `capture_ephemeral_tree_state()` saved `/tmp/.wine-1000/server-...` (`0700`) without saving its parent `/tmp/.wine-1000` (`0700`). `restore_ephemeral_tree_state()` called `mkdir(parents=True)` creating `/tmp/.wine-1000` with mode `0755`, causing `wineserver` to reject every Proton game on Steam (even after disabling SleepyMachine or verifying game files).
2. **Why TurretGirls (Unity + Proton 11.0) Stalled in `futex_do_wait` (`0x7f9928c6413c`) After Cold-Boot Resume:**
   - Proton 11.0 reads hardware `RDTSC` (and falls back to `CLOCK_MONOTONIC_RAW`) for Windows `QueryPerformanceCounter()`. Both hardware `RDTSC` and `CLOCK_MONOTONIC_RAW` reset to `0` on reboot and are NOT shifted by Linux `CLONE_NEWTIME`, causing Unity's frame timer/sleep loop to compute huge timeouts and stall indefinitely.
   - Multi-cycle suspend/resume also recorded host `time.monotonic()` rather than the process's virtual `CLONE_NEWTIME` clock.

### Fixes Implemented:
1. **Strict `0700` Preservation & Immediate Auto-Heal for `/tmp/.wine-<uid>` (`criu_session.py`, `sleepymachine_wrap.py`, `decky_plugin/main.py`):**
   - `capture_ephemeral_tree_state()` now captures every ancestor dir under `/tmp`, `/dev/shm`, `/run/user` shallow-to-deep; `restore_ephemeral_tree_state()` enforces `0700` on `.wine-*` and `server-*` dirs (even for older snapshots).
   - Added `heal_wine_tmp_dir_permissions()` called automatically on Decky startup, wrapper launch, and session launch/cold-resume.
2. **Cold-Boot-Safe Windows QPC & Monotonic Clocks (`vk_layer/src/steam_ipc_shim.c`, `scripts/sleepymachine_wrap.py`, `criu_session.py`):**
   - Set `WINE_DISABLE_QPC_TSC=1` and `SQR_REMAP_MONOTONIC_RAW=1` for Proton launches.
   - Intercepted `clock_gettime()` & `SYS_clock_gettime` in `libsqr_steam_shim.so` to remap `CLOCK_MONOTONIC_RAW` -> `CLOCK_MONOTONIC` (vDSO-shifted seamlessly by `CLONE_NEWTIME` across full reboots).
   - Tracked `active_timens_mono_offset` / `active_timens_boot_offset` across multi-cycle suspends & resumes.
3. **Upgraded Diagnostics (`scripts/sqr_criu_helper.py`, `decky_plugin/main.py`):**
   - `_cmd_diag()` now captures up to 64 primary/graphics/audio/IO threads (filtering idle worker pools separately) so `UnityGfxDeviceW`/`dxvk`/`winepulse` are never truncated; `export_diagnostic_report()` always preserves the latest `-cold-` log.

---

## Earlier Update (2026-12-17 11:35 CST) — Critical Fixes: Decky/SteamOS UI Crashes, Reboot Hang, and Cold-Boot Black Screen / `wineserver` Crash

### Root Causes Diagnosed (from `SleepyMachine-Report-20261217-111121.txt`, `111224.txt`, & `111653.txt`):
1. **Decky & SteamOS UI Repeated Crashes / Hard Reloads + Reboot Hang (`power_guard.py`, `decky_plugin/main.py`):**
   - `install_power_hooks()` used `sys.executable` when invoked from Decky Loader (a PyInstaller binary), writing `/home/deck/homebrew/services/PluginLoader` instead of `/usr/bin/python3` into `sleepymachine-battery-watch.service` (fired every 30s!) and `sleepymachine-pre-shutdown.service` (`ExecStop`, `TimeoutStopSec=95`).
   - Every 30-60s, `sleepymachine-battery-watch.timer` spawned a rogue second `PluginLoader` daemon that fought over Steam's CEF debugger (`127.0.0.1:8080`) / `SharedJSContext`, crashing and hard-reloading both Decky and SteamOS UI. On reboot, `ExecStop` launched `PluginLoader` (which never exits), hanging reboot for 95+ seconds.
   - `decky_plugin/main.py:cold_resume_slot()` also passed `sys.executable` instead of `/usr/bin/python3`.
2. **Secondary SteamOS UI Stability Hazards (`decky_plugin/src/steamPatches.tsx`):**
   - `routerHook.addPatch("/library/app/:appid")` could stack `afterPatch` on re-renders and mutated arbitrary React child arrays (`container.props.children.push(...)`), while an unguarded `MutationObserver` on `doc.body` ran continuous reflow loops even when no games were suspended.
3. **Cold-Boot Resume Black Screen & `wineserver` Abort (`criu_session.py`, `sleepymachine_wrap.py`, `sqr_criu_helper.py`):**
   - **`wineserver` fsync crash:** `capture_ephemeral_tree_state()` copied `/dev/shm/wine-*-fsync` *before* `criu dump` while `wineserver` was still actively allocating/freeing fsync shm slots. On cold-boot restore, stale shm bytes caused `wineserver: fsync err: shm refcount is 0` -> `Assertion '!(shm_idx_free_map[idx] & mask)' failed`, killing `wineserver` immediately after `criu restore` (game dropped `drm_fds` `3 -> 0` and stalled at 0 FPS).
   - **Wrong Xwayland display (`:0` instead of `:1`):** `sleepymachine_wrap.py` launched `--cold-resume-slot` via `systemd-run --user` without `--setenv`, so `systemd --user` supplied `DISPLAY=:0` (Steam UI) without `GAMESCOPE_WAYLAND_DISPLAY`, recreating all 21 game windows on Steam's Xwayland instead of Gamescope's game display `:1`.
   - **`TCP_REPAIR` `TypeError`:** `sqr_criu_helper.py:_cmd_tcp_restore()` passed unsigned 32-bit `send_seq`/`recv_seq`/`timestamp` as raw Python `int` to `setsockopt`, failing with `TypeError: a bytes-like object is required, not 'int'` whenever bit 31 was set (`>= 0x80000000`) and forcing `--tcp-close` fallback.

### Fixes Implemented:
1. **Standalone `python3` Resolution & Auto-Repair of Broken Systemd Units (`power_guard.py`, `sleepymachine-power-hook.py`, `decky_plugin/main.py`):**
   - Added `resolve_python3_executable()` (checks `not sys.frozen` and `python`/`python3*` basename; falls back to `/usr/bin/python3`).
   - Added schema marker (`# sleepymachine-power-hook-v2`) & `_unit_exec_is_valid()` check; Decky startup automatically repairs broken v1 units, stops any stuck `sleepymachine-battery-watch.service`, sets `Conflicts=shutdown.target exit.target`, `TimeoutStopSec=45`, `--timeout 35`, and `TimeoutStartSec=20`.
   - Switched `decky_plugin/main.py:cold_resume_slot()` to `resolve_python3_executable()` + `systemd-run --user` with `--setenv` forwarding.
2. **Post-Dump Ephemeral File Sync (`criu_session.py`):**
   - Added `refresh_ephemeral_tree_files()` called *after* `criu dump` succeeds and `proc_gone` is verified (once CRIU atomically seized & `SIGKILL`ed the process tree), syncing `/dev/shm/wine-*-fsync`, `game.log`, and `wineserver` lock bit-for-bit with the CRIU memory dump; raised limits to 128 MiB/file (256 MiB total).
3. **Gaming Mode Display Preservation on Cold Boot (`sleepymachine_wrap.py`, `criu_session.py`):**
   - Forwarded `DISPLAY`, `WAYLAND_DISPLAY`, `GAMESCOPE_WAYLAND_DISPLAY`, `XAUTHORITY`, `STEAM_QUICK_RESUME_STORE`, `XDG_RUNTIME_DIR` via `--setenv` to `systemd-run --user`.
   - Updated `discover_live_display_env()` to detect active Gaming Mode (`gamescope-0` + `/tmp/.X11-unix/X1`) instead of blindly trusting `systemd --user`'s default `DISPLAY=:0`, and persisted `upstream_display`/`upstream_gamescope_wayland` in `reboot_state.json`.
4. **Fixed `TCP_REPAIR` High-Bit `uint32` Packing (`sqr_criu_helper.py`):**
   - Packed `_TCP_QUEUE_SEQ` & `_TCP_TIMESTAMP` with `struct.pack("=I", ...)` and unpacked `getsockopt(..., 4)` as `=I`.
5. **Hardened `steamPatches.tsx` & `wayland_proxy.py` / `x11_protocol.py`:**
   - Removed arbitrary React `container.props.children.push(...)` mutation; made route patch read-only + idempotent; added `isSyncingDom` re-entrancy guard & O(1) idle fast-path; pruned closed popup observers.
   - Wrapped per-channel X11 extension replay in `x11_protocol.py` and handled wakeup-fd close cleanly in `wayland_proxy.py`.

---

## Earlier Update (2026-12-17 11:05 CST) — Implemented Full Survive-Reboot / Cold-Boot Quick Resume + Fixed Thumbnail & Power-Hook Bugs

### Root Causes Diagnosed (from `SleepyMachine-Report-20261217-104039.txt` & `104306.txt`):
1. **Why Reboot & Shutdown + Power-On Said Save-States Couldn't Be Recovered:**
   - Phase 2 #4 had previously shipped only *Post-Reboot Cleanup* (detecting `slot.boot_id != current_boot_id` and marking those NVMe slots stale for 1-click deletion), rather than actually rebuilding the session host, proxies, X11 windows, Steamworks TCP socket, and `/tmp` files after a reboot.
2. **Thumbnail Capture Typo:** `criu_session.py` referenced `self.work_dir / "last_frame_thumb.jpg"` instead of `self.session_dir`, causing `Thumbnail capture skipped: 'CriuGameSession' object has no attribute 'work_dir'` on every suspend.
3. **Power Auto-Suspend Hooks Not Auto-Installed:** `power_hooks.installed` stayed `false` even when `auto_suspend_on_power_event: true` because Decky startup didn't auto-sync the units and `install_power_hooks()` ran `systemctl --user` as `root` without `deck`'s `XDG_RUNTIME_DIR`/`DBUS_SESSION_BUS_ADDRESS`.

### Implemented True Cold-Boot / Post-Reboot Recovery:
1. **Stateful X11 Protocol Observer & Cold-Boot Reconnecting Proxy (`daemon/src/quick_resume_daemon/x11_protocol.py`, `wayland_proxy.py`):**
   - Zero-modification same-boot passthrough that tracks X11 setup (`resource_id_base`, `root`, `colormap`, `visual`), exact `client_seq`, `QueryExtension`/version handshakes, `InternAtom`, and live Windows (geometry, attributes, `STEAM_GAME` & WM properties, mapped state, XI2/RandR masks), Pixmaps, GCs, Colormaps, and Cursors.
   - On cold boot, reconnects all saved X11 channels to the new boot's Xwayland/Gamescope server, replays extensions/atoms/windows/properties, arms bidirectional wire translation (`seq_delta`, cross-channel `old_base <-> new_base`, `old_atom <-> new_atom`), and writes `window_remap.json` so `VK_LAYER_STEAM_QUICK_RESUME` presents via its private `xcb_connection_t` directly to the new real X11 Window ID at native DRI3 speed.
2. **Steamworks IPC `TCP_REPAIR` Persistence & Restore (`scripts/sqr_criu_helper.py`, `daemon/src/quick_resume_daemon/steam_ipc_proxy.py`):**
   - Added root `tcp-snapshot` & `tcp-restore` commands (`pidfd_open`/`pidfd_getfd` + Linux `TCP_REPAIR` + `SCM_RIGHTS` handoff) to capture and reconstruct `SteamIpcProxy`'s loopback `ESTABLISHED` TCP channel across reboots so `steamclient.so` never hits `ECONNRESET`/`EPIPE` and reconnects cleanly to the newly booted Steam client.
3. **Ephemeral `/tmp` & `/dev/shm` File Backup + Positive `CLONE_NEWTIME` Offsets (`daemon/src/quick_resume_daemon/criu_session.py`, `criu_controller.py`, `snapshot_store.py`):**
   - Captures open non-deleted `/tmp` & `/dev/shm` regular files (e.g. `game.log`, `/tmp/.wine-*/server-*/lock`, `/dev/shm/wine-*`) and listening AF_UNIX socket parent dirs into `slot_dir/ephemeral_files/` + `reboot_state.json`, and restores them before `criu restore`.
   - Updated `compute_restore_clock_offset()` to emit signed offsets (**positive** after reboot when `now < suspended_at`) so `CLOCK_MONOTONIC` & `CLOCK_BOOTTIME` never jump backwards.
4. **Vulkan Layer Cold-Boot Window Remap (`vk_layer/include/vram_eviction.hpp`, `src/vram_eviction.cpp`, `src/dispatch_hooks.cpp`):**
   - Reads `window_remap.json` on `THAW` (`restore_instance()`) and on subsequent `vkCreateXcbSurfaceKHR`/`vkCreateXlibSurfaceKHR` calls; rebuilt `libVkLayer_STEAM_QUICK_RESUME.so` (**0 errors**).
5. **Wrapper, Decky Backend, UI & Power-Hook Fixes (`scripts/sleepymachine_wrap.py`, `daemon/src/quick_resume_daemon/health_guard.py`, `power_guard.py`, `decky_plugin/main.py`, `decky_plugin/src/{types.ts,api.ts,index.tsx,steamPatches.tsx}`):**
   - Preserves `cold_boot_capable` snapshots across reboots in `find_orphaned_snapshots()` / `cleanup_orphaned_snapshots()` (only legacy pre-update snapshots are marked stale).
   - Added `--cold-resume-slot` to `sleepymachine_wrap.py` (auto-triggered when clicking `"Play"` / `"🌙 Resume"` in Steam after a reboot!) and `cold_resume_slot` RPC + **`Saved Across Reboot`** cards + Steam Library `🌙 Suspended` badges in Decky QAM.
   - Fixed `self.work_dir` -> `self.session_dir` thumbnail capture, fixed `power_guard.py` root→user `systemctl --user` execution & synchronous (`background_compress=False`) pre-shutdown suspends, and auto-synced power hooks on Decky startup.
6. **Fixed Gaming Mode `"Play"` → `"🌙 Resume"` Button & Library Tile Badges (`decky_plugin/src/steamPatches.tsx`):**
   - Switched route detection to official `SteamUIWindowInstance.m_locationPathname` + `Router.WindowStore.SteamUIWindows` + `g_PopupManager.GetExistingPopup("SP")`, replaced hashed CSS class selectors with `TreeWalker(SHOW_TEXT)` over `.Focusable` / `button` / `[role="button"]` (preserving `<svg>` Play icons), and broadened image matching to `/apps/`, `/assets/`, and `/librarycache/` (`_` or `/` delimiters).

### Build & Verification:
- Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` (**0 warnings/errors**).
- Added 6 new tests in `tests/test_cold_boot_reboot_recovery.py` — **69/69 Python unit tests pass** (68 passed, 1 sandbox-skipped `unshare`).
- Verified `npm --prefix decky_plugin run typecheck` & Rollup `build` (**0 errors**) and repackaged `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-17 10:33 CST) — Fixed CRIU Helper `sudo` Authorization Sync & Silent Game Launch Failures

### Root Causes Diagnosed & Fixed:
1. **CRIU Helper Asking for `sudo` / False-Positive `is_available()` & Misleading "NOT ENABLED" UI (`scripts/enable_dev_sudoers.sh`, `scripts/sqr_criu_helper.py`, `daemon/src/quick_resume_daemon/criu_session.py`, `decky_plugin/main.py`, `decky_plugin/src/index.tsx`):**
   - **Root cause:** Renaming the repo from `VMTest` to `SleepyMachine` left `/etc/sudoers.d/z-sqr-test` (and hardcoded `enable_dev_sudoers.sh`) pointing at `/home/deck/Documents/VMTest/...`. Meanwhile `PrivilegedCriuRunner.is_available()` ran `sudo -n -l <helper>`, which returns exit code `0` on SteamOS whenever `deck` has `(ALL) ALL` plus any unrelated `NOPASSWD` rule (like `steamos-prepare-oobe-test`), causing `sleepymachine-wrap` to attempt CRIU launch, fail with `sudo: a password is required`, and fall back unmanaged.
   - **Fixes:**
     - Made `scripts/enable_dev_sudoers.sh` resolve `REPO_ROOT` and `SUDO_USER` dynamically.
     - Added read-only `ping` subcommand to `scripts/sqr_criu_helper.py` and switched `PrivilegedCriuRunner.is_available()` / `check_availability()` to execute `sudo -n <helper> ping`.
     - Added automatic `ensure_criu_helper_sudoers()` (validated via `visudo -cf`, `0440 root:root`, refusing world-writable helpers) on `decky_plugin/main.py` root startup plus a 1-click **Fix CRIU Helper Authorization** banner and accurate **LAUNCH FALLBACK** vs **NOT ENABLED** UI in `decky_plugin/src/index.tsx`.
2. **Intermittent Silent Game Launch Failures (`scripts/sleepymachine_wrap.py`, `daemon/src/quick_resume_daemon/criu_session.py`, `daemon/src/quick_resume_daemon/steam_library.py`, `decky_plugin/src/GameManagerView.tsx`):**
   - **Proton First-Run / Prefix Upgrade / Installscript Pass-Through:** `_needs_direct_proton_setup()` now detects missing `pfx/system.reg`, `compatdata/version` mismatches vs Proton's `CURRENT_PREFIX_VERSION`, `runinprefix`, and `iscriptevaluator.exe`/redistributable helpers, passing them cleanly through Steam's runtime on that setup launch so the next launch automatically uses full CRIU Quick Resume.
   - **Atomic `ready_file` Handoff & `wineserver` Lock Race Fix:** Switched `ready_file` writes to atomic `os.replace`, moved `session.terminate()` (killing the full process tree via `_kill_process_tree`) *before* signaling `ready_file` failure so fallback `_exec_untouched(cmd)` never collides with a dying `wineserver`.
   - **Eliminated Silent `return 0` Timeouts & Dead-Process Spins:** `CriuGameSession.launch()` now detects early process exit instead of spinning for the full timeout, `wait_ipc_timeout` raised to `60s` (`80s` wrapper wait, `8s` sentinel wait only when `SteamIpcProxy` is running), dead running sessions are not attached, and timeout falls back cleanly with persistent `wrap-<appid>.log` diagnostics.
   - **Outdated Wrapper Path Detection & 1-Click Repair:** Added `extract_wrapper_path()` / `is_wrapper_path_stale()` in `steam_library.py` and a 1-click **Repair Outdated Wrapper Path(s)** action in `GameManagerView.tsx`.

### Build & Verification:
- Added 6 new tests in `tests/test_criu_auth_and_launch_safety.py` — **63/63 Python unit tests pass** (62 passed, 1 sandbox-skipped `unshare`).
- Verified `npm --prefix decky_plugin run typecheck` & Rollup `build` (**0 errors**) and repackaged `dist/SleepyMachine-decky.zip`.
- **Next Live Test Step:** Reinstall `dist/SleepyMachine-decky.zip` via Decky Developer ZIP installer (auto-updates `/etc/sudoers.d/z-sqr-test` with zero `sudo` needed), then verify `DS:A` / `TurretGirls` / `Torchlight III` launch cleanly under SleepyMachine and test Phase 1 & Phase 2 features.

---

## Earlier Update (2026-12-17 09:35 CST) — Completed Phase 1 Stability & Graphics Fixes + All 6 Phase 2 Console-Feel UX Features

### Phase 1 — Stability & Graphics Fixes Shipped:
1. **Eliminated `vkWaitForPresentKHR` / `vkWaitForPresent2KHR -> VK_ERROR_DEVICE_LOST (-4)` Log Spam (`vk_layer/src/dispatch_hooks.cpp`, `vk_layer/include/layer_state.hpp`):**
   - Hidden `VK_KHR_present_wait` and `VK_KHR_present_wait2` in `hook_vkEnumerateDeviceExtensionProperties` so DXVK & VKD3D-Proton cleanly use standard fence/semaphore pacing under `DISABLE_GAMESCOPE_WSI=1` + `X11Proxy`.
   - Rate-limited non-SUCCESS trace logs in `hook_vkWaitForPresentKHR` / `hook_vkWaitForPresent2KHR` (4-call per-device budget).
2. **Fixed All Three `DS:A` Character Texture Corruption Causes (`vk_layer/include/handle_table.hpp`, `layer_state.hpp`, `src/dispatch_hooks.cpp`, `src/vram_eviction.cpp`, `src/layer_entry.cpp`, `scripts/gen_dispatch.py`):**
   - **Dedicated Memory Preservation:** Saved app-facing `dedicated_image`/`dedicated_buffer` on `MemoryAllocationRecord` and reordered `restore_device()` Step 3 (`3a` create buffers/images → `3b` allocate memory with `VkMemoryDedicatedAllocateInfo` → `3c` bind memory & sparse binds → `3d` VRAM upload) so RADV DCC/HTILE/tiling metadata matches dedicated allocations.
   - **Sparse Memory Binding Replay (`vkQueueBindSparse`):** Hooked `vkQueueBindSparse`, tracked coalesced buffer/image-opaque/image-tiled sparse bindings (and included sparse-bound objects in descriptor-buffer capture), and replayed all live sparse bindings on a `VK_QUEUE_SPARSE_BINDING_BIT` queue during `THAW` Step 3c for DX12 Reserved/Tiled Resources & UE5 Virtual Texturing.
   - **Unsubmitted Transfer/Upload Command Buffer Preservation:** Tracked `transfer_only` and `submitted_since_begin` on `WrappedCommandBuffer`, added replay capture for Vulkan 1.3 `vkCmdCopyImage`, `vkCmdCopyBuffer2`, `vkCmdCopyBufferToImage2`, `vkCmdCopyImage2`, and `vkCmdPipelineBarrier2`, immediately freeing `replay_ops` on submit or non-transfer commands (zero overhead) while preserving pending pre-freeze texture-upload CBs across `THAW`.
3. **Pruned & Deduplicated X11 Window Tracking Across Cycles (`daemon/src/quick_resume_daemon/x11_window.py`):**
   - Added `XGetWindowAttributes` validation to filter out destroyed, `InputOnly`, `IsUnmapped`, and `<= 1x1` Wine/Proton helper windows, deduplicate window IDs in `find_windows_for_pid`/`hide_windows`/`show_windows`, and prune stale `_SAVED_WM_STATES` entries.

### Phase 2 — All 6 Console-Feel UX & Reliability Features Shipped:
1. **Auto-Suspend Before Shutdown / Reboot / Critical Battery (`daemon/src/quick_resume_daemon/power_guard.py`, `scripts/sleepymachine-power-hook.py`, `scripts/install_power_hooks.sh`, Decky QAM toggle):**
   - Lightweight user `systemd` pre-shutdown hook (`sleepymachine-pre-shutdown.service`) and 30s critical-battery watchdog (`sleepymachine-battery-watch.timer`) that auto-suspend running SleepyMachine games before power-off or `<=5%` discharging battery.
2. **Last-Frame Screenshot Thumbnails (`x11_window.py`, `criu_session.py`, `session_server.py`, `decky_plugin/src/index.tsx`):**
   - Captures a fast downsampled 320px thumbnail via `XGetImage` right before `FREEZE`/`hide_windows` (JPEG via Pillow or built-in pure-stdlib PNG fallback) and displays it on suspended game cards inside the collapsible **Suspended Games** menu.
3. **Auto-LRU Quota Eviction Toggle + Prompt (`snapshot_store.py`, `decky_plugin/main.py`, `decky_plugin/src/index.tsx`):**
   - Added `auto_lru_eviction` config toggle (default `true` for seamless Quick Resume); when disabled and quota is full, displays a **Snapshot Quota Full** prompt naming the oldest suspended game(s) with a 1-click **Discard Oldest & Suspend** button.
4. **Boot Reconciliation & Post-Reboot Cleanup (`snapshot_store.py`, `health_guard.py`, `decky_plugin/main.py`, `decky_plugin/src/index.tsx`):**
   - Records kernel `boot_id` in every `slot.json`, detects post-reboot stale snapshots via `reconcile_boot_state()` / `find_orphaned_snapshots()`, disables broken legacy Resume on previous-boot slots, and surfaces a clear **Post-Reboot Snapshot Cleanup** card for 1-click space reclamation.
5. **Controller Quick-Suspend Chord (`decky_plugin/src/steamPatches.tsx`, `decky_plugin/main.py`, `decky_plugin/src/index.tsx`):**
   - Added opt-in **Controller Quick-Suspend (`L1 + R1 + View`)** toggle (`controller_quick_suspend`) backed by `quick_suspend_active()` RPC (0.35s hold with 10s cooldown, zero polling overhead when disabled).
6. **Everyday-Play Logging Defaults & Auto-Rotation (`snapshot_store.py`, `health_guard.py`, `criu_session.py`, `decky_plugin/main.py`):**
   - Set both `verbose_logging` and `live_logging` to opt-in (`false`) by default for everyday play and added automatic `rotate_persistent_logs()` (4 MiB per-file cap, 24 MiB total directory cap, 25-file cap).

### Build & Verification:
- Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` via `./scripts/build_layer.sh` (**0 errors**, 460 generated hooks).
- Verified `npm --prefix decky_plugin run typecheck` (**0 errors**), Rollup build (**0 errors**), and repackaged `dist/SleepyMachine-decky.zip`.
- Verified **57/57 Python unit tests pass** (56 passed, 1 sandbox-skipped `unshare`, including 6 new tests in `tests/test_phase2_ux_features.py`).
- **Ready for Live Gaming Mode Verification:** Reinstall `dist/SleepyMachine-decky.zip` via Decky Developer ZIP installer, test `DS:A` / `Torchlight III` / `TurretGirls` across multi-cycle suspend/resume for zero `vkWaitForPresent` spam, clean character textures, stable X11 window count, and thumbnail cards.

---

## Earlier Update (2026-12-17 02:16 CST) — Multi-Game + System Sleep + Direct Steam "Play" Auto-Resume Verified; Decky QAM UI Reorganized

**Verified Live in Gaming Mode** (from `~/Desktop/SleepyMachine-Report-20261217-020617.txt`):
- **Full end-to-end milestone achieved:** Suspended **3 games simultaneously** (`DragonSword: Awakening` UE5.3/DX12, `TurretGirls` DX11/DXVK, `Torchlight III` DX11/DXVK), put the **Steam Machine into System Sleep**, woke it back up, and hit **"Play" directly inside Steam** — games picked up right where they left off!
- **7/7 suspends & 4/4 resumes succeeded cleanly (`ok=True`, `0` DRM FD leaks, `0` CRIU/netlink failures):**
  - `DragonSword: Awakening` (`6.6 GiB → 2.7 GiB`, `2.44× zstd-fast`): Suspend `6.7–9.5s`, Resume `7.8–11.0s` (`1st frame 8.0–11.2s`) across 3 cycles + host sleep.
  - `TurretGirls` (`2.6 GiB → 737 MiB`, `3.59×`): Suspend `2.5–2.8s`, Resume `2.33s` (`1st frame 2.56s`).
  - `Torchlight III` (`3.0 GiB → 1.1 GiB`, `2.7×`): Suspend `2.54s`.
  - Thermals & NVMe healthy (`56.5°C` CPU, `56.0°C` GPU, `1051 RPM`, `4.47 / 40 GiB` pool).

### UI Update Shipped (`decky_plugin/`):
- **Reorganized Decky QAM Layout (`decky_plugin/src/index.tsx`):**
  - Moved **Running Games** to the top of the panel (immediately below transient `In Progress` / `System Safeguards` / `Last Error` banners) so **Suspend Game** requires zero scrolling even with many suspended games.
  - Placed **Suspended Games** below it inside a **collapsible menu** (collapsed by default; shows game count + total snapshot size and expands/collapses on one button press).
  - Verified `tsc --noEmit` + Rollup build (**0 errors**) and repackaged `dist/SleepyMachine-decky.zip` (ready for **Decky → Settings → Developer → Install Plugin from ZIP**).

### Next-Session Pickup Checklist

#### Phase 1 — Stability & Graphics Fixes (Do First):
1. **Fix `vkWaitForPresentKHR` / `vkWaitForPresent2KHR -> VK_ERROR_DEVICE_LOST (-4)` log spam:**
   - Observed 1,167× in `Torchlight III` (DXVK, even before freeze) and ~15× in `DS:A` (VKD3D-Proton right after THAW swapchain recreate). Non-fatal (65–170 FPS unaffected) but spams logs and disrupts frame pacing under `DISABLE_GAMESCOPE_WSI=1` + `X11Proxy`. Investigate Mesa X11 WSI `VK_KHR_present_wait`/`present_wait2` behavior or cleanly filter/handle the extension in `vk_layer/src/dispatch_hooks.cpp`.
2. **Fix Intermittent Character Texture Corruption in `DS:A` (cape/clothes/legs, fixed by character swap):**
   - Visual signature: neon green/magenta/black striped tiled VRAM on specific character textures while world/UI remain intact.
   - Suspects to fix/verify in `vk_layer/`:
     a) **Discarded pre-freeze upload/copy/skin-cache CBs** (`executable=133, discarded=133` in `DS:A`): drain/preserve pure `COPY`/transfer/compute CBs or wait for transfer queues before freezing so mid-stream textures aren't dropped.
     b) **Sparse memory bindings (`vkQueueBindSparse`)** for DX12 Reserved/Tiled Resources & Virtual Texturing (currently unhooked/unreplayed on `THAW`).
     c) **`VkMemoryDedicatedAllocateInfo` preservation** on `THAW` `vkAllocateMemory` (`vk_layer/src/vram_eviction.cpp:2217`) so RADV DCC/tiling metadata matches dedicated allocations.
3. **Prune/Deduplicate X11 Window Tracking Across Cycles:**
   - Detected X11 window count grew across cycles (`DS:A`: `17 → 18 → 35`; `TurretGirls`: `21 → 27`). Deduplicate/filter destroyed or unmapped windows in `x11_window.py`.

#### Phase 2 — Console-Feel UX & Reliability Features (After Phase 1):
1. **Auto-Suspend Before Shutdown / Reboot / Critical Battery:** Lightweight `systemd` sleep/shutdown/battery hook that automatically suspends any running SleepyMachine game before power-off or low-battery sleep so progress is never lost.
2. **Last-Frame Screenshot Thumbnails on Suspended Game Cards:** Capture a small JPEG thumbnail right before `FREEZE` and display it inside the collapsible **Suspended Games** menu so users see the exact moment they paused.
3. **Auto-LRU Quota Eviction (Optional Toggle + Prompt):** When the NVMe snapshot quota is full, offer an optional "Auto-discard oldest suspended game when full" setting (plus a clear quota-full prompt) for seamless Xbox-style Quick Resume.
4. **Survive Full Reboot (or Clean Boot Reconciliation):** Reconcile `/tmp/sleepymachine-sessions/` vs persistent NVMe snapshots after a reboot — either cold-resuming snapshots from disk by rebuilding proxies cleanly, or clearly surfacing stale snapshots for 1-click cleanup.
5. **Gamepad Shortcut / Controller Quick-Suspend:** Optional controller chord (or 1-press top action) to sleep the active game without navigating menus.
6. **Everyday-Play Logging Defaults & Auto-Rotation:** Keep `Live Game-State Logging` opt-in for diagnostics and enforce a small automatic log rotation/size cap so normal gameplay stays zero-overhead and disk-friendly.

---

## Earlier Update (2026-12-17 01:51 CST) — Fixed Post-Sleep/Multi-Cycle `VK_ERROR_DEVICE_LOST` (`ring gfx_0.0.0 timeout`) on Torn Mid-Frame DX12 Submissions & `VkQueryPool` Initialization

**Verified Live in Gaming Mode** (from `~/Desktop/SleepyMachine-Report-20261217-013605.txt` + `journalctl -k`):
- **System Sleep Mode (`S3`/`s2idle`) + Steam Direct `"Play"` Auto-Resume + Step 17 Fix ALL SUCCEEDED!** `DS:A` survived Cycle 1 Suspend → Resume cleanly, Cycle 2 Suspend → Steam Machine Sleep Mode → Wake → hitting `"Play"` directly in Steam auto-resumed CRIU, reconnected Steamworks IPC, restored audio, mapped the window, and finished `THAW` Steps 1–18 cleanly with **0 `SIGSEGV`s** (`2340.8 ms`, `35/35` DRM aliases, `16,596` pipelines).
- **Root Cause of Frozen Visuals (`amdgpu: ring gfx_0.0.0 timeout` → `VK_ERROR_DEVICE_LOST`):**
  - `FREEZE #2` acquired `freeze_gate_` in `1.5 ms` right in the middle of UE5.3 recording Frame #5360 (`recording=1`, `17` unsubmitted pre-freeze command buffers).
  - On `THAW #2`, `vkQueueSubmit2` omitted those `17` stale pre-freeze CBs (`skipped 1/5`, `6/9`, `4/7`, `6/7`) while **still executing the remaining half of those batches and the rest of Frame #5360** — breaking intra-frame GPU-driven dependencies (indirect draw/dispatch args, UAV/counter resets, barriers, and unresolved queries).
  - Additionally, the `15` recreated `VkQueryPool`s (`qpools=15`) started with every slot `avail=0`; any `vkCmdCopyQueryPoolResults(..., VK_QUERY_RESULT_WAIT_BIT)` on a pre-freeze or skipped query emits a RADV `PKT3_WAIT_REG_MEM` spin-wait on `gfx_0.0.0`, triggering a 5-second kernel ring timeout (`signaled seq=12347784, emitted seq=12347791`, `Process GameThread thread vkd3d_queue`) → GPU reset → `VK_ERROR_DEVICE_LOST` (`-4`).

### Fixes Shipped (`vk_layer/`):
1. **Atomic Torn-Frame Drop (`vk_layer/include/layer_state.hpp`, `vk_layer/src/dispatch_hooks.cpp`):**
   - If any `VkSubmitInfo`/`VkSubmitInfo2` batch contains stale pre-freeze command buffers (`discard_until_reset`), drop the **entire batch's command buffers** (preserving all wait/signal semaphores and fences) and drain remaining graphics/compute submits of that single torn frame (`dev.dropping_torn_frame`, capped at `128` submits) until `vkQueuePresentKHR` (which already returns `VK_ERROR_OUT_OF_DATE_KHR` so VKD3D-Proton/DXVK immediately recreates the swapchain and renders the next frame 100% intact). Pure transfer queues are unaffected.
2. **Pre-Available `VkQueryPool` Initialization & `VkEvent` State Restoration on `THAW` (`vk_layer/include/handle_table.hpp`, `vk_layer/include/layer_state.hpp`, `vk_layer/src/vram_eviction.cpp`, `vk_layer/src/dispatch_hooks.cpp`):**
   - Added `initialize_restored_query_pools()` on `THAW`: resets and populates every recreated `TIMESTAMP`, `OCCLUSION`, and `PIPELINE_STATISTICS` `VkQueryPool` slot on a graphics queue so all slots start `avail=1`, eliminating `PKT3_WAIT_REG_MEM` GPU hangs on pre-freeze/torn-frame query resolves.
   - Snapshot `vkGetEventStatus` on `FREEZE` and re-signal `VK_EVENT_SET` events via `vkSetEvent` on `THAW`.
3. **Frame-Boundary `FREEZE` Alignment, Atomic Persistent-Mapping Swap & Better Post-`THAW` Tracing (`vk_layer/include/layer_state.hpp`, `vk_layer/src/vram_eviction.cpp`, `vk_layer/src/dispatch_hooks.cpp`):**
   - Best-effort `vkQueuePresentKHR` frame-boundary alignment (capped at `40 ms`) before `FREEZE` grabs `freeze_gate_` so active games freeze cleanly between frames.
   - Cycle 2+ `direct_alias_ptr` persistent mappings are now atomically replaced via `mmap(MAP_FIXED)` with zero unmapped window during teardown.
   - Gave `vkWaitSemaphores` its own 4-call post-`THAW` trace budget so `VK_SUCCESS` waits no longer starve `vkQueueSubmit2` / `vkAcquireNextImageKHR` / `vkQueuePresentKHR` traces.
   - Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` cleanly (`0` errors, no Decky ZIP reinstall required) and verified **50/50 Python unit tests pass** (`1` sandbox-skipped `unshare`).

---

## Earlier Update (2026-12-17 01:28 CST) — Fixed Multi-Cycle VKD3D/DX12 `THAW` Step 17 `SIGSEGV` & Hardened System Sleep Mode (`S3`/`s2idle`) Resume

**Verified Live in Gaming Mode** (from `~/Desktop/SleepyMachine-Report-20261217-011416.txt`):
- **Multi-Game Quick Switch (`TG` ↔ `DS:A`) confirmed working cleanly!** Both `TurretGirls` (DX11/DXVK) and `DragonSword: Awakening` (UE5.3 + DX12/VKD3D-Proton) swapped back and forth seamlessly (`TG` resume `3.59s`, `DS:A` resume `8.28s`).
- **Steam Machine System Sleep Mode (`S3`/`s2idle`) + Wake:** After suspending `DS:A` & `TG` to disk and putting the Steam Machine into Sleep Mode and waking back up, `criu restore`, Steamworks IPC reconnect, PulseAudio proxy (audio immediately started playing!), X11 proxy, DRM zero-copy aliasing (`37/37` mappings), swapchain recreation (`2560×1440`), and all `16,597` UE5.3 pipelines (`1,455.8 ms`) **all survived System Sleep intact**, before `GameThread` (`pid=114`) crashed with `SIGSEGV` (`Signal 11`) right inside `restore_device step 16-18` (`Unexpected EOF from VK_LAYER_STEAM_QUICK_RESUME IPC socket`).
- **Root Cause Diagnosed (`vk_layer` Command Buffer Replay `SIGSEGV`):**
  - On `DS:A` Freeze #2, VKD3D-Proton had **135** command buffers recorded without `VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT` (`replayable=135`), plus `15` `VkQueryPool`s (`qpools=15`).
  - `restore_device()` ran Step 17 (`replay_recorded_command_buffer`) **before** Step 18 recreated `query_pools` and `events`, while `teardown_device_for_criu()` had left dangling pre-freeze RADV pointers in `rec.real_handle`.
  - Additionally, `gen_dispatch.py` recorded dynamic-rendering / query / timestamp / partial command streams into `replay_ops`, did not invalidate `replayable` on uncapturable commands (including `vkCmdEndRendering2KHR`), and used `translate_handle()` which returned raw fake virtual handles (`0x535152...`) for any resource destroyed since recording — causing an immediate `SIGSEGV` inside RADV on replay.

### Fixes Shipped:
1. **Bulletproof Command Buffer Replay & `THAW` Ordering (`vk_layer/include/handle_table.hpp`, `vk_layer/include/vram_eviction.hpp`, `vk_layer/src/vram_eviction.cpp`, `vk_layer/src/dispatch_hooks.cpp`, `vk_layer/scripts/gen_dispatch.py`):**
   - Recreate `fences`, `semaphores`, `query_pools`, and `events` **before** recreating `command_pools` and replaying `command_buffers`, and zero `rec.real_handle = VK_NULL_HANDLE` on all destroyed objects during `teardown_device_for_criu()` so no dangling pointer can ever survive `FREEZE`.
   - Disable `replayable` for `VK_EXT_descriptor_buffer` devices (`dev.desc_buf_capture_replay_enabled`, e.g. VKD3D-Proton/DX12), on dynamic-rendering / query / timestamp / event / indirect / ray-tracing / secondary / uncapturable `vkCmd*` commands (including `vkCmdEndRendering2KHR`), and once `replay_ops` exceeds `kMaxReplayOps` (`256`), saving RAM/CRIU size while preserving `vkcube`-style static command buffer replay.
   - Added `try_translate_handle()` and `bool`-returning `replay_ops` lambdas: any destroyed/missing handle aborts replay cleanly, resets/discards that command buffer (`discard_until_reset = true`), and never passes a fake virtual handle (`0x535152...`) or `VK_NULL_HANDLE` to RADV.
2. **System Sleep Mode (`S3`/`s2idle`) Resilience (`daemon/src/quick_resume_daemon/criu_controller.py`, `criu_session.py`, `wayland_proxy.py`, `scripts/sqr_criu_helper.py`):**
   - Independently track `CLOCK_MONOTONIC` and `CLOCK_BOOTTIME` across host sleep (`--offset-sec` + `--boottime-offset-sec`) so overnight Steam Machine sleep never causes `CLOCK_BOOTTIME` timer jumps inside resumed games.
   - Synthesize clean EOF `AF_UNIX` socketpairs in `GameProxyBundle.prepare_restore_inherit_fds()` for any auxiliary upstream socket (e.g. idle PipeWire/PulseAudio/D-Bus) dropped during long host sleep, preventing `criu restore` `"Can't find external unix socket"` errors.
   - Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` (`0` errors), verified **50/50 Python unit tests pass** (`1` sandbox-skipped `unshare`, including 2 new sleep-mode tests), and repackaged `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-17 01:05 CST) — DS:A Playable Resume Confirmed, Fixed TurretGirls/DXVK Post-Resume GPU Hang (`VK_ERROR_DEVICE_LOST`) & Real-Time Suspend/Resume Progress (`%`, `MB/s`, ETA)

**Verified Live in Gaming Mode** (from `~/Desktop/SleepyMachine-Report-20261217-004720.txt`):
- **`DragonSword: Awakening` (UE5.3 + DX12/VKD3D-Proton):** Full Suspend (`6.34 GiB → 2.73 GiB`, `2.33× zstd-fast`) → **Full Resume (`7.81s`, 1st frame `8.01s`) at smooth 67–70 FPS playable gameplay!** → 2nd Suspend (`6.57 GiB → 2.69 GiB`, `2.44×`) succeeded cleanly!
- **Diagnosed TurretGirls (DXVK) Freeze (`VK_ERROR_DEVICE_LOST`):** Live logging caught the exact GPU hang on resume: at `FREEZE`, DXVK had `1` mid-recording `ONE_TIME_SUBMIT` command buffer (`recording=1`) and queued unsubmitted `ONE_TIME_SUBMIT` command buffers. On `THAW`, those non-replayable command buffers were recreated in `INITIAL` (unbegun/unended) state and submitted directly in the very first `vkQueueSubmit2` (`cb=3`), hanging the `amdgpu` ring for 5.2s until hard GPU reset (`VK_ERROR_DEVICE_LOST`), which also caused Quick Switch's auto-suspend of TG (`vkDeviceWaitIdle -> -4`) to fail.
- **Diagnosed Frozen `"Suspending to NVMe…"` UI:** `decky_plugin/main.py` called blocking `RemoteCriuSessionClient.suspend()`/`.resume()` synchronously on Decky's single `asyncio` event loop, blocking every `get_dashboard()` progress poll until the operation finished!

### Fixes Shipped:
1. **Stale Pre-Freeze Command Buffer Guard (`vk_layer/include/handle_table.hpp`, `vk_layer/src/vram_eviction.cpp`, `vk_layer/src/dispatch_hooks.cpp`, `vk_layer/scripts/gen_dispatch.py`):**
   - Track `is_executable` and `discard_until_reset` on `WrappedCommandBuffer`. On `FREEZE`, any non-replayable command buffer that was mid-recording or ended/unsubmitted (`is_recording || is_executable`) is marked `discard_until_reset = true`.
   - Every hand-written and generated `vkCmd*` hook no-ops cleanly when `discard_until_reset` is set; `vkEndCommandBuffer` returns `VK_SUCCESS` without calling RADV on an unbegun handle; `vkQueueSubmit`/`vkQueueSubmit2` omits discarded command buffers while preserving all wait/signal semaphores & fences; and `vkBeginCommandBuffer`/`vkResetCommandBuffer`/`vkResetCommandPool` clears `discard_until_reset`.
   - Added DMA vs CPU eviction breakdown logging (`dma_mib`, `cpu_mib`, `mb_per_sec`) in `evict_device_memory()`.
2. **Real-Time Speed (`MB/s`), `% Complete`, Compression & ETA for Both Suspend & Resume (`vk_layer/src/vram_eviction.cpp`, `daemon/src/quick_resume_daemon/criu_session.py`, `session_server.py`, `health_guard.py`, `scripts/sleepymachine_wrap.py`):**
   - `vram_eviction.cpp` writes zero-FD one-shot progress snapshots (`vk_progress.json` via `STEAM_QUICK_RESUME_PROGRESS_FILE`) during VRAM eviction (`FREEZE`) and upload (`THAW`).
   - `criu_session.py` tracks explicit `"RESUMING"` state alongside `"SUSPENDING"`, live-stats `images_dir` during `criu dump` and `decompress`, live-stats `.tmp_bundle` during foreground/background compression (`bg_compress_progress`), and reads `vk_progress.json` during VRAM eviction/upload to compute real-time `%`, `MB/s`, `bytes_done/bytes_total`, and `eta_sec`.
   - Hardened `sleepymachine_wrap.py` Quick Switch so if auto-suspending another running game fails, it aborts cleanly instead of racing.
3. **Non-Blocking Decky Backend & `"Suspending to disk"` / `"Resuming from disk"` Live UI (`decky_plugin/main.py`, `decky_plugin/src/types.ts`, `decky_plugin/src/index.tsx`, `decky_plugin/src/steamPatches.tsx`):**
   - Offloaded `suspend_remote_session`, `resume_remote_session`, `switch_and_resume_session`, `discard_remote_session`, `get_dashboard`, and `run_disk_benchmark` via `await asyncio.to_thread(...)` so 400ms QAM progress polls never block.
   - Updated UI labels from `"Suspending to NVMe…"` / `"Resuming from NVMe…"` to `"Suspending to disk"` / `"Resuming from disk"`, rendered live `LiveProgressCard` (`%`, `MB/s`, `~Xs left`, stage bytes, codec) both at the top and inline on the active game card, added live background compression progress bars on suspended cards, and updated Steam Game Details overlay pills with live `% • MB/s • ~Xs left`.
   - Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` (`0` errors), verified **49/49 Python unit tests** (`1` sandbox-skipped `unshare`), built Decky frontend (`0` errors), and repackaged `dist/SleepyMachine-decky.zip`.

---

## Earlier Update (2026-12-17 00:38 CST) — Gaming Mode Quick Switch Verified (`TG` ↔ `DS:A`), VKD3D-Proton/DX12 Post-Resume Freeze Fixes, Clear Logs & Live Game-State Logging

**Verified Live in Gaming Mode** (from `~/Desktop/SleepyMachine-Report-20261217-002049.txt`):
- **`TurretGirls` (TG, DX11/DXVK):** Suspend (`2.5–3s`), Resume (`2.56s`, 1st frame `2.79s`), and **Quick Switch** (`DS:A` auto-sleep → `TG` resume in `4.46s`, 1st frame `4.82s`) all work end-to-end!
- **`DragonSword: Awakening` (DS:A, UE5.3 + DX12/VKD3D-Proton):** Full Suspend (`3.39 GiB → 1.10 GiB`, `3.07× zstd-fast` in background) AND full `THAW` Steps 1–18 (`3.49s`, `16,587` pipelines in `372.6 ms`, `23/23` zero-copy DRM VMA aliases, audio playing on resume) completed cleanly — **but visuals remained frozen after resume while audio kept playing**, and `FREEZE` stalled for `~10.1s` every time.

### Root Causes Diagnosed & Fixed (`vk_layer/`):
1. **10-Second `freeze_gate_` Starvation Deadlock & Spurious `VK_TIMEOUT` (`vk_layer/src/dispatch_hooks.cpp`, `vk_layer/src/vram_eviction.cpp`, `vk_layer/include/layer_state.hpp`, `vk_layer/src/layer_entry.cpp`, `vk_layer/scripts/gen_dispatch.py`):**
   - **Root cause:** Blocking wait hooks (`vkWaitSemaphores`/`KHR`, `vkWaitForFences`, `vkAcquireNextImageKHR`/`2KHR`, `vkWaitForPresentKHR`/`2KHR`) held `shared_lock<shared_mutex>(freeze_gate_)` for their entire `timeout` (up to 10s / `UINT64_MAX`). When `FREEZE` queued a `unique_lock`, writer-preferring `shared_mutex` blocked all new `vkQueueSubmit2`/`vkSignalSemaphore` calls — starving VKD3D-Proton's timeline-semaphore waiter for **10,133 ms** until `VK_TIMEOUT` (triggering UE5.3/DX12 GPU-hang / frozen rendering while audio kept playing!).
   - **Fix:** Added atomic `freeze_requested_` + 5 ms chunked wait slicing across all 6 blocking wait hooks. Waiters now yield to `FREEZE` in **≤ 5 ms** (eliminating the 10-second freeze stall!), do not deduct frozen time from caller timeouts, and automatically re-translate fresh post-`THAW` handles on resume.
2. **Binary Semaphore Signaled-State Preservation & Clean `force_out_of_date` Draining (`vk_layer/include/handle_table.hpp`, `vk_layer/src/dispatch_hooks.cpp`, `vk_layer/src/vram_eviction.cpp`):**
   - **Root cause:** Binary semaphores signaled before `FREEZE` (across VKD3D-Proton's 6 queues / swapchain acquires) were recreated unsignaled on `THAW`, and `hook_vkQueuePresentKHR`'s `force_out_of_date` path skipped `pWaitSemaphores` without consuming them, omitted `pPresentInfo->pResults`, and falsely incremented `present_count` (masking 0-FPS post-resume stalls as `1st frame: 3661ms`).
   - **Fix:** Track `binary_signaled` per binary semaphore and re-signal all signaled binary semaphores via a 0-cmdbuf `vkQueueSubmit` on `THAW`; drain signaled `pWaitSemaphores` and populate `pResults` on `force_out_of_date`; increment `present_count` ONLY on genuine `VK_SUCCESS`/`VK_SUBOPTIMAL_KHR` presents.
3. **VKD3D-Proton Extension & Command-Buffer Hardening (`vk_layer/src/dispatch_hooks.cpp`, `vk_layer/src/layer_entry.cpp`, `vk_layer/scripts/gen_dispatch.py`):**
   - Hid `VK_EXT_device_generated_commands` (unwrapped indirect execution sets/layouts) alongside `VK_KHR_pipeline_binary` and `VK_EXT_shader_object`, added a hand-written wrapper for `vkCmdEndRendering2KHR`, aliased `vkReleaseSwapchainImagesEXT`, and guarded generated `wcb->replay_ops.push_back` with `if (wcb->replayable)`.
4. **Ultra-Verbose Live Game-State Logging, Timestamps & Automatic Render-Freeze Catcher (`vk_layer/include/layer_log.hpp`, `vk_layer/src/ipc_server.cpp`, `daemon/src/quick_resume_daemon/criu_session.py`, `session_server.py`, `snapshot_store.py`, `scripts/sleepymachine_wrap.py`):**
   - Added millisecond timestamps (`[HH:MM:SS.mmm]`) and phase timing breakdowns (`gate_ms`, `wait_idle_ms`, `evict_ms`, `teardown_ms`, `thaw_ms`) to all Vulkan layer logs.
   - Added **Live Game-State Logging** (`live_logging` toggle in Settings + Log Viewer, propagated immediately to running sessions and newly launched games via `STEAM_QUICK_RESUME_LIVE_LOG=1` + `VKD3D_DEBUG=warn`):
     - Layer IPC heartbeat logs real-time `presents/s`, `submits/s`, `acquires/s`, `wait_sems/s`, `wait_fences/s`, active waiter counts, last `VkResult`s, plus full post-`THAW` call traces and `[LIVE STALL]` timeline-semaphore/fence dumps if `0` frames present for `≥ 4s`.
     - Session host live watchdog logs FPS, VRAM, RSS, X11 vs PulseAudio proxy byte deltas (instantly catching "audio alive while video frozen"), and automatically runs a non-invasive read-only `sqr_criu_helper diag --pid <vulkan_host_pid>` (`/proc/<pid>/task/*/wchan` + syscalls) + `game.log` tail dump whenever rendering stalls for `≥ 5s`!
   - Exposed active sessions' live `game.log` streams directly in the Log Viewer (`[LIVE Game/Vulkan]`) and **Export Full Report** so logs are captured even while a frozen game is still open.
5. **One-Click Clear Logs Button (`daemon/src/quick_resume_daemon/health_guard.py`, `decky_plugin/main.py`, `decky_plugin/src/LogViewerView.tsx`, `decky_plugin/src/index.tsx`):**
   - Added **Clear All Logs (Start Fresh Session)** in Log Viewer (safely wipes `~/.local/share/steam-quick-resume/logs/*.log`, old reports, and `/tmp/sleepymachine-last-*.log` without touching active `/tmp/sleepymachine-sess-*` CRIU files, then writes a fresh session marker to `decky-backend.log`).
   - Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so`, verified **48/48 Python unit tests** (`1` sandbox-skipped `unshare`), built Decky frontend with `0` errors, and repackaged `dist/SleepyMachine-decky.zip`.

---

## Earlier Fix (2026-12-17 00:10 CST) — Fixed Gaming Mode `THAW` Step 6 (`vkCreateSwapchainKHR`) 45s Timeout / Deadlock

Diagnosed from `~/Desktop/SleepyMachine-Report-20261216-235631.txt` (where `TurretGirls` suspended in 2.27s and restored memory + 1.8 GiB VRAM in ~1s, then hung 45s inside `restore_device step 6` before timing out and cold-relaunching):

1. **Lossless Paused Proxy Draining (`daemon/src/quick_resume_daemon/wayland_proxy.py`, `tests/test_wayland_proxy.py`):**
   - Root cause: `pause_for_checkpoint()` stopped polling `EVENT_READ` on client sockets while Wine's X11 thread kept running before `criu dump`, dropping in-flight X11 requests when `prepare_restore_inherit_fds()` replaced the socketpair and desynchronizing X11 sequence numbers (`xcb_*_reply()` hung forever).
   - Fix: Paused proxies now continue draining `client → upstream` (plus a final non-blocking drain before closing old `client_sock`) while pausing/buffering only `upstream → client`, preserving X11/Wayland/D-Bus/audio framing and sequence numbers 100% losslessly.
2. **Private Dedicated XCB Connection for X11/XCB Surfaces on `THAW` (`vk_layer/include/layer_state.hpp`, `vk_layer/include/vram_eviction.hpp`, `vk_layer/src/vram_eviction.cpp`, `vk_layer/src/dispatch_hooks.cpp`):**
   - Root cause: Recreating Xlib/Xcb surfaces on Wine's shared `Display*` caused Mesa RADV `vkCreateSwapchainKHR` (and Gamescope WSI) to call `xcb_*_reply(XGetXCBConnection(dpy))` on our IPC thread while holding exclusive `freeze_gate_`, deadlocking against Wine's X11 thread (`LockDisplay` / `XlibOwnsEventQueue` / `return_socket`).
   - Fix: `restore_instance()` now opens a private `xcb_connection_t*` (`VK_KHR_xcb_surface`, with private `XOpenDisplay` fallback) for X11/XCB surfaces on `THAW` and disconnects it cleanly on `FREEZE` / `vkDestroySurfaceKHR` / `vkDestroyInstance`.
3. **Env Order & Accurate Hung-Process `THAW` Diagnostics (`scripts/sleepymachine_wrap.py`, `daemon/src/quick_resume_daemon/criu_session.py`, `scripts/sqr_criu_helper.py`):**
   - Applied Steam's `extra_env` before constructing `CriuGameSession` so `GameProxyBundle` binds to Steam's exact Gaming Mode display.
   - Updated failed-`THAW` diagnostics to resolve the actual stuck `layer-<ns_pid>.sock` process's host PID, capture `/proc/<pid>/task/*/wchan` across threads, and run `gdb` inside the target's PID namespace via `nsenter`.
   - Rebuilt `vk_layer/build/libVkLayer_STEAM_QUICK_RESUME.so` (`0` warnings/errors), repackaged `dist/SleepyMachine-decky.zip`, and verified **47/47 Python unit tests pass**.

---

## Earlier Milestone — Gaming Mode Root-Cause Fixes, 2× Faster Sleep/Resume, Multi-Game Auto-Switch & In-Decky Verbose Log Viewer

Diagnosed every live Gaming Mode issue directly from `/tmp/sleepymachine-sess-*` and `~/.local/share/steam-quick-resume/logs/` and shipped a full-stack overhaul:

1. **Fixed Gaming Mode CRIU Dump Crash (`Error (criu/sk-netlink.c:77): netlink: The socket has data to read`) & Network/Device Snapshot Hardening (`scripts/sqr_criu_helper.py`, `vk_layer/src/sqr_dev_plugin.c`, `daemon/src/quick_resume_daemon/wayland_proxy.py`):**
   - Root cause: Steam Input / Gamescope / udev emit `NETLINK_KOBJECT_UEVENT` hotplug events into Wine (`winebus.sys` / `services.exe`) & SDL2 `AF_NETLINK` sockets; CRIU aborts if any unread bytes sit in an `AF_NETLINK` receive buffer.
   - Fix: `sqr_criu_helper.py` now drains all `AF_NETLINK` sockets across the game's process tree via Linux `pidfd_open` + `pidfd_getfd` + `MSG_DONTWAIT` right before `criu dump`, with automatic retry if a uevent races in.
   - Added `--skip-in-flight` for transient half-open network/telemetry TCP sockets + automatic `--tcp-close` fallback for broken non-Steam external TCP connections, expanded `sqr_dev_plugin.c` to handle `/dev/snd/*`, `/dev/uhid`, `/dev/rfkill`, `/dev/video*`, `/dev/media*` alongside hidraw/input/usb/uinput, bumped `SCM_RIGHTS` max fds to `128`, added `GAMESCOPE_WAYLAND_DISPLAY` proxying, and auto-reclaimed stale `/tmp/.X11-unix/X90..X199` sockets.
2. **Fixed Gaming Mode `THAW` Hang inside `[Gamescope WSI] Creating Gamescope surface` + Failed-Thaw Cleanup (`scripts/sleepymachine_wrap.py`, `daemon/src/quick_resume_daemon/criu_session.py`):**
   - Root cause: `VK_LAYER_FROG_gamescope_wsi` called `xcb_get_property_reply(XGetXCBConnection(dpy))` on our IPC thread during `THAW`, deadlocking with Wine's X11 thread after CRIU restore and timing out after 45s without killing the restored `wineserver`.
   - Fix: `sleepymachine-wrap` now sets `DISABLE_GAMESCOPE_WSI=1` by default (opt-in via `SQR_KEEP_GAMESCOPE_WSI=1`) so games render cleanly via Gamescope XWayland DRI3; on any `THAW` timeout/error, `criu_session.py` automatically captures `diag --pid <pid> --bt` thread backtraces into persistent logs and cleanly kills the stuck restored process tree so `wineserver` locks never leak.
3. **2× Faster Sleep & Resume — Double-Buffered Async DMA + Direct Per-File Compression + Zero-Wait Background Compression (`vk_layer/include/layer_state.hpp`, `vk_layer/src/vram_eviction.cpp`, `daemon/src/quick_resume_daemon/snapshot_store.py`, `criu_session.py`):**
   - Replaced zero-initializing `std::vector<uint8_t> host_backup` with C++20 `RawByteBuffer` (`make_unique_for_overwrite`), eliminating 300–700 ms of wasted zero-fill page faults on multi-GiB VRAM.
   - Upgraded VRAM eviction (`FREEZE`) and upload (`THAW`) to **double-buffered 64 MiB async pipelined DMA** (overlaps GPU DMA of chunk `N+1` with CPU `memcpy` of chunk `N`). Rebuilt `libVkLayer_STEAM_QUICK_RESUME.so` & `sqr_dev_plugin.so` cleanly via Podman (`0` warnings/errors).
   - Replaced single-threaded `tar | zstd` pipe with **direct per-file compression** (`zstd-fast` default `--fast=3 -T0`, `zstd-1`, `lz4`, and `none` instant raw mode): measured **3,796 MB/s compress (1.93× faster)** and **3,423 MB/s decompress (1.89× faster)** on 12-thread Steam Machine CPU.
   - Added **Zero-Wait Background Compression** (`background_compression=True` default): marks the game `SUSPENDED` immediately after `criu dump` closes the process and compresses in a low-priority background thread (instantly cancellable for **0 ms decompress** if resumed right away!).
4. **Fixed On-Page Gaming Mode `"Play"` → `"🌙 Resume"` Button & Library Tile Badges (`decky_plugin/src/steamPatches.tsx`):**
   - Root cause: Decky runs in Steam's hidden `SharedJSContext` window, so querying `document` missed the visible Gaming Mode `SP` window (`GamepadUIMainWindowInstance.BrowserWindow.document`).
   - Fix: `getSteamUIDocuments()` now targets `GamepadUIMainWindowInstance.BrowserWindow.document`, all `BrowserWindowInstances`, and `g_PopupManager` popups, with redundant route + SP URL/DOM detection so `"Play"` reliably becomes `"🌙 Resume"` with a cyan Quick Resume accent, floating suspend pill, and Library tile `🌙 Suspended` badges.
5. **Multi-Game Quick Resume + Xbox Series X Auto-Switch + Unmanaged Game Warning (`daemon/src/quick_resume_daemon/health_guard.py`, `scripts/sleepymachine_wrap.py`, `decky_plugin/main.py`, `decky_plugin/src/index.tsx`):**
   - Multi-game simultaneous sleep works across unlimited slots up to the NVMe quota; QAM now detects unmanaged running Steam games (e.g. games launched without enabling them in Supported Games) and displays a clear amber card with a 1-click jump to Supported Games.
   - Added **Auto-Sleep Active Game on Resume** (`auto_suspend_on_switch=True` default): clicking Resume in QAM or on a suspended game's Steam page automatically puts the currently running SleepyMachine game to sleep on NVMe before resuming the target game (and blocks with a clear warning if an unmanaged game is open).
6. **Persistent Verbose Logging + In-Decky Log Viewer, Copy-to-Clipboard & Diagnostic Report Exporter (`decky_plugin/src/LogViewerView.tsx`, `decky_plugin/main.py`):**
   - Preserves `criu-*-dump/restore.log`, `session-*.log`, `*-game.log`, `wrap-*.log`, and `decky-backend.log` under `~/.local/share/steam-quick-resume/logs/`, enables `STEAM_QUICK_RESUME_LOG=debug` when `verbose_logging=True`, and provides an in-QAM Log Viewer with error filtering, 1-click Copy (browser + `wl-copy`/`xclip`), and 1-click Full Diagnostic Report Export (`~/Desktop/SleepyMachine-Report-<ts>.txt`).
   - Verified: **46/46 Python unit tests pass**, **0 TypeScript/Rollup errors**, and rebuilt `dist/SleepyMachine-decky.zip`.

---

## Earlier Milestone — Console-Grade Safety Guards + DX12 / VKD3D-Proton / Vulkan 1.4 Hardening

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
- **Enabling games (auto-launch):** Open **SleepyMachine → Select & Filter Supported Games** and toggle ON games (e.g., `TurretGirls`, `Stardew Valley`, `DragonSword Awakening`) — automatically manages `/home/deck/Documents/VMTest/scripts/sleepymachine-wrap %command%` with Before/After backups.
- **Persistent verbose logs & reports to inspect after Gaming Mode test:**
  - All persistent logs: `~/.local/share/steam-quick-resume/logs/` (`criu-<appid>-dump/restore-*.log`, `session-<appid>-*.log`, `session-<appid>-*-game.log`, `wrap-<appid>.log`, `decky-backend.log`, `latest-report.txt`)
  - Desktop exported reports (via QAM **View, Copy & Export Logs → Export Full Report**): `~/Desktop/SleepyMachine-Report-*.txt`
  - Decky Loader logs: `~/homebrew/logs/SleepyMachine/` (or `journalctl -u plugin_loader --since today`)
  - Snapshots store: `~/.local/share/steam-quick-resume/snapshots/`
- **Things to verify in this Gaming Mode run:**
  1. **CRIU Netlink drain fix:** `TurretGirls` suspends cleanly in Gaming Mode with `0` `sk-netlink.c:77` errors, faster DMA `FREEZE`, and zero-wait background `zstd-fast` compression.
  2. **Multi-game Quick Resume + Auto-Switch:** Enable & sleep `TurretGirls`, launch `Stardew Valley`, sleep `Stardew Valley` (2 games asleep simultaneously), then test Quick Switch (resuming `TurretGirls` while `Stardew` is running auto-sleeps `Stardew` first).
  3. **Gamescope resume (`DISABLE_GAMESCOPE_WSI=1`):** Verify `TurretGirls` & `Stardew Valley` resume cleanly without hanging in `Gamescope WSI`, with live video/audio/input and window focus.
  4. **On-page `Play` → `🌙 Resume` & Library badges (`SP` window fix):** Verify the Game Details page relabels `Play` to `🌙 Resume` with cyan glow + suspended pill, and Library/Home tiles show `🌙 Suspended`.
  5. **In-Decky Log Viewer:** Open **View, Copy & Export Logs** in QAM to confirm live log browsing, error filter, clipboard copy, and Desktop report export.

---

## Latest Milestone (2026-12-24 — Disable Persistence, Native Vulkan Overlay Crash Fix & Startup-Hang Watchdog)

- **Disable Persistence & Wrapper Bypass (`sleepymachine_wrap.py`, `steam_library.py`, `steamLaunchOptions.ts`, `GameManagerView.tsx`, `decky_plugin/main.py`):**
  - Added `_is_explicitly_disabled_in_ledger()` in `scripts/sleepymachine_wrap.py` so any game marked `enabled: false` in `managed_launch_options.json` immediately bypasses SleepyMachine and launches untouched even if Steam's async `SetAppLaunchOptions("")` lagged, failed, or Steam reverted `localconfig.vdf`.
  - Updated `SteamLibraryScanner.scan_installed_games()` to honor `rec.enabled == False` while preserving `has_wrapper_in_steam=True` so Decky UI shows a `"Wrapper Bypassed in Steam"` pill + 1-click **"Remove Stale Wrapper from Steam"** button.
  - Added `applyAndVerifySteamLaunchOptions()` (polls `RegisterForAppDetails` with retry), replaced single `busyAppId` with per-game `busyAppIds` + `bulkBusy` so rapid toggles never drop clicks, stopped rolling back disables on Steam IPC lag, and added `decky-backend.log` audit logging for enable/disable/rollback calls.
- **Native Linux Vulkan Overlay Crash Fix (`sleepymachine_wrap.py`):**
  - Root-caused and reproduced deterministic `SIGSEGV` in `steamoverlayvulkanlayer.so` (offset `0x230`) on native Linux Vulkan games (e.g., Godot 4 `Pathogenic`): `DISABLE_VK_LAYER_VALVE_steam_overlay_1=1` was previously only set inside `if is_proton:`.
  - Moved `DISABLE_VK_LAYER_VALVE_steam_overlay_1=1` + `pop("ENABLE_VK_LAYER_VALVE_steam_overlay_1")` to apply to ALL CRIU-wrapped games (Native Linux and Proton) and cleared stale `systemd --user` display/overlay env keys absent from Steam's launch env.
- **Proxy Hardening & Startup-Hang Diagnostics (`x11_protocol.py`, `pulse_protocol.py`, `criu_session.py`, `decky_plugin/main.py`):**
  - Guarded X11 & PulseAudio same-boot observer hooks (`_observe_c2u_locked` / `_observe_u2c_locked`) with `try/except Exception` so malformed or unexpected packets can never kill a proxy thread or block raw forwarding.
  - Added a 60s startup watch window in `CriuGameSession.launch()`, automatic `refresh_primary_layer_socket()` when `sc == 0` (preventing monitoring from staying stuck on `explorer.exe`), and automatic `sc=0` startup-hang detection (`0` X11/Pulse activity + `< 2%` tree CPU for `>= 12s`) that captures `gdb` backtraces on the heaviest game process into persistent logs and diagnostic reports (`max_lines=220`).
- **Verification:** `94` Python unit tests (`93` passed, `1` sandbox-skipped `unshare`), `decky_plugin` frontend built cleanly (`npm run build`), and `dist/SleepyMachine-decky.zip` repackaged.

---

## Latest Milestone (2026-12-24 — 32-bit Compat `userfaultfd` Seccomp Fix & Reboot IPv6/IPv4 TCP Restore)

- **32-bit (`compat`) Wine `userfaultfd` CRIU Dump Fix (`scripts/sqr_criu_helper.py`):**
  - Root-caused `RS:Dragonwilds` suspend failure (`criu dump` rc=1): 64-bit `LD_PRELOAD` (`libsqr_steam_shim.so`) cannot load into 32-bit (`compat`/WoW64) Wine helper processes (e.g. PID 97), so 32-bit Wine opened `anon_inode:[userfaultfd]`.
  - Installed a 10-instruction kernel `SECCOMP_MODE_FILTER` in `_cmd_launch()` when `SQR_DISABLE_USERFAULTFD=1` blocking `SYS_userfaultfd` on BOTH `x86_64` (`323`) and `i386` (`374`) with `EPERM`, inherited across every 64-bit and 32-bit child process. Verified live end-to-end with `criu dump` (27 ms) and `criu restore` (21 ms).
- **Post-Reboot Rotated IPv6/IPv4 TCP Restore Fix (`scripts/sqr_criu_helper.py`, `criu_session.py`):**
  - Root-caused `Pathogenic` cold-boot reboot resume failure (`Error (soccr/soccr.c:499): Can't bind inet socket back: Cannot assign requested address` on a pre-reboot RFC 4941 IPv6 privacy address `2605:...` used by Sentry telemetry).
  - Temporarily enables `net.ipv4.ip_nonlocal_bind=1` and `net.ipv6.ip_nonlocal_bind=1` during `--tcp-established` `criu restore` (restoring original sysctl values in `finally`), preserving live `127.0.0.1` `SteamIpcProxy` sockets while letting rotated pre-reboot IPv4/IPv6 sockets restore cleanly.
  - Added automatic single `--tcp-close` retry in `CriuGameSession.resume_from_disk()` if `criu restore` still hits any external TCP/inet error (e.g. port collision or offline network after reboot).
- **Stale Snapshot Cleanup on Failed Cold-Boot Auto-Resume (`scripts/sleepymachine_wrap.py`):**
  - Discards `cold_slot_id` before falling back to a fresh launch when cold-boot auto-resume fails or times out so Decky never displays a phantom suspended snapshot after exiting the fresh game.
- **Verification:** `95` Python unit tests (`94` ok, `1` sandbox-skipped `unshare`), live CRIU seccomp dump/restore + sysctl restoration verified, and `dist/SleepyMachine-decky.zip` repackaged.

---

## Latest Milestone (2026-12-24 — Cold-Boot D-Bus Keepalive, Multi-Cycle Restore PID Bump & X11 RENDER Translation)

- **Native Linux / Godot `libdbus-1` Cold-Boot `_exit(1)` Fix (`wayland_proxy.py`, `criu_session.py`):**
  - Root-caused `Pathogenic` cold-boot failure (`Layer THAW IPC failed: [Errno 111] Connection refused` 30ms after `criu restore` succeeded): `prepare_restore_inherit_fds()` closed `peer_end` on missing cold-boot `dbus_session` / `dbus_system` socketpairs, causing `libdbus-1`'s default `exit_on_disconnect=TRUE` to call `_exit(1)` immediately on wake-up.
  - Added `dumped_keepalive_inodes` tracking for `dbus_session`/`dbus_system` in `CriuGameSession` + `reboot_state.json` and `keepalive_inodes` support in `GameProxyBundle.prepare_restore_inherit_fds()` (holding `peer_end` open in `_held_idle_peers` until `stop_all()` so `libdbus-1` never sees EOF).
- **Multi-Cycle CRIU Restore PID Collision & Timeout Leak Fix (`scripts/sqr_criu_helper.py`):**
  - Dynamically computes `criu_start_pid = max(20000, max_img_pid + 500)` from `core-*.img` so repeated suspend/resume cycles never run `criu restore` at a PID below restored threads/zombies.
  - Kills `os.killpg(proc.pid, signal.SIGKILL)` whenever `criu restore` fails or times out so hung restore trees never leak multi-GiB RAM.
- **X11 Cold-Boot `RENDER` Cursor/Picture Translation & Prioritized Stall Diagnostics (`x11_protocol.py`, `scripts/sqr_criu_helper.py`):**
  - Added full `RENDER` extension XID translation (`CreatePicture`, `CreateCursor`, `Composite`, `CreateAnimCursor`, etc.) and exception guards on cold-boot translation paths, plus `buf[0] & 0x7F` framing for `SendEvent`-flagged GenericEvents.
  - Upgraded `_cmd_diag` (`--bt`) to prioritize `Thread 1`, running (`R`) threads, and `winex11`/`libX11`/`pthread_mutex_lock`/`dxvk-submit` threads ahead of idle `dxvk-shader-*` worker pools so any future menu/input freeze pinpoints the exact mutex holder immediately.
- **Verification:** `96` Python unit tests (`95` ok, `1` sandbox-skipped `unshare`) and `dist/SleepyMachine-decky.zip` repackaged.

---

## Latest Milestone (2026-12-24 — Startup-Hang Watchdog Fix, Full Wine Tree Diagnostics & Wrapper Env Ordering)

- **Fresh-Boot Gaming Mode Proton Startup Hang Investigation (`RS:Dragonwilds` `1374490`):**
  - Confirmed `Pathogenic` (`3808690`) cold-boot resume works cleanly after full reboot, and disabling `RS:Dragonwilds` in SleepyMachine immediately lets it launch cleanly.
  - Diffed failing `RS:Dragonwilds` runs (`18:35`, `18:38`, `18:40`) against succeeding runs (`17:48` Gaming Mode, `18:40` without SleepyMachine, `18:49` Desktop Mode, plus 4 nested `gamescope` runs including `2560x1440@240`, `Pathogenic` suspended on `:90`, full `gamescope-environment`, `ibus-x11`, and `MANGOHUD=1`). Every Desktop Mode and nested `gamescope` launch succeeded; the deterministic `sc=0` / `vram=16MiB` / `rss=1503MiB` / `LogInit: XR: Mobile Multiview is Disabled` deadlock only reproduces on a fresh boot directly into Gaming Mode.
  - **Root cause of missing stall backtraces:** `CriuGameSession._monitor_loop()` gated startup-hang detection on `cpu_pct < 2.0`, which never fired because UE5/Wine background heartbeat threads idle at `3.5–7.9%` CPU while the main thread is deadlocked.
- **Fixes Implemented (`criu_session.py`, `scripts/sqr_criu_helper.py`, `scripts/sleepymachine_wrap.py`):**
  - Replaced `cpu_pct < 2.0` with `is_startup_hang_sample()` (`sc == 0`, `pres == 0`, `x11 == 0`, `pulse == 0`, `cpu_pct < 20.0`, static `vram_mib`, and `< 5 MiB` `rss_mib` drift for `>= 10s`) and extended `_startup_watch_until` to `120s`.
  - Upgraded `_capture_live_stall_diag()` and `sqr_criu_helper.py diag --bt` to log full proxy channel queues (`LIVE STALL PROXIES`), every process in the namespace tree (`LIVE STALL TREE`), sanitized launch env (`LIVE STALL LAUNCH ENV`), prioritized `gdb --bt` (including `win32u`, `XOpenIM`/`XIM`, `libdbus`, `libudev`, `winebus`, `server_call`, `FT_`/`FcConfig`), open special fds (`special_fds`), and sibling Wine helpers (`wineserver`, `explorer.exe`, `xalia.exe`, `services.exe`).
  - Fixed `_serve_session()` in `scripts/sleepymachine_wrap.py` to apply `extra_env` to `os.environ` *before* constructing `SnapshotStore(store_dir)` so `STEAM_QUICK_RESUME_STORE` overrides are honored.
- **Verification:** `97` Python unit tests (`96` ok, `1` sandbox-skipped `unshare`) and `dist/SleepyMachine-decky.zip` repackaged.
