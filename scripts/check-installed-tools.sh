#!/usr/bin/env bash
# Smoke-check that every installed herdr-commander entry point runs.
# Usage: scripts/check-installed-tools.sh
set -euo pipefail

for tool in herdr-commander hcmd hcmd-auto hcmd-web hss; do
    "$tool" --help >/dev/null
done
