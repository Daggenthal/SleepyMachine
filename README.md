# 🌙 SleepyMachine

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**SleepyMachine** brings Xbox Series X-style **Quick Resume** to **stock, read-only SteamOS** (Steam Deck & Steam Machine): checkpoints a running game's CPU, RAM, and GPU/VRAM state to compressed NVMe storage, completely closes the game process (**0 B RAM, 0 B VRAM**, window vanished from screen & taskbar, Steam flipped cleanly to **Not Playing**), and resumes it later right where you left off — even mid-action — at **100% FPS parity** without disabling `steamos-readonly`.

🔗 **Repository:** [https://github.com/Daggenthal/SleepyMachine](https://github.com/Daggenthal/SleepyMachine)  
📖 **Complete engineering guide, dead ends, benchmarks & credits:** [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md)  
📋 **Technical specification:** [HANDOFF.md](HANDOFF.md) • **Live status:** [PROGRESS.md](PROGRESS.md) • **License:** [LICENSE](LICENSE) (MIT)

---

## Verified Highlights (RADV NAVI33, 4K `3840×2160`, Micron 2500 NVMe)

| Benchmark | Pre-Suspend | Suspend to NVMe | Snapshot Size (`zstd-1`) | Full Resume | Post-Resume |
|---|---|---|---|---|---|
| **`vkcube`** (240 Hz Wayland) | 239.9 FPS | 44.0 ms | `3.03 → 0.30 MiB` (`9.97×`) | **52.2 ms** | **239.9 FPS (100.0%)** |
| **Stardew Valley** (4K Native + Zink + `SteamIpcProxy`) | 60.0 FPS | 1.80 s (`0 B` RAM/VRAM) | `848.7 → 376.4 MiB` (`2.25×`) | **970.5 ms** (1st frame: 1.11 s) | **60.0 FPS (100.0%)** + audio + Steam reconnect |
| **Stardew Valley** (4K Native + Zink, Cycle 2) | 60.0 FPS | 1.83 s (`0 B` RAM/VRAM) | `376.5 MiB` (`2.41×`) | **1.06 s** (1st frame: 1.17 s) | **60.0 FPS (100.0%)**, 0 GPU faults |
| **64 MiB VRAM Integrity** (`vk13`) | — | 64 MiB device-local | — | — | **16,777,216 / 16,777,216 words bit-exact** |

---

## Repository Layout

```text
├── LICENSE             MIT License
├── docs/               Complete architecture guide, dead ends, stats & credits
├── common/             Shared C/Python IPC protocol header
├── vk_layer/           VK_LAYER_STEAM_QUICK_RESUME Vulkan 1.0–1.4 implicit layer (C/C++)
├── daemon/             CRIU session manager, multi-channel proxies, X11 hide/show,
│                       NVMe compression/quota store, VRAM monitor & Anti-Cheat Guardrail (Python)
├── decky_plugin/       Decky Loader QAM plugin UI (TypeScript/React) + Python backend
├── scripts/            Podman builder, Desktop Live Tester, CRIU helper & Decky installer
└── tests/              Unit tests (27/27) + end-to-end vkcube & Stardew Valley CRIU harnesses
```

---

## Quick Start on SteamOS

### 1. Build `VK_LAYER_STEAM_QUICK_RESUME` (No Root, Keeps SteamOS Read-Only)
Compiles inside a reproducible Podman container (`Ubuntu 24.04` + GCC 13 + Vulkan headers, ABI-compatible with SteamOS's glibc 2.43):
```bash
./scripts/build_layer.sh
```

### 2. Launch Directly From Steam (Preserves Steam Overlay, Steam Recording & Proton!)
Paste this into **any** Native Linux or Proton game's Steam Properties → **Launch Options** (add `SQR_USE_ZINK=1 ` in front for native OpenGL titles like Stardew Valley):
```bash
/home/deck/Documents/SleepyMachine/scripts/sleepymachine-wrap %command%
```
Then launch the game from Steam normally — SleepyMachine's Desktop Tester & Decky QAM auto-detect it as **`[STEAM CRIU ★]`**!

### 3. Or Try Full CRIU Close-and-Reopen in Desktop Mode
Authorize the local privileged CRIU helper once (removable anytime with `sudo ./scripts/disable_dev_sudoers.sh`):
```bash
sudo ./scripts/enable_dev_sudoers.sh
python3 ./scripts/quick_resume_desktop.py
```
Pick a game (Native games launch directly; Proton games copy the `sleepymachine-wrap` launch options and launch via Steam), then click **❄ SUSPEND TO DISK (CLOSE)** → **🔥 RESUME FROM DISK (REOPEN)**!

### 4. Install the Decky Loader QAM Plugin (Gaming Mode)
```bash
sudo ./scripts/install_decky_plugin.sh
```

### 5. Run Automated Tests
```bash
# Unit test suite (27 tests, no root required)
python3 -m unittest discover -s tests -v

# Full CRIU checkpoint/restore on vkcube (240 FPS Wayland)
sudo ./tests/run_criu_cycle.sh

# Full CRIU close-and-reopen on Stardew Valley (4K via Mesa Zink)
python3 ./tests/run_stardew_criu.py
```

---

## Key Features & Safety Guardrails
- **Clean Steam Playtime Tracking (`SteamIpcProxy`):** Uses a tiny `LD_PRELOAD` redirector (`libsqr_steam_shim.so`) + ephemeral host-PID sentinel to disconnect from Steam on suspend (so Steam stops counting playtime and marks the game **Not Playing**) and transparently replays the Steamworks handshake on resume (~30–80 ms). See [docs/HOW_IT_WORKS.md §5](docs/HOW_IT_WORKS.md#5-steamworks-playtime--reconnect-steamipcproxy).
- **Anti-Cheat Titles:** Intentionally blocked by `AntiCheatGuard` to protect user accounts.

## License & Credits
Licensed under the **MIT License** ([LICENSE](LICENSE)). See [docs/HOW_IT_WORKS.md §6](docs/HOW_IT_WORKS.md#6-credits--open-source-attributions) for full credits and open-source attributions.
