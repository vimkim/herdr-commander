"""Zero-token `/hcmd-auto` watcher daemon, periodic reporter, dashboard, and doctor."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from .auto_decider import run_auto_decide_cycle
from .auto_store import (
    AutoStore,
    acquire_daemon_lock,
    binding_key_for_space,
    format_epoch_hm,
    install_stop_signal_handlers,
    is_commander_self_space,
    resolve_auto_daemon_lock_path,
    resolve_auto_db_path,
    resolve_latest_report_path,
    resolve_reports_log_path,
)
from .config import load_commander_config, resolve_config_path, resolve_decider_selection
from .formatters import OutputMode, format_auto_report
from .herdr_client import (
    HerdrSocketClient,
    agent_prompt,
    list_handoff_files,
    load_handoff_state,
    notify_hermes,
    read_agent_transcript_lines,
    resolve_auto_audit_path,
    resolve_auto_state_path,
    resolve_executable,
    resolve_state_dir,
)
from .models import (
    DEFAULT_AUTO_DECIDE_INTERVAL,
    DEFAULT_AUTO_REPORT_INTERVAL,
    DEFAULT_ROTATE_PENDING_ACK_TIMEOUT,
    EXIT_USAGE,
    AutoDoctorCheck,
    AutoDoctorResult,
    AutoReportResult,
    AutoServeResult,
    AutoStatusResult,
    CliError,
    RebindResult,
    SpaceSnapshot,
)
from .orchestrate import (
    PromptAgentFn,
    SendKeysFn,
    compact_peek_text,
    execute_send,
    read_pane_with_fallback,
)
from .snapshot import (
    classify_agy_detection,
    classify_claude_detection,
    has_non_empty_prompt_buffer,
    parse_snapshot,
    parse_workspace_tabs,
    verify_agent_busy,
    verify_subtabs_agent_busy,
)

_BACKOFF_SCHEDULE = (2.0, 5.0, 10.0, 30.0)
_SYSTEMD_UNIT_NAME = "herdr-commander-auto.service"
_OPERATOR_QUEUE_POLL_SECONDS = 5.0
_IDLE_SYNC_INTERVAL_SECONDS = 30.0


def resolve_daemon_socket_path(explicit_socket: str | None, env: Mapping[str, str]) -> str:
    """Resolve Herdr Unix socket path even outside `HERDR_ENV=1` (e.g. systemd)."""
    if explicit_socket and explicit_socket.strip():
        return explicit_socket.strip()
    sock = env.get("HERDR_SOCKET_PATH", "").strip()
    if sock:
        return sock
    config_home = env.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    return str(Path(config_home).expanduser() / "herdr" / "herdr.sock")


def resolve_systemd_unit_path(env: Mapping[str, str]) -> Path:
    """Return expected path to the user-level systemd service unit."""
    config_home = env.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    return Path(config_home).expanduser() / "systemd" / "user" / _SYSTEMD_UNIT_NAME


def control_systemd_daemon(
    action: str,
    *,
    env: Mapping[str, str],
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str, str | None]:
    """Start or stop `herdr-commander-auto.service` via `systemctl --user`."""
    if action not in {"start", "stop"}:
        raise ValueError(f"Unsupported systemd daemon action: {action!r}")

    systemctl = shutil.which("systemctl", path=env.get("PATH"))
    if not systemctl:
        return "unavailable", "systemctl not found on PATH"

    unit_path = resolve_systemd_unit_path(env)
    if not unit_path.exists():
        return "unit_missing", f"systemd unit not found ({unit_path})"

    run_env = dict(env)
    try:
        probe = runner(
            [systemctl, "--user", "is-active", _SYSTEMD_UNIT_NAME],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            env=run_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "error", f"systemctl --user is-active failed: {exc}"

    is_active = probe.returncode == 0 and (probe.stdout or "").strip() == "active"
    if action == "start":
        if is_active:
            return "already_running", None
        try:
            proc = runner(
                [systemctl, "--user", "start", _SYSTEMD_UNIT_NAME],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
                env=run_env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return "error", f"systemctl --user start failed: {exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            return "error", detail
        return "started", None

    # action == "stop"
    if not is_active:
        return "already_stopped", None
    try:
        proc = runner(
            [systemctl, "--user", "stop", _SYSTEMD_UNIT_NAME],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            env=run_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "error", f"systemctl --user stop failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        return "error", detail
    return "stopped", None


def _write_text_atomic_file(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _collect_live_pane_ids(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    *,
    commander_workspace_id: str | None = None,
    commander_cwd: str | None = None,
) -> list[str]:
    pane_ids: list[str] = []
    for space in spaces:
        if space.deleted_hint or is_commander_self_space(
            space,
            commander_workspace_id=commander_workspace_id,
            commander_cwd=commander_cwd,
        ):
            continue
        for tab in parse_workspace_tabs(raw_snap, space.workspace_id):
            for pane in tab.panes:
                pane_ids.append(pane.pane_id)
    return pane_ids


def _fetch_blocked_snippets(
    raw_snap: dict[str, Any],
    spaces: Sequence[SpaceSnapshot],
    client: HerdrSocketClient,
    *,
    commander_workspace_id: str | None = None,
    commander_cwd: str | None = None,
) -> dict[str, str]:
    snippets: dict[str, str] = {}
    for space in spaces:
        if space.deleted_hint or is_commander_self_space(
            space,
            commander_workspace_id=commander_workspace_id,
            commander_cwd=commander_cwd,
        ):
            continue
        is_primary_blocked = space.attention == "blocked"
        is_subtab_blocked = space.sub_tabs.any_blocked
        if not (is_primary_blocked or is_subtab_blocked):
            continue
        target_pane_id: str | None = None
        has_agent = True
        target_agent_kind: str | None = None
        target_session_id: str | None = None
        target_cwd: str | None = None
        if is_primary_blocked and space.primary_pane is not None:
            target_pane_id = space.primary_pane.pane_id
            has_agent = space.primary_pane.agent_kind is not None
            target_agent_kind = space.primary_pane.agent_kind
            target_session_id = space.primary_pane.session_id
            target_cwd = space.primary_pane.cwd
        elif is_subtab_blocked:
            primary_id = space.primary_pane.pane_id if space.primary_pane else None
            for tab in parse_workspace_tabs(raw_snap, space.workspace_id):
                for pane in tab.panes:
                    if pane.pane_id != primary_id and pane.effective_status == "blocked":
                        target_pane_id = pane.pane_id
                        has_agent = pane.agent_kind is not None
                        target_agent_kind = pane.agent_kind
                        target_session_id = pane.session_id
                        target_cwd = pane.cwd
                        break
                if target_pane_id:
                    break
        if not target_pane_id:
            continue
        try:
            raw_text, _eff_src, _scr_hint, _warn = read_pane_with_fallback(
                target_pane_id,
                read_pane=lambda pid, *, has_agent, source="recent-unwrapped", lines=10: (
                    client.read_pane(
                        pid,
                        has_agent=has_agent,
                        source=source,
                        lines=lines,
                        timeout=3.0,
                    )
                ),
                has_agent=has_agent,
                source="recent-unwrapped",
                lines=10,
                agent_kind=target_agent_kind,
                agent_status="blocked",
                session_id=target_session_id,
                cwd=target_cwd,
                read_transcript_lines=read_agent_transcript_lines,
            )
            text, _ = compact_peek_text(raw_text, max_chars=400)
            if text.strip():
                snippets[space.workspace_id] = text.strip()
        except (CliError, ValueError, KeyError, TypeError):
            continue
    return snippets


def run_auto_daemon_cycle(
    store: AutoStore,
    client: HerdrSocketClient,
    *,
    self_workspace_id: str | None = None,
    verify_busy: bool = True,
    peek_blocked: bool = True,
    now_fn: Callable[[], float] = time.time,
) -> tuple[RebindResult, dict[str, Any], list[SpaceSnapshot]]:
    """Run one zero-token snapshot -> natural-key sync -> SQLite commit cycle."""
    cmd_ws, cmd_cwd = (
        (self_workspace_id, None) if self_workspace_id else store.get_commander_identity()
    )
    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=cmd_ws)
    if verify_busy:
        spaces = verify_agent_busy(spaces, client.read_detection)
        spaces = verify_subtabs_agent_busy(raw_snap, spaces, client.read_detection)
    snippets = (
        _fetch_blocked_snippets(
            raw_snap,
            spaces,
            client,
            commander_workspace_id=cmd_ws,
            commander_cwd=cmd_cwd,
        )
        if peek_blocked
        else {}
    )
    rebind = store.sync_live_spaces(
        spaces,
        blocked_snippets=snippets,
        source="daemon",
        now=now_fn(),
    )
    return rebind, raw_snap, spaces


def _reset_space_circuit_breaker(store: AutoStore, workspace_id: str, now: float) -> None:
    def _mut(state: Any) -> tuple[Any, list[dict[str, Any]], None]:
        spaces = dict(state.spaces_map())
        if workspace_id in spaces:
            sp = spaces[workspace_id]
            spaces[workspace_id] = type(sp)(
                workspace_id=sp.workspace_id,
                consecutive=0,
                tripped=False,
                last_action="operator_web_reset",
                last_reason="operator_command",
                last_outcome="reset",
                updated_at=now,
            )
            state = type(state)(
                schema_version=state.schema_version,
                max_consecutive=state.max_consecutive,
                max_pr_sync=state.max_pr_sync,
                updated_at=now,
                spaces=spaces,
                prs=state.prs_map(),
            )
        return state, None, None

    store.mutate_auto_state(_mut)


def process_pending_operator_commands(
    store: AutoStore,
    client: HerdrSocketClient,
    *,
    self_workspace_id: str | None = None,
    prompt_fn: PromptAgentFn = agent_prompt,
    send_keys: SendKeysFn | None = None,
    now: float | None = None,
    busy_timeout_seconds: float = 300.0,
) -> list[dict[str, Any]]:
    """Process queued web/operator commands with live Herdr and stale-label validation."""
    pending = store.list_operator_commands(status="pending", limit=20)
    if not pending:
        return []
    ts = time.time() if now is None else now
    outcomes: list[dict[str, Any]] = []

    send_queue: list[dict[str, Any]] = []
    for cmd in pending:
        if cmd["action"] == "resolve_only":
            dec_id = cmd.get("decision_id")
            if dec_id is not None:
                try:
                    store.resolve_decisions(
                        decision_id=int(dec_id),
                        note=cmd.get("message") or "resolved via web UI",
                        now=ts,
                    )
                except CliError as exc:
                    store.complete_operator_command(
                        cmd["id"], status="failed", error=exc.message, now=ts
                    )
                    outcomes.append({"id": cmd["id"], "status": "failed", "error": exc.message})
                    continue
            store.complete_operator_command(cmd["id"], status="dispatched", now=ts)
            store.record_audit_entry(
                {
                    "workspace_id": cmd.get("workspace_id"),
                    "action": "operator_resolve_only",
                    "reason": cmd.get("message") or "resolved via web UI",
                    "outcome": "resolved",
                    "policy": "operator-web",
                    "decision_id": dec_id,
                },
                source="operator-web",
                binding_key=cmd.get("binding_key"),
                label=cmd.get("expected_label"),
                now=ts,
            )
            outcomes.append({"id": cmd["id"], "status": "dispatched"})
        else:
            send_queue.append(cmd)

    if not send_queue:
        return outcomes

    cmd_ws, cmd_cwd = (
        (self_workspace_id, None) if self_workspace_id else store.get_commander_identity()
    )
    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=cmd_ws)
    spaces = verify_agent_busy(spaces, client.read_detection)
    spaces = verify_subtabs_agent_busy(raw_snap, spaces, client.read_detection)
    by_ws = {sp.workspace_id: sp for sp in spaces}

    for cmd in send_queue:
        cmd_id = int(cmd["id"])
        dec_id = cmd.get("decision_id")
        ws_id = cmd.get("workspace_id")
        bkey = cmd.get("binding_key")
        if dec_id is not None:
            dec_rec = store.get_decision(int(dec_id))
            if dec_rec is None or dec_rec.status != "open":
                dec_state = dec_rec.status if dec_rec is not None else "missing"
                err = f"decision_not_open:{dec_state}"
                store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
                store.record_audit_entry(
                    {
                        "workspace_id": ws_id,
                        "action": f"operator_{cmd['action']}",
                        "reason": err,
                        "outcome": "aborted_resolved",
                        "policy": "operator-web",
                        "decision_id": dec_id,
                    },
                    source="operator-web",
                    binding_key=bkey,
                    label=cmd.get("expected_label"),
                    now=ts,
                )
                outcomes.append({"id": cmd_id, "status": "failed", "error": err})
                continue
        if not ws_id and bkey:
            binding = store.get_space_binding(str(bkey))
            if binding is not None:
                ws_id = binding.workspace_id
        live_space = by_ws.get(str(ws_id)) if ws_id else None
        if live_space is None:
            err = "workspace_vanished"
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue
        if is_commander_self_space(
            live_space, commander_workspace_id=cmd_ws, commander_cwd=cmd_cwd
        ):
            err = "self_workspace"
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue
        if live_space.deleted_hint:
            err = "deleted_hint"
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue
        expected_label = (cmd.get("expected_label") or "").strip()
        current_label = (live_space.label or "").strip()
        if expected_label and current_label and expected_label != current_label:
            err = f"label_mismatch: expected {expected_label!r}, current {current_label!r}"
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            store.record_audit_entry(
                {
                    "workspace_id": live_space.workspace_id,
                    "action": f"operator_{cmd['action']}",
                    "reason": err,
                    "outcome": "aborted_stale",
                    "policy": "operator-web",
                    "decision_id": dec_id,
                },
                source="operator-web",
                binding_key=bkey,
                label=current_label,
                now=ts,
            )
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue

        pane = live_space.primary_pane
        if pane is None or pane.agent_kind is None:
            err = "no_agent"
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue
        if live_space.attention == "blocked" or pane.effective_status == "blocked":
            err = "agent_blocked_use_pane"
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue

        transient_reason: str | None = None
        if live_space.attention == "working" or pane.effective_status in {"working", "busy_bg"}:
            transient_reason = f"waiting: agent_{pane.effective_status}"
        elif live_space.sub_tabs.any_working:
            transient_reason = "waiting: subtabs_working"
        else:
            try:
                det_text = client.read_detection(pane.pane_id)
            except (CliError, OSError):
                det_text = ""
            if pane.agent_kind == "claude" and classify_claude_detection(det_text) == "claude_busy":
                transient_reason = "waiting: claude_busy"
            elif pane.agent_kind == "agy" and classify_agy_detection(det_text) == "agy_busy":
                transient_reason = "waiting: agy_busy"
            else:
                has_draft, _ = has_non_empty_prompt_buffer(det_text, pane.agent_kind)
                if has_draft:
                    transient_reason = "waiting: non_empty_prompt_buffer"

        if transient_reason is not None:
            if cmd["action"] == "accept_recommended":
                err = "aborted_space_working"
                store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
                store.record_audit_entry(
                    {
                        "workspace_id": live_space.workspace_id,
                        "action": f"operator_{cmd['action']}",
                        "reason": f"{err} ({transient_reason})",
                        "outcome": "aborted_stale",
                        "policy": "operator-web",
                        "decision_id": dec_id,
                    },
                    source="operator-web",
                    binding_key=bkey,
                    label=current_label,
                    now=ts,
                )
                outcomes.append({"id": cmd_id, "status": "failed", "error": err})
                continue
            if (ts - float(cmd["created_at"])) < busy_timeout_seconds:
                store.update_operator_command_note(cmd_id, error=transient_reason, now=ts)
                outcomes.append({"id": cmd_id, "status": "pending", "error": transient_reason})
            else:
                err = f"timeout:{transient_reason}"
                store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
                outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue

        try:
            execute_send(
                live_space,
                prompt=str(cmd["message"]),
                wait=False,
                timeout=30.0,
                force=False,
                dry_run=False,
                prompt_fn=prompt_fn,
                client=client,
                send_keys=send_keys,
            )
        except CliError as exc:
            err = exc.message[:200]
            store.complete_operator_command(cmd_id, status="failed", error=err, now=ts)
            store.record_audit_entry(
                {
                    "workspace_id": live_space.workspace_id,
                    "action": f"operator_{cmd['action']}",
                    "reason": err,
                    "outcome": "send_error",
                    "policy": "operator-web",
                    "decision_id": dec_id,
                },
                source="operator-web",
                binding_key=bkey,
                label=current_label or expected_label,
                now=ts,
            )
            outcomes.append({"id": cmd_id, "status": "failed", "error": err})
            continue

        store.complete_operator_command(cmd_id, status="dispatched", now=ts)
        if dec_id is not None:
            try:
                store.resolve_decisions(
                    decision_id=int(dec_id),
                    note=f"operator_web:{cmd['action']}",
                    now=ts,
                )
            except CliError:
                pass
        resolved_bkey = bkey or binding_key_for_space(live_space)
        try:
            store.set_space_paused(resolved_bkey, paused=False, reason=None, now=ts)
        except CliError:
            pass
        _reset_space_circuit_breaker(store, live_space.workspace_id, ts)
        try:
            store.mark_space_auto_sent(resolved_bkey, ts)
        except Exception:
            pass
        store.record_audit_entry(
            {
                "workspace_id": live_space.workspace_id,
                "action": f"operator_{cmd['action']}",
                "reason": str(cmd["message"])[:160],
                "outcome": "sent",
                "policy": "operator-web",
                "decision_id": dec_id,
            },
            source="operator-web",
            binding_key=resolved_bkey,
            label=current_label or expected_label,
            now=ts,
        )
        outcomes.append({"id": cmd_id, "status": "dispatched"})

    return outcomes


def check_stuck_rotation_handoffs(
    store: AutoStore,
    state_dir: Path,
    *,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = DEFAULT_ROTATE_PENDING_ACK_TIMEOUT,
    now: float | None = None,
    notify_fn: Callable[..., dict[str, Any]] = notify_hermes,
) -> list[dict[str, Any]]:
    """Escalate `pending_ack` rotation handoffs stuck longer than `timeout_seconds`."""
    ts = time.time() if now is None else now
    alerts: list[dict[str, Any]] = []
    open_decisions = store.list_decisions(status="open", limit=200)
    open_keys = {d.dedupe_key for d in open_decisions if d.dedupe_key}

    for path in list_handoff_files(state_dir):
        payload = load_handoff_state(path)
        if not isinstance(payload, dict):
            continue
        ws_id = str(payload.get("workspace_id") or path.stem)
        try:
            gen = int(payload.get("generation") or 1)
        except (TypeError, ValueError):
            gen = 1
        status = str(payload.get("status") or "").strip().lower()
        dedupe_key = f"rotate-stuck:{ws_id}:g{gen}"

        if status in ("completed", "failed"):
            if dedupe_key in open_keys:
                store.resolve_decisions(
                    dedupe_key=dedupe_key,
                    note=f"Rotation handoff {status}",
                    now=ts,
                )
            continue
        if status != "pending_ack":
            continue

        try:
            created_at = float(payload.get("created_at") or 0.0)
        except (TypeError, ValueError):
            continue
        age = ts - created_at
        if created_at <= 0 or age < timeout_seconds:
            continue

        already_open = dedupe_key in open_keys
        old_pane = str(payload.get("old_pane_id") or "?")
        new_pane = str(payload.get("new_pane_id") or "?")

        store.add_decision(
            summary=f"Commander rotation stuck in pending_ack ({ws_id} gen {gen}, {int(age)}s)",
            category="escalation",
            workspace_id=ws_id,
            recommendation=(
                f"Inspect successor pane {new_pane}; retire {old_pane} with "
                f"`hcmd rotate --ack {old_pane}` or restart Commander."
            ),
            detail=f"handoff={path} old_pane={old_pane} new_pane={new_pane}",
            dedupe_key=dedupe_key,
            now=ts,
        )
        if not already_open:
            store.record_activity_event(
                event_type="rotation_pending_ack_timeout",
                workspace_id=ws_id,
                summary=(
                    f"Rotation handoff stuck in pending_ack for {int(age)}s "
                    f"({old_pane} -> {new_pane})"
                ),
                source="daemon",
                now=ts,
            )
            if store.get_config().notify_enabled:
                try:
                    notify_fn(
                        dedupe_key=dedupe_key,
                        kind="escalation",
                        title=f"Commander rotation stuck ({ws_id} gen {gen})",
                        summary=f"pending_ack for {int(age)}s ({old_pane} -> {new_pane})",
                        question=(
                            f"Inspect successor pane {new_pane} and recover Commander rotation?"
                        ),
                        env=env,
                    )
                except Exception:
                    pass
        alerts.append(
            {
                "workspace_id": ws_id,
                "generation": gen,
                "age_seconds": round(age, 1),
                "old_pane_id": old_pane,
                "new_pane_id": new_pane,
                "dedupe_key": dedupe_key,
                "notified": not already_open,
            }
        )
    return alerts


def emit_periodic_report(
    store: AutoStore,
    *,
    report_path: Path,
    log_path: Path | None,
    stream: IO[str] | None,
    lock_path: Path,
    now: float | None = None,
    since_ts: float | None = None,
    mark_reported: bool = True,
    live_refreshed: bool = False,
) -> tuple[AutoReportResult, str]:
    """Build and write a human/markdown report to `latest-report.md`, log, and stream."""
    report = store.build_report(
        since_ts=since_ts,
        now=now,
        mark_reported=mark_reported,
        live_refreshed=live_refreshed,
        lock_path=lock_path,
    )
    rendered = format_auto_report(
        report,
        OutputMode(fmt="human", color=False, is_tty_stdout=False, is_tty_stderr=False),
    )
    _write_text_atomic_file(report_path, rendered + "\n", mode=0o600)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = format_epoch_hm(report.generated_at)
        divider = f"\n=== Report @ {stamp} ===\n"
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(divider + rendered + "\n")
            handle.flush()
    if stream is not None:
        stream.write(rendered + "\n")
        stream.flush()
    return report, rendered


def _sleep_interruptible(seconds: float, stop_event: threading.Event) -> None:
    stop_event.wait(timeout=max(0.0, seconds))


def run_auto_daemon(
    *,
    state_dir: Path,
    socket_path: str,
    interval_override: int | None = None,
    verify_busy: bool = True,
    once: bool = False,
    report_path: Path | None = None,
    output_stream: IO[str] | None = None,
    env: Mapping[str, str] | None = None,
    client_factory: Callable[[str], HerdrSocketClient] = HerdrSocketClient,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
) -> int:
    """Run the persistent zero-token Herdr watcher & periodic SQLite reporter."""
    if interval_override is not None and interval_override <= 0:
        raise CliError(
            "INVALID_INTERVAL",
            f"--interval must be a positive integer, got {interval_override!r}.",
            "Pass e.g. `--interval 600`.",
        )
    store = AutoStore(
        resolve_auto_db_path(state_dir),
        legacy_state_path=resolve_auto_state_path(state_dir),
        audit_jsonl_path=resolve_auto_audit_path(state_dir),
    )
    store.ensure_schema()
    lock_path = resolve_auto_daemon_lock_path(state_dir)
    target_report_path = report_path or resolve_latest_report_path(state_dir)
    log_path = resolve_reports_log_path(state_dir)
    env_map = env or os.environ
    self_ws = env_map.get("HERDR_WORKSPACE_ID") if env_map.get("HERDR_ENV") == "1" else None

    def _maybe_run_decider() -> None:
        cfg = store.get_config()
        if not cfg.auto_decide_enabled:
            return
        try:
            res = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env=env_map,
                dry_run=False,
                self_workspace_id=self_ws,
            )
            store.record_activity_event(
                event_type="auto_decide_tick",
                summary=(
                    f"Auto-decider tick: {res.candidate_count} candidate(s), "
                    f"llm_called={res.llm_called}, decisions={len(res.decisions)}"
                ),
                source="daemon",
            )
        except Exception as exc:
            err_msg = str(exc)[:220]
            store.record_activity_event(
                event_type="auto_decide_error",
                summary=f"Auto-decider cycle error: {err_msg}",
                source="daemon",
            )

    def _check_stuck_handoffs_safe() -> None:
        try:
            check_stuck_rotation_handoffs(store, state_dir, env=env_map)
        except Exception:
            pass

    def _process_operator_commands_safe() -> bool:
        try:
            res = process_pending_operator_commands(
                store,
                client,
                self_workspace_id=self_ws,
            )
            return bool(res)
        except (CliError, OSError):
            return False

    stop = stop_event or threading.Event()
    restore_signals = install_stop_signal_handlers(stop.set) if install_signals else (lambda: None)

    try:
        with acquire_daemon_lock(lock_path) as pid:
            store.set_daemon_heartbeat(pid=pid, herdr_connected=None)
            store.record_activity_event(
                event_type="daemon_started",
                summary=f"Auto daemon started (pid={pid})",
                source="daemon",
            )

            client = client_factory(socket_path)
            if once:
                live_ok = False
                try:
                    run_auto_daemon_cycle(
                        store,
                        client,
                        self_workspace_id=self_ws,
                        verify_busy=verify_busy,
                    )
                    store.set_daemon_heartbeat(pid=pid, herdr_connected=True)
                    live_ok = True
                except (CliError, OSError):
                    store.set_daemon_heartbeat(pid=pid, herdr_connected=False)
                if live_ok:
                    _process_operator_commands_safe()
                    _maybe_run_decider()
                _check_stuck_handoffs_safe()
                emit_periodic_report(
                    store,
                    report_path=target_report_path,
                    log_path=log_path,
                    stream=output_stream,
                    lock_path=lock_path,
                    mark_reported=True,
                    live_refreshed=live_ok,
                )
                store.set_daemon_heartbeat(pid=None, herdr_connected=live_ok)
                return 0

            def current_interval() -> int:
                if interval_override is not None:
                    return interval_override
                cfg = store.get_config()
                return max(5, cfg.report_interval_seconds or DEFAULT_AUTO_REPORT_INTERVAL)

            def current_decide_interval() -> int:
                if interval_override is not None:
                    return interval_override
                cfg = store.get_config()
                return max(5, cfg.decide_interval_seconds or DEFAULT_AUTO_DECIDE_INTERVAL)

            next_report_mono = time.monotonic() + current_interval()
            next_decide_mono = time.monotonic() + current_decide_interval()
            last_prune_mono = time.monotonic()
            last_full_sync_mono = 0.0
            last_raw_snap: dict[str, Any] = {}
            last_spaces: Sequence[SpaceSnapshot] = ()
            backoff_idx = 0

            while not stop.is_set():
                interval_sec = current_interval()
                decide_sec = current_decide_interval()
                now_mono = time.monotonic()
                if now_mono - last_prune_mono >= 3600.0:
                    store.prune_old_events()
                    last_prune_mono = now_mono

                processed_cmd = _process_operator_commands_safe()
                need_full_sync = (
                    processed_cmd
                    or not last_spaces
                    or (now_mono - last_full_sync_mono) >= _IDLE_SYNC_INTERVAL_SECONDS
                    or now_mono >= next_decide_mono
                    or now_mono >= next_report_mono
                )
                if need_full_sync:
                    try:
                        _, raw_snap, spaces = run_auto_daemon_cycle(
                            store,
                            client,
                            self_workspace_id=self_ws,
                            verify_busy=verify_busy,
                        )
                        last_raw_snap = raw_snap
                        last_spaces = spaces
                        last_full_sync_mono = time.monotonic()
                        store.set_daemon_heartbeat(pid=pid, herdr_connected=True)
                        backoff_idx = 0
                    except (CliError, OSError):
                        store.set_daemon_heartbeat(pid=pid, herdr_connected=False)
                        if time.monotonic() >= next_decide_mono:
                            next_decide_mono = time.monotonic() + current_decide_interval()
                        if time.monotonic() >= next_report_mono:
                            emit_periodic_report(
                                store,
                                report_path=target_report_path,
                                log_path=log_path,
                                stream=output_stream,
                                lock_path=lock_path,
                                mark_reported=True,
                                live_refreshed=False,
                            )
                            next_report_mono = time.monotonic() + current_interval()
                        delay = _BACKOFF_SCHEDULE[min(backoff_idx, len(_BACKOFF_SCHEDULE) - 1)]
                        backoff_idx += 1
                        wait_sec = min(
                            delay,
                            _OPERATOR_QUEUE_POLL_SECONDS,
                            max(0.5, next_report_mono - time.monotonic()),
                        )
                        _sleep_interruptible(wait_sec, stop)
                        continue
                else:
                    raw_snap = last_raw_snap
                    spaces = last_spaces
                    store.set_daemon_heartbeat(pid=pid, herdr_connected=True)

                if time.monotonic() >= next_decide_mono:
                    _maybe_run_decider()
                    next_decide_mono = time.monotonic() + decide_sec

                _check_stuck_handoffs_safe()

                if time.monotonic() >= next_report_mono:
                    emit_periodic_report(
                        store,
                        report_path=target_report_path,
                        log_path=log_path,
                        stream=output_stream,
                        lock_path=lock_path,
                        mark_reported=True,
                        live_refreshed=True,
                    )
                    next_report_mono = time.monotonic() + interval_sec

                cmd_ws, cmd_cwd = (self_ws, None) if self_ws else store.get_commander_identity()
                pane_ids = _collect_live_pane_ids(
                    raw_snap,
                    spaces,
                    commander_workspace_id=cmd_ws,
                    commander_cwd=cmd_cwd,
                )
                known_panes = set(pane_ids)
                deadline = min(
                    next_report_mono,
                    next_decide_mono,
                    time.monotonic() + _OPERATOR_QUEUE_POLL_SECONDS,
                )
                try:
                    last_sync_mono = 0.0
                    for _ev in client.subscribe_events(
                        pane_ids,
                        deadline=deadline,
                        stop_event=stop,
                    ):
                        if stop.is_set():
                            break
                        now_ev = time.monotonic()
                        if now_ev - last_sync_mono < 0.5:
                            _sleep_interruptible(min(0.5, max(0.0, deadline - now_ev)), stop)
                        if stop.is_set():
                            break
                        _, ev_snap, ev_spaces = run_auto_daemon_cycle(
                            store,
                            client,
                            self_workspace_id=self_ws,
                            verify_busy=verify_busy,
                        )
                        last_raw_snap = ev_snap
                        last_spaces = ev_spaces
                        last_full_sync_mono = time.monotonic()
                        last_sync_mono = time.monotonic()
                        store.set_daemon_heartbeat(pid=pid, herdr_connected=True)
                        _process_operator_commands_safe()
                        cmd_ws_ev, cmd_cwd_ev = (
                            (self_ws, None) if self_ws else store.get_commander_identity()
                        )
                        new_panes = set(
                            _collect_live_pane_ids(
                                ev_snap,
                                ev_spaces,
                                commander_workspace_id=cmd_ws_ev,
                                commander_cwd=cmd_cwd_ev,
                            )
                        )
                        if new_panes - known_panes:
                            # Re-subscribe so newly spawned worker panes send agent_status events.
                            break
                        if time.monotonic() >= next_decide_mono:
                            _maybe_run_decider()
                            next_decide_mono = time.monotonic() + current_decide_interval()
                            if time.monotonic() >= next_report_mono:
                                _check_stuck_handoffs_safe()
                                emit_periodic_report(
                                    store,
                                    report_path=target_report_path,
                                    log_path=log_path,
                                    stream=output_stream,
                                    lock_path=lock_path,
                                    mark_reported=True,
                                    live_refreshed=True,
                                )
                                next_report_mono = time.monotonic() + current_interval()
                            break
                        if time.monotonic() >= next_report_mono:
                            _check_stuck_handoffs_safe()
                            emit_periodic_report(
                                store,
                                report_path=target_report_path,
                                log_path=log_path,
                                stream=output_stream,
                                lock_path=lock_path,
                                mark_reported=True,
                                live_refreshed=True,
                            )
                            next_report_mono = time.monotonic() + current_interval()
                            break
                except (CliError, OSError):
                    store.set_daemon_heartbeat(pid=pid, herdr_connected=False)
                    if not stop.is_set():
                        _sleep_interruptible(1.0, stop)

                if not stop.is_set() and time.monotonic() >= next_decide_mono:
                    _maybe_run_decider()
                    next_decide_mono = time.monotonic() + current_decide_interval()

                if not stop.is_set() and time.monotonic() >= next_report_mono:
                    _check_stuck_handoffs_safe()
                    emit_periodic_report(
                        store,
                        report_path=target_report_path,
                        log_path=log_path,
                        stream=output_stream,
                        lock_path=lock_path,
                        mark_reported=True,
                        live_refreshed=True,
                    )
                    next_report_mono = time.monotonic() + current_interval()

            store.record_activity_event(
                event_type="daemon_stopped",
                summary="Auto daemon stopped gracefully",
                source="daemon",
            )
            store.set_daemon_heartbeat(pid=None, herdr_connected=None)
            return 0
    finally:
        restore_signals()


def run_auto_dashboard(
    *,
    state_dir: Path,
    socket_path: str | None,
    interval: int = DEFAULT_AUTO_REPORT_INTERVAL,
    live: bool = True,
    clear_screen: bool = True,
    once: bool = False,
    output_stream: IO[str],
    env: Mapping[str, str] | None = None,
    client_factory: Callable[[str], HerdrSocketClient] = HerdrSocketClient,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
) -> int:
    """Zero-token periodic terminal dashboard for `--launcher shell` tabs."""
    if interval <= 0:
        raise CliError(
            "INVALID_INTERVAL",
            f"--interval must be a positive integer, got {interval!r}.",
            "Pass e.g. `--interval 600`.",
        )
    store = AutoStore(
        resolve_auto_db_path(state_dir),
        legacy_state_path=resolve_auto_state_path(state_dir),
    )
    store.ensure_schema()
    lock_path = resolve_auto_daemon_lock_path(state_dir)
    self_ws = (env or {}).get("HERDR_WORKSPACE_ID") if (env or {}).get("HERDR_ENV") == "1" else None

    stop = stop_event or threading.Event()
    restore_signals = install_stop_signal_handlers(stop.set) if install_signals else (lambda: None)
    try:
        while not stop.is_set():
            refreshed = False
            if live and socket_path:
                try:
                    client = client_factory(socket_path)
                    run_auto_daemon_cycle(
                        store,
                        client,
                        self_workspace_id=self_ws,
                        verify_busy=True,
                    )
                    refreshed = True
                except (CliError, OSError):
                    refreshed = False
            report = store.build_report(
                mark_reported=False,
                live_refreshed=refreshed,
                lock_path=lock_path,
            )
            rendered = format_auto_report(
                report,
                OutputMode(fmt="human", color=False, is_tty_stdout=False, is_tty_stderr=False),
            )
            if clear_screen and hasattr(output_stream, "isatty") and output_stream.isatty():
                output_stream.write("\033[2J\033[H")
            else:
                output_stream.write("\n")
            output_stream.write(rendered + "\n")
            output_stream.flush()
            if once:
                return 0
            stop.wait(timeout=float(interval))
        return 0
    finally:
        restore_signals()


def evaluate_auto_doctor(
    *,
    env: Mapping[str, str],
    explicit_socket: str | None = None,
    require_systemd: bool = False,
    require_herdr: bool = False,
    client_factory: Callable[[str], HerdrSocketClient] = HerdrSocketClient,
) -> AutoDoctorResult:
    """Verify SQLite WAL health, writable state dir, CLI path, Herdr socket, and systemd unit."""
    state_dir = resolve_state_dir(env)
    db_path = resolve_auto_db_path(state_dir)
    sock_path = resolve_daemon_socket_path(explicit_socket, env)
    checks: list[AutoDoctorCheck] = []

    # 1. State directory writability
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        probe = state_dir / f".doctor-probe-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        checks.append(
            AutoDoctorCheck(
                name="state_dir",
                ok=True,
                required=True,
                detail=f"writable ({state_dir})",
            )
        )
    except OSError as exc:
        checks.append(
            AutoDoctorCheck(
                name="state_dir",
                ok=False,
                required=True,
                detail=f"not writable ({state_dir}): {exc}",
                remedy=f"Check permissions on {state_dir}.",
            )
        )

    # 2. SQLite WAL health
    auto_cfg = None
    try:
        store = AutoStore(db_path, legacy_state_path=resolve_auto_state_path(state_dir))
        store.ensure_schema()
        wal_ok, j_mode, q_msg = store.quick_check()
        if wal_ok:
            auto_cfg = store.get_config()
        checks.append(
            AutoDoctorCheck(
                name="sqlite_wal",
                ok=wal_ok,
                required=True,
                detail=f"journal_mode={j_mode}, quick_check={q_msg}",
                remedy=None if wal_ok else f"Inspect SQLite DB at {db_path}.",
            )
        )
    except Exception as exc:
        checks.append(
            AutoDoctorCheck(
                name="sqlite_wal",
                ok=False,
                required=True,
                detail=f"SQLite error: {exc}",
                remedy=f"Inspect SQLite DB permissions or corruption at {db_path}.",
            )
        )

    # 2b. TOML config (`~/.config/herdr-commander/config.toml`)
    cfg_path = resolve_config_path(env)
    cmd_cfg = None
    try:
        cmd_cfg = load_commander_config(env, config_path=cfg_path)
        checks.append(
            AutoDoctorCheck(
                name="config_toml",
                ok=True,
                required=True,
                detail=(
                    f"{cmd_cfg.config_path} (loaded, decider={cmd_cfg.decider_launcher}, "
                    f"rotate={cmd_cfg.rotate_launcher})"
                    if cmd_cfg.exists
                    else f"{cmd_cfg.config_path} (not created; using defaults)"
                ),
            )
        )
    except CliError as exc:
        checks.append(
            AutoDoctorCheck(
                name="config_toml",
                ok=False,
                required=True,
                detail=exc.message,
                remedy=exc.fix,
            )
        )

    # 3. `hcmd` binary discoverable on PATH
    hcmd_bin = shutil.which("hcmd", path=env.get("PATH"))
    checks.append(
        AutoDoctorCheck(
            name="hcmd_bin",
            ok=hcmd_bin is not None,
            required=True,
            detail=hcmd_bin or "not found on PATH",
            remedy=None if hcmd_bin else "Run `just sync` from main checkout.",
        )
    )

    # 3b. Configured decider launcher and `hermes-notify` binaries
    if cmd_cfg is not None:
        try:
            decider_spec, _, _, _src = resolve_decider_selection(
                cmd_cfg,
                stored_launcher=auto_cfg.decide_launcher if auto_cfg is not None else None,
                stored_model=auto_cfg.decide_model if auto_cfg is not None else None,
                env=env,
                executable_resolver=lambda exe: resolve_executable(exe, env),
            )
            decider_bin = resolve_executable(decider_spec.executable, env)
            checks.append(
                AutoDoctorCheck(
                    name="decider_launcher_bin",
                    ok=decider_bin is not None,
                    required=False,
                    detail=(
                        f"{decider_spec.name} ({decider_spec.protocol}) -> {decider_bin}"
                        if decider_bin
                        else (
                            f"{decider_spec.name} ({decider_spec.protocol}): "
                            f"{decider_spec.executable!r} not found on PATH or local bin dirs"
                        )
                    ),
                    remedy=(
                        None
                        if decider_bin
                        else (
                            "Install a supported CLI (claude, codex, agy, or ay) or configure "
                            f"`[llm.launchers.<name>]` in {cmd_cfg.config_path}."
                            if _src == "auto"
                            else (
                                f"Ensure `{decider_spec.executable}` is installed or update "
                                f"{cmd_cfg.config_path}."
                            )
                        )
                    ),
                )
            )
        except CliError as exc:
            checks.append(
                AutoDoctorCheck(
                    name="decider_launcher_bin",
                    ok=False,
                    required=False,
                    detail=exc.message,
                    remedy=exc.fix,
                )
            )
    hermes_bin = resolve_executable("hermes-notify", env)
    checks.append(
        AutoDoctorCheck(
            name="hermes_notify_bin",
            ok=hermes_bin is not None,
            required=False,
            detail=hermes_bin or "not found on PATH or ~/.local/bin",
            remedy=(
                None
                if hermes_bin
                else "Install `hermes-notify` in ~/.local/bin for Discord escalations."
            ),
        )
    )

    # 4. Herdr socket reachability
    herdr_ok = False
    herdr_detail = f"unreachable ({sock_path})"
    if Path(sock_path).exists():
        try:
            snap = client_factory(sock_path).snapshot(timeout=2.0)
            ws_list = snap.get("workspaces")
            ws_count = len(ws_list) if isinstance(ws_list, list) else 0
            herdr_ok = True
            herdr_detail = f"connected ({sock_path}, workspaces={ws_count})"
        except (CliError, OSError) as exc:
            herdr_detail = f"error ({sock_path}): {exc}"
    checks.append(
        AutoDoctorCheck(
            name="herdr_socket",
            ok=herdr_ok,
            required=require_herdr,
            detail=herdr_detail,
            remedy=None
            if herdr_ok
            else "Start Herdr server or pass `--socket <path>` (daemon retries automatically).",
        )
    )

    # 5. systemd --user & service unit & linger
    unit_path = resolve_systemd_unit_path(env)
    systemctl = shutil.which("systemctl", path=env.get("PATH"))
    unit_exists = unit_path.exists()
    systemd_ok = False
    systemd_detail = "systemctl not found"
    if systemctl:
        try:
            proc = subprocess.run(
                [systemctl, "--user", "is-enabled", _SYSTEMD_UNIT_NAME],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            enabled_str = (proc.stdout or proc.stderr).strip() or f"exit={proc.returncode}"
            systemd_ok = unit_exists
            unit_tag = "present" if unit_exists else "missing"
            systemd_detail = f"unit={unit_tag} ({unit_path}), state={enabled_str}"
        except (OSError, subprocess.SubprocessError) as exc:
            systemd_detail = f"systemctl --user probe failed: {exc}"
    checks.append(
        AutoDoctorCheck(
            name="systemd_unit",
            ok=systemd_ok,
            required=require_systemd,
            detail=systemd_detail,
            remedy=None if systemd_ok else "Run `just daemon::setup` to render the systemd unit.",
        )
    )

    overall_ok = all(chk.ok for chk in checks if chk.required)
    return AutoDoctorResult(
        ok=overall_ok,
        db_path=str(db_path),
        socket_path=sock_path,
        checks=tuple(checks),
    )


def run_auto_serve_cycle(
    *,
    store: AutoStore,
    lock_path: Path,
    state_dir: Path,
    env: Mapping[str, str],
    interval: int = DEFAULT_AUTO_REPORT_INTERVAL,
    immediate: bool = False,
    follow_daemon: bool = True,
    wake_on_decision: bool = True,
    cursor_name: str = "default",
    no_advance: bool = False,
    no_live: bool = False,
    socket_path: str | None = None,
    self_workspace_id: str | None = None,
    poll_interval: float = 2.0,
    client_factory: Callable[[str], HerdrSocketClient] = HerdrSocketClient,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
    mono_fn: Callable[[], float] = time.monotonic,
) -> AutoServeResult:
    """Wait for the next daemon tick / new decision / interval and return a monitoring frame."""
    if interval <= 0:
        raise CliError(
            "INVALID_INTERVAL",
            f"--interval must be a positive integer, got {interval!r}.",
            "Pass e.g. `--interval 600`.",
            exit_code=EXIT_USAGE,
        )
    if poll_interval <= 0:
        raise CliError(
            "INVALID_TIMEOUT",
            f"--poll-interval must be positive, got {poll_interval!r}.",
            "Pass e.g. `--poll-interval 2`.",
            exit_code=EXIT_USAGE,
        )

    clean_cursor = (cursor_name or "default").strip() or "default"
    prev_seen_ts, prev_max_dec_id = store.get_serve_watermark(clean_cursor)

    base_daemon = store.get_daemon_health(lock_path=lock_path)
    base_report_at = base_daemon.last_report_at or 0.0
    base_open = store.list_decisions(status="open", limit=200)
    base_max_open_id = max((d.id for d in base_open), default=0)

    if immediate:
        reason = "immediate"
        waited = 0.0
    else:
        start_mono = mono_fn()
        deadline = start_mono + float(interval)
        reason = "interval"
        while True:
            remaining = deadline - mono_fn()
            if remaining <= 0:
                break
            sleep_fn(min(float(poll_interval), remaining))
            cur_daemon_poll = store.get_daemon_health(lock_path=lock_path)
            if follow_daemon and (cur_daemon_poll.last_report_at or 0.0) > base_report_at:
                reason = "daemon_tick"
                break
            if wake_on_decision:
                cur_open = store.list_decisions(status="open", limit=200)
                cur_max_open_id = max((d.id for d in cur_open), default=0)
                if cur_max_open_id > base_max_open_id:
                    reason = "new_decision"
                    break
        waited = max(0.0, mono_fn() - start_mono)

    cur_daemon = store.get_daemon_health(lock_path=lock_path)
    live_refreshed = False
    if not no_live and reason != "daemon_tick" and socket_path:
        try:
            run_auto_daemon_cycle(
                store,
                client_factory(socket_path),
                self_workspace_id=self_workspace_id,
                verify_busy=True,
            )
            live_refreshed = True
        except (CliError, OSError):
            live_refreshed = False

    report = store.build_report(
        since_ts=prev_seen_ts,
        mark_reported=False,
        live_refreshed=live_refreshed,
        lock_path=lock_path,
    )
    if prev_seen_ts is None and prev_max_dec_id == 0:
        new_decisions = report.open_decisions
    else:
        new_decisions = tuple(d for d in report.open_decisions if d.id > prev_max_dec_id)

    if not no_advance:
        next_max_id = max([prev_max_dec_id, *(d.id for d in report.open_decisions)])
        store.set_serve_watermark(
            clean_cursor,
            seen_ts=now_fn(),
            last_decision_id=next_max_id,
        )

    db_cfg = store.get_config()
    try:
        cmd_cfg = load_commander_config(env)
        spec, eff_model, _, src = resolve_decider_selection(
            cmd_cfg,
            stored_launcher=db_cfg.decide_launcher,
            stored_model=db_cfg.decide_model,
            env=env,
            executable_resolver=lambda exe: resolve_executable(exe, env),
        )
        eff_launcher = spec.name
    except CliError:
        eff_launcher = db_cfg.decide_launcher or "auto"
        src = "default"
        eff_model = db_cfg.decide_model or None

    eff_mode = AutoStatusResult(
        state=store.load_auto_state(),
        state_path="",
        audit_path="",
        config=db_cfg,
        daemon=cur_daemon,
    ).effective_mode()

    return AutoServeResult(
        reason=reason,
        waited_seconds=waited,
        interval_seconds=int(interval),
        effective_mode=eff_mode,
        auto_decide=bool(db_cfg.auto_decide_enabled),
        daemon_running=bool(cur_daemon.running),
        decider_launcher=eff_launcher,
        decider_launcher_source=src,
        effective_decide_model=eff_model,
        daemon=cur_daemon,
        report=report,
        new_decisions=new_decisions,
        latest_report_path=str(resolve_latest_report_path(state_dir)),
        cursor_name=clean_cursor,
    )
