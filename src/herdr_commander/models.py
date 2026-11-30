"""Domain models, constants, and structured errors for herdr-commander."""

from __future__ import annotations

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

DEFAULT_MAX_SUB_TABS = 8
DEFAULT_MAX_WORKER_PANES = 3
DEFAULT_MAX_SPACE_AGENTS = 4
DEFAULT_MAX_SESSION_AGENTS = 10

DEFAULT_MAX_PEEK_CHARS = 1500
DEFAULT_ROTATE_CTX = 30
DEFAULT_ROTATE_COOLDOWN = 300.0

DEFAULT_AUTO_MAX_CONSECUTIVE = 3
DEFAULT_AUTO_MAX_PR_SYNC = 2
AUTO_SEND_ACTIONS = ("dispatch_followup", "dispatch_pr_sync", "dispatch_ci_rerun")
AUTO_DISPATCH_ACTIONS = frozenset(AUTO_SEND_ACTIONS)
AUTO_MAX_FIELD_CHARS = 240

VALID_SPLIT_DIRECTIONS = ("auto", "right", "down")
VALID_ON_EXISTING_POLICIES = ("reuse", "fail", "new")
VALID_EFFORT_LEVELS = ("low", "medium", "high")
VALID_WAKE_POLICIES = ("all", "urgent-only")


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
    ticket_key: str | None
    work_item_ids: tuple[int, ...]
    tabs: tuple[TabSummary, ...]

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
            "ticket_key": self.ticket_key,
            "work_item_ids": list(self.work_item_ids),
        }
        if include_tabs:
            data["tabs"] = [tab.to_dict() for tab in self.tabs]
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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "needs_attention": self.needs_attention,
            "workspace": self.space.to_dict(include_tabs=False),
            "peeks": [peek.to_dict() for peek in self.peeks],
        }
        if self.change_reason is not None:
            data["change_reason"] = self.change_reason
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
        if self.space.ticket_key:
            compact_ws["ticket_key"] = self.space.ticket_key
        if self.space.work_item_ids:
            compact_ws["work_item_ids"] = list(self.space.work_item_ids)
        if self.space.deleted_hint:
            compact_ws["deleted_hint"] = True
        data: dict[str, Any] = {
            "needs_attention": self.needs_attention,
            "workspace": compact_ws,
            "peeks": [peek.to_compact_dict() for peek in self.peeks],
        }
        if self.change_reason is not None:
            data["change_reason"] = self.change_reason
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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    status: str  # "dry_run" | "pending_ack" | "completed"
    handoff_json_path: str | None
    handoff_md_path: str | None
    old_pane_closed: bool = False
    prompt_sent: bool = False
    model: str | None = None
    effort: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.model is None:
            data.pop("model", None)
        if self.effort is None:
            data.pop("effort", None)
        return data


@dataclass(frozen=True)
class EnsurePlan:
    """Pure execution plan produced before mutating Herdr or Git worktrees."""

    workspace_action: str
    agent_action: str
    launcher: str
    expected_agent: str | None
    label: str
    cwd: str | None
    ticket: str | None
    pr_number: str | None
    base_ref: str | None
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
    session_working_agents: int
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
    session_working_agents: int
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
    ticket: str | None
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
class AutoStatusResult:
    """Snapshot of persisted `/hcmd-auto` circuit-breaker state and recent audit tail."""

    state: AutoState
    state_path: str
    audit_path: str
    recent_audit: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.to_dict(),
            "state_path": self.state_path,
            "audit_path": self.audit_path,
            "recent_audit": list(self.recent_audit),
        }
