---
name: hcmd-auto-serve
description: Run interactive Foreground Auto-Monitoring Companion (`hcmd auto serve`) inside the calling Commander pane while keeping the persistent background daemon ON, printing ~10-minute status briefings and rotating cleanly at 20% context (`hcmd rotate` 2-phase split + `--ack` handoff).
---

# Herdr Auto Serve — Auto-Monitoring Companion (`hcmd-auto-serve`)

Run a session-bound **Auto-Monitoring Companion** (`hcmd auto serve`) inside the calling Commander pane **while the persistent background daemon (`herdr-commander-auto.service`) stays ON**.

- **Persistent daemon keeps running**: `herdr-commander-auto.service` continues owning 10-minute autonomous script-mode LLM triage (`auto_decider.py` + hard stops + `auto.db` + `latest-report.md` + `hermes-notify`). Do **not** stop or disable the daemon unless the user explicitly runs `/hcmd-auto-off` (`hcmd auto down`).
- **Companion screen briefings**: This Commander session stays alive alongside the daemon, prints an initial briefing (`--immediate`), waits for each ~10-minute daemon tick (or new open decision), prints a concise Korean monitoring summary to the screen, and **rotates at 20% context (`hcmd rotate`)** without duplicating daemon dispatches.

## 1. Preflight & Initial Briefing

Verify `HERDR_ENV=1` and print the immediate baseline status:

```bash
test "${HERDR_ENV:-}" = 1 && hcmd auto serve --immediate --json
```

If `data.auto_decide == false` or `data.daemon_running == false`, briefly note in the Korean summary that background auto-decide/daemon is currently off (and mention `/hcmd-auto-on` or `hcmd auto on` if they want background auto-dispatch enabled), while still continuing monitoring.

## 2. Monitoring Loop (`hcmd auto serve`)

Wait for the next ~10-minute daemon tick (default `--interval 600`, `--follow-daemon`, `--wake-on-decision`, `--rotate-ctx 20`, `--rotate-hard-ctx 35`):

```bash
hcmd auto serve --json
```

Pass `--cursor <name>` if operating under a named watermark slot, or `--rotate-tokens 60k` to also enforce an absolute token threshold.

## 3. Screen Briefing & Non-Duplication Rules

On each wakeup (`data.reason`: `"immediate"`, `"daemon_tick"`, `"new_decision"`, or `"interval"`):

1. **Print a concise Korean monitoring brief to the screen**:
   - **데몬 / 판단기 상태**: `effective_mode`, `daemon_running` (PID), `decider_launcher` + `effective_decide_model`, 마지막 tick 시각
   - **최근 데몬 처리 내역 (`report.recent_events`)**: 직전 보고 이후 데몬이 자동 처리하거나 기록한 활동 요약
   - **Space 현황 (`report.counts`, `report.spaces`)**: 활성/유휴/차단 Space 요약
   - **결정 필요 항목 (`new_decisions` / `report.open_decisions`)**: 새로 추가된 결정은 강조해 1줄씩 `[#ID Space/대상] 요약 -> 추천` 형식으로 표시
   - **현재 컨텍스트 (`self_context`)**: `ctx_percent%` 및 rotation 여부
2. **Do NOT duplicate daemon dispatches**:
   - The background daemon already performs autonomous `accept_recommended` dispatches and hard-stop escalations. Do **not** call `hcmd send` autonomously from `/hcmd-auto-serve` unless the user explicitly replies in this Commander pane instructing you to act on a Space or resolve a decision.
3. **Re-arm or rotate**:
   - If `data.self_context.should_rotate != true`: immediately re-arm `hcmd auto serve --json`.

## 4. Safe Same-Tab Rotation (`hcmd rotate`, 20% Threshold)

When `data.self_context.should_rotate == true` (at 20% ctx or optional 60k tokens) or `ROTATE_REQUIRED` fires at `--rotate-hard-ctx 35`:

1. Summarize rolling monitoring state (`--note`), open decisions (`--decision`), and `--auto-mode foreground` via `hcmd rotate`:
   ```bash
   hcmd rotate --rotate-ctx 20 --rotate-tokens 60k --auto-mode foreground --json
   ```
   - `hcmd rotate` automatically inherits `--launcher`, `--model`, `--effort`, `--rotate-ctx`, `--rotate-tokens`, `--cursor`, and `auto_mode` from the previous handoff / `HCMD_ROTATE_LAUNCHER` / `~/.config/herdr-commander/config.toml` (`[llm].rotate_launcher`, default `ai-agent`). Pass `--launcher <name>` only to override.
2. Confirm `data.status == "pending_ack"` and `data.agent_status == "working"`, then yield without calling `--ack` from the retiring pane. The successor pane runs `/hcmd-init` handoff resume, retires the old pane with `hcmd rotate --ack <old_pane_id> --json`, and resumes `/hcmd-auto-serve` (`hcmd auto serve --json`) with the daemon still running in the background.
