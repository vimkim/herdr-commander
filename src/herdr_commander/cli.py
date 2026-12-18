"""CLI entry point for herdr-commander (hcmd)."""

from __future__ import annotations

import argparse
import os
import select
import shutil
import sqlite3
import sys
import termios
import time
import tty
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

from . import __version__
from .auto_daemon import (
    control_systemd_daemon,
    evaluate_auto_doctor,
    resolve_daemon_socket_path,
    run_auto_daemon,
    run_auto_daemon_cycle,
    run_auto_dashboard,
    run_auto_serve_cycle,
)
from .auto_decider import run_auto_decide_cycle
from .auto_store import (
    AutoStore,
    resolve_auto_daemon_lock_path,
    resolve_auto_db_path,
    resolve_latest_report_path,
)
from .check_brief import (
    CHECK_BRIEF_JSON_SCHEMA,
    assemble_check_items,
    build_check_input,
    build_check_prompt,
    count_active_idle,
    execute_check_enrichment,
    filter_live_auto_decisions,
    parse_check_response,
    plan_check_enrichment,
    plan_check_triage,
    should_skip_llm,
)
from .config import (
    build_web_ui_url,
    load_commander_config,
    render_default_config_toml,
    resolve_check_selection,
    resolve_config_path,
    resolve_decider_selection,
    resolve_web_ui_settings,
)
from .formatters import (
    STATUS_FIELDS,
    OutputMode,
    fit_terminal_width,
    format_auto_check,
    format_auto_config,
    format_auto_config_inspect,
    format_auto_decide,
    format_auto_decision,
    format_auto_decision_list,
    format_auto_doctor,
    format_auto_record,
    format_auto_report,
    format_auto_reset,
    format_auto_serve,
    format_auto_status,
    format_auto_toggle,
    format_check,
    format_commander_action,
    format_digest,
    format_digest_commit,
    format_ensure,
    format_error,
    format_find,
    format_focus,
    format_jump_list,
    format_pane_close,
    format_pane_list,
    format_pane_spawn,
    format_pane_wait,
    format_peek,
    format_rotate,
    format_self_context,
    format_send,
    format_session_start_hook,
    format_space_pause,
    format_status,
    format_tab_close,
    format_tab_list,
    format_tab_spawn,
    format_tab_wait,
    format_wait,
    format_whoami,
    parse_fields,
    resolve_output_mode,
)
from .herdr_client import (
    HerdrSocketClient,
    agent_prompt,
    agent_send_keys,
    agent_start,
    ai_agent_select_backend,
    append_send_audit,
    commit_pending_cursor,
    create_workspace_cwd,
    delete_commander_record,
    delete_digest_cursor,
    discard_pending_cursor,
    ensure_trusted_workspace,
    has_pending_cursor,
    invoke_llm_decider,
    load_commander_record,
    load_custom_decider_policy,
    load_digest_cursor,
    load_handoff_state,
    load_jump_state,
    pane_close,
    pane_run,
    pane_split,
    prepare_check_workdir,
    read_agent_transcript_lines,
    record_self_context_parse_result,
    resolve_auto_audit_path,
    resolve_auto_state_path,
    resolve_commander_path,
    resolve_cursor_path,
    resolve_cursor_scope,
    resolve_executable,
    resolve_handoff_paths,
    resolve_jump_state_path,
    resolve_pending_cursor_path,
    resolve_self_context_health_path,
    resolve_send_audit_path,
    resolve_socket_path,
    resolve_state_dir,
    save_check_input,
    save_commander_record,
    save_digest_cursor,
    save_handoff_state,
    save_jump_state,
    save_pending_cursor,
    tab_close,
    tab_create,
    workspace_env_overrides,
)
from .models import (
    AUTO_SEND_ACTIONS,
    CHECK_SECTIONS,
    DEFAULT_AUTO_MAX_CONSECUTIVE,
    DEFAULT_AUTO_MAX_PR_SYNC,
    DEFAULT_AUTO_REPORT_INTERVAL,
    DEFAULT_MAX_SESSION_AGENTS,
    DEFAULT_MAX_SPACE_AGENTS,
    DEFAULT_MAX_SUB_TABS,
    DEFAULT_MAX_WORKER_PANES,
    DEFAULT_ROTATE_COOLDOWN,
    DEFAULT_ROTATE_CTX,
    DEFAULT_UNPARSED_CTX_WARN_STREAK,
    DEFAULT_WAIT_STATES,
    EXIT_CONFIG,
    EXIT_DOMAIN,
    EXIT_OK,
    EXIT_SIGINT,
    EXIT_USAGE,
    VALID_DECISION_CATEGORIES,
    VALID_DECISION_STATUSES,
    VALID_EFFORT_LEVELS,
    VALID_HOOK_FORMATS,
    VALID_ON_EXISTING_POLICIES,
    VALID_SORT_MODES,
    VALID_SPLIT_DIRECTIONS,
    VALID_WAIT_STATES,
    VALID_WAKE_POLICIES,
    AutoConfigInspectResult,
    AutoStatusResult,
    AutoToggleResult,
    CheckResult,
    CliError,
    CommanderActionResult,
    CommanderRecord,
    DecisionRecord,
    DigestCommitResult,
    DigestCursor,
    DigestResult,
    FocusResult,
    JumpListResult,
    JumpState,
    JumpTarget,
    PaneInfo,
    PeekResult,
    SelfContextResult,
    SpaceSnapshot,
    WhoamiResult,
)
from .orchestrate import (
    LAUNCHERS,
    TrustWorkspaceFn,
    apply_auto_record,
    apply_auto_reset,
    attach_space_web_urls,
    build_jump_targets_from_digest,
    build_jump_targets_from_spaces,
    build_send_audit_entry,
    compose_send_prompt,
    evaluate_auto_budget,
    execute_digest_with_cursor,
    execute_ensure,
    execute_pane_close,
    execute_pane_send,
    execute_pane_spawn,
    execute_pane_wait,
    execute_rotate,
    execute_rotate_ack,
    execute_send,
    execute_tab_close,
    execute_tab_send,
    execute_tab_spawn,
    execute_tab_wait,
    execute_wait_with_cursor,
    filter_live_jump_targets,
    plan_ensure,
    plan_pane_spawn,
    plan_rotate,
    plan_tab_spawn,
    read_pane_with_fallback,
    resolve_back_target,
    resolve_focus_target,
    scroll_pane_to_bottom,
    validate_send_provenance,
    verify_tabs_claude_busy,
)
from .snapshot import (
    collect_live_agent_names,
    collect_workspace_panes,
    compute_find_recommendation,
    count_session_agents,
    evaluate_should_rotate,
    filter_spaces,
    find_matching_spaces,
    is_commander_record_live,
    parse_self_context_statusline,
    parse_snapshot,
    parse_token_threshold,
    parse_workspace_tabs,
    resolve_caller_context,
    resolve_pane_target,
    resolve_peek_target,
    resolve_tab_target,
    resolve_tab_workspace_context,
    resolve_target,
    resolve_whoami,
    verify_agent_busy,
    verify_panes_agent_busy,
)

_EPILOG = """
Exit codes:
  0    Success
  1    Domain failure (target missing, occupied pane, blocked/busy agent, timeout)
  2    Invalid usage or flags
  75   Temporary retry-safe socket or connection failure
  78   Configuration or environment error (e.g. HERDR_ENV != 1)
  130  Interrupted (SIGINT)

Examples:
  hcmd digest --json
  hcmd status --workers-only --verify-busy
  hcmd status --plain --fields number,workspace_id,attention,label
  hcmd find --label my-repo --cwd ~/gh/my-repo --verify-busy --json
  hcmd peek w1 --lines 40
  hcmd peek w1 --tab review --lines 60
  hcmd ensure --cwd ~/gh/my-repo --label my-repo --on-existing fail --launcher ai-agent --json
  hcmd send w1 --prompt "Summarize findings in tab 1." --json
  hcmd wait --until blocked,done --timeout 300 --verify-busy --json  # opt-in only
"""


def _build_common_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit structured JSON envelope on stdout (errors on stderr)",
    )
    parent.add_argument(
        "--plain",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit stable tab-separated rows with no color",
    )
    parent.add_argument(
        "--no-color",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable ANSI color in human output",
    )
    parent.add_argument(
        "--socket",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Explicit Herdr Unix socket path (overrides HERDR_ENV check)",
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    common = _build_common_parent()
    parser = argparse.ArgumentParser(
        prog="herdr-commander",
        description="Inspect and orchestrate Herdr workspaces by their first-tab agent.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--json", action="store_true", help="Structured JSON output")
    parser.add_argument("--plain", action="store_true", help="Stable tab-separated output")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI color")
    parser.add_argument("--socket", default=None, metavar="PATH", help="Herdr socket path")

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    p_status = subparsers.add_parser(
        "status",
        parents=[common],
        help="Show first-tab agent status and sub-tab rollups across workspaces",
    )
    p_status.add_argument(
        "--workers-only",
        action="store_true",
        help="Exclude the caller's own HERDR_WORKSPACE_ID",
    )
    p_status.add_argument(
        "--attention-only",
        action="store_true",
        help="Show only blocked, done, shell, or idle workspaces",
    )
    p_status.add_argument("--workspace", help="Filter to one workspace ID or label")
    p_status.add_argument(
        "--verify-busy",
        action="store_true",
        help="Inspect Claude detection buffer to flag background-busy panes as busy_bg",
    )
    p_status.add_argument(
        "--all-tabs",
        action="store_true",
        help="Include full tab inventory in human and JSON output",
    )
    p_status.add_argument(
        "--sort",
        choices=VALID_SORT_MODES,
        default="attention",
        help="Sort order (default: attention)",
    )
    p_status.add_argument(
        "--fields",
        metavar="COLS",
        help=f"Comma-separated columns ({', '.join(STATUS_FIELDS)})",
    )

    p_find = subparsers.add_parser(
        "find",
        parents=[common],
        help="Check whether existing workspaces already match a name, label, cwd/pwd, or PR",
    )
    p_find.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Optional free-form name, label, path, or workspace ID to match",
    )
    p_find.add_argument("--name", help="Match workspace label, agent name, or directory basename")
    p_find.add_argument("--label", help="Match workspace label")
    p_find.add_argument(
        "--cwd",
        "--pwd",
        dest="cwd",
        help="Match primary or sub-pane working directory (or parent directory)",
    )
    p_find.add_argument("--pr", help="Match PR number (e.g. 1234)")
    p_find.add_argument(
        "--verify-busy",
        action="store_true",
        help="Inspect Claude detection buffer on matched workspaces to flag busy_bg",
    )
    p_find.add_argument(
        "--include-self",
        action="store_true",
        help="Include the caller's own HERDR_WORKSPACE_ID in matches",
    )
    p_find.add_argument(
        "--include-deleted",
        action="store_true",
        help="Include workspaces marked deleted or whose cwd is missing",
    )

    p_digest = subparsers.add_parser(
        "digest",
        parents=[common],
        help="Non-blocking summary and harvested snippets for attention/done worker Spaces",
    )
    p_digest.add_argument(
        "--all",
        action="store_true",
        help="Include all watched workspaces instead of only blocked/done/blocked-subtabs",
    )
    p_digest.add_argument(
        "--include-idle",
        action="store_true",
        help="Include idle agent workspaces (and peek them) in non-delta or initial baseline runs",
    )
    p_digest.add_argument(
        "--since-last",
        action="store_true",
        help="Only surface workspaces changed since the persisted cursor (including working->idle)",
    )
    p_digest.add_argument(
        "--cursor",
        default=None,
        metavar="NAME",
        help="Named cursor slot for --since-last (default: scoped by socket + caller workspace)",
    )
    p_digest.add_argument(
        "--no-advance",
        action="store_true",
        help="Read --since-last delta without updating the persisted cursor",
    )
    p_digest.add_argument(
        "--stage-cursor",
        action="store_true",
        help="Stage --since-last cursor without advancing until `--commit-cursor`",
    )
    p_digest.add_argument(
        "--commit-cursor",
        action="store_true",
        help="Promote a staged `--stage-cursor` watermark to the committed cursor and exit",
    )
    p_digest.add_argument(
        "--reset-cursor",
        action="store_true",
        help="Delete the persisted cursor for this scope before running",
    )
    p_digest.add_argument(
        "--wait-subtabs-done",
        action="store_true",
        help="With --since-last, hold primary settled events until working sub-tabs finish",
    )
    p_digest.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact workspace metadata and bounded reporting-tail peeks",
    )
    p_digest.add_argument(
        "--max-peek-chars",
        type=int,
        default=None,
        help="Bound each peek snippet to at most N characters (default under --compact: 1500)",
    )
    p_digest.add_argument("--workspace", help="Digest one workspace ID or label")
    p_digest.add_argument(
        "--include-self",
        action="store_true",
        help="Include the caller's own HERDR_WORKSPACE_ID",
    )
    p_digest.add_argument(
        "--no-verify-busy",
        dest="verify_busy",
        action="store_false",
        default=True,
        help="Skip Claude detection-buffer check for background busy panes",
    )
    p_digest.add_argument(
        "--peek-lines",
        type=int,
        default=None,
        help=(
            "Lines to peek for attention/target workspaces "
            "(default: 40, or 20 with --compact; 0 disables)"
        ),
    )
    p_digest.add_argument(
        "--source",
        choices=("visible", "recent", "recent-unwrapped", "detection", "transcript"),
        default="recent-unwrapped",
        help="Herdr read source (default: recent-unwrapped)",
    )

    p_check = subparsers.add_parser(
        "check",
        parents=[common],
        help=(
            "1-shot LLM brief of the digest delta (zero-token skip when nothing changed; "
            "cursor advances only after the LLM succeeds)"
        ),
    )
    p_check.add_argument(
        "--cursor",
        default=None,
        metavar="NAME",
        help="Named digest cursor slot (default: scoped by socket + caller workspace)",
    )
    p_check.add_argument(
        "--no-advance",
        action="store_true",
        help="Read the delta without staging or committing the digest cursor",
    )
    p_check.add_argument(
        "--all",
        action="store_true",
        help="Include all watched workspaces instead of only changed/blocked ones",
    )
    p_check.add_argument(
        "--include-idle",
        action="store_true",
        help="Include idle agent workspaces in initial baseline runs",
    )
    p_check.add_argument("--workspace", help="Check one workspace ID or label")
    p_check.add_argument(
        "--with-auto-decisions",
        action="store_true",
        help="Also brief open auto-decider decisions (auto.db) for currently live workspaces",
    )
    p_check.add_argument(
        "--launcher",
        default=None,
        help="Script-mode LLM launcher (default: [llm].check_launcher, then decider_launcher)",
    )
    p_check.add_argument("--model", default=None, help="Model override for the launcher")
    p_check.add_argument(
        "--effort",
        choices=VALID_EFFORT_LEVELS,
        default=None,
        help="Reasoning effort override for the launcher",
    )
    p_check.add_argument(
        "--timeout",
        type=int,
        default=None,
        metavar="SECONDS",
        help="LLM timeout (default: [llm].check_timeout_seconds or decider_timeout_seconds)",
    )
    p_check.add_argument(
        "--dry-run",
        action="store_true",
        help="Build the LLM input but do not call the LLM or advance the cursor",
    )
    p_check.add_argument(
        "--no-verify-busy",
        dest="verify_busy",
        action="store_false",
        default=True,
        help="Skip Claude detection-buffer check for background busy panes",
    )

    p_peek = subparsers.add_parser(
        "peek",
        parents=[common],
        help="Read recent output from a workspace pane (default: first-tab pane)",
    )
    p_peek.add_argument("target", help="Workspace ID or label")
    p_peek.add_argument(
        "--tab",
        default=None,
        help="Optional tab ID (w1:t2 or t2), 1-based tab index, or role label",
    )
    p_peek.add_argument(
        "--pane",
        default=None,
        help="Optional pane ID (w1:p2 or p2), 1-based pane index, or agent name",
    )
    p_peek.add_argument("--lines", type=int, default=40, help="Lines to read (default: 40)")
    p_peek.add_argument(
        "--source",
        choices=("visible", "recent", "recent-unwrapped", "detection", "transcript"),
        default="recent-unwrapped",
        help="Herdr read source (default: recent-unwrapped)",
    )
    p_peek.add_argument(
        "--scroll-bottom",
        action="store_true",
        help=(
            "Scroll a scrolled-up pane back to the bottom "
            "(host scrollback + ctrl+end/pagedown for agy/claude) before reading"
        ),
    )
    p_peek.add_argument(
        "--verify-busy",
        action="store_true",
        help="Inspect Claude detection buffer to flag background-busy panes as busy_bg",
    )

    p_wait = subparsers.add_parser(
        "wait",
        parents=[common],
        help=(
            "Opt-in blocking wait until watched first-tab agents enter target states "
            "(prefer async status/digest by default)"
        ),
    )
    p_wait.add_argument(
        "--until",
        default=",".join(DEFAULT_WAIT_STATES),
        help="Comma-separated target states (default: blocked,done)",
    )
    p_wait.add_argument("--workspace", help="Watch only one workspace ID or label")
    p_wait.add_argument(
        "--all-workspaces",
        action="store_true",
        help="Include caller workspace when watching all workspaces",
    )
    p_wait.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Timeout in seconds (default: 300)",
    )
    p_wait.add_argument(
        "--verify-busy",
        action="store_true",
        help="Apply Claude background-busy verification before matching",
    )
    p_wait.add_argument(
        "--since-last",
        action="store_true",
        help="Wait for state/output transitions relative to persisted digest cursor",
    )
    p_wait.add_argument(
        "--cursor",
        default=None,
        metavar="NAME",
        help="Named cursor slot when --since-last is enabled",
    )
    p_wait.add_argument(
        "--no-advance",
        action="store_true",
        help="Do not update the persisted cursor on --since-last completion",
    )
    p_wait.add_argument(
        "--stage-cursor",
        action="store_true",
        help="Stage --since-last cursor without advancing until `digest --commit-cursor`",
    )
    p_wait.add_argument(
        "--commit-pending",
        action="store_true",
        help="Commit any staged pending cursor before starting --since-last wait (saves a turn)",
    )
    p_wait.add_argument(
        "--transitions-only",
        action="store_true",
        help="With --since-last, ignore cosmetic output_updated noise on already-settled panes",
    )
    p_wait.add_argument(
        "--wait-subtabs-done",
        action="store_true",
        help="With --since-last, do not wake when Tab 1 settles while sub-tabs are still working",
    )
    p_wait.add_argument(
        "--wake-policy",
        choices=VALID_WAKE_POLICIES,
        default="all",
        help=(
            "Wake policy for --since-last: all (default) or urgent-only "
            "(wake only on blocked/subtab_blocked or when all workers settle)"
        ),
    )
    p_wait.add_argument(
        "--settle-window",
        type=float,
        default=0.0,
        help="Seconds to batch non-blocking changes before waking (blocked wakes immediately)",
    )
    p_wait.add_argument(
        "--rotate-ctx",
        type=int,
        default=None,
        help=(
            "Optional context percentage threshold (1-100) to attach compact "
            "self_context telemetry on wakeup"
        ),
    )
    p_wait.add_argument(
        "--rotate-tokens",
        default=None,
        metavar="TOKENS",
        help="Optional absolute token threshold (e.g. 60k, 80000) to trigger should_rotate",
    )
    p_wait.add_argument(
        "--rotate-hard-ctx",
        type=int,
        default=None,
        help=(
            "Optional hard context percentage ceiling (1-100); refuses to re-arm wait "
            "with ROTATE_REQUIRED once reached"
        ),
    )
    p_wait.add_argument(
        "--changes-only",
        action="store_true",
        help="Ignore already-settled workspaces at startup and wake only on new transitions",
    )
    p_wait.add_argument(
        "--include-subtabs",
        action="store_true",
        help="Watch all sub-tab/split panes in addition to Tab 1 and wake on blocked sub-tabs",
    )
    p_wait.add_argument(
        "--stop-when-idle",
        action="store_true",
        help="Exit immediately (reason=no_active_work) when no watched agent is working/busy_bg",
    )
    p_wait.add_argument(
        "--allow-timeout",
        action="store_true",
        help="Return exit code 0 with timed_out=true instead of WAIT_TIMEOUT error on timeout",
    )
    p_wait.add_argument(
        "--emit-digest",
        action="store_true",
        help="Attach a delta/attention digest payload when waking up",
    )
    p_wait.add_argument(
        "--compact",
        action="store_true",
        help="Use compact mode for the embedded --emit-digest payload",
    )
    p_wait.add_argument(
        "--peek-lines",
        type=int,
        default=None,
        help="Lines to peek when --emit-digest or --since-last is enabled",
    )
    p_wait.add_argument(
        "--max-peek-chars",
        type=int,
        default=None,
        help="Max characters per peek in embedded --emit-digest output",
    )
    p_wait.add_argument(
        "--source",
        choices=("visible", "recent", "recent-unwrapped", "detection", "transcript"),
        default="recent-unwrapped",
        help="Herdr read source for embedded digest (default: recent-unwrapped)",
    )

    p_ensure = subparsers.add_parser(
        "ensure",
        parents=[common],
        help="Idempotently ensure a workspace and first-tab agent are running",
    )
    p_ensure.add_argument("--label", help="Workspace label")
    p_ensure.add_argument(
        "--cwd",
        "--pwd",
        dest="cwd",
        help="Existing directory for the workspace (alias: --pwd)",
    )
    p_ensure.add_argument(
        "--on-existing",
        choices=VALID_ON_EXISTING_POLICIES,
        default=None,
        help=(
            "Policy when a matching workspace exists: reuse (default), fail "
            "(return EXISTING_WORKSPACE_FOUND with candidates), or new "
            "(create a fresh cwd workspace)"
        ),
    )
    p_ensure.add_argument(
        "--reuse",
        metavar="TARGET",
        help="Explicitly reuse an existing workspace ID or label and ensure its agent",
    )
    p_ensure.add_argument(
        "--new",
        action="store_true",
        help="Shorthand for `--on-existing new`",
    )
    p_ensure.add_argument(
        "--launcher",
        default="ai-agent",
        choices=tuple(LAUNCHERS.keys()),
        help=(
            "First-tab launcher (default: ai-agent, which picks `ay` (agy) or "
            "`ai-round` (claude) by remaining quota)"
        ),
    )
    p_ensure.add_argument(
        "--model",
        default=None,
        help="Optional model slug/alias forwarded to the AI launcher",
    )
    p_ensure.add_argument(
        "--effort",
        choices=VALID_EFFORT_LEVELS,
        default=None,
        help="Optional reasoning effort level (low|medium|high) forwarded to the AI launcher",
    )
    p_ensure.add_argument(
        "--ready-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for launched agent readiness (default: 45)",
    )
    p_ensure.add_argument(
        "--no-trust",
        dest="auto_trust",
        action="store_false",
        default=True,
        help="Skip pre-trusting the workspace directory in Claude/Codex/agy configs",
    )
    p_ensure.add_argument(
        "--max-session-agents",
        type=int,
        default=None,
        help=(
            "Max live AI agents across the whole Herdr session, checked before launching "
            f"a new agent (default: {DEFAULT_MAX_SESSION_AGENTS}, 0=unlimited)"
        ),
    )
    p_ensure.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan changes without creating workspaces or starting agents",
    )
    p_ensure.add_argument(
        "--no-focus",
        dest="no_focus",
        action="store_true",
        default=True,
        help="Do not shift Herdr UI focus (default; accepted for compatibility)",
    )

    p_send = subparsers.add_parser(
        "send",
        parents=[common],
        help="Safely send a prompt to a workspace's first-tab agent",
    )
    p_send.add_argument("target", help="Workspace ID or label")
    p_send.add_argument(
        "--prompt",
        required=True,
        help="Prompt text, or `-` to read from stdin",
    )
    p_send.add_argument(
        "--kickoff",
        action="store_true",
        help=(
            "Prepend Minimal Commander Context Envelope for initial Space Lead dispatch "
            "(omit on ordinary follow-ups)"
        ),
    )
    p_send.add_argument(
        "--context",
        action="append",
        default=[],
        metavar="TEXT",
        help=(
            "Repeatable guardrail or metadata note (shared locks, issue/tracker IDs) for --kickoff"
        ),
    )
    p_send.add_argument(
        "--wait",
        action="store_true",
        help="Opt-in blocking wait for agent completion (default is async fire-and-return)",
    )
    p_send.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Wait timeout in seconds when --wait is set (default: 120)",
    )
    p_send.add_argument(
        "--force",
        action="store_true",
        help="Allow sending to self or currently working agent (never overrides blocked)",
    )
    p_send.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate target and readiness without sending input",
    )
    p_send.add_argument(
        "--require-commander",
        action="store_true",
        help="Refuse sending unless caller is the active registered Herdr Commander pane",
    )
    p_send.add_argument(
        "--auto-action",
        choices=AUTO_SEND_ACTIONS,
        default=None,
        help="Enforce `/hcmd-auto` circuit-breaker caps and record to `auto-audit.jsonl`",
    )
    p_send.add_argument(
        "--auto-reason",
        default=None,
        help="Short reason recorded when --auto-action is set",
    )
    p_send.add_argument(
        "--auto-pr",
        default=None,
        metavar="N",
        help="PR number associated with --auto-action (required for dispatch_pr_sync)",
    )
    p_send.add_argument(
        "--auto-policy",
        default=None,
        help="Optional policy label (e.g. standing-approved) recorded with --auto-action",
    )
    p_send.add_argument(
        "--max-consecutive",
        type=int,
        default=None,
        help=f"Override Space consecutive autonomous cap (default: {DEFAULT_AUTO_MAX_CONSECUTIVE})",
    )
    p_send.add_argument(
        "--max-pr-sync",
        type=int,
        default=None,
        help=f"Override per-PR sync + /run all cap (default: {DEFAULT_AUTO_MAX_PR_SYNC})",
    )

    tab_common = argparse.ArgumentParser(add_help=False)
    tab_common.add_argument(
        "--workspace",
        default=None,
        help="Target workspace ID or label (Space Lead, Commander, or external orchestrator)",
    )

    p_tab = subparsers.add_parser(
        "tab",
        parents=[common],
        help="Manage sub-tabs inside the caller's or targeted --workspace Space",
    )
    tab_sub = p_tab.add_subparsers(dest="tab_command", metavar="SUBCOMMAND")

    p_tab_list = tab_sub.add_parser(
        "list",
        parents=[common, tab_common],
        help="List tabs inside the target Space",
    )
    p_tab_list.add_argument(
        "--verify-busy",
        action="store_true",
        help="Inspect Claude detection buffer to flag background-busy panes as busy_bg",
    )

    p_tab_spawn = tab_sub.add_parser(
        "spawn",
        parents=[common, tab_common],
        help="Create a worker sub-tab inside the target Space",
    )
    p_tab_spawn.add_argument(
        "--label",
        required=True,
        help="Short role label for the sub-tab (e.g. build, test, review, ci)",
    )
    p_tab_spawn.add_argument("--cwd", help="Working directory (defaults to caller tab cwd)")
    p_tab_spawn.add_argument(
        "--launcher",
        default="ai-agent",
        choices=tuple(LAUNCHERS.keys()),
        help="Worker launcher (default: ai-agent)",
    )
    p_tab_spawn.add_argument(
        "--model",
        default=None,
        help="Optional model slug/alias forwarded to the AI launcher",
    )
    p_tab_spawn.add_argument(
        "--effort",
        choices=VALID_EFFORT_LEVELS,
        default=None,
        help="Optional reasoning effort level (low|medium|high) forwarded to the AI launcher",
    )
    p_tab_spawn.add_argument("--prompt", help="Optional kickoff prompt (or `-` for stdin)")
    p_tab_spawn.add_argument(
        "--ready-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for launched agent readiness (default: 45)",
    )
    p_tab_spawn.add_argument(
        "--max-sub-tabs",
        type=int,
        default=None,
        help=(
            f"Max non-primary sub-tabs in this Space (default: {DEFAULT_MAX_SUB_TABS}, 0=unlimited)"
        ),
    )
    p_tab_spawn.add_argument(
        "--max-space-agents",
        type=int,
        default=None,
        help=(
            "Max live non-primary AI agents in this Space "
            f"(default: {DEFAULT_MAX_SPACE_AGENTS}, 0=unlimited)"
        ),
    )
    p_tab_spawn.add_argument(
        "--max-session-agents",
        type=int,
        default=None,
        help=(
            "Max live AI agents across the whole Herdr session "
            f"(default: {DEFAULT_MAX_SESSION_AGENTS}, 0=unlimited)"
        ),
    )
    p_tab_spawn.add_argument(
        "--no-trust",
        dest="auto_trust",
        action="store_false",
        default=True,
        help="Skip pre-trusting the target directory in Claude/Codex/agy configs",
    )
    p_tab_spawn.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate limits and preflight launcher without creating a tab",
    )

    p_tab_peek = tab_sub.add_parser(
        "peek",
        parents=[common, tab_common],
        help="Read recent output from a tab's primary pane in the target Space",
    )
    p_tab_peek.add_argument("target", help="Tab ID (w1:t2 or t2), pane ID, or role label")
    p_tab_peek.add_argument("--lines", type=int, default=40, help="Lines to read (default: 40)")
    p_tab_peek.add_argument(
        "--source",
        choices=("visible", "recent", "recent-unwrapped", "detection", "transcript"),
        default="recent-unwrapped",
        help="Herdr read source (default: recent-unwrapped)",
    )
    p_tab_peek.add_argument(
        "--scroll-bottom",
        action="store_true",
        help=(
            "Scroll a scrolled-up pane back to the bottom "
            "(host scrollback + ctrl+end/pagedown for agy/claude) before reading"
        ),
    )

    p_tab_send = tab_sub.add_parser(
        "send",
        parents=[common, tab_common],
        help="Send a prompt to a sub-tab's primary agent in the target Space",
    )
    p_tab_send.add_argument("target", help="Tab ID (w1:t2 or t2), pane ID, or role label")
    p_tab_send.add_argument(
        "--prompt",
        required=True,
        help="Prompt text, or `-` to read from stdin",
    )
    p_tab_send.add_argument(
        "--wait",
        action="store_true",
        help="Wait for agent completion via `herdr agent prompt --wait`",
    )
    p_tab_send.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Wait timeout in seconds when --wait is set (default: 120)",
    )
    p_tab_send.add_argument(
        "--force",
        action="store_true",
        help="Allow sending to self or busy agent",
    )
    p_tab_send.add_argument("--dry-run", action="store_true", help="Validate without sending input")

    p_tab_wait = tab_sub.add_parser(
        "wait",
        parents=[common, tab_common],
        help="Wait for sub-tabs in the target Space to enter target states",
    )
    p_tab_wait.add_argument(
        "--until",
        default=",".join(DEFAULT_WAIT_STATES),
        help="Comma-separated target states (default: blocked,done)",
    )
    p_tab_wait.add_argument("--target", help="Watch only one tab ID, pane ID, or role label")
    p_tab_wait.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Timeout in seconds (default: 300)",
    )
    p_tab_wait.add_argument(
        "--verify-busy",
        action="store_true",
        help="Verify Claude background tasks",
    )

    p_tab_close = tab_sub.add_parser(
        "close",
        parents=[common, tab_common],
        help="Close a non-primary worker sub-tab in the target Space",
    )
    p_tab_close.add_argument("target", help="Sub-tab ID (w1:t2 or t2), pane ID, or role label")
    p_tab_close.add_argument("--dry-run", action="store_true", help="Validate without closing tab")

    p_pane = subparsers.add_parser(
        "pane",
        parents=[common],
        help="Manage worker panes inside the caller's tab (Space/Tab Lead only)",
    )
    pane_sub = p_pane.add_subparsers(dest="pane_command", metavar="SUBCOMMAND")

    p_pane_list = pane_sub.add_parser(
        "list",
        parents=[common],
        help="List panes inside the caller's tab",
    )
    p_pane_list.add_argument(
        "--verify-busy",
        action="store_true",
        help="Inspect Claude detection buffer to flag background-busy panes as busy_bg",
    )

    p_pane_spawn = pane_sub.add_parser(
        "spawn",
        parents=[common],
        help="Split a worker pane inside the caller's tab",
    )
    p_pane_spawn.add_argument(
        "--direction",
        default="auto",
        choices=VALID_SPLIT_DIRECTIONS,
        help="Split direction (default: auto; 2x2 grid, then split the largest pane)",
    )
    p_pane_spawn.add_argument("--cwd", help="Working directory (defaults to caller pane cwd)")
    p_pane_spawn.add_argument(
        "--launcher",
        default="ai-agent",
        choices=tuple(LAUNCHERS.keys()),
        help="Worker launcher (default: ai-agent)",
    )
    p_pane_spawn.add_argument(
        "--model",
        default=None,
        help="Optional model slug/alias forwarded to the AI launcher",
    )
    p_pane_spawn.add_argument(
        "--effort",
        choices=VALID_EFFORT_LEVELS,
        default=None,
        help="Optional reasoning effort level (low|medium|high) forwarded to the AI launcher",
    )
    p_pane_spawn.add_argument(
        "--cmd",
        dest="shell_cmd",
        help="Command to run with `--launcher shell`",
    )
    p_pane_spawn.add_argument("--prompt", help="Optional kickoff prompt (or `-` for stdin)")
    p_pane_spawn.add_argument(
        "--ready-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for launched agent readiness (default: 45)",
    )
    p_pane_spawn.add_argument(
        "--max-worker-panes",
        type=int,
        default=None,
        help=(
            "Max non-primary worker panes in this tab "
            f"(default: {DEFAULT_MAX_WORKER_PANES}, 0=unlimited)"
        ),
    )
    p_pane_spawn.add_argument(
        "--max-space-agents",
        type=int,
        default=None,
        help=(
            "Max live non-primary AI agents in this Space "
            f"(default: {DEFAULT_MAX_SPACE_AGENTS}, 0=unlimited)"
        ),
    )
    p_pane_spawn.add_argument(
        "--max-session-agents",
        type=int,
        default=None,
        help=(
            "Max live AI agents across the whole Herdr session "
            f"(default: {DEFAULT_MAX_SESSION_AGENTS}, 0=unlimited)"
        ),
    )
    p_pane_spawn.add_argument(
        "--no-trust",
        dest="auto_trust",
        action="store_false",
        default=True,
        help="Skip pre-trusting the target directory in Claude/Codex/agy configs",
    )
    p_pane_spawn.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate limits and preflight launcher without splitting a pane",
    )

    p_pane_peek = pane_sub.add_parser(
        "peek",
        parents=[common],
        help="Read recent output from a pane inside the caller's tab",
    )
    p_pane_peek.add_argument("target", help="Pane ID (w1:p2 or p2), 1-based index, or agent name")
    p_pane_peek.add_argument("--lines", type=int, default=40, help="Lines to read (default: 40)")
    p_pane_peek.add_argument(
        "--source",
        choices=("visible", "recent", "recent-unwrapped", "detection", "transcript"),
        default="recent-unwrapped",
        help="Herdr read source (default: recent-unwrapped)",
    )
    p_pane_peek.add_argument(
        "--scroll-bottom",
        action="store_true",
        help=(
            "Scroll a scrolled-up pane back to the bottom "
            "(host scrollback + ctrl+end/pagedown for agy/claude) before reading"
        ),
    )

    p_pane_send = pane_sub.add_parser(
        "send",
        parents=[common],
        help="Send a prompt to a worker pane inside the caller's tab",
    )
    p_pane_send.add_argument("target", help="Pane ID (w1:p2 or p2), 1-based index, or agent name")
    p_pane_send.add_argument(
        "--prompt",
        required=True,
        help="Prompt text, or `-` to read from stdin",
    )
    p_pane_send.add_argument(
        "--wait",
        action="store_true",
        help="Wait for agent completion via `herdr agent prompt --wait`",
    )
    p_pane_send.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Wait timeout in seconds when --wait is set (default: 120)",
    )
    p_pane_send.add_argument(
        "--force",
        action="store_true",
        help="Allow sending to self or busy agent",
    )
    p_pane_send.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate without sending input",
    )

    p_pane_wait = pane_sub.add_parser(
        "wait",
        parents=[common],
        help="Wait for worker panes in the caller's tab to enter target states",
    )
    p_pane_wait.add_argument(
        "--until",
        default=",".join(DEFAULT_WAIT_STATES),
        help="Comma-separated target states (default: blocked,done)",
    )
    p_pane_wait.add_argument("--target", help="Watch only one pane ID, index, or agent name")
    p_pane_wait.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Timeout in seconds (default: 300)",
    )
    p_pane_wait.add_argument(
        "--verify-busy",
        action="store_true",
        help="Verify Claude background tasks",
    )

    p_pane_close = pane_sub.add_parser(
        "close",
        parents=[common],
        help="Close a non-primary worker pane inside the caller's tab",
    )
    p_pane_close.add_argument("target", help="Worker pane ID (w1:p2 or p2), index, or agent name")
    p_pane_close.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate without closing pane",
    )

    p_self_ctx = subparsers.add_parser(
        "self-context",
        parents=[common],
        help="Inspect the calling pane's statusline context percentage and token telemetry",
    )
    p_self_ctx.add_argument(
        "--rotate-ctx",
        type=int,
        default=None,
        help="Optional context percentage threshold (1-100) to compute should_rotate",
    )
    p_self_ctx.add_argument(
        "--rotate-tokens",
        default=None,
        metavar="TOKENS",
        help="Optional absolute token threshold (e.g. 60k, 80000) to compute should_rotate",
    )
    p_self_ctx.add_argument(
        "--lines",
        type=int,
        default=15,
        help="Terminal lines to read from the calling pane (default: 15)",
    )

    p_rotate = subparsers.add_parser(
        "rotate",
        parents=[common],
        help="2-phase same-tab Commander pane rotation with handoff state and --ack retirement",
    )
    p_rotate.add_argument(
        "--ack",
        default=None,
        metavar="PANE_ID",
        help="Phase 2: acknowledge takeover from successor pane and close the old pane",
    )
    p_rotate.add_argument(
        "--launcher",
        default=None,
        choices=tuple(LAUNCHERS.keys()),
        help=(
            "Successor pane agent launcher "
            "(falls back to HCMD_ROTATE_LAUNCHER, handoff, or config rotate_launcher)"
        ),
    )
    p_rotate.add_argument(
        "--model",
        default=None,
        help="Optional model slug/alias (falls back to HCMD_ROTATE_MODEL or handoff)",
    )
    p_rotate.add_argument(
        "--effort",
        choices=VALID_EFFORT_LEVELS,
        default=None,
        help="Optional reasoning effort level (falls back to HCMD_ROTATE_EFFORT or handoff)",
    )
    p_rotate.add_argument(
        "--direction",
        default="right",
        choices=VALID_SPLIT_DIRECTIONS,
        help="Pane split direction inside caller tab (default: right)",
    )
    p_rotate.add_argument(
        "--cooldown",
        type=float,
        default=DEFAULT_ROTATE_COOLDOWN,
        help=f"Minimum seconds between rotations (default: {int(DEFAULT_ROTATE_COOLDOWN)})",
    )
    p_rotate.add_argument(
        "--rotate-ctx",
        type=int,
        default=None,
        help=(
            "Threshold propagated into handoff "
            f"(inherits previous handoff or defaults to {DEFAULT_ROTATE_CTX})"
        ),
    )
    p_rotate.add_argument(
        "--rotate-tokens",
        default=None,
        metavar="TOKENS",
        help=(
            "Optional absolute token threshold propagated into handoff (inherits previous handoff)"
        ),
    )
    p_rotate.add_argument(
        "--auto-mode",
        choices=("foreground", "daemon"),
        default=None,
        help=(
            "Resume mode propagated into handoff "
            "(inherits previous handoff or defaults to foreground)"
        ),
    )
    p_rotate.add_argument(
        "--cursor",
        default=None,
        metavar="NAME",
        help="Digest cursor name carried in handoff state",
    )
    p_rotate.add_argument(
        "--auto-config",
        default=None,
        help="Optional /hcmd-auto policy/config summary recorded in handoff",
    )
    p_rotate.add_argument(
        "--decision",
        action="append",
        default=[],
        help="Pending human decision to record in handoff (repeatable)",
    )
    p_rotate.add_argument(
        "--note",
        default=None,
        help="Optional freeform handoff note for the successor pane",
    )
    p_rotate.add_argument(
        "--ready-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for successor agent startup readiness (default: 45)",
    )
    p_rotate.add_argument(
        "--verify-timeout",
        type=float,
        default=10.0,
        help="Seconds to verify successor accepted bootstrap prompt (default: 10)",
    )
    p_rotate.add_argument(
        "--no-trust",
        dest="auto_trust",
        action="store_false",
        default=True,
        help="Skip pre-trusting the workspace directory before launch",
    )
    p_rotate.add_argument(
        "--force",
        action="store_true",
        help="Bypass rotation cooldown or handoff matching guards",
    )
    p_rotate.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate rotation plan or ACK without splitting or closing panes",
    )

    p_auto = subparsers.add_parser(
        "auto",
        parents=[common],
        help=("Control persistent/foreground hcmd-auto (on, down/off, status, serve, config)"),
    )
    auto_sub = p_auto.add_subparsers(dest="auto_command", metavar="SUBCOMMAND")

    p_auto_on = auto_sub.add_parser(
        "on",
        parents=[common],
        help="Turn persistent auto mode ON (enables SQLite flags and starts watcher daemon)",
    )
    p_auto_on.add_argument(
        "--launcher",
        default=None,
        help=(
            "Script-mode LLM launcher for the 10-minute decider "
            "(auto, claude, codex, agy, ay, or custom)"
        ),
    )
    p_auto_on.add_argument(
        "--interval",
        type=int,
        default=None,
        help=(
            f"Summary report & auto-decide interval in seconds "
            f"(default: {DEFAULT_AUTO_REPORT_INTERVAL})"
        ),
    )
    p_auto_on.add_argument(
        "--cooldown",
        type=int,
        default=None,
        help="User input cooldown in seconds before auto-deciding a Space (default: 300)",
    )
    p_auto_on.add_argument(
        "--decide-model",
        default=None,
        help="Override model slug for the script-mode decider (default: launcher/config default)",
    )
    p_auto_on.add_argument(
        "--max-auto-accept",
        type=int,
        default=None,
        help="Maximum consecutive autonomous sends per Space before pausing (default: 5)",
    )
    p_auto_on.add_argument(
        "--notify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable `hermes-notify` push alerts on escalations",
    )
    p_auto_on.add_argument(
        "--watch-only",
        action="store_true",
        help="Enable 0-token watcher/reporter only (keep LLM auto-decide OFF)",
    )
    p_auto_on.add_argument(
        "--no-daemon",
        action="store_true",
        help="Update SQLite auto flags without starting the systemd user daemon",
    )

    p_auto_down = auto_sub.add_parser(
        "down",
        aliases=["off"],
        parents=[common],
        help="Turn persistent auto mode OFF (disables SQLite flags and stops watcher daemon)",
    )
    p_auto_down.add_argument(
        "--watch-only",
        action="store_true",
        help="Disable LLM auto-decide only while keeping the 0-token watcher daemon running",
    )
    p_auto_down.add_argument(
        "--no-daemon",
        action="store_true",
        help="Update SQLite auto flags without stopping the systemd user daemon",
    )

    p_auto_serve = auto_sub.add_parser(
        "serve",
        parents=[common],
        help=(
            "Auto-monitoring companion: wait for the next daemon tick / new decision "
            "and guard 20%% context rotation (for /hcmd-auto-serve)"
        ),
    )
    p_auto_serve.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_AUTO_REPORT_INTERVAL,
        help=(
            f"Seconds to wait between monitoring briefings if no daemon tick arrives "
            f"(default: {DEFAULT_AUTO_REPORT_INTERVAL})"
        ),
    )
    p_auto_serve.add_argument(
        "--immediate",
        action="store_true",
        help="Return the current monitoring briefing immediately without waiting",
    )
    p_auto_serve.add_argument(
        "--follow-daemon",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Wake immediately when the persistent daemon completes a report/decide tick "
            "(default: on)"
        ),
    )
    p_auto_serve.add_argument(
        "--wake-on-decision",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Wake promptly when a new open sticky decision appears in auto.db (default: on)",
    )
    p_auto_serve.add_argument(
        "--cursor",
        default="default",
        metavar="NAME",
        help="Named serve watermark slot preserved across rotations (default: default)",
    )
    p_auto_serve.add_argument(
        "--no-advance",
        action="store_true",
        help="Read-only monitoring check without advancing the serve watermark",
    )
    p_auto_serve.add_argument(
        "--no-live",
        action="store_true",
        help="Read only WAL SQLite without querying live Herdr snapshot",
    )
    p_auto_serve.add_argument(
        "--rotate-ctx",
        type=int,
        default=DEFAULT_ROTATE_CTX,
        help=(
            f"Context percentage threshold setting should_rotate=true "
            f"(default: {DEFAULT_ROTATE_CTX})"
        ),
    )
    p_auto_serve.add_argument(
        "--rotate-hard-ctx",
        type=int,
        default=35,
        help="Hard context percentage ceiling raising ROTATE_REQUIRED (default: 35)",
    )
    p_auto_serve.add_argument(
        "--rotate-tokens",
        default=None,
        metavar="TOKENS",
        help="Optional absolute token threshold (e.g. 60k) setting should_rotate=true",
    )
    p_auto_serve.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="Seconds between SQLite watermark polls while waiting (default: 2.0)",
    )

    p_auto_config = auto_sub.add_parser(
        "config",
        parents=[common],
        help="Inspect or initialize ~/.config/herdr-commander/config.toml",
    )
    auto_config_sub = p_auto_config.add_subparsers(dest="config_command", metavar="ACTION")
    auto_config_sub.add_parser(
        "show",
        parents=[common],
        help="Show resolved config path, effective decider/rotate launchers, and availability",
    )
    p_auto_config_init = auto_config_sub.add_parser(
        "init",
        parents=[common],
        help="Write default ~/.config/herdr-commander/config.toml (or HCMD_CONFIG_PATH)",
    )
    p_auto_config_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config.toml file",
    )

    p_auto_status = auto_sub.add_parser(
        "status",
        parents=[common],
        help="Inspect live Auto-decide/daemon status, open decisions, and circuit-breaker state",
    )
    p_auto_status.add_argument("--workspace", default=None, help="Filter status to one workspace")
    p_auto_status.add_argument("--pr", default=None, help="Filter status to one PR number")
    p_auto_status.add_argument(
        "--tail",
        type=int,
        default=10,
        help="Number of recent audit lines to include (default: 10, 0 disables)",
    )

    p_auto_check = auto_sub.add_parser(
        "check",
        parents=[common],
        help="Check whether a Space (and optional PR sync) is within circuit-breaker caps",
    )
    p_auto_check.add_argument("workspace", help="Target workspace ID (e.g. w1)")
    p_auto_check.add_argument("--pr", default=None, help="Optional PR number")
    p_auto_check.add_argument(
        "--pr-sync",
        action="store_true",
        help="Also enforce the per-PR sync + /run all cap",
    )
    p_auto_check.add_argument(
        "--max-consecutive",
        type=int,
        default=None,
        help=f"Override Space cap (default: {DEFAULT_AUTO_MAX_CONSECUTIVE})",
    )
    p_auto_check.add_argument(
        "--max-pr-sync",
        type=int,
        default=None,
        help=f"Override per-PR sync cap (default: {DEFAULT_AUTO_MAX_PR_SYNC})",
    )

    p_auto_record = auto_sub.add_parser(
        "record",
        parents=[common],
        help="Record an autonomous action/skip/escalation to state and auto-audit.jsonl",
    )
    p_auto_record.add_argument("workspace", help="Target workspace ID (e.g. w1)")
    p_auto_record.add_argument("--action", required=True, help="Action name (e.g. skip_blocklist)")
    p_auto_record.add_argument("--reason", required=True, help="Short trigger or skip reason")
    p_auto_record.add_argument("--outcome", required=True, help="Action outcome (e.g. sent)")
    p_auto_record.add_argument("--pr", default=None, help="Optional PR number")
    p_auto_record.add_argument("--policy", default=None, help="Optional policy tag")
    p_auto_record.add_argument(
        "--pr-sync",
        action="store_true",
        help="Treat this record as a PR sync + /run all action",
    )
    p_auto_record.add_argument(
        "--no-count",
        dest="count_dispatch",
        action="store_false",
        default=None,
        help="Do not increment circuit-breaker counters (audit-only record)",
    )
    p_auto_record.add_argument(
        "--enforce",
        action="store_true",
        help="Fail with CIRCUIT_BREAKER_TRIPPED if recording would exceed caps",
    )
    p_auto_record.add_argument(
        "--max-consecutive",
        type=int,
        default=None,
        help=f"Override Space cap (default: {DEFAULT_AUTO_MAX_CONSECUTIVE})",
    )
    p_auto_record.add_argument(
        "--max-pr-sync",
        type=int,
        default=None,
        help=f"Override per-PR sync cap (default: {DEFAULT_AUTO_MAX_PR_SYNC})",
    )

    p_auto_reset = auto_sub.add_parser(
        "reset",
        parents=[common],
        help="Reset circuit-breaker counters after human check-in or confirmation",
    )
    p_auto_reset.add_argument("--workspace", default=None, help="Workspace ID to reset")
    p_auto_reset.add_argument("--pr", default=None, help="PR number to reset")
    p_auto_reset.add_argument(
        "--all",
        action="store_true",
        help="Reset all Space and PR counters",
    )
    p_auto_reset.add_argument(
        "--reason",
        default="human_checkin",
        help="Audit reason for reset (default: human_checkin)",
    )

    p_auto_enable = auto_sub.add_parser(
        "enable",
        parents=[common],
        help="Enable persistent auto-mode settings in WAL SQLite",
    )
    p_auto_enable.add_argument(
        "--interval",
        type=int,
        default=None,
        help=(
            f"Summary report & auto-decide interval in seconds "
            f"(default: {DEFAULT_AUTO_REPORT_INTERVAL})"
        ),
    )
    p_auto_enable.add_argument(
        "--wake-policy",
        choices=VALID_WAKE_POLICIES,
        default="all",
        help="Default wakeup policy for `hcmd wait` (default: all)",
    )
    p_auto_enable.add_argument(
        "--auto-config",
        default=None,
        help="Standing allowlist policy summary persisted for handoff/reports",
    )
    p_auto_enable.add_argument(
        "--model",
        default=None,
        help="Preferred lightweight Commander rotation model",
    )
    p_auto_enable.add_argument(
        "--effort",
        choices=VALID_EFFORT_LEVELS,
        default=None,
        help="Preferred Commander rotation effort level",
    )
    p_auto_enable.add_argument(
        "--decide",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the 10-minute 1-shot daemon auto-decider",
    )
    p_auto_enable.add_argument(
        "--cooldown",
        type=int,
        default=None,
        help="User input cooldown in seconds before auto-deciding a Space (default: 300)",
    )
    p_auto_enable.add_argument(
        "--decide-model",
        default=None,
        help="Optional model slug override for the 1-shot LLM decider (default: launcher default)",
    )
    p_auto_enable.add_argument(
        "--max-auto-accept",
        type=int,
        default=None,
        help="Maximum consecutive autonomous sends per Space before pausing (default: 5)",
    )
    p_auto_enable.add_argument(
        "--notify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable `hermes-notify` push alerts on escalations",
    )

    p_auto_disable = auto_sub.add_parser(
        "disable",
        parents=[common],
        help="Disable autonomous mode flags in WAL SQLite (preserves pending decisions)",
    )
    p_auto_disable.add_argument(
        "--decide-only",
        action="store_true",
        help="Disable only auto_decide_enabled while leaving watch/report mode enabled",
    )

    p_auto_decide = auto_sub.add_parser(
        "decide",
        parents=[common],
        help="Run the 1-shot stateless auto-decider once (or preview with --dry-run)",
    )
    p_auto_decide.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview 0-token pre-filters, LLM decisions, and hard stops without dispatching",
    )
    p_auto_decide.add_argument(
        "--workspace",
        default=None,
        help="Filter triage to a single workspace ID or label",
    )
    p_auto_decide.add_argument(
        "--launcher",
        default=None,
        help=(
            "Override script-mode LLM launcher for the 1-shot decider "
            "(auto, claude, codex, agy, ay, or custom)"
        ),
    )
    p_auto_decide.add_argument(
        "--model",
        default=None,
        help="Override 1-shot decider model slug",
    )
    p_auto_decide.add_argument(
        "--policy-file",
        default=None,
        help=(
            "Optional custom policy Markdown file path "
            "(default: HCMD_DECIDER_POLICY_FILE or ~/.config/herdr-commander/decider-policy.md)"
        ),
    )

    p_auto_pause = auto_sub.add_parser(
        "pause",
        parents=[common],
        help="Pause autonomous auto-decider actions for a Space",
    )
    p_auto_pause.add_argument("workspace", help="Workspace ID, binding key, or label")
    p_auto_pause.add_argument(
        "--reason",
        default="manual_pause",
        help="Optional reason stored with the pause state (default: manual_pause)",
    )

    p_auto_resume = auto_sub.add_parser(
        "resume",
        parents=[common],
        help="Resume autonomous auto-decider actions for a paused Space and reset its breaker",
    )
    p_auto_resume.add_argument("workspace", help="Workspace ID, binding key, or label")
    p_auto_resume.add_argument(
        "--reason",
        default="manual_resume",
        help="Optional audit reason (default: manual_resume)",
    )

    p_auto_decision = auto_sub.add_parser(
        "decision",
        parents=[common],
        help="Manage sticky pending human decisions in WAL SQLite",
    )
    decision_sub = p_auto_decision.add_subparsers(dest="decision_command", metavar="ACTION")

    p_dec_add = decision_sub.add_parser(
        "add",
        parents=[common],
        help="Record or update a pending human decision",
    )
    p_dec_add.add_argument("summary", help="Concise decision or escalation prompt for the human")
    p_dec_add.add_argument("--workspace", default=None, help="Associated workspace ID (e.g. w1)")
    p_dec_add.add_argument("--label", default=None, help="Associated workspace label")
    p_dec_add.add_argument("--cwd", default=None, help="Associated working directory")
    p_dec_add.add_argument("--pr", default=None, help="Associated PR number")
    p_dec_add.add_argument(
        "--category",
        choices=sorted(VALID_DECISION_CATEGORIES),
        default="decision",
        help="Decision category (default: decision)",
    )
    p_dec_add.add_argument(
        "--recommendation",
        default=None,
        help="Optional recommended option for the human",
    )
    p_dec_add.add_argument("--detail", default=None, help="Optional brief context snippet")
    p_dec_add.add_argument(
        "--dedupe-key",
        default=None,
        help="Optional stable key to deduplicate open decisions",
    )

    p_dec_list = decision_sub.add_parser(
        "list",
        parents=[common],
        help="List pending or historical human decisions",
    )
    p_dec_list.add_argument(
        "--status",
        choices=[*sorted(VALID_DECISION_STATUSES), "all"],
        default="open",
        help="Filter by decision status (default: open)",
    )
    p_dec_list.add_argument("--workspace", default=None, help="Filter by workspace ID")
    p_dec_list.add_argument("--pr", default=None, help="Filter by PR number")
    p_dec_list.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum rows to return (default: 50)",
    )

    p_dec_resolve = decision_sub.add_parser(
        "resolve",
        parents=[common],
        help="Mark open decisions as resolved or dismissed",
    )
    p_dec_resolve.add_argument(
        "decision_id",
        nargs="?",
        type=int,
        default=None,
        help="Decision ID to resolve",
    )
    p_dec_resolve.add_argument("--workspace", default=None, help="Resolve all open in workspace")
    p_dec_resolve.add_argument("--dedupe-key", default=None, help="Resolve by dedupe key")
    p_dec_resolve.add_argument("--all", action="store_true", help="Resolve all open decisions")
    p_dec_resolve.add_argument(
        "--dismiss",
        action="store_true",
        help="Mark matched decisions as dismissed instead of resolved",
    )
    p_dec_resolve.add_argument("--note", default=None, help="Resolution note")

    p_dec_reopen = decision_sub.add_parser(
        "reopen",
        parents=[common],
        help="Reopen a resolved or dismissed decision (e.g. one archived on Space close)",
    )
    p_dec_reopen.add_argument("decision_id", type=int, help="Decision ID to reopen")

    p_auto_report = auto_sub.add_parser(
        "report",
        parents=[common],
        help="Print a 0-token periodic summary report with sticky pending decisions",
    )
    p_auto_report.add_argument(
        "--since-minutes",
        type=float,
        default=None,
        help="Lookback window in minutes (defaults to time since last report or interval)",
    )
    p_auto_report.add_argument(
        "--mark-reported",
        action="store_true",
        help="Advance last_report_at watermark after generating report",
    )
    p_auto_report.add_argument(
        "--no-live",
        action="store_true",
        help="Read only from WAL SQLite without querying live Herdr snapshot",
    )

    p_auto_dash = auto_sub.add_parser(
        "dashboard",
        parents=[common],
        help="Zero-token periodic terminal dashboard for `--launcher shell` tabs",
    )
    p_auto_dash.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_AUTO_REPORT_INTERVAL,
        help=f"Refresh interval in seconds (default: {DEFAULT_AUTO_REPORT_INTERVAL})",
    )
    p_auto_dash.add_argument(
        "--no-live",
        action="store_true",
        help="Do not query Herdr snapshot directly on each refresh",
    )
    p_auto_dash.add_argument(
        "--no-clear",
        action="store_true",
        help="Append refreshes instead of clearing TTY screen",
    )
    p_auto_dash.add_argument(
        "--once",
        action="store_true",
        help="Render one dashboard frame and exit",
    )

    p_auto_daemon = auto_sub.add_parser(
        "daemon",
        parents=[common],
        help="Run the zero-token Herdr event watcher and 10-minute WAL SQLite reporter",
    )
    p_auto_daemon.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Override report interval in seconds (default: DB config or 600)",
    )
    p_auto_daemon.add_argument(
        "--no-verify-busy",
        dest="verify_busy",
        action="store_false",
        default=True,
        help="Skip Claude detection verification during event sync",
    )
    p_auto_daemon.add_argument(
        "--once",
        action="store_true",
        help="Sync one snapshot, emit one report, and exit",
    )
    p_auto_daemon.add_argument(
        "--report-file",
        default=None,
        help="Override latest Markdown report output file path",
    )

    p_auto_doctor = auto_sub.add_parser(
        "doctor",
        parents=[common],
        help="Verify SQLite WAL health, paths, Herdr socket, and systemd user unit",
    )
    p_auto_doctor.add_argument(
        "--require-systemd",
        action="store_true",
        help="Fail required checks if systemd user unit is missing",
    )
    p_auto_doctor.add_argument(
        "--require-herdr",
        action="store_true",
        help="Fail required checks if Herdr socket is not currently reachable",
    )

    subparsers.add_parser(
        "whoami",
        parents=[common],
        help="Show live Herdr workspace/tab/pane location and hierarchy role",
    )

    p_commander = subparsers.add_parser(
        "commander",
        parents=[common],
        help="Claim, inspect, or release the active Herdr Commander registration",
    )
    commander_sub = p_commander.add_subparsers(dest="commander_command", metavar="SUBCOMMAND")
    p_commander_claim = commander_sub.add_parser(
        "claim",
        parents=[common],
        help="Register the calling primary pane (tabs[0], panes[0]) as the active Herdr Commander",
    )
    p_commander_claim.add_argument(
        "--force",
        action="store_true",
        help="Force claiming Commander even when another live pane holds the registration",
    )
    commander_sub.add_parser(
        "status",
        parents=[common],
        help="Show the registered Herdr Commander and whether it is live in the snapshot",
    )
    p_commander_release = commander_sub.add_parser(
        "release",
        parents=[common],
        help="Clear the active Herdr Commander registration",
    )
    p_commander_release.add_argument(
        "--force",
        action="store_true",
        help="Release even when another live pane currently owns the Commander registration",
    )

    p_hook = subparsers.add_parser(
        "hook",
        parents=[common],
        help="Fast fail-open agent lifecycle hook helpers",
    )
    hook_sub = p_hook.add_subparsers(dest="hook_command", metavar="SUBCOMMAND")
    p_hook_start = hook_sub.add_parser(
        "session-start",
        parents=[common],
        help="Emit SessionStart identity/role injection payload for Claude, Codex, or Antigravity",
    )
    p_hook_start.add_argument(
        "--format",
        choices=VALID_HOOK_FORMATS,
        default="claude",
        help="Hook payload format (claude, codex, agy, text; default: claude)",
    )
    p_hook_start.add_argument(
        "--timeout",
        type=float,
        default=2.0,
        help="Herdr socket snapshot timeout in seconds (default: 2.0)",
    )

    p_focus = subparsers.add_parser(
        "focus",
        parents=[common],
        help="Focus a Herdr pane by jump number, pane ID, or workspace",
    )
    p_focus.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Jump index (1..N), pane ID (e.g. w1:p1), workspace ID, or label",
    )
    p_focus.add_argument(
        "--back",
        action="store_true",
        help="Jump back to the previous pane (or active Commander pane)",
    )
    p_focus.add_argument(
        "--tab",
        default=None,
        help="Optional tab ID, 1-based tab index, or role label when targeting a workspace",
    )
    p_focus.add_argument(
        "--pane",
        default=None,
        help="Optional pane ID or 1-based pane index when targeting a workspace",
    )
    p_focus.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve target without switching focus or updating jump history",
    )

    p_jump = subparsers.add_parser(
        "jump",
        parents=[common],
        help="List, pick interactively, or jump to recent digest / live Space panes",
    )
    p_jump.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional jump index (1..N), pane ID, workspace ID, or label to focus",
    )
    p_jump.add_argument(
        "--popup",
        action="store_true",
        help="Open interactive single-keypress Herdr popup picker",
    )
    p_jump.add_argument(
        "--back",
        action="store_true",
        help="Jump back to the previous pane (or active Commander pane)",
    )
    p_jump.add_argument(
        "--all",
        action="store_true",
        help="Include all live workspaces instead of only recent digest targets",
    )
    p_jump.add_argument(
        "--list",
        action="store_true",
        help="List candidate jump targets without switching focus",
    )
    p_jump.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve target without switching focus or updating jump history",
    )

    parser._subcommand_help_map = {  # type: ignore[attr-defined]
        "tab": p_tab,
        "pane": p_pane,
        "auto": p_auto,
        "decision": p_auto_decision,
        "config": p_auto_config,
        "commander": p_commander,
        "hook": p_hook,
    }
    return parser


def _parse_until(raw: str) -> tuple[str, ...]:
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not items:
        raise CliError(
            "INVALID_UNTIL",
            "--until cannot be empty.",
            f"Pass one or more states from: {', '.join(sorted(VALID_WAIT_STATES))}.",
            exit_code=EXIT_USAGE,
        )
    invalid = [item for item in items if item not in VALID_WAIT_STATES]
    if invalid:
        raise CliError(
            "INVALID_UNTIL",
            f"Unsupported wait state(s): {', '.join(invalid)}.",
            f"Valid states: {', '.join(sorted(VALID_WAIT_STATES))}.",
            exit_code=EXIT_USAGE,
        )
    return items


def _read_prompt_arg(raw_prompt: str, is_tty_stdin: bool) -> str:
    if raw_prompt != "-":
        return raw_prompt
    if is_tty_stdin:
        raise CliError(
            "STDIN_IS_TTY",
            "`--prompt -` requires piped stdin rather than an interactive terminal.",
            'Pipe prompt text via stdin or pass `--prompt "..."` directly.',
            exit_code=EXIT_USAGE,
        )
    return sys.stdin.read()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; only place permitted to write streams or return exit status."""
    parser = build_parser()
    args_list = list(sys.argv[1:] if argv is None else argv)

    if not args_list:
        parser.print_help(sys.stdout)
        return EXIT_OK

    try:
        ns = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    env = workspace_env_overrides()
    try:
        mode = resolve_output_mode(
            json_flag=bool(getattr(ns, "json", False)),
            plain_flag=bool(getattr(ns, "plain", False)),
            no_color_flag=bool(getattr(ns, "no_color", False)),
            env=env,
            is_tty_stdout=sys.stdout.isatty(),
            is_tty_stderr=sys.stderr.isatty(),
        )
    except CliError as err:
        sys.stderr.write(format_error(err, resolve_fallback_mode(args_list)) + "\n")
        return err.exit_code

    if not getattr(ns, "command", None):
        parser.print_help(sys.stdout)
        return EXIT_OK

    if ns.command in {"tab", "pane", "auto", "commander", "hook"}:
        sub_attr = f"{ns.command}_command"
        if not getattr(ns, sub_attr, None):
            help_map = getattr(parser, "_subcommand_help_map", {})
            if ns.command in help_map:
                help_map[ns.command].print_help(sys.stdout)
            else:
                parser.print_help(sys.stdout)
            return EXIT_OK

    if ns.command == "auto" and getattr(ns, "auto_command", None) in {"decision", "config"}:
        sub_key = ns.auto_command
        attr_name = f"{sub_key}_command"
        if not getattr(ns, attr_name, None):
            help_map = getattr(parser, "_subcommand_help_map", {})
            if sub_key in help_map:
                help_map[sub_key].print_help(sys.stdout)
            return EXIT_OK

    self_workspace_id = env.get("HERDR_WORKSPACE_ID") or None

    exit_code = EXIT_OK
    try:
        if ns.command == "auto":
            output, exit_code = _dispatch_auto(ns, env, mode)
        elif ns.command == "hook":
            output, exit_code = _dispatch_hook(ns, env)
        elif ns.command == "whoami":
            output, exit_code = _dispatch_whoami(ns, env, mode)
        elif ns.command == "commander":
            output, exit_code = _dispatch_commander(ns, env, mode)
        else:
            socket_path = resolve_socket_path(getattr(ns, "socket", None), env)
            client = HerdrSocketClient(socket_path)
            output = _dispatch(ns, client, env, self_workspace_id, mode)
    except KeyboardInterrupt:
        err = CliError(
            "INTERRUPTED",
            "Operation cancelled by SIGINT.",
            "Re-run the command if needed.",
            exit_code=EXIT_SIGINT,
        )
        sys.stderr.write(format_error(err, mode) + "\n")
        return EXIT_SIGINT
    except CliError as err:
        sys.stderr.write(format_error(err, mode) + "\n")
        return err.exit_code
    except Exception as exc:
        err = CliError(
            "INTERNAL_ERROR",
            f"Unexpected failure: {exc}",
            "Re-run with `herdr status` checked and report this bug if reproducible.",
            exit_code=EXIT_DOMAIN,
        )
        sys.stderr.write(format_error(err, mode) + "\n")
        return EXIT_DOMAIN

    if output:
        sys.stdout.write(output + "\n")
    return exit_code


def main_auto(argv: Sequence[str] | None = None) -> int:
    """Entry point for the `hcmd-auto` binary, delegating to `hcmd auto ...`."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list in (["--version"], ["-V"]):
        return main(["--version"])
    return main(["auto", *args_list])


def resolve_fallback_mode(args_list: Sequence[str]) -> OutputMode:
    """Resolve minimal OutputMode when flag validation fails early."""
    return OutputMode(
        fmt="json" if "--json" in args_list else "human",
        color=False,
        is_tty_stdout=sys.stdout.isatty(),
        is_tty_stderr=sys.stderr.isatty(),
    )


def _dispatch(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: dict[str, str],
    self_workspace_id: str | None,
    mode: OutputMode,
) -> str:
    cmd = ns.command

    if cmd == "status":
        fields = parse_fields(ns.fields)
        spaces = parse_snapshot(client.snapshot(), self_workspace_id=self_workspace_id)
        _record_commander_identity(env, spaces=spaces)
        if ns.verify_busy:
            spaces = verify_agent_busy(spaces, client.read_detection)
        filtered = filter_spaces(
            spaces,
            workers_only=bool(ns.workers_only),
            attention_only=bool(ns.attention_only),
            workspace=ns.workspace,
            sort=ns.sort,
        )
        web_base, web_view, web_machine = _resolve_web_ui(env)
        filtered = attach_space_web_urls(
            filtered,
            web_ui_base_url=web_base,
            web_ui_view=web_view,
            web_ui_machine=web_machine,
        )
        return format_status(
            filtered,
            mode,
            include_tabs=bool(ns.all_tabs),
            fields=fields,
        )

    if cmd == "find":
        raw_snap = client.snapshot()
        spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
        panes_by_workspace = collect_workspace_panes(raw_snap)
        result = find_matching_spaces(
            spaces,
            query=ns.query,
            name=ns.name,
            label=ns.label,
            cwd=ns.cwd,
            pr_number=ns.pr,
            include_self=bool(ns.include_self),
            include_deleted=bool(ns.include_deleted),
            panes_by_workspace=panes_by_workspace,
        )
        if result.matches:
            matched_spaces = [m.space for m in result.matches]
            if ns.verify_busy:
                matched_spaces = verify_agent_busy(matched_spaces, client.read_detection)
            updated_matches = tuple(
                replace(match, space=space)
                for match, space in zip(result.matches, matched_spaces, strict=True)
            )
            result = replace(
                result,
                matches=updated_matches,
                recommendation=compute_find_recommendation(updated_matches),
            )
        return format_find(result, mode)

    if cmd == "digest":
        if ns.commit_cursor:
            if ns.no_advance or ns.stage_cursor or ns.reset_cursor:
                raise CliError(
                    "INVALID_FLAGS",
                    (
                        "--commit-cursor cannot be combined with "
                        "--no-advance, --stage-cursor, or --reset-cursor."
                    ),
                    "Run `hcmd digest --commit-cursor [--cursor NAME] --json` alone.",
                    exit_code=EXIT_USAGE,
                )
            cursor_scope = resolve_cursor_scope(client.socket_path, self_workspace_id, ns.cursor)
            state_dir = resolve_state_dir(env)
            cursor_path = resolve_cursor_path(state_dir, cursor_scope)
            pending_path = resolve_pending_cursor_path(state_dir, cursor_scope)
            committed, updated_at = commit_pending_cursor(cursor_path, pending_path)
            return format_digest_commit(
                DigestCommitResult(
                    committed=committed,
                    cursor_scope=cursor_scope,
                    cursor_path=str(cursor_path),
                    pending_path=str(pending_path),
                    updated_at=updated_at,
                    reason=None if committed else "no_pending_cursor",
                ),
                mode,
            )
        if ns.no_advance and not ns.since_last:
            raise CliError(
                "INVALID_FLAGS",
                "--no-advance requires --since-last.",
                "Add `--since-last` or remove `--no-advance`.",
                exit_code=EXIT_USAGE,
            )
        if ns.stage_cursor and not ns.since_last:
            raise CliError(
                "INVALID_FLAGS",
                "--stage-cursor requires --since-last.",
                "Add `--since-last` or remove `--stage-cursor`.",
                exit_code=EXIT_USAGE,
            )
        if ns.stage_cursor and ns.no_advance:
            raise CliError(
                "INVALID_FLAGS",
                "--stage-cursor cannot be combined with --no-advance.",
                "Use either `--stage-cursor` or `--no-advance`.",
                exit_code=EXIT_USAGE,
            )
        if ns.wait_subtabs_done and not ns.since_last:
            raise CliError(
                "INVALID_FLAGS",
                "--wait-subtabs-done requires --since-last.",
                "Add `--since-last` or remove `--wait-subtabs-done`.",
                exit_code=EXIT_USAGE,
            )
        peek_lines = ns.peek_lines if ns.peek_lines is not None else (20 if ns.compact else 40)
        if peek_lines < 0:
            raise CliError(
                "INVALID_LINES",
                "--peek-lines must be 0 or a positive integer.",
                "Pass e.g. `--peek-lines 40` or `--peek-lines 0`.",
                exit_code=EXIT_USAGE,
            )
        if ns.max_peek_chars is not None and ns.max_peek_chars <= 0:
            raise CliError(
                "INVALID_MAX_PEEK_CHARS",
                "--max-peek-chars must be a positive integer.",
                "Pass e.g. `--max-peek-chars 1500`.",
                exit_code=EXIT_USAGE,
            )

        run = _run_digest(
            client,
            env,
            self_workspace_id,
            since_last=bool(ns.since_last),
            cursor_name=ns.cursor,
            reset_cursor=bool(ns.reset_cursor),
            include_all=bool(ns.all),
            include_idle=bool(ns.include_idle),
            workspace=ns.workspace,
            include_self=bool(ns.include_self),
            verify_busy=bool(ns.verify_busy),
            peek_lines=peek_lines,
            peek_source=ns.source,
            compact=bool(ns.compact),
            max_peek_chars=ns.max_peek_chars,
            wait_subtabs_done=bool(ns.wait_subtabs_done),
        )
        result = run.result
        if ns.since_last and not ns.no_advance:
            if ns.stage_cursor:
                save_pending_cursor(run.cursor_path, run.pending_path, run.next_cursor)
                result = replace(result, cursor_staged=True)
            else:
                save_digest_cursor(run.cursor_path, run.next_cursor)
        if not ns.no_advance and (result.entries or result.still_blocked):
            _save_digest_jump_targets(client, run, result)
        warnings = run.warnings
        if mode.fmt != "json":
            for warn in warnings:
                sys.stderr.write(f"Warning: {warn}\n")
        return format_digest(result, mode, warnings=warnings)

    if cmd == "check":
        return _run_check(ns, client, env, self_workspace_id, mode)

    if cmd == "peek":
        if ns.lines <= 0:
            raise CliError(
                "INVALID_LINES",
                "--lines must be a positive integer.",
                "Pass e.g. `--lines 40`.",
                exit_code=EXIT_USAGE,
            )
        raw_snap = client.snapshot()
        spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
        space, resolved_tab_id, pane = resolve_peek_target(
            raw_snap,
            spaces,
            ns.target,
            tab_selector=ns.tab,
            pane_selector=ns.pane,
        )
        if (
            ns.verify_busy
            and pane.agent_kind in {"claude", "agy"}
            and pane.raw_status in {"idle", "done"}
        ):
            pane = verify_panes_agent_busy([pane], client.read_detection)[0]
        if ns.scroll_bottom and ns.source != "transcript":
            _scrolled, _method, scroll_warn = scroll_pane_to_bottom(
                pane.pane_id,
                read_pane=client.read_pane,
                has_agent=pane.agent_kind is not None,
                agent_kind=pane.agent_kind,
                agent_status=pane.effective_status,
                send_keys=agent_send_keys,
                scroll_host_bottom=getattr(client, "scroll_pane_bottom", None),
            )
            if scroll_warn and mode.fmt != "json":
                sys.stderr.write(f"Warning: {scroll_warn}\n")
        text, eff_src, scr_hint, warn_msg = read_pane_with_fallback(
            pane.pane_id,
            read_pane=client.read_pane,
            has_agent=pane.agent_kind is not None,
            source=ns.source,
            lines=ns.lines,
            agent_kind=pane.agent_kind,
            agent_status=pane.effective_status,
            session_id=pane.session_id,
            cwd=pane.cwd,
            read_transcript_lines=lambda kind, sid, *, cwd=None: read_agent_transcript_lines(
                kind, sid, cwd=cwd, env=env
            ),
            strict_transcript=True,
        )
        if warn_msg and mode.fmt != "json":
            sys.stderr.write(f"Warning: {warn_msg}\n")
        return format_peek(
            PeekResult(
                workspace_id=space.workspace_id,
                label=space.label,
                tab_id=resolved_tab_id,
                pane_id=pane.pane_id,
                agent_kind=pane.agent_kind,
                agent_status=pane.effective_status,
                source=ns.source,
                lines=ns.lines,
                text=text,
                effective_source=eff_src if eff_src != ns.source else None,
                scrolled_hint=scr_hint,
            ),
            mode,
        )

    if cmd == "wait":
        return _execute_wait_command(ns, client, env, self_workspace_id, mode)

    if cmd == "ensure":
        if ns.ready_timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--ready-timeout must be positive.",
                "Pass e.g. `--ready-timeout 45`.",
                exit_code=EXIT_USAGE,
            )
        raw_snap = client.snapshot()
        spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
        panes_by_workspace = collect_workspace_panes(raw_snap)
        plan = plan_ensure(
            spaces,
            label=ns.label,
            cwd=ns.cwd,
            launcher_name=ns.launcher,
            on_existing=ns.on_existing,
            force_new=bool(ns.new),
            reuse_target=ns.reuse,
            panes_by_workspace=panes_by_workspace,
            read_detection=client.read_detection,
            existing_agent_names=collect_live_agent_names(raw_snap),
            model=ns.model,
            effort=ns.effort,
            max_session_agents=_resolve_cap(
                ns.max_session_agents,
                env,
                ("HCMD_MAX_SESSION_AGENTS", "HSS_MAX_SESSION_AGENTS"),
                DEFAULT_MAX_SESSION_AGENTS,
            ),
            session_agents=count_session_agents(raw_snap),
        )
        result = execute_ensure(
            plan,
            client=client,
            create_cwd=create_workspace_cwd,
            run_pane=pane_run,
            start_agent=agent_start,
            env=env,
            select_backend=ai_agent_select_backend,
            trust_workspace=_make_trust_callback(bool(ns.auto_trust), mode),
            read_pane=getattr(client, "read_pane", None),
            send_keys=agent_send_keys,
            pane_process_info=getattr(client, "pane_process_info", None),
            self_workspace_id=self_workspace_id,
            dry_run=bool(ns.dry_run),
            ready_timeout=float(ns.ready_timeout),
        )
        return format_ensure(result, mode)

    if cmd == "send":
        if ns.timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--timeout must be positive.",
                "Pass e.g. `--timeout 120`.",
                exit_code=EXIT_USAGE,
            )
        if ns.context and not ns.kickoff:
            raise CliError(
                "INVALID_FLAGS",
                "--context requires --kickoff.",
                (
                    "Add `--kickoff` for initial Space Lead dispatch, "
                    "or omit `--context` for plain follow-ups."
                ),
                exit_code=EXIT_USAGE,
            )
        if ns.auto_action is None and any(
            v is not None
            for v in (
                ns.auto_reason,
                ns.auto_pr,
                ns.auto_policy,
                ns.max_consecutive,
                ns.max_pr_sync,
            )
        ):
            raise CliError(
                "INVALID_FLAGS",
                (
                    "--auto-reason, --auto-pr, --auto-policy, "
                    "--max-consecutive, and --max-pr-sync require --auto-action."
                ),
                "Pass `--auto-action dispatch_followup` (or omit the `--auto-*` flags).",
                exit_code=EXIT_USAGE,
            )
        if ns.auto_action == "dispatch_pr_sync" and not ns.auto_pr:
            raise CliError(
                "MISSING_PR",
                "--auto-pr is required with `--auto-action dispatch_pr_sync`.",
                "Pass `--auto-pr <number>`.",
                exit_code=EXIT_USAGE,
            )
        raw_prompt = _read_prompt_arg(ns.prompt, sys.stdin.isatty())
        raw_snap = client.snapshot()
        spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
        _record_commander_identity(env, spaces=spaces)
        space = resolve_target(spaces, ns.target)
        if space.primary_pane and space.primary_pane.agent_kind in {"claude", "agy"}:
            verified = verify_agent_busy([space], client.read_detection)
            space = verified[0]

        client_socket = getattr(client, "socket_path", None)
        isolated_state = bool(env.get("XDG_STATE_HOME")) or client_socket is not None
        send_state_dir = resolve_state_dir(env) if isolated_state else None
        cmd_record = (
            load_commander_record(resolve_commander_path(send_state_dir))
            if send_state_dir is not None
            else None
        )
        sender_whoami = resolve_whoami(
            raw_snap,
            env,
            commander_record=cmd_record,
            socket_path=client_socket,
        )
        send_audit_path = (
            resolve_send_audit_path(send_state_dir) if send_state_dir is not None else None
        )

        def _write_send_audit(outcome: str, error_code: str | None = None) -> None:
            if send_audit_path is None or ns.dry_run:
                return
            try:
                append_send_audit(
                    send_audit_path,
                    build_send_audit_entry(
                        space=space,
                        prompt=raw_prompt,
                        sender_whoami=sender_whoami,
                        kickoff=bool(ns.kickoff),
                        force=bool(ns.force),
                        auto_action=ns.auto_action,
                        outcome=outcome,
                        error_code=error_code,
                    ),
                )
            except OSError:
                pass

        try:
            validate_send_provenance(
                prompt=raw_prompt,
                kickoff=bool(ns.kickoff),
                force=bool(ns.force),
                require_commander=bool(ns.require_commander),
                sender_whoami=sender_whoami,
            )
        except CliError as exc:
            _write_send_audit("blocked", exc.code)
            raise

        auto_store = None
        auto_state_path = None
        auto_audit_path = None
        if ns.auto_action is not None:
            auto_store, auto_state_path, auto_audit_path, _db = _open_auto_store(env)
            cur_auto = auto_store.load_auto_state()
            budget = evaluate_auto_budget(
                cur_auto,
                workspace_id=space.workspace_id,
                pr_number=ns.auto_pr,
                is_pr_sync=(ns.auto_action == "dispatch_pr_sync"),
                max_consecutive=ns.max_consecutive,
                max_pr_sync=ns.max_pr_sync,
            )
            if not budget.allowed:
                if ns.dry_run:
                    _, _, _, trip_err = apply_auto_record(
                        cur_auto,
                        workspace_id=space.workspace_id,
                        action=ns.auto_action,
                        reason=ns.auto_reason or "auto_dispatch",
                        outcome="blocked",
                        pr_number=ns.auto_pr,
                        policy=ns.auto_policy,
                        enforce=True,
                        max_consecutive=ns.max_consecutive,
                        max_pr_sync=ns.max_pr_sync,
                        state_path=str(auto_state_path),
                        audit_path=str(auto_audit_path),
                    )
                    assert trip_err is not None
                    raise trip_err
                trip_err = auto_store.mutate_auto_state(
                    lambda s: (lambda next_s, audit, _rec, err: (next_s, audit, err))(
                        *apply_auto_record(
                            s,
                            workspace_id=space.workspace_id,
                            action=ns.auto_action,
                            reason=ns.auto_reason or "auto_dispatch",
                            outcome="blocked",
                            pr_number=ns.auto_pr,
                            policy=ns.auto_policy,
                            enforce=True,
                            max_consecutive=ns.max_consecutive,
                            max_pr_sync=ns.max_pr_sync,
                            state_path=str(auto_state_path),
                            audit_path=str(auto_audit_path),
                        )
                    ),
                )
                if trip_err is not None:
                    raise trip_err

        final_prompt = compose_send_prompt(
            raw_prompt,
            space=space,
            kickoff=bool(ns.kickoff),
            commander_workspace_id=self_workspace_id,
            commander_pane_id=sender_whoami.pane_id,
            context_notes=ns.context,
        )
        try:
            result = execute_send(
                space,
                prompt=final_prompt,
                wait=bool(ns.wait),
                timeout=float(ns.timeout),
                force=bool(ns.force),
                dry_run=bool(ns.dry_run),
                prompt_fn=agent_prompt,
                kickoff=bool(ns.kickoff),
                client=client,
                send_keys=agent_send_keys,
                read_pane=getattr(client, "read_pane", None),
            )
        except CliError as exc:
            _write_send_audit("error", exc.code)
            raise
        result = replace(
            result,
            sender_workspace_id=sender_whoami.workspace_id,
            sender_pane_id=sender_whoami.pane_id,
            sender_role=sender_whoami.role,
            sender_is_active_commander=sender_whoami.is_commander_pane,
        )
        _write_send_audit("sent")
        if ns.auto_action is not None and not ns.dry_run:
            assert auto_store is not None
            assert auto_state_path is not None and auto_audit_path is not None
            rec, err = auto_store.mutate_auto_state(
                lambda s: (lambda next_s, audit, rec, err: (next_s, audit, (rec, err)))(
                    *apply_auto_record(
                        s,
                        workspace_id=space.workspace_id,
                        action=ns.auto_action,
                        reason=ns.auto_reason or "auto_dispatch",
                        outcome="sent",
                        pr_number=ns.auto_pr,
                        policy=ns.auto_policy,
                        enforce=True,
                        max_consecutive=ns.max_consecutive,
                        max_pr_sync=ns.max_pr_sync,
                        state_path=str(auto_state_path),
                        audit_path=str(auto_audit_path),
                    )
                ),
            )
            if err is not None:
                raise err
            assert rec is not None
            result = replace(
                result,
                auto_consecutive=rec.consecutive,
                auto_pr_sync_count=rec.pr_sync_count,
            )
        return format_send(result, mode)

    if cmd == "self-context":
        if ns.lines <= 0:
            raise CliError(
                "INVALID_LINES",
                "--lines must be a positive integer.",
                "Pass e.g. `--lines 15`.",
                exit_code=EXIT_USAGE,
            )
        if ns.rotate_ctx is not None and not (1 <= ns.rotate_ctx <= 100):
            raise CliError(
                "INVALID_ROTATE_CTX",
                f"--rotate-ctx must be between 1 and 100, got {ns.rotate_ctx}.",
                f"Pass e.g. `--rotate-ctx {DEFAULT_ROTATE_CTX}`.",
                exit_code=EXIT_USAGE,
            )
        ctx_rotate_tokens = (
            parse_token_threshold(ns.rotate_tokens) if ns.rotate_tokens is not None else None
        )
        raw_snap = client.snapshot()
        caller = resolve_caller_context(raw_snap, env)
        tabs = parse_workspace_tabs(
            raw_snap,
            caller.workspace_id,
            self_tab_id=caller.tab_id,
            self_pane_id=caller.pane_id,
        )
        caller_tab = next(t for t in tabs if t.tab_id == caller.tab_id)
        caller_pane = next(p for p in caller_tab.panes if p.pane_id == caller.pane_id)

        source_used = "visible"
        read = client.read_pane(
            caller.pane_id,
            has_agent=caller_pane.agent_kind is not None,
            source="visible",
            lines=ns.lines,
        )
        parsed_ctx = parse_self_context_statusline(str(read["text"]))
        if not parsed_ctx["parsed"]:
            recent_read = client.read_pane(
                caller.pane_id,
                has_agent=caller_pane.agent_kind is not None,
                source="recent",
                lines=max(ns.lines, 25),
            )
            recent_parsed = parse_self_context_statusline(str(recent_read["text"]))
            if recent_parsed["parsed"]:
                parsed_ctx = recent_parsed
                source_used = "recent"

        streak = record_self_context_parse_result(
            resolve_self_context_health_path(resolve_state_dir(env)),
            caller.pane_id,
            parsed=bool(parsed_ctx["parsed"]),
        )
        warning_msg: str | None = None
        if not parsed_ctx["parsed"] and streak >= DEFAULT_UNPARSED_CTX_WARN_STREAK:
            warning_msg = (
                f"Statusline context could not be parsed for {streak} consecutive checks; "
                "verify agent statusline or rotate manually."
            )

        should_rotate: bool | None = None
        rotate_trigger: str | None = None
        if ns.rotate_ctx is not None or ctx_rotate_tokens is not None:
            should_rotate, rotate_trigger = evaluate_should_rotate(
                parsed_ctx["ctx_percent"] if parsed_ctx["parsed"] else None,
                parsed_ctx["tokens_used"] if parsed_ctx["parsed"] else None,
                rotate_ctx=ns.rotate_ctx,
                rotate_tokens=ctx_rotate_tokens,
            )

        return format_self_context(
            SelfContextResult(
                workspace_id=caller.workspace_id,
                tab_id=caller.tab_id,
                pane_id=caller.pane_id,
                agent_kind=caller_pane.agent_kind,
                source=source_used,
                parsed=bool(parsed_ctx["parsed"]),
                model_display=parsed_ctx["model_display"],
                ctx_percent=parsed_ctx["ctx_percent"],
                tokens_used=parsed_ctx["tokens_used"],
                tokens_limit=parsed_ctx["tokens_limit"],
                tokens_display=parsed_ctx["tokens_display"],
                rate_limits=parsed_ctx["rate_limits"],
                statusline=parsed_ctx["statusline"],
                rotate_ctx=ns.rotate_ctx,
                should_rotate=should_rotate,
                rotate_tokens=ctx_rotate_tokens,
                rotate_trigger=rotate_trigger,
                unparsed_streak=streak if not parsed_ctx["parsed"] else 0,
                warning=warning_msg,
            ),
            mode,
        )

    if cmd == "rotate":
        if ns.ready_timeout <= 0 or ns.verify_timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--ready-timeout and --verify-timeout must be positive.",
                "Pass positive durations such as `--ready-timeout 45 --verify-timeout 10`.",
                exit_code=EXIT_USAGE,
            )
        raw_snap = client.snapshot()
        caller = resolve_caller_context(raw_snap, env)
        tabs = parse_workspace_tabs(
            raw_snap,
            caller.workspace_id,
            self_tab_id=caller.tab_id,
            self_pane_id=caller.pane_id,
        )
        state_dir = resolve_state_dir(env)
        handoff_json_path, handoff_md_path = resolve_handoff_paths(state_dir, caller.workspace_id)
        prev_handoff = load_handoff_state(handoff_json_path)

        def _save_handoff(payload: Mapping[str, object], markdown: str) -> None:
            save_handoff_state(handoff_json_path, handoff_md_path, payload, markdown)

        if ns.ack is not None:
            result = execute_rotate_ack(
                caller=caller,
                tabs=tabs,
                ack_pane_id=ns.ack,
                prev_handoff=prev_handoff,
                handoff_json_path=str(handoff_json_path),
                handoff_md_path=str(handoff_md_path),
                save_handoff=_save_handoff,
                close_pane=pane_close,
                force=bool(ns.force),
                dry_run=bool(ns.dry_run),
            )
            if not ns.dry_run:
                _transfer_commander_on_rotate_ack(
                    raw_snap=raw_snap,
                    caller=caller,
                    tabs=tabs,
                    ack_pane_id=ns.ack.strip(),
                    socket_path=client.socket_path,
                    state_dir=state_dir,
                    env=env,
                )
            return format_rotate(result, mode)

        cmd_cfg = load_commander_config(env)
        prev_launcher = (
            prev_handoff.get("launcher")
            if isinstance(prev_handoff, dict) and isinstance(prev_handoff.get("launcher"), str)
            else None
        )
        raw_rotate_launcher = (
            ns.launcher
            or env.get("HCMD_ROTATE_LAUNCHER")
            or prev_launcher
            or cmd_cfg.rotate_launcher
        )
        rotate_launcher = (
            raw_rotate_launcher.strip()
            if isinstance(raw_rotate_launcher, str) and raw_rotate_launcher.strip()
            else cmd_cfg.rotate_launcher
        )
        inherit_prev_model = ns.launcher is None or rotate_launcher == prev_launcher
        inherit_cfg_model = rotate_launcher == cmd_cfg.rotate_launcher
        raw_rotate_model = (
            ns.model
            or env.get("HCMD_ROTATE_MODEL")
            or (
                prev_handoff.get("model")
                if inherit_prev_model and isinstance(prev_handoff, dict)
                else None
            )
            or (cmd_cfg.rotate_model if inherit_cfg_model else None)
        )
        raw_rotate_effort = (
            ns.effort
            or env.get("HCMD_ROTATE_EFFORT")
            or (
                prev_handoff.get("effort")
                if inherit_prev_model and isinstance(prev_handoff, dict)
                else None
            )
            or (cmd_cfg.rotate_effort if inherit_cfg_model else None)
        )
        rotate_model = (
            raw_rotate_model.strip()
            if isinstance(raw_rotate_model, str) and raw_rotate_model.strip()
            else None
        )
        rotate_effort = (
            raw_rotate_effort.strip()
            if isinstance(raw_rotate_effort, str) and raw_rotate_effort.strip()
            else None
        )
        auto_store, _st_path, _au_path, _db_path = _open_auto_store(env)
        recent_audit = auto_store.read_recent_audit(limit=10)
        auto_state = auto_store.load_auto_state()
        open_decisions = auto_store.list_decisions(status="open", limit=50)
        merged_decisions: list[str] = []
        for dec in open_decisions:
            loc = dec.workspace_id or dec.label
            label_text = f"[#{dec.id} {loc}] {dec.summary}" if loc else f"[#{dec.id}] {dec.summary}"
            if label_text not in merged_decisions:
                merged_decisions.append(label_text)
        for item in ns.decision or ():
            if item not in merged_decisions:
                merged_decisions.append(item)

        rotate_tokens_val = (
            parse_token_threshold(ns.rotate_tokens) if ns.rotate_tokens is not None else None
        )
        plan = plan_rotate(
            caller=caller,
            tabs=tabs,
            launcher_name=rotate_launcher,
            direction=ns.direction,
            rotate_ctx=ns.rotate_ctx,
            cooldown=float(ns.cooldown),
            prev_handoff=prev_handoff,
            cursor_name=ns.cursor,
            auto_config=ns.auto_config,
            pending_decisions=merged_decisions,
            note=ns.note,
            force=bool(ns.force),
            model=rotate_model,
            effort=rotate_effort,
            rotate_tokens=rotate_tokens_val,
            auto_mode=ns.auto_mode,
        )
        rotate_cursor_scope = resolve_cursor_scope(
            client.socket_path, caller.workspace_id, plan.cursor_name
        )
        pending_cursor_exists = has_pending_cursor(
            resolve_pending_cursor_path(state_dir, rotate_cursor_scope)
        )
        result = execute_rotate(
            plan,
            client=client,
            split_pane=pane_split,
            run_pane=pane_run,
            start_agent=agent_start,
            prompt_fn=agent_prompt,
            env=env,
            handoff_json_path=str(handoff_json_path),
            handoff_md_path=str(handoff_md_path),
            save_handoff=_save_handoff,
            recent_audit=recent_audit,
            select_backend=ai_agent_select_backend,
            trust_workspace=_make_trust_callback(bool(ns.auto_trust), mode),
            read_pane=client.read_pane,
            send_keys=agent_send_keys,
            close_pane=pane_close,
            dry_run=bool(ns.dry_run),
            ready_timeout=float(ns.ready_timeout),
            verify_timeout=float(ns.verify_timeout),
            auto_state=auto_state.to_dict(),
            has_pending_cursor=pending_cursor_exists,
        )
        return format_rotate(result, mode)

    if cmd == "tab":
        return _dispatch_tab(ns, client, env, mode)

    if cmd == "pane":
        return _dispatch_pane(ns, client, env, mode)

    if cmd == "focus":
        return _dispatch_focus(ns, client, env, self_workspace_id, mode)

    if cmd == "jump":
        return _dispatch_jump(ns, client, env, self_workspace_id, mode)

    raise CliError(
        "UNKNOWN_COMMAND",
        f"Unsupported command {cmd!r}.",
        "Run `hcmd --help`.",
        exit_code=EXIT_USAGE,
    )


class _DigestRun(NamedTuple):
    """Digest computation shared by `hcmd digest` and `hcmd check` (cursor not yet written)."""

    result: DigestResult
    next_cursor: DigestCursor
    warnings: list[str]
    spaces: list[SpaceSnapshot]
    cursor_scope: str
    cursor_path: Path
    pending_path: Path
    state_dir: Path
    web_ui: tuple[str | None, str, str | None]


def _run_digest(
    client: HerdrSocketClient,
    env: dict[str, str],
    self_workspace_id: str | None,
    *,
    since_last: bool,
    cursor_name: str | None,
    reset_cursor: bool = False,
    include_all: bool = False,
    include_idle: bool = False,
    workspace: str | None = None,
    include_self: bool = False,
    verify_busy: bool = True,
    peek_lines: int = 20,
    peek_source: str = "recent-unwrapped",
    compact: bool = True,
    max_peek_chars: int | None = None,
    wait_subtabs_done: bool = False,
) -> _DigestRun:
    cursor_scope = resolve_cursor_scope(client.socket_path, self_workspace_id, cursor_name)
    state_dir = resolve_state_dir(env)
    cursor_path = resolve_cursor_path(state_dir, cursor_scope)
    pending_path = resolve_pending_cursor_path(state_dir, cursor_scope)
    if reset_cursor:
        delete_digest_cursor(cursor_path)

    prev_cursor = None
    warnings: list[str] = []
    if since_last:
        prev_cursor, cursor_warn = load_digest_cursor(cursor_path)
        if cursor_warn:
            warnings.append(cursor_warn)

    spaces = parse_snapshot(client.snapshot(), self_workspace_id=self_workspace_id)
    _record_commander_identity(env, spaces=spaces)
    if verify_busy:
        spaces = verify_agent_busy(spaces, client.read_detection)
    filtered = filter_spaces(
        spaces,
        workers_only=not include_self,
        workspace=workspace,
        sort="attention",
    )
    web_ui = _resolve_web_ui(env)
    web_base, web_view, web_machine = web_ui
    result, next_cursor, digest_warnings = execute_digest_with_cursor(
        filtered,
        read_pane=client.read_pane,
        include_all=include_all,
        include_idle=include_idle,
        workspace=workspace,
        peek_lines=peek_lines,
        peek_source=peek_source,
        compact=compact,
        max_peek_chars=max_peek_chars,
        since_last=since_last,
        prev_cursor=prev_cursor,
        cursor_scope=cursor_scope,
        wait_subtabs_done=wait_subtabs_done,
        web_ui_base_url=web_base,
        web_ui_view=web_view,
        web_ui_machine=web_machine,
        read_transcript_lines=_transcript_reader(env),
    )
    warnings.extend(digest_warnings)
    return _DigestRun(
        result=result,
        next_cursor=next_cursor,
        warnings=warnings,
        spaces=list(filtered),
        cursor_scope=cursor_scope,
        cursor_path=cursor_path,
        pending_path=pending_path,
        state_dir=state_dir,
        web_ui=web_ui,
    )


def _transcript_reader(env: dict[str, str]):
    return lambda kind, sid, *, cwd=None: read_agent_transcript_lines(kind, sid, cwd=cwd, env=env)


def _digest_jump_targets(run: _DigestRun, result: DigestResult) -> tuple[JumpTarget, ...]:
    web_base, web_view, web_machine = run.web_ui
    return build_jump_targets_from_digest(
        result,
        run.spaces,
        web_ui_base_url=web_base,
        web_ui_view=web_view,
        web_ui_machine=web_machine,
    )


def _save_digest_jump_targets(
    client: HerdrSocketClient,
    run: _DigestRun,
    result: DigestResult,
    targets: tuple[JumpTarget, ...] | None = None,
) -> None:
    jump_targets = targets if targets is not None else _digest_jump_targets(run, result)
    if not jump_targets:
        return
    jump_path = resolve_jump_state_path(run.state_dir, client.socket_path)
    try:
        prev_jump = load_jump_state(jump_path)
        save_jump_state(
            jump_path,
            replace(prev_jump, updated_at=time.time(), targets=jump_targets),
        )
    except OSError:
        pass


def _load_live_auto_decisions(
    env: dict[str, str],
    state_dir: Path,
    spaces: Sequence[SpaceSnapshot],
) -> tuple[DecisionRecord, ...]:
    """Read open auto.db decisions for live workspaces only (never creates auto.db)."""
    if not resolve_auto_db_path(state_dir).exists():
        return ()
    store, *_ = _open_auto_store(env)
    decisions = store.list_decisions(status="open", limit=200)
    return filter_live_auto_decisions(decisions, {s.workspace_id for s in spaces})


def _persist_check_brief(
    env: dict[str, str],
    state_dir: Path,
    result: CheckResult,
    warnings: list[str],
) -> None:
    """Best-effort: store the brief in auto.db for the `hcmd auto` website (never creates it)."""
    if not resolve_auto_db_path(state_dir).exists():
        return
    try:
        store, *_ = _open_auto_store(env)
        outcome = store.apply_check_triage(plan_check_triage(result.items))
        store.set_last_check_meta(
            time.time(),
            overview=result.overview,
            section_counts={name: len(result.section_items(name)) for name in CHECK_SECTIONS},
            status=result.status,
        )
    except (sqlite3.Error, OSError, CliError) as exc:
        warnings.append(f"check: brief not saved to auto.db: {exc}")
        return
    unknown = outcome["unknown_workspaces"]
    if unknown:
        warnings.append(
            "check: no auto.db binding yet for "
            + ", ".join(unknown)
            + " (start `hcmd auto` so the website can show them)"
        )


def _emit_check(result: CheckResult, mode: OutputMode, warnings: Sequence[str]) -> str:
    if mode.fmt != "json":
        for warn in warnings:
            sys.stderr.write(f"Warning: {warn}\n")
    return format_check(result, mode, warnings=warnings)


def _run_check(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: dict[str, str],
    self_workspace_id: str | None,
    mode: OutputMode,
    *,
    llm_runner: Callable[..., dict[str, Any]] = invoke_llm_decider,
) -> str:
    """`hcmd check`: zero-token pre-filter, deep peeks, toolless 1-shot LLM, 2-phase cursor."""
    if ns.timeout is not None and ns.timeout <= 0:
        raise CliError(
            "INVALID_TIMEOUT",
            "--timeout must be a positive integer.",
            "Pass e.g. `--timeout 120`.",
            exit_code=EXIT_USAGE,
        )
    spec, model, effort, timeout, _source = resolve_check_selection(
        load_commander_config(env),
        cli_launcher=ns.launcher,
        cli_model=ns.model,
        cli_effort=ns.effort,
        cli_timeout=ns.timeout,
        env=env,
        executable_resolver=lambda exe: resolve_executable(exe, env),
    )
    run = _run_digest(
        client,
        env,
        self_workspace_id,
        since_last=True,
        cursor_name=ns.cursor,
        include_all=bool(ns.all),
        include_idle=bool(ns.include_idle),
        workspace=ns.workspace,
        verify_busy=bool(ns.verify_busy),
        peek_lines=20,
        compact=True,
    )
    result = run.result
    warnings = list(run.warnings)
    advance = not ns.no_advance and not ns.dry_run
    auto_decisions = (
        _load_live_auto_decisions(env, run.state_dir, run.spaces) if ns.with_auto_decisions else ()
    )
    active, idle = count_active_idle(result.counts, result.total_workspaces)
    base = CheckResult(
        status="no_change",
        llm_called=False,
        active_count=active,
        idle_count=idle,
        total_workspaces=result.total_workspaces,
        counts=dict(result.counts),
        cursor_scope=run.cursor_scope,
        cursor_action="committed" if advance else "not_advanced",
        closed_workspaces=result.closed_workspaces,
        auto_decision_count=len(auto_decisions),
    )

    if should_skip_llm(result, auto_decisions):
        if advance:
            save_digest_cursor(run.cursor_path, run.next_cursor)
            _persist_check_brief(env, run.state_dir, base, warnings)
        return _emit_check(base, mode, warnings)

    targets = _digest_jump_targets(run, result)
    if advance:
        _save_digest_jump_targets(client, run, result, targets)
    requests = plan_check_enrichment(result, targets)
    enriched, enrich_warnings = execute_check_enrichment(
        requests,
        read_pane=client.read_pane,
        read_transcript_lines=_transcript_reader(env),
    )
    warnings.extend(enrich_warnings)
    check_input = build_check_input(
        result, targets, enriched=enriched, auto_decisions=auto_decisions
    )
    try:
        custom_policy, _policy_path = load_custom_decider_policy(env)
    except CliError as exc:
        custom_policy = None
        warnings.append(f"check: custom triage policy ignored: {exc.message}")
    prompt = build_check_prompt(check_input, custom_policy=custom_policy)
    web_base, web_view, web_machine = run.web_ui
    space_links = {
        s.workspace_id: (s.label, s.web_url)
        for s in attach_space_web_urls(
            run.spaces,
            web_ui_base_url=web_base,
            web_ui_view=web_view,
            web_ui_machine=web_machine,
        )
    }
    workdir, schema_path, schema_json = prepare_check_workdir(
        run.state_dir, CHECK_BRIEF_JSON_SCHEMA
    )
    save_check_input(
        workdir,
        {"launcher": spec.name, "model": model, "prompt_chars": len(prompt), "input": check_input},
    )
    base = replace(
        base,
        launcher=spec.name,
        model=model,
        effort=effort,
        enriched_panes=tuple(req.pane_id for req in requests if req.pane_id in enriched),
        prompt_chars=len(prompt),
    )

    if ns.dry_run:
        items, _overview, item_warnings = assemble_check_items(
            None, targets, auto_decisions=auto_decisions, space_links=space_links
        )
        warnings.extend(item_warnings)
        dry = replace(base, status="dry_run", items=items, llm_input=check_input)
        return _emit_check(dry, mode, warnings)

    if advance:
        save_pending_cursor(run.cursor_path, run.pending_path, run.next_cursor)
    try:
        envelope = llm_runner(
            spec=spec,
            prompt=prompt,
            schema_path=schema_path,
            schema_json=schema_json,
            model=model,
            effort=effort,
            cwd=workdir,
            timeout_seconds=timeout,
            env=env,
        )
        body, usage = parse_check_response(envelope, launcher_name=spec.name)
    except CliError as exc:
        if advance:
            discard_pending_cursor(run.cursor_path, run.pending_path)
        raise CliError(
            exc.code,
            f"{exc.message} (digest cursor not advanced)",
            (
                f"{exc.fix} The delta is kept for the next `hcmd check`; for a raw view run "
                "`hcmd digest --since-last --compact --no-advance --json`."
            ),
            exit_code=exc.exit_code,
            transient=exc.transient,
            details=exc.details,
        ) from exc
    except BaseException:
        if advance:
            discard_pending_cursor(run.cursor_path, run.pending_path)
        raise
    if advance:
        commit_pending_cursor(run.cursor_path, run.pending_path)

    items, overview, item_warnings = assemble_check_items(
        body, targets, auto_decisions=auto_decisions, space_links=space_links
    )
    warnings.extend(item_warnings)
    brief = replace(
        base, status="brief", llm_called=True, items=items, overview=overview, usage=usage
    )
    _persist_check_brief(env, run.state_dir, brief, warnings)
    return _emit_check(brief, mode, warnings)


def _resolve_web_ui(env: Mapping[str, str]) -> tuple[str | None, str, str | None]:
    cfg = load_commander_config(env)
    return resolve_web_ui_settings(cfg, env)


def _current_pane_from_snapshot_and_env(
    raw_snap: Mapping[str, Any],
    env: Mapping[str, str],
) -> str | None:
    active = env.get("HERDR_ACTIVE_PANE_ID", "").strip()
    if active:
        return active
    focused = raw_snap.get("focused_pane_id")
    if isinstance(focused, str) and focused.strip():
        return focused.strip()
    pane = env.get("HERDR_PANE_ID", "").strip()
    return pane or None


def _apply_focus(
    *,
    client: HerdrSocketClient,
    jump_path: Path,
    jump_state: JumpState,
    current_pane_id: str | None,
    ws_id: str,
    label: str,
    tab_id: str | None,
    tab_label: str | None,
    pane_id: str,
    resolved_from: str,
    web_base: str | None,
    web_view: str,
    web_machine: str | None,
    dry_run: bool,
) -> FocusResult:
    web_url = build_web_ui_url(
        web_base,
        workspace_id=ws_id,
        label=label,
        pane_id=pane_id,
        view=web_view,
        machine=web_machine,
    )
    next_previous = (
        current_pane_id
        if current_pane_id and current_pane_id != pane_id
        else jump_state.previous_pane_id
    )
    if not dry_run:
        client.focus_pane(pane_id)
        save_jump_state(
            jump_path,
            replace(
                jump_state,
                updated_at=time.time(),
                last_pane_id=pane_id,
                previous_pane_id=next_previous,
            ),
        )
    return FocusResult(
        workspace_id=ws_id,
        label=label,
        tab_id=tab_id,
        tab_label=tab_label,
        pane_id=pane_id,
        previous_pane_id=next_previous,
        web_url=web_url,
        dry_run=dry_run,
        resolved_from=resolved_from,
    )


def _execute_focus_action(
    *,
    target: str | None,
    back: bool,
    tab_selector: str | None,
    pane_selector: str | None,
    dry_run: bool,
    client: HerdrSocketClient,
    env: Mapping[str, str],
    self_workspace_id: str | None,
) -> FocusResult:
    web_base, web_view, web_machine = _resolve_web_ui(env)
    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
    current_pane_id = _current_pane_from_snapshot_and_env(raw_snap, env)
    state_dir = resolve_state_dir(env)
    jump_path = resolve_jump_state_path(state_dir, client.socket_path)
    jump_state = load_jump_state(jump_path)

    if back:
        cmd_record = load_commander_record(resolve_commander_path(state_dir))
        ws_id, label, tab_id, tab_label, pane_id, resolved_from = resolve_back_target(
            raw_snap,
            spaces,
            jump_state=jump_state,
            current_pane_id=current_pane_id,
            commander_record=cmd_record,
        )
    else:
        assert target is not None
        live_targets = filter_live_jump_targets(
            jump_state.targets,
            raw_snap,
            spaces,
            web_ui_base_url=web_base,
            web_ui_view=web_view,
            web_ui_machine=web_machine,
        )
        ws_id, label, tab_id, tab_label, pane_id, resolved_from = resolve_focus_target(
            raw_snap,
            spaces,
            target,
            tab_selector=tab_selector,
            pane_selector=pane_selector,
            jump_targets=live_targets,
        )

    return _apply_focus(
        client=client,
        jump_path=jump_path,
        jump_state=jump_state,
        current_pane_id=current_pane_id,
        ws_id=ws_id,
        label=label,
        tab_id=tab_id,
        tab_label=tab_label,
        pane_id=pane_id,
        resolved_from=resolved_from,
        web_base=web_base,
        web_view=web_view,
        web_machine=web_machine,
        dry_run=dry_run,
    )


def _dispatch_focus(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: Mapping[str, str],
    self_workspace_id: str | None,
    mode: OutputMode,
) -> str:
    if ns.back and ns.target is not None:
        raise CliError(
            "INVALID_FLAGS",
            "Do not pass a positional target with --back.",
            "Run `hcmd focus --back` alone.",
            exit_code=EXIT_USAGE,
        )
    if ns.back and (ns.tab is not None or ns.pane is not None):
        raise CliError(
            "INVALID_FLAGS",
            "--tab and --pane cannot be combined with --back.",
            "Remove --tab/--pane when using --back.",
            exit_code=EXIT_USAGE,
        )
    if not ns.back and ns.target is None:
        raise CliError(
            "MISSING_TARGET",
            "Specify a target jump number, pane ID, or workspace (or pass --back).",
            "Run `hcmd focus <target>` or `hcmd focus --back`.",
            exit_code=EXIT_USAGE,
        )
    result = _execute_focus_action(
        target=ns.target,
        back=bool(ns.back),
        tab_selector=ns.tab,
        pane_selector=ns.pane,
        dry_run=bool(ns.dry_run),
        client=client,
        env=env,
        self_workspace_id=self_workspace_id,
    )
    return format_focus(result, mode)


def _dispatch_jump(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: Mapping[str, str],
    self_workspace_id: str | None,
    mode: OutputMode,
) -> str:
    if ns.popup and (ns.list or ns.back or ns.target is not None):
        raise CliError(
            "INVALID_FLAGS",
            "--popup cannot be combined with --list, --back, or a positional target.",
            "Run `hcmd jump --popup [--all]` alone.",
            exit_code=EXIT_USAGE,
        )
    if ns.back and (ns.list or ns.target is not None):
        raise CliError(
            "INVALID_FLAGS",
            "--back cannot be combined with --list or a positional target.",
            "Run `hcmd jump --back` alone.",
            exit_code=EXIT_USAGE,
        )
    if ns.list and (ns.target is not None or ns.dry_run):
        raise CliError(
            "INVALID_FLAGS",
            "--list cannot be combined with a positional target or --dry-run.",
            "Run `hcmd jump --list [--all]` alone.",
            exit_code=EXIT_USAGE,
        )

    if ns.popup:
        return _run_jump_popup(
            client=client,
            env=env,
            self_workspace_id=self_workspace_id,
            start_all=bool(ns.all),
            dry_run=bool(ns.dry_run),
            mode=mode,
        )

    if ns.back or ns.target is not None:
        result = _execute_focus_action(
            target=ns.target,
            back=bool(ns.back),
            tab_selector=None,
            pane_selector=None,
            dry_run=bool(ns.dry_run),
            client=client,
            env=env,
            self_workspace_id=self_workspace_id,
        )
        return format_focus(result, mode)

    web_base, web_view, web_machine = _resolve_web_ui(env)
    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
    current_pane_id = _current_pane_from_snapshot_and_env(raw_snap, env)
    state_dir = resolve_state_dir(env)
    jump_state = load_jump_state(resolve_jump_state_path(state_dir, client.socket_path))

    recent_targets = filter_live_jump_targets(
        jump_state.targets,
        raw_snap,
        spaces,
        web_ui_base_url=web_base,
        web_ui_view=web_view,
        web_ui_machine=web_machine,
    )
    if ns.all or not recent_targets:
        source = "all_workspaces"
        targets = build_jump_targets_from_spaces(
            filter_spaces(spaces, workers_only=False, sort="attention"),
            exclude_pane_id=current_pane_id,
            web_ui_base_url=web_base,
            web_ui_view=web_view,
            web_ui_machine=web_machine,
        )
    else:
        source = "recent_digest"
        targets = recent_targets

    return format_jump_list(
        JumpListResult(
            source=source,
            previous_pane_id=jump_state.previous_pane_id,
            targets=targets,
        ),
        mode,
    )


def _read_popup_key(fd: int) -> str:
    raw = os.read(fd, 1)
    if not raw:
        return "quit"
    if raw in (b"q", b"\x03"):
        return "quit"
    if raw in (b"\r", b"\n"):
        return "enter"
    if raw == b"\x1b":
        ready, _, _ = select.select([fd], [], [], 0.03)
        if not ready:
            return "quit"
        nxt = os.read(fd, 1)
        if nxt == b"[" and select.select([fd], [], [], 0.03)[0]:
            code = os.read(fd, 1)
            if code == b"A":
                return "up"
            if code == b"B":
                return "down"
        return "noop"
    ch = raw.decode("utf-8", errors="ignore")
    if "1" <= ch <= "9":
        return f"num:{ch}"
    if ch in {"j", "k", "a", "b"}:
        return ch
    return "noop"


def _render_popup_frame(
    targets: Sequence[JumpTarget],
    *,
    show_all: bool,
    cursor_idx: int,
    previous_pane_id: str | None,
    status_msg: str,
) -> None:
    term_size = shutil.get_terminal_size((80, 24))
    width = max(20, term_size.columns - 1)
    max_rows = max(3, term_size.lines - 5)
    mode_label = "all workspaces" if show_all else "recent digest"
    lines: list[str] = [
        f"hcmd jump — {mode_label} ({len(targets)})",
    ]
    if not targets:
        lines.append("  (no targets; press 'a' to toggle all/recent, 'b' for back)")
    else:
        window_start = 0
        if cursor_idx >= max_rows:
            window_start = cursor_idx - max_rows + 1
        visible = targets[window_start : window_start + max_rows]
        for offset, t in enumerate(visible):
            idx = window_start + offset
            pointer = ">" if idx == cursor_idx else " "
            num_tag = f"[{t.index}]" if t.index <= 9 else f" {t.index:2d}"
            tab_suffix = f" / {t.tab_label}" if not t.is_primary and t.tab_label else ""
            reason = f" ({t.change_reason})" if t.change_reason else ""
            agent = t.agent_kind or "shell"
            row = (
                f"{pointer} {num_tag} {t.attention:<7} {t.pane_id:<8} "
                f"{agent:<6} {t.label}{tab_suffix}{reason}"
            )
            lines.append(row)

    if status_msg:
        lines.append(f"! {status_msg}")
    elif previous_pane_id:
        lines.append(f"prev: {previous_pane_id}")
    lines.append("1-9: jump  j/k+Enter: select  b: back  a: all/recent  q/Esc: close")

    sys.stdout.write("\x1b[2J\x1b[H")
    for idx, line in enumerate(lines):
        sep = "\r\n" if idx < len(lines) - 1 else ""
        sys.stdout.write(fit_terminal_width(line, width) + sep)
    sys.stdout.flush()


def _run_jump_popup(
    *,
    client: HerdrSocketClient,
    env: Mapping[str, str],
    self_workspace_id: str | None,
    start_all: bool,
    dry_run: bool,
    mode: OutputMode,
) -> str:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise CliError(
            "NOT_A_TTY",
            "hcmd jump --popup requires an interactive TTY.",
            "Run inside a Herdr popup or use `hcmd jump --list` / `hcmd focus <target>`.",
            exit_code=EXIT_USAGE,
        )

    web_base, web_view, web_machine = _resolve_web_ui(env)
    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=self_workspace_id)
    current_pane_id = _current_pane_from_snapshot_and_env(raw_snap, env)
    state_dir = resolve_state_dir(env)
    jump_path = resolve_jump_state_path(state_dir, client.socket_path)
    jump_state = load_jump_state(jump_path)
    cmd_record = load_commander_record(resolve_commander_path(state_dir))

    recent_targets = filter_live_jump_targets(
        jump_state.targets,
        raw_snap,
        spaces,
        web_ui_base_url=web_base,
        web_ui_view=web_view,
        web_ui_machine=web_machine,
    )
    all_targets = build_jump_targets_from_spaces(
        filter_spaces(spaces, workers_only=False, sort="attention"),
        exclude_pane_id=current_pane_id,
        web_ui_base_url=web_base,
        web_ui_view=web_view,
        web_ui_machine=web_machine,
    )

    show_all = start_all or not recent_targets
    cursor_idx = 0
    status_msg = ""
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    chosen_result: FocusResult | None = None
    try:
        tty.setcbreak(fd)
        while True:
            active_targets = all_targets if show_all else recent_targets
            if active_targets:
                cursor_idx = max(0, min(cursor_idx, len(active_targets) - 1))
            else:
                cursor_idx = 0
            _render_popup_frame(
                active_targets,
                show_all=show_all,
                cursor_idx=cursor_idx,
                previous_pane_id=jump_state.previous_pane_id,
                status_msg=status_msg,
            )
            action = _read_popup_key(fd)
            status_msg = ""
            if action == "quit":
                return ""
            if action in {"down", "j"} and active_targets:
                cursor_idx = (cursor_idx + 1) % len(active_targets)
            elif action in {"up", "k"} and active_targets:
                cursor_idx = (cursor_idx - 1) % len(active_targets)
            elif action == "a":
                show_all = not show_all
                cursor_idx = 0
            elif action == "b":
                try:
                    ws_id, label, tab_id, tab_label, pane_id, resolved_from = resolve_back_target(
                        raw_snap,
                        spaces,
                        jump_state=jump_state,
                        current_pane_id=current_pane_id,
                        commander_record=cmd_record,
                    )
                    chosen_result = _apply_focus(
                        client=client,
                        jump_path=jump_path,
                        jump_state=jump_state,
                        current_pane_id=current_pane_id,
                        ws_id=ws_id,
                        label=label,
                        tab_id=tab_id,
                        tab_label=tab_label,
                        pane_id=pane_id,
                        resolved_from=resolved_from,
                        web_base=web_base,
                        web_view=web_view,
                        web_machine=web_machine,
                        dry_run=dry_run,
                    )
                    break
                except CliError as exc:
                    status_msg = exc.message
            elif action == "enter" and active_targets:
                picked = active_targets[cursor_idx]
                chosen_result = _apply_focus(
                    client=client,
                    jump_path=jump_path,
                    jump_state=jump_state,
                    current_pane_id=current_pane_id,
                    ws_id=picked.workspace_id,
                    label=picked.label,
                    tab_id=picked.tab_id,
                    tab_label=picked.tab_label,
                    pane_id=picked.pane_id,
                    resolved_from="popup",
                    web_base=web_base,
                    web_view=web_view,
                    web_machine=web_machine,
                    dry_run=dry_run,
                )
                break
            elif action.startswith("num:"):
                idx = int(action.split(":", 1)[1]) - 1
                if 0 <= idx < len(active_targets):
                    picked = active_targets[idx]
                    chosen_result = _apply_focus(
                        client=client,
                        jump_path=jump_path,
                        jump_state=jump_state,
                        current_pane_id=current_pane_id,
                        ws_id=picked.workspace_id,
                        label=picked.label,
                        tab_id=picked.tab_id,
                        tab_label=picked.tab_label,
                        pane_id=picked.pane_id,
                        resolved_from="popup",
                        web_base=web_base,
                        web_view=web_view,
                        web_machine=web_machine,
                        dry_run=dry_run,
                    )
                    break
                status_msg = f"No target [{idx + 1}]"
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, original)

    if chosen_result is not None and mode.fmt == "json":
        return format_focus(chosen_result, mode)
    return ""


def _execute_wait_command(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: dict[str, str],
    self_workspace_id: str | None,
    mode: OutputMode,
) -> str:
    if ns.timeout <= 0:
        raise CliError(
            "INVALID_TIMEOUT",
            "--timeout must be positive.",
            "Pass e.g. `--timeout 300`.",
            exit_code=EXIT_USAGE,
        )
    if ns.no_advance and not ns.since_last:
        raise CliError(
            "INVALID_FLAGS",
            "--no-advance requires --since-last.",
            "Add `--since-last` or remove `--no-advance`.",
            exit_code=EXIT_USAGE,
        )
    if ns.stage_cursor and not ns.since_last:
        raise CliError(
            "INVALID_FLAGS",
            "--stage-cursor requires --since-last.",
            "Add `--since-last` or remove `--stage-cursor`.",
            exit_code=EXIT_USAGE,
        )
    if ns.stage_cursor and ns.no_advance:
        raise CliError(
            "INVALID_FLAGS",
            "--stage-cursor cannot be combined with --no-advance.",
            "Use either `--stage-cursor` or `--no-advance`.",
            exit_code=EXIT_USAGE,
        )
    if ns.commit_pending and not ns.since_last:
        raise CliError(
            "INVALID_FLAGS",
            "--commit-pending requires --since-last.",
            "Add `--since-last` or remove `--commit-pending`.",
            exit_code=EXIT_USAGE,
        )
    if ns.commit_pending and ns.no_advance:
        raise CliError(
            "INVALID_FLAGS",
            "--commit-pending cannot be combined with --no-advance.",
            "Remove `--no-advance` when using `--commit-pending`.",
            exit_code=EXIT_USAGE,
        )
    if ns.transitions_only and not ns.since_last:
        raise CliError(
            "INVALID_FLAGS",
            "--transitions-only requires --since-last.",
            "Add `--since-last` or remove `--transitions-only`.",
            exit_code=EXIT_USAGE,
        )
    if ns.wait_subtabs_done and not ns.since_last:
        raise CliError(
            "INVALID_FLAGS",
            "--wait-subtabs-done requires --since-last.",
            "Add `--since-last` or remove `--wait-subtabs-done`.",
            exit_code=EXIT_USAGE,
        )
    if ns.wake_policy != "all" and not ns.since_last:
        raise CliError(
            "INVALID_FLAGS",
            f"--wake-policy {ns.wake_policy} requires --since-last.",
            "Add `--since-last` or omit `--wake-policy`.",
            exit_code=EXIT_USAGE,
        )
    if ns.settle_window < 0:
        raise CliError(
            "INVALID_TIMEOUT",
            "--settle-window cannot be negative.",
            "Pass 0 or a positive duration in seconds (e.g. `--settle-window 5`).",
            exit_code=EXIT_USAGE,
        )
    if ns.rotate_ctx is not None and not (1 <= ns.rotate_ctx <= 100):
        raise CliError(
            "INVALID_ROTATE_CTX",
            f"--rotate-ctx must be between 1 and 100, got {ns.rotate_ctx}.",
            f"Pass e.g. `--rotate-ctx {DEFAULT_ROTATE_CTX}`.",
            exit_code=EXIT_USAGE,
        )
    if ns.rotate_hard_ctx is not None and not (1 <= ns.rotate_hard_ctx <= 100):
        raise CliError(
            "INVALID_ROTATE_CTX",
            f"--rotate-hard-ctx must be between 1 and 100, got {ns.rotate_hard_ctx}.",
            "Pass e.g. `--rotate-hard-ctx 35`.",
            exit_code=EXIT_USAGE,
        )
    if (
        ns.rotate_ctx is not None
        and ns.rotate_hard_ctx is not None
        and ns.rotate_hard_ctx < ns.rotate_ctx
    ):
        raise CliError(
            "INVALID_ROTATE_CTX",
            (
                f"--rotate-hard-ctx ({ns.rotate_hard_ctx}) cannot be lower than "
                f"--rotate-ctx ({ns.rotate_ctx})."
            ),
            "Pass e.g. `--rotate-ctx 20 --rotate-hard-ctx 35`.",
            exit_code=EXIT_USAGE,
        )
    wait_rotate_tokens = (
        parse_token_threshold(ns.rotate_tokens) if ns.rotate_tokens is not None else None
    )
    if ns.rotate_hard_ctx is not None:
        hard_check_ctx = (
            int(ns.rotate_ctx) if ns.rotate_ctx is not None else int(ns.rotate_hard_ctx)
        )
        pre_ctx = _collect_compact_self_context(
            client,
            env,
            rotate_ctx=hard_check_ctx,
            rotate_tokens=wait_rotate_tokens,
            state_dir=None,
        )
        if (
            pre_ctx.get("parsed")
            and pre_ctx.get("ctx_percent") is not None
            and int(pre_ctx["ctx_percent"]) >= int(ns.rotate_hard_ctx)
        ):
            raise CliError(
                "ROTATE_REQUIRED",
                (
                    f"Caller context is {pre_ctx['ctx_percent']}% "
                    f"(>= hard ceiling {ns.rotate_hard_ctx}%); refusing to start wait."
                ),
                "Run `hcmd rotate --json` before re-arming `hcmd wait`.",
                details={"self_context": pre_ctx},
            )
    peek_lines = ns.peek_lines if ns.peek_lines is not None else (20 if ns.compact else 40)
    if peek_lines < 0:
        raise CliError(
            "INVALID_LINES",
            "--peek-lines must be 0 or a positive integer.",
            "Pass e.g. `--peek-lines 20` or `--peek-lines 0`.",
            exit_code=EXIT_USAGE,
        )
    if ns.max_peek_chars is not None and ns.max_peek_chars <= 0:
        raise CliError(
            "INVALID_MAX_PEEK_CHARS",
            "--max-peek-chars must be a positive integer.",
            "Pass e.g. `--max-peek-chars 1500`.",
            exit_code=EXIT_USAGE,
        )

    until = _parse_until(ns.until)
    cursor_scope = resolve_cursor_scope(client.socket_path, self_workspace_id, ns.cursor)
    state_dir = resolve_state_dir(env)
    cursor_path = resolve_cursor_path(state_dir, cursor_scope)
    pending_path = resolve_pending_cursor_path(state_dir, cursor_scope)
    if ns.commit_pending:
        commit_pending_cursor(cursor_path, pending_path)
    prev_cursor = None
    if ns.since_last:
        prev_cursor, cursor_warn = load_digest_cursor(cursor_path)
        if cursor_warn and mode.fmt != "json":
            sys.stderr.write(f"Warning: {cursor_warn}\n")

    _record_commander_identity(env)

    result, next_cursor, wait_warnings = execute_wait_with_cursor(
        client=client,
        until=until,
        workspace=ns.workspace,
        workers_only=not bool(ns.all_workspaces),
        timeout=float(ns.timeout),
        verify_busy=bool(ns.verify_busy),
        self_workspace_id=self_workspace_id,
        since_last=bool(ns.since_last),
        prev_cursor=prev_cursor,
        cursor_scope=cursor_scope,
        changes_only=bool(ns.changes_only),
        include_subtabs=bool(ns.include_subtabs),
        stop_when_idle=bool(ns.stop_when_idle),
        allow_timeout=bool(ns.allow_timeout),
        emit_digest=bool(ns.emit_digest),
        compact=bool(ns.compact),
        peek_lines=peek_lines,
        peek_source=ns.source,
        max_peek_chars=ns.max_peek_chars,
        read_pane=getattr(client, "read_pane", None),
        transitions_only=bool(ns.transitions_only),
        settle_window=float(ns.settle_window),
        wait_subtabs_done=bool(ns.wait_subtabs_done),
        wake_policy=ns.wake_policy,
        read_transcript_lines=lambda kind, sid, *, cwd=None: read_agent_transcript_lines(
            kind, sid, cwd=cwd, env=env
        ),
    )
    if ns.since_last and not ns.no_advance and next_cursor is not None:
        if ns.stage_cursor:
            save_pending_cursor(cursor_path, pending_path, next_cursor)
            result = replace(result, cursor_staged=True)
        else:
            save_digest_cursor(cursor_path, next_cursor)
    if (
        ns.rotate_ctx is not None
        or wait_rotate_tokens is not None
        or ns.rotate_hard_ctx is not None
    ):
        compact_ctx = _collect_compact_self_context(
            client,
            env,
            rotate_ctx=int(ns.rotate_ctx) if ns.rotate_ctx is not None else None,
            rotate_tokens=wait_rotate_tokens,
            state_dir=state_dir,
        )
        if isinstance(compact_ctx.get("warning"), str):
            wait_warnings.append(str(compact_ctx["warning"]))
        result = replace(result, self_context=compact_ctx)
    if mode.fmt != "json":
        for warn in wait_warnings:
            sys.stderr.write(f"Warning: {warn}\n")
    return format_wait(result, mode)


def _collect_compact_self_context(
    client: HerdrSocketClient,
    env: Mapping[str, str],
    *,
    rotate_ctx: int | None,
    rotate_tokens: int | None = None,
    state_dir: Path | None = None,
) -> dict[str, object]:
    """Read compact self-context telemetry for `wait --rotate-ctx`, degrading safely."""
    fallback: dict[str, object] = {
        "parsed": False,
        "ctx_percent": None,
        "should_rotate": False,
    }
    if rotate_ctx is not None:
        fallback["rotate_ctx"] = rotate_ctx
    if rotate_tokens is not None:
        fallback["rotate_tokens"] = rotate_tokens
    try:
        raw_snap = client.snapshot()
        caller = resolve_caller_context(raw_snap, env)
        tabs = parse_workspace_tabs(
            raw_snap,
            caller.workspace_id,
            self_tab_id=caller.tab_id,
            self_pane_id=caller.pane_id,
        )
        caller_tab = next(t for t in tabs if t.tab_id == caller.tab_id)
        caller_pane = next(p for p in caller_tab.panes if p.pane_id == caller.pane_id)
        read = client.read_pane(
            caller.pane_id,
            has_agent=caller_pane.agent_kind is not None,
            source="visible",
            lines=15,
        )
        parsed = parse_self_context_statusline(str(read["text"]))
        if not parsed["parsed"]:
            recent_read = client.read_pane(
                caller.pane_id,
                has_agent=caller_pane.agent_kind is not None,
                source="recent",
                lines=25,
            )
            recent_parsed = parse_self_context_statusline(str(recent_read["text"]))
            if recent_parsed["parsed"]:
                parsed = recent_parsed
        streak = 0
        if state_dir is not None:
            streak = record_self_context_parse_result(
                resolve_self_context_health_path(state_dir),
                caller.pane_id,
                parsed=bool(parsed["parsed"]),
            )
        if not parsed["parsed"]:
            if streak >= DEFAULT_UNPARSED_CTX_WARN_STREAK:
                fallback["unparsed_streak"] = streak
                fallback["warning"] = (
                    f"Statusline context could not be parsed for {streak} consecutive checks; "
                    "verify agent statusline or rotate manually."
                )
            return fallback
        ctx_pct = parsed["ctx_percent"]
        tokens_used = parsed.get("tokens_used")
        should_rotate, trigger = evaluate_should_rotate(
            ctx_pct,
            tokens_used if isinstance(tokens_used, int) else None,
            rotate_ctx=rotate_ctx,
            rotate_tokens=rotate_tokens,
        )
        payload: dict[str, object] = {
            "parsed": True,
            "ctx_percent": ctx_pct,
            "should_rotate": should_rotate,
        }
        if rotate_ctx is not None:
            payload["rotate_ctx"] = rotate_ctx
        if rotate_tokens is not None:
            payload["rotate_tokens"] = rotate_tokens
        if trigger is not None:
            payload["rotate_trigger"] = trigger
        if tokens_used is not None:
            payload["tokens_used"] = tokens_used
        if parsed.get("tokens_display") is not None:
            payload["tokens_display"] = parsed["tokens_display"]
        return payload
    except (CliError, StopIteration, KeyError, OSError, ValueError):
        return fallback


def _make_trust_callback(
    auto_trust: bool,
    mode: OutputMode,
) -> TrustWorkspaceFn | None:
    if not auto_trust:
        return None

    def _trust(cwd: str, agent_kinds: Sequence[str], env: Mapping[str, str]) -> list[str]:
        warnings = ensure_trusted_workspace(cwd, agent_kinds, env)
        if mode.fmt != "json":
            for warn in warnings:
                sys.stderr.write(f"Warning: {warn}\n")
        return warnings

    return _trust


def _resolve_cap(
    explicit: int | None,
    env: Mapping[str, str],
    env_vars: tuple[str, ...],
    default: int,
) -> int:
    if explicit is not None:
        if explicit < 0:
            raise CliError(
                "INVALID_CAP",
                f"Cap limit cannot be negative: {explicit}.",
                "Pass 0 for unlimited or a positive integer.",
                exit_code=EXIT_USAGE,
            )
        return explicit
    for env_var in env_vars:
        raw_val = env.get(env_var, "").strip()
        if not raw_val:
            continue
        try:
            parsed = int(raw_val)
        except ValueError as exc:
            raise CliError(
                "INVALID_CAP",
                f"Environment variable {env_var}={raw_val!r} must be an integer.",
                f"Set {env_var} to 0 or a positive integer.",
                exit_code=EXIT_USAGE,
            ) from exc
        if parsed < 0:
            raise CliError(
                "INVALID_CAP",
                f"Environment variable {env_var}={parsed} cannot be negative.",
                f"Set {env_var} to 0 or a positive integer.",
                exit_code=EXIT_USAGE,
            )
        return parsed
    return default


def _resolve_default_cwd(explicit_cwd: str | None, fallback_pane: PaneInfo | None) -> str:
    if explicit_cwd:
        return explicit_cwd
    if fallback_pane and fallback_pane.cwd:
        return fallback_pane.cwd
    return os.getcwd()


def _dispatch_tab(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: dict[str, str],
    mode: OutputMode,
) -> str:
    sub = ns.tab_command
    raw_snap = client.snapshot()
    caller, external_workspace = resolve_tab_workspace_context(
        raw_snap,
        env,
        workspace_target=getattr(ns, "workspace", None),
    )
    tabs = parse_workspace_tabs(
        raw_snap,
        caller.workspace_id,
        self_tab_id=caller.tab_id,
        self_pane_id=caller.pane_id,
    )

    if sub == "list":
        if ns.verify_busy:
            tabs = verify_tabs_claude_busy(tabs, client.read_detection)
        return format_tab_list(caller, tabs, mode)

    if sub == "spawn":
        if ns.ready_timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--ready-timeout must be positive.",
                "Pass e.g. `--ready-timeout 45`.",
                exit_code=EXIT_USAGE,
            )
        prompt = _read_prompt_arg(ns.prompt, sys.stdin.isatty()) if ns.prompt is not None else None
        caller_tab = next((t for t in tabs if t.tab_id == caller.tab_id), None)
        caller_pane = (
            next((p for p in caller_tab.panes if p.pane_id == caller.pane_id), None)
            if caller_tab
            else (tabs[0].primary_pane if external_workspace and tabs else None)
        )
        cwd = _resolve_default_cwd(ns.cwd, caller_pane)
        plan = plan_tab_spawn(
            caller=caller,
            tabs=tabs,
            label=ns.label,
            cwd=cwd,
            launcher_name=ns.launcher,
            prompt=prompt,
            max_sub_tabs=_resolve_cap(
                ns.max_sub_tabs,
                env,
                ("HCMD_MAX_SUB_TABS", "HSS_MAX_SUB_TABS"),
                DEFAULT_MAX_SUB_TABS,
            ),
            max_space_agents=_resolve_cap(
                ns.max_space_agents,
                env,
                ("HCMD_MAX_SPACE_AGENTS", "HSS_MAX_SPACE_AGENTS"),
                DEFAULT_MAX_SPACE_AGENTS,
            ),
            max_session_agents=_resolve_cap(
                ns.max_session_agents,
                env,
                ("HCMD_MAX_SESSION_AGENTS", "HSS_MAX_SESSION_AGENTS"),
                DEFAULT_MAX_SESSION_AGENTS,
            ),
            session_agents=count_session_agents(raw_snap),
            existing_agent_names=collect_live_agent_names(raw_snap),
            model=ns.model,
            effort=ns.effort,
        )
        result = execute_tab_spawn(
            plan,
            client=client,
            create_tab=tab_create,
            run_pane=pane_run,
            start_agent=agent_start,
            prompt_fn=agent_prompt,
            env=env,
            select_backend=ai_agent_select_backend,
            trust_workspace=_make_trust_callback(bool(ns.auto_trust), mode),
            read_pane=getattr(client, "read_pane", None),
            send_keys=agent_send_keys,
            dry_run=bool(ns.dry_run),
            ready_timeout=float(ns.ready_timeout),
        )
        return format_tab_spawn(result, mode)

    if sub == "peek":
        if ns.lines <= 0:
            raise CliError(
                "INVALID_LINES",
                "--lines must be a positive integer.",
                "Pass e.g. `--lines 40`.",
                exit_code=EXIT_USAGE,
            )
        tab = resolve_tab_target(tabs, ns.target)
        if tab.primary_pane is None:
            raise CliError(
                "NO_PRIMARY_PANE",
                f"Tab {tab.tab_id} ({tab.base_label}) has no primary pane.",
                "Inspect the tab in Herdr.",
            )
        pane = tab.primary_pane
        if ns.scroll_bottom and ns.source != "transcript":
            _scrolled, _method, scroll_warn = scroll_pane_to_bottom(
                pane.pane_id,
                read_pane=client.read_pane,
                has_agent=pane.agent_kind is not None,
                agent_kind=pane.agent_kind,
                agent_status=pane.effective_status,
                send_keys=agent_send_keys,
                scroll_host_bottom=getattr(client, "scroll_pane_bottom", None),
            )
            if scroll_warn and mode.fmt != "json":
                sys.stderr.write(f"Warning: {scroll_warn}\n")
        text, eff_src, scr_hint, warn_msg = read_pane_with_fallback(
            pane.pane_id,
            read_pane=client.read_pane,
            has_agent=pane.agent_kind is not None,
            source=ns.source,
            lines=ns.lines,
            agent_kind=pane.agent_kind,
            agent_status=pane.effective_status,
            session_id=pane.session_id,
            cwd=pane.cwd,
            read_transcript_lines=lambda kind, sid, *, cwd=None: read_agent_transcript_lines(
                kind, sid, cwd=cwd, env=env
            ),
            strict_transcript=True,
        )
        if warn_msg and mode.fmt != "json":
            sys.stderr.write(f"Warning: {warn_msg}\n")
        return format_peek(
            PeekResult(
                workspace_id=caller.workspace_id,
                label=tab.base_label,
                tab_id=tab.tab_id,
                pane_id=pane.pane_id,
                agent_kind=pane.agent_kind,
                agent_status=pane.effective_status,
                source=ns.source,
                lines=ns.lines,
                text=text,
                effective_source=eff_src if eff_src != ns.source else None,
                scrolled_hint=scr_hint,
            ),
            mode,
        )

    if sub == "send":
        if ns.timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--timeout must be positive.",
                "Pass e.g. `--timeout 120`.",
                exit_code=EXIT_USAGE,
            )
        prompt = _read_prompt_arg(ns.prompt, sys.stdin.isatty())
        tab = resolve_tab_target(tabs, ns.target)
        if tab.primary_pane and tab.primary_pane.agent_kind == "claude":
            tab = verify_tabs_claude_busy([tab], client.read_detection)[0]
        result = execute_tab_send(
            caller=caller,
            tab=tab,
            prompt=prompt,
            wait=bool(ns.wait),
            timeout=float(ns.timeout),
            force=bool(ns.force),
            dry_run=bool(ns.dry_run),
            prompt_fn=agent_prompt,
            disallow_primary_tab=external_workspace,
            client=client,
            send_keys=agent_send_keys,
            read_pane=getattr(client, "read_pane", None),
        )
        return format_send(result, mode)

    if sub == "wait":
        if ns.timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--timeout must be positive.",
                "Pass e.g. `--timeout 300`.",
                exit_code=EXIT_USAGE,
            )
        until = _parse_until(ns.until)
        result = execute_tab_wait(
            client=client,
            caller=caller,
            until=until,
            target=ns.target,
            timeout=float(ns.timeout),
            verify_busy=bool(ns.verify_busy),
        )
        return format_tab_wait(result, mode)

    if sub == "close":
        tab = resolve_tab_target(tabs, ns.target)
        result = execute_tab_close(
            caller=caller,
            tab=tab,
            dry_run=bool(ns.dry_run),
            close_tab=tab_close,
        )
        return format_tab_close(result, mode)

    raise CliError(
        "UNKNOWN_COMMAND",
        f"Unsupported tab command {sub!r}.",
        "Run `hcmd tab --help`.",
        exit_code=EXIT_USAGE,
    )


def _dispatch_pane(
    ns: argparse.Namespace,
    client: HerdrSocketClient,
    env: dict[str, str],
    mode: OutputMode,
) -> str:
    sub = ns.pane_command
    raw_snap = client.snapshot()
    caller = resolve_caller_context(raw_snap, env)
    tabs = parse_workspace_tabs(
        raw_snap,
        caller.workspace_id,
        self_tab_id=caller.tab_id,
        self_pane_id=caller.pane_id,
    )
    tab = next(t for t in tabs if t.tab_id == caller.tab_id)

    if sub == "list":
        panes = list(tab.panes)
        if ns.verify_busy:
            panes = verify_panes_agent_busy(panes, client.read_detection)
        return format_pane_list(caller, tab, panes, mode)

    if sub == "spawn":
        if ns.ready_timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--ready-timeout must be positive.",
                "Pass e.g. `--ready-timeout 45`.",
                exit_code=EXIT_USAGE,
            )
        prompt = _read_prompt_arg(ns.prompt, sys.stdin.isatty()) if ns.prompt is not None else None
        caller_pane = next((p for p in tab.panes if p.pane_id == caller.pane_id), None)
        cwd = _resolve_default_cwd(ns.cwd, caller_pane)
        plan = plan_pane_spawn(
            caller=caller,
            tabs=tabs,
            cwd=cwd,
            launcher_name=ns.launcher,
            direction=ns.direction,
            shell_cmd=ns.shell_cmd,
            prompt=prompt,
            max_worker_panes=_resolve_cap(
                ns.max_worker_panes,
                env,
                ("HCMD_MAX_WORKER_PANES", "HSS_MAX_WORKER_PANES"),
                DEFAULT_MAX_WORKER_PANES,
            ),
            max_space_agents=_resolve_cap(
                ns.max_space_agents,
                env,
                ("HCMD_MAX_SPACE_AGENTS", "HSS_MAX_SPACE_AGENTS"),
                DEFAULT_MAX_SPACE_AGENTS,
            ),
            max_session_agents=_resolve_cap(
                ns.max_session_agents,
                env,
                ("HCMD_MAX_SESSION_AGENTS", "HSS_MAX_SESSION_AGENTS"),
                DEFAULT_MAX_SESSION_AGENTS,
            ),
            session_agents=count_session_agents(raw_snap),
            existing_agent_names=collect_live_agent_names(raw_snap),
            model=ns.model,
            effort=ns.effort,
        )
        result = execute_pane_spawn(
            plan,
            client=client,
            split_pane=pane_split,
            run_pane=pane_run,
            start_agent=agent_start,
            prompt_fn=agent_prompt,
            env=env,
            select_backend=ai_agent_select_backend,
            trust_workspace=_make_trust_callback(bool(ns.auto_trust), mode),
            read_pane=getattr(client, "read_pane", None),
            send_keys=agent_send_keys,
            dry_run=bool(ns.dry_run),
            ready_timeout=float(ns.ready_timeout),
        )
        return format_pane_spawn(result, mode)

    if sub == "peek":
        if ns.lines <= 0:
            raise CliError(
                "INVALID_LINES",
                "--lines must be a positive integer.",
                "Pass e.g. `--lines 40`.",
                exit_code=EXIT_USAGE,
            )
        pane = resolve_pane_target(tab.panes, ns.target)
        if ns.scroll_bottom and ns.source != "transcript":
            _scrolled, _method, scroll_warn = scroll_pane_to_bottom(
                pane.pane_id,
                read_pane=client.read_pane,
                has_agent=pane.agent_kind is not None,
                agent_kind=pane.agent_kind,
                agent_status=pane.effective_status,
                send_keys=agent_send_keys,
                scroll_host_bottom=getattr(client, "scroll_pane_bottom", None),
            )
            if scroll_warn and mode.fmt != "json":
                sys.stderr.write(f"Warning: {scroll_warn}\n")
        text, eff_src, scr_hint, warn_msg = read_pane_with_fallback(
            pane.pane_id,
            read_pane=client.read_pane,
            has_agent=pane.agent_kind is not None,
            source=ns.source,
            lines=ns.lines,
            agent_kind=pane.agent_kind,
            agent_status=pane.effective_status,
            session_id=pane.session_id,
            cwd=pane.cwd,
            read_transcript_lines=lambda kind, sid, *, cwd=None: read_agent_transcript_lines(
                kind, sid, cwd=cwd, env=env
            ),
            strict_transcript=True,
        )
        if warn_msg and mode.fmt != "json":
            sys.stderr.write(f"Warning: {warn_msg}\n")
        return format_peek(
            PeekResult(
                workspace_id=caller.workspace_id,
                label=tab.base_label,
                tab_id=tab.tab_id,
                pane_id=pane.pane_id,
                agent_kind=pane.agent_kind,
                agent_status=pane.effective_status,
                source=ns.source,
                lines=ns.lines,
                text=text,
                effective_source=eff_src if eff_src != ns.source else None,
                scrolled_hint=scr_hint,
            ),
            mode,
        )

    if sub == "send":
        if ns.timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--timeout must be positive.",
                "Pass e.g. `--timeout 120`.",
                exit_code=EXIT_USAGE,
            )
        prompt = _read_prompt_arg(ns.prompt, sys.stdin.isatty())
        pane = resolve_pane_target(tab.panes, ns.target)
        if pane.agent_kind in {"claude", "agy"}:
            pane = verify_panes_agent_busy([pane], client.read_detection)[0]
        result = execute_pane_send(
            caller=caller,
            pane=pane,
            prompt=prompt,
            wait=bool(ns.wait),
            timeout=float(ns.timeout),
            force=bool(ns.force),
            dry_run=bool(ns.dry_run),
            prompt_fn=agent_prompt,
            client=client,
            send_keys=agent_send_keys,
            read_pane=getattr(client, "read_pane", None),
        )
        return format_send(result, mode)

    if sub == "wait":
        if ns.timeout <= 0:
            raise CliError(
                "INVALID_TIMEOUT",
                "--timeout must be positive.",
                "Pass e.g. `--timeout 300`.",
                exit_code=EXIT_USAGE,
            )
        until = _parse_until(ns.until)
        result = execute_pane_wait(
            client=client,
            caller=caller,
            until=until,
            target=ns.target,
            timeout=float(ns.timeout),
            verify_busy=bool(ns.verify_busy),
        )
        return format_pane_wait(result, mode)

    if sub == "close":
        pane = resolve_pane_target(tab.panes, ns.target)
        result = execute_pane_close(
            caller=caller,
            pane=pane,
            dry_run=bool(ns.dry_run),
            close_pane=pane_close,
        )
        return format_pane_close(result, mode)

    raise CliError(
        "UNKNOWN_COMMAND",
        f"Unsupported pane command {sub!r}.",
        "Run `hcmd pane --help`.",
        exit_code=EXIT_USAGE,
    )


def _open_auto_store(env: Mapping[str, str]):
    state_dir = resolve_state_dir(env)
    state_path = resolve_auto_state_path(state_dir)
    audit_path = resolve_auto_audit_path(state_dir)
    db_path = resolve_auto_db_path(state_dir)
    store = AutoStore(
        db_path,
        legacy_state_path=state_path,
        audit_jsonl_path=audit_path,
    )
    store.ensure_schema()
    return store, state_path, audit_path, db_path


def _extract_workspace_label_and_cwd(
    raw_snap: Mapping[str, object],
    workspace_id: str,
    tab_id: str,
    pane_id: str,
    *,
    tabs: Sequence[object] | None = None,
) -> tuple[str, str]:
    ws_label = ""
    raw_workspaces = raw_snap.get("workspaces")
    if isinstance(raw_workspaces, Sequence):
        for ws in raw_workspaces:
            if isinstance(ws, Mapping) and str(ws.get("workspace_id") or "") == workspace_id:
                ws_label = str(ws.get("label") or "").strip()
                break
    parsed_tabs = (
        tabs
        if tabs is not None
        else parse_workspace_tabs(
            dict(raw_snap),
            workspace_id,
            self_tab_id=tab_id,
            self_pane_id=pane_id,
        )
    )
    pane_cwd = ""
    for tab in parsed_tabs:
        if getattr(tab, "tab_id", None) == tab_id:
            for pane in getattr(tab, "panes", ()):
                if getattr(pane, "pane_id", None) == pane_id:
                    pane_cwd = str(getattr(pane, "cwd", "") or "").strip()
                    break
            break
    return ws_label, pane_cwd


def _transfer_commander_on_rotate_ack(
    *,
    raw_snap: Mapping[str, object],
    caller: object,
    tabs: Sequence[object],
    ack_pane_id: str,
    socket_path: str,
    state_dir: Path,
    env: Mapping[str, str],
) -> None:
    commander_path = resolve_commander_path(state_dir)
    prev_cmd = load_commander_record(commander_path)
    ws_id = str(getattr(caller, "workspace_id", ""))
    if prev_cmd is None or (prev_cmd.pane_id != ack_pane_id and prev_cmd.workspace_id != ws_id):
        return
    tab_id = str(getattr(caller, "tab_id", ""))
    pane_id = str(getattr(caller, "pane_id", ""))
    ws_label, pane_cwd = _extract_workspace_label_and_cwd(
        raw_snap, ws_id, tab_id, pane_id, tabs=tabs
    )
    updated = CommanderRecord(
        workspace_id=ws_id,
        tab_id=tab_id,
        pane_id=pane_id,
        label=ws_label or prev_cmd.label,
        cwd=pane_cwd or prev_cmd.cwd,
        socket_path=socket_path,
        claimed_at=round(time.time(), 3),
    )
    save_commander_record(commander_path, updated)
    try:
        store, _, _, _ = _open_auto_store(env)
        store.set_commander_identity(updated.workspace_id, updated.cwd or None)
    except (CliError, OSError, sqlite3.Error):
        pass


def _try_fetch_snapshot(
    explicit_socket: str | None,
    env: Mapping[str, str],
    *,
    timeout: float = 2.0,
) -> tuple[str | None, dict[str, object] | None]:
    if not explicit_socket and env.get("HERDR_ENV") != "1":
        return None, None
    try:
        socket_path = resolve_socket_path(explicit_socket, env)
        raw_snap = HerdrSocketClient(socket_path).snapshot(timeout=timeout)
        return socket_path, raw_snap
    except CliError:
        return None, None


def _dispatch_hook(ns: argparse.Namespace, env: Mapping[str, str]) -> tuple[str, int]:
    fmt = str(getattr(ns, "format", "claude") or "claude")
    ws_id = env.get("HERDR_WORKSPACE_ID", "").strip()
    tab_id = env.get("HERDR_TAB_ID", "").strip()
    pane_id = env.get("HERDR_PANE_ID", "").strip()
    if env.get("HERDR_ENV") != "1" or not (ws_id and tab_id and pane_id):
        return (
            format_session_start_hook(WhoamiResult(in_herdr=False, role="outside_herdr"), fmt),
            EXIT_OK,
        )
    try:
        timeout = max(0.2, float(getattr(ns, "timeout", 2.0) or 2.0))
        socket_path = resolve_socket_path(getattr(ns, "socket", None), env)
        raw_snap = HerdrSocketClient(socket_path).snapshot(timeout=timeout)
        commander_record = load_commander_record(resolve_commander_path(resolve_state_dir(env)))
        result = resolve_whoami(
            raw_snap,
            env,
            commander_record=commander_record,
            socket_path=socket_path,
        )
    except Exception:
        result = WhoamiResult(in_herdr=False, role="outside_herdr")
    return format_session_start_hook(result, fmt), EXIT_OK


def _dispatch_whoami(
    ns: argparse.Namespace,
    env: Mapping[str, str],
    mode: OutputMode,
) -> tuple[str, int]:
    commander_record = load_commander_record(resolve_commander_path(resolve_state_dir(env)))
    socket_path, raw_snap = _try_fetch_snapshot(getattr(ns, "socket", None), env, timeout=2.0)
    result = resolve_whoami(
        raw_snap,
        env,
        commander_record=commander_record,
        socket_path=socket_path,
    )
    return format_whoami(result, mode), EXIT_OK


def _dispatch_commander(
    ns: argparse.Namespace,
    env: Mapping[str, str],
    mode: OutputMode,
) -> tuple[str, int]:
    sub = ns.commander_command
    state_dir = resolve_state_dir(env)
    commander_path = resolve_commander_path(state_dir)

    if sub == "claim":
        if env.get("HERDR_ENV") != "1":
            raise CliError(
                "NOT_IN_HERDR",
                "HERDR_ENV is not 1; cannot claim the Herdr Commander role outside Herdr.",
                "Run `hcmd commander claim` inside a Herdr Space's Tab 1, Pane 1.",
                exit_code=EXIT_CONFIG,
            )
        socket_path = resolve_socket_path(getattr(ns, "socket", None), env)
        raw_snap = HerdrSocketClient(socket_path).snapshot()
        caller = resolve_caller_context(raw_snap, env)
        if caller.role != "space_lead":
            raise CliError(
                "NOT_SPACE_LEAD",
                "Only a primary tab pane (tabs[0], panes[0]) may claim the Herdr Commander role.",
                "Run `hcmd commander claim` from Tab 1, Pane 1.",
                details=caller.to_dict(),
            )
        ws_label, pane_cwd = _extract_workspace_label_and_cwd(
            raw_snap,
            caller.workspace_id,
            caller.tab_id,
            caller.pane_id,
        )
        previous = load_commander_record(commander_path)
        prev_live = is_commander_record_live(raw_snap, previous, socket_path=socket_path)
        if (
            previous is not None
            and prev_live
            and previous.pane_id != caller.pane_id
            and not ns.force
        ):
            owner_label = previous.label or previous.workspace_id
            raise CliError(
                "COMMANDER_OWNED_BY_OTHER",
                (
                    f"Active Commander is already owned by {owner_label} "
                    f"({previous.workspace_id}, pane {previous.pane_id})."
                ),
                (
                    "Use that Commander pane, release it first, or pass `--force` to "
                    "intentionally transfer Commander."
                ),
                details=previous.to_dict(),
            )
        record = CommanderRecord(
            workspace_id=caller.workspace_id,
            tab_id=caller.tab_id,
            pane_id=caller.pane_id,
            label=ws_label,
            cwd=pane_cwd,
            socket_path=socket_path,
            claimed_at=round(time.time(), 3),
        )
        save_commander_record(commander_path, record)
        try:
            store, _, _, _ = _open_auto_store(env)
            store.set_commander_identity(record.workspace_id, record.cwd or None)
        except (CliError, OSError, sqlite3.Error):
            pass
        return (
            format_commander_action(
                CommanderActionResult(
                    action="claim",
                    active=True,
                    live=True,
                    commander=record,
                    previous=previous,
                    state_path=str(commander_path),
                ),
                mode,
            ),
            EXIT_OK,
        )

    if sub == "status":
        record = load_commander_record(commander_path)
        socket_path, raw_snap = _try_fetch_snapshot(getattr(ns, "socket", None), env, timeout=2.0)
        live = is_commander_record_live(raw_snap, record, socket_path=socket_path)
        return (
            format_commander_action(
                CommanderActionResult(
                    action="status",
                    active=record is not None,
                    live=live,
                    commander=record,
                    state_path=str(commander_path),
                ),
                mode,
            ),
            EXIT_OK,
        )

    if sub == "release":
        record = load_commander_record(commander_path)
        socket_path, raw_snap = (
            _try_fetch_snapshot(getattr(ns, "socket", None), env, timeout=2.0)
            if record is not None
            else (None, None)
        )
        live = is_commander_record_live(raw_snap, record, socket_path=socket_path)
        self_pane_id = env.get("HERDR_PANE_ID", "").strip()
        if record is not None and live and self_pane_id != record.pane_id and not ns.force:
            raise CliError(
                "COMMANDER_OWNED_BY_OTHER",
                (
                    f"Active Commander is owned by {record.label or record.workspace_id} "
                    f"({record.workspace_id}, pane {record.pane_id})."
                ),
                "Run `hcmd commander release` from that Commander pane, or pass `--force`.",
                details=record.to_dict(),
            )
        delete_commander_record(commander_path)
        return (
            format_commander_action(
                CommanderActionResult(
                    action="release",
                    active=False,
                    live=False,
                    commander=None,
                    previous=record,
                    state_path=str(commander_path),
                ),
                mode,
            ),
            EXIT_OK,
        )

    raise CliError(
        "UNKNOWN_COMMAND",
        f"Unsupported commander subcommand {sub!r}.",
        "Use `hcmd commander claim|status|release`.",
        exit_code=EXIT_USAGE,
    )


def _record_commander_identity(
    env: Mapping[str, str],
    *,
    spaces: Sequence[object] | None = None,
    store: AutoStore | None = None,
) -> None:
    if env.get("HERDR_ENV") != "1":
        return
    if (
        env.get("HERDR_TAB_ROLE", "").strip().lower() == "worker"
        or env.get("HERDR_PANE_ROLE", "").strip().lower() == "worker"
    ):
        return
    self_ws = env.get("HERDR_WORKSPACE_ID") or None
    if not self_ws:
        return
    try:
        cmd_rec = load_commander_record(resolve_commander_path(resolve_state_dir(env)))
    except OSError:
        cmd_rec = None
    if cmd_rec is not None and cmd_rec.workspace_id != self_ws:
        # Another pane owns Commander: take over the auto.db identity only when a live
        # snapshot proves that Commander Space is gone. Without a snapshot (`hcmd auto ...`
        # paths), never overwrite it, or a Space Lead would hijack Commander self-exclusion.
        if spaces is None or any(
            getattr(sp, "workspace_id", None) == cmd_rec.workspace_id for sp in spaces
        ):
            return
    caller_cwd: str | None = None
    if spaces is not None:
        for space in spaces:
            if getattr(space, "is_self", False):
                pane = getattr(space, "primary_pane", None)
                if pane is not None and getattr(pane, "cwd", None):
                    caller_cwd = str(pane.cwd)
                break
    if not caller_cwd:
        caller_cwd = env.get("PWD") or None
        if not caller_cwd:
            try:
                caller_cwd = os.getcwd()
            except OSError:
                caller_cwd = None
    try:
        target_store = store
        if target_store is None:
            target_store, _, _, _ = _open_auto_store(env)
        target_store.set_commander_identity(self_ws, caller_cwd)
    except (CliError, OSError, sqlite3.Error):
        pass


def _dispatch_auto(
    ns: argparse.Namespace,
    env: dict[str, str],
    mode: OutputMode,
) -> tuple[str, int]:
    sub = ns.auto_command
    state_dir = resolve_state_dir(env)
    store, state_path, audit_path, db_path = _open_auto_store(env)
    lock_path = resolve_auto_daemon_lock_path(state_dir)

    if sub == "on":
        if ns.launcher is not None:
            cmd_cfg = load_commander_config(env)
            launchers = cmd_cfg.resolved_launchers()
            clean_launcher = ns.launcher.strip()
            if clean_launcher not in launchers:
                valid = ", ".join(sorted(launchers))
                raise CliError(
                    "INVALID_LAUNCHER",
                    f"Unknown decider launcher {clean_launcher!r}.",
                    f"Choose one of: {valid}, or register `[llm.launchers.{clean_launcher}]` in "
                    f"{cmd_cfg.config_path}.",
                    exit_code=EXIT_USAGE,
                )
        daemon_action = "skipped"
        daemon_detail: str | None = None
        if not ns.no_daemon:
            if store.get_daemon_health(lock_path=lock_path).running:
                daemon_action = "already_running"
            else:
                daemon_action, daemon_detail = control_systemd_daemon("start", env=env)
                if daemon_action in {"unit_missing", "unavailable", "error"}:
                    raise CliError(
                        "AUTO_DAEMON_START_FAILED",
                        daemon_detail or f"Could not start watcher daemon ({daemon_action}).",
                        "Run `just daemon::setup && just daemon::enable` then `hcmd-auto on`, "
                        "or pass `--no-daemon` to update SQLite only.",
                        exit_code=EXIT_CONFIG if daemon_action != "error" else EXIT_DOMAIN,
                    )

        _record_commander_identity(env, store=store)
        cfg = store.update_config(
            enabled=True,
            auto_decide_enabled=(not ns.watch_only),
            report_interval_seconds=ns.interval,
            decide_interval_seconds=ns.interval,
            decide_model=ns.decide_model,
            decide_launcher=ns.launcher,
            user_cooldown_seconds=ns.cooldown,
            max_consecutive_auto_accept=ns.max_auto_accept,
            notify_enabled=ns.notify,
        )
        daemon = store.get_daemon_health(lock_path=lock_path)
        if daemon_action == "started":
            for _ in range(10):
                if daemon.running:
                    break
                time.sleep(0.05)
                daemon = store.get_daemon_health(lock_path=lock_path)

        toggle_mode = "watch_only" if ns.watch_only else "full"
        lifecycle_note = (
            "0-token watcher/reporter is ON across sessions "
            "(LLM auto-decide OFF) until `hcmd-auto down`."
            if ns.watch_only
            else (
                "Stays ON across sessions and chat turns "
                "until `hcmd-auto down` (or `/hcmd-auto-off`)."
            )
        )
        store.record_activity_event(
            event_type="auto_on",
            summary=f"Auto mode turned ON (mode={toggle_mode}, daemon={daemon_action})",
            source="cli",
        )
        return (
            format_auto_toggle(
                AutoToggleResult(
                    action="on",
                    mode=toggle_mode,
                    config=cfg,
                    daemon=daemon,
                    daemon_action=daemon_action,
                    daemon_detail=daemon_detail,
                    lifecycle_note=lifecycle_note,
                ),
                mode,
            ),
            EXIT_OK,
        )

    if sub in {"down", "off"}:
        daemon_action = "skipped"
        daemon_detail = None
        if ns.watch_only:
            cfg = store.update_config(enabled=True, auto_decide_enabled=False)
            daemon = store.get_daemon_health(lock_path=lock_path)
            daemon_action = "kept_running" if daemon.running else "not_running"
            toggle_mode = "watch_only"
            lifecycle_note = (
                "LLM auto-decide is OFF; 0-token watcher/reporter remains ON across sessions "
                "(run `hcmd-auto down` to stop everything)."
            )
        else:
            cfg = store.update_config(enabled=False, auto_decide_enabled=False)
            if not ns.no_daemon:
                daemon_action, daemon_detail = control_systemd_daemon("stop", env=env)
                if daemon_action == "error":
                    raise CliError(
                        "AUTO_DAEMON_STOP_FAILED",
                        daemon_detail or "systemctl --user stop failed.",
                        "Inspect `systemctl --user status herdr-commander-auto.service`.",
                        exit_code=EXIT_DOMAIN,
                    )
            daemon = store.get_daemon_health(lock_path=lock_path)
            if daemon_action == "stopped":
                for _ in range(10):
                    if not daemon.running:
                        break
                    time.sleep(0.05)
                    daemon = store.get_daemon_health(lock_path=lock_path)
            toggle_mode = "off"
            lifecycle_note = (
                "Auto-decide and watcher daemon are OFF (open sticky decisions preserved). "
                "Run `hcmd-auto on` (or `/hcmd-auto-on`) to re-enable."
            )
        store.record_activity_event(
            event_type="auto_off",
            summary=f"Auto mode turned OFF (mode={toggle_mode}, daemon={daemon_action})",
            source="cli",
        )
        return (
            format_auto_toggle(
                AutoToggleResult(
                    action=sub,
                    mode=toggle_mode,
                    config=cfg,
                    daemon=daemon,
                    daemon_action=daemon_action,
                    daemon_detail=daemon_detail,
                    lifecycle_note=lifecycle_note,
                ),
                mode,
            ),
            EXIT_OK,
        )

    if sub == "serve":
        if ns.rotate_ctx is not None and not (1 <= ns.rotate_ctx <= 100):
            raise CliError(
                "INVALID_ROTATE_CTX",
                f"--rotate-ctx must be between 1 and 100, got {ns.rotate_ctx}.",
                f"Pass e.g. `--rotate-ctx {DEFAULT_ROTATE_CTX}`.",
                exit_code=EXIT_USAGE,
            )
        if ns.rotate_hard_ctx is not None and not (1 <= ns.rotate_hard_ctx <= 100):
            raise CliError(
                "INVALID_ROTATE_CTX",
                f"--rotate-hard-ctx must be between 1 and 100, got {ns.rotate_hard_ctx}.",
                "Pass e.g. `--rotate-hard-ctx 35`.",
                exit_code=EXIT_USAGE,
            )
        if (
            ns.rotate_ctx is not None
            and ns.rotate_hard_ctx is not None
            and ns.rotate_hard_ctx < ns.rotate_ctx
        ):
            raise CliError(
                "INVALID_ROTATE_CTX",
                (
                    f"--rotate-hard-ctx ({ns.rotate_hard_ctx}) cannot be lower than "
                    f"--rotate-ctx ({ns.rotate_ctx})."
                ),
                "Pass e.g. `--rotate-ctx 20 --rotate-hard-ctx 35`.",
                exit_code=EXIT_USAGE,
            )
        serve_rotate_tokens = (
            parse_token_threshold(ns.rotate_tokens) if ns.rotate_tokens is not None else None
        )
        explicit_sock = getattr(ns, "socket", None)
        sock_path = None if ns.no_live else resolve_daemon_socket_path(explicit_sock, env)
        self_ws = env.get("HERDR_WORKSPACE_ID") if env.get("HERDR_ENV") == "1" else None
        caller_client = (
            HerdrSocketClient(sock_path)
            if (sock_path and (env.get("HERDR_ENV") == "1" or explicit_sock))
            else None
        )
        if caller_client is not None and ns.rotate_hard_ctx is not None:
            hard_check_ctx = (
                int(ns.rotate_ctx) if ns.rotate_ctx is not None else int(ns.rotate_hard_ctx)
            )
            pre_ctx = _collect_compact_self_context(
                caller_client,
                env,
                rotate_ctx=hard_check_ctx,
                rotate_tokens=serve_rotate_tokens,
                state_dir=None,
            )
            if (
                pre_ctx.get("parsed")
                and pre_ctx.get("ctx_percent") is not None
                and int(pre_ctx["ctx_percent"]) >= int(ns.rotate_hard_ctx)
            ):
                raise CliError(
                    "ROTATE_REQUIRED",
                    (
                        f"Caller context is {pre_ctx['ctx_percent']}% "
                        f"(>= hard ceiling {ns.rotate_hard_ctx}%); refusing to start auto serve."
                    ),
                    "Run `hcmd rotate --json` before resuming `hcmd auto serve`.",
                    details={"self_context": pre_ctx},
                )
        serve_res = run_auto_serve_cycle(
            store=store,
            lock_path=lock_path,
            state_dir=state_dir,
            env=env,
            interval=int(ns.interval),
            immediate=bool(ns.immediate),
            follow_daemon=bool(ns.follow_daemon),
            wake_on_decision=bool(ns.wake_on_decision),
            cursor_name=str(ns.cursor),
            no_advance=bool(ns.no_advance),
            no_live=bool(ns.no_live),
            socket_path=sock_path,
            self_workspace_id=self_ws,
            poll_interval=float(ns.poll_interval),
        )
        if caller_client is not None and (
            ns.rotate_ctx is not None
            or serve_rotate_tokens is not None
            or ns.rotate_hard_ctx is not None
        ):
            compact_ctx = _collect_compact_self_context(
                caller_client,
                env,
                rotate_ctx=int(ns.rotate_ctx) if ns.rotate_ctx is not None else None,
                rotate_tokens=serve_rotate_tokens,
                state_dir=state_dir,
            )
            serve_res = replace(serve_res, self_context=compact_ctx)
        return format_auto_serve(serve_res, mode), EXIT_OK

    if sub == "config":
        csub = ns.config_command
        if csub == "init":
            cfg_path = resolve_config_path(env)
            if cfg_path.exists() and not ns.force:
                raise CliError(
                    "CONFIG_EXISTS",
                    f"Config file already exists: {cfg_path}",
                    "Pass `--force` to overwrite it.",
                    exit_code=EXIT_DOMAIN,
                )
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(render_default_config_toml(), encoding="utf-8")
        cmd_cfg = load_commander_config(env)
        db_cfg = store.get_config()
        spec, eff_model, eff_effort, source = resolve_decider_selection(
            cmd_cfg,
            stored_launcher=db_cfg.decide_launcher,
            stored_model=db_cfg.decide_model,
            env=env,
            executable_resolver=lambda exe: resolve_executable(exe, env),
        )
        launcher_rows = tuple(
            {
                **lspec.to_dict(),
                "executable_path": resolve_executable(lspec.executable, env),
                "available": resolve_executable(lspec.executable, env) is not None,
            }
            for _name, lspec in sorted(cmd_cfg.resolved_launchers().items())
        )
        return (
            format_auto_config_inspect(
                AutoConfigInspectResult(
                    action=str(csub),
                    config_path=cmd_cfg.config_path,
                    exists=cmd_cfg.exists,
                    created=(csub == "init"),
                    effective_decider_launcher=spec.name,
                    effective_decider_source=source,
                    effective_decider_model=eff_model,
                    effective_decider_effort=eff_effort,
                    rotate_launcher=cmd_cfg.rotate_launcher,
                    rotate_model=cmd_cfg.rotate_model,
                    rotate_effort=cmd_cfg.rotate_effort,
                    decider_timeout_seconds=cmd_cfg.decider_timeout_seconds,
                    launchers=launcher_rows,
                ),
                mode,
            ),
            EXIT_OK,
        )

    if sub == "status":
        _record_commander_identity(env, store=store)
        if ns.tail < 0:
            raise CliError(
                "INVALID_TAIL",
                "--tail must be 0 or a positive integer.",
                "Pass e.g. `--tail 10` or `--tail 0`.",
                exit_code=EXIT_USAGE,
            )
        state = store.load_auto_state()
        if ns.workspace:
            ws = ns.workspace.strip()
            spaces_filtered = {k: v for k, v in state.spaces_map().items() if k == ws}
            state = replace(state, spaces=spaces_filtered)
        if ns.pr:
            pr_clean = str(ns.pr).strip().lstrip("#").strip()
            if not pr_clean.isdigit():
                raise CliError(
                    "INVALID_PR",
                    f"PR number must be numeric, got {ns.pr!r}.",
                    "Pass a numeric PR number such as `--pr 1234`.",
                    exit_code=EXIT_USAGE,
                )
            pr_norm = str(int(pr_clean))
            prs_filtered = {k: v for k, v in state.prs_map().items() if k == pr_norm}
            state = replace(state, prs=prs_filtered)
        recent = tuple(store.read_recent_audit(limit=ns.tail))
        open_decisions = tuple(
            store.list_decisions(
                status="open", workspace_id=ns.workspace, pr_number=ns.pr, limit=50
            )
        )
        db_cfg = store.get_config()
        cfg_path_str: str | None = None
        eff_launcher: str | None = None
        eff_launcher_source: str | None = None
        eff_model_str: str | None = None
        rot_launcher: str | None = None
        try:
            cmd_cfg = load_commander_config(env)
            cfg_path_str = cmd_cfg.config_path
            rot_launcher = cmd_cfg.rotate_launcher
            spec, eff_model, _, eff_src = resolve_decider_selection(
                cmd_cfg,
                stored_launcher=db_cfg.decide_launcher,
                stored_model=db_cfg.decide_model,
                env=env,
                executable_resolver=lambda exe: resolve_executable(exe, env),
            )
            eff_launcher = spec.name
            eff_launcher_source = eff_src
            eff_model_str = eff_model or ""
        except CliError:
            cfg_path_str = str(resolve_config_path(env))
        return (
            format_auto_status(
                AutoStatusResult(
                    state=state,
                    state_path=str(state_path),
                    audit_path=str(audit_path),
                    recent_audit=recent,
                    db_path=str(db_path),
                    config=db_cfg,
                    open_decisions=open_decisions,
                    daemon=store.get_daemon_health(lock_path=lock_path),
                    config_path=cfg_path_str,
                    decider_launcher=eff_launcher,
                    decider_launcher_source=eff_launcher_source,
                    effective_decide_model=eff_model_str,
                    rotate_launcher=rot_launcher,
                ),
                mode,
            ),
            EXIT_OK,
        )

    if sub == "check":
        state = store.load_auto_state()
        check_res = evaluate_auto_budget(
            state,
            workspace_id=ns.workspace,
            pr_number=ns.pr,
            is_pr_sync=bool(ns.pr_sync),
            max_consecutive=ns.max_consecutive,
            max_pr_sync=ns.max_pr_sync,
        )
        return format_auto_check(check_res, mode), EXIT_OK

    if sub == "record":
        rec, err = store.mutate_auto_state(
            lambda s: (lambda next_s, audit, rec, err: (next_s, audit, (rec, err)))(
                *apply_auto_record(
                    s,
                    workspace_id=ns.workspace,
                    action=ns.action,
                    reason=ns.reason,
                    outcome=ns.outcome,
                    pr_number=ns.pr,
                    policy=ns.policy,
                    is_pr_sync=bool(ns.pr_sync),
                    count_dispatch=ns.count_dispatch,
                    enforce=bool(ns.enforce),
                    max_consecutive=ns.max_consecutive,
                    max_pr_sync=ns.max_pr_sync,
                    state_path=str(state_path),
                    audit_path=str(audit_path),
                )
            ),
        )
        if err is not None:
            raise err
        assert rec is not None
        return format_auto_record(rec, mode), EXIT_OK

    if sub == "reset":
        reset_res = store.mutate_auto_state(
            lambda s: apply_auto_reset(
                s,
                workspace_id=ns.workspace,
                pr_number=ns.pr,
                reset_all=bool(ns.all),
                reason=ns.reason,
                state_path=str(state_path),
            ),
        )
        return format_auto_reset(reset_res, mode), EXIT_OK

    if sub == "enable":
        _record_commander_identity(env, store=store)
        cfg = store.update_config(
            enabled=True,
            report_interval_seconds=ns.interval,
            wake_policy=ns.wake_policy,
            auto_config_summary=ns.auto_config,
            rotate_model=ns.model,
            rotate_effort=ns.effort,
            auto_decide_enabled=ns.decide,
            decide_interval_seconds=ns.interval,
            decide_model=ns.decide_model,
            user_cooldown_seconds=ns.cooldown,
            max_consecutive_auto_accept=ns.max_auto_accept,
            notify_enabled=ns.notify,
        )
        return format_auto_config(cfg, mode), EXIT_OK

    if sub == "disable":
        if ns.decide_only:
            cfg = store.update_config(auto_decide_enabled=False)
        else:
            cfg = store.update_config(enabled=False, auto_decide_enabled=False)
        return format_auto_config(cfg, mode), EXIT_OK

    if sub == "decide":
        sock_path = resolve_daemon_socket_path(getattr(ns, "socket", None), env)
        self_ws = env.get("HERDR_WORKSPACE_ID") if env.get("HERDR_ENV") == "1" else None
        client = HerdrSocketClient(sock_path)
        res = run_auto_decide_cycle(
            store=store,
            client=client,
            state_dir=state_dir,
            env=env,
            dry_run=bool(ns.dry_run),
            workspace_filter=ns.workspace,
            launcher_override=ns.launcher,
            model_override=ns.model,
            self_workspace_id=self_ws,
            policy_file=ns.policy_file,
        )
        return format_auto_decide(res, mode), EXIT_OK

    if sub == "pause":
        binding = store.set_space_paused(
            ns.workspace,
            paused=True,
            reason=ns.reason,
            source="cli",
        )
        return format_space_pause(binding, mode, action="paused"), EXIT_OK

    if sub == "resume":
        binding = store.set_space_paused(
            ns.workspace,
            paused=False,
            reason=ns.reason,
            source="cli",
        )
        return format_space_pause(binding, mode, action="resumed"), EXIT_OK

    if sub == "decision":
        dsub = ns.decision_command
        if dsub == "add":
            rec = store.add_decision(
                summary=ns.summary,
                category=ns.category,
                workspace_id=ns.workspace,
                label=ns.label,
                cwd=ns.cwd,
                pr_number=ns.pr,
                recommendation=ns.recommendation,
                detail=ns.detail,
                dedupe_key=ns.dedupe_key,
            )
            return format_auto_decision([rec], mode, action="added"), EXIT_OK
        if dsub == "list":
            items = store.list_decisions(
                status=ns.status,
                workspace_id=ns.workspace,
                pr_number=ns.pr,
                limit=int(ns.limit),
            )
            return format_auto_decision_list(items, mode), EXIT_OK
        if dsub == "resolve":
            status_val = "dismissed" if ns.dismiss else "resolved"
            items = store.resolve_decisions(
                decision_id=ns.decision_id,
                dedupe_key=ns.dedupe_key,
                workspace_id=ns.workspace,
                resolve_all=bool(ns.all),
                status=status_val,
                note=ns.note,
            )
            return format_auto_decision(items, mode, action=status_val), EXIT_OK
        if dsub == "reopen":
            rec = store.reopen_decision(int(ns.decision_id))
            return format_auto_decision([rec], mode, action="reopened"), EXIT_OK
        raise CliError(
            "UNKNOWN_COMMAND",
            f"Unsupported auto decision command {dsub!r}.",
            "Run `hcmd auto decision --help`.",
            exit_code=EXIT_USAGE,
        )

    if sub == "report":
        since_ts = None
        if ns.since_minutes is not None:
            if ns.since_minutes <= 0:
                raise CliError(
                    "INVALID_SINCE",
                    "--since-minutes must be positive.",
                    "Pass e.g. `--since-minutes 10`.",
                    exit_code=EXIT_USAGE,
                )
            import time as _time

            since_ts = _time.time() - float(ns.since_minutes) * 60.0
        live_refreshed = False
        if not ns.no_live:
            sock_path = resolve_daemon_socket_path(getattr(ns, "socket", None), env)
            self_ws = env.get("HERDR_WORKSPACE_ID") if env.get("HERDR_ENV") == "1" else None
            try:
                client = HerdrSocketClient(sock_path)
                run_auto_daemon_cycle(
                    store,
                    client,
                    self_workspace_id=self_ws,
                    verify_busy=True,
                )
                live_refreshed = True
            except (CliError, OSError):
                live_refreshed = False
        report = store.build_report(
            since_ts=since_ts,
            mark_reported=bool(ns.mark_reported),
            live_refreshed=live_refreshed,
            lock_path=lock_path,
        )
        return format_auto_report(report, mode), EXIT_OK

    if sub == "dashboard":
        sock_path = (
            None if ns.no_live else resolve_daemon_socket_path(getattr(ns, "socket", None), env)
        )
        rc = run_auto_dashboard(
            state_dir=state_dir,
            socket_path=sock_path,
            interval=int(ns.interval),
            live=not bool(ns.no_live),
            clear_screen=not bool(ns.no_clear),
            once=bool(ns.once),
            output_stream=sys.stdout,
            env=env,
        )
        return "", rc

    if sub == "daemon":
        from pathlib import Path as _Path

        sock_path = resolve_daemon_socket_path(getattr(ns, "socket", None), env)
        report_file = (
            _Path(ns.report_file).expanduser()
            if ns.report_file
            else resolve_latest_report_path(state_dir)
        )
        rc = run_auto_daemon(
            state_dir=state_dir,
            socket_path=sock_path,
            interval_override=ns.interval,
            verify_busy=bool(ns.verify_busy),
            once=bool(ns.once),
            report_path=report_file,
            output_stream=sys.stdout,
            env=env,
        )
        return "", rc

    if sub == "doctor":
        doc_res = evaluate_auto_doctor(
            env=env,
            explicit_socket=getattr(ns, "socket", None),
            require_systemd=bool(ns.require_systemd),
            require_herdr=bool(ns.require_herdr),
        )
        return format_auto_doctor(doc_res, mode), (EXIT_OK if doc_res.ok else EXIT_DOMAIN)

    raise CliError(
        "UNKNOWN_COMMAND",
        f"Unsupported auto command {sub!r}.",
        "Run `hcmd auto --help`.",
        exit_code=EXIT_USAGE,
    )


if __name__ == "__main__":
    raise SystemExit(main())
