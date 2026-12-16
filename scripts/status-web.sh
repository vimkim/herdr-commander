#!/usr/bin/env bash
# Read-only status check for herdr-commander-web.service and HTTP endpoint. Exits 0 when stopped.
# Usage: scripts/status-web.sh [host] [port] [unit]
set -uo pipefail

host="${1:-192.168.4.2}"
port="${2:-8776}"
unit="${3:-herdr-commander-web.service}"

systemctl --user show "$unit" --property=LoadState,ActiveState,SubState,MainPID,UnitFileState | sed 's/^/  /'
if body="$(curl -fsS -m 5 "http://$host:$port/api/status" 2>/dev/null)"; then
    printf '%s' "$body" | python3 -c '
import json, sys
d = json.load(sys.stdin)
s = d.get("summary", {})
print(
    f"  http://'"$host:$port"'/  mode={d.get(\"effective_mode\")} "
    f"daemon_running={d.get(\"daemon_running\")} "
    f"open_decisions={s.get(\"open_decisions\", 0)} "
    f"live_spaces={s.get(\"live_spaces\", 0)}"
)
'
else
    echo "  http://$host:$port/ is not answering"
fi
