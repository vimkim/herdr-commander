---
name: hcmd-auto-on
description: Turn ON persistent background hcmd-auto monitoring and 10-minute 1-shot LLM auto-decider (`hcmd auto on` / `hcmd-auto on`), configured via registered script-mode launchers in `~/.config/herdr-commander/config.toml`, with 0-token pre-filters, hard stops, and `hermes-notify` alerts. Stays ON across sessions until `hcmd auto down` (`/hcmd-auto-off`). Pair with `/hcmd-auto-serve` when you also want a live 10-minute screen-printing monitor session.
---

# Herdr Auto ON (`hcmd-auto-on`)

Turn ON persistent autonomous Commander monitoring (`herdr-commander-auto.service` + `auto_decide_enabled=1`) and return control immediately (**0 ongoing Commander tokens**).

> **Lifecycle rule**: Once turned ON, `hcmd-auto` runs in the background `systemd --user` daemon and **stays ON across sessions, terminals, and chat turns** until you explicitly run `/hcmd-auto-off`, `hcmd auto down`, or `hcmd-auto off`. Talking to or closing the calling session does **not** stop it.

Activate only when the user explicitly requests turning persistent autonomous monitoring on (e.g. `/hcmd-auto-on`, "자동 모드 켜줘", "지켜봐줘", "자동으로 돌리면서 체크해줘"). To keep a foreground session printing ~10-minute summaries alongside the daemon (with 20% context pane rotation), invoke `/hcmd-auto-serve` (`hcmd auto serve`) after `/hcmd-init`.

## 1. Persistent Daemon Mode (Default)

1. **Turn ON persistent auto mode and start the daemon**:
   ```bash
   hcmd-auto on --json
   ```
   - Pass `--launcher <name>` to select any registered `-p` / script-mode launcher (`ay`, `claude`, `ai-round`, `ai-best`, `ai-agent`, `codex`, or custom `[llm.launchers.<name>]` in `~/.config/herdr-commander/config.toml`).
   - Inspect or initialize launcher config anytime via `hcmd auto config show --json` / `hcmd auto config init`.
   - Pass `--watch-only` if the user explicitly asks for 0-token periodic reporting only (LLM auto-decide OFF).
   - Custom overrides supported on `hcmd-auto on`: `--launcher claude --interval 600 --cooldown 300 --decide-model <slug> --max-auto-accept 5 --notify`.
   - If `AUTO_DAEMON_START_FAILED` reports a missing systemd unit, inspect prerequisites and render/enable the unit first:
     ```bash
     hcmd-auto doctor --require-systemd --json
     # Then from the herdr-commander repo: just daemon::setup && just daemon::enable
     hcmd-auto on --json
     ```
2. **Verify status & summarize in Korean, then return control immediately**:
   Run `hcmd-auto status --tail 0 --json` (and optionally read `${XDG_STATE_HOME:-~/.local/state}/herdr-commander/latest-report.md`), present a concise Korean summary (Auto-decide ON/OFF, configured `decider_launcher` + model, Watcher daemon RUNNING + PID, interval/cooldown, Space counts, open sticky decisions, and explicit reminder that it stays ON until `/hcmd-auto-off` / `hcmd auto down`), and **return control immediately (0 ongoing Commander tokens)**.
3. **No duplicate foreground loop**:
   **NEVER** start an ad-hoc `hcmd wait` loop on `/hcmd-auto-on`. If the user wants live 10-minute screen briefings alongside the running daemon, use `/hcmd-auto-serve` (`hcmd auto serve`), which observes daemon ticks and `auto.db` without duplicating daemon dispatches.

### Active Daemon Policy & Controls
- **0-Token Pre-Filters (before any LLM call)**:
  - `verify_agent_busy` (`verify_claude_busy` + `verify_agy_busy`) skips active background commands (`busy_bg`).
  - **5-minute (`300s`) User Input Cooldown & Prompt Buffer Guard**: skips Spaces with unsent draft text (`❯ ...` / `> ...`) or recent manual user focus/input within `--cooldown 300` seconds.
  - **Content-Hash Dedupe**: normalizes the trailing ~40 pane lines (stripping ANSI/statuslines) and skips unchanged hashes (`0` LLM tokens when 0 candidates qualify).
- **A-Option Policy + Deterministic Python Hard Stops**:
  - **Hard Stop 1 — `cubrid pr merge`**: NEVER autonomously approve or send `gh pr merge`, `/cubrid-pr-merge`, or PR merge approvals (`escalate_merge`, enforced deterministically in Python).
  - **Hard Stop 2 — `/close-gate` before workspace close**: NEVER close a workspace unless `/close-gate` passed with zero `HOLD` items (`request_close_gate` -> `/close-gate` first; `close_workspace` only after verified pass).
  - **All other clear recommendations**: `accept_recommended` (PR body updates, ready-for-review, reviewers, JIRA updates, tests, local edits), re-verifying live pane state and circuit breaker immediately before dispatch.
  - **Standing Always-Accept (`develop` sync, `cubrid-pr-flow start`, default TC reviewer)**: ALWAYS return `accept_recommended` (even when multiple A/B/C sync options are listed) for `origin/develop` `rebase` + `git push --force-with-lease` (Draft/unapproved PRs) or `develop` merge (human-reviewed PRs), `tc/pr-<N>` sync with latest `develop`, `cubrid-pr-flow start --pr <N> --ticket <KEY>` (or `/run all` / `/run rerun` after sync), and assigning `hornetmj` as the default reviewer on changed `tc/pr-<N>` PRs (check live `reviews`/`reviewRequests` first and **never** re-request review from any reviewer — including `hornetmj` — on any CUBRID engine or TC PR whose latest non-`COMMENTED` review is already `APPROVED`, even after follow-up edits/syncs move `headRefOid`; only re-request on explicit user instruction or after `CHANGES_REQUESTED`/`DISMISSED`).
- **Push Alerts (`hermes-notify`)**:
  - `escalate_merge`, `escalate_human`, and `circuit_breaker_tripped` persist a sticky decision in `auto.db`, pause that Space only, and best-effort enqueue a Discord alert via `hermes-notify enqueue --flush --json`.
- **Control Commands**:
  - `hcmd-auto decide --dry-run [--launcher <name>] [--workspace <ws>] --json` (read-only preview of pre-filters, LLM decisions, and hard stops)
  - `hcmd-auto decide [--launcher <name>] [--workspace <ws>] --json` (run one immediate 1-shot decider pass)
  - `hcmd-auto config show --json` / `hcmd-auto config init` (inspect or initialize registered script-mode LLM launchers in `~/.config/herdr-commander/config.toml`)
  - `hcmd-auto pause <ws>` / `hcmd-auto resume <ws>` (pause or resume a single Space and reset its breaker)
  - `hcmd-auto down --watch-only --json` (or `off --watch-only --json`: turn off LLM auto-decide while keeping 0-token watcher/reporter running)
  - `hcmd-auto down --json` (or `off --json`: turn off both auto-decide and the systemd watcher daemon)
  - `hcmd-auto serve --json` (or `/hcmd-auto-serve`: foreground auto-monitoring companion keeping the daemon ON, printing ~10-minute screen briefs with 20% context rotation)
  - `hcmd tab spawn --launcher shell --cmd "hcmd-auto dashboard --interval 600"` (0-token live shell dashboard)

---

## 2. Foreground Auto-Monitoring Companion (`/hcmd-auto-serve`)

When you want a foreground Commander session to stay open alongside the running daemon, print ~10-minute monitoring briefings to the screen, and rotate cleanly at 20% context (`hcmd rotate`), invoke **`/hcmd-auto-serve`** ([`skills/hcmd-auto-serve/SKILL.md`](../hcmd-auto-serve/SKILL.md)). Unlike `hcmd wait`, `hcmd auto serve` keeps `herdr-commander-auto.service` ON and does not duplicate daemon dispatches.
