"""Pure snapshot parsing, first-tab resolution, Claude busy check, and filtering."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from .models import (
    AI_SLOT_LAUNCHERS,
    ATTENTION_ORDER,
    EXIT_CONFIG,
    EXIT_USAGE,
    CallerContext,
    CliError,
    CommanderRecord,
    FindQuery,
    FindResult,
    PaneInfo,
    PrimaryPane,
    SpaceSnapshot,
    SubTabRollup,
    TabSummary,
    WhoamiResult,
    WorkspaceMatch,
    WorkspaceTabInfo,
)

_DECORATED_PREFIX = re.compile(r"^\d+\s+[▶!✓○?—]\s+")
_DECORATED_SUFFIX = re.compile(r"\s+\[t[0-9A-Za-z]+\]$")
_CLAUDE_PROC_TOKENS = frozenset(
    {"claude", "claude-account", "ai-round", "ai-best", *AI_SLOT_LAUNCHERS}
)
_AGY_PROC_TOKENS = frozenset({"agy", "ay", "antigravity", "antigravity-cli"})

# Ported from herdr-attention's detection-buffer classifier for Claude Code.
_RULE = re.compile(r"^\s*─{3,}\s*$")
_PROMPT = re.compile(r"^\s*❯")
_CONTROL = re.compile(
    r"^\s*(?:⏵⏵|▶▶|⏸|⏵|▶)\s+.*·\s*(?:[1-9]\d*)\s+"
    r"(?:shells?|(?:background |running )?agents?|(?:background |running )?tasks?)"
    r"(?:\s*$|\s*·)",
    re.I,
)
_LIVE_ACTIVITY = re.compile(
    r"^\s*[✻✽✶✳✢✣⠂⠐⠄⠠⠁⠈⠙⠹⠸⠼⠴⠦⠧⠇⠏*·]?\s*"
    r"(?:Waiting for [1-9]\d* background agents? to finish|"
    r"[1-9]\d* MCP tasks? still running)\s*[.…]*\s*$",
    re.I,
)
_FOOTER_CONTROL = re.compile(r"^\s*(?:⏵⏵|▶▶|⏸|⏵|▶)\s+")

# Antigravity (`agy`) detection-buffer classifier & prompt box patterns.
_AGY_PROMPT = re.compile(r"^\s*>")
_AGY_BG_RUNNING = re.compile(
    r"^\s*[●•]\s*\[\d{1,2}:\d{2}(?::\d{2})?\].*\brunning\b",
    re.IGNORECASE,
)
_AGY_BG_BADGE = re.compile(r"\b[1-9]\d*bg\b", re.IGNORECASE)
_AGY_RUNNING_CMD = re.compile(
    r"^\s*[●•⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✻✽✶✳✢✣]?\s*Running\s+command(?:\.\.\.|…)?\b",
    re.IGNORECASE,
)
_AGY_BG_TASKS = re.compile(
    r"\b[1-9]\d*\s+background\s+(?:commands?|tasks?|shells?|agents?)\b",
    re.IGNORECASE,
)
_AGY_SPINNER = re.compile(r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+\S+")

_PROMPT_PLACEHOLDERS = frozenset(
    {
        "",
        "type a message...",
        "type your message...",
        "ask anything...",
    }
)
_MENU_OPTION_LINE_RE = re.compile(r"^\s*❯\s+\d+\.\s+")

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTX_PERCENT_RE = re.compile(
    r"\b(?:ctx|context(?:\s+window)?)(?:\s*[:=]|\s+(?:[^\d\s%a-zA-Z]+\s*)?)\s*(\d{1,3})\s*%",
    re.IGNORECASE,
)
_CTX_TOKEN_PAIR_RE = re.compile(r"\b(\d+(?:\.\d+)?[kKmMgG]?)\s*/\s*(\d+(?:\.\d+)?[kKmMgG])\b")
_RATE_LIMIT_RE = re.compile(
    r"\b(?:gemini-)?(5h|7d)\s+(\d{1,3})%(?:\s*[·•]\s*([0-9dhm]+|now))?",
    re.IGNORECASE,
)

_VALID_RAW_STATUSES = frozenset({"working", "blocked", "done", "idle", "unknown"})


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from terminal text."""
    return _ANSI_ESCAPE_RE.sub("", text)


def _normalize_status(value: Any) -> str:
    if isinstance(value, str) and value in _VALID_RAW_STATUSES:
        return value
    return "unknown"


def _compute_attention(primary_pane: PrimaryPane | None, deleted_hint: bool) -> str:
    if deleted_hint or primary_pane is None:
        return "unknown"
    status = primary_pane.effective_status
    if status == "busy_bg":
        return "working"
    if status in ATTENTION_ORDER:
        return status
    return "unknown"


def _extract_pane_fields(
    pane: dict[str, Any],
    agent: dict[str, Any] | None,
    *,
    path_exists: Callable[[str], bool],
) -> dict[str, Any]:
    merged = {**pane, **(agent or {})}
    cwd = str(merged.get("cwd") or "")
    foreground_cwd = str(merged.get("foreground_cwd") or cwd)
    cwd_exists = bool(cwd) and path_exists(cwd)

    agent_kind_raw = merged.get("agent")
    agent_kind = str(agent_kind_raw) if isinstance(agent_kind_raw, str) and agent_kind_raw else None
    agent_name_raw = merged.get("name")
    agent_name = str(agent_name_raw) if isinstance(agent_name_raw, str) and agent_name_raw else None

    raw_status = _normalize_status(merged.get("agent_status"))
    effective_status = "shell" if agent_kind is None else raw_status

    session_obj = merged.get("agent_session")
    session_id = None
    if isinstance(session_obj, dict):
        val = session_obj.get("value")
        if isinstance(val, str) and val:
            session_id = val

    return {
        "pane_id": str(pane["pane_id"]),
        "cwd": cwd,
        "foreground_cwd": foreground_cwd,
        "cwd_exists": cwd_exists,
        "agent_kind": agent_kind,
        "agent_name": agent_name,
        "raw_status": raw_status,
        "effective_status": effective_status,
        "interactive_ready": bool(merged.get("interactive_ready", False)),
        "session_id": session_id,
        "revision": int(merged.get("revision") or 0),
    }


def _build_primary_pane(
    pane: dict[str, Any],
    agent: dict[str, Any] | None,
    *,
    path_exists: Callable[[str], bool],
) -> PrimaryPane:
    return PrimaryPane(**_extract_pane_fields(pane, agent, path_exists=path_exists))


def _build_pane_info(
    pane: dict[str, Any],
    agent: dict[str, Any] | None,
    *,
    tab_id: str,
    workspace_id: str,
    index: int,
    self_pane_id: str | None,
    path_exists: Callable[[str], bool],
    size: tuple[int, int] | None = None,
) -> PaneInfo:
    fields = _extract_pane_fields(pane, agent, path_exists=path_exists)
    return PaneInfo(
        tab_id=tab_id,
        workspace_id=workspace_id,
        index=index,
        is_primary=(index == 0),
        is_self=(self_pane_id is not None and fields["pane_id"] == self_pane_id),
        width=size[0] if size else None,
        height=size[1] if size else None,
        **fields,
    )


def _layout_pane_sizes(raw: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """Map pane IDs to (width, height) cells from Herdr layout rects, when present."""
    sizes: dict[str, tuple[int, int]] = {}
    layouts = raw.get("layouts")
    for layout in layouts if isinstance(layouts, list) else []:
        entries = layout.get("panes") if isinstance(layout, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            pid = entry.get("pane_id")
            rect = entry.get("rect")
            if not isinstance(pid, str) or not isinstance(rect, dict):
                continue
            width, height = rect.get("width"), rect.get("height")
            if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
                sizes[pid] = (width, height)
    return sizes


def _pane_effective_status(pane: dict[str, Any], agent: dict[str, Any] | None) -> str:
    merged = {**pane, **(agent or {})}
    kind = merged.get("agent")
    if not isinstance(kind, str) or not kind:
        return "shell"
    return _normalize_status(merged.get("agent_status"))


def parse_snapshot(
    raw: dict[str, Any],
    *,
    self_workspace_id: str | None = None,
    path_exists: Callable[[str], bool] = os.path.exists,
) -> list[SpaceSnapshot]:
    """Parse a Herdr session.snapshot dictionary into SpaceSnapshot models."""
    workspaces = raw.get("workspaces")
    tabs = raw.get("tabs")
    panes = raw.get("panes")
    agents = raw.get("agents")
    layouts = raw.get("layouts")
    if not all(isinstance(x, list) for x in (workspaces, tabs, panes, agents)):
        raise ValueError("Herdr snapshot is missing workspace, tab, pane, or agent lists")
    layouts_list = layouts if isinstance(layouts, list) else []

    panes_by_id: dict[str, dict[str, Any]] = {}
    panes_by_tab: dict[str, list[dict[str, Any]]] = {}
    for pane in panes:
        pid = pane.get("pane_id")
        tid = pane.get("tab_id")
        if isinstance(pid, str) and pid:
            panes_by_id[pid] = pane
        if isinstance(tid, str) and tid:
            panes_by_tab.setdefault(tid, []).append(pane)

    agents_by_pane: dict[str, dict[str, Any]] = {}
    for agent in agents:
        pid = agent.get("pane_id")
        if isinstance(pid, str) and pid:
            agents_by_pane[pid] = agent

    layout_pane_order: dict[str, list[str]] = {}
    for layout in layouts_list:
        tid = layout.get("tab_id")
        layout_panes = layout.get("panes")
        if isinstance(tid, str) and isinstance(layout_panes, list):
            ordered_ids: list[str] = []
            for entry in layout_panes:
                if isinstance(entry, str):
                    ordered_ids.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("pane_id"), str):
                    ordered_ids.append(entry["pane_id"])
            if ordered_ids:
                layout_pane_order[tid] = ordered_ids

    tabs_by_workspace: dict[str, list[dict[str, Any]]] = {}
    for tab in tabs:
        wid = tab.get("workspace_id")
        if isinstance(wid, str) and wid:
            tabs_by_workspace.setdefault(wid, []).append(tab)

    result: list[SpaceSnapshot] = []
    for ws in workspaces:
        wid = str(ws["workspace_id"])
        label = str(ws.get("label") or "")
        number = int(ws.get("number") or 0)
        focused = bool(ws.get("focused", False))
        ws_tabs = tabs_by_workspace.get(wid, [])

        primary_tab = ws_tabs[0] if ws_tabs else None
        primary_tab_id = str(primary_tab["tab_id"]) if primary_tab else None
        primary_tab_label = str(primary_tab.get("label") or "") if primary_tab else None

        primary_pane_raw: dict[str, Any] | None = None
        if primary_tab_id is not None:
            for candidate_pid in layout_pane_order.get(primary_tab_id, ()):
                candidate = panes_by_id.get(candidate_pid)
                if candidate is not None and candidate.get("tab_id") == primary_tab_id:
                    primary_pane_raw = candidate
                    break
            if primary_pane_raw is None:
                tab_panes = panes_by_tab.get(primary_tab_id, [])
                if tab_panes:
                    primary_pane_raw = tab_panes[0]

        primary_pane = (
            _build_primary_pane(
                primary_pane_raw,
                agents_by_pane.get(str(primary_pane_raw["pane_id"])),
                path_exists=path_exists,
            )
            if primary_pane_raw is not None
            else None
        )

        primary_pane_id = primary_pane.pane_id if primary_pane else None
        status_counts: dict[str, int] = {}
        extra_pane_count = 0
        blocked_panes: list[dict[str, Any]] = []
        for tab in ws_tabs:
            tid = str(tab["tab_id"])
            tab_label_clean = strip_tab_decorations(str(tab.get("label") or ""))
            for pane in panes_by_tab.get(tid, []):
                pid = str(pane["pane_id"])
                if pid == primary_pane_id:
                    continue
                extra_pane_count += 1
                agent = agents_by_pane.get(pid)
                st = _pane_effective_status(pane, agent)
                status_counts[st] = status_counts.get(st, 0) + 1
                if st == "blocked":
                    rev_raw = (
                        agent.get("revision")
                        if agent is not None and agent.get("revision") is not None
                        else pane.get("revision")
                    )
                    merged_sub = {**pane, **(agent or {})}
                    sub_kind_raw = merged_sub.get("agent")
                    sub_kind = (
                        str(sub_kind_raw)
                        if isinstance(sub_kind_raw, str) and sub_kind_raw
                        else None
                    )
                    sub_sess_obj = merged_sub.get("agent_session")
                    sub_session_id = (
                        str(sub_sess_obj.get("value"))
                        if isinstance(sub_sess_obj, dict)
                        and isinstance(sub_sess_obj.get("value"), str)
                        and sub_sess_obj.get("value")
                        else None
                    )
                    bp_entry: dict[str, Any] = {
                        "tab_id": tid,
                        "tab_label": tab_label_clean,
                        "pane_id": pid,
                        "revision": int(rev_raw or 0),
                    }
                    if sub_kind is not None:
                        bp_entry["agent_kind"] = sub_kind
                    if sub_session_id is not None:
                        bp_entry["session_id"] = sub_session_id
                    if isinstance(merged_sub.get("cwd"), str) and merged_sub.get("cwd"):
                        bp_entry["cwd"] = str(merged_sub["cwd"])
                    blocked_panes.append(bp_entry)

        sub_tabs = SubTabRollup(
            extra_tab_count=max(0, len(ws_tabs) - 1),
            extra_pane_count=extra_pane_count,
            status_counts=status_counts,
            any_blocked=status_counts.get("blocked", 0) > 0,
            any_working=status_counts.get("working", 0) > 0,
            blocked_panes=tuple(blocked_panes),
        )

        tab_summaries = tuple(
            TabSummary(
                tab_id=str(tab["tab_id"]),
                label=str(tab.get("label") or ""),
                number=int(tab.get("number") or 0),
                pane_count=int(
                    tab.get("pane_count") or len(panes_by_tab.get(str(tab["tab_id"]), []))
                ),
                agent_status=_normalize_status(tab.get("agent_status")),
                is_primary=(idx == 0),
            )
            for idx, tab in enumerate(ws_tabs)
        )

        deleted_hint = "(deleted)" in label.lower() or (
            primary_pane is not None and bool(primary_pane.cwd) and not primary_pane.cwd_exists
        )
        attention = _compute_attention(primary_pane, deleted_hint)

        result.append(
            SpaceSnapshot(
                workspace_id=wid,
                label=label,
                number=number,
                focused=focused,
                is_self=bool(self_workspace_id and wid == self_workspace_id),
                deleted_hint=deleted_hint,
                primary_tab_id=primary_tab_id,
                primary_tab_label=primary_tab_label,
                primary_pane=primary_pane,
                sub_tabs=sub_tabs,
                attention=attention,
                tabs=tab_summaries,
            )
        )
    return result


def classify_claude_detection(text: str) -> str:
    """Classify a Claude detection snapshot as claude_busy, eligible, or unverified."""
    lines = text.splitlines()
    box: tuple[int, int] | None = None
    for end in range(len(lines) - 1, -1, -1):
        if _RULE.match(lines[end]):
            for start in range(end - 1, -1, -1):
                if _RULE.match(lines[start]):
                    if any(_PROMPT.match(line) for line in lines[start + 1 : end]):
                        box = (start, end)
                    break
            break
    if box is None:
        return "unverified"
    start, end = box
    footer = lines[end + 1 :]
    if any(_CONTROL.search(line) for line in footer):
        return "claude_busy"
    above = next((line for line in reversed(lines[:start]) if line.strip()), "")
    if _LIVE_ACTIVITY.match(above):
        return "claude_busy"
    if not any(_FOOTER_CONTROL.match(line) for line in footer):
        return "unverified"
    return "eligible"


def verify_claude_busy(
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
) -> list[SpaceSnapshot]:
    """Promote idle/done Claude primary panes with active background tasks to busy_bg."""
    updated: list[SpaceSnapshot] = []
    for space in spaces:
        pane = space.primary_pane
        if pane is not None and pane.agent_kind == "claude" and pane.raw_status in {"idle", "done"}:
            try:
                text = read_detection(pane.pane_id)
                verdict = classify_claude_detection(text)
            except (CliError, ValueError, KeyError, TypeError):
                verdict = "unverified"
            if verdict == "claude_busy":
                new_pane = replace(pane, effective_status="busy_bg")
                updated.append(
                    replace(
                        space,
                        primary_pane=new_pane,
                        attention=_compute_attention(new_pane, space.deleted_hint),
                    )
                )
                continue
        updated.append(space)
    return updated


def classify_agy_detection(text: str) -> str:
    """Classify an `agy` detection snapshot as agy_busy, eligible, or unverified."""
    lines = strip_ansi(text).splitlines()
    box: tuple[int, int] | None = None
    for end in range(len(lines) - 1, -1, -1):
        if _RULE.match(lines[end]):
            for start in range(end - 1, -1, -1):
                if _RULE.match(lines[start]):
                    if any(_AGY_PROMPT.match(line) for line in lines[start + 1 : end]):
                        box = (start, end)
                    break
            break

    if box is not None:
        start, end = box
        recent_above = [line for line in lines[:start] if line.strip()][-12:]
        footer = lines[end + 1 :]
    else:
        recent_above = [line for line in lines if line.strip()][-20:]
        footer = []

    search_window = [*recent_above, *footer]
    for line in search_window:
        if (
            _AGY_BG_RUNNING.search(line)
            or _AGY_RUNNING_CMD.search(line)
            or _AGY_BG_BADGE.search(line)
            or _AGY_BG_TASKS.search(line)
        ):
            return "agy_busy"
    for line in [*recent_above[-3:], *footer]:
        if _AGY_SPINNER.match(line):
            return "agy_busy"
    return "eligible" if box is not None else "unverified"


def verify_agy_busy(
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
) -> list[SpaceSnapshot]:
    """Promote idle/done `agy` primary panes with active background commands to busy_bg."""
    updated: list[SpaceSnapshot] = []
    for space in spaces:
        pane = space.primary_pane
        if (
            pane is not None
            and pane.agent_kind == "agy"
            and pane.raw_status in {"idle", "done"}
            and pane.effective_status != "busy_bg"
        ):
            try:
                text = read_detection(pane.pane_id)
                verdict = classify_agy_detection(text)
            except (CliError, ValueError, KeyError, TypeError):
                verdict = "unverified"
            if verdict == "agy_busy":
                new_pane = replace(pane, effective_status="busy_bg")
                updated.append(
                    replace(
                        space,
                        primary_pane=new_pane,
                        attention=_compute_attention(new_pane, space.deleted_hint),
                    )
                )
                continue
        updated.append(space)
    return updated


def verify_agent_busy(
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
) -> list[SpaceSnapshot]:
    """Promote idle/done Claude and `agy` primary panes with background tasks to busy_bg."""
    return verify_agy_busy(verify_claude_busy(spaces, read_detection), read_detection)


def is_agy_prompt_ready(text: str) -> bool:
    """Return True when visible terminal output shows `agy`'s interactive prompt UI."""
    cleaned = strip_ansi(text)
    if not cleaned.strip():
        return False
    if classify_agy_detection(cleaned) == "agy_busy":
        return False
    if classify_agy_detection(cleaned) == "eligible":
        return True
    non_empty = [line for line in cleaned.splitlines() if line.strip()][-10:]
    return any(_AGY_PROMPT.match(line) or "? for shortcuts" in line.lower() for line in non_empty)


def _process_token_basenames(proc: Mapping[str, Any]) -> list[str]:
    tokens: list[str] = []
    name = proc.get("name")
    if isinstance(name, str) and name.strip():
        tokens.append(Path(name.strip()).name.lower())
    argv = proc.get("argv")
    if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)):
        for item in argv:
            if isinstance(item, str) and item.strip():
                tokens.append(Path(item.strip()).name.lower())
    cmdline = proc.get("cmdline")
    if isinstance(cmdline, str) and cmdline.strip():
        for part in cmdline.split():
            tokens.append(Path(part.strip()).name.lower())
    return tokens


def classify_pane_foreground_process(
    process_info: Mapping[str, Any] | None,
) -> tuple[str, tuple[str, ...], str | None]:
    """Classify pane foreground processes as idle_shell, agent_starting, or busy_other."""
    if not isinstance(process_info, Mapping) or not process_info:
        return "idle_shell", (), None
    shell_pid = process_info.get("shell_pid")
    fg_pgid = process_info.get("foreground_process_group_id")
    fg_raw = process_info.get("foreground_processes")
    fg_procs = [
        p
        for p in (
            fg_raw if isinstance(fg_raw, Sequence) and not isinstance(fg_raw, (str, bytes)) else ()
        )
        if isinstance(p, Mapping) and (shell_pid is None or p.get("pid") != shell_pid)
    ]
    if not fg_procs:
        if fg_pgid is not None and shell_pid is not None and fg_pgid != shell_pid:
            return "busy_other", (), f"pgid={fg_pgid}"
        return "idle_shell", (), None

    detected: list[str] = []
    for proc in fg_procs:
        for tok in _process_token_basenames(proc):
            if tok == "ai-agent":
                for kind in ("agy", "claude"):
                    if kind not in detected:
                        detected.append(kind)
            elif tok in _CLAUDE_PROC_TOKENS:
                if "claude" not in detected:
                    detected.append("claude")
            elif tok in _AGY_PROC_TOKENS:
                if "agy" not in detected:
                    detected.append("agy")
            elif tok == "codex":
                if "codex" not in detected:
                    detected.append("codex")

    first = fg_procs[0]
    raw_summary = str(first.get("cmdline") or first.get("name") or "foreground process").strip()
    summary = raw_summary[:80] if raw_summary else "foreground process"
    if detected:
        return "agent_starting", tuple(detected), summary
    return "busy_other", (), summary


def has_non_empty_prompt_buffer(
    text: str,
    agent_kind: str | None = None,
) -> tuple[bool, str]:
    """Detect unsent user draft text in Claude (`❯ ...`) or `agy` (`> ...`) prompt boxes.

    Inspects ONLY inside the bottom-most `───` rule box when present so Claude's
    statusline footer (which repeats the previous prompt) and `AskUserQuestion`
    menus above the box never trigger false positives.
    """
    lines = strip_ansi(text).splitlines()
    if agent_kind == "claude":
        prompt_re = _PROMPT
        strip_re = re.compile(r"^\s*❯\s*")
    elif agent_kind == "agy":
        prompt_re = _AGY_PROMPT
        strip_re = re.compile(r"^\s*>\s*")
    else:
        prompt_re = re.compile(r"^\s*[❯>]")
        strip_re = re.compile(r"^\s*[❯>]\s*")

    box: tuple[int, int] | None = None
    for end in range(len(lines) - 1, -1, -1):
        if _RULE.match(lines[end]):
            for start in range(end - 1, -1, -1):
                if _RULE.match(lines[start]):
                    if any(prompt_re.match(line) for line in lines[start + 1 : end]):
                        box = (start, end)
                    break
            break

    def _clean_draft(raw: str) -> str:
        return " ".join(raw.replace("\xa0", " ").replace("\u200b", "").split()).strip()

    if box is not None:
        start, end = box
        inner = lines[start + 1 : end]
        parts: list[str] = []
        seen_prompt = False
        for line in inner:
            if not seen_prompt and prompt_re.match(line):
                seen_prompt = True
                rest = strip_re.sub("", line, count=1)
                cleaned = _clean_draft(rest)
                if cleaned:
                    parts.append(cleaned)
            elif seen_prompt:
                cleaned = _clean_draft(line)
                if cleaned:
                    parts.append(cleaned)
        draft = _clean_draft(" ".join(parts))
        if draft and draft.lower() not in _PROMPT_PLACEHOLDERS:
            return True, draft[:120]
        return False, ""

    # Fallback when no `───` box exists (short/synthetic test buffers):
    non_empty = [line for line in lines if line.strip()][-3:]
    for line in reversed(non_empty):
        if "│" in line or _FOOTER_CONTROL.match(line) or _MENU_OPTION_LINE_RE.match(line):
            continue
        if prompt_re.match(line):
            draft = _clean_draft(strip_re.sub("", line, count=1))
            if draft and draft.lower() not in _PROMPT_PLACEHOLDERS:
                return True, draft[:120]
    return False, ""


def resolve_target(spaces: Sequence[SpaceSnapshot], selector: str) -> SpaceSnapshot:
    """Resolve a workspace selector by ID, exact label, or case-insensitive label."""
    if not selector:
        raise CliError(
            "INVALID_TARGET",
            "Workspace selector cannot be empty.",
            "Pass a workspace ID (e.g. w1) or workspace label.",
        )

    by_id = [s for s in spaces if s.workspace_id == selector]
    if len(by_id) == 1:
        return by_id[0]

    by_exact_label = [s for s in spaces if s.label == selector]
    if len(by_exact_label) == 1:
        return by_exact_label[0]
    if len(by_exact_label) > 1:
        raise CliError(
            "SPACE_AMBIGUOUS",
            f"Multiple workspaces match label {selector!r}.",
            "Pass an exact workspace ID instead.",
            details={"candidates": [s.workspace_id for s in by_exact_label]},
        )

    lowered = selector.lower()
    by_ci_label = [s for s in spaces if s.label.lower() == lowered]
    if len(by_ci_label) == 1:
        return by_ci_label[0]
    if len(by_ci_label) > 1:
        raise CliError(
            "SPACE_AMBIGUOUS",
            f"Multiple workspaces match label {selector!r} (case-insensitive).",
            "Pass an exact workspace ID instead.",
            details={"candidates": [s.workspace_id for s in by_ci_label]},
        )

    raise CliError(
        "SPACE_NOT_FOUND",
        f"No workspace found matching {selector!r}.",
        "Run `hcmd status` to list active workspace IDs and labels.",
    )


def filter_spaces(
    spaces: Sequence[SpaceSnapshot],
    *,
    workers_only: bool = False,
    attention_only: bool = False,
    workspace: str | None = None,
    sort: str = "attention",
) -> list[SpaceSnapshot]:
    """Filter and sort SpaceSnapshot records."""
    if workspace is not None:
        selected = [resolve_target(spaces, workspace)]
    else:
        selected = list(spaces)

    if workers_only:
        selected = [s for s in selected if not s.is_self]

    if attention_only:
        selected = [
            s
            for s in selected
            if s.attention in {"blocked", "done", "shell", "idle"} or s.sub_tabs.any_blocked
        ]

    if sort == "attention":
        selected.sort(
            key=lambda s: (
                0 if s.sub_tabs.any_blocked else 1,
                ATTENTION_ORDER.get(s.attention, 99),
                s.number,
                s.workspace_id,
            )
        )
    elif sort == "number":
        selected.sort(key=lambda s: (s.number, s.workspace_id))

    return selected


def collect_live_agent_names(raw: dict[str, Any]) -> set[str]:
    """Return all live unique agent names currently registered in a raw snapshot."""
    names: set[str] = set()
    for agent in raw.get("agents", []):
        name = agent.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def strip_tab_decorations(label: str) -> str:
    """Strip herdr-tab-status position/marker prefix and `[tXX]` suffix from a tab label."""
    cleaned = _DECORATED_SUFFIX.sub("", label)
    cleaned = _DECORATED_PREFIX.sub("", cleaned)
    return cleaned.strip() or label


def _index_snapshot_entities(
    raw: dict[str, Any],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    dict[str, dict[str, Any]],
    dict[str, list[str]],
]:
    tabs = raw.get("tabs")
    panes = raw.get("panes")
    agents = raw.get("agents")
    layouts = raw.get("layouts")
    if not all(isinstance(x, list) for x in (tabs, panes, agents)):
        raise ValueError("Herdr snapshot is missing tab, pane, or agent lists")
    layouts_list = layouts if isinstance(layouts, list) else []

    panes_by_id: dict[str, dict[str, Any]] = {}
    panes_by_tab: dict[str, list[dict[str, Any]]] = {}
    for pane in panes:
        pid = pane.get("pane_id")
        tid = pane.get("tab_id")
        if isinstance(pid, str) and pid:
            panes_by_id[pid] = pane
        if isinstance(tid, str) and tid:
            panes_by_tab.setdefault(tid, []).append(pane)

    agents_by_pane: dict[str, dict[str, Any]] = {}
    for agent in agents:
        pid = agent.get("pane_id")
        if isinstance(pid, str) and pid:
            agents_by_pane[pid] = agent

    layout_pane_order: dict[str, list[str]] = {}
    for layout in layouts_list:
        tid = layout.get("tab_id")
        layout_panes = layout.get("panes")
        if isinstance(tid, str) and isinstance(layout_panes, list):
            ordered_ids: list[str] = []
            for entry in layout_panes:
                if isinstance(entry, str):
                    ordered_ids.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("pane_id"), str):
                    ordered_ids.append(entry["pane_id"])
            if ordered_ids:
                layout_pane_order[tid] = ordered_ids

    return panes_by_id, panes_by_tab, agents_by_pane, layout_pane_order


def _ordered_tab_panes(
    tab_id: str,
    panes_by_id: dict[str, dict[str, Any]],
    panes_by_tab: dict[str, list[dict[str, Any]]],
    layout_pane_order: dict[str, list[str]],
) -> list[dict[str, Any]]:
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pid in layout_pane_order.get(tab_id, ()):
        candidate = panes_by_id.get(pid)
        if candidate is not None and candidate.get("tab_id") == tab_id and pid not in seen:
            ordered.append(candidate)
            seen.add(pid)
    for pane in panes_by_tab.get(tab_id, []):
        pid = str(pane.get("pane_id") or "")
        if pid and pid not in seen:
            ordered.append(pane)
            seen.add(pid)
    return ordered


def parse_workspace_tabs(
    raw: dict[str, Any],
    workspace_id: str,
    *,
    self_tab_id: str | None = None,
    self_pane_id: str | None = None,
    path_exists: Callable[[str], bool] = os.path.exists,
) -> list[WorkspaceTabInfo]:
    """Parse ordered tabs and panes belonging to a single Herdr workspace."""
    panes_by_id, panes_by_tab, agents_by_pane, layout_pane_order = _index_snapshot_entities(raw)
    pane_sizes = _layout_pane_sizes(raw)
    ws_tabs = [tab for tab in raw.get("tabs", []) if tab.get("workspace_id") == workspace_id]

    result: list[WorkspaceTabInfo] = []
    for tab_idx, tab in enumerate(ws_tabs):
        tid = str(tab["tab_id"])
        label = str(tab.get("label") or "")
        raw_panes = _ordered_tab_panes(tid, panes_by_id, panes_by_tab, layout_pane_order)
        pane_infos = tuple(
            _build_pane_info(
                pane,
                agents_by_pane.get(str(pane["pane_id"])),
                tab_id=tid,
                workspace_id=workspace_id,
                index=pane_idx,
                self_pane_id=self_pane_id,
                path_exists=path_exists,
                size=pane_sizes.get(str(pane["pane_id"])),
            )
            for pane_idx, pane in enumerate(raw_panes)
        )
        primary_pane = pane_infos[0] if pane_infos else None
        fallback_status = (
            "shell" if primary_pane is not None else _normalize_status(tab.get("agent_status"))
        )
        agent_status = (
            primary_pane.effective_status
            if primary_pane and primary_pane.agent_kind is not None
            else fallback_status
        )
        result.append(
            WorkspaceTabInfo(
                tab_id=tid,
                workspace_id=workspace_id,
                label=label,
                base_label=strip_tab_decorations(label),
                index=tab_idx,
                number=int(tab.get("number") or (tab_idx + 1)),
                is_primary=(tab_idx == 0),
                is_self=(self_tab_id is not None and tid == self_tab_id),
                pane_count=int(tab.get("pane_count") or len(pane_infos)),
                agent_status=agent_status,
                primary_pane=primary_pane,
                panes=pane_infos,
            )
        )
    return result


def resolve_caller_context(
    raw: dict[str, Any],
    env: Mapping[str, str],
    *,
    path_exists: Callable[[str], bool] = os.path.exists,
) -> CallerContext:
    """Resolve the calling pane's hierarchy role from Herdr env vars and live snapshot."""
    workspace_id = env.get("HERDR_WORKSPACE_ID", "").strip()
    tab_id = env.get("HERDR_TAB_ID", "").strip()
    pane_id = env.get("HERDR_PANE_ID", "").strip()
    if not (workspace_id and tab_id and pane_id):
        raise CliError(
            "MISSING_CALLER_CONTEXT",
            "HERDR_WORKSPACE_ID, HERDR_TAB_ID, and HERDR_PANE_ID are required.",
            "Run this command from inside a Herdr-managed pane.",
            exit_code=EXIT_CONFIG,
        )

    tabs = parse_workspace_tabs(
        raw,
        workspace_id,
        self_tab_id=tab_id,
        self_pane_id=pane_id,
        path_exists=path_exists,
    )
    tab = next((t for t in tabs if t.tab_id == tab_id), None)
    if tab is None:
        raise CliError(
            "CALLER_NOT_IN_SNAPSHOT",
            f"Calling tab {tab_id} in workspace {workspace_id} was not found in Herdr snapshot.",
            "Verify HERDR_WORKSPACE_ID and HERDR_TAB_ID match the active Herdr session.",
            exit_code=EXIT_CONFIG,
        )
    pane = next((p for p in tab.panes if p.pane_id == pane_id), None)
    if pane is None:
        raise CliError(
            "CALLER_NOT_IN_SNAPSHOT",
            f"Calling pane {pane_id} in tab {tab_id} was not found in Herdr snapshot.",
            "Verify HERDR_PANE_ID matches the active Herdr session.",
            exit_code=EXIT_CONFIG,
        )

    tab_role_env = env.get("HERDR_TAB_ROLE", "").strip().lower()
    pane_role_env = env.get("HERDR_PANE_ROLE", "").strip().lower()
    if pane_role_env == "worker" or pane.index > 0:
        role = "pane_worker"
    elif tab_role_env == "worker" or tab.index > 0:
        role = "tab_lead"
    else:
        role = "space_lead"

    return CallerContext(
        workspace_id=workspace_id,
        tab_id=tab_id,
        pane_id=pane_id,
        tab_index=tab.index,
        pane_index=pane.index,
        role=role,
    )


def resolve_tab_workspace_context(
    raw: dict[str, Any],
    env: Mapping[str, str],
    *,
    workspace_target: str | None = None,
    path_exists: Callable[[str], bool] = os.path.exists,
) -> tuple[CallerContext, bool]:
    """Resolve caller context for `hcmd tab`, supporting `--workspace` for leads/orchestrators."""
    if workspace_target is None:
        return resolve_caller_context(raw, env, path_exists=path_exists), False

    tab_role_env = env.get("HERDR_TAB_ROLE", "").strip().lower()
    pane_role_env = env.get("HERDR_PANE_ROLE", "").strip().lower()
    if tab_role_env == "worker" or pane_role_env == "worker":
        raise CliError(
            "NOT_SPACE_LEAD",
            "Only a Space Lead, Commander, or external orchestrator may target workspace tabs.",
            "Run `hcmd pane spawn` inside a Tab Lead, or report to Tab 1.",
        )

    ws_id = env.get("HERDR_WORKSPACE_ID", "").strip()
    tab_id = env.get("HERDR_TAB_ID", "").strip()
    pane_id = env.get("HERDR_PANE_ID", "").strip()
    real_caller: CallerContext | None = None
    if ws_id and tab_id and pane_id:
        real_caller = resolve_caller_context(raw, env, path_exists=path_exists)
        if real_caller.role != "space_lead":
            raise CliError(
                "NOT_SPACE_LEAD",
                (
                    "Only a Space Lead, Commander, or external orchestrator may target "
                    f"workspace tabs; caller is {real_caller.role}."
                ),
                "Run `hcmd pane spawn` inside a Tab Lead, or report to Tab 1.",
                details=real_caller.to_dict(),
            )

    spaces = parse_snapshot(raw, self_workspace_id=ws_id or None, path_exists=path_exists)
    target_space = resolve_target(spaces, workspace_target)
    same_ws = real_caller is not None and real_caller.workspace_id == target_space.workspace_id
    return (
        CallerContext(
            workspace_id=target_space.workspace_id,
            tab_id=real_caller.tab_id if same_ws and real_caller is not None else "",
            pane_id=real_caller.pane_id if same_ws and real_caller is not None else "",
            tab_index=0,
            pane_index=0,
            role="space_lead",
        ),
        True,
    )


def is_commander_record_live(
    raw: dict[str, Any] | None,
    record: CommanderRecord | None,
    *,
    socket_path: str | None = None,
) -> bool:
    """Return True when `record` refers to a live workspace and pane on the active socket."""
    if raw is None or record is None:
        return False
    if not record.workspace_id or not record.pane_id:
        return False
    if socket_path and record.socket_path and socket_path != record.socket_path:
        return False
    workspaces = raw.get("workspaces")
    panes = raw.get("panes")
    if not isinstance(workspaces, list) or not isinstance(panes, list):
        return False
    ws_live = any(
        isinstance(ws, Mapping) and str(ws.get("workspace_id") or "") == record.workspace_id
        for ws in workspaces
    )
    if not ws_live:
        return False
    return any(
        isinstance(p, Mapping)
        and str(p.get("pane_id") or "") == record.pane_id
        and str(p.get("workspace_id") or "") == record.workspace_id
        for p in panes
    )


def whoami_rules_summary(role: str) -> str:
    """Return concise single-line behavioral rules for a resolved Herdr identity role."""
    rules = {
        "commander": (
            "Act strictly as the async orchestrator. Never read/edit repo files or run non-hcmd "
            "investigation commands yourself. Route ongoing/repo work to a Herdr Space "
            "(hcmd ensure) and one-off Q&A/lookups to a sub-tab in this Space (hcmd tab spawn). "
            "Only handle hcmd coordination commands and pure in-context meta discussion directly."
        ),
        "commander_tab": (
            "You are a delegated execution/Q&A tab inside the Commander Space, NOT the Commander. "
            "Execute or answer directly, never create new tabs here (hcmd tab), and open an "
            "independent Space (hcmd ensure/send) only for discovered separate/follow-up work or "
            "when the user asks. Persist decisive evidence to files and end your final/blocked "
            "response with Status / Summary / Evidence / Decision / Next."
        ),
        "space_lead": (
            "You are the Space Lead (tabs[0], panes[0]) for this Space. You may spawn and manage "
            "sub-tabs inside this Space via hcmd tab (single writer per worktree; close finished "
            "sub-tabs; never close tabs[0]). Persist decisive evidence to files and report "
            "concisely in Tab 1."
        ),
        "tab_lead": (
            "You are a Tab Lead (tabs[1..], panes[0]) in this Space. You may split worker panes "
            "inside this tab via hcmd pane, never create new tabs here (hcmd tab), and may open "
            "an independent Space (hcmd ensure/send) only for discovered separate/follow-up work "
            "or when the user asks. Persist decisive evidence to files and report back clearly."
        ),
        "pane_worker": (
            "You are a Pane Worker (panes[1..]). Execute your assigned task directly; never create "
            "tabs or split panes in this Space, and do not spawn Spaces unless explicitly asked. "
            "Persist decisive evidence to files."
        ),
        "outside_herdr": "",
    }
    return rules.get(role, "")


def resolve_whoami(
    raw: dict[str, Any] | None,
    env: Mapping[str, str],
    *,
    commander_record: CommanderRecord | None = None,
    socket_path: str | None = None,
    path_exists: Callable[[str], bool] = os.path.exists,
) -> WhoamiResult:
    """Resolve full live Herdr identity and role for `hcmd whoami` and `SessionStart` hooks."""
    live = is_commander_record_live(raw, commander_record, socket_path=socket_path)
    active_cmd = commander_record if live else None

    ws_id = env.get("HERDR_WORKSPACE_ID", "").strip()
    tab_id = env.get("HERDR_TAB_ID", "").strip()
    pane_id = env.get("HERDR_PANE_ID", "").strip()
    if env.get("HERDR_ENV") != "1" or raw is None or not (ws_id and tab_id and pane_id):
        return WhoamiResult(
            in_herdr=False,
            role="outside_herdr",
            active_commander=active_cmd,
            commander_live=live,
        )

    caller = resolve_caller_context(raw, env, path_exists=path_exists)
    tabs = parse_workspace_tabs(
        raw,
        caller.workspace_id,
        self_tab_id=caller.tab_id,
        self_pane_id=caller.pane_id,
        path_exists=path_exists,
    )
    tab = next((t for t in tabs if t.tab_id == caller.tab_id), None)
    pane = next((p for p in tab.panes if p.pane_id == caller.pane_id), None) if tab else None

    ws_label: str | None = None
    for ws in raw.get("workspaces") or ():
        if isinstance(ws, Mapping) and str(ws.get("workspace_id") or "") == caller.workspace_id:
            ws_label = str(ws.get("label") or "").strip() or None
            break

    tab_label = (tab.base_label or tab.label).strip() or None if tab else None
    is_cmd_pane = bool(live and active_cmd and caller.pane_id == active_cmd.pane_id)
    is_cmd_ws = bool(live and active_cmd and caller.workspace_id == active_cmd.workspace_id)

    if is_cmd_pane:
        role = "commander"
    elif is_cmd_ws and caller.role == "tab_lead":
        role = "commander_tab"
    else:
        role = caller.role

    return WhoamiResult(
        in_herdr=True,
        role=role,
        workspace_id=caller.workspace_id,
        workspace_label=ws_label,
        tab_id=caller.tab_id,
        tab_label=tab_label,
        tab_index=caller.tab_index,
        pane_id=caller.pane_id,
        pane_index=caller.pane_index,
        cwd=pane.cwd if pane and pane.cwd else None,
        agent_kind=pane.agent_kind if pane else None,
        agent_name=pane.agent_name if pane else None,
        active_commander=active_cmd,
        commander_live=live,
        is_commander_workspace=is_cmd_ws,
        is_commander_pane=is_cmd_pane,
        rules_summary=whoami_rules_summary(role),
    )


def count_workspace_non_primary_agents(tabs: Sequence[WorkspaceTabInfo]) -> int:
    """Count live AI agent panes in a workspace excluding the primary Space Lead pane."""
    count = 0
    for tab in tabs:
        for pane in tab.panes:
            if tab.is_primary and pane.is_primary:
                continue
            if pane.agent_kind is not None:
                count += 1
    return count


def count_session_agents(raw: dict[str, Any]) -> int:
    """Count live AI agent panes across the entire Herdr session, whatever their status."""
    agents_by_pane: dict[str, dict[str, Any]] = {}
    for agent in raw.get("agents", []):
        pid = agent.get("pane_id")
        if isinstance(pid, str) and pid:
            agents_by_pane[pid] = agent
    live = 0
    for pane in raw.get("panes", []):
        pid = pane.get("pane_id")
        if (
            isinstance(pid, str)
            and _pane_effective_status(pane, agents_by_pane.get(pid)) != "shell"
        ):
            live += 1
    return live


def verify_panes_claude_busy(
    panes: Sequence[PaneInfo],
    read_detection: Callable[[str], str],
) -> list[PaneInfo]:
    """Promote idle/done Claude panes with active background tasks to busy_bg."""
    updated: list[PaneInfo] = []
    for pane in panes:
        if pane.agent_kind == "claude" and pane.raw_status in {"idle", "done"}:
            try:
                verdict = classify_claude_detection(read_detection(pane.pane_id))
            except (CliError, ValueError, KeyError, TypeError):
                verdict = "unverified"
            if verdict == "claude_busy":
                updated.append(replace(pane, effective_status="busy_bg"))
                continue
        updated.append(pane)
    return updated


def verify_panes_agy_busy(
    panes: Sequence[PaneInfo],
    read_detection: Callable[[str], str],
) -> list[PaneInfo]:
    """Promote idle/done `agy` panes with active background commands to busy_bg."""
    updated: list[PaneInfo] = []
    for pane in panes:
        if (
            pane.agent_kind == "agy"
            and pane.raw_status in {"idle", "done"}
            and pane.effective_status != "busy_bg"
        ):
            try:
                verdict = classify_agy_detection(read_detection(pane.pane_id))
            except (CliError, ValueError, KeyError, TypeError):
                verdict = "unverified"
            if verdict == "agy_busy":
                updated.append(replace(pane, effective_status="busy_bg"))
                continue
        updated.append(pane)
    return updated


def verify_panes_agent_busy(
    panes: Sequence[PaneInfo],
    read_detection: Callable[[str], str],
) -> list[PaneInfo]:
    """Promote idle/done Claude and `agy` panes with background activity to busy_bg."""
    return verify_panes_agy_busy(verify_panes_claude_busy(panes, read_detection), read_detection)


def resolve_tab_target(tabs: Sequence[WorkspaceTabInfo], selector: str) -> WorkspaceTabInfo:
    """Resolve a tab inside one workspace by tab_id, short ID, pane_id, label, or base_label."""
    if not selector:
        raise CliError(
            "INVALID_TARGET",
            "Tab selector cannot be empty.",
            "Pass a tab ID (e.g. w1:t2 or t2) or tab label.",
        )

    for match_fn, err_label in (
        (lambda t: t.tab_id == selector, "tab ID"),
        (
            lambda t: (
                selector.startswith("t")
                and len(selector) >= 2
                and selector[1:].isalnum()
                and t.tab_id.endswith(f":{selector}")
            ),
            "short tab ID",
        ),
        (lambda t: any(p.pane_id == selector for p in t.panes), "pane ID"),
        (
            lambda t: (
                t.label == selector
                or t.base_label == selector
                or strip_tab_decorations(t.base_label) == selector
            ),
            "label",
        ),
        (
            lambda t: (
                selector.lower()
                in {
                    t.label.lower(),
                    t.base_label.lower(),
                    strip_tab_decorations(t.base_label).lower(),
                }
            ),
            "label",
        ),
    ):
        matches = [t for t in tabs if match_fn(t)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise CliError(
                "TAB_AMBIGUOUS",
                f"Multiple tabs match {err_label} {selector!r}.",
                "Pass an exact tab ID instead.",
                details={"candidates": [t.tab_id for t in matches]},
            )

    raise CliError(
        "TAB_NOT_FOUND",
        f"No tab found matching {selector!r}.",
        "Run `hcmd tab list` to inspect tabs in this workspace.",
    )


def resolve_pane_target(panes: Sequence[PaneInfo], selector: str) -> PaneInfo:
    """Resolve a pane inside one tab by pane_id, short ID, 1-based position, or agent name."""
    if not selector:
        raise CliError(
            "INVALID_TARGET",
            "Pane selector cannot be empty.",
            "Pass a pane ID (e.g. w1:p2 or p2), 1-based pane index, or agent name.",
        )

    lowered = selector.lower()
    for match_fn, err_label in (
        (lambda p: p.pane_id == selector, "pane ID"),
        (
            lambda p: (
                selector.startswith("p")
                and len(selector) >= 2
                and selector[1:].isalnum()
                and p.pane_id.endswith(f":{selector}")
            ),
            "short pane ID",
        ),
        (
            lambda p: selector.isdigit() and (p.index + 1) == int(selector),
            "pane position",
        ),
        (lambda p: (p.agent_name or "").lower() == lowered and bool(p.agent_name), "agent name"),
    ):
        matches = [p for p in panes if match_fn(p)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise CliError(
                "PANE_AMBIGUOUS",
                f"Multiple panes match {err_label} {selector!r}.",
                "Pass an exact pane ID instead.",
                details={"candidates": [p.pane_id for p in matches]},
            )

    raise CliError(
        "PANE_NOT_FOUND",
        f"No pane found matching {selector!r}.",
        "Run `hcmd pane list` to inspect panes in this tab.",
    )


def resolve_peek_target(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    target: str,
    *,
    tab_selector: str | None = None,
    pane_selector: str | None = None,
) -> tuple[SpaceSnapshot, str, PaneInfo]:
    """Resolve the workspace, tab ID, and pane for `hcmd peek [--tab] [--pane]`."""
    space = resolve_target(spaces, target)
    if tab_selector is None and pane_selector is None:
        if space.primary_pane is None or space.primary_tab_id is None:
            raise CliError(
                "NO_PRIMARY_PANE",
                f"Workspace {space.workspace_id} ({space.label}) has no primary pane.",
                "Inspect the workspace tabs in Herdr.",
            )
        p = space.primary_pane
        return (
            space,
            space.primary_tab_id,
            PaneInfo(
                pane_id=p.pane_id,
                tab_id=space.primary_tab_id,
                workspace_id=space.workspace_id,
                index=0,
                is_primary=True,
                is_self=False,
                cwd=p.cwd,
                foreground_cwd=p.foreground_cwd,
                cwd_exists=p.cwd_exists,
                agent_kind=p.agent_kind,
                agent_name=p.agent_name,
                raw_status=p.raw_status,
                effective_status=p.effective_status,
                interactive_ready=p.interactive_ready,
                session_id=p.session_id,
                revision=p.revision,
            ),
        )

    tabs = parse_workspace_tabs(raw_snap, space.workspace_id)
    if tab_selector is not None:
        try:
            tab = resolve_tab_target(tabs, tab_selector)
        except CliError as exc:
            if exc.code == "TAB_NOT_FOUND" and tab_selector.isdigit():
                pos = int(tab_selector)
                if 1 <= pos <= len(tabs):
                    tab = tabs[pos - 1]
                else:
                    raise
            else:
                raise
        if pane_selector is not None:
            pane = resolve_pane_target(tab.panes, pane_selector)
        elif tab.primary_pane is not None:
            pane = tab.primary_pane
        else:
            raise CliError(
                "NO_PRIMARY_PANE",
                f"Tab {tab.tab_id} ({tab.base_label}) has no primary pane.",
                "Inspect the workspace tabs in Herdr.",
            )
        return space, tab.tab_id, pane

    assert pane_selector is not None
    all_panes = [pane for tab in tabs for pane in tab.panes]
    pane = resolve_pane_target(all_panes, pane_selector)
    return space, pane.tab_id, pane


_PRIMARY_EXACT_REASONS = frozenset(
    {
        "workspace_id_exact",
        "label_exact",
        "label_ci_exact",
        "agent_name_exact",
        "cwd_exact",
        "foreground_cwd_exact",
        "cwd_basename_exact",
        "pr_label_match",
        "pr_cwd_match",
        "pr_agent_name_match",
    }
)
_SUB_PANE_EXACT_REASONS = frozenset(
    {
        "sub_pane_agent_name_exact",
        "sub_pane_cwd_exact",
    }
)
_EXACT_MATCH_REASONS = _PRIMARY_EXACT_REASONS | _SUB_PANE_EXACT_REASONS


def is_primary_exact_match(match: WorkspaceMatch) -> bool:
    """Return True when a match includes at least one exact primary-space reason."""
    return any(reason in _PRIMARY_EXACT_REASONS for reason in match.match_reasons)


def _is_space_busy_or_blocked(space: SpaceSnapshot) -> bool:
    pane = space.primary_pane
    if pane is not None and pane.effective_status in {"working", "busy_bg", "blocked"}:
        return True
    return (
        space.attention in {"working", "blocked"}
        or space.sub_tabs.any_working
        or space.sub_tabs.any_blocked
    )


def compute_find_recommendation(matches: Sequence[WorkspaceMatch]) -> str:
    """Compute state-aware pre-launch recommendation from matched workspaces."""
    if not matches:
        return "create_new"
    if any(_is_space_busy_or_blocked(m.space) for m in matches):
        return "warn_busy"
    if len(matches) == 1:
        top = matches[0]
        pane = top.space.primary_pane
        if (
            is_primary_exact_match(top)
            and pane is not None
            and pane.agent_kind is None
            and pane.effective_status == "shell"
        ):
            return "reuse_empty_shell"
    return "ask_reuse"


def _normalize_path_candidates(
    path: str,
    realpath_fn: Callable[[str], str] = os.path.realpath,
) -> tuple[str, str]:
    abs_path = os.path.normpath(os.path.abspath(os.path.expanduser(path)))
    real_path = os.path.normpath(realpath_fn(abs_path))
    return abs_path, real_path


def _is_subdir(child: str, parent: str) -> bool:
    return child != parent and child.startswith(parent.rstrip("/") + "/")


def _matches_pr_token(text: str | None, norm_pr: str) -> bool:
    if not text:
        return False
    pattern = rf"(?<![a-z0-9])pr[-_#]?{re.escape(norm_pr)}(?!\d)"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _clean_opt(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def collect_workspace_panes(
    raw: dict[str, Any],
    *,
    path_exists: Callable[[str], bool] = os.path.exists,
) -> dict[str, tuple[PaneInfo, ...]]:
    """Collect all ordered PaneInfo records across every tab for each workspace."""
    result: dict[str, tuple[PaneInfo, ...]] = {}
    for ws in raw.get("workspaces", []):
        wid = ws.get("workspace_id")
        if not isinstance(wid, str) or not wid:
            continue
        tabs = parse_workspace_tabs(raw, wid, path_exists=path_exists)
        panes: list[PaneInfo] = []
        for tab in tabs:
            panes.extend(tab.panes)
        result[wid] = tuple(panes)
    return result


def find_matching_spaces(
    spaces: Sequence[SpaceSnapshot],
    *,
    query: str | None = None,
    name: str | None = None,
    label: str | None = None,
    cwd: str | None = None,
    pr_number: str | None = None,
    include_self: bool = False,
    include_deleted: bool = False,
    panes_by_workspace: Mapping[str, Sequence[PaneInfo]] | None = None,
    home_dir: str | None = None,
    realpath_fn: Callable[[str], str] = os.path.realpath,
) -> FindResult:
    """Find existing Herdr workspaces matching name, label, cwd/pwd, or PR."""
    clean_query = _clean_opt(query)
    clean_name = _clean_opt(name)
    clean_label = _clean_opt(label)
    clean_cwd = _clean_opt(cwd)
    clean_pr = _clean_opt(pr_number)

    if not any((clean_query, clean_name, clean_label, clean_cwd, clean_pr)):
        raise CliError(
            "MISSING_QUERY",
            "Specify a query or at least one of --name, --label, --cwd/--pwd, or --pr.",
            "Example: `hcmd find --label my-repo --cwd ~/gh/my-repo --json`.",
            exit_code=EXIT_USAGE,
        )

    norm_pr = clean_pr.lstrip("#") if clean_pr else None
    if norm_pr is not None and not norm_pr.isdigit():
        raise CliError(
            "INVALID_PR",
            f"PR identifier must be a number, got {pr_number!r}.",
            "Pass a numeric PR ID such as `--pr 1234`.",
            exit_code=EXIT_USAGE,
        )

    norm_cwd: str | None = None
    target_paths: set[str] = set()
    if clean_cwd is not None:
        norm_cwd, real_cwd = _normalize_path_candidates(clean_cwd, realpath_fn)
        target_paths.update((norm_cwd, real_cwd))
    elif clean_query is not None and (
        clean_query.startswith(("~", "/", "./", "../")) or "/" in clean_query
    ):
        target_paths.update(_normalize_path_candidates(clean_query, realpath_fn))

    home_paths = set(_normalize_path_candidates(home_dir or str(Path.home()), realpath_fn)) | {"/"}

    matches: list[WorkspaceMatch] = []
    for space in spaces:
        if space.is_self and not include_self:
            continue
        if space.deleted_hint and not include_deleted:
            continue

        reasons: list[str] = []
        matched_panes: list[str] = []

        def add_reason(reason: str, *, _reasons: list[str] = reasons) -> None:
            if reason not in _reasons:
                _reasons.append(reason)

        def add_pane(pane_id: str, *, _panes: list[str] = matched_panes) -> None:
            if pane_id not in _panes:
                _panes.append(pane_id)

        pane = space.primary_pane
        ws_panes = panes_by_workspace.get(space.workspace_id, ()) if panes_by_workspace else ()
        sub_panes = [p for p in ws_panes if pane is None or p.pane_id != pane.pane_id]
        primary_cwd_basename = Path(pane.cwd).name if pane and pane.cwd else ""

        if clean_label is not None:
            if space.label == clean_label:
                add_reason("label_exact")
            elif space.label.lower() == clean_label.lower():
                add_reason("label_ci_exact")
            elif len(clean_label) >= 2 and clean_label.lower() in space.label.lower():
                add_reason("label_contains")

        for term in (clean_name, clean_query):
            if term is None:
                continue
            term_lower = term.lower()
            if space.workspace_id == term:
                add_reason("workspace_id_exact")
            if space.label == term:
                add_reason("label_exact")
            elif space.label.lower() == term_lower:
                add_reason("label_ci_exact")
            if pane and pane.agent_name and pane.agent_name.lower() == term_lower:
                add_reason("agent_name_exact")
                add_pane(pane.pane_id)
            for sp in sub_panes:
                if sp.agent_name and sp.agent_name.lower() == term_lower:
                    add_reason("sub_pane_agent_name_exact")
                    add_pane(sp.pane_id)
            if primary_cwd_basename and primary_cwd_basename.lower() == term_lower:
                add_reason("cwd_basename_exact")
                if pane:
                    add_pane(pane.pane_id)
            if len(term) >= 2:
                if (
                    "label_exact" not in reasons
                    and "label_ci_exact" not in reasons
                    and term_lower in space.label.lower()
                ):
                    add_reason("label_contains")
                if (
                    "agent_name_exact" not in reasons
                    and pane
                    and pane.agent_name
                    and term_lower in pane.agent_name.lower()
                ):
                    add_reason("agent_name_contains")
                    add_pane(pane.pane_id)
                if (
                    "cwd_basename_exact" not in reasons
                    and primary_cwd_basename
                    and term_lower in primary_cwd_basename.lower()
                ):
                    add_reason("cwd_basename_contains")
                    if pane:
                        add_pane(pane.pane_id)

        if target_paths:
            if pane is not None:
                pane_cwd_set = (
                    set(_normalize_path_candidates(pane.cwd, realpath_fn)) if pane.cwd else set()
                )
                fg_cwd_set = (
                    set(_normalize_path_candidates(pane.foreground_cwd, realpath_fn))
                    if pane.foreground_cwd
                    else set()
                )
                if target_paths & pane_cwd_set:
                    add_reason("cwd_exact")
                    add_pane(pane.pane_id)
                elif target_paths & fg_cwd_set:
                    add_reason("foreground_cwd_exact")
                    add_pane(pane.pane_id)
                elif not (target_paths & home_paths):
                    if any(
                        _is_subdir(p_path, t_path)
                        for p_path in (pane_cwd_set | fg_cwd_set)
                        for t_path in target_paths
                    ):
                        add_reason("cwd_subdir")
                        add_pane(pane.pane_id)
            for sp in sub_panes:
                sp_paths: set[str] = set()
                if sp.cwd:
                    sp_paths.update(_normalize_path_candidates(sp.cwd, realpath_fn))
                if sp.foreground_cwd:
                    sp_paths.update(_normalize_path_candidates(sp.foreground_cwd, realpath_fn))
                if target_paths & sp_paths:
                    add_reason("sub_pane_cwd_exact")
                    add_pane(sp.pane_id)

        if norm_pr is not None:
            if _matches_pr_token(space.label, norm_pr):
                add_reason("pr_label_match")
            if primary_cwd_basename and _matches_pr_token(primary_cwd_basename, norm_pr):
                add_reason("pr_cwd_match")
                if pane:
                    add_pane(pane.pane_id)
            if pane and _matches_pr_token(pane.agent_name, norm_pr):
                add_reason("pr_agent_name_match")
                add_pane(pane.pane_id)

        if reasons:
            ordered_reasons = (
                *[r for r in reasons if r in _PRIMARY_EXACT_REASONS],
                *[r for r in reasons if r in _SUB_PANE_EXACT_REASONS],
                *[r for r in reasons if r not in _EXACT_MATCH_REASONS],
            )
            strength = (
                "exact" if any(r in _EXACT_MATCH_REASONS for r in ordered_reasons) else "partial"
            )
            matches.append(
                WorkspaceMatch(
                    space=space,
                    match_reasons=ordered_reasons,
                    match_strength=strength,
                    matched_panes=tuple(matched_panes),
                )
            )

    matches.sort(
        key=lambda m: (
            0 if m.match_strength == "exact" else 1,
            0 if is_primary_exact_match(m) else 1,
            0 if "label_exact" in m.match_reasons else 1,
            -len(m.match_reasons),
            m.space.number,
            m.space.workspace_id,
        )
    )

    return FindResult(
        query=FindQuery(
            query=clean_query,
            name=clean_name,
            label=clean_label,
            cwd=norm_cwd,
            pr_number=norm_pr,
            include_self=include_self,
            include_deleted=include_deleted,
        ),
        found=bool(matches),
        recommendation=compute_find_recommendation(matches),
        matches=tuple(matches),
    )


def has_active_work(spaces: Sequence[SpaceSnapshot]) -> bool:
    """Return True when any Space has a working/busy_bg primary or sub-tab agent."""
    for space in spaces:
        if space.attention == "working":
            return True
        if space.primary_pane is not None and space.primary_pane.effective_status in {
            "working",
            "busy_bg",
        }:
            return True
        if space.sub_tabs.any_working:
            return True
    return False


def verify_subtabs_claude_busy(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
) -> list[SpaceSnapshot]:
    """Promote idle/done non-primary Claude panes with background tasks to working in rollups."""
    return _verify_subtabs_kind_busy(
        raw_snap,
        spaces,
        read_detection,
        agent_kind="claude",
        classifier=classify_claude_detection,
        busy_verdict="claude_busy",
    )


def verify_subtabs_agy_busy(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
) -> list[SpaceSnapshot]:
    """Promote idle/done non-primary `agy` panes with background commands to working in rollups."""
    return _verify_subtabs_kind_busy(
        raw_snap,
        spaces,
        read_detection,
        agent_kind="agy",
        classifier=classify_agy_detection,
        busy_verdict="agy_busy",
    )


def verify_subtabs_agent_busy(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
) -> list[SpaceSnapshot]:
    """Promote idle/done non-primary Claude and `agy` panes with background work in rollups."""
    return verify_subtabs_agy_busy(
        raw_snap,
        verify_subtabs_claude_busy(raw_snap, spaces, read_detection),
        read_detection,
    )


def _verify_subtabs_kind_busy(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    read_detection: Callable[[str], str],
    *,
    agent_kind: str,
    classifier: Callable[[str], str],
    busy_verdict: str,
) -> list[SpaceSnapshot]:
    updated: list[SpaceSnapshot] = []
    for space in spaces:
        if space.sub_tabs.any_working or space.sub_tabs.extra_pane_count == 0:
            updated.append(space)
            continue
        tabs = parse_workspace_tabs(raw_snap, space.workspace_id)
        primary_pane_id = space.primary_pane.pane_id if space.primary_pane else None
        status_counts = dict(space.sub_tabs.status_counts)
        promoted = False
        for tab in tabs:
            for pane in tab.panes:
                if pane.pane_id == primary_pane_id:
                    continue
                if pane.agent_kind != agent_kind or pane.raw_status not in {"idle", "done"}:
                    continue
                try:
                    verdict = classifier(read_detection(pane.pane_id))
                except (CliError, ValueError, KeyError, TypeError):
                    verdict = "unverified"
                if verdict == busy_verdict:
                    prev_count = status_counts.get(pane.raw_status, 0)
                    if prev_count > 1:
                        status_counts[pane.raw_status] = prev_count - 1
                    elif prev_count == 1:
                        status_counts.pop(pane.raw_status, None)
                    status_counts["working"] = status_counts.get("working", 0) + 1
                    promoted = True
        if promoted:
            new_sub = replace(space.sub_tabs, status_counts=status_counts, any_working=True)
            updated.append(replace(space, sub_tabs=new_sub))
        else:
            updated.append(space)
    return updated


def parse_token_count(raw: str) -> int | None:
    """Parse human-readable token counts such as `60k`, `1.0M`, or `80000`."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    suffix = cleaned[-1].lower()
    mult = 1
    num_part = cleaned
    if suffix == "k":
        mult = 1_000
        num_part = cleaned[:-1]
    elif suffix == "m":
        mult = 1_000_000
        num_part = cleaned[:-1]
    elif suffix == "g":
        mult = 1_000_000_000
        num_part = cleaned[:-1]
    try:
        return int(round(float(num_part) * mult))
    except ValueError:
        return None


_parse_token_count = parse_token_count


def parse_token_threshold(raw: str | int) -> int:
    """Parse and validate a positive `--rotate-tokens` threshold (e.g. `60k` or `80000`)."""
    if isinstance(raw, bool):
        raise CliError(
            "INVALID_ROTATE_TOKENS",
            f"--rotate-tokens must be a positive token count (e.g. 60k, 80000), got {raw!r}.",
            "Pass e.g. `--rotate-tokens 60k`.",
            exit_code=EXIT_USAGE,
        )
    if isinstance(raw, int):
        val: int | None = raw
    else:
        val = parse_token_count(str(raw))
    if val is None or val <= 0:
        raise CliError(
            "INVALID_ROTATE_TOKENS",
            f"--rotate-tokens must be a positive token count (e.g. 60k, 80000), got {raw!r}.",
            "Pass e.g. `--rotate-tokens 60k`.",
            exit_code=EXIT_USAGE,
        )
    return val


def evaluate_should_rotate(
    ctx_percent: int | None,
    tokens_used: int | None,
    *,
    rotate_ctx: int | None = None,
    rotate_tokens: int | None = None,
) -> tuple[bool, str | None]:
    """Evaluate percentage and/or absolute-token rotation thresholds."""
    pct_hit = rotate_ctx is not None and ctx_percent is not None and ctx_percent >= rotate_ctx
    tok_hit = rotate_tokens is not None and tokens_used is not None and tokens_used >= rotate_tokens
    if pct_hit and tok_hit:
        return True, "both"
    if pct_hit:
        return True, "ctx_percent"
    if tok_hit:
        return True, "tokens_used"
    return False, None


_PROGRESS_BAR_GLYPHS = frozenset("█▓▒░")


def _extract_statusline_fields(line: str) -> dict[str, Any]:
    pct_match = _CTX_PERCENT_RE.search(line)
    tok_match = _CTX_TOKEN_PAIR_RE.search(line)
    ctx_percent: int | None = None
    tokens_used: int | None = None
    tokens_limit: int | None = None
    tokens_display: str | None = None
    model_display: str | None = None
    rate_limits: dict[str, Any] = {}

    if pct_match is not None:
        pct_val = int(pct_match.group(1))
        if 0 <= pct_val <= 100:
            ctx_percent = pct_val

    if tok_match is not None:
        tokens_display = f"{tok_match.group(1)}/{tok_match.group(2)}"
        tokens_used = parse_token_count(tok_match.group(1))
        tokens_limit = parse_token_count(tok_match.group(2))
        if ctx_percent is None and tokens_used is not None and tokens_limit and tokens_limit > 0:
            ctx_percent = max(0, min(100, int(round((tokens_used / tokens_limit) * 100))))

    if "│" in line:
        first_seg = line.split("│", 1)[0].strip()
        if first_seg:
            model_display = first_seg

    for rl_match in _RATE_LIMIT_RE.finditer(line):
        window = rl_match.group(1).lower()
        rem = int(rl_match.group(2))
        entry: dict[str, Any] = {"remaining_percent": rem}
        if rl_match.group(3):
            entry["resets_in"] = rl_match.group(3)
        rate_limits[window] = entry

    return {
        "matched_line": line,
        "model_display": model_display,
        "ctx_percent": ctx_percent,
        "tokens_used": tokens_used,
        "tokens_limit": tokens_limit,
        "tokens_display": tokens_display,
        "rate_limits": rate_limits,
    }


def parse_self_context_statusline(text: str) -> dict[str, Any]:
    """Parse `ay` or `claude` statusline context telemetry from visible/recent pane text."""
    stripped = strip_ansi(text)
    non_empty = [raw_line.strip() for raw_line in stripped.splitlines() if raw_line.strip()]
    extracted: dict[str, Any] | None = None

    # Pass 1: primary structured statusline with `│` separator + context/token/quota anchor.
    for line in reversed(non_empty):
        if "│" not in line:
            continue
        pct_match = _CTX_PERCENT_RE.search(line)
        tok_match = _CTX_TOKEN_PAIR_RE.search(line)
        rl_match = _RATE_LIMIT_RE.search(line)
        if pct_match is None and tok_match is None and rl_match is None:
            continue
        candidate = _extract_statusline_fields(line)
        if candidate["ctx_percent"] is not None:
            extracted = candidate
            break

    # Pass 2: narrow-terminal wrapped fallback (recent 5 lines, requires bar/token/quota anchor).
    if extracted is None:
        for line in reversed(non_empty[-5:]):
            pct_match = _CTX_PERCENT_RE.search(line)
            if pct_match is None:
                continue
            has_anchor = (
                any(ch in _PROGRESS_BAR_GLYPHS for ch in line)
                or _CTX_TOKEN_PAIR_RE.search(line) is not None
                or _RATE_LIMIT_RE.search(line) is not None
            )
            if not has_anchor:
                continue
            candidate = _extract_statusline_fields(line)
            if candidate["ctx_percent"] is not None:
                extracted = candidate
                break

    if extracted is None:
        return {
            "parsed": False,
            "model_display": None,
            "ctx_percent": None,
            "tokens_used": None,
            "tokens_limit": None,
            "tokens_display": None,
            "rate_limits": {},
            "statusline": None,
        }

    return {
        "parsed": True,
        "model_display": extracted["model_display"],
        "ctx_percent": extracted["ctx_percent"],
        "tokens_used": extracted["tokens_used"],
        "tokens_limit": extracted["tokens_limit"],
        "tokens_display": extracted["tokens_display"],
        "rate_limits": extracted["rate_limits"],
        "statusline": extracted["matched_line"],
    }


_AGY_SCROLL_INDICATOR_RE = re.compile(
    r"^\s*(↓\s+\d+\s+lines?(?:\s*[·•]\s*\d+\s+turns?)?)\s*$",
    re.IGNORECASE,
)
_CLAUDE_SCROLL_INDICATOR_RE = re.compile(
    r"(↓\s+\d+\s+(?:lines?|new\s+messages?)|\bscroll(?:ed)?\s+up\b|↓\s+to\s+(?:bottom|latest))",
    re.IGNORECASE,
)


def _find_bottom_prompt_box(
    lines: Sequence[str], prompt_re: re.Pattern[str]
) -> tuple[int, int] | None:
    """Locate the bottom-most `───` rule box containing `prompt_re`."""
    for end in range(len(lines) - 1, -1, -1):
        if _RULE.match(lines[end]):
            for start in range(end - 1, -1, -1):
                if _RULE.match(lines[start]):
                    if any(prompt_re.match(line) for line in lines[start + 1 : end]):
                        return (start, end)
                    break
            break
    return None


def detect_agy_scroll_indicator(text: str) -> str | None:
    """Detect `agy` TUI scrolled-up viewport indicator immediately above the prompt box."""
    lines = strip_ansi(text).splitlines()
    box = _find_bottom_prompt_box(lines, _AGY_PROMPT)
    if box is not None:
        window = [line for line in lines[: box[0]] if line.strip()][-3:]
    else:
        window = [line for line in lines if line.strip()][-6:]
    for line in reversed(window):
        match = _AGY_SCROLL_INDICATOR_RE.match(line)
        if match is not None:
            return " ".join(match.group(1).split())
    return None


def detect_claude_scroll_indicator(text: str) -> str | None:
    """Detect Claude scrolled-up indicator above the `❯` box, ignoring normal footer hints."""
    lines = strip_ansi(text).splitlines()
    box = _find_bottom_prompt_box(lines, _PROMPT)
    if box is None:
        return None
    window = [line for line in lines[: box[0]] if line.strip()][-3:]
    for line in reversed(window):
        match = _CLAUDE_SCROLL_INDICATOR_RE.search(line)
        if match is not None:
            return " ".join(match.group(1).split())
    return None


def detect_agent_scroll_indicator(agent_kind: str | None, text: str) -> str | None:
    """Detect an alternate-screen scrolled-up indicator for supported agents."""
    if agent_kind == "agy":
        return detect_agy_scroll_indicator(text)
    if agent_kind == "claude":
        return detect_claude_scroll_indicator(text)
    return None


def _parse_jsonl_records(raw_lines: Sequence[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw in raw_lines:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _clip_tail_lines(text: str, max_lines: int) -> str:
    stripped = text.strip("\n")
    if not stripped or max_lines <= 0:
        return stripped
    lines = stripped.splitlines()
    if len(lines) <= max_lines:
        return stripped
    return "\n".join(lines[-max_lines:])


def _format_questions_summary(raw_questions: Any) -> str:
    questions = raw_questions
    if isinstance(raw_questions, str):
        try:
            questions = json.loads(raw_questions)
        except ValueError:
            return raw_questions.strip()
    if not isinstance(questions, list):
        return ""
    out: list[str] = []
    for item in questions:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question") or "").strip()
        if q_text:
            out.append(f"[question] {q_text}")
        opts = item.get("options")
        if isinstance(opts, list):
            for idx, opt in enumerate(opts, start=1):
                if isinstance(opt, dict):
                    label = str(opt.get("label") or opt.get("text") or opt).strip()
                else:
                    label = str(opt).strip()
                if label:
                    out.append(f"  {idx}. {label}")
    return "\n".join(out)


def _format_agy_ask_question(tool_calls: Any) -> str:
    if not isinstance(tool_calls, list):
        return ""
    blocks: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict) or tc.get("name") != "ask_question":
            continue
        args = tc.get("args")
        if isinstance(args, dict):
            summary = _format_questions_summary(args.get("questions"))
            if summary:
                blocks.append(summary)
    return "\n".join(blocks)


def agy_transcript_tail_is_truncated(raw_lines: Sequence[str]) -> bool:
    """Return True when the latest non-empty `PLANNER_RESPONSE` content was truncated."""
    records = _parse_jsonl_records(raw_lines)
    for rec in reversed(records):
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        content = rec.get("content")
        if isinstance(content, str) and content.strip():
            tf = rec.get("truncated_fields")
            return isinstance(tf, list) and "content" in tf
    return False


def extract_agy_transcript_tail(
    raw_lines: Sequence[str],
    *,
    max_lines: int = 40,
) -> str | None:
    """Extract the latest turn response from `agy` JSONL transcript lines."""
    records = _parse_jsonl_records(raw_lines)
    if not records:
        return None

    last_user_idx = -1
    for idx, rec in enumerate(records):
        if rec.get("type") == "USER_INPUT":
            last_user_idx = idx
    turn_slice = records[last_user_idx + 1 :] if last_user_idx >= 0 else records

    def _extract_from_slice(entries: Sequence[dict[str, Any]]) -> str | None:
        planners = [r for r in entries if r.get("type") == "PLANNER_RESPONSE"]
        if not planners:
            return None

        parts: list[str] = []
        last_non_empty_content: str | None = None
        for rec in reversed(planners):
            content = rec.get("content")
            if isinstance(content, str) and content.strip():
                last_non_empty_content = content.strip()
                break
        if last_non_empty_content:
            parts.append(last_non_empty_content)

        tail = planners[-1]
        ask_summary = _format_agy_ask_question(tail.get("tool_calls"))
        if not ask_summary:
            for rec in reversed(planners):
                ask_summary = _format_agy_ask_question(rec.get("tool_calls"))
                if ask_summary:
                    break
        if ask_summary:
            parts.append(ask_summary)

        if tail.get("status") == "ERROR":
            err_msg = str(tail.get("error") or "").strip()
            tail_content = tail.get("content")
            if err_msg and not (isinstance(tail_content, str) and tail_content.strip()):
                parts.append(f"[error] {err_msg}")

        joined = "\n\n".join(p for p in parts if p).strip()
        return joined or None

    extracted = _extract_from_slice(turn_slice)
    if extracted is None and last_user_idx >= 0:
        extracted = _extract_from_slice(records)
    if not extracted:
        return None
    return _clip_tail_lines(extracted, max_lines)


def _is_claude_user_turn(rec: Mapping[str, Any]) -> bool:
    if rec.get("type") != "user":
        return False
    msg = rec.get("message")
    if not isinstance(msg, Mapping):
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(block, Mapping)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and bool(block["text"].strip())
            for block in content
        )
    return False


def _format_claude_ask_question(block: Mapping[str, Any]) -> str:
    inp = block.get("input")
    if not isinstance(inp, Mapping):
        return ""
    return _format_questions_summary(inp.get("questions"))


def extract_claude_transcript_tail(
    raw_lines: Sequence[str],
    *,
    max_lines: int = 40,
) -> str | None:
    """Extract the latest turn assistant text from Claude Code JSONL transcript lines."""
    records = _parse_jsonl_records(raw_lines)
    if not records:
        return None

    last_user_idx = -1
    for idx, rec in enumerate(records):
        if _is_claude_user_turn(rec):
            last_user_idx = idx
    turn_slice = records[last_user_idx + 1 :] if last_user_idx >= 0 else records

    def _extract_from_slice(entries: Sequence[dict[str, Any]]) -> str | None:
        latest_text: str | None = None
        ask_summary: str = ""
        for rec in reversed(entries):
            if rec.get("type") != "assistant":
                continue
            msg = rec.get("message")
            if not isinstance(msg, Mapping):
                continue
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                if latest_text is None:
                    latest_text = content.strip()
                break
            if not isinstance(content, list):
                continue
            if not ask_summary:
                for block in content:
                    if isinstance(block, Mapping) and block.get("type") == "tool_use":
                        if block.get("name") == "AskUserQuestion":
                            ask_summary = _format_claude_ask_question(block)
                            if ask_summary:
                                break
            if latest_text is None:
                texts = [
                    block["text"].strip()
                    for block in content
                    if isinstance(block, Mapping)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                    and block["text"].strip()
                ]
                if texts:
                    latest_text = "\n".join(texts)
            if latest_text is not None and ask_summary:
                break

        parts = [p for p in (latest_text, ask_summary) if p]
        joined = "\n\n".join(parts).strip()
        return joined or None

    extracted = _extract_from_slice(turn_slice)
    if extracted is None and last_user_idx >= 0:
        extracted = _extract_from_slice(records)
    if not extracted:
        return None
    return _clip_tail_lines(extracted, max_lines)


def extract_agent_transcript_tail(
    agent_kind: str | None,
    raw_lines: Sequence[str],
    *,
    max_lines: int = 40,
) -> str | None:
    """Extract the latest turn text from an agent's JSONL transcript lines."""
    if agent_kind == "agy":
        return extract_agy_transcript_tail(raw_lines, max_lines=max_lines)
    if agent_kind == "claude":
        return extract_claude_transcript_tail(raw_lines, max_lines=max_lines)
    return None


def compose_transcript_fallback_text(
    transcript_text: str,
    viewport_text: str | None,
    *,
    agent_status: str,
    max_lines: int,
) -> str:
    """Combine transcript tail with bottom viewport dialog lines when blocked."""
    if agent_status == "blocked" and viewport_text:
        dialog_lines = [
            line.rstrip() for line in strip_ansi(viewport_text).splitlines() if line.strip()
        ][-12:]
        if dialog_lines:
            dialog_block = "--- [viewport dialog] ---\n" + "\n".join(dialog_lines)
            budget = max(max_lines, 20) if max_lines > 0 else 0
            if budget > 0:
                transcript_budget = max(1, budget - len(dialog_lines) - 1)
                clipped_transcript = _clip_tail_lines(transcript_text, transcript_budget)
            else:
                clipped_transcript = transcript_text.strip("\n")
            if clipped_transcript:
                return f"{clipped_transcript}\n{dialog_block}"
            return dialog_block
    return _clip_tail_lines(transcript_text, max_lines)
