#!/usr/bin/env bash
# Show the local checkout's hcmd version and the installed hcmd version and path.
# Usage: scripts/show-version.sh
set -euo pipefail

printf 'local:     '
uv run hcmd --version
if command -v hcmd >/dev/null 2>&1; then
    printf 'installed: %s (%s)\n' "$(hcmd --version)" "$(command -v hcmd)"
else
    echo 'installed: not found on PATH'
fi
