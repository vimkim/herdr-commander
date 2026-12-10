#!/usr/bin/env bash
# Fail unless the current directory is the primary checkout on branch main.
# Usage: scripts/require-main-checkout.sh
set -euo pipefail

test -d .git || { echo "Run just sync from the primary checkout, not a task worktree." >&2; exit 1; }
test "$(git branch --show-current)" = main || { echo "Run just sync from main." >&2; exit 1; }
