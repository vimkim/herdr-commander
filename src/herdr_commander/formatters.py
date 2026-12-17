"""Output mode resolution and human, plain, and JSON formatters."""

from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .auto_store import format_epoch_hm
from .models import (
    EXIT_USAGE,
    SCHEMA_VERSION,
    AutoCheckResult,
    AutoConfigInspectResult,
    AutoDecideResult,
    AutoDoctorResult,
    AutoModeConfig,
    AutoRecordResult,
    AutoReportResult,
    AutoResetResult,
    AutoServeResult,
    AutoStatusResult,
    AutoToggleResult,
    CallerContext,
    CheckBriefItem,
    CheckResult,
    CliError,
    CommanderActionResult,
    DecisionRecord,
    DigestCommitResult,
    DigestResult,
    EnsureResult,
    FindResult,
    FocusResult,
    JumpListResult,
    PaneCloseResult,
    PaneInfo,
    PaneSpawnResult,
    PaneWaitResult,
    PeekResult,
    RotateResult,
    SelfContextResult,
    SendResult,
    SpaceBindingRecord,
    SpaceSnapshot,
    TabCloseResult,
    TabSpawnResult,
    TabWaitResult,
    WaitResult,
    WhoamiResult,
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
    "cwd",
    "focused",
    "is_self",
    "deleted_hint",
    "web_url",
)

DEFAULT_PLAIN_FIELDS: tuple[str, ...] = (
    "number",
    "workspace_id",
    "attention",
    "agent_kind",
    "sub_tabs",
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
        "cwd": pane.cwd if pane and pane.cwd else "-",
        "focused": "true" if space.focused else "false",
        "is_self": "true" if space.is_self else "false",
        "deleted_hint": "true" if space.deleted_hint else "false",
        "web_url": space.web_url or "-",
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
    header_parts = [
        f"{'#':>2}",
        f"{'WS':<5}",
        f"{'ATTN':<8}",
        f"{'AGENT':<9}",
        f"{'SUBTABS':<14}",
        f"{'WORKSPACE':<24}",
        "CWD",
    ]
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
            f"{label_str:<24}",
            cwd_str,
        ]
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
    header_parts = [
        f"{'WS':<5}",
        f"{'MATCH':<7}",
        f"{'ATTN':<8}",
        f"{'AGENT':<9}",
        f"{'TAB':<7}",
        f"{'PANE':<7}",
        f"{'LABEL':<22}",
        f"{'CWD':<28}",
        "REASONS",
    ]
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
            f"{label_str:<22}",
            f"{cwd_str:<28}",
            ",".join(match.match_reasons),
        ]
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
    source_label = (
        result.effective_source
        if result.effective_source and result.effective_source != result.source
        else result.source
    )
    if result.scrolled_hint:
        source_label = f"{source_label} ({result.scrolled_hint})"
    header = (
        f"[{result.workspace_id} {result.label} | {result.pane_id} "
        f"| {result.agent_kind or 'shell'}:{result.agent_status} | {source_label}]"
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
        cwd_str = _shorten_path(pane.cwd) if pane else "-"
        reason_suffix = f"  [{entry.change_reason}]" if entry.change_reason else ""
        lines.append("")
        lines.append(
            f"{space.workspace_id:<5}  {attn_text}  {agent_str:<9}  "
            f"{_sub_tab_badge(space):<14}  {space.label:<24}  {cwd_str}"
            f"{reason_suffix}"
        )
        for peek in entry.peeks:
            source_suffix = ""
            if peek.effective_source:
                hint = f" ({peek.scrolled_hint})" if peek.scrolled_hint else ""
                source_suffix = f" | {peek.effective_source}{hint}"
            if peek.is_primary:
                kind = peek.agent_kind or "shell"
                peek_label = f"[primary {peek.pane_id} | {kind}:{peek.agent_status}{source_suffix}]"
            else:
                peek_label = (
                    f"[blocked sub-tab {peek.tab_label} ({peek.tab_id}/{peek.pane_id})"
                    f"{source_suffix}]"
                )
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
        thresh_bits: list[str] = []
        if result.self_context.get("rotate_ctx") is not None:
            thresh_bits.append(f"{result.self_context.get('rotate_ctx')}%")
        if result.self_context.get("rotate_tokens") is not None:
            thresh_bits.append(f"{result.self_context.get('rotate_tokens')} tok")
        thresh_label = ", ".join(thresh_bits) if thresh_bits else "-"
        if result.self_context.get("parsed"):
            rot = "YES" if result.self_context.get("should_rotate") else "no"
            lines.append(
                f"Self context: {result.self_context.get('ctx_percent')}% "
                f"(rotate={rot}, threshold={thresh_label})"
            )
        else:
            lines.append(f"Self context: unparsed (threshold={thresh_label})")
        if result.self_context.get("warning"):
            lines.append(f"Warning: {result.self_context.get('warning')}")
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
        msg = (
            f"Self context ({result.workspace_id}, {result.pane_id}, "
            f"{result.agent_kind or 'shell'}): statusline not detected in {result.source}."
        )
        if result.warning:
            msg += f" Warning: {result.warning}"
        return msg
    parts = [f"ctx {result.ctx_percent}%"]
    if result.tokens_display:
        parts.append(result.tokens_display)
    if result.model_display:
        parts.append(result.model_display)
    if result.should_rotate is not None:
        thresh_bits: list[str] = []
        if result.rotate_ctx is not None:
            thresh_bits.append(f"{result.rotate_ctx}%")
        if result.rotate_tokens is not None:
            thresh_bits.append(f"{result.rotate_tokens} tok")
        thresh_label = ", ".join(thresh_bits) if thresh_bits else "-"
        parts.append(f"rotate={'YES' if result.should_rotate else 'no'} (threshold={thresh_label})")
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


def render_check_counts(active: int, idle: int) -> str:
    """Return the zero-token `hcmd check` no-change line."""
    return f"변경 없음 — 활성 {active}개, 유휴 {idle}개"


def _check_item_lines(item: CheckBriefItem) -> list[str]:
    name = f"{item.label} / {item.tab_label}" if item.tab_label else item.label
    safe = name.replace("[", "(").replace("]", ")")
    link = f"[{safe}](<{item.web_url}>)" if item.web_url else f"[{safe}]"
    bullet = f"{item.index}." if item.index > 0 else "-"
    line = f"{bullet} {link} ({item.workspace_id})"
    if item.summary:
        line += f" {item.summary}"
    if item.recommendation:
        tag = {"decision": "추천", "default": "기본값"}.get(item.section, "다음")
        line += f" -> {tag}: {item.recommendation}"
    lines = [line]
    if item.reply_prompt and item.section != "status":
        reply = " ".join(item.reply_prompt.split())
        if item.blocked:
            where = f"`hcmd focus {item.index}`" if item.index > 0 else "pane"
            lines.append(f"   - 선택: `{reply}` (승인 메뉴 — {where}에서 직접 응답)")
        else:
            lines.append(f"   - 회신: `{reply}`")
    return lines


def render_check_brief(result: CheckResult) -> str:
    """Render the Korean decision-first `hcmd check` markdown brief."""
    counts_line = render_check_counts(result.active_count, result.idle_count)
    if result.status == "no_change":
        return counts_line

    out: list[str] = []
    if result.status == "dry_run":
        out.append(
            f"[dry-run] LLM 미호출 — launcher={result.launcher or '-'}, "
            f"model={result.model or 'default'}, prompt {result.prompt_chars or 0}자 "
            "(아래는 Python fallback 브리프)"
        )
        out.append("")

    headings = (
        ("decision", "### 1. 사용자 결정 필요", "결정 필요 항목 없음"),
        ("default", "### 2. 자동 처리 / 기본값", "없음"),
        ("status", "### 3. Space 현황 요약", None),
    )
    for section, heading, empty in headings:
        out.append(heading)
        section_items = result.section_items(section)
        for item in section_items:
            out.extend(_check_item_lines(item))
        if not section_items and empty is not None:
            out.append(f"- {empty}")
        if section == "status":
            if result.closed_workspaces:
                closed = ", ".join(
                    f"{c.get('workspace_id', '')} ({c.get('label', '')})"
                    for c in result.closed_workspaces
                )
                out.append(f"- 닫힘: {closed}")
            tail = f"- 활성 {result.active_count}개, 유휴 {result.idle_count}개"
            out.append(tail + (f" — {result.overview}" if result.overview else ""))
        out.append("")
    return "\n".join(out).rstrip()


def format_check(result: CheckResult, mode: OutputMode, *, warnings: Sequence[str] = ()) -> str:
    """Render `hcmd check` output in json, plain, or human (markdown brief) format."""
    if mode.fmt == "json":
        payload = result.to_dict()
        payload["brief"] = render_check_brief(result)
        if warnings:
            payload["warnings"] = list(warnings)
        return format_json_success(payload)
    if mode.fmt == "plain":
        if result.status == "no_change":
            return "\t".join(
                ("no_change", "-", "-", str(result.active_count), str(result.idle_count))
            )
        rows = [
            "\t".join(
                (
                    item.section,
                    str(item.index),
                    item.workspace_id,
                    item.label + (f" / {item.tab_label}" if item.tab_label else ""),
                    item.summary or "-",
                    item.recommendation or "-",
                    " ".join(item.reply_prompt.split()) or "-",
                    item.web_url or "-",
                )
            )
            for item in result.items
        ]
        return "\n".join(rows)
    return render_check_brief(result)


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

    eff_mode = result.effective_mode()
    decide_on = result.config is not None and result.config.auto_decide_enabled
    decide_flag = "ON" if decide_on else "OFF"
    daemon_running = result.daemon is not None and result.daemon.running
    daemon_flag = "RUNNING" if daemon_running else "STOPPED"
    lines = [
        f"Auto-decide (LLM): {decide_flag} | Watcher daemon: {daemon_flag} | Mode: {eff_mode}",
        f"Lifecycle: {result.lifecycle_note()}",
        f"Auto state ({result.db_path or result.state_path}): "
        f"space_cap={result.state.max_consecutive}, pr_sync_cap={result.state.max_pr_sync}",
    ]
    if result.config is not None:
        cfg = result.config
        eff_launcher = result.decider_launcher or cfg.decide_launcher or "auto"
        eff_model = (
            result.effective_decide_model
            if result.effective_decide_model is not None
            else (cfg.decide_model if result.decider_launcher is None else None)
        )
        lines.append(
            f"Auto mode: enabled={cfg.enabled}, decide={cfg.auto_decide_enabled}, "
            f"interval={cfg.report_interval_seconds}s, "
            f"decide_interval={cfg.decide_interval_seconds}s, "
            f"decide_launcher={eff_launcher}"
            + (f" ({result.decider_launcher_source})" if result.decider_launcher_source else "")
            + f", decide_model={eff_model or 'default'}, cooldown={cfg.user_cooldown_seconds}s, "
            f"max_auto_accept={cfg.max_consecutive_auto_accept}, notify={cfg.notify_enabled}, "
            f"wake_policy={cfg.wake_policy}"
            + (f", rotate_launcher={result.rotate_launcher}" if result.rotate_launcher else "")
            + (f", rotate_model={cfg.rotate_model}" if cfg.rotate_model else "")
            + (f", rotate_effort={cfg.rotate_effort}" if cfg.rotate_effort else "")
        )
    if result.config_path is not None:
        lines.append(f"Config: {result.config_path}")
    if result.daemon is not None:
        d = result.daemon
        herdr_str = "-" if d.herdr_connected is None else ("up" if d.herdr_connected else "down")
        lines.append(
            f"Daemon: {'running' if d.running else 'stopped'}"
            + (f" (pid={d.pid})" if d.pid else "")
            + f", wal={d.journal_mode}, herdr={herdr_str}, "
            + f"last_report={format_epoch_hm(d.last_report_at)}, "
            + f"last_decide={format_epoch_hm(d.last_decide_at)}"
        )
    lines.append(f"Open decisions ({len(result.open_decisions)}):")
    if result.open_decisions:
        for dec in result.open_decisions:
            loc = dec.label or dec.workspace_id or "-"
            lines.append(f"  #{dec.id} [{dec.category}] ({loc}) {dec.summary}")
    else:
        lines.append("  (none)")
    lines.append(f"Spaces ({len(spaces)}):")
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


def format_auto_config(config: AutoModeConfig, mode: OutputMode) -> str:
    """Render `auto enable` / `auto disable` configuration result."""
    if mode.fmt == "json":
        return format_json_success(config.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "enabled" if config.enabled else "disabled",
                "decide:on" if config.auto_decide_enabled else "decide:off",
                str(config.report_interval_seconds),
                str(config.decide_interval_seconds),
                config.decide_model,
                str(config.user_cooldown_seconds),
                str(config.max_consecutive_auto_accept),
                "notify:on" if config.notify_enabled else "notify:off",
                config.wake_policy,
                config.rotate_model or "-",
                config.rotate_effort or "-",
            )
        )
    parts = [
        f"Auto mode {'enabled' if config.enabled else 'disabled'}",
        f"decide={'on' if config.auto_decide_enabled else 'off'}",
        f"interval={config.report_interval_seconds}s",
        f"decide_interval={config.decide_interval_seconds}s",
        f"decide_model={config.decide_model}",
        f"cooldown={config.user_cooldown_seconds}s",
        f"max_auto_accept={config.max_consecutive_auto_accept}",
        f"notify={'on' if config.notify_enabled else 'off'}",
        f"wake_policy={config.wake_policy}",
    ]
    if config.rotate_model:
        parts.append(f"rotate_model={config.rotate_model}")
    if config.rotate_effort:
        parts.append(f"rotate_effort={config.rotate_effort}")
    if config.auto_config_summary:
        parts.append(f"policy={config.auto_config_summary}")
    return ", ".join(parts)


def format_auto_toggle(result: AutoToggleResult, mode: OutputMode) -> str:
    """Render `hcmd auto on/off` (`hcmd-auto on/off`) output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    cfg = result.config
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.action,
                result.mode,
                "decide:on" if cfg.auto_decide_enabled else "decide:off",
                "daemon:running" if result.daemon.running else "daemon:stopped",
                result.daemon_action,
                str(cfg.decide_interval_seconds),
            )
        )
    decide_label = "ON" if cfg.auto_decide_enabled else "OFF"
    daemon_label = "RUNNING" if result.daemon.running else "STOPPED"
    pid_part = f" pid={result.daemon.pid}" if result.daemon.pid else ""
    detail_part = f" ({result.daemon_detail})" if result.daemon_detail else ""
    lines = [
        (
            f"hcmd-auto {result.action.upper()} [{result.mode}]: "
            f"Auto-decide (LLM)={decide_label}, "
            f"Watcher daemon={daemon_label}{pid_part} ({result.daemon_action}{detail_part})"
        ),
        (
            f"Config: interval={cfg.decide_interval_seconds}s, "
            f"cooldown={cfg.user_cooldown_seconds}s, "
            + (f"decide_launcher={cfg.decide_launcher}, " if cfg.decide_launcher else "")
            + f"decide_model={cfg.decide_model or 'default'}, "
            f"max_auto_accept={cfg.max_consecutive_auto_accept}, "
            f"notify={'on' if cfg.notify_enabled else 'off'}"
        ),
        f"Lifecycle: {result.lifecycle_note}",
    ]
    return "\n".join(lines)


def format_auto_decision(
    decisions: Sequence[DecisionRecord],
    mode: OutputMode,
    *,
    action: str = "added",
) -> str:
    """Render one or more added/resolved decisions."""
    if mode.fmt == "json":
        if len(decisions) == 1 and action == "added":
            return format_json_success({"action": action, "decision": decisions[0].to_dict()})
        return format_json_success(
            {
                "action": action,
                "count": len(decisions),
                "decisions": [d.to_dict() for d in decisions],
            }
        )
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join(
                (
                    str(d.id),
                    d.status,
                    d.category,
                    d.workspace_id or "-",
                    d.label or d.pr_number or "-",
                    d.summary,
                )
            )
            for d in decisions
        )
    if not decisions:
        return "No matching open decisions updated."
    lines = [f"Decision(s) {action} ({len(decisions)}):"]
    for d in decisions:
        loc = d.workspace_id or d.label or "-"
        note = f" ({d.resolution_note})" if d.resolution_note else ""
        lines.append(f"  #{d.id} [{d.status}/{d.category}] ({loc}) {d.summary}{note}")
    return "\n".join(lines)


def format_auto_decision_list(decisions: Sequence[DecisionRecord], mode: OutputMode) -> str:
    """Render `auto decision list` output."""
    if mode.fmt == "json":
        return format_json_success(
            {
                "count": len(decisions),
                "decisions": [d.to_dict() for d in decisions],
            }
        )
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join(
                (
                    str(d.id),
                    d.status,
                    d.category,
                    d.workspace_id or "-",
                    d.pr_number or d.label or "-",
                    d.summary,
                )
            )
            for d in decisions
        )
    if not decisions:
        return "Pending Decisions (0): none."
    lines = [f"Pending Decisions ({len(decisions)}):"]
    for d in decisions:
        loc_parts = [p for p in (d.workspace_id, d.label) if p]
        if d.pr_number:
            loc_parts.append(f"PR#{d.pr_number}")
        loc = " / ".join(loc_parts) if loc_parts else "-"
        rec = f" | rec: {d.recommendation}" if d.recommendation else ""
        lines.append(
            f"  #{d.id} [{d.status}/{d.category}] {loc} | since {format_epoch_hm(d.created_at)}: "
            f"{d.summary}{rec}"
        )
    return "\n".join(lines)


def format_auto_report(result: AutoReportResult, mode: OutputMode) -> str:
    """Render periodic zero-token summary report with sticky pending decisions."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        rows: list[str] = []
        for d in result.open_decisions:
            rows.append(
                "\t".join(
                    (
                        "decision",
                        str(d.id),
                        d.category,
                        d.workspace_id or "-",
                        d.label or "-",
                        d.summary,
                    )
                )
            )
        for sp in result.spaces:
            rows.append(
                "\t".join(
                    (
                        "space",
                        sp.workspace_id or "-",
                        sp.attention or "unknown",
                        sp.label or "-",
                        sp.pr_number or "-",
                        "subtabs_blocked" if sp.subtabs_blocked else "-",
                    )
                )
            )
        for ev in result.recent_events:
            rows.append(
                "\t".join(
                    (
                        "event",
                        format_epoch_hm(ev.ts),
                        ev.event_type,
                        ev.workspace_id or "-",
                        ev.summary,
                    )
                )
            )
        return "\n".join(rows)

    herdr_str = (
        "connected"
        if result.daemon.herdr_connected is True
        else ("offline" if result.daemon.herdr_connected is False else "unknown")
    )
    daemon_str = f"running (pid={result.daemon.pid})" if result.daemon.running else "stopped"
    lines: list[str] = [
        f"# Herdr Auto Report ({format_epoch_hm(result.generated_at)})",
        f"Daemon: {daemon_str} | WAL: {result.daemon.journal_mode} | Herdr: {herdr_str} | "
        f"Window: {format_epoch_hm(result.window_start)}..{format_epoch_hm(result.generated_at)} "
        f"(interval={result.interval_seconds}s)",
        "",
        f"## Pending Decisions ({len(result.open_decisions)}) [sticky until resolved]",
    ]
    if result.open_decisions:
        for d in result.open_decisions:
            loc_parts = [p for p in (d.workspace_id, d.label) if p]
            if d.pr_number:
                loc_parts.append(f"PR#{d.pr_number}")
            loc = " / ".join(loc_parts) if loc_parts else "-"
            lines.append(f"- [#{d.id} | {d.category} | {loc}] {d.summary}")
            if d.recommendation:
                lines.append(f"  recommendation: {d.recommendation}")
            if d.detail:
                first_line = d.detail.strip().splitlines()[-1][:140]
                lines.append(f"  detail: {first_line}")
        lines.append('  -> Resolve with: `hcmd auto decision resolve <id> --note "..."`')
    else:
        lines.append("- (none)")

    live_spaces = [sp for sp in result.spaces if sp.workspace_id is not None]
    lines.extend(["", f"## Spaces ({len(live_spaces)}) | counts={result.counts}"])
    if live_spaces:
        for sp in live_spaces:
            tags: list[str] = []
            if sp.pr_number:
                tags.append(f"PR#{sp.pr_number}")
            if sp.subtabs_working:
                tags.append("subtabs:working")
            if sp.subtabs_blocked:
                tags.append("subtabs:blocked")
            if sp.paused:
                tags.append(f"paused:{sp.pause_reason or 'yes'}")
            tag_str = f" ({', '.join(tags)})" if tags else ""
            lines.append(
                f"- {sp.workspace_id} [{sp.attention or 'unknown'}] {sp.label or '-'}{tag_str}"
            )
    else:
        lines.append("- (no live spaces recorded)")

    lines.extend(["", f"## Recent Activity ({len(result.recent_events)})"])
    if result.recent_events:
        for ev in result.recent_events[-15:]:
            ws = ev.workspace_id or "-"
            lines.append(f"- {format_epoch_hm(ev.ts)} [{ws}] {ev.summary}")
    else:
        lines.append("- (no new activity in window)")

    tripped_ws = [w for w, s in result.circuit_breaker.spaces_map().items() if s.tripped]
    tripped_pr = [p for p, pr in result.circuit_breaker.prs_map().items() if pr.tripped]
    if tripped_ws or tripped_pr:
        lines.extend(
            [
                "",
                "## Circuit Breaker Alerts",
                f"- tripped spaces={tripped_ws}, prs={tripped_pr}",
            ]
        )
    return "\n".join(lines)


def format_auto_decide(result: AutoDecideResult, mode: OutputMode) -> str:
    """Render `hcmd auto decide` result in json, plain, or human format."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        rows = [
            "\t".join(
                (
                    "decision",
                    d.workspace_id,
                    d.action,
                    d.outcome,
                    d.enforced_override or "-",
                    d.summary,
                )
            )
            for d in result.decisions
        ]
        for s in result.skipped:
            rows.append(
                "\t".join(
                    (
                        "skip",
                        s.workspace_id,
                        s.reason,
                        s.detail or "-",
                        "-",
                        s.label,
                    )
                )
            )
        return "\n".join(rows)

    prefix = "[dry-run] " if result.dry_run else ""
    lines = [
        f"{prefix}Auto-Decider @ {format_epoch_hm(result.triggered_at)} "
        f"(launcher={result.launcher}, model={result.model or 'default'}, "
        f"live={result.total_live_spaces}, "
        f"candidates={result.candidate_count}, llm_called={result.llm_called})"
    ]
    if result.batch_path:
        lines.append(f"Batch: {result.batch_path}")
    if result.decisions:
        lines.append(f"Decisions ({len(result.decisions)}):")
        for d in result.decisions:
            ov = f" [override={d.enforced_override}]" if d.enforced_override else ""
            lines.append(
                f"  {d.workspace_id} ({d.label}): {d.action} [{d.outcome}]{ov} — {d.summary}"
            )
            if d.reply_prompt:
                lines.append(f"    reply: {d.reply_prompt}")
            if d.question:
                lines.append(f"    question: {d.question}")
    else:
        lines.append("Decisions (0): no eligible candidates (0 LLM calls).")
    if result.skipped:
        lines.append(f"Skipped ({len(result.skipped)}):")
        for s in result.skipped:
            det = f" ({s.detail})" if s.detail else ""
            lines.append(f"  {s.workspace_id} ({s.label}): {s.reason}{det}")
    return "\n".join(lines)


def format_space_pause(
    binding: SpaceBindingRecord,
    mode: OutputMode,
    *,
    action: str,
) -> str:
    """Render `hcmd auto pause` / `hcmd auto resume` result."""
    if mode.fmt == "json":
        return format_json_success({"action": action, "space": binding.to_dict()})
    if mode.fmt == "plain":
        return "\t".join(
            (
                action,
                binding.workspace_id or "-",
                binding.binding_key,
                "paused" if binding.paused else "active",
                binding.pause_reason or "-",
                binding.label or "-",
            )
        )
    state_label = f"paused ({binding.pause_reason})" if binding.paused else "active"
    return (
        f"Space {binding.workspace_id or binding.binding_key} "
        f"({binding.label or '-'}) -> {state_label}"
    )


def format_auto_doctor(result: AutoDoctorResult, mode: OutputMode) -> str:
    """Render `auto doctor` prerequisite & WAL health checks."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join(
                (
                    chk.name,
                    "ok" if chk.ok else "fail",
                    "required" if chk.required else "advisory",
                    chk.detail,
                )
            )
            for chk in result.checks
        )
    verdict = "OK" if result.ok else "FAILED"
    lines = [
        f"Auto Doctor: {verdict} (db={result.db_path}, socket={result.socket_path})",
    ]
    for chk in result.checks:
        tag = "OK" if chk.ok else ("FAIL" if chk.required else "WARN")
        lines.append(f"  [{tag}] {chk.name}: {chk.detail}")
        if not chk.ok and chk.remedy:
            lines.append(f"         remedy: {chk.remedy}")
    return "\n".join(lines)


def format_auto_config_inspect(result: AutoConfigInspectResult, mode: OutputMode) -> str:
    """Render `hcmd auto config show` / `hcmd auto config init` output."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        rows = [
            "\t".join(
                (
                    "effective",
                    result.effective_decider_launcher,
                    result.effective_decider_source,
                    result.effective_decider_model or "-",
                    result.rotate_launcher,
                    result.config_path,
                )
            )
        ]
        for entry in result.launchers:
            rows.append(
                "\t".join(
                    (
                        "launcher",
                        str(entry.get("name") or "-"),
                        str(entry.get("protocol") or "-"),
                        str(entry.get("executable") or "-"),
                        "available" if entry.get("available") else "missing",
                        str(entry.get("executable_path") or "-"),
                    )
                )
            )
        return "\n".join(rows)

    state_tag = "created" if result.created else ("loaded" if result.exists else "defaults")
    lines = [
        f"Commander Config ({state_tag}): {result.config_path}",
        (
            f"Decider: launcher={result.effective_decider_launcher} "
            f"(source={result.effective_decider_source}), "
            f"model={result.effective_decider_model or 'default'}, "
            f"effort={result.effective_decider_effort or 'default'}, "
            f"timeout={result.decider_timeout_seconds}s"
        ),
        (
            f"Rotate: launcher={result.rotate_launcher}, "
            f"model={result.rotate_model or 'default'}, "
            f"effort={result.rotate_effort or 'default'}"
        ),
        f"Registered Script-Mode Launchers ({len(result.launchers)}):",
    ]
    for entry in result.launchers:
        avail = entry.get("executable_path") if entry.get("available") else "missing"
        tag = "built-in" if entry.get("builtin") else "custom"
        dmodel = f", default_model={entry['default_model']}" if entry.get("default_model") else ""
        lines.append(
            f"  - {entry['name']} [{tag}, {entry['protocol']}] -> {entry['executable']} "
            f"({avail}{dmodel})"
        )
    return "\n".join(lines)


def format_auto_serve(result: AutoServeResult, mode: OutputMode) -> str:
    """Render `hcmd auto serve` monitoring companion output in json, plain, or human format."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    ctx = result.self_context or {}
    should_rotate = bool(ctx.get("should_rotate")) if isinstance(ctx, Mapping) else False
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.reason,
                result.effective_mode,
                "daemon:running" if result.daemon_running else "daemon:stopped",
                result.decider_launcher,
                str(len(result.report.open_decisions)),
                str(len(result.new_decisions)),
                "rotate:yes" if should_rotate else "rotate:no",
            )
        )

    daemon_flag = "RUNNING" if result.daemon_running else "STOPPED"
    pid_part = f" pid={result.daemon.pid}" if result.daemon.pid else ""
    lines = [
        f"Auto Serve [{result.reason}] waited={result.waited_seconds:.1f}s/"
        f"{result.interval_seconds}s | Mode={result.effective_mode} | "
        f"Daemon={daemon_flag}{pid_part}",
        f"Decider: launcher={result.decider_launcher} ({result.decider_launcher_source}), "
        f"model={result.effective_decide_model or 'default'}, "
        f"last_report={format_epoch_hm(result.daemon.last_report_at)}, "
        f"last_decide={format_epoch_hm(result.daemon.last_decide_at)}",
        f"Spaces: counts={result.report.counts} | "
        f"Open decisions={len(result.report.open_decisions)} (new={len(result.new_decisions)})",
    ]
    if result.new_decisions:
        lines.append(f"New Decisions ({len(result.new_decisions)}):")
        for d in result.new_decisions:
            loc = d.label or d.workspace_id or d.ticket or "-"
            lines.append(f"  - [#{d.id} | {d.category} | {loc}] {d.summary}")
            if d.recommendation:
                lines.append(f"    recommendation: {d.recommendation}")
    elif result.report.open_decisions:
        lines.append(f"Open Decisions ({len(result.report.open_decisions)}):")
        for d in result.report.open_decisions[:5]:
            loc = d.label or d.workspace_id or d.ticket or "-"
            lines.append(f"  - [#{d.id} | {d.category} | {loc}] {d.summary}")
    if result.report.recent_events:
        lines.append(f"Recent Activity ({len(result.report.recent_events)}):")
        for ev in result.report.recent_events[-10:]:
            ws = ev.workspace_id or "-"
            lines.append(f"  - {format_epoch_hm(ev.ts)} [{ws}] {ev.summary}")
    if result.latest_report_path:
        lines.append(f"Latest report: {result.latest_report_path}")
    if isinstance(ctx, Mapping) and ctx.get("parsed"):
        rot = "YES" if should_rotate else "no"
        lines.append(
            f"Self context: {ctx.get('ctx_percent')}% "
            f"(rotate_ctx={ctx.get('rotate_ctx')}%, should_rotate={rot})"
        )
    elif isinstance(ctx, Mapping) and ctx.get("warning"):
        lines.append(f"Warning: {ctx['warning']}")
    return "\n".join(lines)


def render_session_start_context(result: WhoamiResult) -> str:
    """Render concise 4-line Herdr identity & role block for SessionStart injection."""
    if not result.in_herdr:
        return ""
    ws_label = result.workspace_label or result.workspace_id or "-"
    ws_id = result.workspace_id or "-"
    tab_idx = "?" if result.tab_index is None else str(result.tab_index)
    tab_label = result.tab_label or result.tab_id or "-"
    tab_id = result.tab_id or "-"
    pane_idx = "?" if result.pane_index is None else str(result.pane_index)
    pane_id = result.pane_id or "-"

    if result.role == "commander":
        role_suffix = " (registered Herdr Commander)"
    elif result.role == "commander_tab":
        role_suffix = f" (sub-tab inside Commander Space {ws_label} ({ws_id}))"
    elif result.commander_live and result.active_commander is not None:
        cmd = result.active_commander
        cmd_label = cmd.label or cmd.workspace_id
        role_suffix = f" | Active Commander: {cmd_label} ({cmd.workspace_id})"
    else:
        role_suffix = " | Standalone (no active Commander registered)"

    lines = [
        "[Herdr Identity]",
        (
            f"Location: {ws_label} ({ws_id}), "
            f"tab[{tab_idx}] {tab_label} ({tab_id}), "
            f"pane[{pane_idx}] ({pane_id})"
        ),
        f"Role: {result.role}{role_suffix}",
        f"Rules: {result.rules_summary}",
    ]
    return "\n".join(lines)


def format_session_start_hook(result: WhoamiResult, fmt: str) -> str:
    """Render `hcmd hook session-start` payload for `claude`, `codex`, `agy`, or `text`."""
    text = render_session_start_context(result)
    if fmt in {"claude", "codex"}:
        return json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": text,
                }
            },
            ensure_ascii=False,
        )
    if fmt == "agy":
        if not text:
            return "{}"
        return json.dumps(
            {"injectSteps": [{"systemMessage": {"systemMessage": text}}]},
            ensure_ascii=False,
        )
    if fmt == "text":
        return text
    raise CliError(
        "INVALID_FORMAT",
        f"Unsupported hook format {fmt!r}.",
        "Choose one of: claude, codex, agy, text.",
        exit_code=EXIT_USAGE,
    )


def format_whoami(result: WhoamiResult, mode: OutputMode) -> str:
    """Render `hcmd whoami` output in json, plain, or human format."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    cmd_ws = (
        result.active_commander.workspace_id
        if result.commander_live and result.active_commander is not None
        else "-"
    )
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.role,
                result.workspace_id or "-",
                result.workspace_label or "-",
                result.tab_id or "-",
                result.tab_label or "-",
                result.pane_id or "-",
                cmd_ws,
            )
        )
    if not result.in_herdr:
        if result.commander_live and result.active_commander is not None:
            cmd = result.active_commander
            return (
                f"Role: outside_herdr | Active Commander: {cmd.label or cmd.workspace_id} "
                f"({cmd.workspace_id}, pane {cmd.pane_id})"
            )
        return "Role: outside_herdr"

    lines = [
        render_session_start_context(result),
    ]
    if result.cwd:
        lines.append(f"Cwd: {result.cwd}")
    if result.agent_kind:
        agent_part = (
            f"{result.agent_kind} ({result.agent_name})" if result.agent_name else result.agent_kind
        )
        lines.append(f"Agent: {agent_part}")
    return "\n".join(lines)


def format_commander_action(result: CommanderActionResult, mode: OutputMode) -> str:
    """Render `hcmd commander claim|status|release` output in json, plain, or human format."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    cmd = result.commander
    if mode.fmt == "plain":
        return "\t".join(
            (
                result.action,
                "active" if result.active else "none",
                "live" if result.live else "dead",
                cmd.workspace_id if cmd else "-",
                cmd.pane_id if cmd else "-",
                cmd.label if cmd and cmd.label else "-",
            )
        )
    if cmd is None:
        if result.action == "release":
            if result.previous is not None:
                prev_label = result.previous.label or result.previous.workspace_id
                return (
                    f"Commander released (was {prev_label} "
                    f"[{result.previous.workspace_id}, pane {result.previous.pane_id}])."
                )
            return "No active Commander registered."
        return f"Commander: none registered ({result.state_path})"
    status_label = "live" if result.live else "stale/not-in-snapshot"
    label = cmd.label or cmd.workspace_id
    return (
        f"Commander ({result.action}, {status_label}): {label} "
        f"({cmd.workspace_id}, tab {cmd.tab_id or '-'}, pane {cmd.pane_id})"
    )


def format_focus(result: FocusResult, mode: OutputMode) -> str:
    """Render `focus` / `jump` result in json, plain, or human format."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\t".join(
            (
                "dry-run" if result.dry_run else "focused",
                result.workspace_id,
                result.tab_id or "-",
                result.pane_id,
                result.label,
                result.web_url or "-",
            )
        )
    prefix = "[dry-run] " if result.dry_run else ""
    tab_part = f", {result.tab_label}" if result.tab_label else ""
    url_part = f" [{result.web_url}]" if result.web_url else ""
    return (
        f"{prefix}Focused {result.label} ({result.workspace_id}, {result.pane_id}{tab_part})"
        f"{url_part}"
    )


def format_jump_list(result: JumpListResult, mode: OutputMode) -> str:
    """Render `jump --list` targets in json, plain, or human format."""
    if mode.fmt == "json":
        return format_json_success(result.to_dict())
    if mode.fmt == "plain":
        return "\n".join(
            "\t".join(
                (
                    str(t.index),
                    t.workspace_id,
                    t.pane_id,
                    t.attention,
                    t.agent_kind or "shell",
                    t.change_reason or "-",
                    t.label,
                    t.web_url or "-",
                )
            )
            for t in result.targets
        )
    if not result.targets:
        prev_note = (
            f" (previous pane: {result.previous_pane_id})" if result.previous_pane_id else ""
        )
        return f"No jump targets available{prev_note}."

    header_src = "recent digest" if result.source == "recent_digest" else "all workspaces"
    lines = [f"Jump targets ({header_src}, {len(result.targets)}):"]
    for t in result.targets:
        attn = _colorize(f"{t.attention:<8}", t.attention, mode)
        agent = t.agent_kind or "shell"
        tab_suffix = f" / {t.tab_label}" if not t.is_primary and t.tab_label else ""
        reason_suffix = f"  [{t.change_reason}]" if t.change_reason else ""
        lines.append(
            f"  [{t.index}]  {attn}  {t.pane_id:<9}  {agent:<7}  "
            f"{t.label}{tab_suffix}{reason_suffix}"
        )
        if t.web_url:
            lines.append(f"       {t.web_url}")
    if result.previous_pane_id:
        lines.append(f"Previous pane: {result.previous_pane_id}")
    return "\n".join(lines)


def fit_terminal_width(text: str, width: int) -> str:
    """Truncate text to terminal column width accounting for East Asian wide characters."""
    if width <= 0:
        return ""
    widths = [
        0
        if unicodedata.combining(ch)
        else (2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1)
        for ch in text
    ]
    if sum(widths) <= width:
        return text
    if width == 1:
        return "…"
    used = 0
    for idx, col in enumerate(widths):
        if used + col > width - 1:
            return text[:idx] + "…"
        used += col
    return text
