#!/usr/bin/env bash
# Check prerequisites for serving the hcmd auto status website. Exits nonzero on failure.
# Usage: scripts/doctor-web.sh [host] [port]
set -uo pipefail

host="${1:-192.168.4.2}"
port="${2:-8776}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/herdr-commander-web.service"
db_path="${XDG_STATE_HOME:-$HOME/.local/state}/herdr-commander/auto.db"
token_path="${HCMD_WEB_TOKEN_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/herdr-commander/web-token}"
failed=0

ok()   { printf 'ok    %s\n' "$1"; }
warn() { printf 'warn  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n      fix: %s\n' "$1" "$2"; failed=1; }

command -v uv >/dev/null && ok "uv $(uv --version | cut -d' ' -f2)" || fail "uv not found" "install uv: https://docs.astral.sh/uv/"
command -v just >/dev/null && ok "just $(just --version | cut -d' ' -f2)" || fail "just not found" "install just"

if (cd "$repo" && uv run --locked --quiet hcmd-web --help >/dev/null 2>&1); then
    ok "hcmd-web runnable via uv --locked"
else
    fail "hcmd-web failed under uv run --locked" "run 'uv sync --locked' in $repo"
fi

if [[ -f "$repo/docs/architecture.html" ]]; then
    ok "docs/architecture.html present"
else
    fail "docs/architecture.html missing" "run 'just docs'"
fi

if ip -4 -o addr show | grep -q "inet $host/"; then
    ok "$host is assigned to this host"
else
    fail "$host is not assigned to this host" "run on dev2 or override dev2_host"
fi

listener="$(ss -Hltnp "sport = :$port" 2>/dev/null)"
if [[ -z "$listener" ]]; then
    ok "port $port is free"
elif systemctl --user is-active --quiet herdr-commander-web.service; then
    ok "port $port is held by herdr-commander-web.service"
else
    fail "port $port is used by another process: $listener" "stop that process or override PORT"
fi

if [[ -r "$db_path" ]]; then
    ok "auto.db readable ($db_path)"
else
    warn "auto.db not found yet at $db_path (website will show uninitialized state)"
fi

if [[ -s "$token_path" ]]; then
    ok "write token configured ($token_path)"
else
    warn "write token missing at $token_path. Run 'just setup' or 'just init-token'"
fi

if [[ -f "$unit" ]]; then
    ok "unit registered: $unit"
else
    warn "unit not registered. Run 'just setup'"
fi

if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" == yes ]]; then
    ok "linger is on"
else
    warn "linger is off. Run 'loginctl enable-linger $USER' for reboot survival"
fi

exit "$failed"
