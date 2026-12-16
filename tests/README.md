# Tests & Verification Harness (`tests/`)

## Unit Tests (Run directly on SteamOS host)

```bash
python3 -m unittest discover -s tests -v
```

Covers:
- `test_ipc_roundtrip.py` — Validates binary protocol framing (`common/ipc_protocol.h`) and Unix socket `PING`, `GET_STATUS`, `FREEZE`, `THAW` roundtrips.
- `test_anticheat_guard.py` — Validates mandatory pre-flight anti-cheat detection (EAC, BattlEye, GameGuard, Vanguard, XignCode, AreWeAntiCheatYet, allowlist/blocklist precedence).
- `test_vram_monitor.py` — Validates dynamic `/sys/class/drm/card*/device/mem_info_vram_used` and `/proc/meminfo` parsing.

## Milestone 1/2 Target Harness (`run_vkcube_masked.sh`)

Launches `vkcube` inside a `bwrap` mount namespace with `/sys/kernel/tracing` masked (preventing Mesa/RADV from opening `trace_marker`) and `VK_LAYER_STEAM_QUICK_RESUME` enabled:

```bash
./tests/run_vkcube_masked.sh
```

Once running, query or freeze it from another terminal:

```bash
PYTHONPATH=daemon/src python3 -m quick_resume_daemon.cli status --pid <vkcube_pid>
PYTHONPATH=daemon/src python3 -m quick_resume_daemon.cli freeze --pid <vkcube_pid>
```
