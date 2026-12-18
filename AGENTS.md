# AGENTS.md

Repository guidance for `herdr-commander` (`hcmd`, legacy alias `hss`).

## Layout

- `src/herdr_commander/models.py`: Domain dataclasses, attention order, exit codes, and `CliError`.
- `src/herdr_commander/config.py`: Pure TOML configuration (`~/.config/herdr-commander/config.toml`) and registered script-mode LLM launcher definitions (`ay_print`, `claude_print`, `codex_exec`, `argv_json`).
- `src/herdr_commander/herdr_client.py`: Unix socket RPC/event client and subprocess adapters for `herdr`, `herdr-next-to-current`, `ai-agent`, `ay`, `hermes-notify`, and configured script-mode LLM deciders, plus workspace trust and optional policy file loading.
- `src/herdr_commander/snapshot.py`: Pure snapshot parsing, first-tab resolution, caller hierarchy role resolution, sub-tab rollup, Claude/Antigravity busy classification, and filtering.
- `src/herdr_commander/orchestrate.py`: Pure planning and execution for `ensure`, `send`, `wait`, `tab`, `pane`, and `rotate`.
- `src/herdr_commander/check_brief.py`: Pure `hcmd check` logic: zero-token pre-filter, deep-peek enrichment plan, toolless 1-shot LLM prompt/schema/response parsing, and brief item assembly in `digest` jump order.
- `src/herdr_commander/triage_policy.py`: Pure shared triage criteria embedded in both the auto-decider and `hcmd check` prompts, the decider skip key (content + policy fingerprint + sub-tab signature), and the per-Space triage mapping shown on the website.
- `src/herdr_commander/formatters.py`: Output mode detection and `human`, `plain`, and `json` renderers.
- `src/herdr_commander/cli.py`: CLI entry point; only module permitted to write to stdout/stderr or exit.
- `src/herdr_commander/web_snapshot.py`: Pure read-only SQLite WAL (`mode=ro`) and config snapshot loader for the `hcmd auto` status site.
- `src/herdr_commander/web_auth.py`: Write-token storage (`~/.config/herdr-commander/web-token`, `0o600`), HMAC cookie signing, and constant-time request authorization.
- `src/herdr_commander/web_openapi.py`: OpenAPI 3.1.0 specification builder for the status HTTP API.
- `src/herdr_commander/web_server.py`: HTTP server (`hcmd-web`, default port `8776`) serving UI, JSON APIs, `/architecture`, Scalar `/api-docs`, and token-authenticated `operator_commands` queueing.
- `src/herdr_commander/web_assets/`: Static HTML templates (`index.html`, `api-docs.html`) for the status site.
- `skills/`: Commander skills (`hcmd-init`, `hcmd-check`, `hcmd-role`, `hcmd-auto-on`, `hcmd-auto-off`, `hcmd-auto-status`, `hcmd-auto-serve`, and user-only guide skill `herdr-commander`) installed by `just install-skills`.
- `scripts/`: Shell helpers behind the thin `justfile`, `hcmd.just`, and `daemon.just` recipes (skill install, systemd unit rendering, web service lifecycle, README/architecture doc rendering). Keep recipe bodies at three lines or fewer and move longer logic here.

## Rules

- Keep CLI and hook startup fast; prefer the standard library for simple tasks, and allow vetted lightweight runtime dependencies via uv when they materially improve maintainability.
- Keep business logic pure in `config.py`, `snapshot.py`, `orchestrate.py`, `check_brief.py`, `triage_policy.py`, `formatters.py`, `web_snapshot.py`, and `web_openapi.py`; isolate socket, config-file, and subprocess I/O in `config.py`/`herdr_client.py`, HTTP I/O in `web_server.py`, and stream I/O in `cli.py`.
- Never assume the first tab of a workspace is `t1` or `number == 1`; always select `tabs[0]` per workspace (and `panes[0]` via layout order).
- Verify changes with `just check` and install from `main` with `just sync`.
