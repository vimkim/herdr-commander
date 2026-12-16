#!/usr/bin/env bash
# Read-only status check for herdr-commander-web.service and HTTP endpoint. Exits 0 when stopped.
# Usage: scripts/status-web.sh [host] [port] [unit]
set -uo pipefail

host="${1:-192.168.4.2}"
port="${2:-8776}"
unit="${3:-herdr-commander-web.service}"
url="http://${host}:${port}/"

systemctl --user show "$unit" --property=LoadState,ActiveState,SubState,MainPID,UnitFileState | sed 's/^/  /'
python3 - "$url" <<'PY'
import json
import sys
import urllib.error
import urllib.request

url = sys.argv[1]
try:
    with urllib.request.urlopen(f"{url}api/status?audit_limit=1&events_limit=1", timeout=5) as resp:
        d = json.load(resp)
except (urllib.error.URLError, OSError, ValueError):
    print(f"  {url} is not answering")
    sys.exit(0)

s = d.get("summary", {})
print(
    f"  {url}  mode={d.get('effective_mode')} "
    f"daemon_running={d.get('daemon_running')} "
    f"open_decisions_live={s.get('open_decisions_live', 0)}/{s.get('open_decisions', 0)} "
    f"live_spaces={s.get('live_spaces', 0)}"
)
PY
