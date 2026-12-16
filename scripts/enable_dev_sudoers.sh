#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

TMP_FILE="$(mktemp)"
cat <<'EOF' > "${TMP_FILE}"
deck ALL=(root) NOPASSWD: /home/deck/Documents/VMTest/tests/run_criu_cycle.sh
deck ALL=(root) NOPASSWD: /home/deck/Documents/VMTest/scripts/sqr_criu_helper.sh
EOF

visudo -cf "${TMP_FILE}"
rm -f /etc/sudoers.d/sqr-test
install -m 0440 -o root -g root "${TMP_FILE}" /etc/sudoers.d/z-sqr-test
rm -f "${TMP_FILE}"
echo "Installed /etc/sudoers.d/z-sqr-test (sorts after wheel; remove anytime with: sudo ./scripts/disable_dev_sudoers.sh)"
