#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAYER_BUILD_DIR="${SQR_LAYER_BUILD_DIR:-${REPO_ROOT}/vk_layer/build}"
MANIFEST_FILE="${LAYER_BUILD_DIR}/VkLayer_STEAM_QUICK_RESUME.json"

if [[ ! -f "${MANIFEST_FILE}" ]]; then
    echo "Warning: ${MANIFEST_FILE} not found. Build vk_layer first (see README.md)." >&2
    echo "Launching vkcube with /sys/kernel/tracing masked anyway for mount-namespace verification." >&2
else
    export VK_ADD_IMPLICIT_LAYER_PATH="${LAYER_BUILD_DIR}${VK_ADD_IMPLICIT_LAYER_PATH:+:${VK_ADD_IMPLICIT_LAYER_PATH}}"
fi

export STEAM_QUICK_RESUME=1
export STEAM_QUICK_RESUME_LOG="${STEAM_QUICK_RESUME_LOG:-debug}"
unset STEAM_QUICK_RESUME_DISABLE || true

echo "Launching vkcube inside bwrap with /sys/kernel/tracing masked..."
exec bwrap \
    --dev-bind / / \
    --tmpfs /sys/kernel/tracing \
    -- \
    vkcube "$@"
