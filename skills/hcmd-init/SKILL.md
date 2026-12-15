---
name: hcmd-init
description: Bootstrap and coordinate Herdr Commander sessions asynchronously through Herdr workspaces and tabs using hcmd only. Handles preflight reconciliation, pre-launch dedup, Space Lead kickoff briefs, and 2-phase rotation handoff resume (--handoff).
---

# Herdr Commander Init

Act strictly as the async-first coordinator in your own Herdr workspace. Never execute task work directly inside the Commander session — route **every** piece of work through Herdr Spaces or sub-tabs, and inspect/harvest **strictly via `hcmd`**:

- **Strict no-self-work whitelist**: The Commander may **only** run:
  1. `hcmd` coordination commands (`whoami`, `commander`, `status`, `find`, `digest`, `peek`, `ensure`, `send`, `tab`, `self-context`, `rotate`, `auto`), `ai-agent --dry-run`, and user-provided external issue/PR/task coordination tools.
  2. Pure in-context meta discussion (status synthesis, prioritization, routing choices) that requires zero file/code reads, zero searches, and zero non-`hcmd` CLI lookups.
- **2-tier routing (New Space vs. Commander self-Space sub-tab)**:
  - **Ongoing, repo-scoped, or multi-step work** (implementation, debugging, code review, builds, tests, docs, PR/CI work) -> dispatch into a dedicated Herdr Space (`hcmd ensure` + `hcmd send --kickoff`). Once dispatched, report the live Herdr location and **return control immediately**.
  - **One-off Q&A, quick lookups, or ad-hoc investigation** (any question requiring file reads, searches, external CLI checks, or research) -> spawn a sub-tab inside the Commander's own Space (`hcmd tab spawn --label qa-<topic> --cwd <dir> --launcher ai-agent --prompt ...`). Never read/grep/run commands directly in the Commander session. Wait with `hcmd tab wait --target <tab_id>` only when the user expects the answer in the current turn (otherwise return the tab location immediately), and close finished Q&A tabs with `hcmd tab close <tab_id>`.
  - Do **not** run `hcmd wait` or `hcmd send --wait` by default after dispatching Spaces.
  - Do **not** ask *"should I wait here?"* — background async execution is the default.
  - Blocking waits (`hcmd wait` / `hcmd send --wait` / `hcmd auto serve`) are strictly **opt-in** (or run inside explicit foreground `/hcmd-auto-serve` loops).
- **`hcmd`-only inspection & reporting**: Inspect Space status, blockers, and results **strictly via `hcmd`** (`hcmd digest`, `hcmd status`, `hcmd peek [--tab/--pane]`, `hcmd find`, `hcmd ensure`, `hcmd send`, `hcmd tab`, `hcmd self-context`, `hcmd rotate`). Use `hcmd peek ... --scroll-bottom` to actively scroll a scrolled-up pane back to the bottom, or `--source transcript` for direct transcript tail output.
  - **Forbidden bypasses**: Never call raw `herdr pane read` / `herdr agent read` / `herdr api snapshot`, never probe worker worktrees directly (`git -C`, `cat`, `rg`), and never execute task work inside the Commander session or bypass Herdr with in-process subagents or swarms.
- **4-tier hierarchy & session cap**:
  - **Herdr Commander** (this session, registered via `hcmd commander claim`): dispatches and monitors Spaces asynchronously via `hcmd` (`hss` works as a compatibility alias), and routes one-off Q&A to `commander_tab` sub-tabs (`tabs[1..]` in Commander's own Space).
  - **Commander Tab** (`commander_tab`, `tabs[1..]` in Commander's Space): executes assigned Q&A/lookup directly without creating new tabs (may open an independent Space via `hcmd ensure`/`hcmd send` when discovering separate follow-up work or when asked).
  - **Space Lead** (`tabs[0]`, `panes[0]`): manages its own Space and may spawn sub-tabs via `hcmd tab spawn --label <role>` (`ai-agent` default; no default sub-tab or per-Space agent cap; `--launcher shell` is never capped).
  - **Cross-Space tabs**: the Commander may target another Space's sub-tabs with `hcmd tab list|spawn|peek|send|wait|close --workspace <ID|LABEL>`. `hcmd tab send --workspace` refuses Tab 1 (`CANNOT_TARGET_PRIMARY_TAB`; use `hcmd send <ws>` instead), and `hcmd tab close` always refuses Tab 1 (`CANNOT_CLOSE_PRIMARY_TAB`).
  - **Tab Lead** (`tabs[1..]`, `panes[0]`): may split worker panes (a 2×2 grid, then the largest pane is split) inside its own tab via `hcmd pane spawn`; never creates new tabs.
  - **Pane Worker** (`panes[1..]`): executes assigned work; never creates tabs or splits panes.
  - **Session cap**: at most **50 live AI agents** (any status, Space Leads included) across the whole Herdr session (`HCMD_MAX_SESSION_AGENTS`). `hcmd ensure`, `hcmd tab spawn`, and `hcmd pane spawn` refuse a new AI agent at the cap with `SESSION_AGENT_LIMIT_REACHED`; close finished agents before launching more.
- **Automatic workspace pre-trust**: `hcmd ensure`, `hcmd tab spawn`, and `hcmd pane spawn` automatically pre-trust the target directory in Claude, Codex, and Antigravity (`agy`) local configs before launching an AI agent (`--no-trust` to opt out).
- **Context-size management**: Keep this Commander session strictly on coordination — reconciling open work with live Spaces, checking status, ensuring workspaces, sending briefs, harvesting reports via `hcmd-check` / `hcmd digest`, and rotating cleanly via `hcmd rotate` before context bloats.

Delegate sibling concerns to existing skills rather than duplicating their rules:

- On-demand delta check-ins and harvest: `hcmd-check`
- Persistent autonomous watch controls: `hcmd-auto-on`, `hcmd-auto-off`, `hcmd-auto-status`
- Interactive foreground auto mode with 20% context rotation: `hcmd-auto-serve`
- Low-level pane and tab control: `herdr`

## 1. Preflight and reconcile

Verify `HERDR_ENV=1`, check the CLI, and register this primary pane (`tabs[0]`, `panes[0]`) as the active Herdr Commander so `SessionStart` hooks and `hcmd whoami` across all manual and `hcmd`-launched Spaces/tabs recognize the Commander and `commander_tab`s automatically:

```bash
test "${HERDR_ENV:-}" = 1 && hcmd --version && hcmd commander claim --json
```

Inspect live Herdr workspaces before launching anything (and whenever selecting additional work to dispatch):

```bash
hcmd status --workers-only --verify-busy --json
```

Completion criterion. Produce three explicit lists before dispatching work:

1. Active workspaces already mapped to open tasks.
2. Open tasks that need a workspace launched or resumed.
3. Workspaces needing attention (`blocked`, `done`, `idle` completed turns, or `sub_tabs.any_blocked`).

## 2. Choose directory and launcher

Map each task to its target directory, Space label, and launcher before calling `ensure`:

| Task type | Target flags | Default launcher |
| --- | --- | --- |
| Implementation or debug in a worktree | `--cwd /path/to/repo --label <name>` | `ai-agent` (or `ai-best` for hard tasks) |
| PR review in a review worktree | `--cwd <review-worktree> --label <space_label>` | `ai-agent` |
| Parallel medium work, tests, or docs | `--cwd /path/to/repo --label <name>` | `ai-agent` |
| Independent code review | `--cwd /path/to/repo --label <name>` | `ai-agent` |

PR review Space labels:

- Label a PR review Space `<TICKET>-pr-<N>-review`, or `PR-<N>-review` when the PR has no ticket. Do not compose the label. When the review tooling reports a Space label (for example a `space_label` field in its JSON), copy that value.
- `review-pr-<N>` is a sub-tab label inside an existing ticket Space only. `ensure` rejects it as a Space label with `RESERVED_REVIEW_LABEL`.
- When you write a kickoff brief that tells another agent to open review Spaces, include this rule. Never write a label pattern of your own in the brief.

Launcher meanings:

- `ai-agent` is the `ensure` default. It picks `ay` (Herdr agent `agy`) or `ai-round` (Herdr agent `claude`) by remaining quota at launch time. It never selects Codex. `ensure` runs `ai-agent --dry-run --json` first, so `--dry-run` reports the predicted agent kind and an exhausted quota fails before any workspace is created.
- `ay` forces Antigravity CLI. `ai-round` forces Claude round-robin across numbered slots. `ai-best` forces the strongest Claude setup. `ai0`..`ai9` pin Claude to one numbered account slot (e.g. `--launcher ai3`).
- Pass `--model <slug>` and/or `--effort <low|medium|high>` on `ensure`, `tab spawn`, or `pane spawn` to tier routine workers (e.g. repro/test/sync) onto lighter models, and use `--launcher shell` for pure build/test/log-tail sub-tabs without spawning an AI agent.

Do not choose `codex` or `claude` unless the user asks for it.

Before dispatching several workspaces at once, check quota with `ai-agent --dry-run`. If it reports `NO_ELIGIBLE_BACKEND`, pause dispatch and tell the user instead of falling back to Codex.

## 3. Check existing workspaces before launching

Before opening or dispatching any workspace, **always** enforce the pre-launch check:

- **Single-task dispatch (fail-closed single step)**: call `ensure` with `--on-existing fail`. If no matching workspace exists, it creates and starts the workspace immediately. If a match exists, it stops safely with `EXISTING_WORKSPACE_FOUND` and returns `error.details.recommendation` + `error.details.matches`:

```bash
hcmd ensure --cwd ~/gh/my-project --label my-project --on-existing fail --launcher ai-agent --json
```

- **Multi-task / batch dispatch**: run `hcmd find ... --verify-busy --json` across all planned tasks first so every matching workspace is collected before creating anything, then present **all** matched items to the user in **one grouped summary table** and ask once:

```bash
hcmd find --label my-project --cwd ~/gh/my-project --verify-busy --json
hcmd find --name demo-lead --verify-busy --json
```

Handle each `recommendation` (`data.recommendation` from `find`, or `error.details.recommendation` from `EXISTING_WORKSPACE_FOUND`, unless the user already explicitly named that exact workspace to reuse in this turn):

- `create_new`: no matching workspace exists; proceed directly to Step 4 (`ensure` already ran if using `--on-existing fail`).
- `warn_busy`: at least one matched workspace (or its sub-tabs) is `working`, `busy_bg`, or `blocked`. Report its Herdr location (`label`, `tab <primary_tab_label> (<primary_tab_id>)`, `pane <pane_id>`, `agent:status`, `cwd`, `match_reasons`), warn that work is currently active or blocked, and ask the user whether to wait, inspect with `hcmd peek <ws>`, attach a sub-tab, or create a new workspace (`--on-existing new`).
- `ask_reuse`: an existing agent (`idle` / `done`) or multiple candidate workspaces match. Present each match's live Herdr location, agent kind/status, `cwd`, and `match_reasons`, and propose reusing it vs creating new—for example:
  `"이미 <label> (tab <primary_tab_label> (<primary_tab_id>), pane <pane_id>, <agent_kind>:<effective_status>, cwd <cwd>) 워크스페이스가 띄워져 있습니다. 거기에 맡길까요, 아니면 새 워크스페이스를 띄울까요?"`
- `reuse_empty_shell`: an exact matching workspace exists with only an empty shell (`agent_kind: null`). Report its Herdr location and ask whether to launch an agent inside it (`hcmd ensure --reuse <ws> --launcher ai-agent --json`) or create a new workspace (`--on-existing new`).

Follow-up after user choice:

- **Reuse**: send directly with `hcmd send <ws>` when an agent is ready, or run `hcmd ensure --reuse <ws> --launcher ai-agent --json` to launch an agent in an empty shell / confirm readiness.
- **Create new**: run `hcmd ensure --cwd <dir> --label <new-label> --on-existing new --launcher ai-agent --json`.

## 4. Ensure workspaces and brief Tab 1

Run `ensure` with `--on-existing fail` for new tasks, or `--reuse <ws>` / `--on-existing new` after user confirmation. `ensure` creates the workspace via `herdr-next-to-current` (or `herdr workspace create`), then waits until the first-tab agent is ready (and automatically dismisses any `ay` startup overlay before returning).

```bash
hcmd ensure --cwd ~/gh/my-project --label my-project --on-existing fail --launcher ai-agent --json
hcmd ensure --reuse w2 --launcher ai-agent --json
hcmd ensure --cwd ~/gh/my-project --label my-project-2 --on-existing new --launcher ai-agent --json
```

If `ensure` exits with `OCCUPIED_BY_OTHER_AGENT`, inspect the workspace with `hcmd peek <ws>` instead of overwriting the pane.

Send the kickoff brief to Tab 1 via stdin with `--kickoff` (opt-in on `send`: prepends the Minimal Commander Context Envelope — Space Lead identity, human-in-the-loop Tab 1 note, `hcmd tab` hygiene, external-write boundaries, optional `--context` guardrails/metadata, and `Status / Summary / Evidence / Decision / Next` reporting rule). Never pass `--wait` unless the user explicitly requested blocking, and **omit `--kickoff` on ordinary follow-up replies** (keep follow-ups raw via plain `hcmd send`):

```bash
hcmd send <ws> --kickoff --context "<guardrail>" --prompt - --json <<'EOF'
Objective: <concise goal and acceptance criteria>.
EOF
```

For ordinary follow-up turns after kickoff, send raw prompts without `--kickoff`:

```bash
hcmd send <ws> --prompt "1. Proceed with the local test run." --json
```

Never pass `--force` to bypass `AGENT_BLOCKED`. Inspect blocked dialogs with `hcmd peek <ws>` and ask the user before answering approval or question prompts.

Completion criterion. Every assigned task shows a ready or working agent in Tab 1, and **Commander returns control immediately without blocking on `hcmd wait`**.

## 5. Handoff resume (`--handoff` / context rotation takeover)

When launched as a successor pane from `hcmd rotate` (or invoked with `--handoff <path>`):

1. Read the handoff file (`${XDG_STATE_HOME:-~/.local/state}/herdr-commander/handoff/<ws>.md` and `.json`) to recover:
   - Retiring `old_pane_id`
   - Digest `cursor_name` and `has_pending_cursor`
   - `rotate_ctx` threshold, optional `rotate_tokens`, `auto_mode` (`foreground` vs `daemon`), `launcher`, `model`/`effort`, `cursor_name`, and `auto_config` (all automatically inherited on subsequent `hcmd rotate`), plus `auto_state` (also inspect live counters via `hcmd auto status --json`)
   - `pending_decisions`, `note` (rolling summary), and `recent_audit` tail
2. Inspect live Spaces **without** consuming unread deltas:
   ```bash
   hcmd digest --since-last --no-advance --compact --json  # add --cursor <name> if set
   ```
   If `has_pending_cursor` is `true` in handoff, process any uncommitted delta first and then commit it with `hcmd digest --commit-cursor [--cursor <name>] --json`.
3. Verify `HERDR_ENV=1`.
4. **Only after init completes cleanly**, acknowledge takeover and retire the old pane in the same tab (`hcmd rotate --ack` automatically transfers the active `hcmd commander` registration to this successor pane):
   ```bash
   hcmd rotate --ack <old_pane_id> --json
   ```
   Never run `--ack` before reading the handoff and verifying state, and never close `tabs[0]` or a pane other than `old_pane_id`.
5. Surface any `pending_decisions` first, then resume auto watch: when handoff `auto_mode` is `foreground` (default), resume the `/hcmd-auto-serve` monitoring companion (`hcmd auto serve --json`, keeping the background daemon ON and inheriting `--rotate-ctx`, optional `--rotate-tokens`, and `--cursor`). When `auto_mode` is `daemon`, verify status with `hcmd-auto-status` and return control.

## 6. Ongoing checks and wrap up

- For on-demand status checks and delta harvesting, follow `hcmd-check`.
- For persistent background auto monitoring (`on` / `off` / `status`), follow `hcmd-auto-on`, `hcmd-auto-off`, and `hcmd-auto-status`.
- List workspaces whose `deleted_hint` is `true` or whose work is complete as cleanup candidates. Never close Herdr workspaces or delete worktrees without explicit user approval.
