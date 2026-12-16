#!/usr/bin/env bash
# End-to-end Milestone 2 + 3 + 4 CRIU dump/restore verification on vkcube.
# Requires root for `criu dump` / `criu restore`:
#   sudo ./tests/run_criu_cycle.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "${REPO_ROOT}/tests/run_criu_cycle.py" "$@"
