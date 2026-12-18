"""Pure planning for `hcmd check`: zero-token pre-filter, peek enrichment, and 1-shot LLM brief.

`hcmd check` turns a `digest --since-last --compact` delta into a short Korean decision-first
brief. Python does everything deterministic (filtering, numbering in `digest` jump order, links,
workspace IDs, fallback coverage); the toolless 1-shot LLM only classifies each numbered target
and writes the one-line summary, recommendation, and reply text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .models import (
    CHECK_SECTIONS,
    CheckBriefItem,
    CliError,
    DecisionRecord,
    DigestResult,
    JumpTarget,
)
from .orchestrate import (
    ReadPaneFn,
    ReadTranscriptLinesFn,
    compact_peek_text,
    read_pane_with_fallback,
)
from .triage_policy import shared_policy_block

CHECK_ENRICH_LINES = 60
CHECK_ENRICH_MAX_CHARS = 6000
CHECK_SUMMARY_MAX_CHARS = 240
_BLOCKED_REASONS = frozenset({"newly_blocked", "subtab_blocked", "still_blocked"})

CHECK_BRIEF_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "workspace_id": {"type": "string"},
                    "section": {"type": "string", "enum": list(CHECK_SECTIONS)},
                    "summary": {"type": "string"},
                    "recommendation": {"type": "string"},
                    "reply_prompt": {"type": "string"},
                },
                "required": [
                    "index",
                    "workspace_id",
                    "section",
                    "summary",
                    "recommendation",
                    "reply_prompt",
                ],
                "additionalProperties": False,
            },
        },
        "overview": {"type": "string"},
    },
    "required": ["items", "overview"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class CheckTriageEntry:
    """Per-Space `hcmd check` verdict persisted to auto.db for the `hcmd auto` website."""

    workspace_id: str
    section: str  # "decision" | "default" | "status"
    summary: str
    recommendation: str = ""
    reply_prompt: str = ""


@dataclass(frozen=True)
class EnrichRequest:
    """One pane whose compact digest peek is too thin for a decision and must be re-read."""

    workspace_id: str
    pane_id: str
    agent_kind: str | None
    agent_status: str
    session_id: str | None = None
    cwd: str | None = None


def count_active_idle(counts: Mapping[str, int], total: int) -> tuple[int, int]:
    """Return (active, idle): active = working + blocked workers, idle = everything else."""
    active = int(counts.get("working", 0)) + int(counts.get("blocked", 0))
    return active, max(0, total - active)


def filter_live_auto_decisions(
    decisions: Sequence[DecisionRecord],
    live_workspace_ids: set[str],
) -> tuple[DecisionRecord, ...]:
    """Keep open auto-decisions whose workspace is still live (drop closed-Space leftovers)."""
    return tuple(
        d
        for d in decisions
        if d.status == "open" and d.workspace_id and d.workspace_id in live_workspace_ids
    )


def should_skip_llm(result: DigestResult, auto_decisions: Sequence[DecisionRecord] = ()) -> bool:
    """Zero-token pre-filter: nothing changed, nothing still blocked, no live auto-decisions."""
    return not result.changed and not result.still_blocked and not auto_decisions


def _peek_for_target(result: DigestResult, target: JumpTarget) -> tuple[str | None, bool]:
    for entry in result.entries:
        if entry.space.workspace_id != target.workspace_id:
            continue
        for peek in entry.peeks:
            if peek.pane_id == target.pane_id:
                return peek.text, peek.truncated
    return None, False


def _is_blocked_target(target: JumpTarget) -> bool:
    return target.attention == "blocked" or target.change_reason in _BLOCKED_REASONS


def plan_check_enrichment(
    result: DigestResult,
    targets: Sequence[JumpTarget],
) -> tuple[EnrichRequest, ...]:
    """Select panes that need a deeper (`--lines 60`) read: blocked, sub-tab blocked, truncated."""
    spaces = {entry.space.workspace_id: entry.space for entry in result.entries}
    requests: list[EnrichRequest] = []
    seen: set[str] = set()
    for target in targets:
        if target.pane_id in seen:
            continue
        _text, truncated = _peek_for_target(result, target)
        if not (truncated or _is_blocked_target(target)):
            continue
        seen.add(target.pane_id)
        session_id: str | None = None
        cwd: str | None = None
        space = spaces.get(target.workspace_id)
        if space is not None:
            pane = space.primary_pane
            if pane is not None and pane.pane_id == target.pane_id:
                session_id, cwd = pane.session_id, pane.cwd
            else:
                for bp in space.sub_tabs.blocked_panes:
                    if str(bp.get("pane_id") or "") == target.pane_id:
                        sid = bp.get("session_id")
                        bcwd = bp.get("cwd")
                        session_id = sid if isinstance(sid, str) else None
                        cwd = bcwd if isinstance(bcwd, str) else None
                        break
        requests.append(
            EnrichRequest(
                workspace_id=target.workspace_id,
                pane_id=target.pane_id,
                agent_kind=target.agent_kind,
                agent_status="blocked" if target.attention == "blocked" else target.attention,
                session_id=session_id,
                cwd=cwd,
            )
        )
    return tuple(requests)


def execute_check_enrichment(
    requests: Sequence[EnrichRequest],
    *,
    read_pane: ReadPaneFn,
    read_transcript_lines: ReadTranscriptLinesFn | None = None,
    lines: int = CHECK_ENRICH_LINES,
    source: str = "recent-unwrapped",
    max_chars: int = CHECK_ENRICH_MAX_CHARS,
) -> tuple[dict[str, str], list[str]]:
    """Re-read selected panes deeper; return {pane_id: bounded text} plus warnings."""
    texts: dict[str, str] = {}
    warnings: list[str] = []
    for req in requests:
        try:
            raw, _src, _hint, warn = read_pane_with_fallback(
                req.pane_id,
                read_pane=read_pane,
                has_agent=req.agent_kind is not None,
                source=source,
                lines=lines,
                agent_kind=req.agent_kind,
                agent_status=req.agent_status,
                session_id=req.session_id,
                cwd=req.cwd,
                read_transcript_lines=read_transcript_lines,
                strict_transcript=False,
            )
        except CliError as exc:
            warnings.append(f"{req.workspace_id} ({req.pane_id}): deep peek failed: {exc.message}")
            continue
        if warn:
            warnings.append(f"{req.workspace_id} ({req.pane_id}): {warn}")
        text, _truncated = compact_peek_text(raw, max_chars=max_chars)
        texts[req.pane_id] = text
    return texts, warnings


def _space_link_label(target: JumpTarget) -> str | None:
    if target.is_primary or not target.tab_label:
        return None
    return target.tab_label


def build_check_input(
    result: DigestResult,
    targets: Sequence[JumpTarget],
    *,
    enriched: Mapping[str, str],
    auto_decisions: Sequence[DecisionRecord] = (),
) -> dict[str, Any]:
    """Build the structured JSON the 1-shot LLM receives (no URLs: Python adds links later)."""
    active, idle = count_active_idle(result.counts, result.total_workspaces)
    sub_working = {
        entry.space.workspace_id: entry.space.sub_tabs.any_working for entry in result.entries
    }
    target_rows: list[dict[str, Any]] = []
    for target in targets:
        peek_text, truncated = _peek_for_target(result, target)
        deep = enriched.get(target.pane_id)
        row: dict[str, Any] = {
            "index": target.index,
            "workspace_id": target.workspace_id,
            "label": target.label,
            "attention": target.attention,
            "change_reason": target.change_reason,
            "agent_kind": target.agent_kind,
            "peek": deep if deep is not None else (peek_text or ""),
        }
        tab = _space_link_label(target)
        if tab is not None:
            row["sub_tab"] = tab
        if deep is None and truncated:
            row["peek_truncated"] = True
        if sub_working.get(target.workspace_id):
            row["sub_tabs_working"] = True
        target_rows.append(row)
    payload: dict[str, Any] = {
        "counts": {"active": active, "idle": idle, "by_attention": dict(result.counts)},
        "targets": target_rows,
    }
    if result.closed_workspaces:
        payload["closed_workspaces"] = [dict(item) for item in result.closed_workspaces]
    if auto_decisions:
        payload["auto_decisions"] = [
            {
                "decision_id": d.id,
                "workspace_id": d.workspace_id,
                "label": d.label,
                "category": d.category,
                "summary": d.summary,
                "recommendation": d.recommendation,
                "pr_number": d.pr_number,
            }
            for d in auto_decisions
        ]
    return payload


def build_check_prompt(
    check_input: Mapping[str, Any],
    *,
    custom_policy: str | None = None,
) -> str:
    """Build the stateless toolless 1-shot prompt that classifies and summarizes each target."""
    input_json = json.dumps(check_input, ensure_ascii=False, indent=2)
    return (
        "You are the stateless 1-shot brief writer for `herdr-commander` (`hcmd check`).\n"
        "Do NOT call any tools, read files, or run commands. Decide only from the INPUT JSON and "
        "output strict JSON matching the schema.\n\n"
        "INPUT: `targets[]` are numbered worker panes (the `index` is the user's jump number). "
        "`peek` is the latest terminal tail of that pane. `auto_decisions[]` are open decisions "
        "recorded earlier by the auto-decider. `closed_workspaces[]` were closed since the last "
        "check.\n\n"
        f"{shared_policy_block(custom_policy)}\n"
        "Rules:\n"
        "1. Emit exactly one item per `targets[]` entry, copying its `index` and `workspace_id`. "
        "Also emit one item per `auto_decisions[]` entry whose workspace has no target "
        "(use index 0).\n"
        "2. section=`decision`: the worker is blocked on an approval/menu/question, or asks the "
        "user now for a user-only decision (criteria A). Always use `decision` when the worker "
        "asks for PR merge approval now.\n"
        "3. section=`default`: a routine, reversible next step with a clear safe default "
        "(criteria B and E), a waiting Space (criteria C, including a conditional merge after "
        "CI or approval), or a finished Space whose next step is `/close-gate` (criteria D).\n"
        "4. section=`status`: progress-only or finished updates that need no action. If "
        "`sub_tabs_working` is true, say the sub-tabs are still running.\n"
        "5. `summary`: one concise Korean line (max ~120 chars) stating the core question or "
        "result with concrete evidence (commit, PR number, test counts) when visible. Keep "
        "commands, paths, and identifiers verbatim. No markdown links, no URLs, no index or "
        "workspace ID prefix (they are added automatically).\n"
        "6. `recommendation`: the concrete recommended option or default action in Korean "
        "(empty for pure status).\n"
        '7. `reply_prompt`: what to answer when the user says "추천대로". If `attention` is '
        "`blocked` (interactive approval menu), give the exact menu option to select (such as "
        "`1` or `Yes`). Otherwise give the exact short Korean instruction or slash command to "
        "send to that worker. Empty when nothing should be sent (waiting, pure status, "
        "user-only manual actions).\n"
        "8. `overview`: one Korean line summarizing overall progress across all Spaces.\n\n"
        f"INPUT JSON:\n{input_json}\n"
    )


def plan_check_triage(items: Sequence[CheckBriefItem]) -> tuple[CheckTriageEntry, ...]:
    """Pick one triage entry per workspace: the most urgent brief item (items are pre-sorted).

    Echoes of existing auto-decisions (`source="auto_decision"`) are skipped because the
    decision row already shows them; sub-tab items carry their tab label in the summary.
    """
    entries: list[CheckTriageEntry] = []
    seen: set[str] = set()
    for item in items:
        if item.source == "auto_decision" or not item.workspace_id:
            continue
        if item.workspace_id in seen:
            continue
        seen.add(item.workspace_id)
        summary = f"[{item.tab_label}] {item.summary}" if item.tab_label else item.summary
        entries.append(
            CheckTriageEntry(
                workspace_id=item.workspace_id,
                section=item.section,
                summary=summary,
                recommendation=item.recommendation,
                reply_prompt="" if item.blocked else item.reply_prompt,
            )
        )
    return tuple(entries)


def _extract_items_from_text(raw_text: str) -> dict[str, Any] | None:
    stripped = raw_text.strip()
    if not stripped:
        return None
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    for block in [*reversed(fenced), stripped]:
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
            return parsed
    return None


def parse_check_response(
    payload: Mapping[str, Any],
    *,
    launcher_name: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Extract `{items, overview}` and usage telemetry from a script-mode LLM JSON envelope."""
    status = payload.get("status")
    if isinstance(status, str) and status.upper() != "SUCCESS":
        raise CliError(
            "CHECK_LLM_FAILED",
            f"`{launcher_name}` returned non-success status {status!r}.",
            f"Inspect `{launcher_name}` quota/logs and retry.",
            transient=True,
        )
    subtype = payload.get("subtype")
    is_error_subtype = isinstance(subtype, str) and subtype.startswith("error")
    if payload.get("is_error") is True or is_error_subtype:
        result_text = payload.get("result")
        detail = result_text if isinstance(result_text, str) and result_text else str(subtype)
        raise CliError(
            "CHECK_LLM_FAILED",
            f"`{launcher_name}` returned error response: {detail}",
            f"Inspect `{launcher_name}` quota/logs and retry.",
            transient=True,
        )
    usage_raw = payload.get("usage")
    usage = dict(usage_raw) if isinstance(usage_raw, Mapping) else None

    structured = payload.get("structured_output")
    body: dict[str, Any] | None = None
    if isinstance(structured, Mapping) and isinstance(structured.get("items"), list):
        body = dict(structured)
    elif isinstance(payload.get("items"), list):
        body = dict(payload)
    else:
        for key in ("response", "result", "text"):
            value = payload.get(key)
            if isinstance(value, str):
                body = _extract_items_from_text(value)
                if body is not None:
                    break
    if body is None:
        raise CliError(
            "CHECK_LLM_INVALID_JSON",
            f"`{launcher_name}` response did not include `structured_output.items` or `items`.",
            f"Verify JSON schema / script-mode support on `{launcher_name}` and retry.",
        )
    return body, usage


def _clean(value: Any, *, limit: int | None = None) -> str:
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    if limit is not None and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _fallback_item(target: JumpTarget, *, missing: bool) -> CheckBriefItem:
    reason = target.change_reason or target.attention
    blocked = _is_blocked_target(target)
    peek_cmd = f"hcmd peek {target.workspace_id}"
    if not target.is_primary and target.tab_id:
        peek_cmd += f" --tab {target.tab_id}"
    peek_cmd += " --lines 60"
    prefix = "LLM 응답 누락 — " if missing else ""
    if blocked:
        return CheckBriefItem(
            section="decision",
            index=target.index,
            workspace_id=target.workspace_id,
            label=target.label,
            summary=f"{prefix}{reason}: 승인/질문 대기 중",
            recommendation=f"`{peek_cmd}`로 질문 확인 후 결정",
            tab_label=_space_link_label(target),
            pane_id=target.pane_id,
            web_url=target.web_url,
            source="fallback",
            blocked=target.attention == "blocked",
        )
    return CheckBriefItem(
        section="status",
        index=target.index,
        workspace_id=target.workspace_id,
        label=target.label,
        summary=f"{prefix}{reason} ({target.attention})",
        recommendation="",
        tab_label=_space_link_label(target),
        pane_id=target.pane_id,
        web_url=target.web_url,
        source="fallback",
    )


def assemble_check_items(
    llm_body: Mapping[str, Any] | None,
    targets: Sequence[JumpTarget],
    *,
    auto_decisions: Sequence[DecisionRecord] = (),
    space_links: Mapping[str, tuple[str, str | None]] | None = None,
) -> tuple[tuple[CheckBriefItem, ...], str, list[str]]:
    """Merge LLM classifications with Python-owned numbering, labels, and links.

    Every target appears exactly once (missing ones get a deterministic fallback), labels and
    `web_url` always come from the digest (never from the LLM), and items are ordered by
    section then by `digest` jump index. Returns (items, overview, warnings).
    """
    links = dict(space_links or {})
    by_index = {t.index: t for t in targets}
    first_by_ws: dict[str, JumpTarget] = {}
    for t in targets:
        first_by_ws.setdefault(t.workspace_id, t)

    warnings: list[str] = []
    items: list[CheckBriefItem] = []
    covered: set[int] = set()
    covered_ws: set[str] = set()
    raw_items = llm_body.get("items") if isinstance(llm_body, Mapping) else None
    for raw in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(raw, Mapping):
            continue
        section = raw.get("section")
        if section not in CHECK_SECTIONS:
            section = "status"
        ws_id = _clean(raw.get("workspace_id"))
        raw_index = raw.get("index")
        target = by_index.get(raw_index) if isinstance(raw_index, int) else None
        if target is not None and ws_id and target.workspace_id != ws_id:
            target = None
        if target is None and ws_id in first_by_ws and first_by_ws[ws_id].index not in covered:
            target = first_by_ws[ws_id]
        if target is not None and target.index in covered:
            continue
        summary = _clean(raw.get("summary"), limit=CHECK_SUMMARY_MAX_CHARS)
        recommendation = _clean(raw.get("recommendation"), limit=CHECK_SUMMARY_MAX_CHARS)
        reply_prompt = str(raw.get("reply_prompt") or "").strip()
        if target is not None:
            covered.add(target.index)
            covered_ws.add(target.workspace_id)
            items.append(
                CheckBriefItem(
                    section=section,
                    index=target.index,
                    workspace_id=target.workspace_id,
                    label=target.label,
                    summary=summary or (target.change_reason or target.attention),
                    recommendation=recommendation,
                    reply_prompt=reply_prompt,
                    tab_label=_space_link_label(target),
                    pane_id=target.pane_id,
                    web_url=target.web_url,
                    blocked=target.attention == "blocked",
                )
            )
            continue
        if ws_id and ws_id in links and ws_id not in covered_ws:
            label, url = links[ws_id]
            covered_ws.add(ws_id)
            items.append(
                CheckBriefItem(
                    section=section,
                    index=0,
                    workspace_id=ws_id,
                    label=label,
                    summary=summary,
                    recommendation=recommendation,
                    reply_prompt=reply_prompt,
                    web_url=url,
                    source="auto_decision",
                )
            )
            continue
        warnings.append(f"check: ignored LLM item for unknown workspace {ws_id or '(empty)'}")

    for target in targets:
        if target.index not in covered:
            items.append(_fallback_item(target, missing=llm_body is not None))
            covered_ws.add(target.workspace_id)

    for d in auto_decisions:
        ws_id = d.workspace_id or ""
        if not ws_id or ws_id in covered_ws:
            continue
        covered_ws.add(ws_id)
        label, url = links.get(ws_id, (d.label or ws_id, None))
        items.append(
            CheckBriefItem(
                section="decision",
                index=0,
                workspace_id=ws_id,
                label=label,
                summary=_clean(d.summary, limit=CHECK_SUMMARY_MAX_CHARS),
                recommendation=_clean(d.recommendation or "", limit=CHECK_SUMMARY_MAX_CHARS),
                web_url=url,
                source="auto_decision",
            )
        )

    order = {name: pos for pos, name in enumerate(CHECK_SECTIONS)}
    items.sort(key=lambda it: (order[it.section], it.index == 0, it.index))
    overview = _clean(llm_body.get("overview"), limit=CHECK_SUMMARY_MAX_CHARS) if llm_body else ""
    return tuple(items), overview, warnings


__all__ = [
    "CHECK_BRIEF_JSON_SCHEMA",
    "CHECK_ENRICH_LINES",
    "CHECK_ENRICH_MAX_CHARS",
    "CheckTriageEntry",
    "EnrichRequest",
    "assemble_check_items",
    "build_check_input",
    "build_check_prompt",
    "count_active_idle",
    "execute_check_enrichment",
    "filter_live_auto_decisions",
    "parse_check_response",
    "plan_check_enrichment",
    "plan_check_triage",
    "should_skip_llm",
]
