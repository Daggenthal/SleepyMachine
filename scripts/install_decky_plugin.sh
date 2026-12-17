#!/usr/bin/env bash
set -euo pipefail

# Builds and packages the SleepyMachine Decky Loader plugin.
#
# End-user / zero-sudo mode (recommended — same format as the Decky Store):
#   ./scripts/install_decky_plugin.sh --zip
#   Then in Gaming Mode: Decky -> Settings -> Developer -> Install Plugin from ZIP
#   and pick: dist/SleepyMachine-decky.zip  (Decky's own service extracts it with zero sudo!)
#
# Direct local-dev install mode (copies directly into ~/homebrew/plugins/SleepyMachine):
#   ./scripts/install_decky_plugin.sh [target_dir]

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGIN_SRC="${ROOT_DIR}/decky_plugin"
DIST_DIR="${ROOT_DIR}/dist"
ZIP_OUT="${DIST_DIR}/SleepyMachine-decky.zip"
ZIP_ONLY=0
TARGET_DIR="${HOME}/homebrew/plugins/SleepyMachine"

for arg in "$@"; do
  case "${arg}" in
    --zip)
      ZIP_ONLY=1
      ;;
    -h|--help)
      echo "Usage: $0 [--zip] [target_dir]"
      echo "  --zip        Build dist/SleepyMachine-decky.zip only (zero sudo; install via Decky UI)."
      echo "  target_dir   Optional install destination (default: ~/homebrew/plugins/SleepyMachine)."
      exit 0
      ;;
    *)
      TARGET_DIR="${arg}"
      ;;
  esac
done

# 1. Always build frontend as the normal user (never create root-owned files in the repo)
if [[ ! -f "${PLUGIN_SRC}/dist/index.js" ]] || \
   find "${PLUGIN_SRC}/src" -type f -newer "${PLUGIN_SRC}/dist/index.js" | grep -q .; then
  echo "Building SleepyMachine Decky plugin frontend..."
  npm --prefix "${PLUGIN_SRC}" run build
fi

# 2. Assemble clean staging tree & create a standard Decky Store / Install-from-ZIP archive (zero sudo)
STAGE_ROOT="$(mktemp -d)"
trap 'rm -rf "${STAGE_ROOT}"' EXIT
STAGE_PLUGIN="${STAGE_ROOT}/SleepyMachine"
mkdir -p "${STAGE_PLUGIN}/dist" "${STAGE_PLUGIN}/py_modules"
cp "${PLUGIN_SRC}/plugin.json" "${PLUGIN_SRC}/package.json" "${PLUGIN_SRC}/main.py" "${STAGE_PLUGIN}/"
cp "${PLUGIN_SRC}/dist/index.js" "${STAGE_PLUGIN}/dist/"
cp -r "${ROOT_DIR}/daemon/src/quick_resume_daemon" "${STAGE_PLUGIN}/py_modules/"
printf '%s\n' "${ROOT_DIR}/scripts/sleepymachine-wrap" > "${STAGE_PLUGIN}/wrapper_path.txt"
# Strip __pycache__ from staged bundle
find "${STAGE_PLUGIN}" -type d -name "__pycache__" -exec rm -rf {} +

mkdir -p "${DIST_DIR}"
python3 - "${STAGE_ROOT}" "${ZIP_OUT}" <<'PY'
import os, sys, zipfile
from pathlib import Path

stage_root = Path(sys.argv[1])
zip_out = Path(sys.argv[2])
with zipfile.ZipFile(zip_out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(stage_root.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(stage_root).as_posix())
PY

echo "Packaged Decky ZIP (zero-sudo install): ${ZIP_OUT}"

if [[ "${ZIP_ONLY}" -eq 1 ]]; then
  echo ""
  echo "To install without sudo in Gaming Mode:"
  echo "  Decky -> Settings (gear icon) -> Developer -> Install Plugin from ZIP"
  echo "  Select: ${ZIP_OUT}"
  exit 0
fi

# 3. Direct copy into ~/homebrew/plugins (Decky owns ~/homebrew/plugins as root:root)
PARENT_DIR="$(dirname "${TARGET_DIR}")"
if [[ -w "${TARGET_DIR}" ]] || ([[ ! -e "${TARGET_DIR}" ]] && [[ -w "${PARENT_DIR}" ]]); then
  rm -rf "${TARGET_DIR}"
  cp -r "${STAGE_PLUGIN}" "${TARGET_DIR}"
  echo "Installed directly to ${TARGET_DIR} (no sudo needed)."
else
  echo ""
  echo "Note: ${PARENT_DIR} is owned by root (Decky Loader's plugin_loader runs as root)."
  echo "  - For end users (no sudo): install ${ZIP_OUT} via Decky -> Settings -> Developer -> Install Plugin from ZIP."
  echo "  - For direct dev install now: requesting sudo only for the copy into ${TARGET_DIR}..."
  if [[ -t 0 ]]; then
    sudo rm -rf "${TARGET_DIR}"
    sudo cp -r "${STAGE_PLUGIN}" "${TARGET_DIR}"
    echo "Installed to ${TARGET_DIR}."
    echo "Restarting Decky Loader (plugin_loader)..."
    sudo systemctl restart plugin_loader && echo "Decky Loader restarted! Open the QAM to see SleepyMachine."
  else
    echo "Non-interactive shell — skipping sudo copy. Install ${ZIP_OUT} via Decky UI or run interactively."
    exit 0
  fi
fi
