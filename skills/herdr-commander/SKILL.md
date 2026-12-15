---
name: herdr-commander
description: Quick reference for Herdr Commander skills (hcmd-init, hcmd-check, hcmd-role, hcmd-auto-on, hcmd-auto-off, hcmd-auto-status, hcmd-auto-serve). Type /herdr-commander to see when to use each skill.
disable-model-invocation: true
---

# Herdr Commander Guide

**Explanation-only guide — do NOT run commands, inspect workspaces, dispatch tasks, or start monitoring loops.**
When invoked, explain which skill to use and let the user invoke it directly. Reply in the user's language (Korean if invoked without extra prompt).

## Skills at a Glance

| Skill | When to use | What it does |
| --- | --- | --- |
| `/hcmd-init` | Starting a Commander session, dispatching new tasks to Herdr Spaces, or resuming after `hcmd rotate` (`--handoff`) | Reconciles live Spaces, checks for duplicate Spaces (`hcmd find` / `--on-existing fail`), launches & briefs Tab 1 (`hcmd ensure` + `hcmd send --kickoff`), and returns control immediately without waiting. |
| `/hcmd-check` | On-demand progress check-in or harvesting finished/blocked work | Runs `hcmd check` (zero-token skip when nothing changed, otherwise a toolless 1-shot LLM brief of the `digest --since-last` delta), shows its short decision-first Korean brief, and dispatches the user's decisions. |
| `/hcmd-role` | Reinforcing live Herdr role boundaries (`space_lead`, `tab_lead`, `commander_tab`, `pane_worker`) in manually opened Spaces/Tabs or mid-session | Verifies live topology with `hcmd whoami --json`, warns if an expected role conflicts, and loads the role's `hcmd tab`/`hcmd pane` playbook and reporting rules. |
| `/hcmd-auto-on` | Turning ON persistent autonomous monitoring ("자동 모드 켜줘", "지켜봐줘") | Enables `auto_decide_enabled=1` and starts `herdr-commander-auto.service` via `hcmd auto on --json` using registered script-mode launchers in `~/.config/herdr-commander/config.toml`, returning control immediately (0 ongoing Commander tokens). Stays ON across sessions until `hcmd auto down` (`/hcmd-auto-off`). |
| `/hcmd-auto-off` | Turning OFF persistent autonomous monitoring ("자동 모드 꺼줘") | Disables auto-decide and stops `herdr-commander-auto.service` via `hcmd auto down --json` (alias `off`, or `--watch-only` to keep 0-token reporting), preserving open sticky decisions. |
| `/hcmd-auto-status` | Checking live `hcmd-auto` state ("자동 모드 상태 알려줘") | Read-only inspection via `hcmd auto status --tail 5 --json` showing Auto-decide ON/OFF, active `decider_launcher`, daemon running/PID, last tick times, paused/tripped Spaces, and open sticky decisions. |
| `/hcmd-auto-serve` | Keeping a foreground auto-monitoring session printing ~10m screen briefs | Runs `hcmd auto serve --json` alongside the persistent daemon (daemon stays ON), prints ~10-minute briefings, and runs 2-phase `hcmd rotate` (`--rotate-ctx 20`, universal launcher inheritance, `--ack`) before context bloats. |

## Typical Workflow

1. **Start & dispatch**: Run `/hcmd-init` to reconcile today's work and launch/brief Spaces asynchronously.
2. **Manual check-in**: Run `/hcmd-check` whenever you want a quick delta summary and pending decisions.
3. **Persistent auto mode (default)**: Run `/hcmd-auto-on` to enable background monitoring across sessions, `/hcmd-auto-status` to inspect live state, and `/hcmd-auto-off` (`hcmd auto down`) to stop it.
4. **Auto-monitoring companion**: Run `/hcmd-auto-serve` after `/hcmd-init` when you also want a live Commander session printing ~10-minute briefings while the daemon keeps running and rotating via `hcmd rotate` at 20% context.

> Note: Run `hcmd whoami` (or `hcmd commander status`) to inspect your live Herdr location and role (`commander`, `commander_tab`, `space_lead`, `tab_lead`, `pane_worker`). Use `hcmd jump --popup`, `hcmd focus <target>`, and `hcmd jump --back` to jump between reported panes and return to Commander, and configure `[web_ui].base_url` in `~/.config/herdr-commander/config.toml` to emit clickable Web UI deep links (`web_url`) in `hcmd digest` / `hcmd status`. For low-level pane and tab primitives (rather than cross-Space Commander orchestration), use the sibling `herdr` skill.
