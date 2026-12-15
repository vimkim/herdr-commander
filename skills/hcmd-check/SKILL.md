---
name: hcmd-check
description: Harvest live Herdr workspace deltas via hcmd digest --since-last --compact and surface only user-required decisions in a concise Korean brief. Use for Space check-ins, progress updates, or wakeup reconciliation.
---

# Herdr Check (`hcmd-check`)

Fast, lean Commander check-in focused exclusively on **what changed in live Herdr Spaces** and **what decisions the user must make**.

## Boundaries (No Duplication)

- **`hcmd-check` owns**: Live Herdr Space delta inspection (`hcmd digest --since-last`), targeted `hcmd peek` drill-down, and decision-first reporting.
- **`/musk` (`/decide`) alignment**: Output follows decision-first brevity (Korean, 1 line per decision with recommendation; reversible defaults handled silently and listed concisely).

## 1. Pull Live Delta

Verify `HERDR_ENV=1` and fetch only changes since the last cursor:

```bash
hcmd digest --since-last --compact --json
```

Notes:
- Pass `--cursor <name>` if operating under a named watch/cron slot so independent callers do not consume each other's deltas.
- Pass `--no-advance` for read-only previews that must not move the watermark.
- If `changed == false` and `still_blocked` is empty, report a 1-line status (`변경 없음 — 활성 N개, 유휴 M개`) and stop.

## 2. Triage in Priority Order

Handle entries returned by `hcmd digest` strictly in this order:

1. **`blocked` / `subtab_blocked` and `still_blocked` (Highest priority)**:
   - New `blocked` or `subtab_blocked` entries include a compact peek. Call `hcmd peek <ws> [--tab <tab_id_or_label>] --lines 60` **only** if `truncated: true` or the approval question is ambiguous.
   - Never pass `--force` to bypass `AGENT_BLOCKED`.
   - `still_blocked` lists previously surfaced blockers that were not re-peeked; remind the user briefly without flooding context.
2. **`settled_done` / `settled_idle` / `output_updated`**:
   - Note that Claude Code sessions routinely settle directly to `idle`; `--since-last` catches `working`/`busy_bg` -> `idle` transitions automatically as `settled_idle`.
   - Check `workspace.sub_tabs.any_working` before declaring a Space completely finished; if sub-tabs are still running while Tab 1 settled, report that sub-tabs remain active (or ask Tab 1 to confirm).
   - If `truncated: true` and evidence (commit/PR/test count) is cut off, run a targeted `hcmd peek <ws> --lines 60`.
   - Scrolled alt-screen panes (`agy`/`claude`) automatically fall back to local transcripts (`effective_source: *-transcript-fallback`); when you actively want to reset a scrolled pane's live TUI viewport to the bottom (or when a transcript is unavailable), use `hcmd peek <ws> [--tab ...] [--pane ...] --scroll-bottom` (or `--source transcript` to read the latest turn directly).
3. **`closed_workspaces`**:
   - Report closed workspaces so external task notes or cleanups can be reconciled.

## 3. Output Format (Korean Decision-First Brief)

Present only what needs action, keeping code, commands, paths, and identifiers verbatim:

1. **사용자 결정 필요** (1줄씩, 우선순위 순 번호 부여: `1. [Space](<web_url>) 핵심 질문 -> 추천: <권장안>` — 없으면 `"결정 필요 항목 없음"`).
   - 번호(`1.`, `2.`, ...)는 `hcmd digest` 출력 순서대로 매겨 `hcmd jump --popup` (`1`..`9`) 및 `hcmd focus <번호>`와 일치시킨다.
   - `hcmd digest` JSON에 `web_url`이 있으면(`peek.web_url`, `entry.web_url`, 또는 `still_blocked[i].web_url`), Space/pane 이름을 `[Space명](<web_url>)` (차단된 sub-tab이면 `[Space명 / tab_label](<web_url>)`) 형태의 클릭 가능한 마크다운 링크로 출력한다. JSON의 `web_url`을 그대로 사용하며, 필드가 없을 때는 URL을 지어내지 않고 `[Space명]`만 표기한다.
2. **자동 처리 / 기본값** (`still_blocked` 리마인드 — `web_url`이 있으면 `[Space명](<web_url>)` 링크 포함, 정리 후보).
3. **Space 현황 요약** (`changed` 엔트리 요약 + 활성/유휴 카운트; 변경 없으면 1줄로 종료).
   - `hcmd jump --popup` (또는 `hcmd focus <번호>` / `hcmd jump --back`)로 TUI에서 해당 pane으로 바로 이동하거나 복귀할 수 있음을 필요 시 짧게 활용한다.
