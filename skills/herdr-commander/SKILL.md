---
name: herdr-commander
description: Quick reference for Herdr Commander skills (hcmd-init, hcmd-check, hcmd-auto-on, hcmd-auto-off, hcmd-auto-status). Type /herdr-commander to see when to use each skill.
disable-model-invocation: true
---

# Herdr Commander Guide

**Explanation-only guide — do NOT run commands, inspect workspaces, dispatch tasks, or start monitoring loops.**
When invoked, explain which skill to use and let the user invoke it directly. Reply in the user's language (Korean if invoked without extra prompt).

## Skills at a Glance

| Skill | When to use | What it does |
| --- | --- | --- |
| `/hcmd-init` | Starting a Commander session, dispatching new tasks to Herdr Spaces, or resuming after `hcmd rotate` (`--handoff`) | Reconciles `work-tracker` / `daily-schedule` / live Spaces, checks for duplicate Spaces (`hcmd find` / `--on-existing fail`), launches & briefs Tab 1 (`hcmd ensure` + `hcmd send --kickoff`), and returns control immediately without waiting. |
| `/hcmd-check` | On-demand progress check-in or harvesting finished/blocked work | Pulls only changes since the last cursor (`hcmd digest --since-last --compact`), checks `cubrid-tcr` `wait-for:` unblock readiness if needed, and outputs a short decision-first Korean brief. |
| `/hcmd-auto-on` | Turning ON persistent autonomous monitoring ("자동 모드 켜줘", "지켜봐줘") | Enables `auto_decide_enabled=1` and starts `herdr-commander-auto.service` via `hcmd-auto on --json`, returning control immediately (0 ongoing Commander tokens). Stays ON across sessions and chat turns until `/hcmd-auto-off` (opt-in foreground `hcmd wait` fallback only when explicitly requested). |
| `/hcmd-auto-off` | Turning OFF persistent autonomous monitoring ("자동 모드 꺼줘") | Disables auto-decide and stops `herdr-commander-auto.service` via `hcmd-auto off --json` (or `--watch-only` to keep 0-token reporting), preserving open sticky decisions. |
| `/hcmd-auto-status` | Checking live `hcmd-auto` state ("자동 모드 상태 알려줘") | Read-only inspection via `hcmd-auto status --tail 5 --json` showing Auto-decide ON/OFF, daemon running/PID, last tick times, paused/tripped Spaces, and open sticky decisions. |

## Typical Workflow

1. **Start & dispatch**: Run `/hcmd-init` to reconcile today's work and launch/brief Spaces asynchronously.
2. **Manual check-in**: Run `/hcmd-check` whenever you want a quick delta summary and pending decisions.
3. **Persistent auto mode (optional)**: Run `/hcmd-auto-on` to enable background monitoring across sessions, `/hcmd-auto-status` to inspect live state, and `/hcmd-auto-off` to stop it.

> Note: For low-level pane and tab primitives (rather than cross-Space Commander orchestration), use the sibling `herdr` skill.
