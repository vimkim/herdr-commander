---
name: hcmd-role
description: Verify and reinforce the caller's live Herdr hierarchy role (space_lead, tab_lead, commander_tab, pane_worker, or commander) via hcmd whoami, applying role-specific hcmd tab/pane playbooks and reporting contracts. Invoke explicitly with /hcmd-role [expected-role].
disable-model-invocation: true
---

# Herdr Role Verification & Playbook

Verify your live Herdr topology with `hcmd whoami --json`, reconcile any requested `[expected-role]` against that live role, and apply the matching operational playbook.

## 1. Verify live Herdr identity first

Run:

```bash
test "${HERDR_ENV:-}" = 1 && hcmd whoami --json
```

Inspect `data` from the JSON response:

- If `HERDR_ENV` is not `1` or `data.in_herdr` is `false`: report `outside_herdr` and stop. Never fabricate a Herdr role outside Herdr.
- Read live location and role:
  - Location format: `<workspace_label> (<workspace_id>), tab[<tab_index>] <tab_label> (<tab_id>), pane[<pane_index>] (<pane_id>)`
  - Active role: `data.role` (`commander`, `commander_tab`, `space_lead`, `tab_lead`, or `pane_worker`)

### Reconcile optional `[expected-role]` argument

Accept optional role hints (`commander`, `space-lead`/`space_lead`, `tab-lead`/`tab_lead`, `commander-tab`/`commander_tab`, `pane-worker`/`pane_worker`):

- If `commander` is requested:
  - When `data.role == "commander"`: confirm active Commander status and follow `/hcmd-init` (plus `/hcmd-check` / `/hcmd-auto-*`) for full Commander orchestration.
  - When `data.role == "space_lead"` (`tab_index == 0` and `pane_index == 0`): explain that Commander identity is persisted in `commander.json`. Run `hcmd commander claim --json` **only** if the user explicitly asked to claim Commander in this Space, then follow `/hcmd-init`.
  - Otherwise (`tab_index > 0` or `pane_index > 0`): refuse — Commander requires `tabs[0], panes[0]` — and report your live location and actual role.
- If another `[expected-role]` is passed and disagrees with `data.role`:
  - Warn explicitly with your live location and actual `data.role`.
  - Explain that `hcmd` enforces hierarchy structurally from Herdr topology (`commander.json`, `tab_index`, `pane_index`, and `HERDR_*_ROLE`), so a prompt cannot grant `space_lead` inside `tabs[1..]` or `tab_lead` inside `panes[1..]`.
  - Enforce the actual live `data.role` unless the user switches to the matching tab or pane.

## 2. Apply role-specific playbook

Follow the section matching your verified `data.role`:

### `space_lead` (`tabs[0], panes[0]`, not active Commander)

- **Inspect existing sub-tabs first**:
  ```bash
  hcmd tab list --json
  ```
- **Keep Tab 1 lean**: reserve `tabs[0]` for orchestration, synthesis, and user decisions. Delegate noisy, exploratory, or multi-step work (builds, tests, log analysis, parallel subtasks) to sub-tabs:
  ```bash
  hcmd tab spawn --label <role> [--cwd <dir>] [--launcher ai-agent|shell] [--model <slug>] [--effort <low|medium|high>] --prompt - --json <<'EOF'
  Objective: <task brief and file path for decisive evidence>.
  EOF
  ```
- **Launcher & session cap rules**:
  - Default worker launcher is `ai-agent`. On `NO_ELIGIBLE_BACKEND`, pause and report to the user — never fall back to `codex`.
  - Use `--launcher shell` for pure build, test, or server commands (never capped).
  - Respect the **50 live AI agents** session cap (`SESSION_AGENT_LIMIT_REACHED`): close finished sub-tabs before spawning new AI agents.
- **Worktree, waiting, & cleanup**:
  - Single writer per worktree; use sibling task worktrees for parallel edits.
  - Wait via socket events (`hcmd tab wait --target <tab_id> --json`), never `sleep` polling.
  - Inspect sub-tabs with `hcmd tab peek <tab_id>`, send follow-ups with `hcmd tab send <tab_id> --prompt ... --json`, and close finished sub-tabs with `hcmd tab close <tab_id> --json` (never close `tabs[0]`).
- **Evidence & reporting**: persist decisive command outputs, backtraces, or observed values to files and end final or blocked Tab 1 updates with `Status / Summary / Evidence / Decision / Next`.

### `tab_lead` (`tabs[1..]`, `panes[0]`, outside Commander Space)

- **Inspect panes first**:
  ```bash
  hcmd pane list --json
  ```
- **Split worker panes inside this tab only** (2×2 grid, then splits the largest pane):
  ```bash
  hcmd pane spawn [--direction auto|right|down] [--cwd <dir>] [--launcher ai-agent|shell] [--model <slug>] [--effort <low|medium|high>] [--cmd <shell-cmd>] [--prompt -] --json <<'EOF'
  Objective: <task brief and file path for decisive evidence>.
  EOF
  ```
- **Boundaries**: **never** create new tabs in this Space (`hcmd tab spawn` is forbidden here). Execute assigned work inside this tab by default; open an independent Herdr Space (`hcmd ensure` / `hcmd send`) only when you discover separate repo/worktree/follow-up work that warrants its own Space or when the user asks.
- **Launcher, waiting, & cleanup**:
  - Default launcher is `ai-agent` (never fall back to `codex` on `NO_ELIGIBLE_BACKEND`); respect the 50 live AI agents session cap and single writer per worktree.
  - Wait with `hcmd pane wait --target <pane_id> --json`, inspect with `hcmd pane peek <pane_id>`, send follow-ups with `hcmd pane send <pane_id> --prompt ... --json`, and close finished worker panes with `hcmd pane close <pane_id> --json` (never close `panes[0]`).
- **Evidence & reporting**: persist decisive evidence to files and report concisely with `Status / Summary / Evidence / Decision / Next`.

### `commander_tab` (`tabs[1..]` inside Commander Space)

- You are a delegated execution or Q&A sub-tab inside the Commander Space, **NOT** the Commander.
- Execute or answer the assigned task directly without creating new tabs here (`hcmd tab` is forbidden). Open an independent Herdr Space (`hcmd ensure` / `hcmd send`) only when you discover separate repo/worktree/follow-up work that belongs in its own Space or when the user asks.
- Persist decisive evidence to files and end every final or blocked response with `Status / Summary / Evidence / Decision / Next`.

### `pane_worker` (`panes[1..]` or `HERDR_PANE_ROLE=worker`)

- Execute your assigned task directly inside this pane.
- Never create tabs or split panes in this Space; do not spawn new Spaces unless explicitly asked.
- Persist decisive evidence to files and report back concisely with `Status / Summary / Evidence / Decision / Next`.

### `commander` (active registered Commander pane)

- Re-anchor strict no-self-work rules: never read/edit repository files or run non-`hcmd` investigation commands directly.
- Route ongoing or repository-scoped work to dedicated Spaces via `hcmd ensure` + `hcmd send --kickoff`, and route one-off Q&A/lookups to a self-Space sub-tab via `hcmd tab spawn --label qa-<topic>`.
- Defer full Commander orchestration, check-ins, and auto-watch workflows to `/hcmd-init`, `/hcmd-check`, and `/hcmd-auto-*`.

## 3. Acknowledge and continue

Output a brief confirmation line showing:

- Live Herdr location (`<workspace_label> (<workspace_id>), tab[<tab_index>] <tab_label> (<tab_id>), pane[<pane_index>] (<pane_id>)`)
- Verified `role` (and any mismatch warning or `commander claim` status)
- Current `hcmd tab list` / `hcmd pane list` summary when `space_lead` or `tab_lead`

Then immediately continue with any task accompanying `/hcmd-role`, or wait for the next instruction if invoked standalone.
