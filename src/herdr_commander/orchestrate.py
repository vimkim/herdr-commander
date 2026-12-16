"""Pure orchestration planning and execution for ensure, send, and wait."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .config import DEFAULT_WEB_UI_VIEW, build_web_ui_url
from .models import (
    AI_SLOT_LAUNCHERS,
    AUTO_DISPATCH_ACTIONS,
    AUTO_MAX_FIELD_CHARS,
    DEFAULT_AUTO_MAX_CONSECUTIVE,
    DEFAULT_AUTO_MAX_PR_SYNC,
    DEFAULT_MAX_PEEK_CHARS,
    DEFAULT_MAX_SESSION_AGENTS,
    DEFAULT_MAX_SPACE_AGENTS,
    DEFAULT_MAX_SUB_TABS,
    DEFAULT_MAX_WORKER_PANES,
    DEFAULT_ROTATE_COOLDOWN,
    DEFAULT_ROTATE_CTX,
    EXIT_DOMAIN,
    EXIT_USAGE,
    VALID_EFFORT_LEVELS,
    VALID_ON_EXISTING_POLICIES,
    VALID_SPLIT_DIRECTIONS,
    VALID_WAKE_POLICIES,
    AutoCheckResult,
    AutoPrState,
    AutoRecordResult,
    AutoResetResult,
    AutoSpaceState,
    AutoState,
    CallerContext,
    CliError,
    CommanderRecord,
    DigestCursor,
    DigestCursorEntry,
    DigestEntry,
    DigestPeek,
    DigestResult,
    EnsurePlan,
    EnsureResult,
    JumpState,
    JumpTarget,
    PaneCloseResult,
    PaneInfo,
    PaneSpawnPlan,
    PaneSpawnResult,
    PaneWaitResult,
    RotateResult,
    SendResult,
    SpaceSnapshot,
    TabCloseResult,
    TabSpawnPlan,
    TabSpawnResult,
    TabWaitResult,
    WaitResult,
    WhoamiResult,
    WorkspaceTabInfo,
)
from .snapshot import (
    classify_pane_foreground_process,
    collect_live_agent_names,
    compose_transcript_fallback_text,
    compute_find_recommendation,
    count_session_agents,
    count_workspace_non_primary_agents,
    detect_agent_scroll_indicator,
    extract_agent_transcript_tail,
    find_matching_spaces,
    has_active_work,
    has_non_empty_prompt_buffer,
    is_agy_prompt_ready,
    is_commander_record_live,
    is_primary_exact_match,
    parse_snapshot,
    parse_workspace_tabs,
    resolve_pane_target,
    resolve_peek_target,
    resolve_tab_target,
    resolve_target,
    strip_ansi,
    strip_tab_decorations,
    verify_agent_busy,
    verify_panes_agent_busy,
    verify_subtabs_agent_busy,
)

_CLAUDE_ENV_VARS = ("CLAUDE_ACCOUNTS_DIR", "CLAUDE_CONFIG_DIR", "XDG_STATE_HOME")

_STATUSLINE_FOOTER_RE = re.compile(
    r"│.*(?:\bctx\b|(?:gemini-)?5h\s+\d+%|\b7d\s+\d+%|\bLow allowance\b)",
    re.IGNORECASE,
)
_BOX_RULE_LINE_RE = re.compile(r"^\s*[─━═-]{3,}\s*$")
_EMPTY_PROMPT_LINE_RE = re.compile(r"^\s*[>❯]\s*$")
_REPORT_STATUS_TAIL_RE = re.compile(
    r"^\s*[-*]?\s*Status:\s*(?:done|blocked)\b",
    re.IGNORECASE,
)
_OVERLAY_PATTERNS = (
    re.compile(r"\besc\s+to\s+dismiss\b", re.IGNORECASE),
    re.compile(r"\bpress\s+esc(?:ape)?\s+to\s+(?:dismiss|close|continue)\b", re.IGNORECASE),
    re.compile(r"\bintroducing\s+gemini\b", re.IGNORECASE),
)


_SUBMIT_NUDGE_KEY = "enter"
_SUBMIT_WINDOW_CAP = 3.0
_SUBMIT_MAX_NUDGES = 2
_SUBMIT_LONG_PROMPT_CHARS = 500


class SnapshotClient(Protocol):
    """Minimal Herdr client interface for snapshot-driven orchestration."""

    def snapshot(self) -> dict[str, Any]: ...


class WaitClient(SnapshotClient, Protocol):
    """Herdr client interface for event-driven waiting and Claude verification."""

    def read_detection(self, pane_id: str) -> str: ...

    def subscribe_events(
        self,
        pane_ids: Sequence[str],
        *,
        deadline: float,
    ) -> Iterator[dict[str, Any]]: ...


class CreateCwdFn(Protocol):
    """Callback matching `herdr_client.create_workspace_cwd`."""

    def __call__(self, label: str, cwd: str) -> dict[str, Any]: ...


class RunPaneFn(Protocol):
    """Callback matching `herdr_client.pane_run`."""

    def __call__(self, pane_id: str, command: str) -> None: ...


class StartAgentFn(Protocol):
    """Callback matching `herdr_client.agent_start`."""

    def __call__(
        self,
        name: str,
        kind: str,
        pane_id: str,
        extra_args: Sequence[str],
        *,
        timeout_ms: int = 45000,
    ) -> dict[str, Any]: ...


class SelectBackendFn(Protocol):
    """Callback matching `herdr_client.ai_agent_select_backend`."""

    def __call__(self) -> str: ...


class PromptAgentFn(Protocol):
    """Callback matching `herdr_client.agent_prompt`."""

    def __call__(
        self,
        pane_id: str,
        prompt: str,
        *,
        wait: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]: ...


class CreateTabFn(Protocol):
    """Callback matching `herdr_client.tab_create`."""

    def __call__(
        self,
        workspace_id: str,
        *,
        label: str,
        cwd: str,
        env_vars: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...


class CloseTabFn(Protocol):
    """Callback matching `herdr_client.tab_close`."""

    def __call__(self, tab_id: str) -> None: ...


class SplitPaneFn(Protocol):
    """Callback matching `herdr_client.pane_split`."""

    def __call__(
        self,
        target_pane_id: str,
        *,
        direction: str,
        cwd: str,
        env_vars: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...


class ClosePaneFn(Protocol):
    """Callback matching `herdr_client.pane_close`."""

    def __call__(self, pane_id: str) -> None: ...


class ReadPaneFn(Protocol):
    """Callback matching `HerdrSocketClient.read_pane`."""

    def __call__(
        self,
        pane_id: str,
        *,
        has_agent: bool,
        source: str = "recent-unwrapped",
        lines: int = 40,
    ) -> dict[str, Any]: ...


class PaneProcessInfoFn(Protocol):
    """Callback matching `HerdrSocketClient.pane_process_info`."""

    def __call__(self, pane_id: str) -> dict[str, Any]: ...


class ReadTranscriptLinesFn(Protocol):
    """Callback matching `herdr_client.read_agent_transcript_lines`."""

    def __call__(
        self,
        agent_kind: str | None,
        session_id: str | None,
        *,
        cwd: str | None = None,
    ) -> list[str] | None: ...


class SendKeysFn(Protocol):
    """Callback matching `herdr_client.agent_send_keys`."""

    def __call__(self, pane_id: str, keys: Sequence[str]) -> dict[str, Any]: ...


class TrustWorkspaceFn(Protocol):
    """Callback matching `herdr_client.ensure_trusted_workspace`."""

    def __call__(
        self,
        cwd: str,
        agent_kinds: Sequence[str],
        env: Mapping[str, str],
    ) -> Sequence[str]: ...


@dataclass(frozen=True)
class LauncherSpec:
    """Definition of a supported first-tab agent or shell launcher.

    `expected_agents` lists every Herdr agent kind the launcher may start; an
    empty tuple means a plain shell. `selects_backend` marks launchers such as
    `ai-agent` that choose their backend at launch time and support a
    `--dry-run --json` preflight.
    """

    name: str
    expected_agents: tuple[str, ...]
    mode: str  # "pane_run" | "agent_start" | "none"
    command: str | None = None
    agent_kind: str | None = None
    forward_claude_env: bool = False
    forward_env: tuple[str, ...] = ()
    selects_backend: bool = False

    @property
    def launches_agent(self) -> bool:
        return bool(self.expected_agents)

    def accepts(self, agent_kind: str | None) -> bool:
        return agent_kind is not None and agent_kind in self.expected_agents

    @property
    def expected_label(self) -> str:
        return " or ".join(repr(kind) for kind in self.expected_agents)


# Backend names reported by `ai-agent --dry-run --json` mapped to Herdr agent kinds.
AI_AGENT_BACKEND_AGENTS: dict[str, str] = {"ay": "agy", "ai-round": "claude"}


LAUNCHERS: dict[str, LauncherSpec] = {
    "ai-round": LauncherSpec(
        name="ai-round",
        expected_agents=("claude",),
        mode="pane_run",
        command="ai-round",
        forward_claude_env=True,
    ),
    "ai-best": LauncherSpec(
        name="ai-best",
        expected_agents=("claude",),
        mode="pane_run",
        command="ai-best",
        forward_claude_env=True,
    ),
    **{
        name: LauncherSpec(
            name=name,
            expected_agents=("claude",),
            mode="pane_run",
            command=name,
            forward_claude_env=True,
        )
        for name in AI_SLOT_LAUNCHERS
    },
    "ai-agent": LauncherSpec(
        name="ai-agent",
        expected_agents=("agy", "claude"),
        mode="pane_run",
        command="ai-agent",
        forward_claude_env=True,
        forward_env=("AI_AGENT_BACKEND", "AI_AGENT_PREFER", "AI_AGENT_MIN_REMAINING"),
        selects_backend=True,
    ),
    "ay": LauncherSpec(
        name="ay",
        expected_agents=("agy",),
        mode="pane_run",
        command="ay",
        forward_claude_env=False,
    ),
    "codex": LauncherSpec(
        name="codex",
        expected_agents=("codex",),
        mode="agent_start",
        agent_kind="codex",
    ),
    "claude": LauncherSpec(
        name="claude",
        expected_agents=("claude",),
        mode="agent_start",
        agent_kind="claude",
    ),
    "shell": LauncherSpec(
        name="shell",
        expected_agents=(),
        mode="none",
    ),
}


def resolve_claude_local_settings(env: Mapping[str, str]) -> str:
    """Resolve the absolute path to Claude local-settings.json per user rules."""
    raw_dir = env.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(raw_dir).expanduser() if raw_dir else (Path.home() / ".claude")
    return str(base.resolve() / "local-settings.json")


def _validate_model_and_effort(
    spec: LauncherSpec,
    model: str | None,
    effort: str | None,
) -> tuple[str | None, str | None]:
    clean_model = model.strip() if isinstance(model, str) and model.strip() else None
    clean_effort = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
    if clean_effort is not None and clean_effort not in VALID_EFFORT_LEVELS:
        raise CliError(
            "INVALID_EFFORT",
            f"Unsupported reasoning effort {effort!r}.",
            f"Choose one of: {', '.join(VALID_EFFORT_LEVELS)}.",
            exit_code=EXIT_USAGE,
        )
    if (clean_model is not None or clean_effort is not None) and not spec.launches_agent:
        raise CliError(
            "CONFLICTING_OPTIONS",
            "--model and --effort require an AI agent launcher, not `shell`.",
            "Remove --model/--effort or choose an agent launcher such as `ay` or `ai-agent`.",
            exit_code=EXIT_USAGE,
        )
    return clean_model, clean_effort


def build_agent_start_args(
    launcher: LauncherSpec,
    env: Mapping[str, str],
    *,
    model: str | None = None,
    effort: str | None = None,
) -> list[str]:
    """Build native CLI flags passed after `--` to `herdr agent start`."""
    clean_model, clean_effort = _validate_model_and_effort(launcher, model, effort)
    if launcher.name == "codex":
        args = ["--profile", "local", "--dangerously-bypass-approvals-and-sandbox"]
        if clean_model:
            args.extend(["-m", clean_model])
        return args
    if launcher.name == "claude":
        args = [
            "--settings",
            resolve_claude_local_settings(env),
            "--dangerously-skip-permissions",
        ]
        if clean_model:
            args.extend(["--model", clean_model])
        if clean_effort:
            args.extend(["--effort", clean_effort])
        return args
    return []


def build_pane_run_command(
    launcher: LauncherSpec,
    env: Mapping[str, str],
    *,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    """Build the shell command line sent to `herdr pane run`."""
    if not launcher.command:
        raise ValueError(f"Launcher {launcher.name!r} has no pane_run command")
    clean_model, clean_effort = _validate_model_and_effort(launcher, model, effort)
    assignments: list[str] = []
    if launcher.forward_claude_env:
        for var in _CLAUDE_ENV_VARS:
            value = env.get(var, "").strip()
            if value:
                value = str(Path(value).expanduser().resolve())
                assignments.append(f"{var}={shlex.quote(value)}")
    for var in launcher.forward_env:
        value = env.get(var, "").strip()
        if value:
            assignments.append(f"{var}={shlex.quote(value)}")
    extra: list[str] = []
    if clean_model:
        extra.extend(["--model", shlex.quote(clean_model)])
    if clean_effort:
        extra.extend(["--effort", shlex.quote(clean_effort)])
    parts: list[str] = [*assignments, launcher.command]
    if extra:
        if launcher.selects_backend:
            parts.append("--")
        parts.extend(extra)
    return " ".join(parts)


def sanitize_agent_name(
    label: str,
    existing_names: set[str] | frozenset[str] = frozenset(),
    *,
    fallback: str = "lead",
) -> str:
    """Build a valid unique Herdr agent name matching `[a-z][a-z0-9_-]{0,31}`."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-_")
    if not slug or not slug[0].isalpha():
        slug = f"{fallback}-{slug}" if slug else fallback
    base = slug[:28]
    if base not in existing_names:
        return base
    for idx in range(2, 100):
        candidate = f"{base[: 28 - len(str(idx)) - 1]}-{idx}"
        if candidate not in existing_names:
            return candidate
    return f"{fallback}-{int(time.time()) % 10000}"


def _single_agent(spec: LauncherSpec) -> str | None:
    return spec.expected_agents[0] if len(spec.expected_agents) == 1 else None


def resolve_backend_agent(backend: str) -> str:
    """Map an `ai-agent` backend name to the Herdr agent kind it launches."""
    agent = AI_AGENT_BACKEND_AGENTS.get(backend)
    if agent is None:
        raise CliError(
            "AI_AGENT_UNKNOWN_BACKEND",
            f"ai-agent selected unsupported backend {backend!r}.",
            f"Expected one of: {', '.join(AI_AGENT_BACKEND_AGENTS)}. Update hcmd or ai-agent.",
            details={"backend": backend},
        )
    return agent


_REVIEW_SUBTAB_LABEL_RE = re.compile(r"(?i)^review[-_]?pr[-_]?(\d+)$")
_TICKET_DIR_RE = re.compile(r"(?i)^([a-z][a-z0-9]*-\d+)(?:$|[-_])")


def guard_space_label(label: str | None, cwd: str | None) -> None:
    """Reject `review-pr-<N>` as a Space label: that name is reserved for review sub-tabs.

    A PR review Space is labeled `<TICKET>-pr-<N>-review` (or `PR-<N>-review` without a
    ticket); review tooling reports the exact value, typically as a `space_label` field.
    """
    match = _REVIEW_SUBTAB_LABEL_RE.match((label or "").strip())
    if match is None:
        return
    pr_number = match.group(1)
    ticket_match = _TICKET_DIR_RE.match(Path(cwd).name) if cwd else None
    suggested = f"{ticket_match.group(1).upper()}-pr-{pr_number}-review" if ticket_match else None
    shown = (
        f"`{suggested}`"
        if suggested
        else f"`<TICKET>-pr-{pr_number}-review` (or `PR-{pr_number}-review` without a ticket)"
    )
    raise CliError(
        "RESERVED_REVIEW_LABEL",
        f"Space label {label!r} is reserved for a review sub-tab inside a ticket Space.",
        f"Label a PR review Space {shown}; copy the exact value from the `space_label` "
        "that your review tooling reports instead of composing one. "
        "To reach a Space that already exists, pass `--reuse <workspace>`.",
        exit_code=EXIT_USAGE,
        details={"label": label, "suggested_label": suggested},
    )


def plan_ensure(
    spaces: Sequence[SpaceSnapshot],
    *,
    label: str | None,
    cwd: str | None,
    launcher_name: str,
    on_existing: str | None = None,
    force_new: bool = False,
    reuse_target: str | None = None,
    panes_by_workspace: Mapping[str, Sequence[PaneInfo]] | None = None,
    read_detection: Callable[[str], str] | None = None,
    home_dir: str | None = None,
    realpath_fn: Callable[[str], str] = os.path.realpath,
    existing_agent_names: set[str] | frozenset[str] = frozenset(),
    dir_exists: Callable[[str], bool] = os.path.isdir,
    model: str | None = None,
    effort: str | None = None,
    max_session_agents: int = DEFAULT_MAX_SESSION_AGENTS,
    session_agents: int = 0,
) -> EnsurePlan:
    """Create a validated, idempotent plan for `ensure` without side effects.

    Launching a new AI agent (a new Space or a shell primary pane) must stay within the
    session-wide live AI agent cap; reusing a running agent is always allowed.
    """
    spec = LAUNCHERS.get(launcher_name)
    if spec is None:
        raise CliError(
            "INVALID_LAUNCHER",
            f"Unsupported launcher {launcher_name!r}.",
            f"Choose one of: {', '.join(LAUNCHERS)}.",
            exit_code=EXIT_USAGE,
        )
    clean_model, clean_effort = _validate_model_and_effort(spec, model, effort)

    if on_existing is not None and on_existing not in VALID_ON_EXISTING_POLICIES:
        raise CliError(
            "INVALID_ON_EXISTING",
            f"Unsupported --on-existing policy {on_existing!r}.",
            f"Choose one of: {', '.join(VALID_ON_EXISTING_POLICIES)}.",
            exit_code=EXIT_USAGE,
        )
    if force_new and on_existing is not None and on_existing != "new":
        raise CliError(
            "CONFLICTING_POLICY",
            f"Cannot combine --new with --on-existing {on_existing}.",
            "Use either `--on-existing new` (or `--new`) or another `--on-existing` mode.",
            exit_code=EXIT_USAGE,
        )
    policy = "new" if force_new else (on_existing or "reuse")

    clean_reuse = reuse_target.strip() if reuse_target and reuse_target.strip() else None
    existing: SpaceSnapshot | None = None
    norm_cwd: str | None = None
    derived_label = ""

    if clean_reuse is not None:
        if any((label, cwd)):
            raise CliError(
                "CONFLICTING_TARGET",
                "--reuse cannot be combined with --label or --cwd.",
                "Pass `--reuse <workspace>` with `--launcher` only.",
                exit_code=EXIT_USAGE,
            )
        if policy != "reuse":
            raise CliError(
                "CONFLICTING_POLICY",
                f"--reuse cannot be combined with --on-existing {policy}.",
                "Remove `--new` / `--on-existing` when passing `--reuse`.",
                exit_code=EXIT_USAGE,
            )
        existing = resolve_target(spaces, clean_reuse)
    else:
        if not cwd and not label:
            raise CliError(
                "MISSING_TARGET",
                "Specify --label, --cwd, or --reuse.",
                "Provide a target workspace or directory, "
                "e.g. `hcmd ensure --cwd ~/gh/my-project --label my-project`.",
                exit_code=EXIT_USAGE,
            )

        if cwd:
            norm_cwd = os.path.normpath(os.path.abspath(os.path.expanduser(cwd)))
            if not dir_exists(norm_cwd):
                raise CliError(
                    "CWD_NOT_FOUND",
                    f"Target directory does not exist: {norm_cwd}",
                    "Pass an existing directory to `--cwd`.",
                    exit_code=EXIT_DOMAIN,
                )

        derived_label = label or (Path(norm_cwd).name if norm_cwd else "")
        guard_space_label(derived_label, norm_cwd)
        if policy == "fail":
            find_result = find_matching_spaces(
                spaces,
                label=derived_label,
                cwd=norm_cwd,
                include_self=False,
                include_deleted=False,
                panes_by_workspace=panes_by_workspace,
                home_dir=home_dir,
                realpath_fn=realpath_fn,
            )
            if find_result.found:
                if read_detection is not None:
                    verified_spaces = verify_agent_busy(
                        [m.space for m in find_result.matches], read_detection
                    )
                    updated_matches = tuple(
                        replace(m, space=s)
                        for m, s in zip(find_result.matches, verified_spaces, strict=True)
                    )
                    find_result = replace(
                        find_result,
                        matches=updated_matches,
                        recommendation=compute_find_recommendation(updated_matches),
                    )
                summary_items = []
                for match in find_result.matches[:3]:
                    pane = match.space.primary_pane
                    agent_str = pane.agent_kind or "shell" if pane else "-"
                    status_str = pane.effective_status if pane else "none"
                    summary_items.append(
                        f"{match.space.workspace_id}:{match.space.label} [{agent_str}:{status_str}]"
                    )
                summary = ", ".join(summary_items)
                raise CliError(
                    "EXISTING_WORKSPACE_FOUND",
                    (
                        f"Found {len(find_result.matches)} existing workspace(s) "
                        f"(recommendation={find_result.recommendation}): {summary}."
                    ),
                    (
                        "Ask the user whether to reuse an existing workspace "
                        "(`hcmd ensure --reuse <workspace_id>` or `hcmd send <workspace_id>`), "
                        "or create a new one with `--on-existing new`."
                    ),
                    exit_code=EXIT_DOMAIN,
                    details=find_result.to_dict(),
                )
        elif policy == "reuse":
            find_result = find_matching_spaces(
                spaces,
                label=label,
                cwd=norm_cwd,
                include_self=False,
                include_deleted=False,
                panes_by_workspace=panes_by_workspace,
                home_dir=home_dir,
                realpath_fn=realpath_fn,
            )
            candidates = find_result.matches
            first_exact = next((m for m in candidates if is_primary_exact_match(m)), None)
            existing = first_exact.space if first_exact is not None else None

    if existing is not None:
        pane = existing.primary_pane
        existing_pane_id = pane.pane_id if pane else None
        if not spec.launches_agent:
            agent_action = "none"
        elif pane is None:
            raise CliError(
                "NO_PRIMARY_PANE",
                f"Workspace {existing.workspace_id} ({existing.label}) has no primary pane.",
                "Inspect the workspace tabs in Herdr before retrying.",
            )
        elif spec.accepts(pane.agent_kind):
            agent_action = "reuse"
        elif pane.agent_kind is None:
            agent_action = "launch"
        else:
            raise CliError(
                "OCCUPIED_BY_OTHER_AGENT",
                (
                    f"Primary pane {pane.pane_id} in {existing.label} already runs "
                    f"{pane.agent_kind!r}, not {spec.expected_label}."
                ),
                "Reuse the existing agent, or open a sibling tab manually if intentional.",
                details={
                    "workspace_id": existing.workspace_id,
                    "pane_id": pane.pane_id,
                    "running_agent": pane.agent_kind,
                    "expected_agent": _single_agent(spec),
                    "expected_agents": list(spec.expected_agents),
                },
            )
        if agent_action == "launch":
            _validate_agent_quota_caps(
                spec=spec,
                space_agents=0,
                max_space_agents=0,
                session_agents=session_agents,
                max_session_agents=max_session_agents,
            )
        return EnsurePlan(
            workspace_action="reuse",
            agent_action=agent_action,
            launcher=spec.name,
            expected_agent=(
                pane.agent_kind if agent_action == "reuse" and pane else _single_agent(spec)
            ),
            label=existing.label,
            cwd=pane.cwd if pane and pane.cwd else norm_cwd,
            existing_workspace_id=existing.workspace_id,
            existing_pane_id=existing_pane_id,
            agent_name=(
                pane.agent_name
                if pane and pane.agent_name
                else sanitize_agent_name(existing.label, existing_agent_names)
            ),
            model=clean_model,
            effort=clean_effort,
        )

    _validate_agent_quota_caps(
        spec=spec,
        space_agents=0,
        max_space_agents=0,
        session_agents=session_agents,
        max_session_agents=max_session_agents,
    )
    return EnsurePlan(
        workspace_action="create_cwd",
        agent_action="launch" if spec.launches_agent else "none",
        launcher=spec.name,
        expected_agent=_single_agent(spec),
        label=derived_label,
        cwd=norm_cwd,
        existing_workspace_id=None,
        existing_pane_id=None,
        agent_name=sanitize_agent_name(derived_label, existing_agent_names),
        model=clean_model,
        effort=clean_effort,
    )


def execute_ensure(
    plan: EnsurePlan,
    *,
    client: SnapshotClient,
    create_cwd: CreateCwdFn,
    run_pane: RunPaneFn,
    start_agent: StartAgentFn,
    env: Mapping[str, str],
    select_backend: SelectBackendFn | None = None,
    trust_workspace: TrustWorkspaceFn | None = None,
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
    pane_process_info: PaneProcessInfoFn | None = None,
    self_workspace_id: str | None = None,
    dry_run: bool = False,
    ready_timeout: float = 45.0,
    poll_interval: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> EnsureResult:
    """Execute an EnsurePlan idempotently, converging workspace and first-tab agent.

    For backend-selecting launchers (`ai-agent`), `select_backend` runs a read-only
    preflight before any workspace is created so quota failures surface fast and
    dry runs report the predicted agent kind.
    """
    spec = LAUNCHERS[plan.launcher]
    predicted_agent = plan.expected_agent
    if spec.selects_backend and plan.agent_action == "launch" and select_backend is not None:
        predicted_agent = resolve_backend_agent(select_backend())

    if dry_run:
        return EnsureResult(
            dry_run=True,
            workspace_action=plan.workspace_action,
            agent_action=plan.agent_action,
            launcher=plan.launcher,
            workspace_id=plan.existing_workspace_id,
            label=plan.label,
            tab_id=None,
            pane_id=plan.existing_pane_id,
            cwd=plan.cwd,
            agent_kind=predicted_agent,
            agent_status=None,
            agent_name=plan.agent_name,
        )

    created_meta: dict[str, Any] = {}
    if plan.workspace_action == "create_cwd":
        target_cwd = plan.cwd or os.getcwd()
        created_meta = create_cwd(plan.label, target_cwd)

    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
    target_space = _locate_ensured_space(spaces, plan, created_meta)
    if target_space is None or target_space.primary_pane is None:
        missing_label = str(created_meta.get("label") or plan.label)
        raise CliError(
            "ENSURE_SPACE_MISSING",
            f"Could not locate ensured workspace {missing_label!r} in Herdr snapshot.",
            "Run `hcmd status` to inspect created workspaces.",
        )

    pane = target_space.primary_pane
    if not spec.launches_agent:
        return _build_ensure_result(plan, target_space, agent_action="none")

    if spec.accepts(pane.agent_kind):
        return _build_ensure_result(plan, target_space, agent_action="reuse")

    if pane.agent_kind is not None:
        raise CliError(
            "OCCUPIED_BY_OTHER_AGENT",
            (
                f"Primary pane {pane.pane_id} already runs {pane.agent_kind!r}, "
                f"expected {spec.expected_label}."
            ),
            "Inspect the pane before launching another agent.",
            details={"workspace_id": target_space.workspace_id, "pane_id": pane.pane_id},
        )

    if pane_process_info is not None and plan.workspace_action == "reuse":
        try:
            proc_info = pane_process_info(pane.pane_id)
        except CliError:
            proc_info = None
        fg_state, fg_agents, fg_summary = classify_pane_foreground_process(proc_info)
        if fg_state == "agent_starting":
            if any(spec.accepts(kind) for kind in fg_agents):
                settled = _wait_for_launched_agent(
                    client=client,
                    workspace_id=target_space.workspace_id,
                    expected_agents=spec.expected_agents,
                    self_workspace_id=self_workspace_id,
                    timeout=ready_timeout,
                    poll_interval=poll_interval,
                    sleep_fn=sleep_fn,
                    read_pane=read_pane,
                    send_keys=send_keys,
                )
                return _build_ensure_result(plan, settled, agent_action="reuse")
            raise CliError(
                "OCCUPIED_BY_OTHER_AGENT",
                (
                    f"Primary pane {pane.pane_id} is already starting "
                    f"{'/'.join(fg_agents)!r} ({fg_summary}), not {spec.expected_label}."
                ),
                f"Inspect the pane with `hcmd peek {target_space.workspace_id}` before retrying.",
                details={
                    "workspace_id": target_space.workspace_id,
                    "pane_id": pane.pane_id,
                    "starting_agents": list(fg_agents),
                    "foreground_process": fg_summary,
                },
            )
        if fg_state == "busy_other":
            raise CliError(
                "PANE_BUSY",
                (
                    f"Primary pane {pane.pane_id} is busy running {fg_summary!r}, "
                    "not at an idle shell prompt."
                ),
                (
                    f"Inspect it with `hcmd peek {target_space.workspace_id}` "
                    "or create a new workspace with `--on-existing new`."
                ),
                details={
                    "workspace_id": target_space.workspace_id,
                    "pane_id": pane.pane_id,
                    "foreground_process": fg_summary,
                },
            )

    launch_cwd = pane.cwd or str(created_meta.get("cwd") or plan.cwd or "")
    if trust_workspace is not None and launch_cwd:
        trust_workspace(launch_cwd, spec.expected_agents, env)

    if spec.mode == "agent_start":
        live_names = collect_live_agent_names(raw_snap)
        agent_name = sanitize_agent_name(target_space.label, live_names)
        assert spec.agent_kind is not None
        timeout_ms = max(4000, min(300000, int(ready_timeout * 1000)))
        start_agent(
            agent_name,
            spec.agent_kind,
            pane.pane_id,
            build_agent_start_args(spec, env, model=plan.model, effort=plan.effort),
            timeout_ms=timeout_ms,
        )
        refreshed = parse_snapshot(client.snapshot(), self_workspace_id=self_workspace_id)
        final_space = _locate_ensured_space(
            refreshed,
            plan,
            {"workspace_id": target_space.workspace_id},
        )
        return _build_ensure_result(plan, final_space or target_space, agent_action="launch")

    cmd = build_pane_run_command(spec, env, model=plan.model, effort=plan.effort)
    run_pane(pane.pane_id, cmd)
    settled = _wait_for_launched_agent(
        client=client,
        workspace_id=target_space.workspace_id,
        expected_agents=spec.expected_agents,
        self_workspace_id=self_workspace_id,
        timeout=ready_timeout,
        poll_interval=poll_interval,
        sleep_fn=sleep_fn,
        read_pane=read_pane,
        send_keys=send_keys,
    )
    return _build_ensure_result(plan, settled, agent_action="launch")


def _locate_ensured_space(
    spaces: Sequence[SpaceSnapshot],
    plan: EnsurePlan,
    created_meta: Mapping[str, Any],
) -> SpaceSnapshot | None:
    wid = created_meta.get("workspace_id") or plan.existing_workspace_id
    if isinstance(wid, str) and wid:
        for space in spaces:
            if space.workspace_id == wid:
                return space
    cwd = created_meta.get("cwd") or plan.cwd
    norm_cwd = os.path.normpath(os.path.abspath(cwd)) if isinstance(cwd, str) and cwd else None
    raw_label = created_meta.get("label")
    lookup_label = raw_label if isinstance(raw_label, str) and raw_label else (plan.label or None)
    found = find_matching_spaces(
        spaces,
        label=lookup_label,
        cwd=norm_cwd,
        include_self=True,
        include_deleted=True,
    )
    matches = found.matches
    return matches[0].space if matches else None


def detect_startup_overlay(text: str) -> bool:
    """Return True when terminal text shows a dismissible startup overlay (e.g. `ay` banner)."""
    cleaned = strip_ansi(text)
    return any(pattern.search(cleaned) for pattern in _OVERLAY_PATTERNS)


def _dismiss_startup_overlay_if_present(
    *,
    pane_id: str,
    agent_kind: str | None,
    read_pane: ReadPaneFn | None,
    send_keys: SendKeysFn | None,
    sleep_fn: Callable[[float], None],
    max_attempts: int = 2,
) -> bool:
    """Dismiss an `ay` startup overlay (`esc to dismiss`) if visible before prompting."""
    if agent_kind != "agy" or read_pane is None or send_keys is None:
        return False
    dismissed = False
    for _ in range(max_attempts):
        try:
            read = read_pane(pane_id, has_agent=True, source="visible", lines=25)
        except CliError:
            break
        if not detect_startup_overlay(str(read.get("text") or "")):
            break
        try:
            send_keys(pane_id, ("esc",))
        except CliError:
            break
        dismissed = True
        sleep_fn(0.4)
    return dismissed


def _check_launched_agent_ready(
    *,
    pane: PaneInfo,
    read_pane: ReadPaneFn | None,
    send_keys: SendKeysFn | None,
    sleep_fn: Callable[[float], None],
    agy_ready_streak: int,
) -> tuple[bool, int]:
    """Return (is_ready, next_agy_ready_streak) for a newly launched agent pane."""
    if not (pane.interactive_ready or pane.raw_status in {"idle", "done"}):
        return False, 0
    if pane.agent_kind != "agy" or read_pane is None:
        return True, agy_ready_streak
    if pane.interactive_ready:
        _dismiss_startup_overlay_if_present(
            pane_id=pane.pane_id,
            agent_kind=pane.agent_kind,
            read_pane=read_pane,
            send_keys=send_keys,
            sleep_fn=sleep_fn,
        )
        return True, agy_ready_streak
    try:
        vis = str(
            read_pane(pane.pane_id, has_agent=True, source="visible", lines=25).get("text") or ""
        )
    except CliError:
        return False, 0
    if detect_startup_overlay(vis):
        if send_keys is not None:
            try:
                send_keys(pane.pane_id, ("esc",))
            except CliError:
                pass
        return False, 0
    if is_agy_prompt_ready(vis):
        next_streak = agy_ready_streak + 1
        return next_streak >= 2, next_streak
    return False, 0


def _wait_for_launched_agent(
    *,
    client: SnapshotClient,
    workspace_id: str,
    expected_agents: tuple[str, ...],
    self_workspace_id: str | None,
    timeout: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
) -> SpaceSnapshot:
    deadline = time.monotonic() + timeout
    expected_label = " or ".join(expected_agents)
    last_space: SpaceSnapshot | None = None
    agy_ready_streak = 0
    while True:
        spaces = parse_snapshot(client.snapshot(), self_workspace_id=self_workspace_id)
        space = next((s for s in spaces if s.workspace_id == workspace_id), None)
        if space is not None and space.primary_pane is not None:
            last_space = space
            pane = space.primary_pane
            if pane.agent_kind in expected_agents:
                if pane.raw_status == "blocked":
                    raise CliError(
                        "AGENT_STARTUP_BLOCKED",
                        (
                            f"Launched agent {pane.agent_kind} is blocked at startup "
                            f"in {pane.pane_id}."
                        ),
                        f"Inspect it with `hcmd peek {workspace_id}`.",
                        details={"workspace_id": workspace_id, "pane_id": pane.pane_id},
                    )
                pane_info = PaneInfo(
                    pane_id=pane.pane_id,
                    tab_id=space.primary_tab_id or "",
                    workspace_id=workspace_id,
                    index=0,
                    is_primary=True,
                    is_self=space.is_self,
                    cwd=pane.cwd,
                    foreground_cwd=pane.foreground_cwd,
                    cwd_exists=pane.cwd_exists,
                    agent_kind=pane.agent_kind,
                    agent_name=pane.agent_name,
                    raw_status=pane.raw_status,
                    effective_status=pane.effective_status,
                    interactive_ready=pane.interactive_ready,
                    session_id=pane.session_id,
                    revision=pane.revision,
                )
                ready, agy_ready_streak = _check_launched_agent_ready(
                    pane=pane_info,
                    read_pane=read_pane,
                    send_keys=send_keys,
                    sleep_fn=sleep_fn,
                    agy_ready_streak=agy_ready_streak,
                )
                if ready:
                    return space
            else:
                agy_ready_streak = 0
        else:
            agy_ready_streak = 0
        if time.monotonic() >= deadline:
            raise CliError(
                "AGENT_READY_TIMEOUT",
                (
                    f"Timed out after {timeout:.0f}s waiting for {expected_label} "
                    f"in workspace {workspace_id}."
                ),
                f"Inspect the pane with `hcmd peek {workspace_id}` before retrying.",
                details={
                    "workspace_id": workspace_id,
                    "pane_id": last_space.primary_pane.pane_id
                    if last_space and last_space.primary_pane
                    else None,
                },
            )
        sleep_fn(poll_interval)


def _build_ensure_result(
    plan: EnsurePlan,
    space: SpaceSnapshot,
    *,
    agent_action: str,
) -> EnsureResult:
    pane = space.primary_pane
    return EnsureResult(
        dry_run=False,
        workspace_action=plan.workspace_action,
        agent_action=agent_action,
        launcher=plan.launcher,
        workspace_id=space.workspace_id,
        label=space.label,
        tab_id=space.primary_tab_id,
        pane_id=pane.pane_id if pane else None,
        cwd=pane.cwd if pane else plan.cwd,
        agent_kind=pane.agent_kind if pane else None,
        agent_status=pane.effective_status if pane else None,
        agent_name=pane.agent_name if pane else plan.agent_name,
    )


def validate_send(space: SpaceSnapshot, *, prompt: str, force: bool) -> None:
    """Validate that a workspace's first-tab agent can safely accept a prompt."""
    if not prompt.strip():
        raise CliError(
            "EMPTY_PROMPT",
            "Prompt text cannot be empty.",
            "Pass non-empty text via --prompt or stdin (`--prompt -`).",
            exit_code=EXIT_USAGE,
        )
    if space.is_self and not force:
        raise CliError(
            "CANNOT_SEND_TO_SELF",
            f"Refusing to send a prompt to the caller's own workspace ({space.workspace_id}).",
            "Target a worker workspace instead, or pass --force if intentional.",
        )
    pane = space.primary_pane
    if pane is None or pane.agent_kind is None:
        raise CliError(
            "NO_AGENT",
            f"Workspace {space.workspace_id} ({space.label}) has no agent in its first tab.",
            "Launch an agent first with `hcmd ensure`.",
        )
    if pane.effective_status == "blocked":
        raise CliError(
            "AGENT_BLOCKED",
            f"Agent in {space.label} ({pane.pane_id}) is blocked waiting for approval or input.",
            f"Inspect the dialog with `hcmd peek {space.workspace_id}` first.",
            details={"workspace_id": space.workspace_id, "pane_id": pane.pane_id},
        )
    if pane.effective_status in {"working", "busy_bg"} and not force:
        raise CliError(
            "AGENT_BUSY",
            (f"Agent in {space.label} ({pane.pane_id}) is currently {pane.effective_status}."),
            (
                "Check progress with `hcmd status` / `hcmd digest` "
                "(or `hcmd wait` if explicitly waiting), or pass --force."
            ),
            details={"workspace_id": space.workspace_id, "pane_id": pane.pane_id},
        )


_COMMANDER_IDENTITY_PREFIX_RE = re.compile(
    r"^\s*\[(?:herdr\s+)?commander(?:\b|\s*[→>-])",
    re.IGNORECASE | re.MULTILINE,
)


def prompt_claims_commander_identity(prompt: str) -> bool:
    """Return True when a prompt carries a `[Commander ...]` or `[Herdr Commander ...]` header."""
    return bool(_COMMANDER_IDENTITY_PREFIX_RE.search(prompt))


def validate_send_provenance(
    *,
    prompt: str,
    kickoff: bool,
    force: bool,
    require_commander: bool,
    sender_whoami: WhoamiResult,
) -> None:
    """Guard against impersonated Commander prompts or unauthorized Commander relays."""
    if require_commander and not sender_whoami.is_commander_pane:
        cmd = sender_whoami.active_commander
        active_desc = (
            f"active Commander is {cmd.label or cmd.workspace_id} "
            f"({cmd.workspace_id}, pane {cmd.pane_id})"
            if sender_whoami.commander_live and cmd is not None
            else "no live Commander is registered"
        )
        raise CliError(
            "NOT_ACTIVE_COMMANDER",
            (
                f"Refusing --require-commander send from {sender_whoami.role} "
                f"({sender_whoami.pane_id or 'external'}); {active_desc}."
            ),
            "Run from the active registered Commander pane (check `hcmd commander status`).",
            details={
                "sender_role": sender_whoami.role,
                "sender_workspace_id": sender_whoami.workspace_id,
                "sender_pane_id": sender_whoami.pane_id,
                "active_commander_pane_id": cmd.pane_id if cmd else None,
            },
        )
    if (
        sender_whoami.commander_live
        and sender_whoami.active_commander is not None
        and not sender_whoami.is_commander_pane
        and not force
        and (kickoff or prompt_claims_commander_identity(prompt))
    ):
        cmd = sender_whoami.active_commander
        raise CliError(
            "COMMANDER_IMPERSONATION_BLOCKED",
            (
                f"Refusing Commander-labeled/kickoff prompt from non-Commander "
                f"{sender_whoami.role} ({sender_whoami.pane_id or 'external'}); active Commander "
                f"is {cmd.label or cmd.workspace_id} ({cmd.workspace_id}, pane {cmd.pane_id})."
            ),
            (
                "Send from the active Commander pane, omit the `[Commander ...]` / `--kickoff` "
                "header for ordinary cross-Space sends, or pass `--force` if intentional."
            ),
            details={
                "sender_role": sender_whoami.role,
                "sender_workspace_id": sender_whoami.workspace_id,
                "sender_pane_id": sender_whoami.pane_id,
                "active_commander_workspace_id": cmd.workspace_id,
                "active_commander_pane_id": cmd.pane_id,
                "kickoff": kickoff,
            },
        )


def build_send_audit_entry(
    *,
    space: SpaceSnapshot,
    prompt: str,
    sender_whoami: WhoamiResult,
    kickoff: bool,
    force: bool,
    auto_action: str | None,
    outcome: str,
    error_code: str | None = None,
    sender_pid: int | None = None,
    sender_ppid: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a compact provenance audit entry for `send-audit.jsonl`."""
    pane = space.primary_pane
    cmd = sender_whoami.active_commander
    preview = " ".join(prompt.split())[:160]
    entry: dict[str, Any] = {
        "ts": _iso_now(now),
        "target_workspace_id": space.workspace_id,
        "target_label": space.label,
        "target_pane_id": pane.pane_id if pane else None,
        "target_agent_kind": pane.agent_kind if pane else None,
        "sender_workspace_id": sender_whoami.workspace_id,
        "sender_tab_id": sender_whoami.tab_id,
        "sender_pane_id": sender_whoami.pane_id,
        "sender_role": sender_whoami.role,
        "sender_pid": sender_pid if sender_pid is not None else os.getpid(),
        "sender_ppid": sender_ppid if sender_ppid is not None else os.getppid(),
        "active_commander_workspace_id": cmd.workspace_id if cmd else None,
        "active_commander_pane_id": cmd.pane_id if cmd else None,
        "sender_is_active_commander": sender_whoami.is_commander_pane,
        "kickoff": kickoff,
        "force": force,
        "auto_action": auto_action,
        "prompt_chars": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
        "prompt_preview": preview,
        "outcome": outcome,
    }
    if error_code is not None:
        entry["error_code"] = error_code
    return entry


def build_commander_kickoff_envelope(
    *,
    space: SpaceSnapshot,
    commander_workspace_id: str | None = None,
    commander_pane_id: str | None = None,
    context_notes: Sequence[str] = (),
) -> str:
    """Build the minimal 6-10 line kickoff envelope prepended by `hcmd send --kickoff`."""
    commander_ref = commander_workspace_id or "unknown"
    pane_suffix = f" [pane {commander_pane_id}]" if commander_pane_id else ""
    lines = [
        "[Herdr Commander Kickoff]",
        (
            f"Role: You are the Herdr Space Lead (tabs[0]) of {space.workspace_id} "
            f"({space.label}), delegated by Herdr Commander ({commander_ref}){pane_suffix}."
        ),
        (
            "Human-in-the-loop: The user may inspect or reply directly in Tab 1; keep Tab 1 "
            "summaries self-contained and decision-first for both the user and `hcmd digest`."
        ),
        (
            "Delegation: Use `hcmd tab` for heavy/parallel work, keep "
            "same-worktree writes single-writer, close created sub-tabs when done, and never "
            "close `tabs[0]`."
        ),
        (
            "Boundaries: Perform external mutations (git push, PR merge, issue tracker updates) "
            "only when explicitly authorized in the Objective or user reply."
        ),
    ]
    for note in context_notes:
        clean_note = note.strip()
        if clean_note:
            lines.append(f"Context: {clean_note}")
    lines.append(
        "Reporting: Persist decisive evidence to files (not screen-only) and end your "
        "final/blocked Tab 1 response with concise Status / Summary / Evidence / Decision / Next "
        "(`- Status: <done | blocked>`, `- Summary:`, `- Evidence:`, `- Decision / Next:`)."
    )
    return "\n".join(lines)


def compose_send_prompt(
    prompt: str,
    *,
    space: SpaceSnapshot,
    kickoff: bool = False,
    commander_workspace_id: str | None = None,
    commander_pane_id: str | None = None,
    context_notes: Sequence[str] = (),
) -> str:
    """Return raw `prompt` unchanged unless `kickoff=True`, which prepends the envelope."""
    if not prompt.strip():
        raise CliError(
            "EMPTY_PROMPT",
            "Prompt text cannot be empty.",
            "Pass non-empty text via --prompt or stdin (`--prompt -`).",
            exit_code=EXIT_USAGE,
        )
    if not kickoff:
        return prompt
    envelope = build_commander_kickoff_envelope(
        space=space,
        commander_workspace_id=commander_workspace_id,
        commander_pane_id=commander_pane_id,
        context_notes=context_notes,
    )
    return f"{envelope}\n\n{prompt}"


def _verify_send_submission(
    *,
    workspace_id: str,
    pane: PaneInfo,
    prompt: str,
    client: SnapshotClient | None,
    send_keys: SendKeysFn | None,
    submit_window: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    read_pane: ReadPaneFn | None = None,
) -> None:
    """Confirm a no-wait paste-prone prompt left the input box of an idle agent pane."""
    if (
        client is None
        or send_keys is None
        or pane.agent_kind is None
        or pane.raw_status not in {"idle", "done"}
        or not prompt_needs_submit_check(prompt)
    ):
        return
    if pane.agent_kind == "agy":
        if read_pane is None or pane.raw_status != "idle":
            return
        try:
            vis = str(
                read_pane(pane.pane_id, has_agent=True, source="visible", lines=25).get("text")
                or ""
            )
        except CliError:
            return
        has_draft, _ = has_non_empty_prompt_buffer(vis, "agy")
        if not has_draft:
            return
    after, accepted = _confirm_prompt_submitted(
        client=client,
        workspace_id=workspace_id,
        pane_id=pane.pane_id,
        pre_status=pane.raw_status,
        send_keys=send_keys,
        window=submit_window,
        poll_interval=poll_interval,
        sleep_fn=sleep_fn,
    )
    # A pane that was already `done` cannot be told apart from a fast finished turn, so
    # only an `idle` pane that stays `idle` is reported as an unsubmitted prompt.
    if (
        not accepted
        and pane.raw_status == "idle"
        and after is not None
        and after.raw_status == "idle"
    ):
        raise _prompt_not_submitted_error(
            workspace_id=workspace_id,
            pane_id=pane.pane_id,
            agent_kind=pane.agent_kind,
            detail="pane stayed idle after the paste and Enter retries",
        )


def execute_send(
    space: SpaceSnapshot,
    *,
    prompt: str,
    wait: bool,
    timeout: float,
    force: bool,
    dry_run: bool,
    prompt_fn: PromptAgentFn,
    kickoff: bool = False,
    client: SnapshotClient | None = None,
    send_keys: SendKeysFn | None = None,
    read_pane: ReadPaneFn | None = None,
    submit_window: float = _SUBMIT_WINDOW_CAP,
    poll_interval: float = 0.4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SendResult:
    """Validate and send a prompt to a workspace's first-tab agent.

    With `client` and `send_keys`, a no-wait multiline prompt is verified to have
    started a turn, pressing Enter if the bracketed paste swallowed it.
    """
    validate_send(space, prompt=prompt, force=force)
    assert space.primary_pane is not None
    assert space.primary_pane.agent_kind is not None
    pane = space.primary_pane

    if dry_run:
        return SendResult(
            dry_run=True,
            workspace_id=space.workspace_id,
            label=space.label,
            pane_id=pane.pane_id,
            agent_kind=pane.agent_kind,
            agent_status=pane.effective_status,
            waited=wait,
            settled_status=None,
            prompt_chars=len(prompt),
            kickoff=kickoff,
        )

    timeout_ms = int(timeout * 1000) if wait else None
    result = prompt_fn(pane.pane_id, prompt, wait=wait, timeout_ms=timeout_ms)
    if not wait:
        _verify_send_submission(
            workspace_id=space.workspace_id,
            pane=pane,
            prompt=prompt,
            client=client,
            send_keys=send_keys,
            submit_window=submit_window,
            poll_interval=poll_interval,
            sleep_fn=sleep_fn,
            read_pane=read_pane,
        )
    settled = result.get("agent_status") or result.get("status")
    return SendResult(
        dry_run=False,
        workspace_id=space.workspace_id,
        label=space.label,
        pane_id=pane.pane_id,
        agent_kind=pane.agent_kind,
        agent_status=pane.effective_status,
        waited=wait,
        settled_status=str(settled) if isinstance(settled, str) else None,
        prompt_chars=len(prompt),
        kickoff=kickoff,
    )


def match_wait_targets(
    spaces: Sequence[SpaceSnapshot],
    *,
    until: frozenset[str],
    workspace: str | None,
    workers_only: bool,
) -> tuple[list[SpaceSnapshot], list[SpaceSnapshot]]:
    """Return (watched_spaces, matched_spaces) for `wait`."""
    if workspace is not None:
        watched = [resolve_target(spaces, workspace)]
    elif workers_only:
        watched = [s for s in spaces if not s.is_self]
    else:
        watched = list(spaces)

    matched: list[SpaceSnapshot] = []
    for space in watched:
        pane = space.primary_pane
        effective = pane.effective_status if pane else space.attention
        if effective in until or space.attention in until:
            matched.append(space)
    return watched, matched


def _collect_watched_pane_ids(
    raw_snap: dict[str, Any],
    watched_spaces: Sequence[SpaceSnapshot],
    *,
    include_subtabs: bool,
) -> list[str]:
    if not include_subtabs:
        return [s.primary_pane.pane_id for s in watched_spaces if s.primary_pane is not None]
    watched_ids = {s.workspace_id for s in watched_spaces}
    pane_ids: list[str] = []
    for wid in watched_ids:
        for tab in parse_workspace_tabs(raw_snap, wid):
            for pane in tab.panes:
                pane_ids.append(pane.pane_id)
    return pane_ids


def _is_self_pane_update_event(event: Mapping[str, Any], self_workspace_id: str | None) -> bool:
    if not self_workspace_id:
        return False
    ev_type = event.get("event") or event.get("type") or ""
    if ev_type != "pane.updated":
        return False
    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    ev_ws = data.get("workspace_id")
    ev_pane = data.get("pane_id")
    if ev_ws == self_workspace_id:
        return True
    return isinstance(ev_pane, str) and ev_pane.startswith(f"{self_workspace_id}:")


def _extract_event_workspace_id(event: Mapping[str, Any]) -> str | None:
    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    ev_ws = data.get("workspace_id")
    if isinstance(ev_ws, str) and ev_ws:
        return ev_ws
    ev_pane = data.get("pane_id")
    if isinstance(ev_pane, str) and ":" in ev_pane:
        prefix = ev_pane.split(":", 1)[0]
        if prefix:
            return prefix
    return None


def _is_irrelevant_pane_update_event(
    event: Mapping[str, Any],
    watched_ws_ids: frozenset[str],
    self_workspace_id: str | None,
) -> bool:
    ev_type = event.get("event") or event.get("type") or ""
    if ev_type != "pane.updated":
        return False
    if _is_self_pane_update_event(event, self_workspace_id):
        return True
    ev_ws = _extract_event_workspace_id(event)
    if ev_ws is not None and ev_ws not in watched_ws_ids:
        return True
    return False


def execute_wait(
    *,
    client: WaitClient,
    until: Sequence[str],
    workspace: str | None,
    workers_only: bool,
    timeout: float,
    verify_busy: bool,
    self_workspace_id: str | None,
) -> WaitResult:
    """Wait via Herdr socket events until any watched first-tab reaches target state."""
    result, _cursor, _warnings = execute_wait_with_cursor(
        client=client,
        until=until,
        workspace=workspace,
        workers_only=workers_only,
        timeout=timeout,
        verify_busy=verify_busy,
        self_workspace_id=self_workspace_id,
    )
    return result


def execute_wait_with_cursor(
    *,
    client: WaitClient,
    until: Sequence[str],
    workspace: str | None,
    workers_only: bool,
    timeout: float,
    verify_busy: bool,
    self_workspace_id: str | None,
    since_last: bool = False,
    prev_cursor: DigestCursor | None = None,
    cursor_scope: str = "default",
    changes_only: bool = False,
    include_subtabs: bool = False,
    stop_when_idle: bool = False,
    allow_timeout: bool = False,
    emit_digest: bool = False,
    compact: bool = False,
    peek_lines: int = 40,
    peek_source: str = "recent-unwrapped",
    max_peek_chars: int | None = None,
    read_pane: ReadPaneFn | None = None,
    debounce_seconds: float = 0.25,
    sleep_fn: Callable[[float], None] = time.sleep,
    transitions_only: bool = False,
    settle_window: float = 0.0,
    wait_subtabs_done: bool = False,
    wake_policy: str = "all",
    read_transcript_lines: ReadTranscriptLinesFn | None = None,
) -> tuple[WaitResult, DigestCursor | None, list[str]]:
    """Wait via Herdr socket events with optional delta cursor, sub-tab watch, and digest."""
    if wake_policy not in VALID_WAKE_POLICIES:
        raise CliError(
            "INVALID_WAKE_POLICY",
            f"Unsupported wake policy {wake_policy!r}.",
            f"Choose one of: {', '.join(VALID_WAKE_POLICIES)}.",
            exit_code=EXIT_USAGE,
        )
    start = time.monotonic()
    deadline = start + timeout
    until_tuple = tuple(until)
    until_set = frozenset(until_tuple)
    warnings: list[str] = []
    delta_mode = bool(since_last or changes_only)
    effective_read_pane: ReadPaneFn = read_pane or (lambda pid, **_kw: {"pane_id": pid, "text": ""})
    effective_peek_lines = peek_lines if (emit_digest or read_pane is not None) else 0

    def _has_urgent_blocker(digest_res: DigestResult) -> bool:
        return any(
            entry.change_reason in {"newly_blocked", "subtab_blocked"}
            or entry.space.attention == "blocked"
            or entry.space.sub_tabs.any_blocked
            for entry in digest_res.entries
        )

    def evaluate_spaces() -> tuple[dict[str, Any], list[SpaceSnapshot], list[SpaceSnapshot]]:
        raw_snap = client.snapshot()
        spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
        if verify_busy:
            spaces = verify_agent_busy(spaces, client.read_detection)
            if include_subtabs or stop_when_idle:
                spaces = verify_subtabs_agent_busy(raw_snap, spaces, client.read_detection)
        watched, matched = match_wait_targets(
            spaces,
            until=until_set,
            workspace=workspace,
            workers_only=workers_only,
        )
        if include_subtabs and "blocked" in until_set:
            matched_ids = {s.workspace_id for s in matched}
            for space in watched:
                if space.sub_tabs.any_blocked and space.workspace_id not in matched_ids:
                    matched.append(space)
                    matched_ids.add(space.workspace_id)
        return raw_snap, watched, matched

    def build_digest_for_spaces(
        watched: Sequence[SpaceSnapshot],
        baseline: DigestCursor | None,
        *,
        force_since_last: bool,
    ) -> tuple[DigestResult, DigestCursor]:
        res, next_cur, warn_list = execute_digest_with_cursor(
            watched,
            read_pane=effective_read_pane,
            include_all=False,
            include_idle=False,
            workspace=workspace,
            peek_lines=effective_peek_lines,
            peek_source=peek_source,
            compact=compact,
            max_peek_chars=max_peek_chars,
            since_last=force_since_last,
            prev_cursor=baseline,
            cursor_scope=cursor_scope,
            ignore_output_updates=transitions_only,
            wait_subtabs_done=wait_subtabs_done,
            read_transcript_lines=read_transcript_lines,
        )
        warnings.extend(warn_list)
        return res, next_cur

    raw_snap, watched, matched = evaluate_spaces()
    active_cursor: DigestCursor | None = prev_cursor

    if delta_mode:
        if since_last and prev_cursor is not None:
            digest_res, next_cur = build_digest_for_spaces(
                watched, prev_cursor, force_since_last=True
            )
            if digest_res.changed:
                if (
                    wake_policy == "urgent-only"
                    and not _has_urgent_blocker(digest_res)
                    and has_active_work(watched)
                ):
                    pass
                else:
                    changed_spaces = tuple(entry.space for entry in digest_res.entries)
                    return (
                        WaitResult(
                            until=until_tuple,
                            matched=changed_spaces,
                            elapsed_seconds=time.monotonic() - start,
                            from_initial_snapshot=True,
                            reason="changed",
                            timed_out=False,
                            digest=digest_res if emit_digest else None,
                        ),
                        next_cur,
                        warnings,
                    )
            else:
                active_cursor = next_cur
        else:
            # Establish initial baseline without firing on already-settled workspaces.
            _, active_cursor = build_digest_for_spaces(watched, None, force_since_last=True)

        if stop_when_idle and not has_active_work(watched):
            idle_digest = None
            if emit_digest:
                idle_digest = DigestResult(
                    total_workspaces=len(watched),
                    counts={},
                    sub_tabs_blocked_count=sum(1 for s in watched if s.sub_tabs.any_blocked),
                    entries=(),
                    peek_lines=effective_peek_lines,
                    include_all=False,
                    has_active_work=False,
                    since_last=since_last,
                    changed=False,
                    compact=compact,
                    cursor_scope=cursor_scope if since_last else None,
                )
            return (
                WaitResult(
                    until=until_tuple,
                    matched=(),
                    elapsed_seconds=time.monotonic() - start,
                    from_initial_snapshot=True,
                    reason="no_active_work",
                    timed_out=False,
                    digest=idle_digest,
                ),
                active_cursor,
                warnings,
            )
    else:
        if matched:
            digest_res = None
            if emit_digest:
                digest_res, active_cursor = build_digest_for_spaces(
                    watched, prev_cursor, force_since_last=since_last
                )
            return (
                WaitResult(
                    until=until_tuple,
                    matched=tuple(matched),
                    elapsed_seconds=time.monotonic() - start,
                    from_initial_snapshot=True,
                    reason="matched",
                    timed_out=False,
                    digest=digest_res,
                ),
                active_cursor,
                warnings,
            )
        if stop_when_idle and not has_active_work(watched):
            return (
                WaitResult(
                    until=until_tuple,
                    matched=(),
                    elapsed_seconds=time.monotonic() - start,
                    from_initial_snapshot=True,
                    reason="no_active_work",
                    timed_out=False,
                    digest=None,
                ),
                active_cursor,
                warnings,
            )

    last_pane_update_eval = 0.0
    pending_settle_deadline: float | None = None
    pending_change_digest: tuple[DigestResult, DigestCursor] | None = None
    while True:
        effective_deadline = (
            pending_settle_deadline if pending_settle_deadline is not None else deadline
        )
        if time.monotonic() >= effective_deadline:
            break
        pane_ids = sorted(
            set(_collect_watched_pane_ids(raw_snap, watched, include_subtabs=include_subtabs))
        )
        subscribed_set = set(pane_ids)
        watched_ws_ids = frozenset(s.workspace_id for s in watched)
        resubscribe = False

        for event in client.subscribe_events(pane_ids, deadline=effective_deadline):
            if _is_irrelevant_pane_update_event(event, watched_ws_ids, self_workspace_id):
                continue
            ev_type = event.get("event") or event.get("type") or ""
            if ev_type == "pane.updated" and debounce_seconds > 0:
                now_mono = time.monotonic()
                since_eval = now_mono - last_pane_update_eval
                if last_pane_update_eval > 0.0 and since_eval < debounce_seconds:
                    remaining_wait = min(
                        debounce_seconds - since_eval,
                        max(0.0, effective_deadline - now_mono),
                    )
                    if remaining_wait > 0:
                        sleep_fn(remaining_wait)
                last_pane_update_eval = time.monotonic()

            raw_snap, watched, matched = evaluate_spaces()
            if delta_mode:
                digest_res, next_cur = build_digest_for_spaces(
                    watched, active_cursor, force_since_last=True
                )
                if digest_res.changed:
                    if (
                        wake_policy == "urgent-only"
                        and not _has_urgent_blocker(digest_res)
                        and has_active_work(watched)
                    ):
                        # Keep active_cursor pinned until all workers finish or a blocker arrives.
                        pass
                    else:
                        if (
                            settle_window > 0.0
                            and not _has_urgent_blocker(digest_res)
                            and has_active_work(watched)
                            and (
                                pending_settle_deadline is None
                                or time.monotonic() < pending_settle_deadline
                            )
                        ):
                            pending_change_digest = (digest_res, next_cur)
                            if pending_settle_deadline is None:
                                pending_settle_deadline = min(
                                    deadline, time.monotonic() + settle_window
                                )
                                if time.monotonic() < pending_settle_deadline:
                                    resubscribe = True
                                    break
                            else:
                                watched_ws_ids = frozenset(s.workspace_id for s in watched)
                                updated_pane_ids = set(
                                    _collect_watched_pane_ids(
                                        raw_snap, watched, include_subtabs=include_subtabs
                                    )
                                )
                                if updated_pane_ids - subscribed_set:
                                    resubscribe = True
                                    break
                                continue
                        changed_spaces = tuple(entry.space for entry in digest_res.entries)
                        return (
                            WaitResult(
                                until=until_tuple,
                                matched=changed_spaces,
                                elapsed_seconds=time.monotonic() - start,
                                from_initial_snapshot=False,
                                reason="changed",
                                timed_out=False,
                                digest=digest_res if emit_digest else None,
                            ),
                            next_cur,
                            warnings,
                        )
                elif pending_change_digest is None:
                    active_cursor = next_cur
                    if stop_when_idle and not has_active_work(watched):
                        return (
                            WaitResult(
                                until=until_tuple,
                                matched=(),
                                elapsed_seconds=time.monotonic() - start,
                                from_initial_snapshot=False,
                                reason="no_active_work",
                                timed_out=False,
                                digest=digest_res if emit_digest else None,
                            ),
                            active_cursor,
                            warnings,
                        )
            else:
                if matched:
                    digest_res = None
                    if emit_digest:
                        digest_res, active_cursor = build_digest_for_spaces(
                            watched, active_cursor, force_since_last=since_last
                        )
                    return (
                        WaitResult(
                            until=until_tuple,
                            matched=tuple(matched),
                            elapsed_seconds=time.monotonic() - start,
                            from_initial_snapshot=False,
                            reason="matched",
                            timed_out=False,
                            digest=digest_res,
                        ),
                        active_cursor,
                        warnings,
                    )
                if stop_when_idle and not has_active_work(watched):
                    return (
                        WaitResult(
                            until=until_tuple,
                            matched=(),
                            elapsed_seconds=time.monotonic() - start,
                            from_initial_snapshot=False,
                            reason="no_active_work",
                            timed_out=False,
                            digest=None,
                        ),
                        active_cursor,
                        warnings,
                    )

            watched_ws_ids = frozenset(s.workspace_id for s in watched)
            updated_pane_ids = set(
                _collect_watched_pane_ids(raw_snap, watched, include_subtabs=include_subtabs)
            )
            if updated_pane_ids - subscribed_set:
                resubscribe = True
                break

        if not resubscribe or time.monotonic() >= effective_deadline:
            break

    if pending_change_digest is not None:
        raw_snap, watched, _ = evaluate_spaces()
        final_digest, final_cur = build_digest_for_spaces(
            watched, active_cursor, force_since_last=True
        )
        best_digest, best_cur = (
            (final_digest, final_cur) if final_digest.changed else pending_change_digest
        )
        return (
            WaitResult(
                until=until_tuple,
                matched=tuple(entry.space for entry in best_digest.entries),
                elapsed_seconds=time.monotonic() - start,
                from_initial_snapshot=False,
                reason="changed",
                timed_out=False,
                digest=best_digest if emit_digest else None,
            ),
            best_cur,
            warnings,
        )

    if allow_timeout:
        timeout_digest = None
        if emit_digest:
            _, watched, _ = evaluate_spaces()
            timeout_digest, active_cursor = build_digest_for_spaces(
                watched, active_cursor, force_since_last=delta_mode or since_last
            )
        return (
            WaitResult(
                until=until_tuple,
                matched=(),
                elapsed_seconds=time.monotonic() - start,
                from_initial_snapshot=False,
                reason="timeout",
                timed_out=True,
                digest=timeout_digest,
            ),
            active_cursor,
            warnings,
        )

    raise CliError(
        "WAIT_TIMEOUT",
        f"Timed out after {timeout:.0f}s waiting for state(s): {', '.join(until_tuple)}.",
        "Run `hcmd status` to inspect current workspace states.",
        exit_code=EXIT_DOMAIN,
    )


def _validate_agent_quota_caps(
    *,
    spec: LauncherSpec,
    space_agents: int,
    max_space_agents: int,
    session_agents: int,
    max_session_agents: int,
) -> None:
    if not spec.launches_agent:
        return
    if max_space_agents > 0 and space_agents >= max_space_agents:
        raise CliError(
            "SPACE_AGENT_LIMIT_REACHED",
            (
                f"Workspace already has {space_agents} non-primary AI agent(s) "
                f"(cap: {max_space_agents})."
            ),
            (
                "Close or wait for finished worker tabs/panes, use `--launcher shell`, "
                "or raise `--max-space-agents` / `HCMD_MAX_SPACE_AGENTS`."
            ),
            details={"space_agents": space_agents, "max_space_agents": max_space_agents},
        )
    if max_session_agents > 0 and session_agents >= max_session_agents:
        raise CliError(
            "SESSION_AGENT_LIMIT_REACHED",
            (
                f"Herdr session already has {session_agents} live AI agent(s) "
                f"(cap: {max_session_agents})."
            ),
            (
                "Close finished AI agent tabs/panes/Spaces, use `--launcher shell`, "
                "or raise `--max-session-agents` / `HCMD_MAX_SESSION_AGENTS`."
            ),
            details={
                "session_agents": session_agents,
                "max_session_agents": max_session_agents,
            },
        )


def _find_pane_in_workspace(
    raw: dict[str, Any],
    workspace_id: str,
    pane_id: str,
    *,
    self_tab_id: str | None = None,
    self_pane_id: str | None = None,
) -> PaneInfo | None:
    for tab in parse_workspace_tabs(
        raw,
        workspace_id,
        self_tab_id=self_tab_id,
        self_pane_id=self_pane_id,
    ):
        for pane in tab.panes:
            if pane.pane_id == pane_id:
                return pane
    return None


def _wait_for_pane_agent(
    *,
    client: SnapshotClient,
    workspace_id: str,
    pane_id: str,
    expected_agents: tuple[str, ...],
    timeout: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
) -> PaneInfo:
    deadline = time.monotonic() + timeout
    expected_label = " or ".join(expected_agents)
    agy_ready_streak = 0
    while True:
        pane = _find_pane_in_workspace(client.snapshot(), workspace_id, pane_id)
        if pane is not None and pane.agent_kind in expected_agents:
            if pane.raw_status == "blocked":
                raise CliError(
                    "AGENT_STARTUP_BLOCKED",
                    f"Launched agent {pane.agent_kind} is blocked at startup in {pane.pane_id}.",
                    (
                        "Inspect it with `hcmd tab peek` / `hcmd pane peek` "
                        f"(or `hcmd peek {workspace_id} --pane {pane.pane_id}`)."
                    ),
                    details={"workspace_id": workspace_id, "pane_id": pane.pane_id},
                )
            ready, agy_ready_streak = _check_launched_agent_ready(
                pane=pane,
                read_pane=read_pane,
                send_keys=send_keys,
                sleep_fn=sleep_fn,
                agy_ready_streak=agy_ready_streak,
            )
            if ready:
                return pane
        else:
            agy_ready_streak = 0
        if time.monotonic() >= deadline:
            raise CliError(
                "AGENT_READY_TIMEOUT",
                f"Timed out after {timeout:.0f}s waiting for {expected_label} in {pane_id}.",
                f"Inspect pane {pane_id} before retrying.",
                details={"workspace_id": workspace_id, "pane_id": pane_id},
            )
        sleep_fn(poll_interval)


def _launch_agent_in_pane(
    *,
    spec: LauncherSpec,
    workspace_id: str,
    pane_id: str,
    agent_name: str,
    env: Mapping[str, str],
    client: SnapshotClient,
    run_pane: RunPaneFn,
    start_agent: StartAgentFn,
    ready_timeout: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> PaneInfo | None:
    if spec.mode == "agent_start":
        assert spec.agent_kind is not None
        timeout_ms = max(4000, min(300000, int(ready_timeout * 1000)))
        start_agent(
            agent_name,
            spec.agent_kind,
            pane_id,
            build_agent_start_args(spec, env, model=model, effort=effort),
            timeout_ms=timeout_ms,
        )
        return _find_pane_in_workspace(client.snapshot(), workspace_id, pane_id)

    cmd = build_pane_run_command(spec, env, model=model, effort=effort)
    run_pane(pane_id, cmd)
    return _wait_for_pane_agent(
        client=client,
        workspace_id=workspace_id,
        pane_id=pane_id,
        expected_agents=spec.expected_agents,
        timeout=ready_timeout,
        poll_interval=poll_interval,
        sleep_fn=sleep_fn,
        read_pane=read_pane,
        send_keys=send_keys,
    )


def prompt_needs_submit_check(prompt: str) -> bool:
    """Return True when a prompt is delivered as a bracketed paste that may swallow Enter.

    Multiline or long prompts reach TUIs such as Claude Code as a bracketed paste; an
    Enter written while the paste is still settling can be dropped, leaving the text
    sitting unsubmitted in the input box while the pane stays idle.
    """
    return "\n" in prompt or len(prompt) > _SUBMIT_LONG_PROMPT_CHARS


def _confirm_prompt_submitted(
    *,
    client: SnapshotClient,
    workspace_id: str,
    pane_id: str,
    pre_status: str,
    send_keys: SendKeysFn | None,
    window: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    max_nudges: int = _SUBMIT_MAX_NUDGES,
    self_tab_id: str | None = None,
    self_pane_id: str | None = None,
) -> tuple[PaneInfo | None, bool]:
    """Verify a delivered prompt started a turn, pressing Enter if the paste stalled.

    A pasted prompt bumps the pane revision even when Enter is dropped, so only a
    transition to `working`/`blocked` (or a fresh `done` from a non-`done` pane) counts
    as accepted. Enter is pressed only while the pane is still `idle`/`done`, never
    while it is `working`, so an already-submitted prompt is not submitted twice; an
    Enter on an empty input box is a no-op for supported agent TUIs.
    """

    def is_accepted(pane: PaneInfo) -> bool:
        if pane.raw_status in {"working", "blocked"}:
            return True
        return pane.raw_status == "done" and pre_status != "done"

    def poll() -> tuple[PaneInfo | None, bool]:
        deadline = time.monotonic() + window
        last: PaneInfo | None = None
        while True:
            pane = _find_pane_in_workspace(
                client.snapshot(),
                workspace_id,
                pane_id,
                self_tab_id=self_tab_id,
                self_pane_id=self_pane_id,
            )
            if pane is not None:
                last = pane
                if is_accepted(pane):
                    return pane, True
            if time.monotonic() >= deadline:
                return last, False
            sleep_fn(poll_interval)

    pane, accepted = poll()
    nudges = 0
    while not accepted and send_keys is not None and nudges < max_nudges:
        if pane is None or pane.raw_status not in {"idle", "done"}:
            break
        send_keys(pane_id, (_SUBMIT_NUDGE_KEY,))
        nudges += 1
        pane, accepted = poll()
    return pane, accepted


def _prompt_not_submitted_error(
    *,
    workspace_id: str,
    pane_id: str,
    agent_kind: str | None,
    detail: str,
) -> CliError:
    return CliError(
        "PROMPT_NOT_ACCEPTED",
        f"Prompt was not accepted by {agent_kind or 'agent'} in {pane_id} ({detail}).",
        (
            f"Inspect pane {pane_id} with `hcmd peek`; if the prompt sits unsubmitted in the "
            f"input box, press Enter with `herdr agent send-keys {pane_id} enter`."
        ),
        details={
            "workspace_id": workspace_id,
            "pane_id": pane_id,
            "agent_kind": agent_kind,
        },
    )


def _send_kickoff_prompt_verified(
    *,
    workspace_id: str,
    pane_id: str,
    agent_kind: str | None,
    initial_revision: int,
    prompt: str,
    prompt_fn: PromptAgentFn,
    client: SnapshotClient,
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
    verify_started: bool = False,
    verify_timeout: float = 5.0,
    poll_interval: float = 0.4,
    sleep_fn: Callable[[float], None] = time.sleep,
    self_tab_id: str | None = None,
    self_pane_id: str | None = None,
) -> PaneInfo | None:
    """Send a kickoff prompt, dismissing `ay` overlays and retrying once if swallowed."""
    if agent_kind == "agy":
        _dismiss_startup_overlay_if_present(
            pane_id=pane_id,
            agent_kind=agent_kind,
            read_pane=read_pane,
            send_keys=send_keys,
            sleep_fn=sleep_fn,
        )

    def poll_accepted(pre_rev: int) -> tuple[PaneInfo | None, bool]:
        deadline = time.monotonic() + verify_timeout
        last_pane: PaneInfo | None = None
        while True:
            pane = _find_pane_in_workspace(
                client.snapshot(),
                workspace_id,
                pane_id,
                self_tab_id=self_tab_id,
                self_pane_id=self_pane_id,
            )
            if pane is not None:
                last_pane = pane
                if pane.raw_status in {"working", "blocked", "done"}:
                    return pane, True
                if pane.revision > pre_rev:
                    if read_pane is not None and agent_kind == "agy":
                        try:
                            vis = str(
                                read_pane(pane_id, has_agent=True, source="visible", lines=25).get(
                                    "text"
                                )
                                or ""
                            )
                        except CliError:
                            vis = ""
                        has_draft, _ = has_non_empty_prompt_buffer(vis, "agy")
                        if not detect_startup_overlay(vis) and not has_draft:
                            return pane, True
                    else:
                        return pane, True
            if time.monotonic() >= deadline:
                return last_pane, False
            sleep_fn(poll_interval)

    prompt_fn(pane_id, prompt, wait=False)
    if agent_kind != "agy" and (
        verify_started or (send_keys is not None and prompt_needs_submit_check(prompt))
    ):
        # Non-`agy` TUIs (Claude, Codex) have no startup overlay to dismiss; the failure
        # mode is a pasted prompt whose Enter was swallowed. Resending the whole prompt
        # would paste it twice, so nudge Enter instead.
        pane_after, accepted = _confirm_prompt_submitted(
            client=client,
            workspace_id=workspace_id,
            pane_id=pane_id,
            pre_status="idle",
            send_keys=send_keys,
            window=min(verify_timeout, _SUBMIT_WINDOW_CAP),
            poll_interval=poll_interval,
            sleep_fn=sleep_fn,
            self_tab_id=self_tab_id,
            self_pane_id=self_pane_id,
        )
        if accepted or pane_after is None or pane_after.raw_status != "idle":
            return pane_after
        raise _prompt_not_submitted_error(
            workspace_id=workspace_id,
            pane_id=pane_id,
            agent_kind=agent_kind,
            detail="pane remained idle after Enter retries",
        )
    if not verify_started:
        return _find_pane_in_workspace(
            client.snapshot(),
            workspace_id,
            pane_id,
            self_tab_id=self_tab_id,
            self_pane_id=self_pane_id,
        )

    pane_after, accepted = poll_accepted(initial_revision)
    if accepted:
        return pane_after

    if agent_kind == "agy" and read_pane is not None and send_keys is not None:
        try:
            vis_after = str(
                read_pane(pane_id, has_agent=True, source="visible", lines=25).get("text") or ""
            )
        except CliError:
            vis_after = ""
        has_draft_after, _ = has_non_empty_prompt_buffer(vis_after, "agy")
        if not detect_startup_overlay(vis_after) and has_draft_after:
            # Prompt text already sits in the `>` input box; nudge Enter rather than pasting twice.
            nudged_pane, nudged_ok = _confirm_prompt_submitted(
                client=client,
                workspace_id=workspace_id,
                pane_id=pane_id,
                pre_status="idle",
                send_keys=send_keys,
                window=min(verify_timeout, _SUBMIT_WINDOW_CAP),
                poll_interval=poll_interval,
                sleep_fn=sleep_fn,
                self_tab_id=self_tab_id,
                self_pane_id=self_pane_id,
            )
            if nudged_ok or nudged_pane is None or nudged_pane.raw_status != "idle":
                return nudged_pane
            raise _prompt_not_submitted_error(
                workspace_id=workspace_id,
                pane_id=pane_id,
                agent_kind=agent_kind,
                detail="pane remained idle with unsubmitted text after Enter retries",
            )

    # Prompt may have been swallowed by a late startup overlay on `ay`; dismiss and retry once.
    if agent_kind == "agy":
        _dismiss_startup_overlay_if_present(
            pane_id=pane_id,
            agent_kind=agent_kind,
            read_pane=read_pane,
            send_keys=send_keys,
            sleep_fn=sleep_fn,
        )
    retry_rev = pane_after.revision if pane_after is not None else initial_revision
    prompt_fn(pane_id, prompt, wait=False)
    pane_after, accepted = poll_accepted(retry_rev)
    if accepted:
        return pane_after

    raise CliError(
        "PROMPT_NOT_ACCEPTED",
        (
            f"Kickoff prompt was not accepted by {agent_kind or 'agent'} in {pane_id} "
            "(pane remained idle)."
        ),
        f"Inspect pane {pane_id} with `hcmd peek` and resend manually.",
        details={
            "workspace_id": workspace_id,
            "pane_id": pane_id,
            "agent_kind": agent_kind,
        },
    )


def _send_to_pane(
    *,
    workspace_id: str,
    label: str,
    pane: PaneInfo | None,
    is_self: bool,
    prompt: str,
    wait: bool,
    timeout: float,
    force: bool,
    dry_run: bool,
    prompt_fn: PromptAgentFn,
    no_agent_message: str,
    no_agent_fix: str,
    peek_fix: str,
    client: SnapshotClient | None = None,
    send_keys: SendKeysFn | None = None,
    read_pane: ReadPaneFn | None = None,
    submit_window: float = _SUBMIT_WINDOW_CAP,
    poll_interval: float = 0.4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SendResult:
    if not prompt.strip():
        raise CliError(
            "EMPTY_PROMPT",
            "Prompt text cannot be empty.",
            "Pass non-empty text via --prompt or stdin (`--prompt -`).",
            exit_code=EXIT_USAGE,
        )
    if is_self and not force:
        raise CliError(
            "CANNOT_SEND_TO_SELF",
            f"Refusing to send a prompt to the caller's own target ({label}).",
            "Target another tab/pane instead, or pass --force if intentional.",
        )
    if pane is None or pane.agent_kind is None:
        raise CliError("NO_AGENT", no_agent_message, no_agent_fix)
    if pane.effective_status == "blocked":
        raise CliError(
            "AGENT_BLOCKED",
            f"Agent in {label} ({pane.pane_id}) is blocked waiting for approval or input.",
            peek_fix,
            details={"workspace_id": workspace_id, "pane_id": pane.pane_id},
        )
    if pane.effective_status in {"working", "busy_bg"} and not force:
        raise CliError(
            "AGENT_BUSY",
            f"Agent in {label} ({pane.pane_id}) is currently {pane.effective_status}.",
            "Wait for completion first, or pass --force.",
            details={"workspace_id": workspace_id, "pane_id": pane.pane_id},
        )

    if dry_run:
        return SendResult(
            dry_run=True,
            workspace_id=workspace_id,
            label=label,
            pane_id=pane.pane_id,
            agent_kind=pane.agent_kind,
            agent_status=pane.effective_status,
            waited=wait,
            settled_status=None,
            prompt_chars=len(prompt),
        )

    timeout_ms = int(timeout * 1000) if wait else None
    result = prompt_fn(pane.pane_id, prompt, wait=wait, timeout_ms=timeout_ms)
    if not wait:
        _verify_send_submission(
            workspace_id=workspace_id,
            pane=pane,
            prompt=prompt,
            client=client,
            send_keys=send_keys,
            submit_window=submit_window,
            poll_interval=poll_interval,
            sleep_fn=sleep_fn,
            read_pane=read_pane,
        )
    settled = result.get("agent_status") or result.get("status")
    return SendResult(
        dry_run=False,
        workspace_id=workspace_id,
        label=label,
        pane_id=pane.pane_id,
        agent_kind=pane.agent_kind,
        agent_status=pane.effective_status,
        waited=wait,
        settled_status=str(settled) if isinstance(settled, str) else None,
        prompt_chars=len(prompt),
    )


def verify_tabs_claude_busy(
    tabs: Sequence[WorkspaceTabInfo],
    read_detection: Callable[[str], str],
) -> list[WorkspaceTabInfo]:
    """Verify Claude and `agy` background activity on tabs and refresh `agent_status`."""
    updated: list[WorkspaceTabInfo] = []
    for tab in tabs:
        verified_panes = tuple(verify_panes_agent_busy(tab.panes, read_detection))
        primary = verified_panes[0] if verified_panes else None
        status = (
            primary.effective_status
            if primary and primary.agent_kind is not None
            else ("shell" if primary is not None else tab.agent_status)
        )
        updated.append(
            replace(tab, primary_pane=primary, panes=verified_panes, agent_status=status)
        )
    return updated


def plan_tab_spawn(
    *,
    caller: CallerContext,
    tabs: Sequence[WorkspaceTabInfo],
    label: str,
    cwd: str,
    launcher_name: str,
    prompt: str | None = None,
    max_sub_tabs: int = DEFAULT_MAX_SUB_TABS,
    max_space_agents: int = DEFAULT_MAX_SPACE_AGENTS,
    max_session_agents: int = DEFAULT_MAX_SESSION_AGENTS,
    session_agents: int = 0,
    existing_agent_names: set[str] | frozenset[str] = frozenset(),
    dir_exists: Callable[[str], bool] = os.path.isdir,
    model: str | None = None,
    effort: str | None = None,
) -> TabSpawnPlan:
    """Create a validated plan for spawning a worker sub-tab inside the caller's Space."""
    if caller.role != "space_lead":
        raise CliError(
            "NOT_SPACE_LEAD",
            f"Only a Space Lead (tabs[0], panes[0]) may create tabs; caller is {caller.role}.",
            "Run `hcmd pane spawn` inside a Tab Lead, or report to Tab 1.",
            details=caller.to_dict(),
        )
    clean_label = label.strip()
    if not clean_label:
        raise CliError(
            "INVALID_LABEL",
            "Sub-tab --label cannot be empty.",
            "Pass a short role label such as `--label review` or `--label build`.",
            exit_code=EXIT_USAGE,
        )
    spec = LAUNCHERS.get(launcher_name)
    if spec is None:
        raise CliError(
            "INVALID_LAUNCHER",
            f"Unsupported launcher {launcher_name!r}.",
            f"Choose one of: {', '.join(LAUNCHERS)}.",
            exit_code=EXIT_USAGE,
        )
    clean_model, clean_effort = _validate_model_and_effort(spec, model, effort)
    if prompt is not None and not spec.launches_agent:
        raise CliError(
            "CONFLICTING_OPTIONS",
            "--prompt cannot be used with `--launcher shell`.",
            "Remove --prompt or choose an agent launcher such as `ai-agent`.",
            exit_code=EXIT_USAGE,
        )

    norm_cwd = os.path.normpath(os.path.abspath(os.path.expanduser(cwd)))
    if not dir_exists(norm_cwd):
        raise CliError(
            "CWD_NOT_FOUND",
            f"Target directory does not exist: {norm_cwd}",
            "Pass an existing directory to --cwd.",
        )

    current_sub_tabs = max(0, len(tabs) - 1)
    if max_sub_tabs > 0 and current_sub_tabs >= max_sub_tabs:
        raise CliError(
            "TAB_LIMIT_REACHED",
            (
                f"Workspace {caller.workspace_id} already has {current_sub_tabs} sub-tab(s) "
                f"(cap: {max_sub_tabs})."
            ),
            "Close finished sub-tabs with `hcmd tab close <tab>` before spawning another.",
            details={"current_sub_tabs": current_sub_tabs, "max_sub_tabs": max_sub_tabs},
        )

    space_agents = count_workspace_non_primary_agents(tabs)
    _validate_agent_quota_caps(
        spec=spec,
        space_agents=space_agents,
        max_space_agents=max_space_agents,
        session_agents=session_agents,
        max_session_agents=max_session_agents,
    )

    agent_name = (
        sanitize_agent_name(clean_label, existing_agent_names, fallback="worker")
        if spec.launches_agent
        else None
    )
    return TabSpawnPlan(
        workspace_id=caller.workspace_id,
        label=clean_label,
        cwd=norm_cwd,
        launcher=spec.name,
        expected_agent=_single_agent(spec),
        agent_name=agent_name,
        prompt=prompt,
        current_sub_tabs=current_sub_tabs,
        max_sub_tabs=max_sub_tabs,
        space_agents=space_agents,
        max_space_agents=max_space_agents,
        session_agents=session_agents,
        max_session_agents=max_session_agents,
        model=clean_model,
        effort=clean_effort,
    )


def execute_tab_spawn(
    plan: TabSpawnPlan,
    *,
    client: SnapshotClient,
    create_tab: CreateTabFn,
    run_pane: RunPaneFn,
    start_agent: StartAgentFn,
    prompt_fn: PromptAgentFn,
    env: Mapping[str, str],
    select_backend: SelectBackendFn | None = None,
    trust_workspace: TrustWorkspaceFn | None = None,
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
    dry_run: bool = False,
    ready_timeout: float = 45.0,
    poll_interval: float = 0.5,
    verify_timeout: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> TabSpawnResult:
    """Execute a validated TabSpawnPlan."""
    spec = LAUNCHERS[plan.launcher]
    predicted_agent = plan.expected_agent
    if spec.selects_backend and select_backend is not None:
        predicted_agent = resolve_backend_agent(select_backend())

    if dry_run:
        return TabSpawnResult(
            dry_run=True,
            workspace_id=plan.workspace_id,
            tab_id=None,
            pane_id=None,
            label=plan.label,
            cwd=plan.cwd,
            launcher=plan.launcher,
            agent_kind=predicted_agent,
            agent_status=None,
            agent_name=plan.agent_name,
            prompt_sent=False,
        )

    created = create_tab(
        plan.workspace_id,
        label=plan.label,
        cwd=plan.cwd,
        env_vars={"HERDR_TAB_ROLE": "worker"},
    )
    tab_id = str(created["tab_id"])
    pane_id = str(created["pane_id"])

    if not spec.launches_agent:
        return TabSpawnResult(
            dry_run=False,
            workspace_id=plan.workspace_id,
            tab_id=tab_id,
            pane_id=pane_id,
            label=plan.label,
            cwd=plan.cwd,
            launcher=plan.launcher,
            agent_kind=None,
            agent_status="shell",
            agent_name=None,
            prompt_sent=False,
        )

    if trust_workspace is not None:
        trust_workspace(plan.cwd, spec.expected_agents, env)

    pane = _launch_agent_in_pane(
        spec=spec,
        workspace_id=plan.workspace_id,
        pane_id=pane_id,
        agent_name=plan.agent_name or sanitize_agent_name(plan.label, fallback="worker"),
        env=env,
        client=client,
        run_pane=run_pane,
        start_agent=start_agent,
        ready_timeout=ready_timeout,
        poll_interval=poll_interval,
        sleep_fn=sleep_fn,
        read_pane=read_pane,
        send_keys=send_keys,
        model=plan.model,
        effort=plan.effort,
    )
    prompt_sent = False
    if plan.prompt and plan.prompt.strip():
        pane_kind = pane.agent_kind if pane else predicted_agent
        pane = (
            _send_kickoff_prompt_verified(
                workspace_id=plan.workspace_id,
                pane_id=pane_id,
                agent_kind=pane_kind,
                initial_revision=pane.revision if pane else 0,
                prompt=plan.prompt,
                prompt_fn=prompt_fn,
                client=client,
                read_pane=read_pane,
                send_keys=send_keys,
                verify_started=(
                    pane_kind == "agy" and (read_pane is not None or send_keys is not None)
                ),
                verify_timeout=verify_timeout,
                poll_interval=min(0.4, poll_interval) if poll_interval > 0 else 0.4,
                sleep_fn=sleep_fn,
            )
            or pane
        )
        prompt_sent = True

    return TabSpawnResult(
        dry_run=False,
        workspace_id=plan.workspace_id,
        tab_id=tab_id,
        pane_id=pane_id,
        label=plan.label,
        cwd=plan.cwd,
        launcher=plan.launcher,
        agent_kind=pane.agent_kind if pane else predicted_agent,
        agent_status=pane.effective_status if pane else None,
        agent_name=pane.agent_name if pane else plan.agent_name,
        prompt_sent=prompt_sent,
    )


def execute_tab_send(
    *,
    caller: CallerContext,
    tab: WorkspaceTabInfo,
    prompt: str,
    wait: bool,
    timeout: float,
    force: bool,
    dry_run: bool,
    prompt_fn: PromptAgentFn,
    disallow_primary_tab: bool = False,
    client: SnapshotClient | None = None,
    send_keys: SendKeysFn | None = None,
    read_pane: ReadPaneFn | None = None,
    submit_window: float = _SUBMIT_WINDOW_CAP,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SendResult:
    """Validate Space Lead authority and send a prompt to a sub-tab's primary pane."""
    if caller.role != "space_lead":
        raise CliError(
            "NOT_SPACE_LEAD",
            f"Only a Space Lead may send prompts across tabs; caller is {caller.role}.",
            "Report results in your own pane or use `hcmd pane send` if you are a Tab Lead.",
            details=caller.to_dict(),
        )
    if disallow_primary_tab and tab.is_primary:
        raise CliError(
            "CANNOT_TARGET_PRIMARY_TAB",
            f"Refusing to send a sub-tab prompt to primary tab {tab.tab_id} ({tab.base_label}).",
            "Pass a non-primary worker sub-tab ID/label, or use `hcmd send <workspace>` for Tab 1.",
        )
    return _send_to_pane(
        workspace_id=caller.workspace_id,
        label=f"{tab.base_label} ({tab.tab_id})",
        pane=tab.primary_pane,
        is_self=tab.is_self,
        prompt=prompt,
        wait=wait,
        timeout=timeout,
        force=force,
        dry_run=dry_run,
        prompt_fn=prompt_fn,
        no_agent_message=f"Tab {tab.tab_id} ({tab.base_label}) has no agent in its primary pane.",
        no_agent_fix="Spawn an agent tab or run commands via `herdr pane run`.",
        peek_fix=f"Inspect tab {tab.tab_id} with `hcmd tab peek {tab.tab_id}` first.",
        client=client,
        send_keys=send_keys,
        read_pane=read_pane,
        submit_window=submit_window,
        sleep_fn=sleep_fn,
    )


def execute_tab_wait(
    *,
    client: WaitClient,
    caller: CallerContext,
    until: Sequence[str],
    target: str | None,
    timeout: float,
    verify_busy: bool,
) -> TabWaitResult:
    """Wait via Herdr socket events until watched sub-tabs reach target states."""
    start = time.monotonic()
    deadline = start + timeout
    until_tuple = tuple(until)
    until_set = frozenset(until_tuple)

    def evaluate() -> tuple[list[WorkspaceTabInfo], list[WorkspaceTabInfo]]:
        tabs = parse_workspace_tabs(
            client.snapshot(),
            caller.workspace_id,
            self_tab_id=caller.tab_id,
            self_pane_id=caller.pane_id,
        )
        watched = (
            [resolve_tab_target(tabs, target)] if target else [t for t in tabs if not t.is_primary]
        )
        if verify_busy and watched:
            watched = verify_tabs_claude_busy(watched, client.read_detection)
        matched = [
            tab
            for tab in watched
            if (tab.primary_pane.effective_status if tab.primary_pane else tab.agent_status)
            in until_set
            or tab.agent_status in until_set
        ]
        return watched, matched

    watched, matched = evaluate()
    if matched:
        return TabWaitResult(
            workspace_id=caller.workspace_id,
            until=until_tuple,
            matched=tuple(matched),
            elapsed_seconds=time.monotonic() - start,
            from_initial_snapshot=True,
        )

    pane_ids = [pane.pane_id for tab in watched for pane in tab.panes]
    for _event in client.subscribe_events(pane_ids, deadline=deadline):
        watched, matched = evaluate()
        if matched:
            return TabWaitResult(
                workspace_id=caller.workspace_id,
                until=until_tuple,
                matched=tuple(matched),
                elapsed_seconds=time.monotonic() - start,
                from_initial_snapshot=False,
            )

    raise CliError(
        "WAIT_TIMEOUT",
        f"Timed out after {timeout:.0f}s waiting for tab state(s): {', '.join(until_tuple)}.",
        "Run `hcmd tab list` to inspect sub-tabs in this workspace.",
    )


def execute_tab_close(
    *,
    caller: CallerContext,
    tab: WorkspaceTabInfo,
    dry_run: bool,
    close_tab: CloseTabFn,
) -> TabCloseResult:
    """Close a non-primary sub-tab in the caller's Space."""
    if caller.role != "space_lead":
        raise CliError(
            "NOT_SPACE_LEAD",
            f"Only a Space Lead may close tabs; caller is {caller.role}.",
            "Leave tab lifecycle management to Tab 1.",
            details=caller.to_dict(),
        )
    if tab.is_primary:
        raise CliError(
            "CANNOT_CLOSE_PRIMARY_TAB",
            f"Refusing to close primary tab {tab.tab_id} ({tab.base_label}).",
            "Pass a worker sub-tab ID or label instead.",
        )
    if not dry_run:
        close_tab(tab.tab_id)
    return TabCloseResult(
        dry_run=dry_run,
        workspace_id=caller.workspace_id,
        tab_id=tab.tab_id,
        label=tab.base_label,
    )


def choose_split_target(panes: Sequence[PaneInfo], direction: str) -> tuple[str, str]:
    """Select (target_pane_id, direction) for the auto worker pane layout.

    The first three splits build a 2x2 grid. Once the tab has four or more panes, split the
    largest pane by Herdr layout geometry (right when it is visually wider than tall, since a
    terminal cell is about twice as tall as wide), so extra workers spread evenly instead of
    shrinking one column. Without geometry, fall back to splitting ``panes[0]`` down.
    """
    if not panes:
        raise CliError(
            "NO_PRIMARY_PANE",
            "Current tab has no panes to split.",
            "Inspect the tab in Herdr.",
        )
    if direction in {"right", "down"}:
        return panes[0].pane_id, direction
    if len(panes) == 1:
        return panes[0].pane_id, "right"
    if len(panes) == 2:
        return panes[1].pane_id, "down"
    if len(panes) >= 4:
        sized = [p for p in panes if p.width and p.height]
        if len(sized) == len(panes):
            # max() keeps the first (layout-order) pane on ties.
            target = max(sized, key=lambda p: (p.width or 0) * (p.height or 0))
            wide = (target.width or 0) >= 2 * (target.height or 0)
            return target.pane_id, "right" if wide else "down"
    return panes[0].pane_id, "down"


def plan_pane_spawn(
    *,
    caller: CallerContext,
    tabs: Sequence[WorkspaceTabInfo],
    cwd: str,
    launcher_name: str,
    direction: str = "auto",
    shell_cmd: str | None = None,
    prompt: str | None = None,
    max_worker_panes: int = DEFAULT_MAX_WORKER_PANES,
    max_space_agents: int = DEFAULT_MAX_SPACE_AGENTS,
    max_session_agents: int = DEFAULT_MAX_SESSION_AGENTS,
    session_agents: int = 0,
    existing_agent_names: set[str] | frozenset[str] = frozenset(),
    dir_exists: Callable[[str], bool] = os.path.isdir,
    model: str | None = None,
    effort: str | None = None,
) -> PaneSpawnPlan:
    """Create a validated plan for splitting a worker pane inside the caller's tab."""
    if caller.role == "pane_worker":
        raise CliError(
            "NOT_TAB_LEAD",
            "Pane workers cannot split new panes.",
            "Report back to this tab's primary pane (panes[0]).",
            details=caller.to_dict(),
        )
    if direction not in VALID_SPLIT_DIRECTIONS:
        raise CliError(
            "INVALID_DIRECTION",
            f"Unsupported split direction {direction!r}.",
            f"Choose one of: {', '.join(VALID_SPLIT_DIRECTIONS)}.",
            exit_code=EXIT_USAGE,
        )
    spec = LAUNCHERS.get(launcher_name)
    if spec is None:
        raise CliError(
            "INVALID_LAUNCHER",
            f"Unsupported launcher {launcher_name!r}.",
            f"Choose one of: {', '.join(LAUNCHERS)}.",
            exit_code=EXIT_USAGE,
        )
    clean_model, clean_effort = _validate_model_and_effort(spec, model, effort)
    if shell_cmd is not None and spec.launches_agent:
        raise CliError(
            "CONFLICTING_OPTIONS",
            "--cmd can only be used with `--launcher shell`.",
            "Pass `--launcher shell --cmd ...`, or use --prompt for an agent launcher.",
            exit_code=EXIT_USAGE,
        )
    if prompt is not None and not spec.launches_agent:
        raise CliError(
            "CONFLICTING_OPTIONS",
            "--prompt cannot be used with `--launcher shell`.",
            "Remove --prompt or choose an agent launcher such as `ai-agent`.",
            exit_code=EXIT_USAGE,
        )

    norm_cwd = os.path.normpath(os.path.abspath(os.path.expanduser(cwd)))
    if not dir_exists(norm_cwd):
        raise CliError(
            "CWD_NOT_FOUND",
            f"Target directory does not exist: {norm_cwd}",
            "Pass an existing directory to --cwd.",
        )

    caller_tab = next((t for t in tabs if t.tab_id == caller.tab_id), None)
    if caller_tab is None:
        raise CliError(
            "TAB_NOT_FOUND",
            f"Caller tab {caller.tab_id} was not found in workspace {caller.workspace_id}.",
            "Verify the Herdr session state.",
        )

    current_worker_panes = max(0, len(caller_tab.panes) - 1)
    if max_worker_panes > 0 and current_worker_panes >= max_worker_panes:
        raise CliError(
            "PANE_LIMIT_REACHED",
            (
                f"Tab {caller.tab_id} already has {current_worker_panes} worker pane(s) "
                f"(cap: {max_worker_panes})."
            ),
            "Close finished worker panes with `hcmd pane close <pane>` before splitting another.",
            details={
                "current_worker_panes": current_worker_panes,
                "max_worker_panes": max_worker_panes,
            },
        )

    space_agents = count_workspace_non_primary_agents(tabs)
    _validate_agent_quota_caps(
        spec=spec,
        space_agents=space_agents,
        max_space_agents=max_space_agents,
        session_agents=session_agents,
        max_session_agents=max_session_agents,
    )

    split_target_pane_id, resolved_dir = choose_split_target(caller_tab.panes, direction)
    name_base = f"{caller_tab.base_label}-p{len(caller_tab.panes) + 1}"
    agent_name = (
        sanitize_agent_name(name_base, existing_agent_names, fallback="worker")
        if spec.launches_agent
        else None
    )
    return PaneSpawnPlan(
        workspace_id=caller.workspace_id,
        tab_id=caller.tab_id,
        split_target_pane_id=split_target_pane_id,
        direction=resolved_dir,
        cwd=norm_cwd,
        launcher=spec.name,
        expected_agent=_single_agent(spec),
        agent_name=agent_name,
        shell_cmd=shell_cmd,
        prompt=prompt,
        current_worker_panes=current_worker_panes,
        max_worker_panes=max_worker_panes,
        space_agents=space_agents,
        max_space_agents=max_space_agents,
        session_agents=session_agents,
        max_session_agents=max_session_agents,
        model=clean_model,
        effort=clean_effort,
    )


def execute_pane_spawn(
    plan: PaneSpawnPlan,
    *,
    client: SnapshotClient,
    split_pane: SplitPaneFn,
    run_pane: RunPaneFn,
    start_agent: StartAgentFn,
    prompt_fn: PromptAgentFn,
    env: Mapping[str, str],
    select_backend: SelectBackendFn | None = None,
    trust_workspace: TrustWorkspaceFn | None = None,
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
    dry_run: bool = False,
    ready_timeout: float = 45.0,
    poll_interval: float = 0.5,
    verify_timeout: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> PaneSpawnResult:
    """Execute a validated PaneSpawnPlan."""
    spec = LAUNCHERS[plan.launcher]
    predicted_agent = plan.expected_agent
    if spec.selects_backend and select_backend is not None:
        predicted_agent = resolve_backend_agent(select_backend())

    if dry_run:
        return PaneSpawnResult(
            dry_run=True,
            workspace_id=plan.workspace_id,
            tab_id=plan.tab_id,
            pane_id=None,
            split_target_pane_id=plan.split_target_pane_id,
            direction=plan.direction,
            cwd=plan.cwd,
            launcher=plan.launcher,
            agent_kind=predicted_agent,
            agent_status=None,
            agent_name=plan.agent_name,
            shell_cmd=plan.shell_cmd,
            prompt_sent=False,
        )

    created = split_pane(
        plan.split_target_pane_id,
        direction=plan.direction,
        cwd=plan.cwd,
        env_vars={"HERDR_PANE_ROLE": "worker"},
    )
    pane_id = str(created["pane_id"])

    if not spec.launches_agent:
        if plan.shell_cmd and plan.shell_cmd.strip():
            run_pane(pane_id, plan.shell_cmd)
        return PaneSpawnResult(
            dry_run=False,
            workspace_id=plan.workspace_id,
            tab_id=plan.tab_id,
            pane_id=pane_id,
            split_target_pane_id=plan.split_target_pane_id,
            direction=plan.direction,
            cwd=plan.cwd,
            launcher=plan.launcher,
            agent_kind=None,
            agent_status="shell",
            agent_name=None,
            shell_cmd=plan.shell_cmd,
            prompt_sent=False,
        )

    if trust_workspace is not None:
        trust_workspace(plan.cwd, spec.expected_agents, env)

    pane = _launch_agent_in_pane(
        spec=spec,
        workspace_id=plan.workspace_id,
        pane_id=pane_id,
        agent_name=plan.agent_name or sanitize_agent_name("worker", fallback="worker"),
        env=env,
        client=client,
        run_pane=run_pane,
        start_agent=start_agent,
        ready_timeout=ready_timeout,
        poll_interval=poll_interval,
        sleep_fn=sleep_fn,
        read_pane=read_pane,
        send_keys=send_keys,
        model=plan.model,
        effort=plan.effort,
    )
    prompt_sent = False
    if plan.prompt and plan.prompt.strip():
        pane_kind = pane.agent_kind if pane else predicted_agent
        pane = (
            _send_kickoff_prompt_verified(
                workspace_id=plan.workspace_id,
                pane_id=pane_id,
                agent_kind=pane_kind,
                initial_revision=pane.revision if pane else 0,
                prompt=plan.prompt,
                prompt_fn=prompt_fn,
                client=client,
                read_pane=read_pane,
                send_keys=send_keys,
                verify_started=(
                    pane_kind == "agy" and (read_pane is not None or send_keys is not None)
                ),
                verify_timeout=verify_timeout,
                poll_interval=min(0.4, poll_interval) if poll_interval > 0 else 0.4,
                sleep_fn=sleep_fn,
            )
            or pane
        )
        prompt_sent = True

    return PaneSpawnResult(
        dry_run=False,
        workspace_id=plan.workspace_id,
        tab_id=plan.tab_id,
        pane_id=pane_id,
        split_target_pane_id=plan.split_target_pane_id,
        direction=plan.direction,
        cwd=plan.cwd,
        launcher=plan.launcher,
        agent_kind=pane.agent_kind if pane else predicted_agent,
        agent_status=pane.effective_status if pane else None,
        agent_name=pane.agent_name if pane else plan.agent_name,
        shell_cmd=None,
        prompt_sent=prompt_sent,
    )


def execute_pane_send(
    *,
    caller: CallerContext,
    pane: PaneInfo,
    prompt: str,
    wait: bool,
    timeout: float,
    force: bool,
    dry_run: bool,
    prompt_fn: PromptAgentFn,
    client: SnapshotClient | None = None,
    send_keys: SendKeysFn | None = None,
    read_pane: ReadPaneFn | None = None,
    submit_window: float = _SUBMIT_WINDOW_CAP,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SendResult:
    """Validate Tab Lead authority and send a prompt to a worker pane inside the same tab."""
    if caller.role == "pane_worker":
        raise CliError(
            "NOT_TAB_LEAD",
            "Pane workers cannot send prompts to sibling panes.",
            "Report back to this tab's primary pane (panes[0]).",
            details=caller.to_dict(),
        )
    return _send_to_pane(
        workspace_id=caller.workspace_id,
        label=pane.pane_id,
        pane=pane,
        is_self=pane.is_self,
        prompt=prompt,
        wait=wait,
        timeout=timeout,
        force=force,
        dry_run=dry_run,
        prompt_fn=prompt_fn,
        no_agent_message=f"Pane {pane.pane_id} has no running agent.",
        no_agent_fix=f"Use `herdr pane run {pane.pane_id} ...` for shell panes.",
        peek_fix=f"Inspect pane {pane.pane_id} with `hcmd pane peek {pane.pane_id}` first.",
        client=client,
        send_keys=send_keys,
        read_pane=read_pane,
        submit_window=submit_window,
        sleep_fn=sleep_fn,
    )


def execute_pane_wait(
    *,
    client: WaitClient,
    caller: CallerContext,
    until: Sequence[str],
    target: str | None,
    timeout: float,
    verify_busy: bool,
) -> PaneWaitResult:
    """Wait via Herdr socket events until watched panes in the caller's tab reach target states."""
    start = time.monotonic()
    deadline = start + timeout
    until_tuple = tuple(until)
    until_set = frozenset(until_tuple)

    def evaluate() -> tuple[list[PaneInfo], list[PaneInfo]]:
        tabs = parse_workspace_tabs(
            client.snapshot(),
            caller.workspace_id,
            self_tab_id=caller.tab_id,
            self_pane_id=caller.pane_id,
        )
        tab = next((t for t in tabs if t.tab_id == caller.tab_id), None)
        if tab is None:
            raise CliError(
                "TAB_NOT_FOUND",
                f"Caller tab {caller.tab_id} was not found in workspace {caller.workspace_id}.",
                "Verify the Herdr session state.",
            )
        watched = (
            [resolve_pane_target(tab.panes, target)]
            if target
            else [p for p in tab.panes if not p.is_primary]
        )
        if verify_busy and watched:
            watched = verify_panes_agent_busy(watched, client.read_detection)
        matched = [p for p in watched if p.effective_status in until_set]
        return watched, matched

    watched, matched = evaluate()
    if matched:
        return PaneWaitResult(
            workspace_id=caller.workspace_id,
            tab_id=caller.tab_id,
            until=until_tuple,
            matched=tuple(matched),
            elapsed_seconds=time.monotonic() - start,
            from_initial_snapshot=True,
        )

    pane_ids = [p.pane_id for p in watched]
    for _event in client.subscribe_events(pane_ids, deadline=deadline):
        watched, matched = evaluate()
        if matched:
            return PaneWaitResult(
                workspace_id=caller.workspace_id,
                tab_id=caller.tab_id,
                until=until_tuple,
                matched=tuple(matched),
                elapsed_seconds=time.monotonic() - start,
                from_initial_snapshot=False,
            )

    raise CliError(
        "WAIT_TIMEOUT",
        f"Timed out after {timeout:.0f}s waiting for pane state(s): {', '.join(until_tuple)}.",
        "Run `hcmd pane list` to inspect panes in this tab.",
    )


def execute_pane_close(
    *,
    caller: CallerContext,
    pane: PaneInfo,
    dry_run: bool,
    close_pane: ClosePaneFn,
) -> PaneCloseResult:
    """Close a non-primary worker pane inside the caller's tab."""
    if caller.role == "pane_worker":
        raise CliError(
            "NOT_TAB_LEAD",
            "Pane workers cannot close sibling panes.",
            "Report back to this tab's primary pane (panes[0]).",
            details=caller.to_dict(),
        )
    if pane.is_primary:
        raise CliError(
            "CANNOT_CLOSE_PRIMARY_PANE",
            f"Refusing to close primary pane {pane.pane_id} of tab {caller.tab_id}.",
            "Pass a worker pane ID or index instead.",
        )
    if not dry_run:
        close_pane(pane.pane_id)
    return PaneCloseResult(
        dry_run=dry_run,
        workspace_id=caller.workspace_id,
        tab_id=caller.tab_id,
        pane_id=pane.pane_id,
    )


def normalize_peek_text(text: str) -> str:
    """Normalize pane output by removing ANSI escapes and volatile footer/chrome lines."""
    cleaned = strip_ansi(text)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    lines = [line for line in lines if not _STATUSLINE_FOOTER_RE.search(line)]
    while lines and (
        not lines[-1].strip()
        or _BOX_RULE_LINE_RE.match(lines[-1])
        or _EMPTY_PROMPT_LINE_RE.match(lines[-1])
    ):
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines)


def hash_peek_text(text: str) -> str:
    """Return deterministic 16-hex digest of normalized pane output."""
    normalized = normalize_peek_text(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def compact_peek_text(text: str, *, max_chars: int | None) -> tuple[str, bool]:
    """Extract clean reporting tail (if present) and bound length to `max_chars`."""
    normalized = normalize_peek_text(text)
    if not normalized:
        return "", False

    lines = normalized.splitlines()
    # Prefer the structured Commander reporting block near the tail when present.
    for idx in range(len(lines) - 1, -1, -1):
        if _REPORT_STATUS_TAIL_RE.match(lines[idx]):
            tail_block = "\n".join(lines[idx:])
            if any(key in tail_block for key in ("Summary:", "Evidence:", "Decision:", "Blockers")):
                normalized = tail_block
            break

    if max_chars is not None and max_chars > 0 and len(normalized) > max_chars:
        prefix = "...(truncated)...\n"
        if max_chars <= len(prefix) + 8:
            return normalized[-max_chars:], True
        keep = max_chars - len(prefix)
        return prefix + normalized[-keep:], True
    return normalized, False


def read_pane_with_fallback(
    pane_id: str,
    *,
    read_pane: ReadPaneFn,
    has_agent: bool,
    source: str = "recent-unwrapped",
    lines: int = 40,
    agent_kind: str | None = None,
    agent_status: str = "unknown",
    session_id: str | None = None,
    cwd: str | None = None,
    read_transcript_lines: ReadTranscriptLinesFn | None = None,
    strict_transcript: bool = False,
) -> tuple[str, str, str | None, str | None]:
    """Read pane text with local transcript support for scrolled/timed-out `agy` & `claude`."""

    def _try_transcript() -> str | None:
        if read_transcript_lines is None or agent_kind not in {"agy", "claude"} or not session_id:
            return None
        raw_lines = read_transcript_lines(agent_kind, session_id, cwd=cwd)
        if not raw_lines:
            return None
        return extract_agent_transcript_tail(agent_kind, raw_lines, max_lines=lines)

    if source == "transcript":
        extracted = _try_transcript()
        if extracted:
            return extracted, f"{agent_kind}-transcript", None, None
        if strict_transcript:
            raise CliError(
                "TRANSCRIPT_UNAVAILABLE",
                f"Local transcript is unavailable for pane {pane_id}.",
                (
                    "Verify `agent_kind` (`agy`/`claude`) and `session_id` via `hcmd status`, "
                    "or use `--source recent-unwrapped`."
                ),
                exit_code=EXIT_DOMAIN,
            )
        read = read_pane(pane_id, has_agent=has_agent, source="recent-unwrapped", lines=lines)
        return (
            str(read["text"]),
            "recent-unwrapped",
            None,
            f"{pane_id}: local transcript unavailable; fell back to recent-unwrapped",
        )

    if source in {"visible", "detection"}:
        read = read_pane(pane_id, has_agent=has_agent, source=source, lines=lines)
        return str(read["text"]), source, None, None

    try:
        read = read_pane(pane_id, has_agent=has_agent, source=source, lines=lines)
    except CliError as exc:
        if exc.code == "HERDR_SOCKET_TIMEOUT":
            extracted = _try_transcript()
            if extracted:
                return extracted, f"{agent_kind}-transcript-timeout-fallback", None, None
        raise

    viewport_text = str(read["text"])
    scrolled_hint = detect_agent_scroll_indicator(agent_kind, viewport_text)
    if scrolled_hint is not None and read_transcript_lines is not None and session_id:
        extracted = _try_transcript()
        if extracted:
            composed = compose_transcript_fallback_text(
                extracted,
                viewport_text,
                agent_status=agent_status,
                max_lines=lines,
            )
            return composed, f"{agent_kind}-transcript-fallback", scrolled_hint, None
        return (
            viewport_text,
            source,
            scrolled_hint,
            f"Pane {pane_id} is scrolled ({scrolled_hint}); local transcript unavailable",
        )
    return viewport_text, source, scrolled_hint, None


def scroll_pane_to_bottom(
    pane_id: str,
    *,
    read_pane: ReadPaneFn,
    has_agent: bool,
    agent_kind: str | None = None,
    agent_status: str = "unknown",
    send_keys: SendKeysFn | None = None,
    scroll_host_bottom: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    settle_seconds: float = 0.15,
    max_pagedown_bursts: int = 4,
) -> tuple[bool, str | None, str | None]:
    """Reset host scrollback and/or send bottom-scroll keys to clear scrolled TUI viewports."""
    if scroll_host_bottom is not None:
        try:
            scroll_host_bottom(pane_id)
        except CliError:
            pass

    if agent_kind not in {"agy", "claude"} or send_keys is None:
        return (False, "host-scroll" if scroll_host_bottom is not None else None, None)

    if agent_status == "blocked":
        return (
            False,
            None,
            f"Skipped --scroll-bottom key injection for blocked pane {pane_id}",
        )

    read = read_pane(pane_id, has_agent=has_agent, source="visible", lines=40)
    if detect_agent_scroll_indicator(agent_kind, str(read["text"])) is None:
        return False, None, None

    try:
        send_keys(pane_id, ["ctrl+end"])
    except CliError:
        pass
    else:
        sleep_fn(settle_seconds)
        after = read_pane(pane_id, has_agent=has_agent, source="visible", lines=40)
        if detect_agent_scroll_indicator(agent_kind, str(after["text"])) is None:
            return True, "ctrl+end", None

    for _ in range(max_pagedown_bursts):
        try:
            send_keys(pane_id, ["pagedown", "pagedown", "pagedown"])
        except CliError as exc:
            return (
                False,
                None,
                f"Failed to scroll pane {pane_id} via send-keys: {exc.message}",
            )
        sleep_fn(settle_seconds)
        after = read_pane(pane_id, has_agent=has_agent, source="visible", lines=40)
        if detect_agent_scroll_indicator(agent_kind, str(after["text"])) is None:
            return True, "pagedown", None

    return (
        True,
        "pagedown-partial",
        f"Pane {pane_id} still scrolled after {max_pagedown_bursts} pagedown bursts",
    )


def _make_digest_peek(
    *,
    tab_id: str,
    tab_label: str,
    pane_id: str,
    agent_kind: str | None,
    agent_status: str,
    is_primary: bool,
    lines: int,
    raw_text: str,
    compact: bool,
    max_chars: int | None,
    web_url: str | None = None,
    effective_source: str | None = None,
    scrolled_hint: str | None = None,
) -> DigestPeek:
    if compact or max_chars is not None:
        text, truncated = compact_peek_text(raw_text, max_chars=max_chars)
    else:
        text, truncated = raw_text, False
    return DigestPeek(
        tab_id=tab_id,
        tab_label=tab_label,
        pane_id=pane_id,
        agent_kind=agent_kind,
        agent_status=agent_status,
        is_primary=is_primary,
        lines=lines,
        text=text,
        truncated=truncated,
        web_url=web_url,
        effective_source=effective_source,
        scrolled_hint=scrolled_hint,
    )


def execute_digest(
    spaces: Sequence[SpaceSnapshot],
    *,
    read_pane: ReadPaneFn,
    include_all: bool = False,
    workspace: str | None = None,
    peek_lines: int = 40,
    peek_source: str = "recent-unwrapped",
    read_transcript_lines: ReadTranscriptLinesFn | None = None,
) -> tuple[DigestResult, list[str]]:
    """Build a non-blocking status digest and harvest attention/target pane snippets."""
    result, _cursor, warnings = execute_digest_with_cursor(
        spaces,
        read_pane=read_pane,
        include_all=include_all,
        workspace=workspace,
        peek_lines=peek_lines,
        peek_source=peek_source,
        since_last=False,
        read_transcript_lines=read_transcript_lines,
    )
    return result, warnings


def execute_digest_with_cursor(
    spaces: Sequence[SpaceSnapshot],
    *,
    read_pane: ReadPaneFn,
    include_all: bool = False,
    include_idle: bool = False,
    workspace: str | None = None,
    peek_lines: int = 40,
    peek_source: str = "recent-unwrapped",
    compact: bool = False,
    max_peek_chars: int | None = None,
    since_last: bool = False,
    prev_cursor: DigestCursor | None = None,
    cursor_scope: str = "default",
    now: float | None = None,
    ignore_output_updates: bool = False,
    wait_subtabs_done: bool = False,
    web_ui_base_url: str | None = None,
    web_ui_view: str = DEFAULT_WEB_UI_VIEW,
    web_ui_machine: str | None = None,
    read_transcript_lines: ReadTranscriptLinesFn | None = None,
) -> tuple[DigestResult, DigestCursor, list[str]]:
    """Build a non-blocking digest with optional delta cursor deduplication and compact peeks."""
    counts: dict[str, int] = {}
    sub_tabs_blocked_count = 0
    for space in spaces:
        counts[space.attention] = counts.get(space.attention, 0) + 1
        if space.sub_tabs.any_blocked:
            sub_tabs_blocked_count += 1

    active_work = has_active_work(spaces)
    max_chars = (
        max_peek_chars
        if max_peek_chars is not None
        else (DEFAULT_MAX_PEEK_CHARS if compact else None)
    )
    prev_map = prev_cursor.entries_map() if prev_cursor is not None else {}

    entries: list[DigestEntry] = []
    warnings: list[str] = []
    still_blocked: list[dict[str, str]] = []
    next_cursor_entries: dict[str, DigestCursorEntry] = {}

    for space in spaces:
        pane = space.primary_pane
        curr_pane_id = pane.pane_id if pane else None
        curr_agent_kind = pane.agent_kind if pane else None
        curr_raw = pane.raw_status if pane else "unknown"
        curr_eff = pane.effective_status if pane else space.attention
        curr_rev = pane.revision if pane else 0
        is_idle_agent = space.attention == "idle" and curr_agent_kind is not None
        is_settled_agent = space.attention in {"blocked", "done"} or is_idle_agent

        prev = prev_map.get(space.workspace_id)
        cached_primary_raw: str | None = None
        cached_primary_source: str | None = None
        cached_primary_hint: str | None = None
        curr_peek_hash = (
            prev.peek_hash
            if (
                prev is not None
                and prev.primary_pane_id == curr_pane_id
                and prev.revision == curr_rev
            )
            else None
        )

        # Track sub-tab blocked changes and hashes.
        prev_sub_map = {pid: (rev, ph) for pid, rev, ph in (prev.blocked_subtabs if prev else ())}
        curr_blocked_subtabs: list[tuple[str, int, str | None]] = []
        subtab_reads: list[tuple[dict[str, Any], str | None, str | None, str | None]] = []

        if since_last:
            primary_reason: str | None = None
            if prev_cursor is None:
                if (
                    space.attention in {"blocked", "done"}
                    or space.sub_tabs.any_blocked
                    or (include_idle and is_idle_agent)
                ):
                    primary_reason = "initial"
            elif prev is None:
                if (
                    space.attention in {"blocked", "done"}
                    or space.sub_tabs.any_blocked
                    or (include_idle and is_idle_agent)
                ):
                    primary_reason = "new_workspace"
            else:
                if space.attention == "blocked" and prev.attention != "blocked":
                    primary_reason = "newly_blocked"
                elif space.attention == "done" and prev.attention != "done":
                    primary_reason = "settled_done"
                elif is_idle_agent and prev.effective_status in {
                    "working",
                    "busy_bg",
                    "unknown",
                    "blocked",
                }:
                    primary_reason = "settled_idle"
                elif curr_pane_id != prev.primary_pane_id and is_settled_agent:
                    primary_reason = "pane_changed"
                elif (
                    not ignore_output_updates
                    and is_settled_agent
                    and curr_rev != prev.revision
                    and pane is not None
                    and peek_lines > 0
                ):
                    try:
                        raw_text, eff_src, scr_hint, warn_msg = read_pane_with_fallback(
                            pane.pane_id,
                            read_pane=read_pane,
                            has_agent=pane.agent_kind is not None,
                            source=peek_source,
                            lines=peek_lines,
                            agent_kind=pane.agent_kind,
                            agent_status=pane.effective_status,
                            session_id=pane.session_id,
                            cwd=pane.cwd,
                            read_transcript_lines=read_transcript_lines,
                            strict_transcript=False,
                        )
                        if warn_msg:
                            warnings.append(f"{space.workspace_id} ({pane.pane_id}): {warn_msg}")
                        curr_peek_hash = hash_peek_text(raw_text)
                        if prev.peek_hash is None or curr_peek_hash != prev.peek_hash:
                            primary_reason = "output_updated"
                            cached_primary_raw = raw_text
                            cached_primary_source = eff_src
                            cached_primary_hint = scr_hint
                    except CliError as exc:
                        warnings.append(f"{space.workspace_id} ({pane.pane_id}): {exc.message}")

            for bp in space.sub_tabs.blocked_panes:
                bp_pid = str(bp["pane_id"])
                bp_rev = int(bp.get("revision") or 0)
                bp_kind = bp.get("agent_kind") if isinstance(bp.get("agent_kind"), str) else None
                bp_sid = bp.get("session_id") if isinstance(bp.get("session_id"), str) else None
                bp_cwd = bp.get("cwd") if isinstance(bp.get("cwd"), str) else None
                prev_sub = prev_sub_map.get(bp_pid)
                if prev_cursor is None or prev_sub is None:
                    subtab_reads.append((bp, None, None, None))
                elif bp_rev != prev_sub[0] and peek_lines > 0:
                    try:
                        bp_raw, bp_eff_src, bp_hint, bp_warn = read_pane_with_fallback(
                            bp_pid,
                            read_pane=read_pane,
                            has_agent=True,
                            source=peek_source,
                            lines=peek_lines,
                            agent_kind=bp_kind,
                            agent_status="blocked",
                            session_id=bp_sid,
                            cwd=bp_cwd,
                            read_transcript_lines=read_transcript_lines,
                            strict_transcript=False,
                        )
                        if bp_warn:
                            warnings.append(f"{space.workspace_id} ({bp_pid}): {bp_warn}")
                        bp_hash = hash_peek_text(bp_raw)
                        if prev_sub[1] is None or bp_hash != prev_sub[1]:
                            subtab_reads.append((bp, bp_raw, bp_eff_src, bp_hint))
                        else:
                            curr_blocked_subtabs.append((bp_pid, bp_rev, prev_sub[1]))
                    except CliError as exc:
                        warnings.append(f"{space.workspace_id} ({bp_pid}): {exc.message}")
                        curr_blocked_subtabs.append((bp_pid, bp_rev, prev_sub[1]))
                else:
                    curr_blocked_subtabs.append((bp_pid, bp_rev, prev_sub[1]))

            if wait_subtabs_done and prev_cursor is not None and prev is not None:
                if (
                    space.sub_tabs.any_working
                    and primary_reason in {"settled_done", "settled_idle", "output_updated"}
                    and space.attention != "blocked"
                ):
                    primary_reason = None
                elif (
                    primary_reason is None
                    and prev.subtabs_working
                    and not space.sub_tabs.any_working
                    and is_settled_agent
                    and space.attention != "blocked"
                ):
                    primary_reason = "subtabs_settled"

            if primary_reason is not None:
                change_reason: str | None = primary_reason
            elif subtab_reads:
                change_reason = "initial" if prev_cursor is None else "subtab_blocked"
            else:
                change_reason = None

            needs_attention = (
                space.attention in {"blocked", "done"}
                or space.sub_tabs.any_blocked
                or (include_idle and is_idle_agent)
            )
            include_entry = change_reason is not None or include_all or workspace is not None
            if not include_entry and (space.attention == "blocked" or space.sub_tabs.any_blocked):
                sb_pane_id: str | None = None
                if space.attention == "blocked" and pane is not None:
                    sb_pane_id = pane.pane_id
                elif space.sub_tabs.blocked_panes:
                    sb_pane_id = str(space.sub_tabs.blocked_panes[0].get("pane_id") or "") or None
                elif pane is not None:
                    sb_pane_id = pane.pane_id
                sb_item: dict[str, str] = {
                    "workspace_id": space.workspace_id,
                    "label": space.label,
                    "reason": (
                        "primary_blocked" if space.attention == "blocked" else "subtab_blocked"
                    ),
                }
                sb_url = build_web_ui_url(
                    web_ui_base_url,
                    workspace_id=space.workspace_id,
                    label=space.label,
                    pane_id=sb_pane_id,
                    view=web_ui_view,
                    machine=web_ui_machine,
                )
                if sb_url is not None:
                    if sb_pane_id is not None:
                        sb_item["pane_id"] = sb_pane_id
                    sb_item["web_url"] = sb_url
                still_blocked.append(sb_item)
        else:
            change_reason = None
            needs_attention = (
                space.attention in {"blocked", "done"}
                or space.sub_tabs.any_blocked
                or (include_idle and is_idle_agent)
            )
            include_entry = needs_attention or include_all or workspace is not None
            subtab_reads = [(bp, None, None, None) for bp in space.sub_tabs.blocked_panes]

        peeks: list[DigestPeek] = []
        if include_entry and peek_lines > 0:
            should_peek_primary = pane is not None and (
                (
                    not since_last
                    and (
                        space.attention in {"blocked", "done"}
                        or (include_idle and is_idle_agent)
                        or workspace is not None
                    )
                )
                or (
                    since_last
                    and change_reason is not None
                    and (
                        space.attention in {"blocked", "done"}
                        or is_idle_agent
                        or workspace is not None
                    )
                )
            )
            if should_peek_primary and pane is not None:
                try:
                    if cached_primary_raw is None:
                        cached_primary_raw, cached_primary_source, cached_primary_hint, warn_msg = (
                            read_pane_with_fallback(
                                pane.pane_id,
                                read_pane=read_pane,
                                has_agent=pane.agent_kind is not None,
                                source=peek_source,
                                lines=peek_lines,
                                agent_kind=pane.agent_kind,
                                agent_status=pane.effective_status,
                                session_id=pane.session_id,
                                cwd=pane.cwd,
                                read_transcript_lines=read_transcript_lines,
                                strict_transcript=False,
                            )
                        )
                        if warn_msg:
                            warnings.append(f"{space.workspace_id} ({pane.pane_id}): {warn_msg}")
                    curr_peek_hash = hash_peek_text(cached_primary_raw)
                    peeks.append(
                        _make_digest_peek(
                            tab_id=space.primary_tab_id or "",
                            tab_label=strip_tab_decorations(space.primary_tab_label or "Tab 1"),
                            pane_id=pane.pane_id,
                            agent_kind=pane.agent_kind,
                            agent_status=pane.effective_status,
                            is_primary=True,
                            lines=peek_lines,
                            raw_text=cached_primary_raw,
                            compact=compact,
                            max_chars=max_chars,
                            web_url=build_web_ui_url(
                                web_ui_base_url,
                                workspace_id=space.workspace_id,
                                label=space.label,
                                pane_id=pane.pane_id,
                                view=web_ui_view,
                                machine=web_ui_machine,
                            ),
                            effective_source=(
                                cached_primary_source
                                if cached_primary_source and cached_primary_source != peek_source
                                else None
                            ),
                            scrolled_hint=cached_primary_hint,
                        )
                    )
                except CliError as exc:
                    warnings.append(f"{space.workspace_id} ({pane.pane_id}): {exc.message}")

            for bp, pre_raw, pre_src, pre_hint in subtab_reads:
                bp_pane_id = str(bp["pane_id"])
                bp_rev = int(bp.get("revision") or 0)
                bp_kind = bp.get("agent_kind") if isinstance(bp.get("agent_kind"), str) else None
                bp_sid = bp.get("session_id") if isinstance(bp.get("session_id"), str) else None
                bp_cwd = bp.get("cwd") if isinstance(bp.get("cwd"), str) else None
                try:
                    if pre_raw is None:
                        bp_raw, bp_eff_src, bp_hint, bp_warn = read_pane_with_fallback(
                            bp_pane_id,
                            read_pane=read_pane,
                            has_agent=True,
                            source=peek_source,
                            lines=peek_lines,
                            agent_kind=bp_kind,
                            agent_status="blocked",
                            session_id=bp_sid,
                            cwd=bp_cwd,
                            read_transcript_lines=read_transcript_lines,
                            strict_transcript=False,
                        )
                        if bp_warn:
                            warnings.append(f"{space.workspace_id} ({bp_pane_id}): {bp_warn}")
                    else:
                        bp_raw, bp_eff_src, bp_hint = pre_raw, pre_src, pre_hint
                    curr_blocked_subtabs.append((bp_pane_id, bp_rev, hash_peek_text(bp_raw)))
                    peeks.append(
                        _make_digest_peek(
                            tab_id=str(bp["tab_id"]),
                            tab_label=str(bp["tab_label"]),
                            pane_id=bp_pane_id,
                            agent_kind=bp_kind,
                            agent_status="blocked",
                            is_primary=False,
                            lines=peek_lines,
                            raw_text=bp_raw,
                            compact=compact,
                            max_chars=max_chars,
                            web_url=build_web_ui_url(
                                web_ui_base_url,
                                workspace_id=space.workspace_id,
                                label=space.label,
                                pane_id=bp_pane_id,
                                view=web_ui_view,
                                machine=web_ui_machine,
                            ),
                            effective_source=(
                                bp_eff_src if bp_eff_src and bp_eff_src != peek_source else None
                            ),
                            scrolled_hint=bp_hint,
                        )
                    )
                except CliError as exc:
                    warnings.append(f"{space.workspace_id} ({bp_pane_id}): {exc.message}")
                    curr_blocked_subtabs.append((bp_pane_id, bp_rev, None))
        elif since_last:
            for bp, pre_raw, _pre_src, _pre_hint in subtab_reads:
                bp_pane_id = str(bp["pane_id"])
                bp_rev = int(bp.get("revision") or 0)
                bp_hash = hash_peek_text(pre_raw) if pre_raw is not None else None
                curr_blocked_subtabs.append((bp_pane_id, bp_rev, bp_hash))

        # Deduplicate & sort blocked_subtabs in cursor entry.
        subtab_by_pid = {pid: (pid, rev, ph) for pid, rev, ph in curr_blocked_subtabs}
        next_cursor_entries[space.workspace_id] = DigestCursorEntry(
            workspace_id=space.workspace_id,
            label=space.label,
            primary_pane_id=curr_pane_id,
            agent_kind=curr_agent_kind,
            raw_status=curr_raw,
            effective_status=curr_eff,
            attention=space.attention,
            revision=curr_rev,
            peek_hash=curr_peek_hash,
            blocked_subtabs=tuple(sorted(subtab_by_pid.values(), key=lambda t: t[0])),
            deleted_hint=space.deleted_hint,
            subtabs_working=space.sub_tabs.any_working,
        )

        if include_entry:
            primary_web_url = build_web_ui_url(
                web_ui_base_url,
                workspace_id=space.workspace_id,
                label=space.label,
                pane_id=curr_pane_id,
                view=web_ui_view,
                machine=web_ui_machine,
            )
            entry_web_url = primary_web_url or (peeks[0].web_url if peeks else None)
            entries.append(
                DigestEntry(
                    space=space,
                    needs_attention=needs_attention,
                    peeks=tuple(peeks),
                    change_reason=change_reason,
                    web_url=entry_web_url,
                )
            )

    closed_workspaces: list[dict[str, str]] = []
    if since_last and prev_cursor is not None:
        current_ids = {s.workspace_id for s in spaces}
        for wid, prev_entry in sorted(prev_map.items()):
            if wid not in current_ids:
                closed_workspaces.append({"workspace_id": wid, "label": prev_entry.label})

    changed_flag: bool | None = None
    if since_last:
        changed_flag = bool(
            any(entry.change_reason is not None for entry in entries) or closed_workspaces
        )

    next_cursor = DigestCursor(
        schema_version=1,
        scope=cursor_scope,
        updated_at=now if now is not None else time.time(),
        workspaces=next_cursor_entries,
    )
    return (
        DigestResult(
            total_workspaces=len(spaces),
            counts=counts,
            sub_tabs_blocked_count=sub_tabs_blocked_count,
            entries=tuple(entries),
            peek_lines=peek_lines,
            include_all=include_all,
            has_active_work=active_work,
            since_last=since_last,
            changed=changed_flag,
            compact=compact,
            cursor_scope=cursor_scope if since_last else None,
            still_blocked=tuple(still_blocked),
            closed_workspaces=tuple(closed_workspaces),
        ),
        next_cursor,
        warnings,
    )


VALID_ROTATE_AUTO_MODES = ("foreground", "daemon")


def render_handoff_markdown(payload: Mapping[str, Any]) -> str:
    """Render a compact human- and agent-readable Markdown handoff note."""
    ws_id = payload.get("workspace_id", "")
    tab_id = payload.get("tab_id", "")
    old_pane = payload.get("old_pane_id", "")
    new_pane = payload.get("new_pane_id", "")
    gen = payload.get("generation", 1)
    status = str(payload.get("status") or "").strip().lower()
    cursor_name = payload.get("cursor_name") or "(auto)"
    rotate_ctx = payload.get("rotate_ctx", DEFAULT_ROTATE_CTX)
    rotate_tokens = payload.get("rotate_tokens")
    auto_mode = str(payload.get("auto_mode") or "foreground")
    auto_config = payload.get("auto_config") or "default"
    decisions = payload.get("pending_decisions") or []
    note = payload.get("note") or ""
    audit_tail = payload.get("recent_audit") or []
    has_pending_cursor = bool(payload.get("has_pending_cursor", False))
    auto_state = payload.get("auto_state")
    launcher = payload.get("launcher")
    model = payload.get("model")
    effort = payload.get("effort")
    tokens_hint = f" --rotate-tokens {rotate_tokens}" if rotate_tokens else ""

    lines = [
        f"# Herdr Commander Handoff — {ws_id} (Generation {gen})",
        "",
        f"- **Workspace / Tab**: `{ws_id}` / `{tab_id}`",
        f"- **Retiring Pane (`--ack`)**: `{old_pane}`",
        f"- **Successor Pane**: `{new_pane}`",
        f"- **Digest Cursor**: `{cursor_name}`",
        (
            f"- **Auto Config**: `{auto_config}` "
            f"(auto_mode={auto_mode}, `--rotate-ctx {rotate_ctx}`{tokens_hint})"
        ),
    ]
    if status == "failed":
        err_note = str(payload.get("error") or "")
        lines.append(f"- **Status**: `failed` ({err_note})")
    if launcher or model or effort:
        parts = [str(launcher)] if launcher else []
        if model:
            parts.append(f"model={model}")
        if effort:
            parts.append(f"effort={effort}")
        lines.append(f"- **Launcher / Model**: `{' '.join(parts)}`")
    if has_pending_cursor:
        lines.append(
            "- **Pending Uncommitted Cursor**: yes (inspect via `hcmd digest --since-last "
            "--no-advance` and commit via `hcmd digest --commit-cursor` after processing)"
        )
    resume_step_3 = (
        "3. Verify `/hcmd-auto-status` daemon mode and return control."
        if auto_mode == "daemon"
        else (
            "3. Resume foreground auto mode via `/hcmd-auto-serve` (`hcmd auto serve`) with "
            f"`--rotate-ctx {rotate_ctx}`{tokens_hint}."
        )
    )
    lines.extend(
        [
            "",
            "## Resume Checklist",
            "",
            (
                f"1. Run `hcmd digest --since-last --no-advance --compact --json` "
                f"(or `--cursor {cursor_name}` if named)."
            ),
            (
                "2. Complete `/hcmd-init` reconciliation, "
                f"then retire the old pane with `hcmd rotate --ack {old_pane} --json`."
            ),
            resume_step_3,
        ]
    )
    if note:
        lines.extend(["", "## Commander Note", "", str(note)])
    lines.extend(["", "## Pending Human Decisions", ""])
    if decisions:
        lines.extend(f"- {item}" for item in decisions)
    else:
        lines.append("- None recorded.")
    lines.extend(["", "## Auto Circuit-Breaker State", ""])
    state_lines: list[str] = []
    if isinstance(auto_state, Mapping):
        spaces_raw = auto_state.get("spaces")
        if isinstance(spaces_raw, Mapping):
            for wid, entry in sorted(spaces_raw.items()):
                if not isinstance(entry, Mapping):
                    continue
                cnt = int(entry.get("consecutive") or 0)
                tripped = bool(entry.get("tripped", False))
                if cnt > 0 or tripped:
                    flag = " [TRIPPED]" if tripped else ""
                    state_lines.append(f"- Space `{wid}`: consecutive={cnt}{flag}")
        prs_raw = auto_state.get("prs")
        if isinstance(prs_raw, Mapping):
            for pr, entry in sorted(prs_raw.items()):
                if not isinstance(entry, Mapping):
                    continue
                cnt = int(entry.get("sync_count") or 0)
                tripped = bool(entry.get("tripped", False))
                if cnt > 0 or tripped:
                    flag = " [TRIPPED]" if tripped else ""
                    state_lines.append(f"- PR `#{pr}`: sync_count={cnt}{flag}")
    if state_lines:
        lines.extend(state_lines)
    else:
        lines.append("- All counters at 0.")
    lines.extend(["", "## Recent Auto-Audit Tail", ""])
    if audit_tail:
        lines.extend(["```jsonl", *(str(line) for line in audit_tail), "```"])
    else:
        lines.append("- No recent audit entries.")
    return "\n".join(lines) + "\n"


def build_rotate_bootstrap_prompt(
    *,
    handoff_md_path: str,
    old_pane_id: str,
    cursor_name: str | None,
    rotate_ctx: int,
    model: str | None = None,
    effort: str | None = None,
    rotate_tokens: int | None = None,
    auto_mode: str = "foreground",
) -> str:
    """Build the successor pane's bootstrap prompt for 2-phase same-tab rotation."""
    cursor_hint = f" --cursor {cursor_name}" if cursor_name else ""
    tokens_hint = f" --rotate-tokens {rotate_tokens}" if rotate_tokens else ""
    model_hint = ""
    if model or effort:
        bits = [f"model={model}" if model else None, f"effort={effort}" if effort else None]
        model_hint = f" ({', '.join(b for b in bits if b)})"
    step_4 = (
        "4. Verify `/hcmd-auto-status` daemon mode and return control."
        if auto_mode == "daemon"
        else (
            "4. Resume foreground auto mode via `/hcmd-auto-serve` (`hcmd auto serve`, "
            f"context rotation threshold `--rotate-ctx {rotate_ctx}`{tokens_hint}{cursor_hint})."
        )
    )
    return (
        f"Commander context rotation handoff{model_hint}: read `{handoff_md_path}` first.\n"
        "1. Follow `/hcmd-init` handoff resume procedure.\n"
        f"2. Run `hcmd digest --since-last --no-advance{cursor_hint} --compact --json` "
        "to inspect live Spaces without dropping deltas.\n"
        "3. ONLY AFTER init completes cleanly, retire the previous pane with "
        f"`hcmd rotate --ack {old_pane_id} --json`.\n"
        f"{step_4}"
    )


@dataclass(frozen=True)
class RotatePlan:
    """Validated plan for initiating a 2-phase same-tab pane rotation."""

    workspace_id: str
    tab_id: str
    old_pane_id: str
    cwd: str
    launcher: str
    direction: str
    rotate_ctx: int
    cooldown: float
    generation: int
    cursor_name: str | None
    auto_config: str | None
    pending_decisions: tuple[str, ...]
    note: str | None
    model: str | None = None
    effort: str | None = None
    rotate_tokens: int | None = None
    auto_mode: str = "foreground"


def plan_rotate(
    *,
    caller: CallerContext,
    tabs: Sequence[WorkspaceTabInfo],
    launcher_name: str | None = None,
    direction: str = "right",
    rotate_ctx: int | None = None,
    cooldown: float = DEFAULT_ROTATE_COOLDOWN,
    prev_handoff: Mapping[str, Any] | None = None,
    cursor_name: str | None = None,
    auto_config: str | None = None,
    pending_decisions: Sequence[str] = (),
    note: str | None = None,
    force: bool = False,
    now: float | None = None,
    model: str | None = None,
    effort: str | None = None,
    rotate_tokens: int | None = None,
    auto_mode: str | None = None,
) -> RotatePlan:
    """Validate authority, launcher, direction, and cooldown before same-tab rotation."""
    if caller.role == "pane_worker" and not force:
        raise CliError(
            "NOT_TAB_LEAD",
            "Pane workers cannot initiate pane rotation without `--force`.",
            "Run `hcmd rotate` from the primary Commander pane (`panes[0]`).",
            details=caller.to_dict(),
        )
    prev = prev_handoff if isinstance(prev_handoff, Mapping) else None
    resolved_launcher = (
        launcher_name.strip() if isinstance(launcher_name, str) and launcher_name.strip() else None
    )
    if resolved_launcher is None and prev is not None:
        raw_prev_launcher = prev.get("launcher")
        if isinstance(raw_prev_launcher, str) and raw_prev_launcher.strip():
            prev_spec = LAUNCHERS.get(raw_prev_launcher.strip())
            if prev_spec is not None and prev_spec.launches_agent:
                resolved_launcher = prev_spec.name
    if resolved_launcher is None:
        resolved_launcher = "ai-agent"

    spec = LAUNCHERS.get(resolved_launcher)
    if spec is None or not spec.launches_agent:
        valid = ", ".join(k for k, v in LAUNCHERS.items() if v.launches_agent)
        raise CliError(
            "INVALID_LAUNCHER",
            f"Rotation requires an AI agent launcher, got {resolved_launcher!r}.",
            f"Choose one of: {valid}.",
            exit_code=EXIT_USAGE,
        )
    clean_model, clean_effort = _validate_model_and_effort(spec, model, effort)
    if direction not in VALID_SPLIT_DIRECTIONS:
        raise CliError(
            "INVALID_DIRECTION",
            f"Unsupported split direction {direction!r}.",
            f"Choose one of: {', '.join(VALID_SPLIT_DIRECTIONS)}.",
            exit_code=EXIT_USAGE,
        )

    resolved_rotate_ctx = rotate_ctx
    if resolved_rotate_ctx is None and prev is not None:
        raw_prev_ctx = prev.get("rotate_ctx")
        if isinstance(raw_prev_ctx, int) and not isinstance(raw_prev_ctx, bool):
            if 1 <= raw_prev_ctx <= 100:
                resolved_rotate_ctx = raw_prev_ctx
    if resolved_rotate_ctx is None:
        resolved_rotate_ctx = DEFAULT_ROTATE_CTX

    if not (1 <= resolved_rotate_ctx <= 100):
        raise CliError(
            "INVALID_ROTATE_CTX",
            f"--rotate-ctx must be between 1 and 100, got {resolved_rotate_ctx}.",
            f"Pass e.g. `--rotate-ctx {DEFAULT_ROTATE_CTX}`.",
            exit_code=EXIT_USAGE,
        )

    resolved_rotate_tokens = rotate_tokens
    if resolved_rotate_tokens is None and prev is not None:
        raw_prev_tokens = prev.get("rotate_tokens")
        if isinstance(raw_prev_tokens, int) and not isinstance(raw_prev_tokens, bool):
            if raw_prev_tokens > 0:
                resolved_rotate_tokens = raw_prev_tokens
    if resolved_rotate_tokens is not None and resolved_rotate_tokens <= 0:
        raise CliError(
            "INVALID_ROTATE_TOKENS",
            f"--rotate-tokens must be a positive integer, got {resolved_rotate_tokens}.",
            "Pass e.g. `--rotate-tokens 60k`.",
            exit_code=EXIT_USAGE,
        )

    resolved_cursor = cursor_name
    if resolved_cursor is None and prev is not None:
        raw_prev_cursor = prev.get("cursor_name")
        if isinstance(raw_prev_cursor, str) and raw_prev_cursor.strip():
            resolved_cursor = raw_prev_cursor.strip()

    resolved_auto_config = auto_config
    if resolved_auto_config is None and prev is not None:
        raw_prev_cfg = prev.get("auto_config")
        if isinstance(raw_prev_cfg, str) and raw_prev_cfg.strip():
            resolved_auto_config = raw_prev_cfg.strip()

    resolved_auto_mode = auto_mode
    if resolved_auto_mode is None and prev is not None:
        raw_prev_mode = prev.get("auto_mode")
        if isinstance(raw_prev_mode, str) and raw_prev_mode.strip() in VALID_ROTATE_AUTO_MODES:
            resolved_auto_mode = raw_prev_mode.strip()
    if resolved_auto_mode is None:
        resolved_auto_mode = "foreground"
    if resolved_auto_mode not in VALID_ROTATE_AUTO_MODES:
        modes_str = ", ".join(VALID_ROTATE_AUTO_MODES)
        raise CliError(
            "INVALID_AUTO_MODE",
            f"--auto-mode must be one of {modes_str}, got {resolved_auto_mode!r}.",
            "Pass `--auto-mode foreground` or `--auto-mode daemon`.",
            exit_code=EXIT_USAGE,
        )

    if cooldown < 0:
        raise CliError(
            "INVALID_COOLDOWN",
            f"--cooldown cannot be negative, got {cooldown}.",
            "Pass 0 or a positive number of seconds (default: 300).",
            exit_code=EXIT_USAGE,
        )

    current_time = now if now is not None else time.time()
    prev_gen = 0
    if prev is not None:
        prev_gen = int(prev.get("generation") or 0)
        prev_status = str(prev.get("status") or "").strip().lower()
        last_ts = float(prev.get("created_at") or 0.0)
        elapsed = current_time - last_ts
        if (
            not force
            and prev_status != "failed"
            and cooldown > 0
            and last_ts > 0
            and elapsed < cooldown
        ):
            rem = cooldown - elapsed
            raise CliError(
                "ROTATE_COOLDOWN_ACTIVE",
                (
                    f"Rotation cooldown active ({rem:.0f}s remaining of {cooldown:.0f}s); "
                    "refusing potential rotation loop."
                ),
                "Wait for cooldown to expire or pass `--force` to override.",
                details={
                    "cooldown_remaining_seconds": round(rem, 1),
                    "cooldown_seconds": cooldown,
                    "generation": prev_gen,
                    "last_rotated_at": last_ts,
                },
            )

    caller_tab = next((t for t in tabs if t.tab_id == caller.tab_id), None)
    caller_pane = (
        next((p for p in caller_tab.panes if p.pane_id == caller.pane_id), None)
        if caller_tab
        else None
    )
    cwd = caller_pane.cwd if caller_pane and caller_pane.cwd else os.getcwd()
    resolved_dir = "right" if direction == "auto" else direction

    return RotatePlan(
        workspace_id=caller.workspace_id,
        tab_id=caller.tab_id,
        old_pane_id=caller.pane_id,
        cwd=cwd,
        launcher=spec.name,
        direction=resolved_dir,
        rotate_ctx=resolved_rotate_ctx,
        cooldown=cooldown,
        generation=prev_gen + 1,
        cursor_name=resolved_cursor,
        auto_config=resolved_auto_config,
        pending_decisions=tuple(d for d in pending_decisions if d.strip()),
        note=note,
        model=clean_model,
        effort=clean_effort,
        rotate_tokens=resolved_rotate_tokens,
        auto_mode=resolved_auto_mode,
    )


def execute_rotate(
    plan: RotatePlan,
    *,
    client: SnapshotClient,
    split_pane: SplitPaneFn,
    run_pane: RunPaneFn,
    start_agent: StartAgentFn,
    prompt_fn: PromptAgentFn,
    env: Mapping[str, str],
    handoff_json_path: str,
    handoff_md_path: str,
    save_handoff: Callable[[Mapping[str, Any], str], None],
    recent_audit: Sequence[str] = (),
    select_backend: SelectBackendFn | None = None,
    trust_workspace: TrustWorkspaceFn | None = None,
    read_pane: ReadPaneFn | None = None,
    send_keys: SendKeysFn | None = None,
    close_pane: ClosePaneFn | None = None,
    dry_run: bool = False,
    ready_timeout: float = 45.0,
    verify_timeout: float = 10.0,
    poll_interval: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    now: float | None = None,
    auto_state: Mapping[str, Any] | None = None,
    has_pending_cursor: bool = False,
) -> RotateResult:
    """Split caller tab, launch successor agent, save handoff, and verify startup prompt."""
    spec = LAUNCHERS[plan.launcher]
    predicted_agent = _single_agent(spec)
    if spec.selects_backend and select_backend is not None:
        predicted_agent = resolve_backend_agent(select_backend())

    if dry_run:
        return RotateResult(
            mode="rotate",
            dry_run=True,
            workspace_id=plan.workspace_id,
            tab_id=plan.tab_id,
            old_pane_id=plan.old_pane_id,
            new_pane_id=None,
            launcher=plan.launcher,
            agent_kind=predicted_agent,
            agent_status=None,
            generation=plan.generation,
            status="dry_run",
            handoff_json_path=handoff_json_path,
            handoff_md_path=handoff_md_path,
            old_pane_closed=False,
            prompt_sent=False,
            model=plan.model,
            effort=plan.effort,
            rotate_ctx=plan.rotate_ctx,
            rotate_tokens=plan.rotate_tokens,
            auto_mode=plan.auto_mode,
        )

    created = split_pane(
        plan.old_pane_id,
        direction=plan.direction,
        cwd=plan.cwd,
        env_vars=None,
    )
    new_pane_id = str(created["pane_id"])

    def _cleanup_new_pane() -> None:
        if close_pane is None:
            return
        try:
            close_pane(new_pane_id)
        except Exception:
            pass

    if trust_workspace is not None and plan.cwd:
        trust_workspace(plan.cwd, spec.expected_agents, env)

    agent_name = sanitize_agent_name(
        f"cmd-g{plan.generation}",
        collect_live_agent_names(client.snapshot()),
        fallback="commander",
    )
    try:
        pane = _launch_agent_in_pane(
            spec=spec,
            workspace_id=plan.workspace_id,
            pane_id=new_pane_id,
            agent_name=agent_name,
            env=env,
            client=client,
            run_pane=run_pane,
            start_agent=start_agent,
            ready_timeout=ready_timeout,
            poll_interval=poll_interval,
            sleep_fn=sleep_fn,
            read_pane=read_pane,
            send_keys=send_keys,
            model=plan.model,
            effort=plan.effort,
        )
    except Exception:
        _cleanup_new_pane()
        raise

    created_ts = now if now is not None else time.time()
    payload: dict[str, Any] = {
        "schema_version": 1,
        "status": "pending_ack",
        "workspace_id": plan.workspace_id,
        "tab_id": plan.tab_id,
        "old_pane_id": plan.old_pane_id,
        "new_pane_id": new_pane_id,
        "launcher": plan.launcher,
        "generation": plan.generation,
        "created_at": round(created_ts, 3),
        "cursor_name": plan.cursor_name,
        "rotate_ctx": plan.rotate_ctx,
        "auto_mode": plan.auto_mode,
        "auto_config": plan.auto_config,
        "pending_decisions": list(plan.pending_decisions),
        "note": plan.note,
        "recent_audit": list(recent_audit),
        "has_pending_cursor": bool(has_pending_cursor),
    }
    if plan.rotate_tokens is not None:
        payload["rotate_tokens"] = plan.rotate_tokens
    if auto_state is not None:
        payload["auto_state"] = dict(auto_state)
    if plan.model is not None:
        payload["model"] = plan.model
    if plan.effort is not None:
        payload["effort"] = plan.effort
    markdown = render_handoff_markdown(payload)
    save_handoff(payload, markdown)

    pane_kind = pane.agent_kind if pane else predicted_agent
    bootstrap_prompt = build_rotate_bootstrap_prompt(
        handoff_md_path=handoff_md_path,
        old_pane_id=plan.old_pane_id,
        cursor_name=plan.cursor_name,
        rotate_ctx=plan.rotate_ctx,
        model=plan.model,
        effort=plan.effort,
        rotate_tokens=plan.rotate_tokens,
        auto_mode=plan.auto_mode,
    )
    try:
        pane = (
            _send_kickoff_prompt_verified(
                workspace_id=plan.workspace_id,
                pane_id=new_pane_id,
                agent_kind=pane_kind,
                initial_revision=pane.revision if pane else 0,
                prompt=bootstrap_prompt,
                prompt_fn=prompt_fn,
                client=client,
                read_pane=read_pane,
                send_keys=send_keys,
                verify_started=True,
                verify_timeout=verify_timeout,
                poll_interval=min(0.4, poll_interval) if poll_interval > 0 else 0.4,
                sleep_fn=sleep_fn,
            )
            or pane
        )
    except Exception as exc:
        _cleanup_new_pane()
        failed_payload = {
            **payload,
            "status": "failed",
            "failed_at": round(now if now is not None else time.time(), 3),
            "error": str(exc)[:240],
        }
        try:
            save_handoff(failed_payload, render_handoff_markdown(failed_payload))
        except Exception:
            pass
        raise

    return RotateResult(
        mode="rotate",
        dry_run=False,
        workspace_id=plan.workspace_id,
        tab_id=plan.tab_id,
        old_pane_id=plan.old_pane_id,
        new_pane_id=new_pane_id,
        launcher=plan.launcher,
        agent_kind=pane_kind,
        agent_status=pane.effective_status if pane else None,
        generation=plan.generation,
        status="pending_ack",
        handoff_json_path=handoff_json_path,
        handoff_md_path=handoff_md_path,
        old_pane_closed=False,
        prompt_sent=True,
        model=plan.model,
        effort=plan.effort,
        rotate_ctx=plan.rotate_ctx,
        rotate_tokens=plan.rotate_tokens,
        auto_mode=plan.auto_mode,
    )


def execute_rotate_ack(
    *,
    caller: CallerContext,
    tabs: Sequence[WorkspaceTabInfo],
    ack_pane_id: str,
    prev_handoff: Mapping[str, Any] | None,
    handoff_json_path: str,
    handoff_md_path: str,
    save_handoff: Callable[[Mapping[str, Any], str], None],
    close_pane: ClosePaneFn,
    force: bool = False,
    dry_run: bool = False,
    now: float | None = None,
) -> RotateResult:
    """Complete 2-phase rotation by verifying successor authority and closing old pane."""
    clean_ack = ack_pane_id.strip()
    if not clean_ack:
        raise CliError(
            "INVALID_TARGET",
            "--ack pane ID cannot be empty.",
            "Pass the retiring pane ID from the handoff file, e.g. `hcmd rotate --ack w1:p1`.",
            exit_code=EXIT_USAGE,
        )
    if clean_ack == caller.pane_id:
        raise CliError(
            "CANNOT_ACK_SELF",
            f"Refusing to ACK/close the calling pane itself ({caller.pane_id}).",
            "Run `hcmd rotate --ack <old_pane_id>` from the newly launched successor pane.",
        )

    if not force:
        if prev_handoff is None:
            raise CliError(
                "HANDOFF_NOT_FOUND",
                f"No rotation handoff record found for workspace {caller.workspace_id}.",
                "Check the handoff directory or pass `--force` if manual cleanup is intentional.",
            )
        if (
            prev_handoff.get("workspace_id") != caller.workspace_id
            or prev_handoff.get("tab_id") != caller.tab_id
            or prev_handoff.get("old_pane_id") != clean_ack
            or prev_handoff.get("new_pane_id") != caller.pane_id
        ):
            raise CliError(
                "HANDOFF_MISMATCH",
                (
                    f"Handoff record expects successor {prev_handoff.get('new_pane_id')!r} "
                    f"to retire {prev_handoff.get('old_pane_id')!r} "
                    f"in {prev_handoff.get('tab_id')!r}; "
                    f"caller is {caller.pane_id!r} retiring {clean_ack!r}."
                ),
                (
                    "Run `--ack` from the designated successor pane with the matching old pane ID, "
                    "or pass `--force`."
                ),
                details={
                    "expected": {
                        "workspace_id": prev_handoff.get("workspace_id"),
                        "tab_id": prev_handoff.get("tab_id"),
                        "old_pane_id": prev_handoff.get("old_pane_id"),
                        "new_pane_id": prev_handoff.get("new_pane_id"),
                    },
                    "caller": caller.to_dict(),
                },
            )

    caller_tab = next((t for t in tabs if t.tab_id == caller.tab_id), None)
    target_exists = bool(
        caller_tab is not None and any(p.pane_id == clean_ack for p in caller_tab.panes)
    )
    generation = int((prev_handoff or {}).get("generation") or 1)
    launcher = (prev_handoff or {}).get("launcher")

    old_pane_closed = False
    if not dry_run:
        if target_exists:
            close_pane(clean_ack)
            old_pane_closed = True
        updated_payload = dict(prev_handoff or {})
        updated_payload.update(
            {
                "schema_version": 1,
                "status": "completed",
                "workspace_id": caller.workspace_id,
                "tab_id": caller.tab_id,
                "old_pane_id": clean_ack,
                "new_pane_id": caller.pane_id,
                "generation": generation,
                "acked_at": round(now if now is not None else time.time(), 3),
            }
        )
        save_handoff(updated_payload, render_handoff_markdown(updated_payload))

    return RotateResult(
        mode="ack",
        dry_run=dry_run,
        workspace_id=caller.workspace_id,
        tab_id=caller.tab_id,
        old_pane_id=clean_ack,
        new_pane_id=caller.pane_id,
        launcher=str(launcher) if isinstance(launcher, str) else None,
        agent_kind=None,
        agent_status=None,
        generation=generation,
        status="dry_run" if dry_run else "completed",
        handoff_json_path=handoff_json_path,
        handoff_md_path=handoff_md_path,
        old_pane_closed=old_pane_closed,
        prompt_sent=False,
    )


def collect_tab_spawn_inputs(
    raw: dict[str, Any],
    *,
    caller: CallerContext,
) -> tuple[list[WorkspaceTabInfo], int, set[str]]:
    """Extract tabs, session live AI agent count, and live agent names from a raw snapshot."""
    tabs = parse_workspace_tabs(
        raw,
        caller.workspace_id,
        self_tab_id=caller.tab_id,
        self_pane_id=caller.pane_id,
    )
    return tabs, count_session_agents(raw), collect_live_agent_names(raw)


def _sanitize_audit_text(value: str | None, *, default: str = "") -> str:
    """Collapse whitespace/newlines and cap length for single-line audit JSONL safety."""
    if value is None:
        return default
    cleaned = re.sub(r"\s+", " ", str(value)).strip()
    if not cleaned:
        return default
    if len(cleaned) > AUTO_MAX_FIELD_CHARS:
        return cleaned[: AUTO_MAX_FIELD_CHARS - 3].rstrip() + "..."
    return cleaned


def _normalize_pr_number(pr: str | int | None) -> str | None:
    """Normalize optional PR number (e.g. '#1234' -> '1234'), validating digits."""
    if pr is None:
        return None
    cleaned = str(pr).strip().lstrip("#").strip()
    if not cleaned:
        return None
    if not cleaned.isdigit():
        raise CliError(
            "INVALID_PR",
            f"PR number must be numeric, got {pr!r}.",
            "Pass a numeric PR number such as `--pr 1234`.",
            exit_code=EXIT_USAGE,
        )
    return str(int(cleaned))


def _iso_now(now: float | None = None) -> str:
    ts = now if now is not None else time.time()
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _resolve_auto_limits(
    state: AutoState,
    *,
    max_consecutive: int | None,
    max_pr_sync: int | None,
) -> tuple[int, int]:
    eff_c = state.max_consecutive if max_consecutive is None else max_consecutive
    eff_p = state.max_pr_sync if max_pr_sync is None else max_pr_sync
    if eff_c < 1:
        raise CliError(
            "INVALID_CAP",
            f"--max-consecutive must be >= 1, got {eff_c}.",
            f"Pass a positive integer (default: {DEFAULT_AUTO_MAX_CONSECUTIVE}).",
            exit_code=EXIT_USAGE,
        )
    if eff_p < 1:
        raise CliError(
            "INVALID_CAP",
            f"--max-pr-sync must be >= 1, got {eff_p}.",
            f"Pass a positive integer (default: {DEFAULT_AUTO_MAX_PR_SYNC}).",
            exit_code=EXIT_USAGE,
        )
    return eff_c, eff_p


def evaluate_auto_budget(
    state: AutoState,
    *,
    workspace_id: str,
    pr_number: str | int | None = None,
    is_pr_sync: bool = False,
    max_consecutive: int | None = None,
    max_pr_sync: int | None = None,
) -> AutoCheckResult:
    """Evaluate whether a Space (and optional PR sync) is within `/hcmd-auto` caps."""
    ws = workspace_id.strip()
    if not ws:
        raise CliError(
            "INVALID_WORKSPACE",
            "Workspace ID cannot be empty.",
            "Pass a workspace ID such as `w1`.",
            exit_code=EXIT_USAGE,
        )
    norm_pr = _normalize_pr_number(pr_number)
    if is_pr_sync and norm_pr is None:
        raise CliError(
            "MISSING_PR",
            "--pr is required when checking a PR sync action.",
            "Pass `--pr <number>`.",
            exit_code=EXIT_USAGE,
        )
    eff_c, eff_p = _resolve_auto_limits(
        state, max_consecutive=max_consecutive, max_pr_sync=max_pr_sync
    )
    space_entry = state.spaces_map().get(ws)
    consecutive = space_entry.consecutive if space_entry else 0
    pr_entry = state.prs_map().get(norm_pr) if norm_pr is not None else None
    pr_sync_count = pr_entry.sync_count if pr_entry else 0

    remaining_space = max(0, eff_c - consecutive)
    remaining_pr = max(0, eff_p - pr_sync_count) if norm_pr is not None else None

    reason = "ok"
    allowed = True
    if consecutive >= eff_c:
        allowed = False
        reason = "space_circuit_breaker_tripped"
    elif is_pr_sync and norm_pr is not None and pr_sync_count >= eff_p:
        allowed = False
        reason = "pr_sync_cap_reached"

    return AutoCheckResult(
        allowed=allowed,
        workspace_id=ws,
        pr_number=norm_pr,
        is_pr_sync=bool(is_pr_sync),
        reason=reason,
        consecutive=consecutive,
        max_consecutive=eff_c,
        remaining_space_budget=remaining_space,
        pr_sync_count=pr_sync_count,
        max_pr_sync=eff_p,
        remaining_pr_budget=remaining_pr,
    )


def apply_auto_record(
    state: AutoState,
    *,
    workspace_id: str,
    action: str,
    reason: str,
    outcome: str,
    pr_number: str | int | None = None,
    policy: str | None = None,
    is_pr_sync: bool = False,
    count_dispatch: bool | None = None,
    enforce: bool = False,
    max_consecutive: int | None = None,
    max_pr_sync: int | None = None,
    state_path: str = "",
    audit_path: str = "",
    now: float | None = None,
) -> tuple[AutoState, dict[str, Any], AutoRecordResult | None, CliError | None]:
    """Apply one `/hcmd-auto` action or circuit-breaker check purely against `AutoState`."""
    ws = workspace_id.strip()
    if not ws:
        raise CliError(
            "INVALID_WORKSPACE",
            "Workspace ID cannot be empty.",
            "Pass a workspace ID such as `w1`.",
            exit_code=EXIT_USAGE,
        )
    clean_action = _sanitize_audit_text(action)
    if not clean_action:
        raise CliError(
            "INVALID_ACTION",
            "--action cannot be empty.",
            "Pass an action name such as `dispatch_followup` or `skip_blocklist`.",
            exit_code=EXIT_USAGE,
        )
    clean_reason = _sanitize_audit_text(reason, default="unspecified")
    clean_outcome = _sanitize_audit_text(outcome, default="recorded")
    clean_policy = _sanitize_audit_text(policy) if policy else None
    norm_pr = _normalize_pr_number(pr_number)

    effective_pr_sync = bool(is_pr_sync or clean_action == "dispatch_pr_sync")
    if effective_pr_sync and norm_pr is None:
        raise CliError(
            "MISSING_PR",
            f"--pr is required for PR sync action `{clean_action}`.",
            "Pass `--pr <number>`.",
            exit_code=EXIT_USAGE,
        )

    eff_c, eff_p = _resolve_auto_limits(
        state, max_consecutive=max_consecutive, max_pr_sync=max_pr_sync
    )
    ts_float = now if now is not None else time.time()
    ts_iso = _iso_now(ts_float)

    counts_space = (
        (clean_action in AUTO_DISPATCH_ACTIONS or effective_pr_sync)
        if count_dispatch is None
        else bool(count_dispatch)
    )
    counts_pr = effective_pr_sync and (count_dispatch is not False)

    spaces_next = dict(state.spaces_map())
    prs_next = dict(state.prs_map())
    prev_space = spaces_next.get(ws) or AutoSpaceState(workspace_id=ws)
    prev_pr = (prs_next.get(norm_pr) or AutoPrState(pr_number=norm_pr)) if norm_pr else None

    if enforce and (counts_space or counts_pr):
        check = evaluate_auto_budget(
            state,
            workspace_id=ws,
            pr_number=norm_pr,
            is_pr_sync=counts_pr,
            max_consecutive=eff_c,
            max_pr_sync=eff_p,
        )
        if not check.allowed:
            tripped_space = replace(
                prev_space,
                tripped=prev_space.tripped or (check.reason == "space_circuit_breaker_tripped"),
                last_action="circuit_breaker_tripped",
                last_reason=check.reason,
                last_outcome="blocked",
                updated_at=ts_float,
            )
            spaces_next[ws] = tripped_space
            if norm_pr is not None and prev_pr is not None:
                prs_next[norm_pr] = replace(
                    prev_pr,
                    tripped=prev_pr.tripped or (check.reason == "pr_sync_cap_reached"),
                    last_workspace_id=ws,
                    updated_at=ts_float,
                )
            tripped_state = replace(
                state,
                max_consecutive=eff_c,
                max_pr_sync=eff_p,
                updated_at=ts_float,
                spaces=spaces_next,
                prs=prs_next,
            )
            trip_audit: dict[str, Any] = {
                "ts": ts_iso,
                "workspace_id": ws,
                "action": "circuit_breaker_tripped",
                "reason": check.reason,
                "outcome": "blocked",
                "consecutive": prev_space.consecutive,
            }
            if norm_pr is not None and prev_pr is not None:
                trip_audit["pr"] = int(norm_pr)
                trip_audit["pr_sync_count"] = prev_pr.sync_count
            if clean_policy:
                trip_audit["policy"] = clean_policy

            msg = (
                f"Space {ws} reached consecutive autonomous dispatch cap "
                f"({check.consecutive}/{eff_c})."
                if check.reason == "space_circuit_breaker_tripped"
                else f"PR #{norm_pr} reached session PR sync + /run all cap "
                f"({check.pr_sync_count}/{eff_p})."
            )
            err = CliError(
                "CIRCUIT_BREAKER_TRIPPED",
                msg,
                (
                    "Pause autonomous dispatch, escalate to the user, and reset after "
                    f"confirmation via `hcmd auto reset --workspace {ws}`"
                    + (f" --pr {norm_pr}" if norm_pr else "")
                    + "."
                ),
                exit_code=EXIT_DOMAIN,
                details=check.to_dict(),
            )
            return tripped_state, trip_audit, None, err

    new_consecutive = prev_space.consecutive + (1 if counts_space else 0)
    is_tripped = prev_space.tripped or (clean_action == "circuit_breaker_tripped")
    spaces_next[ws] = AutoSpaceState(
        workspace_id=ws,
        consecutive=new_consecutive,
        tripped=is_tripped,
        last_action=clean_action,
        last_reason=clean_reason,
        last_outcome=clean_outcome,
        updated_at=ts_float,
    )

    new_pr_count: int | None = prev_pr.sync_count if prev_pr is not None else None
    if norm_pr is not None and prev_pr is not None:
        new_pr_count = prev_pr.sync_count + (1 if counts_pr else 0)
        prs_next[norm_pr] = AutoPrState(
            pr_number=norm_pr,
            sync_count=new_pr_count,
            tripped=prev_pr.tripped or (clean_action == "circuit_breaker_tripped"),
            last_workspace_id=ws,
            updated_at=ts_float,
        )

    next_state = replace(
        state,
        max_consecutive=eff_c,
        max_pr_sync=eff_p,
        updated_at=ts_float,
        spaces=spaces_next,
        prs=prs_next,
    )

    audit_entry: dict[str, Any] = {
        "ts": ts_iso,
        "workspace_id": ws,
    }
    audit_entry.update(
        {
            "action": clean_action,
            "reason": clean_reason,
            "outcome": clean_outcome,
            "consecutive": new_consecutive,
        }
    )
    if norm_pr is not None:
        audit_entry["pr"] = int(norm_pr)
        audit_entry["pr_sync_count"] = new_pr_count
    if clean_policy:
        audit_entry["policy"] = clean_policy

    rec = AutoRecordResult(
        workspace_id=ws,
        action=clean_action,
        counted_space=counts_space,
        counted_pr_sync=counts_pr,
        consecutive=new_consecutive,
        max_consecutive=eff_c,
        pr_number=norm_pr,
        pr_sync_count=new_pr_count,
        max_pr_sync=eff_p,
        audit_entry=audit_entry,
        audit_path=audit_path,
        state_path=state_path,
    )
    return next_state, audit_entry, rec, None


def apply_auto_reset(
    state: AutoState,
    *,
    workspace_id: str | None = None,
    pr_number: str | int | None = None,
    reset_all: bool = False,
    reason: str = "human_checkin",
    state_path: str = "",
    now: float | None = None,
) -> tuple[AutoState, dict[str, Any], AutoResetResult]:
    """Reset `/hcmd-auto` counters for a Space, PR, or all entries purely."""
    ws = workspace_id.strip() if workspace_id else None
    if ws == "":
        ws = None
    norm_pr = _normalize_pr_number(pr_number)
    if not reset_all and ws is None and norm_pr is None:
        raise CliError(
            "MISSING_TARGET",
            "Specify `--workspace <id>`, `--pr <number>`, or `--all` to reset.",
            "Pass e.g. `hcmd auto reset --workspace w1` or `hcmd auto reset --all`.",
            exit_code=EXIT_USAGE,
        )

    ts_float = now if now is not None else time.time()
    ts_iso = _iso_now(ts_float)
    clean_reason = _sanitize_audit_text(reason, default="human_checkin")

    spaces_next = dict(state.spaces_map())
    prs_next = dict(state.prs_map())
    spaces_reset: list[str] = []
    prs_reset: list[str] = []

    if reset_all:
        spaces_reset = sorted(spaces_next.keys())
        prs_reset = sorted(prs_next.keys())
        spaces_next = {}
        prs_next = {}
    else:
        if ws is not None and ws in spaces_next:
            spaces_next.pop(ws)
            spaces_reset.append(ws)
        if norm_pr is not None and norm_pr in prs_next:
            prs_next.pop(norm_pr)
            prs_reset.append(norm_pr)

    next_state = replace(
        state,
        updated_at=ts_float,
        spaces=spaces_next,
        prs=prs_next,
    )
    audit_entry: dict[str, Any] = {
        "ts": ts_iso,
        "workspace_id": ws or ("*" if reset_all else "-"),
        "action": "human_reset",
        "reason": clean_reason,
        "outcome": "reset",
        "consecutive": 0,
    }
    if norm_pr is not None:
        audit_entry["pr"] = int(norm_pr)
        audit_entry["pr_sync_count"] = 0

    res = AutoResetResult(
        reset_all=reset_all,
        workspace_id=ws,
        pr_number=norm_pr,
        spaces_reset=tuple(spaces_reset),
        prs_reset=tuple(prs_reset),
        audit_entry=audit_entry,
        state_path=state_path,
    )
    return next_state, audit_entry, res


def attach_space_web_urls(
    spaces: Sequence[SpaceSnapshot],
    *,
    web_ui_base_url: str | None,
    web_ui_view: str = DEFAULT_WEB_UI_VIEW,
    web_ui_machine: str | None = None,
) -> list[SpaceSnapshot]:
    """Attach optional Web UI deep-link URLs onto SpaceSnapshot items."""
    if not web_ui_base_url:
        return list(spaces)
    updated: list[SpaceSnapshot] = []
    for space in spaces:
        pane_id = space.primary_pane.pane_id if space.primary_pane else None
        url = build_web_ui_url(
            web_ui_base_url,
            workspace_id=space.workspace_id,
            label=space.label,
            pane_id=pane_id,
            view=web_ui_view,
            machine=web_ui_machine,
        )
        updated.append(replace(space, web_url=url))
    return updated


def build_jump_targets_from_digest(
    result: DigestResult,
    spaces: Sequence[SpaceSnapshot],
    *,
    web_ui_base_url: str | None = None,
    web_ui_view: str = DEFAULT_WEB_UI_VIEW,
    web_ui_machine: str | None = None,
) -> tuple[JumpTarget, ...]:
    """Build ordered, pane-deduplicated jump candidates from a `digest` result."""
    space_map = {space.workspace_id: space for space in spaces}
    targets: list[JumpTarget] = []
    seen_panes: set[str] = set()

    def _add(
        *,
        workspace_id: str,
        label: str,
        tab_id: str | None,
        tab_label: str | None,
        pane_id: str,
        attention: str,
        agent_kind: str | None,
        change_reason: str | None,
        is_primary: bool,
        web_url: str | None,
    ) -> None:
        if not pane_id or pane_id in seen_panes:
            return
        seen_panes.add(pane_id)
        resolved_url = web_url or build_web_ui_url(
            web_ui_base_url,
            workspace_id=workspace_id,
            label=label,
            pane_id=pane_id,
            view=web_ui_view,
            machine=web_ui_machine,
        )
        targets.append(
            JumpTarget(
                index=len(targets) + 1,
                workspace_id=workspace_id,
                label=label,
                tab_id=tab_id,
                tab_label=tab_label,
                pane_id=pane_id,
                attention=attention,
                agent_kind=agent_kind,
                change_reason=change_reason,
                is_primary=is_primary,
                web_url=resolved_url,
            )
        )

    for entry in result.entries:
        space = entry.space
        pane = space.primary_pane
        primary_tab_label = strip_tab_decorations(space.primary_tab_label or "Tab 1")
        subtab_peeks = [p for p in entry.peeks if not p.is_primary]
        primary_peeks = [p for p in entry.peeks if p.is_primary]

        for p in subtab_peeks:
            _add(
                workspace_id=space.workspace_id,
                label=space.label,
                tab_id=p.tab_id,
                tab_label=strip_tab_decorations(p.tab_label),
                pane_id=p.pane_id,
                attention=p.agent_status,
                agent_kind=p.agent_kind,
                change_reason=entry.change_reason or "subtab_blocked",
                is_primary=False,
                web_url=p.web_url,
            )

        include_primary = pane is not None and (
            bool(primary_peeks) or space.attention in {"blocked", "done"} or not subtab_peeks
        )
        if include_primary and pane is not None:
            p_peek = primary_peeks[0] if primary_peeks else None
            _add(
                workspace_id=space.workspace_id,
                label=space.label,
                tab_id=space.primary_tab_id,
                tab_label=primary_tab_label,
                pane_id=pane.pane_id,
                attention=space.attention,
                agent_kind=pane.agent_kind,
                change_reason=entry.change_reason,
                is_primary=True,
                web_url=(p_peek.web_url if p_peek is not None else entry.web_url),
            )

    for item in result.still_blocked:
        ws_id = str(item.get("workspace_id") or "")
        space = space_map.get(ws_id)
        if space is None:
            continue
        reason = str(item.get("reason") or "still_blocked")
        if reason == "subtab_blocked" and space.sub_tabs.blocked_panes:
            for bp in space.sub_tabs.blocked_panes:
                bp_pid = str(bp.get("pane_id") or "")
                _add(
                    workspace_id=space.workspace_id,
                    label=space.label,
                    tab_id=str(bp.get("tab_id") or "") or None,
                    tab_label=strip_tab_decorations(str(bp.get("tab_label") or "")) or None,
                    pane_id=bp_pid,
                    attention="blocked",
                    agent_kind=None,
                    change_reason="still_blocked",
                    is_primary=False,
                    web_url=item.get("web_url") if bp_pid == item.get("pane_id") else None,
                )
        elif space.primary_pane is not None:
            pane = space.primary_pane
            _add(
                workspace_id=space.workspace_id,
                label=space.label,
                tab_id=space.primary_tab_id,
                tab_label=strip_tab_decorations(space.primary_tab_label or "Tab 1"),
                pane_id=pane.pane_id,
                attention=space.attention,
                agent_kind=pane.agent_kind,
                change_reason="still_blocked",
                is_primary=True,
                web_url=item.get("web_url"),
            )

    return tuple(targets)


def build_jump_targets_from_spaces(
    spaces: Sequence[SpaceSnapshot],
    *,
    exclude_pane_id: str | None = None,
    web_ui_base_url: str | None = None,
    web_ui_view: str = DEFAULT_WEB_UI_VIEW,
    web_ui_machine: str | None = None,
) -> tuple[JumpTarget, ...]:
    """Build attention-ordered jump targets across all live workspaces and blocked sub-tabs."""
    targets: list[JumpTarget] = []
    seen_panes: set[str] = set()

    for space in spaces:
        pane = space.primary_pane
        if pane is not None and pane.pane_id != exclude_pane_id and pane.pane_id not in seen_panes:
            seen_panes.add(pane.pane_id)
            targets.append(
                JumpTarget(
                    index=len(targets) + 1,
                    workspace_id=space.workspace_id,
                    label=space.label,
                    tab_id=space.primary_tab_id,
                    tab_label=strip_tab_decorations(space.primary_tab_label or "Tab 1"),
                    pane_id=pane.pane_id,
                    attention=space.attention,
                    agent_kind=pane.agent_kind,
                    change_reason=None,
                    is_primary=True,
                    web_url=build_web_ui_url(
                        web_ui_base_url,
                        workspace_id=space.workspace_id,
                        label=space.label,
                        pane_id=pane.pane_id,
                        view=web_ui_view,
                        machine=web_ui_machine,
                    ),
                )
            )
        for bp in space.sub_tabs.blocked_panes:
            bp_pid = str(bp.get("pane_id") or "")
            if not bp_pid or bp_pid == exclude_pane_id or bp_pid in seen_panes:
                continue
            seen_panes.add(bp_pid)
            targets.append(
                JumpTarget(
                    index=len(targets) + 1,
                    workspace_id=space.workspace_id,
                    label=space.label,
                    tab_id=str(bp.get("tab_id") or "") or None,
                    tab_label=strip_tab_decorations(str(bp.get("tab_label") or "")) or None,
                    pane_id=bp_pid,
                    attention="blocked",
                    agent_kind=None,
                    change_reason="subtab_blocked",
                    is_primary=False,
                    web_url=build_web_ui_url(
                        web_ui_base_url,
                        workspace_id=space.workspace_id,
                        label=space.label,
                        pane_id=bp_pid,
                        view=web_ui_view,
                        machine=web_ui_machine,
                    ),
                )
            )
    return tuple(targets)


def filter_live_jump_targets(
    targets: Sequence[JumpTarget],
    raw_snap: Mapping[str, Any],
    spaces: Sequence[SpaceSnapshot],
    *,
    web_ui_base_url: str | None = None,
    web_ui_view: str = DEFAULT_WEB_UI_VIEW,
    web_ui_machine: str | None = None,
) -> tuple[JumpTarget, ...]:
    """Filter persisted jump targets against the live snapshot and refresh live metadata."""
    pane_map: dict[str, Mapping[str, Any]] = {}
    for p in raw_snap.get("panes") or ():
        if isinstance(p, Mapping) and isinstance(p.get("pane_id"), str):
            pane_map[p["pane_id"]] = p

    tab_map: dict[str, Mapping[str, Any]] = {}
    for t in raw_snap.get("tabs") or ():
        if isinstance(t, Mapping) and isinstance(t.get("tab_id"), str):
            tab_map[t["tab_id"]] = t

    space_map = {space.workspace_id: space for space in spaces}
    live: list[JumpTarget] = []
    seen_panes: set[str] = set()

    for target in targets:
        raw_pane = pane_map.get(target.pane_id)
        if raw_pane is None or target.pane_id in seen_panes:
            continue
        seen_panes.add(target.pane_id)
        ws_id = str(raw_pane.get("workspace_id") or target.workspace_id)
        tab_id = str(raw_pane.get("tab_id") or "") or target.tab_id
        raw_tab = tab_map.get(tab_id) if tab_id else None
        raw_tab_label = (
            strip_tab_decorations(str(raw_tab["label"]))
            if raw_tab is not None and isinstance(raw_tab.get("label"), str)
            else target.tab_label
        )
        space = space_map.get(ws_id)
        ws_label = space.label if space is not None else target.label
        is_primary = bool(
            space is not None
            and space.primary_pane is not None
            and space.primary_pane.pane_id == target.pane_id
        )
        attention = (
            space.attention
            if (is_primary and space is not None)
            else str(raw_pane.get("agent_status") or target.attention)
        )
        raw_agent = raw_pane.get("agent")
        agent_kind = (
            str(raw_agent)
            if isinstance(raw_agent, str) and raw_agent
            else (
                space.primary_pane.agent_kind
                if (is_primary and space is not None and space.primary_pane is not None)
                else target.agent_kind
            )
        )
        refreshed_url = build_web_ui_url(
            web_ui_base_url,
            workspace_id=ws_id,
            label=ws_label,
            pane_id=target.pane_id,
            view=web_ui_view,
            machine=web_ui_machine,
        )
        live.append(
            JumpTarget(
                index=len(live) + 1,
                workspace_id=ws_id,
                label=ws_label,
                tab_id=tab_id,
                tab_label=raw_tab_label,
                pane_id=target.pane_id,
                attention=attention,
                agent_kind=agent_kind,
                change_reason=target.change_reason,
                is_primary=is_primary,
                web_url=refreshed_url if web_ui_base_url is not None else target.web_url,
            )
        )
    return tuple(live)


def _lookup_tab_and_workspace_for_pane(
    raw_snap: Mapping[str, Any],
    spaces: Sequence[SpaceSnapshot],
    pane_id: str,
) -> tuple[str, str, str | None, str | None, str] | None:
    """Resolve `(workspace_id, label, tab_id, tab_label, pane_id)` for a live pane ID."""
    space_map = {space.workspace_id: space for space in spaces}
    ws_raw_map = {
        str(ws.get("workspace_id")): ws
        for ws in (raw_snap.get("workspaces") or ())
        if isinstance(ws, Mapping) and isinstance(ws.get("workspace_id"), str)
    }
    tab_map = {
        str(tab.get("tab_id")): tab
        for tab in (raw_snap.get("tabs") or ())
        if isinstance(tab, Mapping) and isinstance(tab.get("tab_id"), str)
    }
    for raw_pane in raw_snap.get("panes") or ():
        if not isinstance(raw_pane, Mapping) or raw_pane.get("pane_id") != pane_id:
            continue
        ws_id = str(raw_pane.get("workspace_id") or "")
        tab_id = str(raw_pane.get("tab_id") or "") or None
        raw_tab = tab_map.get(tab_id) if tab_id else None
        tab_label = (
            strip_tab_decorations(str(raw_tab["label"]))
            if raw_tab is not None and isinstance(raw_tab.get("label"), str)
            else None
        )
        space = space_map.get(ws_id)
        if space is not None:
            ws_label = space.label
        else:
            raw_ws = ws_raw_map.get(ws_id)
            ws_label = str(raw_ws.get("label") or ws_id) if raw_ws is not None else ws_id
        return ws_id, ws_label, tab_id, tab_label, pane_id
    return None


def resolve_focus_target(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    target: str,
    *,
    tab_selector: str | None = None,
    pane_selector: str | None = None,
    jump_targets: Sequence[JumpTarget] = (),
) -> tuple[str, str, str | None, str | None, str, str]:
    """Resolve a focus target by exact pane ID, 1-based jump index, or workspace selector."""
    cleaned = target.strip()
    if not cleaned:
        raise CliError(
            "MISSING_TARGET",
            "Target cannot be empty.",
            "Pass a pane ID, jump number (e.g. 1), workspace ID, or workspace label.",
            exit_code=EXIT_USAGE,
        )

    if tab_selector is None and pane_selector is None:
        direct = _lookup_tab_and_workspace_for_pane(raw_snap, spaces, cleaned)
        if direct is not None:
            return (*direct, "pane_id")

        if cleaned.isdigit() and int(cleaned) >= 1:
            wanted_idx = int(cleaned)
            for candidate in jump_targets:
                if candidate.index == wanted_idx:
                    live = _lookup_tab_and_workspace_for_pane(raw_snap, spaces, candidate.pane_id)
                    if live is not None:
                        return (*live, "jump_index")
                    raise CliError(
                        "PANE_NOT_FOUND",
                        f"Jump target [{wanted_idx}] pane {candidate.pane_id} is no longer live.",
                        "Run `hcmd digest --since-last` or `hcmd jump --list` to refresh targets.",
                    )

    space, resolved_tab_id, pane = resolve_peek_target(
        raw_snap,
        spaces,
        cleaned,
        tab_selector=tab_selector,
        pane_selector=pane_selector,
    )
    found = _lookup_tab_and_workspace_for_pane(raw_snap, spaces, pane.pane_id)
    if found is not None:
        return (*found, "workspace")
    return (
        space.workspace_id,
        space.label,
        resolved_tab_id,
        None,
        pane.pane_id,
        "workspace",
    )


def resolve_back_target(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    *,
    jump_state: JumpState,
    current_pane_id: str | None,
    commander_record: CommanderRecord | None = None,
) -> tuple[str, str, str | None, str | None, str, str]:
    """Resolve the previous pane or live Commander pane for `focus --back` / `jump --back`."""
    prev_id = jump_state.previous_pane_id
    if prev_id and prev_id != current_pane_id:
        found = _lookup_tab_and_workspace_for_pane(raw_snap, spaces, prev_id)
        if found is not None:
            return (*found, "previous_pane")

    if (
        commander_record is not None
        and is_commander_record_live(raw_snap, commander_record)
        and commander_record.pane_id != current_pane_id
    ):
        found_cmd = _lookup_tab_and_workspace_for_pane(raw_snap, spaces, commander_record.pane_id)
        if found_cmd is not None:
            return (*found_cmd, "commander")

    raise CliError(
        "NO_PREVIOUS_PANE",
        "No live previous pane or active Commander pane to jump back to.",
        "Focus a target with `hcmd focus <target>` or `hcmd jump --popup` first.",
    )
