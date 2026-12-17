"""Domain models, constants, and structured errors for herdr-commander."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

SCHEMA_VERSION = 1

EXIT_OK = 0
EXIT_DOMAIN = 1
EXIT_USAGE = 2
EXIT_TEMP = 75
EXIT_CONFIG = 78
EXIT_SIGINT = 130

ATTENTION_ORDER: dict[str, int] = {
    "blocked": 0,
    "done": 1,
    "shell": 2,
    "idle": 3,
    "working": 4,
    "unknown": 5,
}

VALID_SORT_MODES = ("attention", "number")
VALID_WAIT_STATES = frozenset(ATTENTION_ORDER.keys()) | {"busy_bg"}
DEFAULT_WAIT_STATES = ("blocked", "done")

# Layout and per-Space caps are off by default (0 = unlimited); only the session-wide
# live AI agent total is capped. Each can still be set via its --max-* flag or HCMD_MAX_* env.
DEFAULT_MAX_SUB_TABS = 0
DEFAULT_MAX_WORKER_PANES = 0
DEFAULT_MAX_SPACE_AGENTS = 0
DEFAULT_MAX_SESSION_AGENTS = 50

DEFAULT_MAX_PEEK_CHARS = 1500
DEFAULT_ROTATE_CTX = 20
DEFAULT_ROTATE_COOLDOWN = 300.0
DEFAULT_ROTATE_PENDING_ACK_TIMEOUT = 120.0
DEFAULT_UNPARSED_CTX_WARN_STREAK = 3

DEFAULT_AUTO_MAX_CONSECUTIVE = 3
DEFAULT_AUTO_MAX_PR_SYNC = 2
DEFAULT_AUTO_REPORT_INTERVAL = 600
DEFAULT_AUTO_DECIDE_INTERVAL = 600
LEGACY_AY_DEFAULT_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_AUTO_DECIDE_MODEL = ""
DEFAULT_AUTO_USER_COOLDOWN = 300
DEFAULT_AUTO_MAX_AUTO_ACCEPT = 5
AUTO_SEND_ACTIONS = ("dispatch_followup", "dispatch_pr_sync", "dispatch_ci_rerun")
AUTO_DISPATCH_ACTIONS = frozenset(AUTO_SEND_ACTIONS)
VALID_DECIDER_ACTIONS = (
    "accept_recommended",
    "wait_external",
    "escalate_merge",
    "escalate_human",
    "request_close_gate",
    "close_workspace",
)
AUTO_MAX_FIELD_CHARS = 240
VALID_DECISION_STATUSES = frozenset({"open", "resolved", "dismissed"})
VALID_DECISION_CATEGORIES = frozenset({"decision", "approval", "blocked", "escalation"})

VALID_SPLIT_DIRECTIONS = ("auto", "right", "down")
VALID_ON_EXISTING_POLICIES = ("reuse", "fail", "new")
VALID_EFFORT_LEVELS = ("low", "medium", "high")
# Numbered Claude account-slot launchers (`ai0`..`ai9`), each pinned to one slot.
AI_SLOT_LAUNCHERS: tuple[str, ...] = tuple(f"ai{n}" for n in range(10))
VALID_WAKE_POLICIES = ("all", "urgent-only")
VALID_HOOK_FORMATS = ("claude", "codex", "agy", "text")
VALID_WHOAMI_ROLES = (
    "commander",
    "commander_tab",
    "space_lead",
    "tab_lead",
    "pane_worker",
    "outside_herdr",
)


_HUMAN_QUESTION_RECOMMENDATION_RE = re.compile(
    r"(?:\?\s*$"
    r"|？\s*$"
    r"|(?:할까요|하시겠습니까|하실래요|주실까요|주시겠어요"
    r"|알려\s*주세요|알려\s*주시겠어요|답해\s*주세요|답변해\s*주세요"
    r"|확인해\s*주세요|선택해\s*주세요|결정해\s*주세요|검토해\s*주세요)[.!]?\s*$)"
)


def sanitize_recommendation(
    recommended_option: str | None,
    question: str | None = None,
) -> str | None:
    """Return a concrete sendable recommendation, or None if empty/question-like."""
    clean_rec = recommended_option.strip() if isinstance(recommended_option, str) else ""
    if not clean_rec:
        return None
    clean_q = question.strip() if isinstance(question, str) else ""
    if clean_q and clean_rec == clean_q:
        return None
    if _HUMAN_QUESTION_RECOMMENDATION_RE.search(clean_rec):
        return None
    return clean_rec


class CliError(Exception):
    """Structured error raised across domain boundaries and formatted by cli.py."""

    def __init__(
        self,
        code: str,
        message: str,
        fix: str,
        *,
        exit_code: int = EXIT_DOMAIN,
        transient: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix
        self.exit_code = exit_code
        self.transient = transient
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "fix": self.fix,
            "transient": self.transient,
        }
        if self.details is not None:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True)
class PrimaryPane:
    """Representative pane of a workspace's first tab."""

    pane_id: str
    cwd: str
    foreground_cwd: str
    cwd_exists: bool
    agent_kind: str | None
    agent_name: str | None
    raw_status: str
    effective_status: str
    interactive_ready: bool
    session_id: str | None
    revision: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TabSummary:
    """Compact metadata for one tab inside a workspace."""

    tab_id: str
    label: str
    number: int
    pane_count: int
    agent_status: str
    is_primary: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SubTabRollup:
    """Aggregated status of non-primary tabs and non-primary split panes."""

    extra_tab_count: int
    extra_pane_count: int
    status_counts: dict[str, int]
    any_blocked: bool
    any_working: bool
    blocked_panes: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SpaceSnapshot:
    """First-tab-centric summary of a single Herdr workspace."""

    workspace_id: str
    label: str
    number: int
    focused: bool
    is_self: bool
    deleted_hint: bool
    primary_tab_id: str | None
    primary_tab_label: str | None
    primary_pane: PrimaryPane | None
    sub_tabs: SubTabRollup
    attention: str
    tabs: tuple[TabSummary, ...]
    web_url: str | None = None

    def to_dict(self, *, include_tabs: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "workspace_id": self.workspace_id,
            "label": self.label,
            "number": self.number,
            "focused": self.focused,
            "is_self": self.is_self,
            "deleted_hint": self.deleted_hint,
            "primary_tab_id": self.primary_tab_id,
            "primary_tab_label": self.primary_tab_label,
            "primary_pane": self.primary_pane.to_dict() if self.primary_pane else None,
            "sub_tabs": self.sub_tabs.to_dict(),
            "attention": self.attention,
        }
        if include_tabs:
            data["tabs"] = [tab.to_dict() for tab in self.tabs]
        if self.web_url is not None:
            data["web_url"] = self.web_url
        return data


@dataclass(frozen=True)
class PeekResult:
    """Output retrieved from a workspace's first-tab pane."""

    workspace_id: str
    label: str
    tab_id: str
    pane_id: str
    agent_kind: str | None
    agent_status: str
    source: str
    lines: int
    text: str
    effective_source: str | None = None
    scrolled_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "workspace_id": self.workspace_id,
            "label": self.label,
            "tab_id": self.tab_id,
            "pane_id": self.pane_id,
            "agent_kind": self.agent_kind,
            "agent_status": self.agent_status,
            "source": self.source,
            "lines": self.lines,
            "text": self.text,
        }
        if self.effective_source is not None and self.effective_source != self.source:
            data["effective_source"] = self.effective_source
        if self.scrolled_hint is not None:
            data["scrolled_hint"] = self.scrolled_hint
        return data


@dataclass(frozen=True)
class DigestPeek:
    """One terminal snippet attached to a workspace digest entry."""

    tab_id: str
    tab_label: str
    pane_id: str
    agent_kind: str | None
    agent_status: str
    is_primary: bool
    lines: int
    text: str
    truncated: bool = False
    web_url: str | None = None
    effective_source: str | None = None
    scrolled_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tab_id": self.tab_id,
            "tab_label": self.tab_label,
            "pane_id": self.pane_id,
            "agent_kind": self.agent_kind,
            "agent_status": self.agent_status,
            "is_primary": self.is_primary,
            "lines": self.lines,
            "text": self.text,
        }
        if self.truncated:
            data["truncated"] = True
        if self.web_url is not None:
            data["web_url"] = self.web_url
        if self.effective_source is not None:
            data["effective_source"] = self.effective_source
        if self.scrolled_hint is not None:
            data["scrolled_hint"] = self.scrolled_hint
        return data

    def to_compact_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pane_id": self.pane_id,
            "agent_status": self.agent_status,
            "text": self.text,
        }
        if self.agent_kind is not None:
            data["agent_kind"] = self.agent_kind
        if not self.is_primary:
            data["is_primary"] = False
            data["tab_id"] = self.tab_id
            data["tab_label"] = self.tab_label
        if self.truncated:
            data["truncated"] = True
        if self.web_url is not None:
            data["web_url"] = self.web_url
        if self.effective_source is not None:
            data["effective_source"] = self.effective_source
        if self.scrolled_hint is not None:
            data["scrolled_hint"] = self.scrolled_hint
        return data


@dataclass(frozen=True)
class DigestCursorEntry:
    """Persisted watermark state for one workspace across `hcmd digest --since-last` calls."""

    workspace_id: str
    label: str
    primary_pane_id: str | None
    agent_kind: str | None
    raw_status: str
    effective_status: str
    attention: str
    revision: int
    peek_hash: str | None = None
    blocked_subtabs: tuple[tuple[str, int, str | None], ...] = ()
    deleted_hint: bool = False
    subtabs_working: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "label": self.label,
            "primary_pane_id": self.primary_pane_id,
            "agent_kind": self.agent_kind,
            "raw_status": self.raw_status,
            "effective_status": self.effective_status,
            "attention": self.attention,
            "revision": self.revision,
            "peek_hash": self.peek_hash,
            "blocked_subtabs": [
                {"pane_id": pid, "revision": rev, "peek_hash": ph}
                for pid, rev, ph in self.blocked_subtabs
            ],
            "deleted_hint": self.deleted_hint,
            "subtabs_working": self.subtabs_working,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DigestCursorEntry:
        subtabs: list[tuple[str, int, str | None]] = []
        raw_subs = raw.get("blocked_subtabs")
        if isinstance(raw_subs, list):
            for item in raw_subs:
                if isinstance(item, dict) and isinstance(item.get("pane_id"), str):
                    rev = int(item.get("revision") or 0)
                    ph = item.get("peek_hash")
                    subtabs.append((item["pane_id"], rev, str(ph) if isinstance(ph, str) else None))
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    pid = str(item[0])
                    rev = int(item[1] or 0)
                    ph = str(item[2]) if len(item) >= 3 and isinstance(item[2], str) else None
                    subtabs.append((pid, rev, ph))
        subtabs.sort(key=lambda t: t[0])
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            label=str(raw.get("label") or ""),
            primary_pane_id=(
                str(raw["primary_pane_id"]) if isinstance(raw.get("primary_pane_id"), str) else None
            ),
            agent_kind=(str(raw["agent_kind"]) if isinstance(raw.get("agent_kind"), str) else None),
            raw_status=str(raw.get("raw_status") or "unknown"),
            effective_status=str(raw.get("effective_status") or "unknown"),
            attention=str(raw.get("attention") or "unknown"),
            revision=int(raw.get("revision") or 0),
            peek_hash=str(raw["peek_hash"]) if isinstance(raw.get("peek_hash"), str) else None,
            blocked_subtabs=tuple(subtabs),
            deleted_hint=bool(raw.get("deleted_hint", False)),
            subtabs_working=bool(raw.get("subtabs_working", False)),
        )


@dataclass(frozen=True)
class DigestCursor:
    """Persisted watermark cursor across workspaces for a named or scoped digest slot."""

    schema_version: int = 1
    scope: str = ""
    updated_at: float = 0.0
    workspaces: dict[str, DigestCursorEntry] | None = None

    def entries_map(self) -> dict[str, DigestCursorEntry]:
        return self.workspaces or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "scope": self.scope,
            "updated_at": round(self.updated_at, 3),
            "workspaces": {
                wid: entry.to_dict() for wid, entry in sorted(self.entries_map().items())
            },
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DigestCursor:
        ws_map: dict[str, DigestCursorEntry] = {}
        raw_ws = raw.get("workspaces")
        if isinstance(raw_ws, dict):
            for wid, entry_raw in raw_ws.items():
                if isinstance(wid, str) and isinstance(entry_raw, dict):
                    entry = DigestCursorEntry.from_dict({**entry_raw, "workspace_id": wid})
                    ws_map[wid] = entry
        return cls(
            schema_version=int(raw.get("schema_version") or 1),
            scope=str(raw.get("scope") or ""),
            updated_at=float(raw.get("updated_at") or 0.0),
            workspaces=ws_map,
        )


@dataclass(frozen=True)
class DigestEntry:
    """One workspace included in an async `hcmd digest` report."""

    space: SpaceSnapshot
    needs_attention: bool
    peeks: tuple[DigestPeek, ...] = ()
    change_reason: str | None = None
    web_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "needs_attention": self.needs_attention,
            "workspace": self.space.to_dict(include_tabs=False),
            "peeks": [peek.to_dict() for peek in self.peeks],
        }
        if self.change_reason is not None:
            data["change_reason"] = self.change_reason
        if self.web_url is not None:
            data["web_url"] = self.web_url
        return data

    def to_compact_dict(self) -> dict[str, Any]:
        pane = self.space.primary_pane
        compact_ws: dict[str, Any] = {
            "workspace_id": self.space.workspace_id,
            "label": self.space.label,
            "attention": self.space.attention,
        }
        if pane is not None:
            if pane.effective_status is not None:
                compact_ws["effective_status"] = pane.effective_status
            if pane.agent_kind is not None:
                compact_ws["agent_kind"] = pane.agent_kind
            if pane.pane_id is not None:
                compact_ws["pane_id"] = pane.pane_id
        if self.space.primary_tab_id is not None:
            compact_ws["primary_tab_id"] = self.space.primary_tab_id
        sub = self.space.sub_tabs
        if (
            sub.extra_tab_count > 0
            or sub.extra_pane_count > 0
            or sub.any_blocked
            or sub.any_working
        ):
            compact_ws["sub_tabs"] = {
                "extra_tab_count": sub.extra_tab_count,
                "extra_pane_count": sub.extra_pane_count,
                "status_counts": sub.status_counts,
                "any_blocked": sub.any_blocked,
                "any_working": sub.any_working,
            }
        if self.space.deleted_hint:
            compact_ws["deleted_hint"] = True
        data: dict[str, Any] = {
            "needs_attention": self.needs_attention,
            "workspace": compact_ws,
            "peeks": [peek.to_compact_dict() for peek in self.peeks],
        }
        if self.change_reason is not None:
            data["change_reason"] = self.change_reason
        if self.web_url is not None:
            data["web_url"] = self.web_url
        return data


@dataclass(frozen=True)
class DigestResult:
    """Non-blocking status summary and harvested output snippets across Spaces."""

    total_workspaces: int
    counts: dict[str, int]
    sub_tabs_blocked_count: int
    entries: tuple[DigestEntry, ...]
    peek_lines: int
    include_all: bool
    has_active_work: bool = False
    since_last: bool = False
    changed: bool | None = None
    compact: bool = False
    cursor_scope: str | None = None
    still_blocked: tuple[dict[str, str], ...] = ()
    closed_workspaces: tuple[dict[str, str], ...] = ()
    cursor_staged: bool = False

    def to_dict(self) -> dict[str, Any]:
        entries_payload = (
            [entry.to_compact_dict() for entry in self.entries]
            if self.compact
            else [entry.to_dict() for entry in self.entries]
        )
        data: dict[str, Any] = {
            "total_workspaces": self.total_workspaces,
            "count": len(self.entries),
            "counts": self.counts,
            "sub_tabs_blocked_count": self.sub_tabs_blocked_count,
            "has_active_work": self.has_active_work,
            "peek_lines": self.peek_lines,
            "include_all": self.include_all,
            "entries": entries_payload,
        }
        if self.compact:
            data["compact"] = True
        if self.since_last:
            data["since_last"] = True
            data["changed"] = self.changed
            data["cursor_scope"] = self.cursor_scope
            data["still_blocked"] = list(self.still_blocked)
            data["closed_workspaces"] = list(self.closed_workspaces)
        if self.cursor_staged:
            data["cursor_staged"] = True
        return data


@dataclass(frozen=True)
class DigestCommitResult:
    """Result of committing a staged `--stage-cursor` watermark to disk."""

    committed: bool
    cursor_scope: str
    cursor_path: str
    pending_path: str
    updated_at: float | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "committed": self.committed,
            "cursor_scope": self.cursor_scope,
            "cursor_path": self.cursor_path,
            "pending_path": self.pending_path,
        }
        if self.updated_at is not None:
            data["updated_at"] = round(self.updated_at, 3)
        if self.reason is not None:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True)
class WaitResult:
    """Result of waiting for watched first-tab agents to enter target states."""

    until: tuple[str, ...]
    matched: tuple[SpaceSnapshot, ...]
    elapsed_seconds: float
    from_initial_snapshot: bool
    reason: str = "matched"  # "matched" | "changed" | "timeout" | "no_active_work"
    timed_out: bool = False
    digest: DigestResult | None = None
    cursor_staged: bool = False
    self_context: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        matched_payload = (
            [
                {
                    "workspace_id": space.workspace_id,
                    "label": space.label,
                    "attention": space.attention,
                }
                for space in self.matched
            ]
            if (self.digest is not None and self.digest.compact)
            else [space.to_dict() for space in self.matched]
        )
        data: dict[str, Any] = {
            "until": list(self.until),
            "matched": matched_payload,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "from_initial_snapshot": self.from_initial_snapshot,
            "reason": self.reason,
            "timed_out": self.timed_out,
        }
        if self.digest is not None:
            data["digest"] = self.digest.to_dict()
        if self.cursor_staged:
            data["cursor_staged"] = True
        if self.self_context is not None:
            data["self_context"] = self.self_context
        return data


@dataclass(frozen=True)
class SelfContextResult:
    """Parsed context-window telemetry from the calling pane's statusline."""

    workspace_id: str
    tab_id: str
    pane_id: str
    agent_kind: str | None
    source: str
    parsed: bool
    model_display: str | None
    ctx_percent: int | None
    tokens_used: int | None
    tokens_limit: int | None
    tokens_display: str | None
    rate_limits: dict[str, Any]
    statusline: str | None
    rotate_ctx: int | None = None
    should_rotate: bool | None = None
    rotate_tokens: int | None = None
    rotate_trigger: str | None = None
    unparsed_streak: int = 0
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.rotate_tokens is None:
            data.pop("rotate_tokens", None)
        if self.rotate_trigger is None:
            data.pop("rotate_trigger", None)
        if self.unparsed_streak <= 0:
            data.pop("unparsed_streak", None)
        if self.warning is None:
            data.pop("warning", None)
        return data


@dataclass(frozen=True)
class RotateResult:
    """Result of initiating or acknowledging a 2-phase same-tab pane rotation."""

    mode: str  # "rotate" | "ack"
    dry_run: bool
    workspace_id: str
    tab_id: str
    old_pane_id: str
    new_pane_id: str | None
    launcher: str | None
    agent_kind: str | None
    agent_status: str | None
    generation: int
    status: str  # "dry_run" | "pending_ack" | "completed" | "failed"
    handoff_json_path: str | None
    handoff_md_path: str | None
    old_pane_closed: bool = False
    prompt_sent: bool = False
    model: str | None = None
    effort: str | None = None
    rotate_ctx: int | None = None
    rotate_tokens: int | None = None
    auto_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("model", "effort", "rotate_ctx", "rotate_tokens", "auto_mode"):
            if getattr(self, key) is None:
                data.pop(key, None)
        return data


@dataclass(frozen=True)
class EnsurePlan:
    """Pure execution plan produced before mutating Herdr."""

    workspace_action: str
    agent_action: str
    launcher: str
    expected_agent: str | None
    label: str
    cwd: str | None
    existing_workspace_id: str | None
    existing_pane_id: str | None
    agent_name: str | None
    model: str | None = None
    effort: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EnsureResult:
    """Result of planning or executing idempotent workspace/agent convergence."""

    dry_run: bool
    workspace_action: str
    agent_action: str
    launcher: str
    workspace_id: str | None
    label: str
    tab_id: str | None
    pane_id: str | None
    cwd: str | None
    agent_kind: str | None
    agent_status: str | None
    agent_name: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SendResult:
    """Result of validating and dispatching a prompt to a first-tab agent."""

    dry_run: bool
    workspace_id: str
    label: str
    pane_id: str
    agent_kind: str
    agent_status: str
    waited: bool
    settled_status: str | None
    prompt_chars: int
    kickoff: bool = False
    auto_consecutive: int | None = None
    auto_pr_sync_count: int | None = None
    sender_workspace_id: str | None = None
    sender_pane_id: str | None = None
    sender_role: str | None = None
    sender_is_active_commander: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "dry_run": self.dry_run,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "pane_id": self.pane_id,
            "agent_kind": self.agent_kind,
            "agent_status": self.agent_status,
            "waited": self.waited,
            "settled_status": self.settled_status,
            "prompt_chars": self.prompt_chars,
        }
        if self.kickoff:
            data["kickoff"] = True
        if self.auto_consecutive is not None:
            data["auto_consecutive"] = self.auto_consecutive
        if self.auto_pr_sync_count is not None:
            data["auto_pr_sync_count"] = self.auto_pr_sync_count
        if self.sender_workspace_id is not None:
            data["sender_workspace_id"] = self.sender_workspace_id
        if self.sender_pane_id is not None:
            data["sender_pane_id"] = self.sender_pane_id
        if self.sender_role is not None:
            data["sender_role"] = self.sender_role
        if self.sender_is_active_commander is not None:
            data["sender_is_active_commander"] = self.sender_is_active_commander
        return data


@dataclass(frozen=True)
class CallerContext:
    """Resolved Herdr hierarchy role of the calling pane."""

    workspace_id: str
    tab_id: str
    pane_id: str
    tab_index: int
    pane_index: int
    role: str  # "space_lead" | "tab_lead" | "pane_worker"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CommanderRecord:
    """Persisted identity of the active Herdr Commander pane (`commander.json`)."""

    schema_version: int = SCHEMA_VERSION
    workspace_id: str = ""
    tab_id: str = ""
    pane_id: str = ""
    label: str = ""
    cwd: str = ""
    socket_path: str = ""
    claimed_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CommanderRecord | None:
        workspace_id = str(data.get("workspace_id") or "").strip()
        pane_id = str(data.get("pane_id") or "").strip()
        if not workspace_id or not pane_id:
            return None
        try:
            schema_version = int(data.get("schema_version") or SCHEMA_VERSION)
        except (TypeError, ValueError):
            schema_version = SCHEMA_VERSION
        try:
            claimed_at = float(data.get("claimed_at") or 0.0)
        except (TypeError, ValueError):
            claimed_at = 0.0
        return cls(
            schema_version=schema_version,
            workspace_id=workspace_id,
            tab_id=str(data.get("tab_id") or "").strip(),
            pane_id=pane_id,
            label=str(data.get("label") or "").strip(),
            cwd=str(data.get("cwd") or "").strip(),
            socket_path=str(data.get("socket_path") or "").strip(),
            claimed_at=claimed_at,
        )


@dataclass(frozen=True)
class WhoamiResult:
    """Resolved live Herdr identity and role for `hcmd whoami` / `SessionStart` hooks."""

    in_herdr: bool
    role: str
    workspace_id: str | None = None
    workspace_label: str | None = None
    tab_id: str | None = None
    tab_label: str | None = None
    tab_index: int | None = None
    pane_id: str | None = None
    pane_index: int | None = None
    cwd: str | None = None
    agent_kind: str | None = None
    agent_name: str | None = None
    active_commander: CommanderRecord | None = None
    commander_live: bool = False
    is_commander_workspace: bool = False
    is_commander_pane: bool = False
    rules_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_herdr": self.in_herdr,
            "role": self.role,
            "workspace_id": self.workspace_id,
            "workspace_label": self.workspace_label,
            "tab_id": self.tab_id,
            "tab_label": self.tab_label,
            "tab_index": self.tab_index,
            "pane_id": self.pane_id,
            "pane_index": self.pane_index,
            "cwd": self.cwd,
            "agent_kind": self.agent_kind,
            "agent_name": self.agent_name,
            "active_commander": self.active_commander.to_dict() if self.active_commander else None,
            "commander_live": self.commander_live,
            "is_commander_workspace": self.is_commander_workspace,
            "is_commander_pane": self.is_commander_pane,
            "rules_summary": self.rules_summary,
        }


@dataclass(frozen=True)
class CommanderActionResult:
    """Structured result for `hcmd commander claim|status|release`."""

    action: str  # "claim" | "status" | "release"
    active: bool
    live: bool
    commander: CommanderRecord | None = None
    previous: CommanderRecord | None = None
    state_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "active": self.active,
            "live": self.live,
            "commander": self.commander.to_dict() if self.commander else None,
            "previous": self.previous.to_dict() if self.previous else None,
            "state_path": self.state_path,
        }


@dataclass(frozen=True)
class PaneInfo:
    """Detailed state of one pane inside a workspace tab."""

    pane_id: str
    tab_id: str
    workspace_id: str
    index: int
    is_primary: bool
    is_self: bool
    cwd: str
    foreground_cwd: str
    cwd_exists: bool
    agent_kind: str | None
    agent_name: str | None
    raw_status: str
    effective_status: str
    interactive_ready: bool
    session_id: str | None
    revision: int
    width: int | None = None
    height: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkspaceTabInfo:
    """Detailed state of one tab and its panes inside a workspace."""

    tab_id: str
    workspace_id: str
    label: str
    base_label: str
    index: int
    number: int
    is_primary: bool
    is_self: bool
    pane_count: int
    agent_status: str
    primary_pane: PaneInfo | None
    panes: tuple[PaneInfo, ...]

    def to_dict(self, *, include_panes: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tab_id": self.tab_id,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "base_label": self.base_label,
            "index": self.index,
            "number": self.number,
            "is_primary": self.is_primary,
            "is_self": self.is_self,
            "pane_count": self.pane_count,
            "agent_status": self.agent_status,
            "primary_pane": self.primary_pane.to_dict() if self.primary_pane else None,
        }
        if include_panes:
            data["panes"] = [pane.to_dict() for pane in self.panes]
        return data


@dataclass(frozen=True)
class TabSpawnPlan:
    """Validated plan for creating a worker sub-tab inside the caller's Space."""

    workspace_id: str
    label: str
    cwd: str
    launcher: str
    expected_agent: str | None
    agent_name: str | None
    prompt: str | None
    current_sub_tabs: int
    max_sub_tabs: int
    space_agents: int
    max_space_agents: int
    session_agents: int
    max_session_agents: int
    model: str | None = None
    effort: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TabSpawnResult:
    """Result of planning or creating a sub-tab and optional worker agent."""

    dry_run: bool
    workspace_id: str
    tab_id: str | None
    pane_id: str | None
    label: str
    cwd: str
    launcher: str
    agent_kind: str | None
    agent_status: str | None
    agent_name: str | None
    prompt_sent: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TabWaitResult:
    """Result of waiting for sub-tabs in the caller's Space to enter target states."""

    workspace_id: str
    until: tuple[str, ...]
    matched: tuple[WorkspaceTabInfo, ...]
    elapsed_seconds: float
    from_initial_snapshot: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "until": list(self.until),
            "matched": [tab.to_dict(include_panes=False) for tab in self.matched],
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "from_initial_snapshot": self.from_initial_snapshot,
        }


@dataclass(frozen=True)
class TabCloseResult:
    """Result of closing a non-primary sub-tab in the caller's Space."""

    dry_run: bool
    workspace_id: str
    tab_id: str
    label: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PaneSpawnPlan:
    """Validated plan for splitting a worker pane inside the caller's tab."""

    workspace_id: str
    tab_id: str
    split_target_pane_id: str
    direction: str
    cwd: str
    launcher: str
    expected_agent: str | None
    agent_name: str | None
    shell_cmd: str | None
    prompt: str | None
    current_worker_panes: int
    max_worker_panes: int
    space_agents: int
    max_space_agents: int
    session_agents: int
    max_session_agents: int
    model: str | None = None
    effort: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PaneSpawnResult:
    """Result of planning or splitting a worker pane in the caller's tab."""

    dry_run: bool
    workspace_id: str
    tab_id: str
    pane_id: str | None
    split_target_pane_id: str
    direction: str
    cwd: str
    launcher: str
    agent_kind: str | None
    agent_status: str | None
    agent_name: str | None
    shell_cmd: str | None
    prompt_sent: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PaneWaitResult:
    """Result of waiting for worker panes in the caller's tab to enter target states."""

    workspace_id: str
    tab_id: str
    until: tuple[str, ...]
    matched: tuple[PaneInfo, ...]
    elapsed_seconds: float
    from_initial_snapshot: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "tab_id": self.tab_id,
            "until": list(self.until),
            "matched": [pane.to_dict() for pane in self.matched],
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "from_initial_snapshot": self.from_initial_snapshot,
        }


@dataclass(frozen=True)
class PaneCloseResult:
    """Result of closing a non-primary worker pane in the caller's tab."""

    dry_run: bool
    workspace_id: str
    tab_id: str
    pane_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkspaceMatch:
    """One existing Herdr workspace matched during a pre-launch lookup."""

    space: SpaceSnapshot
    match_reasons: tuple[str, ...]
    match_strength: str  # "exact" | "partial"
    matched_panes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_strength": self.match_strength,
            "match_reasons": list(self.match_reasons),
            "matched_panes": list(self.matched_panes),
            "workspace": self.space.to_dict(include_tabs=False),
        }


@dataclass(frozen=True)
class FindQuery:
    """Normalized parameters used for a pre-launch workspace lookup."""

    query: str | None
    name: str | None
    label: str | None
    cwd: str | None
    pr_number: str | None
    include_self: bool = False
    include_deleted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FindResult:
    """Result of checking whether matching Herdr workspaces already exist."""

    query: FindQuery
    found: bool
    recommendation: str  # "create_new" | "reuse_empty_shell" | "ask_reuse" | "warn_busy"
    matches: tuple[WorkspaceMatch, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "count": len(self.matches),
            "recommendation": self.recommendation,
            "query": self.query.to_dict(),
            "matches": [match.to_dict() for match in self.matches],
        }


@dataclass(frozen=True)
class AutoSpaceState:
    """Persisted `/hcmd-auto` circuit-breaker counter for one workspace."""

    workspace_id: str
    consecutive: int = 0
    tripped: bool = False
    last_action: str | None = None
    last_reason: str | None = None
    last_outcome: str | None = None
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "consecutive": self.consecutive,
            "tripped": self.tripped,
            "last_action": self.last_action,
            "last_reason": self.last_reason,
            "last_outcome": self.last_outcome,
            "updated_at": round(self.updated_at, 3),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AutoSpaceState:
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            consecutive=max(0, int(raw.get("consecutive") or 0)),
            tripped=bool(raw.get("tripped", False)),
            last_action=(
                str(raw["last_action"]) if isinstance(raw.get("last_action"), str) else None
            ),
            last_reason=(
                str(raw["last_reason"]) if isinstance(raw.get("last_reason"), str) else None
            ),
            last_outcome=(
                str(raw["last_outcome"]) if isinstance(raw.get("last_outcome"), str) else None
            ),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


@dataclass(frozen=True)
class AutoPrState:
    """Persisted `/hcmd-auto` PR sync + `/run all` counter for one PR."""

    pr_number: str
    sync_count: int = 0
    tripped: bool = False
    last_workspace_id: str | None = None
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "sync_count": self.sync_count,
            "tripped": self.tripped,
            "last_workspace_id": self.last_workspace_id,
            "updated_at": round(self.updated_at, 3),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AutoPrState:
        return cls(
            pr_number=str(raw.get("pr_number") or ""),
            sync_count=max(0, int(raw.get("sync_count") or 0)),
            tripped=bool(raw.get("tripped", False)),
            last_workspace_id=(
                str(raw["last_workspace_id"])
                if isinstance(raw.get("last_workspace_id"), str)
                else None
            ),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


@dataclass(frozen=True)
class AutoState:
    """Persisted CLI-enforced circuit-breaker state for `/hcmd-auto`."""

    schema_version: int = 1
    max_consecutive: int = DEFAULT_AUTO_MAX_CONSECUTIVE
    max_pr_sync: int = DEFAULT_AUTO_MAX_PR_SYNC
    updated_at: float = 0.0
    spaces: dict[str, AutoSpaceState] | None = None
    prs: dict[str, AutoPrState] | None = None

    def spaces_map(self) -> dict[str, AutoSpaceState]:
        return self.spaces or {}

    def prs_map(self) -> dict[str, AutoPrState]:
        return self.prs or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "max_consecutive": self.max_consecutive,
            "max_pr_sync": self.max_pr_sync,
            "updated_at": round(self.updated_at, 3),
            "spaces": {wid: entry.to_dict() for wid, entry in sorted(self.spaces_map().items())},
            "prs": {pr: entry.to_dict() for pr, entry in sorted(self.prs_map().items())},
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AutoState:
        spaces_map: dict[str, AutoSpaceState] = {}
        raw_spaces = raw.get("spaces")
        if isinstance(raw_spaces, dict):
            for wid, entry_raw in raw_spaces.items():
                if isinstance(wid, str) and isinstance(entry_raw, dict):
                    spaces_map[wid] = AutoSpaceState.from_dict({**entry_raw, "workspace_id": wid})

        prs_map: dict[str, AutoPrState] = {}
        raw_prs = raw.get("prs")
        if isinstance(raw_prs, dict):
            for pr_key, entry_raw in raw_prs.items():
                if isinstance(pr_key, str) and isinstance(entry_raw, dict):
                    prs_map[pr_key] = AutoPrState.from_dict({**entry_raw, "pr_number": pr_key})

        max_c = int(raw.get("max_consecutive") or DEFAULT_AUTO_MAX_CONSECUTIVE)
        max_p = int(raw.get("max_pr_sync") or DEFAULT_AUTO_MAX_PR_SYNC)
        return cls(
            schema_version=int(raw.get("schema_version") or 1),
            max_consecutive=max(1, max_c),
            max_pr_sync=max(1, max_p),
            updated_at=float(raw.get("updated_at") or 0.0),
            spaces=spaces_map,
            prs=prs_map,
        )


@dataclass(frozen=True)
class AutoCheckResult:
    """Result of checking `/hcmd-auto` circuit-breaker budget for a Space/PR."""

    allowed: bool
    workspace_id: str
    pr_number: str | None
    is_pr_sync: bool
    reason: str  # "ok" | "space_circuit_breaker_tripped" | "pr_sync_cap_reached"
    consecutive: int
    max_consecutive: int
    remaining_space_budget: int
    pr_sync_count: int
    max_pr_sync: int
    remaining_pr_budget: int | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AutoRecordResult:
    """Result of recording an autonomous action to state and `auto-audit.jsonl`."""

    workspace_id: str
    action: str
    counted_space: bool
    counted_pr_sync: bool
    consecutive: int
    max_consecutive: int
    pr_number: str | None
    pr_sync_count: int | None
    max_pr_sync: int
    audit_entry: dict[str, Any]
    audit_path: str
    state_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AutoResetResult:
    """Result of resetting `/hcmd-auto` circuit-breaker counters after human check-in."""

    reset_all: bool
    workspace_id: str | None
    pr_number: str | None
    spaces_reset: tuple[str, ...]
    prs_reset: tuple[str, ...]
    audit_entry: dict[str, Any]
    state_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reset_all": self.reset_all,
            "workspace_id": self.workspace_id,
            "pr_number": self.pr_number,
            "spaces_reset": list(self.spaces_reset),
            "prs_reset": list(self.prs_reset),
            "audit_entry": self.audit_entry,
            "state_path": self.state_path,
        }


@dataclass(frozen=True)
class AutoModeConfig:
    """Persisted configuration for autonomous watch/report/decide mode."""

    enabled: bool = False
    report_interval_seconds: int = DEFAULT_AUTO_REPORT_INTERVAL
    wake_policy: str = "all"
    auto_config_summary: str | None = None
    rotate_model: str | None = None
    rotate_effort: str | None = None
    updated_at: float = 0.0
    auto_decide_enabled: bool = False
    decide_interval_seconds: int = DEFAULT_AUTO_DECIDE_INTERVAL
    decide_model: str = DEFAULT_AUTO_DECIDE_MODEL
    user_cooldown_seconds: int = DEFAULT_AUTO_USER_COOLDOWN
    max_consecutive_auto_accept: int = DEFAULT_AUTO_MAX_AUTO_ACCEPT
    notify_enabled: bool = True
    decide_launcher: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "report_interval_seconds": self.report_interval_seconds,
            "wake_policy": self.wake_policy,
            "auto_config_summary": self.auto_config_summary,
            "rotate_model": self.rotate_model,
            "rotate_effort": self.rotate_effort,
            "updated_at": round(self.updated_at, 3),
            "auto_decide_enabled": self.auto_decide_enabled,
            "decide_interval_seconds": self.decide_interval_seconds,
            "decide_model": self.decide_model,
            "decide_launcher": self.decide_launcher,
            "user_cooldown_seconds": self.user_cooldown_seconds,
            "max_consecutive_auto_accept": self.max_consecutive_auto_accept,
            "notify_enabled": self.notify_enabled,
        }


@dataclass(frozen=True)
class DecisionRecord:
    """Persistent human decision or escalation waiting for resolution."""

    id: int
    dedupe_key: str | None
    binding_key: str | None
    workspace_id: str | None
    label: str | None
    cwd: str | None
    pr_number: str | None
    category: str
    summary: str
    recommendation: str | None
    detail: str | None
    status: str
    resolution_note: str | None
    created_at: float
    updated_at: float
    resolved_at: float | None = None
    last_reported_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "dedupe_key": self.dedupe_key,
            "binding_key": self.binding_key,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "cwd": self.cwd,
            "pr_number": self.pr_number,
            "category": self.category,
            "summary": self.summary,
            "recommendation": self.recommendation,
            "detail": self.detail,
            "status": self.status,
            "resolution_note": self.resolution_note,
            "created_at": round(self.created_at, 3),
            "updated_at": round(self.updated_at, 3),
            "resolved_at": round(self.resolved_at, 3) if self.resolved_at is not None else None,
            "last_reported_at": (
                round(self.last_reported_at, 3) if self.last_reported_at is not None else None
            ),
        }


@dataclass(frozen=True)
class ActivityEventRecord:
    """Structured activity event persisted in SQLite for periodic reporting."""

    id: int
    ts: float
    binding_key: str | None
    workspace_id: str | None
    label: str | None
    event_type: str
    attention: str | None
    prev_attention: str | None
    summary: str
    detail: str | None
    source: str = "daemon"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": round(self.ts, 3),
            "binding_key": self.binding_key,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "event_type": self.event_type,
            "attention": self.attention,
            "prev_attention": self.prev_attention,
            "summary": self.summary,
            "detail": self.detail,
            "source": self.source,
        }


@dataclass(frozen=True)
class SpaceBindingRecord:
    """Natural-key binding linking a logical task across Herdr/server restarts."""

    binding_key: str
    workspace_id: str | None
    pane_id: str | None
    label: str | None
    cwd: str | None
    pr_number: str | None
    attention: str | None
    agent_kind: str | None
    agent_status: str | None
    subtabs_working: bool
    subtabs_blocked: bool
    last_seen_at: float
    updated_at: float
    paused: bool = False
    excluded: bool = False
    pause_reason: str | None = None
    last_user_activity_at: float | None = None
    last_handled_hash: str | None = None
    last_handled_revision: int | None = None
    last_handled_action: str | None = None
    last_auto_sent_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_key": self.binding_key,
            "workspace_id": self.workspace_id,
            "pane_id": self.pane_id,
            "label": self.label,
            "cwd": self.cwd,
            "pr_number": self.pr_number,
            "attention": self.attention,
            "agent_kind": self.agent_kind,
            "agent_status": self.agent_status,
            "subtabs_working": self.subtabs_working,
            "subtabs_blocked": self.subtabs_blocked,
            "last_seen_at": round(self.last_seen_at, 3),
            "updated_at": round(self.updated_at, 3),
            "paused": self.paused,
            "excluded": self.excluded,
            "pause_reason": self.pause_reason,
            "last_user_activity_at": (
                round(self.last_user_activity_at, 3)
                if self.last_user_activity_at is not None
                else None
            ),
            "last_handled_hash": self.last_handled_hash,
            "last_handled_revision": self.last_handled_revision,
            "last_handled_action": self.last_handled_action,
            "last_auto_sent_at": (
                round(self.last_auto_sent_at, 3) if self.last_auto_sent_at is not None else None
            ),
        }


@dataclass(frozen=True)
class RebindResult:
    """Counts produced by syncing a live Herdr snapshot into `AutoStore`."""

    rebound_spaces: int = 0
    new_events: int = 0
    auto_decisions_opened: int = 0
    auto_decisions_resolved: int = 0
    closed_spaces: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DaemonHealth:
    """Liveness and WAL database telemetry for `hcmd auto daemon`."""

    running: bool
    pid: int | None
    herdr_connected: bool | None
    last_heartbeat_at: float | None
    last_report_at: float | None
    db_path: str
    journal_mode: str
    last_decide_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "pid": self.pid,
            "herdr_connected": self.herdr_connected,
            "last_heartbeat_at": (
                round(self.last_heartbeat_at, 3) if self.last_heartbeat_at is not None else None
            ),
            "last_report_at": (
                round(self.last_report_at, 3) if self.last_report_at is not None else None
            ),
            "last_decide_at": (
                round(self.last_decide_at, 3) if self.last_decide_at is not None else None
            ),
            "db_path": self.db_path,
            "journal_mode": self.journal_mode,
        }


@dataclass(frozen=True)
class DecideSkipRecord:
    """Space skipped by 0-token pre-filters before calling the 1-shot decider LLM."""

    workspace_id: str
    binding_key: str | None
    label: str
    reason: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DecideActionRecord:
    """Single Space decision produced by the 1-shot decider and post-LLM hard stops."""

    workspace_id: str
    binding_key: str
    label: str
    action: str
    raw_action: str
    enforced_override: str | None
    summary: str
    reason: str
    reply_prompt: str
    question: str
    recommended_option: str
    close_gate_verified: bool
    content_hash: str
    executed: bool
    outcome: str
    notify_status: str | None = None
    decision_id: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AutoDecideResult:
    """Result of one 1-shot `hcmd auto decide` / daemon auto-decide cycle."""

    dry_run: bool
    model: str | None
    triggered_at: float
    llm_called: bool
    total_live_spaces: int
    candidate_count: int
    batch_path: str | None
    skipped: tuple[DecideSkipRecord, ...]
    decisions: tuple[DecideActionRecord, ...]
    launcher: str = "ay"
    llm_usage: dict[str, Any] | None = None
    conversation_id: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "launcher": self.launcher,
            "model": self.model,
            "triggered_at": round(self.triggered_at, 3),
            "llm_called": self.llm_called,
            "total_live_spaces": self.total_live_spaces,
            "candidate_count": self.candidate_count,
            "batch_path": self.batch_path,
            "skipped": [s.to_dict() for s in self.skipped],
            "decisions": [d.to_dict() for d in self.decisions],
            "llm_usage": self.llm_usage,
            "conversation_id": self.conversation_id,
            "error": self.error,
        }


@dataclass(frozen=True)
class AutoReportResult:
    """Zero-token periodic summary report with sticky pending human decisions."""

    generated_at: float
    window_start: float
    interval_seconds: int
    live_refreshed: bool
    config: AutoModeConfig
    daemon: DaemonHealth
    open_decisions: tuple[DecisionRecord, ...]
    spaces: tuple[SpaceBindingRecord, ...]
    recent_events: tuple[ActivityEventRecord, ...]
    counts: dict[str, int]
    circuit_breaker: AutoState

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": round(self.generated_at, 3),
            "window_start": round(self.window_start, 3),
            "interval_seconds": self.interval_seconds,
            "live_refreshed": self.live_refreshed,
            "config": self.config.to_dict(),
            "daemon": self.daemon.to_dict(),
            "open_decisions": [d.to_dict() for d in self.open_decisions],
            "spaces": [s.to_dict() for s in self.spaces],
            "recent_events": [e.to_dict() for e in self.recent_events],
            "counts": dict(self.counts),
            "circuit_breaker": self.circuit_breaker.to_dict(),
        }


@dataclass(frozen=True)
class AutoDoctorCheck:
    """Single verification item reported by `hcmd auto doctor`."""

    name: str
    ok: bool
    required: bool
    detail: str
    remedy: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AutoDoctorResult:
    """Overall prerequisite and database health report from `hcmd auto doctor`."""

    ok: bool
    db_path: str
    socket_path: str
    checks: tuple[AutoDoctorCheck, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "db_path": self.db_path,
            "socket_path": self.socket_path,
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True)
class AutoToggleResult:
    """Result of `hcmd auto on` or `hcmd auto off` (and `hcmd-auto on/off`)."""

    action: str
    mode: str
    config: AutoModeConfig
    daemon: DaemonHealth
    daemon_action: str
    daemon_detail: str | None = None
    lifecycle_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "mode": self.mode,
            "auto_decide": self.config.auto_decide_enabled,
            "watcher_enabled": self.config.enabled,
            "daemon_running": self.daemon.running,
            "daemon_action": self.daemon_action,
            "daemon_detail": self.daemon_detail,
            "lifecycle_note": self.lifecycle_note,
            "config": self.config.to_dict(),
            "daemon": self.daemon.to_dict(),
        }


@dataclass(frozen=True)
class AutoConfigInspectResult:
    """Result of `hcmd auto config show` or `hcmd auto config init`."""

    action: str
    config_path: str
    exists: bool
    created: bool
    effective_decider_launcher: str
    effective_decider_source: str
    effective_decider_model: str | None
    effective_decider_effort: str | None
    rotate_launcher: str
    rotate_model: str | None
    rotate_effort: str | None
    decider_timeout_seconds: int
    launchers: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AutoStatusResult:
    """Snapshot of persisted `hcmd-auto` state, SQLite WAL telemetry, and audit tail."""

    state: AutoState
    state_path: str
    audit_path: str
    recent_audit: tuple[str, ...] = ()
    db_path: str | None = None
    config: AutoModeConfig | None = None
    open_decisions: tuple[DecisionRecord, ...] = ()
    daemon: DaemonHealth | None = None
    config_path: str | None = None
    decider_launcher: str | None = None
    decider_launcher_source: str | None = None
    effective_decide_model: str | None = None
    rotate_launcher: str | None = None

    def effective_mode(self) -> str:
        """Classify live auto-mode state across SQLite config and daemon health."""
        cfg = self.config
        running = bool(self.daemon.running) if self.daemon is not None else False
        if cfg is None:
            return "watch_only" if running else "off"
        if cfg.enabled and cfg.auto_decide_enabled and running:
            return "full"
        if cfg.enabled and not cfg.auto_decide_enabled and running:
            return "watch_only"
        if (cfg.enabled or cfg.auto_decide_enabled) and not running:
            return "configured_daemon_stopped"
        if not cfg.enabled and not cfg.auto_decide_enabled and running:
            return "daemon_running_disabled"
        return "off"

    def lifecycle_note(self) -> str:
        """Return a human-readable lifecycle explanation for the current mode."""
        mode = self.effective_mode()
        if mode == "full":
            return (
                "Stays ON across sessions and chat turns until `hcmd-auto down` "
                "(or `/hcmd-auto-off`)."
            )
        if mode == "watch_only":
            return (
                "0-token watcher/reporter stays ON across sessions; LLM auto-decide is OFF "
                "until `hcmd-auto on`."
            )
        if mode == "configured_daemon_stopped":
            return (
                "SQLite flags are enabled, but `herdr-commander-auto.service` is stopped; "
                "run `hcmd-auto on` to start it."
            )
        if mode == "daemon_running_disabled":
            return (
                "Daemon is running with SQLite auto flags disabled; run `hcmd-auto down` "
                "to stop it or `hcmd-auto on` to re-arm."
            )
        return "Auto mode and watcher daemon are OFF; run `hcmd-auto on` to enable."

    def to_dict(self) -> dict[str, Any]:
        cfg = self.config
        daemon_running = bool(self.daemon.running) if self.daemon is not None else False
        payload: dict[str, Any] = {
            "effective_mode": self.effective_mode(),
            "auto_decide": bool(cfg.auto_decide_enabled) if cfg is not None else False,
            "daemon_running": daemon_running,
            "lifecycle_note": self.lifecycle_note(),
            "state": self.state.to_dict(),
            "state_path": self.state_path,
            "audit_path": self.audit_path,
            "recent_audit": list(self.recent_audit),
        }
        if self.db_path is not None:
            payload["db_path"] = self.db_path
        if self.config is not None:
            payload["config"] = self.config.to_dict()
        if self.open_decisions:
            payload["open_decisions"] = [d.to_dict() for d in self.open_decisions]
        if self.daemon is not None:
            payload["daemon"] = self.daemon.to_dict()
        if self.config_path is not None:
            payload["config_path"] = self.config_path
        if self.decider_launcher is not None:
            payload["decider_launcher"] = self.decider_launcher
        if self.decider_launcher_source is not None:
            payload["decider_launcher_source"] = self.decider_launcher_source
        if self.effective_decide_model is not None:
            payload["effective_decide_model"] = self.effective_decide_model
        if self.rotate_launcher is not None:
            payload["rotate_launcher"] = self.rotate_launcher
        return payload


@dataclass(frozen=True)
class AutoServeResult:
    """Result of one foreground `hcmd auto serve` monitoring companion cycle."""

    reason: str
    waited_seconds: float
    interval_seconds: int
    effective_mode: str
    auto_decide: bool
    daemon_running: bool
    decider_launcher: str
    decider_launcher_source: str
    effective_decide_model: str | None
    daemon: DaemonHealth
    report: AutoReportResult
    new_decisions: tuple[DecisionRecord, ...] = ()
    latest_report_path: str = ""
    cursor_name: str = "default"
    self_context: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reason": self.reason,
            "waited_seconds": round(self.waited_seconds, 2),
            "interval_seconds": self.interval_seconds,
            "effective_mode": self.effective_mode,
            "auto_decide": self.auto_decide,
            "daemon_running": self.daemon_running,
            "decider_launcher": self.decider_launcher,
            "decider_launcher_source": self.decider_launcher_source,
            "effective_decide_model": self.effective_decide_model,
            "daemon": self.daemon.to_dict(),
            "report": self.report.to_dict(),
            "new_decisions": [d.to_dict() for d in self.new_decisions],
            "latest_report_path": self.latest_report_path,
            "cursor_name": self.cursor_name,
        }
        if self.self_context is not None:
            payload["self_context"] = self.self_context
        return payload


@dataclass(frozen=True)
class JumpTarget:
    """One numbered pane jump candidate persisted from digest or built from live spaces."""

    index: int
    workspace_id: str
    label: str
    tab_id: str | None
    tab_label: str | None
    pane_id: str
    attention: str
    agent_kind: str | None
    change_reason: str | None = None
    is_primary: bool = True
    web_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "index": self.index,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "tab_id": self.tab_id,
            "tab_label": self.tab_label,
            "pane_id": self.pane_id,
            "attention": self.attention,
            "agent_kind": self.agent_kind,
            "is_primary": self.is_primary,
        }
        if self.change_reason is not None:
            data["change_reason"] = self.change_reason
        if self.web_url is not None:
            data["web_url"] = self.web_url
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, default_index: int = 1) -> JumpTarget | None:
        pane_id = raw.get("pane_id")
        workspace_id = raw.get("workspace_id")
        if not isinstance(pane_id, str) or not pane_id or not isinstance(workspace_id, str):
            return None
        raw_index = raw.get("index")
        index = (
            raw_index
            if isinstance(raw_index, int) and not isinstance(raw_index, bool) and raw_index >= 1
            else default_index
        )
        return cls(
            index=index,
            workspace_id=workspace_id,
            label=str(raw.get("label") or workspace_id),
            tab_id=str(raw["tab_id"]) if isinstance(raw.get("tab_id"), str) else None,
            tab_label=str(raw["tab_label"]) if isinstance(raw.get("tab_label"), str) else None,
            pane_id=pane_id,
            attention=str(raw.get("attention") or "unknown"),
            agent_kind=str(raw["agent_kind"]) if isinstance(raw.get("agent_kind"), str) else None,
            change_reason=(
                str(raw["change_reason"]) if isinstance(raw.get("change_reason"), str) else None
            ),
            is_primary=bool(raw.get("is_primary", True)),
            web_url=str(raw["web_url"]) if isinstance(raw.get("web_url"), str) else None,
        )


@dataclass(frozen=True)
class JumpState:
    """Persisted pane-jump history and recent digest target list."""

    schema_version: int = 1
    updated_at: float = 0.0
    last_pane_id: str | None = None
    previous_pane_id: str | None = None
    targets: tuple[JumpTarget, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "updated_at": round(self.updated_at, 3),
            "last_pane_id": self.last_pane_id,
            "previous_pane_id": self.previous_pane_id,
            "targets": [target.to_dict() for target in self.targets],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> JumpState:
        targets: list[JumpTarget] = []
        raw_targets = raw.get("targets")
        if isinstance(raw_targets, list):
            for idx, item in enumerate(raw_targets, start=1):
                if isinstance(item, Mapping):
                    parsed = JumpTarget.from_dict(item, default_index=idx)
                    if parsed is not None:
                        targets.append(parsed)
        raw_updated = raw.get("updated_at")
        updated_at = float(raw_updated) if isinstance(raw_updated, (int, float)) else 0.0
        return cls(
            schema_version=int(raw.get("schema_version") or 1),
            updated_at=updated_at,
            last_pane_id=(
                str(raw["last_pane_id"]) if isinstance(raw.get("last_pane_id"), str) else None
            ),
            previous_pane_id=(
                str(raw["previous_pane_id"])
                if isinstance(raw.get("previous_pane_id"), str)
                else None
            ),
            targets=tuple(targets),
        )


@dataclass(frozen=True)
class FocusResult:
    """Result of focusing a Herdr pane via `hcmd focus` or `hcmd jump`."""

    workspace_id: str
    label: str
    tab_id: str | None
    tab_label: str | None
    pane_id: str
    previous_pane_id: str | None
    web_url: str | None = None
    dry_run: bool = False
    resolved_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "workspace_id": self.workspace_id,
            "label": self.label,
            "tab_id": self.tab_id,
            "tab_label": self.tab_label,
            "pane_id": self.pane_id,
            "previous_pane_id": self.previous_pane_id,
            "dry_run": self.dry_run,
            "resolved_from": self.resolved_from,
        }
        if self.web_url is not None:
            data["web_url"] = self.web_url
        return data


@dataclass(frozen=True)
class JumpListResult:
    """Candidate pane targets for `hcmd jump --list`."""

    source: str
    previous_pane_id: str | None
    targets: tuple[JumpTarget, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "previous_pane_id": self.previous_pane_id,
            "count": len(self.targets),
            "targets": [target.to_dict() for target in self.targets],
        }


CHECK_SECTIONS = ("decision", "default", "status")


@dataclass(frozen=True)
class CheckBriefItem:
    """One line of the `hcmd check` decision-first brief, numbered in `digest` jump order."""

    section: str  # "decision" | "default" | "status"
    index: int  # `hcmd focus <N>` / `hcmd jump --popup` number; 0 when not jumpable
    workspace_id: str
    label: str
    summary: str
    recommendation: str = ""
    reply_prompt: str = ""
    tab_label: str | None = None
    pane_id: str | None = None
    web_url: str | None = None
    source: str = "llm"  # "llm" | "fallback" | "auto_decision"
    blocked: bool = False  # interactive approval menu: answer in the pane, not via `hcmd send`

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "section": self.section,
            "index": self.index,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "summary": self.summary,
            "recommendation": self.recommendation,
            "reply_prompt": self.reply_prompt,
            "source": self.source,
            "blocked": self.blocked,
        }
        if self.tab_label is not None:
            data["tab_label"] = self.tab_label
        if self.pane_id is not None:
            data["pane_id"] = self.pane_id
        if self.web_url is not None:
            data["web_url"] = self.web_url
        return data


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one `hcmd check` run (pre-filter skip, dry-run, or LLM brief)."""

    status: str  # "no_change" | "dry_run" | "brief"
    llm_called: bool
    active_count: int
    idle_count: int
    total_workspaces: int
    counts: dict[str, int]
    cursor_scope: str
    cursor_action: str  # "committed" | "not_advanced"
    items: tuple[CheckBriefItem, ...] = ()
    overview: str = ""
    closed_workspaces: tuple[dict[str, str], ...] = ()
    launcher: str | None = None
    model: str | None = None
    effort: str | None = None
    enriched_panes: tuple[str, ...] = ()
    auto_decision_count: int = 0
    llm_input: dict[str, Any] | None = None
    prompt_chars: int | None = None
    usage: dict[str, Any] | None = None

    def section_items(self, section: str) -> tuple[CheckBriefItem, ...]:
        return tuple(item for item in self.items if item.section == section)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "status": self.status,
            "llm_called": self.llm_called,
            "active_count": self.active_count,
            "idle_count": self.idle_count,
            "total_workspaces": self.total_workspaces,
            "counts": self.counts,
            "cursor": {"scope": self.cursor_scope, "action": self.cursor_action},
            "overview": self.overview,
            "decisions": [item.to_dict() for item in self.section_items("decision")],
            "defaults": [item.to_dict() for item in self.section_items("default")],
            "status_items": [item.to_dict() for item in self.section_items("status")],
            "closed_workspaces": list(self.closed_workspaces),
            "enriched_panes": list(self.enriched_panes),
            "auto_decision_count": self.auto_decision_count,
        }
        if self.launcher is not None:
            data["launcher"] = self.launcher
            data["model"] = self.model
            data["effort"] = self.effort
        if self.prompt_chars is not None:
            data["prompt_chars"] = self.prompt_chars
        if self.llm_input is not None:
            data["llm_input"] = self.llm_input
        if self.usage is not None:
            data["usage"] = self.usage
        return data
