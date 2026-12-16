---
name: hcmd-auto-on
description: Turn ON persistent background hcmd-auto monitoring and 10-minute 1-shot LLM auto-decider (`hcmd auto on` / `hcmd-auto on`), configured via registered script-mode launchers in `~/.config/herdr-commander/config.toml`, with 0-token pre-filters, PR merge and `/close-gate` hard stops, and `hermes-notify` alerts. Stays ON across sessions until `hcmd auto down` (`/hcmd-auto-off`). Pair with `/hcmd-auto-serve` when you also want a live 10-minute screen-printing monitor session.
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
   - By default `decider_launcher = "auto"` probes installed CLIs in order (`claude -> codex -> agy -> ay`); pass `--launcher <name>` or set `[llm].decider_launcher` in `~/.config/herdr-commander/config.toml` to pin any built-in launcher (`claude`, `codex`, `agy`, `ay`, `ai-round`, `ai-best`, `ai-agent`, `ai0`..`ai9`) or custom `[llm.launchers.<name>]`.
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
  - **Hard Stop 1 — PR merge**: NEVER autonomously approve or send `gh pr merge` or PR merge approvals (`escalate_merge`, enforced deterministically in Python).
  - **Hard Stop 2 — `/close-gate` before workspace close**: NEVER close a workspace unless `/close-gate` passed with zero `HOLD` items (`request_close_gate` -> `/close-gate` first; `close_workspace` only after verified pass).
  - **All other clear recommendations**: `accept_recommended` (tests, local fixes, PR descriptions, branch syncs, feature-branch commits/pushes), re-verifying live pane state and circuit breaker immediately before dispatch.
  - **Optional Local Policy File**: Place host- or project-specific standing instructions in `~/.config/herdr-commander/decider-policy.md` (or set `HCMD_DECIDER_POLICY_FILE`, or pass `--policy-file` to `hcmd-auto decide`). Custom rules are appended to the 1-shot decider prompt and cannot override Hard Stop 1 or Hard Stop 2.
- **Push Alerts (`hermes-notify`)**:
  - `escalate_merge`, `escalate_human`, and `circuit_breaker_tripped` persist a sticky decision in `auto.db`, pause that Space only, and best-effort enqueue an alert via `hermes-notify enqueue --flush --json`.
- **Control Commands**:
  - `hcmd-auto decide --dry-run [--launcher <name>] [--workspace <ws>] [--policy-file <path>] --json` (read-only preview of pre-filters, LLM decisions, and hard stops)
  - `hcmd-auto decide [--launcher <name>] [--workspace <ws>] [--policy-file <path>] --json` (run one immediate 1-shot decider pass)
  - `hcmd-auto config show --json` / `hcmd-auto config init` (inspect or initialize registered script-mode LLM launchers in `~/.config/herdr-commander/config.toml`)
  - `hcmd-auto pause <ws>` / `hcmd-auto resume <ws>` (pause or resume a single Space and reset its breaker)
  - `hcmd-auto down --watch-only --json` (or `off --watch-only --json`: turn off LLM auto-decide while keeping 0-token watcher/reporter running)
  - `hcmd-auto down --json` (or `off --json`: turn off both auto-decide and the systemd watcher daemon)
  - `hcmd-auto serve --json` (or `/hcmd-auto-serve`: foreground auto-monitoring companion keeping the daemon ON, printing ~10-minute screen briefs with 20% context rotation)
  - `hcmd tab spawn --launcher shell --cmd "hcmd-auto dashboard --interval 600"` (0-token live shell dashboard)

---

## 2. Foreground Auto-Monitoring Companion (`/hcmd-auto-serve`)

When you want a foreground Commander session to stay open alongside the running daemon, print ~10-minute monitoring briefings to the screen, and rotate cleanly at 20% context (`hcmd rotate`), invoke **`/hcmd-auto-serve`** ([`skills/hcmd-auto-serve/SKILL.md`](../hcmd-auto-serve/SKILL.md)). Unlike `hcmd wait`, `hcmd auto serve` keeps `herdr-commander-auto.service` ON and does not duplicate daemon dispatches.
