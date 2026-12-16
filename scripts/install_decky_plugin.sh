#!/usr/bin/env bash
set -euo pipefail

# Packages the built Decky Loader plugin + daemon py_modules into a self-contained
# directory and installs it into ~/homebrew/plugins/steamos-quick-resume (run with sudo).

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGIN_SRC="${ROOT_DIR}/decky_plugin"
TARGET_DIR="${1:-/home/deck/homebrew/plugins/steamos-quick-resume}"

if [[ ! -f "${PLUGIN_SRC}/dist/index.js" ]]; then
  echo "Building Decky plugin frontend first..."
  npm --prefix "${PLUGIN_SRC}" run build
fi

echo "Installing SteamOS Quick Resume Decky plugin -> ${TARGET_DIR}"
mkdir -p "${TARGET_DIR}/dist" "${TARGET_DIR}/py_modules"
cp "${PLUGIN_SRC}/plugin.json" "${PLUGIN_SRC}/package.json" "${PLUGIN_SRC}/main.py" "${TARGET_DIR}/"
cp "${PLUGIN_SRC}/dist/index.js" "${TARGET_DIR}/dist/"
rm -rf "${TARGET_DIR}/py_modules/quick_resume_daemon"
cp -r "${ROOT_DIR}/daemon/src/quick_resume_daemon" "${TARGET_DIR}/py_modules/"

echo "Installed successfully!"
echo "Restart Decky Loader (sudo systemctl restart plugin_loader) to load SteamOS Quick Resume in the QAM."
