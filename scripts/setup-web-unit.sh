#!/usr/bin/env bash
# Render assets/systemd/herdr-commander-web.service.in into the systemd user directory
# and reload systemd without starting the service.
# Usage: scripts/setup-web-unit.sh [port]
set -euo pipefail

port="${1:-8776}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
unit="$unit_dir/herdr-commander-web.service"
just_bin="$(command -v just)" || { echo "setup: 'just' not found in PATH" >&2; exit 1; }
uv_bin="$(command -v uv)" || { echo "setup: 'uv' not found in PATH" >&2; exit 1; }
path="$(dirname "$uv_bin"):$(dirname "$just_bin"):$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

mkdir -p "$unit_dir"
tmp="$(mktemp "$unit_dir/.herdr-commander-web.XXXXXX")"
trap 'rm -f "${tmp:?}"' EXIT
sed -e "s|@REPO@|$repo|g" -e "s|@JUST@|$just_bin|g" -e "s|@PATH@|$path|g" -e "s|@PORT@|$port|g" \
    "$repo/assets/systemd/herdr-commander-web.service.in" > "$tmp"

if [[ -f "$unit" ]] && cmp -s "$tmp" "$unit"; then
    echo "setup: $unit is up to date"
else
    mv "$tmp" "$unit"
    echo "setup: wrote $unit"
fi
systemctl --user daemon-reload
(cd "$repo" && uv run --locked --quiet hcmd-web --init-token)
echo "setup: registered herdr-commander-web.service. Run 'just up' to start it and enable it at boot."
