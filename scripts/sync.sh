#!/usr/bin/env bash
# Post-pull update for main checkout and daily-update-cubrid-dev2.
# Installs locked dependencies, CLI tools, and bundled skills, then restarts
# already-running systemd user units without altering stopped units or unit files.
# Usage: scripts/sync.sh
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"

scripts/require-main-checkout.sh
uv sync --locked
just hcmd::install
scripts/install-skills.sh

for unit in herdr-commander-web.service herdr-commander-auto.service; do
    if systemctl --user is-active --quiet -- "$unit"; then
        systemctl --user restart -- "$unit"
        if ! systemctl --user is-active --quiet -- "$unit"; then
            echo "sync: $unit did not come back after restart" >&2
            exit 1
        fi
        echo "sync: restarted $unit"
    else
        echo "sync: $unit is not running; left stopped"
    fi
done
