---
name: hcmd-auto-status
description: Read-only status check for persistent hcmd-auto monitoring (`hcmd-auto status`), reporting Auto-decide ON/OFF, `herdr-commander-auto.service` daemon health, tick timestamps, paused/tripped Spaces, and open sticky decisions.
---

# Herdr Auto Status (`hcmd-auto-status`)

**Strictly read-only inspection** of persistent `hcmd-auto` state. Do **not** toggle `on`/`off`, mutate `auto.db`, or send prompts to Spaces.

## Steps

1. Inspect live `auto.db` config, daemon health, open sticky decisions, circuit-breaker counters, and recent audit entries:
   ```bash
   hcmd-auto status --tail 5 --json
   ```
2. Optionally read `${XDG_STATE_HOME:-~/.local/state}/herdr-commander/latest-report.md` if the user wants the latest 10-minute summary details.
3. Present a concise Korean brief covering:
   - **현재 동작 모드 (`effective_mode`)**: `full` (자동 판단 + 감시 데몬 ON), `watch_only` (0-토큰 감시만 ON), `off`, 또는 `configured_daemon_stopped`
   - **Auto-decide (LLM)**: `ON` / `OFF` (등록 런처 `decider_launcher` 및 출처, 모델 `effective_decide_model`, 주기, cooldown `300s`, `max_auto_accept`, `config_path`)
   - **Watcher 데몬**: `RUNNING` (PID, Herdr 소켓 연결 상태, 마지막 리포트/판단 시각) 또는 `STOPPED`
   - **열린 결정 (`open_decisions`)**: 건수 및 요약
   - **일시정지 / Circuit-Breaker (`paused` / `TRIPPED`) Space**
   - **다음 제어 명령**: 상태에 따라 `/hcmd-auto-on`, `/hcmd-auto-off` (`hcmd auto down`), `/hcmd-auto-serve`, `hcmd-auto config show`, `hcmd-auto resume <ws>` 안내
