#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_USER="${SUDO_USER:-$(id -un)}"

TMP_FILE="$(mktemp)"
cat <<EOF > "${TMP_FILE}"
${TARGET_USER} ALL=(root) NOPASSWD: ${REPO_ROOT}/tests/run_criu_cycle.sh
${TARGET_USER} ALL=(root) NOPASSWD: ${REPO_ROOT}/scripts/sqr_criu_helper.sh
EOF

visudo -cf "${TMP_FILE}"
rm -f /etc/sudoers.d/sqr-test
install -m 0440 -o root -g root "${TMP_FILE}" /etc/sudoers.d/z-sqr-test
rm -f "${TMP_FILE}"
echo "Installed /etc/sudoers.d/z-sqr-test for ${TARGET_USER} -> ${REPO_ROOT} (remove anytime with: sudo ./scripts/disable_dev_sudoers.sh)"
