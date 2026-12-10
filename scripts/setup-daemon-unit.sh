#!/usr/bin/env bash
# Render ~/.config/systemd/user/herdr-commander-auto.service idempotently
# without starting it, then reload the systemd user manager.
# Usage: scripts/setup-daemon-unit.sh
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
hcmd_bin="$(command -v hcmd || true)"
if [ -z "$hcmd_bin" ]; then
    echo "hcmd not found on PATH. Run 'just sync' from main first." >&2
    exit 1
fi
cfg_home="${XDG_CONFIG_HOME:-$HOME/.config}"
state_home="${XDG_STATE_HOME:-$HOME/.local/state}"
herdr_sock="${HERDR_SOCKET_PATH:-$cfg_home/herdr/herdr.sock}"
unit_dir="$cfg_home/systemd/user"
unit_path="$unit_dir/herdr-commander-auto.service"
template="$repo_root/assets/systemd/herdr-commander-auto.service.in"
mkdir -p "$unit_dir" "$state_home/herdr-commander"
tmp_unit="$(mktemp "${unit_dir}/.herdr-commander-auto.XXXXXX")"
trap 'rm -f "${tmp_unit:?}"' EXIT
path_entries="$HOME/.local/bin:$HOME/.config/my-scripts/bin:$HOME/.local/share/mise/shims:$HOME/.gemini/antigravity-cli/bin:/usr/local/bin:/usr/bin:/bin"
HCMD_BIN="$hcmd_bin" HERDR_SOCKET="$herdr_sock" XDG_CONFIG_HOME="$cfg_home" XDG_STATE_HOME="$state_home" PATH_ENV="$path_entries" \
    python3 -c '
import os, pathlib, sys
tpl = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
out = (
    tpl.replace("@HCMD_BIN@", os.environ["HCMD_BIN"])
    .replace("@HERDR_SOCKET@", os.environ["HERDR_SOCKET"])
    .replace("@XDG_CONFIG_HOME@", os.environ["XDG_CONFIG_HOME"])
    .replace("@XDG_STATE_HOME@", os.environ["XDG_STATE_HOME"])
    .replace("@PATH_ENV@", os.environ["PATH_ENV"])
)
pathlib.Path(sys.argv[2]).write_text(out, encoding="utf-8")
' "$template" "$tmp_unit"
mv "$tmp_unit" "$unit_path"
systemctl --user daemon-reload
printf 'Installed systemd user unit -> %s\n' "$unit_path"
printf 'Next: just daemon::doctor && just daemon::enable && just daemon::up\n'
