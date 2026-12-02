---
name: hcmd-auto-on
description: Turn ON persistent background hcmd-auto monitoring and 10-minute 1-shot LLM auto-decider (`hcmd-auto on`), with 0-token pre-filters, `cubrid pr merge` and `/close-gate` hard stops, `hermes-notify` alerts, and an explicit opt-in foreground `hcmd wait` fallback. Stays ON across sessions and chat turns until `/hcmd-auto-off`.
---

# Herdr Auto ON (`hcmd-auto-on`)

Turn ON persistent autonomous Commander monitoring (`herdr-commander-auto.service` + `auto_decide_enabled=1`) and return control immediately (**0 ongoing Commander tokens**).

> **Lifecycle rule**: Once turned ON, `hcmd-auto` runs in the background `systemd --user` daemon and **stays ON across sessions, terminals, and chat turns** until you explicitly run `/hcmd-auto-off` or `hcmd-auto off`. Talking to or closing the calling session does **not** stop it.

Activate only when the user explicitly requests turning autonomous monitoring on (e.g. `/hcmd-auto-on`, "자동 모드 켜줘", "지켜봐줘", "자동으로 돌리면서 체크해줘").

## 1. Persistent Daemon Mode (Default)

When `/hcmd-auto-on` is invoked **without** an explicit request for a foreground/interactive `hcmd wait` loop (and **not** resuming a `hcmd rotate` handoff whose `auto_mode` is `foreground`):

1. **Turn ON persistent auto mode and start the daemon**:
   ```bash
   hcmd-auto on --json
   ```
   - Pass `--watch-only` if the user explicitly asks for 0-token periodic reporting only (LLM auto-decide OFF).
   - Custom overrides supported on `hcmd-auto on`: `--interval 600 --cooldown 300 --decide-model gemini-4-hydrogen-medium --max-auto-accept 5 --notify`.
   - If `AUTO_DAEMON_START_FAILED` reports a missing systemd unit, inspect prerequisites and render/enable the unit first:
     ```bash
     hcmd-auto doctor --require-systemd --json
     # Then from the herdr-commander repo: just daemon::setup && just daemon::enable
     hcmd-auto on --json
     ```
2. **Verify status & summarize in Korean, then return control immediately**:
   Run `hcmd-auto status --tail 0 --json` (and optionally read `${XDG_STATE_HOME:-~/.local/state}/herdr-commander/latest-report.md`), present a concise Korean summary (Auto-decide ON/OFF, Watcher daemon RUNNING + PID, interval/cooldown/model, Space counts, open sticky decisions, and explicit reminder that it stays ON until `/hcmd-auto-off` or `hcmd-auto off`), and **return control immediately (0 ongoing Commander tokens)**.
3. **No duplicate foreground loop**:
   **NEVER** start a duplicate foreground `hcmd wait` loop while `auto_decide == true` unless the user explicitly asks for an interactive session-bound foreground loop.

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
  - `hcmd-auto decide --dry-run [--workspace <ws>] --json` (read-only preview of pre-filters, LLM decisions, and hard stops)
  - `hcmd-auto decide [--workspace <ws>] --json` (run one immediate 1-shot decider pass)
  - `hcmd-auto pause <ws>` / `hcmd-auto resume <ws>` (pause or resume a single Space and reset its breaker)
  - `hcmd-auto off --watch-only --json` (turn off LLM auto-decide while keeping 0-token watcher/reporter running)
  - `hcmd-auto off --json` (turn off both auto-decide and the systemd watcher daemon)
  - `hcmd tab spawn --launcher shell --cmd "hcmd-auto dashboard --interval 600"` (0-token live shell dashboard)

---

## 2. Explicit Opt-In Fallback: Foreground `hcmd wait` Core Loop

Use this foreground loop **only** when the user explicitly requests foreground/interactive `hcmd wait` monitoring or when resuming from a `hcmd rotate` handoff with `auto_mode == "foreground"` (unlike the persistent daemon, this loop lives inside the calling session and stops on `no_active_work`, escalation, or user interruption).

Initial cycle:
```bash
hcmd wait --since-last --stage-cursor --transitions-only --wait-subtabs-done --settle-window 15 --include-subtabs --emit-digest --compact --peek-lines 15 --max-peek-chars 800 --stop-when-idle --allow-timeout --timeout 1800 --verify-busy --rotate-ctx 20 --rotate-hard-ctx 35 --json
```

Subsequent re-arms:
```bash
hcmd wait --since-last --commit-pending --stage-cursor --transitions-only --wait-subtabs-done --settle-window 15 --include-subtabs --emit-digest --compact --peek-lines 15 --max-peek-chars 800 --stop-when-idle --allow-timeout --timeout 1800 --verify-busy --rotate-ctx 20 --rotate-hard-ctx 35 --json
```

Pass `--cursor <name>` if a named cursor was provided, and add `--wake-policy urgent-only` when workers need no intermediate steering.

On each wakeup:
1. **`reason == "no_active_work"`**: commit staged cursor (`hcmd digest --commit-cursor [--cursor <name>] --json`), report final summary via `hcmd-check` format, and **auto-stop**.
2. **`reason == "changed"`**: inspect `data.digest` and `data.self_context`, apply Fail-Closed Safety Policy (Hard Blocklist: no `gh pr merge`, no direct push outside `vk/*` / `tc/pr-<N>`, no re-requesting `APPROVED` reviewers, no JIRA mutations, no workspace/worktree close without `/close-gate` pass, no ambiguous design choices), enforce per-Space circuit breaker (`hcmd send <ws> --auto-action ...` / `hcmd-auto record ...`, max 2 `sync + /run all` per PR per session), persist escalations via `hcmd-auto decision add ...`, and re-arm if routine and `should_rotate != true`.
3. **`reason == "timeout"`**: re-arm with `--commit-pending` if `has_active_work == true`, otherwise commit and exit cleanly.

### Safe Same-Tab Rotation (`hcmd rotate`)
When `data.self_context.should_rotate == true` (or `--rotate-hard-ctx 35` / `--rotate-tokens 60k` triggers `ROTATE_REQUIRED`):
1. Commit any processed pending cursor (or leave unprocessed staged cursor so `has_pending_cursor: true` is recorded).
2. Summarize rolling state (`--note`), pending decisions (`--decision`), and standing policy (`--auto-config`) via `hcmd rotate`:
   ```bash
   hcmd rotate --rotate-ctx 20 --rotate-tokens 60k --model gemini-4-hydrogen-medium --json
   ```
3. Confirm `data.status == "pending_ack"` and `data.agent_status == "working"`, then yield without calling `--ack` from the old pane.
