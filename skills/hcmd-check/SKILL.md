---
name: hcmd-check
description: Run `hcmd check` (zero-token delta pre-filter plus a toolless 1-shot LLM brief) and show its concise Korean decision-first brief, then dispatch the user's decisions. Use for Space check-ins, progress updates, or wakeup reconciliation.
---

# Herdr Check (`hcmd-check`)

Fast, lean Commander check-in. `hcmd check` does the harvesting and summarizing outside Commander context; Commander only **presents the brief** and **dispatches user decisions**.

## Boundaries (No Duplication)

- **`hcmd check` owns**: the delta digest (`--since-last --compact`), the zero-token skip, deeper peeks (`--lines 60`) for blocked or truncated panes, the toolless 1-shot LLM call, numbering, `web_url` links, and the 2-phase cursor commit.
- **Commander owns**: showing the brief verbatim and sending the user's decisions to workers.
- **`/musk` (`/decide`) alignment**: the brief is decision-first (Korean, 1 line per decision with a recommendation; reversible defaults listed concisely).

## 1. Run the Brief

Verify `HERDR_ENV=1`, then run:

```bash
hcmd check
```

- Show stdout to the user **as-is** (it is already a Markdown brief). Do not re-summarize it, and do not pull raw `hcmd digest` JSON into context.
- `변경 없음 — 활성 N개, 유휴 M개` means nothing changed and no LLM was called. Report that line and stop.
- Flags:
  - `--cursor <name>`: use a named cursor slot (watch/cron callers) so callers do not consume each other's deltas.
  - `--no-advance`: read-only preview; the cursor does not move.
  - `--with-auto-decisions`: add open `auto.db` decisions for Spaces that are still live (closed-Space leftovers are dropped).
  - `--all`, `--include-idle`, `--workspace <ws>`: widen or narrow the scope (same meaning as `hcmd digest`).
  - `--launcher <name>`, `--model <m>`, `--effort <e>`, `--timeout <s>`: override `[llm].check_*` in `~/.config/herdr-commander/config.toml` (default: the `decider_launcher` settings).
  - `--dry-run`: build the LLM input without calling it and without moving the cursor; prints a Python-only fallback brief.
  - `--json`: structured items (`decisions`, `defaults`, `status_items`) plus the rendered `brief`. `--plain`: one tab-separated row per item.

## 2. Failure Handling

- The cursor is staged before the LLM call and committed only after it succeeds. On a timeout, quota, or invalid-JSON error the command exits non-zero, the cursor is **not** advanced, and the next `hcmd check` sees the same delta.
- Report the error in one line and retry once later. If the user needs the raw state now, run `hcmd digest --since-last --compact --no-advance --json` and summarize only the blocked entries.

## 3. Brief Format (produced by `hcmd check`)

1. **### 1. 사용자 결정 필요**: `N. [Space](<web_url>) (wXXX) 핵심 질문 -> 추천: <권장안>`. The next line is `   - 회신: \`<text>\`` (text to send) or, for a blocked approval menu, `   - 선택: \`<option>\`` (option to pick in the pane). If there are none: `결정 필요 항목 없음`.
2. **### 2. 자동 처리 / 기본값**: routine items with a safe default (`-> 기본값: ...`).
3. **### 3. Space 현황 요약**: progress or finished updates, closed Spaces (`닫힘:`), and the `활성 N개, 유휴 M개` line with a one-line overview.

- Numbers follow `hcmd digest` order, so `N` matches `hcmd focus <N>` and `hcmd jump --popup` (`1`..`9`). Items with no pane (for example auto-decisions) use `-`.
- Links come from the digest `web_url` field, never invented by the LLM. A blocked sub-tab shows as `[Space / tab_label](<web_url>)`. Without `web_url` the item shows `[Space]` only.
- `(wXXX)` is the workspace ID to target with `hcmd send`.

## 4. Dispatch User Decisions

- **"추천대로" / "N번 추천대로"** on a `회신` item: send the text as-is with `hcmd send <wXXX> --prompt "<회신>"`. You do not need to peek again.
- **`선택` items (blocked approval menus, including blocked sub-tabs)**: `hcmd send` refuses blocked panes. Tell the user which option to pick and point them to `hcmd focus <N>` or the item's link; the user answers in the pane.
- If an item has neither line, or the user asks for detail, run `hcmd peek <wXXX> [--tab <tab>] --lines 60` for that item only.
- Never pass `--force` to bypass `AGENT_BLOCKED`. Never approve a PR merge, force push, or external post without an explicit user answer.
- Scrolled `agy`/`claude` panes: `hcmd peek <ws> --scroll-bottom` (or `--source transcript`) resets or bypasses the scrolled viewport.
- Navigation: `hcmd jump --popup`, `hcmd focus <N>`, and `hcmd jump --back` move the TUI to an item's pane and back.
