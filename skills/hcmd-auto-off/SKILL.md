---
name: hcmd-auto-off
description: Turn OFF persistent background hcmd-auto monitoring (`hcmd auto down` / `hcmd-auto down`, alias `off`), disabling LLM auto-decide and stopping `herdr-commander-auto.service` (or `--watch-only` to keep 0-token reporting) while preserving open sticky decisions.
---

# Herdr Auto OFF (`hcmd-auto-off`)

Turn OFF persistent autonomous Commander monitoring cleanly.

- **Default (`hcmd-auto down --json` or `hcmd-auto off --json`)**: sets `enabled=false, auto_decide_enabled=false` in `auto.db` and stops `herdr-commander-auto.service` via `systemctl --user stop`.
- **Watch-only (`hcmd-auto down --watch-only --json`)**: disables LLM auto-decide (`auto_decide_enabled=false`) while keeping the 0-token Herdr watcher and 10-minute `latest-report.md` reporter running (use **only** when the user asks to keep zero-token watching/reporting).
- **Sticky decisions preserved**: open human decisions in `auto.db` are never deleted when turning `hcmd-auto` off.

## Steps

1. Run the CLI toggle:
   ```bash
   hcmd-auto down --json
   # Alias: hcmd-auto off --json
   # Or, only if user asked to keep 0-token watcher/reports running:
   # hcmd-auto down --watch-only --json
   ```
2. Verify `data.auto_decide == false` (and `data.daemon_running == false` unless `--watch-only` was requested).
3. If `open_decisions` exist (check `hcmd-auto decision list --json` if helpful), mention how many remain open.
4. Reply concisely in Korean confirming:
   - Auto-decide(LLM) 상태와 Watcher 데몬 중지(또는 watch-only 유지) 결과
   - 미해결 sticky decision 보존 여부
   - 다시 켜는 방법 (`/hcmd-auto-on`, `hcmd-auto on`, 또는 포그라운드 `/hcmd-auto-serve`)
