"""Output mode resolution and human, plain, and JSON formatters."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .models import (
    EXIT_USAGE,
    SCHEMA_VERSION,
    AutoCheckResult,
    AutoRecordResult,
    AutoResetResult,
    AutoStatusResult,
    CallerContext,
    CliError,
    DigestCommitResult,
    DigestResult,
    EnsureResult,
    FindResult,
    PaneCloseResult,
    PaneInfo,
    PaneSpawnResult,
    PaneWaitResult,
    PeekResult,
    RotateResult,
    SelfContextResult,
    SendResult,
    SpaceSnapshot,
    TabCloseResult,
    TabSpawnResult,
    TabWaitResult,
    WaitResult,
    WorkspaceTabInfo,
)

STATUS_FIELDS: tuple[str, ...] = (
    "number",
    "workspace_id",
    "label",
    "attention",
    "effective_status",
    "agent_kind",
    "agent_name",
    "primary_tab_id",
    "pane_id",
    "sub_tabs",
    "ticket_key",
    "work_item_ids",
    "cwd",
    "focused",
    "is_self",
    "deleted_hint",
)

DEFAULT_PLAIN_FIELDS: tuple[str, ...] = (
    "number",
    "workspace_id",
    "attention",
    "agent_kind",
    "sub_tabs",
    "ticket_key",
    "label",
    "cwd",
)

_ANSI_RESET = "\033[0m"
_ANSI_DIM = "\033[2m"
_STATUS_COLOR: dict[str, str] = {
    "blocked": "\033[31;1m",
    "done": "\033[32;1m",
    "shell": "\033[33m",
    "idle": "\033[36m",
    "working": "\033[34m",
    "busy_bg": "\033[34m",
    "unknown": "\033[90m",
}


@dataclass(frozen=True)
class OutputMode:
    """Resolved output format and color capabilities."""

    fmt: str  # "human" | "plain" | "json"
    color: bool
    is_tty_stdout: bool
    is_tty_stderr: bool


def resolve_output_mode(
    *,
    json_flag: bool,
    plain_flag: bool,
    no_color_flag: bool,
    env: Mapping[str, str],
    is_tty_stdout: bool,
    is_tty_stderr: bool,
) -> OutputMode:
    """Resolve output mode once according to CLI format and TTY priority rules."""
    if json_flag and plain_flag:
        raise CliError(
            "CONFLICTING_FORMAT",
            "Specify either --json or --plain, not both.",
            "Remove one format flag.",
            exit_code=EXIT_USAGE,
        )
    if json_flag:
        return OutputMode("json", False, is_tty_stdout, is_tty_stderr)
    if plain_flag:
        return OutputMode("plain", False, is_tty_stdout, is_tty_stderr)

    color = is_tty_stdout
    if no_color_flag:
        color = False
    elif "FORCE_COLOR" in env:
        force = env["FORCE_COLOR"]
        color = force in {"", "1", "2", "3", "true"}
    elif env.get("NO_COLOR") or "NODE_DISABLE_COLORS" in env:
        color = False
    elif env.get("TERM") == "dumb":
        color = False

    return OutputMode("human", color, is_tty_stdout, is_tty_stderr)


def parse_fields(raw_fields: str | None) -> tuple[str, ...] | None:
    """Parse and validate comma-separated `--fields` column names."""
    if raw_fields is None:
        return None
    fields = tuple(part.strip() for part in raw_fields.split(",") if part.strip())
    if not fields:
        raise CliError(
            "INVALID_FIELDS",
            "--fields cannot be empty.",
            f"Choose from: {', '.join(STATUS_FIELDS)}.",
            exit_code=EXIT_USAGE,
        )
    unknown = [f for f in fields if f not in STATUS_FIELDS]
    if unknown:
        raise CliError(
            "UNKNOWN_FIELD",
            f"Unknown field(s): {', '.join(unknown)}.",
            f"Valid fields: {', '.join(STATUS_FIELDS)}.",
            exit_code=EXIT_USAGE,
        )
    return fields


def _shorten_path(path: str) -> str:
    if not path:
        return "-"
    home = str(os.path.expanduser("~"))
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~/" + path[len(home) + 1 :]
    return path


def _sub_tab_badge(space: SpaceSnapshot) -> str:
    sub = space.sub_tabs
    if sub.extra_tab_count == 0 and sub.extra_pane_count == 0:
        return "-"
    parts: list[str] = []
    if sub.status_counts.get("blocked", 0):
        parts.append(f"{sub.status_counts['blocked']}!")
    if sub.status_counts.get("working", 0):
        parts.append(f"{sub.status_counts['working']}w")
    if sub.status_counts.get("done", 0):
        parts.append(f"{sub.status_counts['done']}d")
    if sub.status_counts.get("idle", 0):
        parts.append(f"{sub.status_counts['idle']}i")
    if sub.status_counts.get("shell", 0):
        parts.append(f"{sub.status_counts['shell']}s")
    detail = f"({','.join(parts)})" if parts else ""
    return f"+{sub.extra_tab_count}t/{sub.extra_pane_count}p{detail}"


def _extract_field(space: SpaceSnapshot, field: str) -> str:
    pane = space.primary_pane
    mapping = {
        "number": str(space.number),
        "workspace_id": space.workspace_id,
        "label": space.label,
        "attention": space.attention,
        "effective_status": pane.effective_status if pane else "none",
        "agent_kind": pane.agent_kind or "-" if pane else "-",
        "agent_name": pane.agent_name or "-" if pane else "-",
        "primary_tab_id": space.primary_tab_id or "-",
        "pane_id": pane.pane_id if pane else "-",
        "sub_tabs": _sub_tab_badge(space),
        "ticket_key": space.ticket_key or "-",
        "work_item_ids": ",".join(str(i) for i in space.work_item_ids) or "-",
        "cwd": pane.cwd if pane and pane.cwd else "-",
        "focused": "true" if space.focused else "false",
        "is_self": "true" if space.is_self else "false",
        "deleted_hint": "true" if space.deleted_hint else "false",
    }
    return mapping[field]


def _colorize(text: str, status: str, mode: OutputMode) -> str:
    if not mode.color:
        return text
    code = _STATUS_COLOR.get(status)
    if not code:
        return text
    return f"{code}{text}{_ANSI_RESET}"


def format_json_success(data: dict[str, Any]) -> str:
    """Serialize a successful command payload in the standard JSON envelope."""
    return json.dumps(
        {"ok": True, "schema_version": SCHEMA_VERSION, "data": data},
        ensure_ascii=False,
    )


def format_error(err: CliError, mode: OutputMode) -> str:
    """Render an error for stderr in JSON or human-readable form."""
    if mode.fmt == "json":
        return json.dumps({"ok": False, "error": err.to_dict()}, ensure_ascii=False)
    lines = [
        f"Error: {err.code} - {err.message}",
        f"Fix: {err.fix}",
    ]
    return "\n".join(lines)


def format_status(
    spaces: Sequence[SpaceSnapshot],
    mode: OutputMode,
    *,
    include_tabs: bool = False,
    fields: tuple[str, ...] | None = None,
    warnings: Sequence[str] = (),
) -> str:
    """Render `status` output in json, plain, or human format."""
    counts: dict[str, int] = {}
    for space in spaces:
        counts[space.attention] = counts.get(space.attention, 0) + 1

    if mode.fmt == "json":
        rows: list[dict[str, Any]] = []
        for space in spaces:
            full = space.to_dict(include_tabs=include_tabs)
            if fields is not None:
                filtered: dict[str, Any] = {}
                for field in fields:
                    if field in full:
                        filtered[field] = full[field]
                    elif field in {
                        "effective_status",
                        "agent_kind",
                        "agent_name",
                        "pane_id",
                        "cwd",
                    }:
                        pane_dict = full.get("primary_pane") or {}
                        filtered[field] = pane_dict.get(field)
                rows.append(filtered)
            else:
                rows.append(full)
        payload: dict[str, Any] = {
            "count": len(spaces),
            "counts": counts,
            "workspaces": rows,
        }
        if warnings:
            payload["warnings"] = list(warnings)
        return format_json_success(payload)

    if mode.fmt == "plain":
        cols = fields or DEFAULT_PLAIN_FIELDS
        return "\n".join("\t".join(_extract_field(space, col) for col in cols) for space in spaces)

    if not spaces:
        return "No matching Herdr workspaces."

    lines: list[str] = []
    has_tracker = any(space.work_item_ids for space in spaces)
    header_parts = [
        f"{'#':>2}",
        f"{'WS':<5}",
        f"{'ATTN':<8}",
        f"{'AGENT':<9}",
        f"{'SUBTABS':<14}",
    ]
    if has_tracker:
        header_parts.append(f"{'TRACKER':<10}")
    header_parts.extend([f"{'WORKSPACE':<24}", "CWD"])
    header = "  ".join(header_parts)
    lines.append(f"{_ANSI_DIM}{header}{_ANSI_RESET}" if mode.color else header)

    for space in spaces:
        pane = space.primary_pane
        agent_str = pane.agent_kind or "shell" if pane else "-"
        if pane and pane.effective_status == "busy_bg":
            agent_str = f"{agent_str}(bg)"
        attn_text = _colorize(f"{space.attention:<8}", space.attention, mode)
        label_str = f"{space.label}*" if space.is_self else space.label
        cwd_str = _shorten_path(pane.cwd) if pane else "-"
        row_parts = [
            f"{space.number:>2}",
            f"{space.workspace_id:<5}",
            attn_text,
            f"{agent_str:<9}",
            f"{_sub_tab_badge(space):<14}",
        ]
        if has_tracker:
            wt = ",".join(f"#{i}" for i in space.work_item_ids) if space.work_item_ids else "-"
            row_parts.append(f"{wt:<10}")
        row_parts.extend([f"{label_str:<24}", cwd_str])
        lines.append("  ".join(row_parts))

        if include_tabs and len(space.tabs) > 1:
            for tab in space.tabs[1:]:
                lines.append(f"      tab {tab.tab_id} [{tab.agent_status}] {tab.label}")

    summary_bits = [f"{k}={v}" for k, v in counts.items() if v]
    lines.append("")
    lines.append(f"Total: {len(spaces)} ({', '.join(summary_bits)})")
    return "\n".join(lines)


def format_find(
    result: FindResult,
    mode: OutputMode,
    *,
    warnings: Sequence[str] = (),
) -> str:
    """Render `find` output in json, plain, or human format."""
    if mode.fmt == "json":
        payload = result.to_dict()
        if warnings:
            payload["warnings"] = list(warnings)
        return format_json_success(payload)

    if mode.fmt == "plain":
        rows = []
        for match in result.matches:
            space = match.space
            pane = space.primary_pane
            rows.append(
                "\t".join(
                    (
                        space.workspace_id,
                        match.match_strength,
                        ",".join(match.match_reasons),
                        space.attention,
                        pane.agent_kind or "shell" if pane else "-",
                        space.primary_tab_id or "-",
                        pane.pane_id if pane else "-",
                        space.label,
                        pane.cwd if pane and pane.cwd else "-",
                    )
                )
            )
        return "\n".join(rows)

    if not result.found:
        return "No existing Herdr workspace matches the query. Recommendation: create_new."

    lines = [
        f"Found {len(result.matches)} existing workspace(s) "
        f"(recommendation: {result.recommendation}):"
    ]
    has_tracker = any(match.space.work_item_ids for match in result.matches)
    header_parts = [
        f"{'WS':<5}",
        f"{'MATCH':<7}",
        f"{'ATTN':<8}",
        f"{'AGENT':<9}",
        f"{'TAB':<7}",
        f"{'PANE':<7}",
    ]
    if has_tracker:
        header_parts.append(f"{'TRACKER':<10}")
    header_parts.extend([f"{'LABEL':<22}", f"{'CWD':<28}", "REASONS"])
    header = "  ".join(header_parts)
    lines.append(f"{_ANSI_DIM}{header}{_ANSI_RESET}" if mode.color else header)

    for match in result.matches:
        space = match.space
        pane = space.primary_pane
        agent_str = pane.agent_kind or "shell" if pane else "-"
        if pane and pane.effective_status == "busy_bg":
            agent_str = f"{agent_str}(bg)"
        attn_text = _colorize(f"{space.attention:<8}", space.attention, mode)
        label_str = f"{space.label}*" if space.is_self else space.label
        cwd_str = _shorten_path(pane.cwd) if pane else "-"
        row_parts = [
            f"{space.workspace_id:<5}",
            f"{match.match_strength:<7}",
            attn_text,
            f"{agent_str:<9}",
            f"{space.primary_tab_id or '-':<7}",
            f"{pane.pane_id if pane else '-':<7}",
        ]
        if has_tracker:
            wt = ",".join(f"#{i}" for i in space.work_item_ids) if space.work_item_ids else "-"
            row_parts.append(f"{wt:<10}")
        row_parts.extend([f"{label_str:<22}", f"{cwd_str:<28}", ",".join(match.match_reasons)])
        lines.append("  ".join(row_parts))

    lines.append("")
    if result.recommendation == "warn_busy":
        lines.append(
            "Warning: At least one matched workspace is busy or blocked. "
            "Ask the user whether to wait, inspect it, use a sub-tab, or create a new workspace."
        )
    elif result.recommendation == "reuse_empty_shell":
        lines.append(
            "Tip: An empty shell workspace already exists for this target. "
            "Ask the user whether to launch an agent there (`hcmd ensure --reuse <ws>`) "
            "or create a new one."
        )
    else:
        lines.append(
            "Tip: Ask the user whether to reuse an existing workspace above "
            "(`hcmd ensure --reuse <ws>` / `hcmd send <ws>`) before creating a new one."
        )
    return "\n".join(lines)


def format_peek(result: PeekResult, mode: OutputMode) -> str:
    """Render `peek` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return result.text.rstrip("\n")
    header = (
        f"[{result.workspace_id} {result.label} | {result.pane_id} "
        f"| {result.agent_kind or 'shell'}:{result.agent_status} | {result.source}]"
    )
    body = result.text.rstrip("\n")
    return f"{header}\n{body}" if body else f"{header}\n(empty)"


def format_digest(
    result: DigestResult,
    mode: OutputMode,
    *,
    warnings: Sequence[str] = (),
) -> str:
    """Render non-blocking `digest` output in json, plain, or human format."""
    if mode.fmt == "json":
        payload = result.to_dict()
        if warnings:
            payload["warnings"] = list(warnings)
        return format_json_success(payload)

    if mode.fmt == "plain":
        rows: list[str] = []
        for entry in result.entries:
            space = entry.space
            pane = space.primary_pane
            cols = [
                space.workspace_id,
                space.attention,
                pane.agent_kind or "shell" if pane else "-",
                _sub_tab_badge(space),
                space.ticket_key or "-",
                ",".join(str(i) for i in space.work_item_ids) or "-",
                space.label,
                str(len(entry.peeks)),
            ]
            if result.since_last:
                cols.append(entry.change_reason or "-")
            rows.append("\t".join(cols))
        return "\n".join(rows)

    summary_bits = [f"{k}={v}" for k, v in result.counts.items() if v]
    if result.sub_tabs_blocked_count:
        summary_bits.append(f"sub_tabs_blocked={result.sub_tabs_blocked_count}")
    header_line = (
        f"Workers: {result.total_workspaces} ({', '.join(summary_bits)})"
        if summary_bits
        else f"Workers: {result.total_workspaces}"
    )
    if result.cursor_staged:
        header_line += " [cursor staged]"
    if result.total_workspaces == 0:
        if result.since_last and result.closed_workspaces:
            closed_str = ", ".join(
                f"{item['workspace_id']} ({item['label']})" for item in result.closed_workspaces
            )
            return f"{header_line}\nClosed: {closed_str}"
        return f"{header_line}\nNo matching Herdr workspaces."

    if result.since_last and not result.changed and not result.entries:
        extra_lines = [f"No changes ({header_line})"]
        if result.still_blocked:
            blocked_str = ", ".join(
                f"{item['workspace_id']} ({item['label']})" for item in result.still_blocked
            )
            extra_lines.append(f"Still blocked: {blocked_str}")
        return "\n".join(extra_lines)

    if not result.entries:
        if result.closed_workspaces:
            closed_str = ", ".join(
                f"{item['workspace_id']} ({item['label']})" for item in result.closed_workspaces
            )
            return f"{header_line}\nClosed: {closed_str}"
        return f"{header_line}\nNo workspaces currently need attention."

    lines = [header_line]
    for entry in result.entries:
        space = entry.space
        pane = space.primary_pane
        agent_str = pane.agent_kind or "shell" if pane else "-"
        if pane and pane.effective_status == "busy_bg":
            agent_str = f"{agent_str}(bg)"
        attn_text = _colorize(f"{space.attention:<8}", space.attention, mode)
        tracker_str = ",".join(f"#{i}" for i in space.work_item_ids) if space.work_item_ids else "-"
        cwd_str = _shorten_path(pane.cwd) if pane else "-"
        reason_suffix = f"  [{entry.change_reason}]" if entry.change_reason else ""
        lines.append("")
        lines.append(
            f"{space.workspace_id:<5}  {attn_text}  {agent_str:<9}  "
            f"{_sub_tab_badge(space):<14}  {tracker_str:<10}  {space.label:<24}  {cwd_str}"
            f"{reason_suffix}"
        )
        for peek in entry.peeks:
            if peek.is_primary:
                kind = peek.agent_kind or "shell"
                peek_label = f"[primary {peek.pane_id} | {kind}:{peek.agent_status}]"
            else:
                peek_label = f"[blocked sub-tab {peek.tab_label} ({peek.tab_id}/{peek.pane_id})]"
            lines.append(f"  {peek_label}")
            body = peek.text.rstrip("\n")
            if body:
                for body_line in body.splitlines():
                    lines.append(f"    {body_line}")
            else:
                lines.append("    (empty)")
    if result.still_blocked:
        blocked_str = ", ".join(
            f"{item['workspace_id']} ({item['label']})" for item in result.still_blocked
        )
        lines.append("")
        lines.append(f"Still blocked: {blocked_str}")
    if result.closed_workspaces:
        closed_str = ", ".join(
            f"{item['workspace_id']} ({item['label']})" for item in result.closed_workspaces
        )
        lines.append(f"Closed: {closed_str}")
    return "\n".join(lines)


def format_wait(result: WaitResult, mode: OutputMode) -> str:
    """Render `wait` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        if result.digest is not None and result.reason in {
            "changed",
            "no_active_work",
            "timeout",
        }:
            return format_digest(result.digest, mode)
        return "\n".join(
            "\t".join(
                (
                    s.workspace_id,
                    s.attention,
                    s.primary_pane.pane_id if s.primary_pane else "-",
                    s.label,
                )
            )
            for s in result.matched
        )

    staged_note = " (cursor staged)" if result.cursor_staged else ""
    if result.reason == "no_active_work":
        lines = [f"No active worker agents remaining ({result.elapsed_seconds:.2f}s){staged_note}."]
    elif result.timed_out:
        lines = [
            f"Wait timed out after {result.elapsed_seconds:.2f}s "
            f"(no matching changes){staged_note}."
        ]
    elif result.reason == "changed":
        lines = [
            f"Detected changes in {len(result.matched)} workspace(s) "
            f"in {result.elapsed_seconds:.2f}s{staged_note}:"
        ]
    else:
        lines = [
            f"Matched {len(result.matched)} workspace(s) for [{', '.join(result.until)}] "
            f"in {result.elapsed_seconds:.2f}s{staged_note}:"
        ]

    for s in result.matched:
        pid = s.primary_pane.pane_id if s.primary_pane else "-"
        lines.append(f"  {s.workspace_id}  {s.attention:<8}  {pid}  {s.label}")
    if result.digest is not None:
        lines.append("")
        lines.append(format_digest(result.digest, mode))
    if result.self_context is not None:
        if result.self_context.get("parsed"):
            rot = "YES" if result.self_context.get("should_rotate") else "no"
            lines.append(
                f"Self context: {result.self_context.get('ctx_percent')}% "
                f"(rotate={rot}, threshold={result.self_context.get('rotate_ctx')}%)"
            )
        else:
            lines.append(
                f"Self context: unparsed (threshold={result.self_context.get('rotate_ctx')}%)"
            )
    return "\n".join(lines)


def format_ensure(result: EnsureResult, mode: OutputMode) -> str:
    """Render `ensure` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "dry-run" if result.dry_run else "applied",
                result.workspace_action,
                result.agent_action,
                result.workspace_id or "-",
                result.pane_id or "-",
                result.launcher,
                result.label,
                result.cwd or "-",
            )
        )
    prefix = "[dry-run] " if result.dry_run else ""
    return (
        f"{prefix}{result.label} ({result.workspace_id or 'new'}): "
        f"workspace={result.workspace_action}, agent={result.agent_action} ({result.launcher}), "
        f"pane={result.pane_id or 'new'}, cwd={result.cwd or '-'}"
    )


def format_send(result: SendResult, mode: OutputMode) -> str:
    """Render `send` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "dry-run" if result.dry_run else "sent",
                result.workspace_id,
                result.pane_id,
                result.agent_kind,
                result.settled_status or result.agent_status,
                str(result.prompt_chars),
            )
        )
    prefix = "[dry-run] " if result.dry_run else ""
    status_info = f" -> {result.settled_status}" if result.settled_status else ""
    return (
        f"{prefix}Prompt ({result.prompt_chars} chars) -> "
        f"{result.label} ({result.workspace_id}, {result.pane_id}, {result.agent_kind})"
        f"{status_info}"
    )


def format_tab_list(
    caller: CallerContext,
    tabs: Sequence[WorkspaceTabInfo],
    mode: OutputMode,
) -> str:
    """Render `tab list` output."""
    if mode.fmt == "json":
        return format_json_success(
            {
                "workspace_id": caller.workspace_id,
                "caller": caller.to_dict(),
                "count": len(tabs),
                "sub_tab_count": max(0, len(tabs) - 1),
                "tabs": [tab.to_dict(include_panes=True) for tab in tabs],
            }
        )
    if mode.fmt == "plain":
        rows = []
        for tab in tabs:
            pane = tab.primary_pane
            rows.append(
                "\t".join(
                    (
                        str(tab.index + 1),
                        tab.tab_id,
                        "lead" if tab.is_primary else "worker",
                        tab.agent_status,
                        pane.agent_kind or "shell" if pane else "-",
                        pane.pane_id if pane else "-",
                        str(len(tab.panes)),
                        tab.base_label,
                    )
                )
            )
        return "\n".join(rows)

    lines = [
        f"Workspace {caller.workspace_id} | caller={caller.pane_id} ({caller.role})",
        f"{'#':>2}  {'TAB':<7}  {'ROLE':<6}  {'STATUS':<8}  {'AGENT':<8}  {'PANES':>5}  LABEL",
    ]
    for tab in tabs:
        pane = tab.primary_pane
        role = "lead" if tab.is_primary else "worker"
        agent = pane.agent_kind or "shell" if pane else "-"
        if pane and pane.effective_status == "busy_bg":
            agent = f"{agent}(bg)"
        status_str = _colorize(f"{tab.agent_status:<8}", tab.agent_status, mode)
        self_mark = "*" if tab.is_self else ""
        lines.append(
            f"{tab.index + 1:>2}  {tab.tab_id:<7}  {role:<6}  {status_str}  "
            f"{agent:<8}  {len(tab.panes):>5}  {tab.base_label}{self_mark}"
        )
    return "\n".join(lines)


def format_tab_spawn(result: TabSpawnResult, mode: OutputMode) -> str:
    """Render `tab spawn` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "dry-run" if result.dry_run else "spawned",
                result.workspace_id,
                result.tab_id or "-",
                result.pane_id or "-",
                result.launcher,
                result.agent_kind or "shell",
                result.label,
            )
        )
    prefix = "[dry-run] " if result.dry_run else ""
    tab_desc = f"{result.tab_id or 'new'}, pane={result.pane_id or 'new'}"
    return (
        f"{prefix}Sub-tab {result.label} ({tab_desc}): "
        f"launcher={result.launcher}, agent={result.agent_kind or 'shell'}"
        f"{' (prompted)' if result.prompt_sent else ''}"
    )


def format_tab_wait(result: TabWaitResult, mode: OutputMode) -> str:
    """Render `tab wait` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join(
                (
                    tab.tab_id,
                    tab.agent_status,
                    tab.primary_pane.pane_id if tab.primary_pane else "-",
                    tab.base_label,
                )
            )
            for tab in result.matched
        )
    lines = [
        f"Matched {len(result.matched)} tab(s) in {result.workspace_id} for "
        f"[{', '.join(result.until)}] in {result.elapsed_seconds:.2f}s:"
    ]
    for tab in result.matched:
        pid = tab.primary_pane.pane_id if tab.primary_pane else "-"
        lines.append(f"  {tab.tab_id}  {tab.agent_status:<8}  {pid}  {tab.base_label}")
    return "\n".join(lines)


def format_tab_close(result: TabCloseResult, mode: OutputMode) -> str:
    """Render `tab close` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(("dry-run" if result.dry_run else "closed", result.tab_id, result.label))
    prefix = "[dry-run] " if result.dry_run else ""
    return f"{prefix}Closed sub-tab {result.tab_id} ({result.label})"


def format_pane_list(
    caller: CallerContext,
    tab: WorkspaceTabInfo,
    panes: Sequence[PaneInfo],
    mode: OutputMode,
) -> str:
    """Render `pane list` output."""
    if mode.fmt == "json":
        return format_json_success(
            {
                "workspace_id": caller.workspace_id,
                "tab_id": tab.tab_id,
                "tab_label": tab.base_label,
                "caller": caller.to_dict(),
                "count": len(panes),
                "worker_pane_count": max(0, len(panes) - 1),
                "panes": [pane.to_dict() for pane in panes],
            }
        )
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join(
                (
                    str(pane.index + 1),
                    pane.pane_id,
                    "lead" if pane.is_primary else "worker",
                    pane.effective_status,
                    pane.agent_kind or "shell",
                    pane.agent_name or "-",
                    pane.cwd or "-",
                )
            )
            for pane in panes
        )
    lines = [
        f"Tab {tab.tab_id} ({tab.base_label}) | caller={caller.pane_id} ({caller.role})",
        f"{'#':>2}  {'PANE':<8}  {'ROLE':<6}  {'STATUS':<8}  {'AGENT':<8}  {'NAME':<16}  CWD",
    ]
    for pane in panes:
        role = "lead" if pane.is_primary else "worker"
        agent = pane.agent_kind or "shell"
        if pane.effective_status == "busy_bg":
            agent = f"{agent}(bg)"
        status_str = _colorize(f"{pane.effective_status:<8}", pane.effective_status, mode)
        self_mark = "*" if pane.is_self else ""
        lines.append(
            f"{pane.index + 1:>2}  {pane.pane_id:<8}  {role:<6}  {status_str}  "
            f"{agent:<8}  {(pane.agent_name or '-') + self_mark:<16}  {_shorten_path(pane.cwd)}"
        )
    return "\n".join(lines)


def format_pane_spawn(result: PaneSpawnResult, mode: OutputMode) -> str:
    """Render `pane spawn` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "dry-run" if result.dry_run else "spawned",
                result.tab_id,
                result.pane_id or "-",
                result.direction,
                result.launcher,
                result.agent_kind or "shell",
            )
        )
    prefix = "[dry-run] " if result.dry_run else ""
    return (
        f"{prefix}Worker pane {result.pane_id or 'new'} in {result.tab_id} "
        f"({result.direction} from {result.split_target_pane_id}): "
        f"launcher={result.launcher}, agent={result.agent_kind or 'shell'}"
        f"{' (prompted)' if result.prompt_sent else ''}"
    )


def format_pane_wait(result: PaneWaitResult, mode: OutputMode) -> str:
    """Render `pane wait` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join((pane.pane_id, pane.effective_status, pane.agent_kind or "shell"))
            for pane in result.matched
        )
    lines = [
        f"Matched {len(result.matched)} pane(s) in {result.tab_id} for "
        f"[{', '.join(result.until)}] in {result.elapsed_seconds:.2f}s:"
    ]
    for pane in result.matched:
        lines.append(f"  {pane.pane_id}  {pane.effective_status:<8}  {pane.agent_kind or 'shell'}")
    return "\n".join(lines)


def format_pane_close(result: PaneCloseResult, mode: OutputMode) -> str:
    """Render `pane close` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(("dry-run" if result.dry_run else "closed", result.tab_id, result.pane_id))
    prefix = "[dry-run] " if result.dry_run else ""
    return f"{prefix}Closed worker pane {result.pane_id} in {result.tab_id}"


def format_self_context(result: SelfContextResult, mode: OutputMode) -> str:
    """Render `self-context` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.workspace_id,
                result.pane_id,
                result.agent_kind or "shell",
                "true" if result.parsed else "false",
                str(result.ctx_percent) if result.ctx_percent is not None else "-",
                result.tokens_display or "-",
                (
                    "true"
                    if result.should_rotate
                    else ("false" if result.should_rotate is False else "-")
                ),
            )
        )
    if not result.parsed:
        return (
            f"Self context ({result.workspace_id}, {result.pane_id}, "
            f"{result.agent_kind or 'shell'}): statusline not detected in {result.source}."
        )
    parts = [f"ctx {result.ctx_percent}%"]
    if result.tokens_display:
        parts.append(result.tokens_display)
    if result.model_display:
        parts.append(result.model_display)
    if result.should_rotate is not None:
        parts.append(
            f"rotate={'YES' if result.should_rotate else 'no'} (threshold={result.rotate_ctx}%)"
        )
    return f"Self context ({result.workspace_id}, {result.pane_id}): " + " | ".join(parts)


def format_rotate(result: RotateResult, mode: OutputMode) -> str:
    """Render `rotate` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.mode,
                result.status,
                result.workspace_id,
                result.tab_id,
                result.old_pane_id,
                result.new_pane_id or "-",
                str(result.generation),
                "true" if result.old_pane_closed else "false",
            )
        )
    prefix = "[dry-run] " if result.dry_run else ""
    if result.mode == "ack":
        closed_note = "closed" if result.old_pane_closed else "already closed/dry-run"
        return (
            f"{prefix}Rotation ACK complete in {result.tab_id} (gen {result.generation}): "
            f"successor={result.new_pane_id}, retired={result.old_pane_id} ({closed_note})"
        )
    model_bits = []
    if result.model:
        model_bits.append(f"model={result.model}")
    if result.effort:
        model_bits.append(f"effort={result.effort}")
    model_str = f", {', '.join(model_bits)}" if model_bits else ""
    return (
        f"{prefix}Rotation initiated in {result.tab_id} (gen {result.generation}): "
        f"{result.old_pane_id} -> {result.new_pane_id or 'new'} "
        f"({result.agent_kind or result.launcher}:{result.agent_status or 'pending'}{model_str}), "
        f"handoff={result.handoff_md_path}"
    )


def format_digest_commit(result: DigestCommitResult, mode: OutputMode) -> str:
    """Render `digest --commit-cursor` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "committed" if result.committed else "noop",
                result.cursor_scope,
                result.reason or "-",
                result.cursor_path,
            )
        )
    if result.committed:
        return f"Committed staged digest cursor ({result.cursor_scope}) -> {result.cursor_path}"
    return f"No staged cursor to commit ({result.cursor_scope})."


def format_auto_status(result: AutoStatusResult, mode: OutputMode) -> str:
    """Render `auto status` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    spaces = result.state.spaces_map()
    prs = result.state.prs_map()
    if mode.fmt == "plain":
        rows: list[str] = []
        for wid, s in sorted(spaces.items()):
            rows.append(
                "\t".join(
                    (
                        "space",
                        wid,
                        str(s.consecutive),
                        str(result.state.max_consecutive),
                        "tripped" if s.tripped else "ok",
                        s.last_action or "-",
                    )
                )
            )
        for pr, p in sorted(prs.items()):
            rows.append(
                "\t".join(
                    (
                        "pr",
                        pr,
                        str(p.sync_count),
                        str(result.state.max_pr_sync),
                        "tripped" if p.tripped else "ok",
                        p.last_workspace_id or "-",
                    )
                )
            )
        return "\n".join(rows)

    lines = [
        f"Auto state ({result.state_path}): "
        f"space_cap={result.state.max_consecutive}, pr_sync_cap={result.state.max_pr_sync}",
        f"Spaces ({len(spaces)}):",
    ]
    if spaces:
        for wid, s in sorted(spaces.items()):
            flag = " [TRIPPED]" if s.tripped else ""
            lines.append(
                f"  {wid}  consecutive={s.consecutive}/{result.state.max_consecutive}{flag}  "
                f"last={s.last_action or '-'}:{s.last_outcome or '-'}"
            )
    else:
        lines.append("  (none)")
    lines.append(f"PRs ({len(prs)}):")
    if prs:
        for pr, p in sorted(prs.items()):
            flag = " [TRIPPED]" if p.tripped else ""
            lines.append(
                f"  #{pr}  sync_count={p.sync_count}/{result.state.max_pr_sync}{flag}  "
                f"ws={p.last_workspace_id or '-'}"
            )
    else:
        lines.append("  (none)")
    if result.recent_audit:
        lines.append(f"Recent audit ({len(result.recent_audit)}):")
        for line in result.recent_audit:
            lines.append(f"  {line}")
    return "\n".join(lines)


def format_auto_check(result: AutoCheckResult, mode: OutputMode) -> str:
    """Render `auto check` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "allowed" if result.allowed else "blocked",
                result.workspace_id,
                str(result.consecutive),
                str(result.max_consecutive),
                result.pr_number or "-",
                str(result.pr_sync_count),
                str(result.max_pr_sync),
                result.reason,
            )
        )
    verdict = "ALLOWED" if result.allowed else f"BLOCKED ({result.reason})"
    pr_part = (
        f", pr=#{result.pr_number} sync={result.pr_sync_count}/{result.max_pr_sync}"
        if result.pr_number
        else ""
    )
    return (
        f"{verdict}: {result.workspace_id} "
        f"consecutive={result.consecutive}/{result.max_consecutive}{pr_part}"
    )


def format_auto_record(result: AutoRecordResult, mode: OutputMode) -> str:
    """Render `auto record` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.workspace_id,
                result.action,
                str(result.consecutive),
                str(result.max_consecutive),
                result.pr_number or "-",
                str(result.pr_sync_count) if result.pr_sync_count is not None else "-",
            )
        )
    pr_part = (
        f", pr=#{result.pr_number} ({result.pr_sync_count}/{result.max_pr_sync})"
        if result.pr_number is not None
        else ""
    )
    return (
        f"Recorded {result.action} for {result.workspace_id} "
        f"(consecutive={result.consecutive}/{result.max_consecutive}{pr_part})"
        f" -> {result.audit_path}"
    )


def format_auto_reset(result: AutoResetResult, mode: OutputMode) -> str:
    """Render `auto reset` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "all" if result.reset_all else (result.workspace_id or result.pr_number or "-"),
                ",".join(result.spaces_reset) or "-",
                ",".join(result.prs_reset) or "-",
            )
        )
    target = "all" if result.reset_all else (result.workspace_id or f"#{result.pr_number}")
    return (
        f"Reset auto circuit-breaker state ({target}): "
        f"spaces={list(result.spaces_reset)}, prs={list(result.prs_reset)}"
    )
