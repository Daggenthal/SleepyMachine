#!/usr/bin/env bash
# Privileged CRIU helper wrapper for SteamOS Quick Resume.
# Authorized cleanly via /etc/sudoers.d/z-sqr-test (see scripts/enable_dev_sudoers.sh)
# or executed directly as root inside Decky Loader.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "${REPO_ROOT}/scripts/sqr_criu_helper.py" "$@"
