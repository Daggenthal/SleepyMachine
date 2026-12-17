#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACTION="${1:-enable}"

chmod +x "${REPO_ROOT}/scripts/sleepymachine-power-hook.py"

if [[ "${ACTION}" == "disable" ]]; then
    ENABLE_PY="False"
else
    ENABLE_PY="True"
fi

PYTHONPATH="${REPO_ROOT}/daemon/src" python3 - <<PY
from pathlib import Path
from quick_resume_daemon.power_guard import install_power_hooks

res = install_power_hooks(
    hook_script=Path("${REPO_ROOT}/scripts/sleepymachine-power-hook.py"),
    enable=${ENABLE_PY},
)
print("Power hooks status:", res)
PY
