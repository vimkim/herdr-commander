<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="herdr-commander (hcmd and hcmd-auto) control plane for Herdr workspaces">
  </picture>
</p>

<p align="center"><strong>English</strong> · <a href="./README.ko.md">한국어</a></p>

`herdr-commander` (`hcmd`, `hcmd-auto`, legacy alias `hss`) inspects Herdr workspaces by first-tab layout order, subscribes to Unix socket events instead of polling with `sleep`, and runs a persistent background auto-mode daemon with deterministic Python guardrails. It requires Python 3.11 or newer and uses the standard library only.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="herdr-commander control plane connecting CLI commands, Snapshot parser, Orchestrator, Auto daemon, and Herdr Unix socket">
  </picture>
</p>

`hcmd` connects to the Herdr Unix socket (`HerdrSocketClient`) and resolves `tabs[0]` and `panes[0]` in layout order for every Space rather than assuming `t1` or `number == 1`. Before launching or sending prompts, `snapshot.py` verifies `busy_bg` state from Claude and Antigravity detection buffers while `orchestrate.py` enforces 4-tier spawning limits and pre-launch duplicate checks. Separate `hcmd-auto` subcommands toggle SQLite configuration in `auto.db` and start or stop the user-level `systemd` watcher daemon.

## Quickstart

Install the CLIs (`herdr-commander`, `hcmd`, `hcmd-auto`, `hss`) and skills from a clean `main` checkout, then print the first-tab status of every Space:

```bash
just sync
hcmd status
just --choose
```

`just --choose` lists the zero-argument recipes from [`justfile`](./justfile), [`hcmd.just`](./hcmd.just), and [`daemon.just`](./daemon.just) and runs the one you pick.

## Auto mode architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/auto-mode-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/auto-mode-light.svg">
    <img src="./assets/readme/auto-mode-light.svg" width="100%" alt="hcmd-auto persistent systemd daemon, SQLite WAL state, 0-token pre-filters, 1-shot LLM decider, Python hard stops, and hermes-notify escalation flow">
  </picture>
</p>

Default `hcmd-auto` mode runs inside `herdr-commander-auto.service` (`systemd --user`), not inside the chat session that turned it on. Talking to the calling session or closing that pane does not stop the daemon; it stays active until you run `hcmd-auto down` (or `hcmd-auto off` / `/hcmd-auto-off`).

By default `decider_launcher = "auto"` auto-detects the first installed CLI in order (`claude -> codex -> agy -> ay`). You can pin a script-mode (`-p`) LLM launcher (`claude`, `codex`, `agy`, `ay`, `ai-round`, `ai-best`, `ai-agent`, `ai0`..`ai9`, or custom `[llm.launchers.<name>]`) and `rotate_launcher` defaults in `~/.config/herdr-commander/config.toml` (separate from `~/.config/herdr/config.toml`, because `herdr config check` rejects unknown sections).

### Lifecycle and stop conditions

| Mode or action | How to trigger | What runs | When it stops |
| --- | --- | --- | --- |
| Full auto mode | `hcmd-auto on` or `/hcmd-auto-on` | `auto.db` sets `enabled=1, auto_decide_enabled=1` and starts `herdr-commander-auto.service` (10m watcher, reports, and 1-shot configured script-mode LLM decider) | Stays ON across sessions and chat turns until `hcmd-auto down` (`off`) or `/hcmd-auto-off` |
| Watch-only mode | `hcmd-auto on --watch-only` or `hcmd-auto down --watch-only` | `auto.db` sets `enabled=1, auto_decide_enabled=0`; `herdr-commander-auto.service` writes 0-token reports without LLM calls | Stays ON across sessions until `hcmd-auto down` (`off`) |
| Off (default) | `hcmd-auto down`, `hcmd-auto off`, or `/hcmd-auto-off` | Sets `enabled=0, auto_decide_enabled=0` and stops `herdr-commander-auto.service`; preserves open sticky decisions | Stopped immediately until the next `hcmd-auto on` |
| Live status | `hcmd-auto status` or `/hcmd-auto-status` | Read-only check of `auto_decide`, active `decider_launcher`, `daemon_running`, `effective_mode`, tick timestamps, open decisions, and circuit breakers | Read-only (no state change) |
| Per-Space pause or cooldown | `hcmd-auto pause <ws>`, `escalate_merge`, `escalate_human`, circuit breaker, or manual input | Pauses only that Space on escalation/breaker cap (default 5) or skips it for 300s after manual focus or unsent draft text | Clears on `hcmd-auto resume <ws>`, `hcmd-auto reset --workspace <ws>`, or after 300s cooldown |
| Foreground auto mode | `hcmd auto serve` or `/hcmd-auto-serve` | Companion session keeping `herdr-commander-auto.service` ON, waiting for ~10m daemon ticks / new decisions, printing screen briefs, and rotating at 20% context (`hcmd rotate`) | Stops on user interruption or when stopped by the user; daemon stays ON until `hcmd auto down` |

### CLI and skill mapping

| CLI command | Skill | Role |
| --- | --- | --- |
| `hcmd auto on [--launcher <name>] --json` | `/hcmd-auto-on` | Enable `auto.db` flags, start `herdr-commander-auto.service`, and return control immediately |
| `hcmd auto down --json` (`off`) | `/hcmd-auto-off` | Disable flags and stop `herdr-commander-auto.service` (`--watch-only` keeps 0-token reports) |
| `hcmd auto status --tail 5 --json` | `/hcmd-auto-status` | Read-only view of Auto-decide ON/OFF, active `decider_launcher`, daemon PID, last ticks, and open decisions |
| `hcmd auto serve --json` | `/hcmd-auto-serve` | Foreground auto-monitoring companion keeping the daemon ON, printing ~10m screen briefs, and rotating at 20% context |
| `hcmd auto config show` / `init` | | Inspect or initialize registered script-mode LLM launchers in `~/.config/herdr-commander/config.toml` |
| `hcmd auto decide --dry-run [--launcher <name>] --json` | | Preview 0-token pre-filters, 1-shot LLM triage, and hard stops without dispatching |
| `hcmd auto pause <ws>` / `resume <ws>` | | Pause a single Space or resume it and reset its circuit-breaker counter |
| `hcmd auto decision list` / `resolve <id>` | | Inspect or resolve sticky human decisions stored in WAL SQLite |

Before invoking the configured script-mode LLM decider (`claude -p`, `codex exec`, `agy --print`, `ay --print`, or custom `argv_json`) on any 10-minute tick, `auto_decider.py` runs 0-token pre-filters: `verify_agent_busy` for Claude and Antigravity (`busy_bg`), a 300-second user activity cooldown, non-empty prompt-buffer detection, paused/excluded/circuit-breaker checks, and a skip key that combines a normalized 40-line SHA-256 content hash with the triage policy fingerprint and sub-tab state (a policy change or sub-tab update re-triages an unchanged pane once). When zero candidates qualify, the daemon skips the LLM call completely. After the LLM returns JSON, Python hard stops deterministically convert any PR merge instruction into `escalate_merge`, block workspace closure unless `/close-gate` passed with zero `HOLD` items, pause the Space, record a sticky decision in `auto.db`, and enqueue a `hermes-notify` alert. You can append project- or host-specific standing guidance without modifying the repo by placing Markdown in `~/.config/herdr-commander/decider-policy.md` (or setting `HCMD_DECIDER_POLICY_FILE`, or passing `--policy-file` to `hcmd-auto decide`); custom rules can never override the PR merge or `/close-gate` hard stops. Both the decider and `hcmd check` embed the same criteria from `triage_policy.py` plus this custom policy, and a `wait_external` verdict carries an optional `next_step` for the user. Open manual or `blocked:` decisions of a Space closed for 24 hours are archived (`dismissed` with an `auto-archived: space closed` note); `hcmd auto decision reopen <id>` restores one.

Set up the `systemd --user` unit once per host, then turn auto mode on, check it, and turn it off (`hcmd-auto off` is an alias for `down`):

```bash
just daemon::setup
just daemon::doctor
just daemon::enable
hcmd-auto config init
hcmd-auto on
hcmd-auto status
hcmd-auto down
```

## Commands and guardrails

All commands accept `--json`, `--plain`, `--no-color`, and `--socket PATH`. Under `--json`, stdout prints `{ "ok": true, "schema_version": 1, "data": ... }` on success, and errors print `{ "ok": false, "error": { ... } }` to stderr.

### Core `hcmd` commands

```bash
hcmd check
hcmd check --no-advance --dry-run --json
hcmd digest --since-last --compact --json
hcmd status --workers-only --verify-busy --json
hcmd find --label my-project --cwd ~/gh/my-project --verify-busy --json
hcmd ensure --cwd ~/gh/my-project --label my-project --on-existing fail --launcher ai-agent --json
hcmd send w1 --kickoff --context "Repo: my-project" --prompt "Objective: run unit tests." --json
hcmd peek w1 --lines 60
hcmd self-context --rotate-ctx 20 --rotate-tokens 60k --json
hcmd rotate --rotate-ctx 20 --rotate-tokens 60k --json
```

`hcmd check` turns the `digest --since-last --compact` delta into a short Korean decision-first brief. When nothing changed and nothing is still blocked, it prints `변경 없음 — 활성 N개, 유휴 M개` without calling an LLM. Otherwise it re-reads blocked or truncated panes at 60 lines, sends a structured summary to a toolless 1-shot script-mode launcher (`[llm].check_launcher`, falling back to `decider_launcher`; override with `--launcher`, `--model`, `--effort`, `--timeout`), and renders the brief in Python with `digest` jump numbers, `web_url` links, and workspace IDs. The cursor is staged before the LLM call and committed only after it succeeds, so a timeout or quota error does not lose the delta. `--with-auto-decisions` adds open `auto.db` decisions for live Spaces, and `--dry-run` previews the LLM input without calling it. When `auto.db` exists, each brief is also saved for `hcmd-web`: one triage snapshot per Space, the run time and overview, and one `hcmd-check:<binding>` decision per Space for `decision` items (no alert, no pause, skipped when another open decision covers the Space).

### 4-tier hierarchy and default caps

| Tier | Scope | CLI subcommand | Default cap and env var |
| --- | --- | --- | --- |
| Commander | Cross-workspace async dispatch | `hcmd ensure` | Excludes own `HERDR_WORKSPACE_ID`; `HCMD_MAX_SESSION_AGENTS=50` |
| Space Lead | `tabs[0]`, `panes[0]` | `hcmd tab` | `HCMD_MAX_SESSION_AGENTS=50`; `HCMD_MAX_SUB_TABS`, `HCMD_MAX_SPACE_AGENTS` unlimited (`0`) |
| Tab Lead | `tabs[1..]`, `panes[0]` | `hcmd pane` | `HCMD_MAX_SESSION_AGENTS=50`; `HCMD_MAX_WORKER_PANES` unlimited (`0`) (no new tabs) |
| Pane Worker | `panes[1..]` | | Task execution only (tab and pane creation blocked) |

The only default cap is `HCMD_MAX_SESSION_AGENTS=50`: at most 50 live AI agent panes (any status, Space Leads included) across the whole Herdr session. `hcmd ensure`, `hcmd tab spawn`, and `hcmd pane spawn` refuse to launch a new AI agent at the cap; reusing a running agent and `--launcher shell` are never refused. Sub-tab, per-Space agent, and worker pane caps are off by default and can be turned on with their `--max-*` flag or `HCMD_MAX_*` env var.

### Sub-tab commands (`hcmd tab`)

A Space Lead manages worker sub-tabs inside its own Space with `hcmd tab`:

```bash
hcmd tab list --verify-busy
hcmd tab spawn --label test --launcher ai-agent --prompt "Run the unit tests."
hcmd tab peek test --lines 60
hcmd tab send test --prompt "Also run the lint check."
hcmd tab wait --target test --timeout 600
hcmd tab close test
```

Every subcommand (`list`, `spawn`, `peek`, `send`, `wait`, `close`) accepts `--workspace <ID|LABEL>` to act on another Space's tabs. A Space Lead, the Commander, or an external orchestrator running outside Herdr can pass it; a Tab Lead or worker gets `NOT_SPACE_LEAD`. External orchestrators such as `cubrid-pr-flow` use it to run a `review-pr-<N>` sub-tab inside an existing ticket Space.

Two guards protect Tab 1, the Space Lead's primary tab:

| Error code | When | Fix |
| --- | --- | --- |
| `CANNOT_TARGET_PRIMARY_TAB` | `hcmd tab send --workspace <ws>` resolves to Tab 1 | Target a non-primary sub-tab, or use `hcmd send <ws>` to reach the Space Lead |
| `CANNOT_CLOSE_PRIMARY_TAB` | `hcmd tab close` resolves to Tab 1, with or without `--workspace` | Pass a worker sub-tab ID or label |

### Exit codes

| Exit code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Domain failure (missing target, occupied pane, blocked/busy agent, timeout) |
| `2` | Invalid CLI usage or flags |
| `75` | Temporary retry-safe Herdr socket error |
| `78` | Environment or configuration error (`HERDR_ENV != 1`, missing unit or binary) |
| `130` | Interrupted by `SIGINT` |

## Architecture and modules

Business logic stays pure in `snapshot.py`, `orchestrate.py`, `check_brief.py`, and `formatters.py`; socket and subprocess I/O stays isolated in `herdr_client.py` and `auto_daemon.py`, and stream/exit handling stays in `cli.py`.

| Component | Responsibility |
| --- | --- |
| [`src/herdr_commander/models.py`](./src/herdr_commander/models.py) | Domain dataclasses, attention order, exit codes, and `CliError` |
| [`src/herdr_commander/config.py`](./src/herdr_commander/config.py) | TOML config loader (`~/.config/herdr-commander/config.toml`) and registered `-p`/script-mode LLM launchers |
| [`src/herdr_commander/herdr_client.py`](./src/herdr_commander/herdr_client.py) | Unix socket RPC/event client and subprocess adapters (`herdr`, `herdr-next-to-current`, `ai-agent`, script-mode LLM launchers, `hermes-notify`), trust config, and policy loader |
| [`src/herdr_commander/auto_store.py`](./src/herdr_commander/auto_store.py) | WAL-mode SQLite store (`auto.db`), reboot rebinding, cooldowns, sticky decisions, audit log, and circuit breaker |
| [`src/herdr_commander/auto_decider.py`](./src/herdr_commander/auto_decider.py) | 0-token pre-filters, 1-shot script-mode LLM decider, Python hard stops (PR merge, `/close-gate`), and escalation handler |
| [`src/herdr_commander/auto_daemon.py`](./src/herdr_commander/auto_daemon.py) | `systemd --user` control, socket event watcher, 10-minute report writer, shell dashboard, and prerequisite doctor |
| [`src/herdr_commander/snapshot.py`](./src/herdr_commander/snapshot.py) | Pure snapshot parsing, `tabs[0]` / `panes[0]` resolution, role checks, `busy_bg` detection, and workspace matching |
| [`src/herdr_commander/orchestrate.py`](./src/herdr_commander/orchestrate.py) | Pure planning and execution for `ensure`, `send`, `wait`, `tab`, `pane`, and `rotate` |
| [`src/herdr_commander/check_brief.py`](./src/herdr_commander/check_brief.py) | Pure `hcmd check` logic: zero-token pre-filter, deep-peek plan, 1-shot LLM prompt/schema, and brief assembly |
| [`src/herdr_commander/triage_policy.py`](./src/herdr_commander/triage_policy.py) | Pure shared triage criteria for the decider and `hcmd check`, decider skip key, and per-Space triage mapping |
| [`src/herdr_commander/formatters.py`](./src/herdr_commander/formatters.py) | Output mode detection and `human`, `plain`, and `json` renderers |
| [`src/herdr_commander/cli.py`](./src/herdr_commander/cli.py) | `hcmd` and `hcmd-auto` CLI entry points |
| [`src/herdr_commander/web_snapshot.py`](./src/herdr_commander/web_snapshot.py) | Read-only SQLite WAL (`mode=ro`) and config loader for the `hcmd auto` status site |
| [`src/herdr_commander/web_auth.py`](./src/herdr_commander/web_auth.py) | Token storage (`~/.config/herdr-commander/web-token`), HMAC cookie signing, and write-endpoint authorization |
| [`src/herdr_commander/web_openapi.py`](./src/herdr_commander/web_openapi.py) | OpenAPI 3.1.0 schema builder for `/openapi.json` |
| [`src/herdr_commander/web_server.py`](./src/herdr_commander/web_server.py) | Status HTTP server (`hcmd-web`, port `8776`) serving UI, JSON APIs, `/architecture`, `/api-docs`, and queued operator actions |
| [`skills/herdr-commander/SKILL.md`](./skills/herdr-commander/SKILL.md) | Explanation-only guide for Commander skills |
| [`skills/hcmd-init/SKILL.md`](./skills/hcmd-init/SKILL.md) | Async workspace bootstrap, pre-launch dedup, and `--handoff` resume skill |
| [`skills/hcmd-check/SKILL.md`](./skills/hcmd-check/SKILL.md) | On-demand check-in that shows the `hcmd check` brief and dispatches user decisions |
| [`skills/hcmd-role/SKILL.md`](./skills/hcmd-role/SKILL.md) | User-only Herdr role verification (`hcmd whoami`) and `hcmd tab`/`hcmd pane` playbook skill |
| [`skills/hcmd-auto-on/SKILL.md`](./skills/hcmd-auto-on/SKILL.md) | Turn ON persistent `hcmd-auto` background daemon |
| [`skills/hcmd-auto-off/SKILL.md`](./skills/hcmd-auto-off/SKILL.md) | Turn OFF persistent `hcmd-auto` daemon (`hcmd auto down` / `off`, `--watch-only` optional) |
| [`skills/hcmd-auto-status/SKILL.md`](./skills/hcmd-auto-status/SKILL.md) | Read-only status brief for `hcmd-auto` daemon, configured launcher, ticks, and open decisions |
| [`skills/hcmd-auto-serve/SKILL.md`](./skills/hcmd-auto-serve/SKILL.md) | Foreground auto-monitoring companion (`hcmd auto serve`) keeping daemon ON, with 20% `hcmd rotate` |

## Status website (`hcmd-web`)

`hcmd-web` serves a browser view of `~/.local/state/herdr-commander/auto.db` and `~/.config/herdr-commander/config.toml` on port `8776` (`http://192.168.4.2:8776/` on dev2). It shows daemon health, a Space brief (the latest auto-decider or `hcmd check` verdict per live Space: decision, default, or waiting, with the next step), open and resolved sticky decisions (defaulting to active non-Commander Spaces with an all-history toggle), Space circuit breakers, PR sync counters, recent audit logs, activity events, and queued operator commands.

- Write actions (`accept_recommended`, `custom_reply`, `resolve_only`, and command cancel) require the personal `0600` token from `~/.config/herdr-commander/web-token` (via Bearer header or `HttpOnly` cookie from `/api/auth/login`).
- `hcmd-web` only writes to the `operator_commands` queue table; `herdr-commander-auto.service` wakes within 5 seconds, verifies live Space label match, `busy_bg` state, and empty prompt buffer, then dispatches and resolves the decision.
- Architecture explainer: `/architecture` (built from [`docs/architecture.archify.md`](./docs/architecture.archify.md))
- API documentation: `/api-docs` (Scalar UI) and `/openapi.json` (OpenAPI 3.1.0)
- Endpoints: `/healthz`, `/api/status`, `/api/decisions`, `/api/spaces`, `/api/audit`, `/api/events`, `/api/commands`, `/api/auth/*`, `POST /api/decisions/{id}/act`, `POST /api/commands/{id}/cancel`

Run on a new host:

```bash
just install
just setup
just doctor
just up
just status
```

`just sync` (aliased as `just install`) reinstalls the CLI tools and skills from `main` and restarts active `herdr-commander-web.service` and `herdr-commander-auto.service` units without starting stopped ones. `just serve` binds `0.0.0.0:8776` in the foreground, and `just serve-dev2` binds `192.168.4.2:8776`.

## Development

```bash
just check
just sync
just docs
just readme-diagrams
```

`just check` runs `ruff check .`, `ruff format --check .`, `unittest discover -s tests -v`, and `uv build`. `just sync` runs [`scripts/sync.sh`](./scripts/sync.sh) to reinstall tools, link all skills under `skills/*`, and restart running services. `just docs` rebuilds `docs/architecture.html`, and `just readme-diagrams` regenerates the light and dark Archify SVGs via [`scripts/render-readme-diagrams.sh`](./scripts/render-readme-diagrams.sh).
