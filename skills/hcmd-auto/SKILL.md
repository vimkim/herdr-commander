---
name: hcmd-auto
description: Daemon-first 10-minute 1-shot autonomous Commander monitoring and triage via hcmd auto daemon (auto_decide_enabled=1) with 0-token pre-filters, A-option cubrid pr merge hard stop, /close-gate enforcement, hermes-notify alerts, and explicit opt-in foreground hcmd wait fallback.
---

# Herdr Auto (`hcmd-auto`)

Daemon-first 10-minute 1-shot autonomous Commander monitoring (`hcmd auto daemon` + `auto_decide_enabled=1`) with an explicit opt-in foreground `hcmd wait` fallback. Never start `hcmd-auto` silently on ordinary dispatch — activate only when the user explicitly requests autonomous monitoring/watch mode (e.g., `/hcmd-auto`, "지켜봐줘", "자동으로 돌리면서 체크해줘").

## 1. Daemon-First 10-Minute 1-Shot Auto-Decider (Default)

When `/hcmd-auto` is invoked **without** an explicit request for a foreground/interactive `hcmd wait` loop (and **not** resuming a `hcmd rotate` handoff whose `auto_mode` is `foreground`), configure and verify the background `systemd --user` daemon (`hcmd auto daemon` + `auto_decide_enabled=1`), summarize status in Korean, and **return control immediately (0 ongoing Commander tokens)**:

1. **Check daemon health & configuration**:
   ```bash
   hcmd auto status --json
   ```
   If the daemon is not running, verify prerequisites and start it:
   ```bash
   hcmd auto doctor --require-systemd --json
   # If service is not active: just daemon::setup && just daemon::enable && just daemon::up
   ```
2. **Ensure `auto_decide_enabled=true`**:
   If `auto_decide_enabled` is not already `true` in `hcmd auto status --json`, enable the 10-minute 1-shot decider:
   ```bash
   hcmd auto enable --decide --interval 600 --cooldown 300 --decide-model gemini-4-hydrogen-medium --max-auto-accept 5 --notify --json
   ```
3. **Report concise Korean summary & return control immediately**:
   Read `hcmd auto status --json` and `${XDG_STATE_HOME:-~/.local/state}/herdr-commander/latest-report.md`, present a concise Korean summary (daemon PID, active config, last/next 10-minute tick, Space counts, and any open sticky decisions), and **return control immediately (0 ongoing Commander tokens)**.
4. **No duplicate foreground loop**:
   **NEVER** start a duplicate foreground `hcmd wait` loop while `auto_decide_enabled == true` unless the user explicitly asks for foreground/interactive `hcmd wait` mode.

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
  - `escalate_merge`, `escalate_human`, and `circuit_breaker_tripped` persist a sticky decision in `auto.db`, pause the Space, and best-effort enqueue a Discord alert via `hermes-notify enqueue --flush --json`.
- **Control Commands**:
  - `hcmd auto decide --dry-run [--workspace <ws>] --json` (read-only preview of pre-filters, LLM decisions, and hard stops)
  - `hcmd auto decide [--workspace <ws>] --json` (run one immediate 1-shot decider pass)
  - `hcmd auto pause <ws>` / `hcmd auto resume <ws>` (pause or resume a Space and reset its breaker)
  - `hcmd auto disable --decide-only` (turn off autonomous LLM triage while keeping 0-token reporting)
  - `hcmd tab spawn --launcher shell --cmd "hcmd auto dashboard --interval 600"` (0-token live shell dashboard)

---

## 2. Explicit Opt-In Fallback: Foreground `hcmd wait` Core Loop

Use this foreground loop **only** when the user explicitly requests foreground/interactive `hcmd wait` monitoring or when resuming from a `hcmd rotate` handoff with `auto_mode == "foreground"` (never as a duplicate alongside `auto_decide_enabled == true` unless explicitly requested or handing off an active foreground loop).

Run one blocking event wait per cycle (0 LLM tokens while workers run, <1s wakeup on `blocked`, `done`, `working -> idle`, or blocked sub-tabs) using **2-phase cursor staging** (`--stage-cursor`), noise suppression (`--transitions-only`), sub-tab gating (`--wait-subtabs-done`), completion batching (`--settle-window 15`), and embedded context telemetry (`--rotate-ctx 20 --rotate-hard-ctx 35`, optionally adding `--rotate-tokens 60k` for 1M-window models) so unread deltas are never lost and routine cycles stay ultra-lean:

Initial cycle:
```bash
hcmd wait --since-last --stage-cursor --transitions-only --wait-subtabs-done --settle-window 15 --include-subtabs --emit-digest --compact --peek-lines 15 --max-peek-chars 800 --stop-when-idle --allow-timeout --timeout 1800 --verify-busy --rotate-ctx 20 --rotate-hard-ctx 35 --json
```

Subsequent re-arms (after handling a wakeup, to commit the staged cursor and start the next wait in **one single turn**):
```bash
hcmd wait --since-last --commit-pending --stage-cursor --transitions-only --wait-subtabs-done --settle-window 15 --include-subtabs --emit-digest --compact --peek-lines 15 --max-peek-chars 800 --stop-when-idle --allow-timeout --timeout 1800 --verify-busy --rotate-ctx 20 --rotate-hard-ctx 35 --json
```

Pass `--cursor <name>` if a named cursor was provided (or carried in a rotation handoff). Add `--wake-policy urgent-only` when monitoring autonomous workers that do not need intermediate Commander follow-ups (wakes only on `blocked`/`subtab_blocked` or when every worker finishes). Use `--timeout 600` when the host shell tool caps command runtime at 10 minutes or when actively polling `wait-for:` / `cubrid-tcr` blockers.

On each wakeup:
1. **`reason == "no_active_work"`**:
   - All watched primary and sub-tab agents have settled and no unread deltas remain.
   - Commit the staged cursor (`hcmd digest --commit-cursor [--cursor <name>] --json`), report final summary via `hcmd-check` format, and **auto-stop** (do not re-arm).
2. **`reason == "changed"`**:
   - Inspect `data.digest` (`entries`, `still_blocked`, `closed_workspaces`) and `data.self_context` (Section 6).
   - Apply the Fail-Closed Policy (Section 3) and CLI-enforced Circuit Breaker (Section 4).
   - Dispatch allowed follow-ups via `hcmd send <ws> --auto-action ...` and log non-send events via `hcmd auto record ...` (Section 5).
   - If any item requires human approval/decision, persist it cleanly in WAL SQLite (`hcmd auto decision add "<summary>" --workspace <ws> --category <decision|approval|blocked|escalation> [--recommendation "..."] --json`) so it remains sticky across 10-minute reports and rotations, commit the staged cursor (`hcmd digest --commit-cursor [--cursor <name>] --json`), surface the decision immediately, and pause autonomous action on that Space.
   - If all actions were routine/allowlisted and `data.self_context.should_rotate != true`, re-arm immediately with `--commit-pending` in the next `hcmd wait` call (no separate `--commit-cursor` turn needed).
3. **`reason == "timeout"`** (workers still running with zero deltas):
   - Optionally check `cubrid-tcr` reverse join if open `wait-for:` items exist.
   - Check `data.self_context` (Section 6); if not rotating, re-arm `hcmd wait` with `--commit-pending` if `has_active_work == true` (or commit via `hcmd digest --commit-cursor` and exit cleanly if idle).

## 3. Fail-Closed Safety Policy (Allowlist vs Hard Blocklist)

Autonomous action is permitted **only** when the action unambiguously falls inside the **Allowlist** and touches **zero** items in the **Hard Blocklist**. When in doubt, fail closed and ask the user.

### Allowlist (Autonomous Action Permitted)
- **Read-only inspection & verification**: `hcmd peek`, `hcmd status`, `hcmd find`, `cubrid-tcr blockers`, read-only `gh pr view` / `gh pr checks`, read-only `git status` / `log` / `diff` via Space workers.
- **Local build, test, & reproduction**: Dispatching follow-up local build/test/repro/audit prompts to an idle/done Space when within the current task's approved scope and circuit-breaker budget.
- **Verification audits**: Triggering `close-gate` or local test re-checks before marking work ready.
- **Verified tracker updates**: Recording concrete commit SHAs, test counts, or verified blockers via `work-tracker` (`track-work`) or `failure-tracker`.
- **Pre-agreed standing policies**: Actions explicitly pre-authorized by the user in this session or handoff (for example, flaky CI `/run rerun` up to 3 attempts when failure matches a known transient signature), and actions satisfying every guardrail in `Conditional Standing Allowlist (CUBRID PR Sync & CI)` below.

#### Conditional Standing Allowlist (CUBRID PR Sync & CI)

Pre-approved autonomous CUBRID PR sync and CI recovery is permitted **only** when **all 5 guardrails** below hold:

1. **Branch/remote scope**:
   - Allow `git push` **ONLY** to the user's open PR head branch (`vk/*`) and linked TC branches (`tc/pr-<N>`), plus posting `/run all` or `/run rerun <run-id>` and running `cubrid-ci-watch register` on that PR.
   - Keep `origin` (`CUBRID/cubrid`) `develop`/`release/*`/`feature/*` direct push, `gh pr merge`, draft/reviewer/description edits, JIRA mutations, and workspace/worktree deletion on the Hard Blocklist.
2. **`merge` vs `rebase --force-with-lease`**:
   - On PRs that already have human reviews or approvals: allow `git merge origin/develop` + normal push **only** (escalate any `rebase --force-with-lease`).
   - On unapproved/Draft PRs: allow either `git rebase origin/develop` + `git push --force-with-lease` (`git rebase origin/develop --force-with-lease`) or `git merge origin/develop` + normal push.
3. **Mandatory local pre-push/CI gates** (all must pass before pushing or posting `/run`):
   - `conflict == 0` (abort and escalate immediately on any merge/rebase conflict).
   - Local `just build` passes.
   - `cubrid-pr-tc-base-check --pr <N>` exits `0`.
   - No in-flight `/run` on the PR.
   - Prefer `/run rerun <run-id>` over `/run all` when an eligible same-head run exists.
4. **Verified unblock trigger & runaway cap**:
   - Trigger autonomous unblock recovery **only** when `cubrid-tcr blockers` reports `READY` or the blocking fix PR is verified merged into `origin/develop` via `gh`/`git`.
   - Cap autonomous `sync + /run all` at **max 2 per PR per session**, integrated with the per-Space circuit breaker (Section 4).
   - Log every action (triggers, gate results, dispatches, skips, and cap trips) in `auto-audit.jsonl` (Section 5).
5. **Runtime handoff & Space Lead prompt tag**:
   - Propagate the standing allowlist summary across pane rotations via `hcmd rotate --auto-config "<summary>"` (Section 6).
   - When dispatching an allowed sync/CI action to a Space Lead via `hcmd send`, include `[AUTO-POLICY: standing-approved]` plus the mandatory gate checklist (`conflict==0`, `just build`, `cubrid-pr-tc-base-check --pr <N>`, no in-flight `/run`, prefer `/run rerun <run-id>`, merge-only if human-reviewed/approved, push scope `vk/*` + `tc/pr-<N>`) so Space Lead executes without re-asking.

### Hard Blocklist (NEVER Autonomous — Always Escalate)
- **NO** direct `git push` or `git push --force` to `origin` (`CUBRID/cubrid`) `develop`, `release/*`, `feature/*`, or any branch/remote outside the user's open PR head branch (`vk/*`) and linked TC branches (`tc/pr-<N>`) under the Conditional Standing Allowlist (and **NEVER** `rebase --force-with-lease` on PRs with human reviews or approvals).
- **NO** `gh pr merge`, PR reviews, draft/reviewer/description edits, or general PR comments on external repositories (only `/run all` or `/run rerun <run-id>` plus `cubrid-ci-watch register` on the user's open PR when all Conditional Standing Allowlist gates pass).
- **NO** autonomous re-requesting of review (`gh pr edit --add-reviewer`, `POST /requested_reviewers`) from any already-`APPROVED` reviewer (even when `headRefOid` moved after follow-up commits, rebases, or merges — only re-request on explicit user instruction or after `CHANGES_REQUESTED`/`DISMISSED`).
- **NO** live JIRA mutations (`cubrid-jira` transitions, comments, or description updates).
- **NO** `herdr workspace close` or `cubrid-worktree delete` / `git worktree remove`.
- **NO** answering `AGENT_BLOCKED` prompts that involve design choices, destructive commands, external side effects, or ambiguous user intent.
- **NO** overriding circuit-breaker limits or quota exhaustion (`NO_ELIGIBLE_BACKEND` -> never fall back to `codex`).

## 4. Per-Space Circuit Breaker (CLI-Enforced via `auto-state.json`)

- Enforce the per-Space consecutive autonomous dispatch counter (`<= 3` max, configurable down to `2` via `--max-consecutive 2` if requested) without human check-in, and enforce the Conditional Standing Allowlist cap of **max 2** autonomous `sync + /run all` cycles per PR per session (`--max-pr-sync 2`).
- Counters are persisted atomically in `${XDG_STATE_HOME:-~/.local/state}/herdr-commander/auto-state.json` and enforced by `hcmd send --auto-action` and `hcmd auto`:
  - **Inspect**: `hcmd auto status --json` or preflight `hcmd auto check <ws> [--pr <N>] [--pr-sync] --json`.
  - **Dispatch with enforcement**: pass `--auto-action <dispatch_followup|dispatch_pr_sync|dispatch_ci_rerun> --auto-reason "<reason>" [--auto-pr <N>] [--auto-policy standing-approved]` to `hcmd send <ws>`. `hcmd send` rejects with `CIRCUIT_BREAKER_TRIPPED` (and logs `"circuit_breaker_tripped"` to `auto-audit.jsonl`) before sending if the Space or PR cap is reached.
  - **Reset on human check-in**: when the user explicitly interacts with or confirms a Space/PR, reset via `hcmd auto reset --workspace <ws> [--pr <N>] --json` (or `--all`).
- When a Space or PR hits its cap (`CIRCUIT_BREAKER_TRIPPED`):
  - **Pause** autonomous dispatches to that Space/PR.
  - Escalate to the user with a 1-line summary and recommendation.

## 5. Persistent Audit Log (`auto-audit.jsonl`)

Every autonomous dispatch via `hcmd send --auto-action` automatically appends one compact JSON line to `${XDG_STATE_HOME:-~/.local/state}/herdr-commander/auto-audit.jsonl` under an advisory file lock. For non-send events (blocklist skips, `cubrid-tcr` checks, tracker updates, or manual escalations), record explicitly via `hcmd auto record`:

```bash
hcmd auto record <ws> --action skip_blocklist --reason "needs_human_approval" --outcome escalated --no-count --json
```

Required fields per JSONL line:
```json
{"ts":"2026-11-28T16:30:00+09:00","workspace_id":"w3","tracker_id":1124,"action":"dispatch_followup","reason":"test_repro","outcome":"sent","consecutive":1}
```

For Conditional Standing Allowlist actions, also include PR, policy, and cap fields when applicable (e.g., `"pr":1234,"pr_sync_count":1,"policy":"standing-approved"`). Never log secrets, tokens, or full terminal dumps in `auto-audit.jsonl`.

## 6. Self-Context Check & Safe Same-Tab Rotation

Prefer reading `data.self_context` embedded directly in `hcmd wait --rotate-ctx 20 --rotate-hard-ctx 35 --json` (and optionally `--rotate-tokens 60k`) instead of spending an extra turn on `hcmd self-context` every cycle. Use standalone `hcmd self-context` only for ad-hoc checks:

```bash
hcmd self-context --rotate-ctx 20 --rotate-tokens 60k --json
```

- Recommended soft threshold is `20`% (`--rotate-ctx 20`) to avoid $O(C^2)$ context bloat; `--rotate-hard-ctx 35` refuses to re-arm `hcmd wait` with `ROTATE_REQUIRED` once context reaches 35%.
- Add `--rotate-tokens 60k` on large-window (e.g. 1M) models so token cost stays bounded even before 20%.
- If `data.self_context.unparsed_streak >= 3` (or `data.self_context.warning` is present), statusline scraping failed repeatedly: check the pane statusline or rotate manually instead of assuming context is low.

When `data.self_context.should_rotate == true` (or `data.should_rotate == true` from `self-context`, or `ROTATE_REQUIRED` is raised):
1. If you have a staged pending cursor that has already been processed, commit it (`hcmd digest --commit-cursor [--cursor <name>] --json`) before rotating; otherwise leave it staged so `hcmd rotate` marks `has_pending_cursor: true` in handoff.
2. Summarize any pending human decisions (`--decision "..."`), active watch cursor (`--cursor <name>`), and a concise 3–5 line rolling summary via `--note "..."` (active tasks, recent user instructions/preferences not in SQLite, and Spaces needing attention).
3. Initiate 2-phase same-tab rotation (splits `t1` right without creating a new tab, writes handoff state, launches successor, and verifies startup prompt acceptance); `rotate_ctx`, `rotate_tokens`, `cursor`, `auto_config`, `model`, `effort`, and `auto_mode` (`foreground` by default) are automatically inherited from the previous handoff unless overridden. Pass `--auto-config "<summary>"` on the initial rotation to persist the Conditional Standing Allowlist summary:
   ```bash
   hcmd rotate --rotate-ctx 20 [--rotate-tokens 60k] --model gemini-4-hydrogen-medium [--cursor <name>] [--auto-config "<summary>"] [--note "<3-5 line rolling summary>"] [--decision "..."] --json
   # or Claude lightweight: hcmd rotate --launcher ai-round --model sonnet --effort low --rotate-ctx 20 ... --json
   ```
4. Confirm `data.status == "pending_ack"` and `data.agent_status == "working"`, then **stop issuing commands and yield** — do NOT close yourself or call `--ack` from the old pane. The successor pane runs `/hcmd-init`, verifies state, runs `hcmd rotate --ack <old_pane_id> --json`, and resumes the explicit foreground `/hcmd-auto` `hcmd wait` loop. (On launch/kickoff failure, `hcmd rotate` automatically closes the broken pane and marks handoff `failed` without locking the 300s cooldown.)
5. If `ROTATE_COOLDOWN_ACTIVE` is returned (within 300s of prior completed/pending rotation), report the remaining cooldown to the user and stop autonomous looping instead of thrashing.

## 7. Token Economy Rules

- **Lightweight Commander**: Pin Commander rotations to a fast/cheap model (`--model gemini-4-hydrogen-medium` or `--launcher ai-round --model sonnet --effort low`, or `HCMD_ROTATE_MODEL` / `HCMD_ROTATE_EFFORT`), since Commander only triages JSON deltas and routes prompts.
- **1–2 turns per wakeup**: Combine `--commit-pending`, `--stage-cursor`, and `--rotate-ctx 20` in `hcmd wait` so routine cycles never waste extra turns on separate `commit-cursor` or `self-context` calls.
- **Code-level wakeup suppression**: Use `--transitions-only --wait-subtabs-done --settle-window 15 --peek-lines 15 --max-peek-chars 800` by default; add `--wake-policy urgent-only` when workers need no intermediate steering. Call `hcmd peek <ws> --lines 60` only when `truncated: true` cuts off needed evidence or an approval prompt.
- **Worker hygiene**: Direct Space Leads to use `--launcher shell` (`hcmd tab spawn --launcher shell` / `hcmd pane spawn --launcher shell --cmd ...`) for pure build/test/log-tail steps, use `--model`/`--effort` tiering for routine repro/sync workers, and keep concurrency conservative (`HCMD_MAX_SPACE_AGENTS`, `HCMD_MAX_SESSION_AGENTS`).
- **Zero-token 10-minute reporting & sticky decisions (`auto.db`)**: Do NOT print long activity summaries on every routine wakeup, and never spawn an extra `ay` agent tab just to summarize status. Persistent state lives in WAL-mode SQLite (`${XDG_STATE_HOME:-~/.local/state}/herdr-commander/auto.db`, with automatic natural-key rebinding across Herdr/host restarts). Use the zero-token shell reporter (`hcmd auto report` / `hcmd auto dashboard --interval 600` in a `--launcher shell` tab) and background `systemd --user` watcher (`hcmd auto daemon` via `just daemon::setup && just daemon::enable && just daemon::up`):
  - Persist human choices: `hcmd auto decision add "<summary>" --workspace <ws> --recommendation "..."`
  - Inspect / resolve choices: `hcmd auto decision list` / `hcmd auto decision resolve <id> --note "..."`
- **Zero fluff between cycles**: On routine allowlisted cycles or silent `timeout` re-arms, issue the next tool call directly without verbose status prose; emit full Korean summaries only when surfacing human decisions or on `no_active_work`.
