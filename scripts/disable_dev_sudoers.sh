#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

rm -f /etc/sudoers.d/sqr-test /etc/sudoers.d/z-sqr-test
echo "Removed Quick Resume dev sudoers rule"
