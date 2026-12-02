---
name: herdr-commander
description: Quick reference for Herdr Commander skills (hcmd-init, hcmd-check, hcmd-auto). Type /herdr-commander to see when to use each skill.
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
| `/hcmd-auto` | Explicit opt-in autonomous monitoring ("지켜봐줘", "자동으로 돌리면서 체크해줘") | **Default**: starts/verifies the 10-minute 1-shot `hcmd auto daemon` (`auto_decide_enabled=1`, 0 ongoing Commander tokens, hard stops on `cubrid pr merge` & `/close-gate`, `hermes-notify` alerts) and returns immediately. **Opt-in fallback**: foreground `hcmd wait` loop + context rotation (`hcmd rotate`) only when explicitly requested. |

## Typical Workflow

1. **Start & dispatch**: Run `/hcmd-init` to reconcile today's work and launch/brief Spaces asynchronously.
2. **Manual check-in**: Run `/hcmd-check` whenever you want a quick delta summary and pending decisions.
3. **Autonomous watch (optional)**: Run `/hcmd-auto` when you want hands-off daemon monitoring (or explicit foreground `hcmd wait`).

> Note: For low-level pane and tab primitives (rather than cross-Space Commander orchestration), use the sibling `herdr` skill.
