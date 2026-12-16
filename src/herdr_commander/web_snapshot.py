"""Read-only SQLite WAL and config snapshot loader for the `hcmd auto` status site."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .auto_store import (
    _is_pid_alive,
    _probe_lock_pid,
    resolve_auto_daemon_lock_path,
    resolve_auto_db_path,
)
from .config import load_commander_config, resolve_config_path, resolve_decider_selection
from .herdr_client import resolve_executable, resolve_state_dir
from .models import (
    ATTENTION_ORDER,
    DEFAULT_AUTO_DECIDE_INTERVAL,
    DEFAULT_AUTO_DECIDE_MODEL,
    DEFAULT_AUTO_MAX_AUTO_ACCEPT,
    DEFAULT_AUTO_MAX_CONSECUTIVE,
    DEFAULT_AUTO_MAX_PR_SYNC,
    DEFAULT_AUTO_REPORT_INTERVAL,
    DEFAULT_AUTO_USER_COOLDOWN,
    CliError,
)

_DECISION_CATEGORY_ORDER: dict[str, int] = {
    "blocked": 0,
    "approval": 1,
    "decision": 2,
    "escalation": 3,
}


def default_web_paths(env: Mapping[str, str] | None = None) -> tuple[Path, Path]:
    """Return `(db_path, lock_path)` from XDG state environment."""
    env_map = env if env is not None else os.environ
    state_dir = resolve_state_dir(env_map)
    return resolve_auto_db_path(state_dir), resolve_auto_daemon_lock_path(state_dir)


@contextmanager
def _connect_readonly(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open `auto.db` strictly read-only without creating or locking for write."""
    resolved = db_path.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        yield conn
    finally:
        conn.close()


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None and str(value).strip() != "" else default
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None and str(value).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM meta").fetchall()
    return {str(row["key"]): str(row["value"]) for row in rows}


def _read_config(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM auto_config WHERE id = 1").fetchone()
    if row is None:
        return {
            "enabled": False,
            "auto_decide_enabled": False,
            "report_interval_seconds": DEFAULT_AUTO_REPORT_INTERVAL,
            "decide_interval_seconds": DEFAULT_AUTO_DECIDE_INTERVAL,
            "decide_launcher": None,
            "decide_model": DEFAULT_AUTO_DECIDE_MODEL,
            "user_cooldown_seconds": DEFAULT_AUTO_USER_COOLDOWN,
            "max_consecutive_auto_accept": DEFAULT_AUTO_MAX_AUTO_ACCEPT,
            "notify_enabled": True,
            "wake_policy": "all",
            "rotate_model": None,
            "rotate_effort": None,
            "updated_at": 0.0,
        }
    return {
        "enabled": bool(row["enabled"]),
        "auto_decide_enabled": bool(row["auto_decide_enabled"]),
        "report_interval_seconds": int(row["report_interval_seconds"]),
        "decide_interval_seconds": int(row["decide_interval_seconds"]),
        "decide_launcher": str(row["decide_launcher"]) if row["decide_launcher"] else None,
        "decide_model": (
            str(row["decide_model"])
            if row["decide_model"] is not None
            else DEFAULT_AUTO_DECIDE_MODEL
        ),
        "user_cooldown_seconds": int(row["user_cooldown_seconds"]),
        "max_consecutive_auto_accept": int(row["max_consecutive_auto_accept"]),
        "notify_enabled": bool(row["notify_enabled"]),
        "wake_policy": str(row["wake_policy"]),
        "rotate_model": row["rotate_model"],
        "rotate_effort": row["rotate_effort"],
        "updated_at": round(float(row["updated_at"]), 3),
    }


def _resolve_launcher_info(
    db_config: Mapping[str, Any] | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    env_map = env if env is not None else os.environ
    stored_launcher = (
        str(db_config["decide_launcher"])
        if db_config and db_config.get("decide_launcher")
        else None
    )
    stored_model = (
        str(db_config["decide_model"]) if db_config and db_config.get("decide_model") else None
    )
    try:
        cmd_cfg = load_commander_config(env_map)
        spec, eff_model, _, eff_src = resolve_decider_selection(
            cmd_cfg,
            stored_launcher=stored_launcher,
            stored_model=stored_model,
            env=env_map,
            executable_resolver=lambda exe: resolve_executable(exe, env_map),
        )
        return {
            "config_path": cmd_cfg.config_path,
            "decider_launcher": spec.name,
            "decider_launcher_source": eff_src,
            "effective_decide_model": eff_model or "",
            "rotate_launcher": cmd_cfg.rotate_launcher,
        }
    except CliError:
        return {
            "config_path": str(resolve_config_path(env_map)),
            "decider_launcher": None,
            "decider_launcher_source": None,
            "effective_decide_model": stored_model or "",
            "rotate_launcher": None,
        }


def _read_daemon_health(
    conn: sqlite3.Connection,
    meta: Mapping[str, str],
    db_path: Path,
    lock_path: Path | None,
) -> dict[str, Any]:
    journal_row = conn.execute("PRAGMA journal_mode").fetchone()
    journal_mode = str(journal_row[0]).lower() if journal_row else "unknown"
    pid_raw = meta.get("daemon_pid", "").strip()
    pid = int(pid_raw) if pid_raw.isdigit() else None
    running = False
    if lock_path is not None:
        locked, lock_pid = _probe_lock_pid(lock_path)
        if locked:
            running = True
            if lock_pid is not None:
                pid = lock_pid
    if not running and pid is not None and lock_path is None:
        running = _is_pid_alive(pid)

    hb = _safe_float(meta.get("daemon_heartbeat_at"))
    last_rep = _safe_float(meta.get("last_report_at"))
    last_dec = _safe_float(meta.get("last_decide_at"))
    hc_raw = meta.get("daemon_herdr_connected")
    herdr_conn = None if hc_raw is None else (hc_raw == "1")
    return {
        "running": running,
        "pid": pid if running else None,
        "herdr_connected": herdr_conn,
        "last_heartbeat_at": round(hb, 3) if hb is not None else None,
        "last_report_at": round(last_rep, 3) if last_rep is not None else None,
        "last_decide_at": round(last_dec, 3) if last_dec is not None else None,
        "last_decide_summary": meta.get("last_decide_summary") or None,
        "commander_workspace_id": meta.get("commander_workspace_id") or None,
        "commander_cwd": meta.get("commander_cwd") or None,
        "db_path": str(db_path),
        "journal_mode": journal_mode,
    }


def _compute_effective_mode(cfg: Mapping[str, Any] | None, running: bool) -> str:
    if cfg is None:
        return "watch_only" if running else "off"
    enabled = bool(cfg.get("enabled"))
    decide = bool(cfg.get("auto_decide_enabled"))
    if enabled and decide and running:
        return "full"
    if enabled and not decide and running:
        return "watch_only"
    if (enabled or decide) and not running:
        return "configured_daemon_stopped"
    if not enabled and not decide and running:
        return "daemon_running_disabled"
    return "off"


def _opt_col(row: sqlite3.Row, name: str) -> Any:
    return row[name] if name in row.keys() else None


def _decision_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    tracker_id = _opt_col(row, "tracker_id")
    return {
        "id": int(row["id"]),
        "dedupe_key": row["dedupe_key"],
        "binding_key": row["binding_key"],
        "workspace_id": row["workspace_id"],
        "label": row["label"],
        "cwd": row["cwd"],
        "ticket": _opt_col(row, "ticket"),
        "pr_number": row["pr_number"],
        "tracker_id": int(tracker_id) if tracker_id is not None else None,
        "category": str(row["category"]),
        "summary": str(row["summary"]),
        "recommendation": row["recommendation"],
        "detail": row["detail"],
        "status": str(row["status"]),
        "resolution_note": row["resolution_note"],
        "created_at": round(float(row["created_at"]), 3),
        "updated_at": round(float(row["updated_at"]), 3),
        "resolved_at": (
            round(float(row["resolved_at"]), 3) if row["resolved_at"] is not None else None
        ),
        "last_reported_at": (
            round(float(row["last_reported_at"]), 3)
            if row["last_reported_at"] is not None
            else None
        ),
    }


def _query_decisions(
    conn: sqlite3.Connection,
    *,
    status: str = "open",
    category: str | None = None,
    workspace_id: str | None = None,
    scope: str = "live",
    limit: int = 100,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    live_rows = conn.execute(
        "SELECT binding_key, workspace_id FROM space_bindings WHERE workspace_id IS NOT NULL"
    ).fetchall()
    live_ws = {str(r["workspace_id"]) for r in live_rows if r["workspace_id"]}
    live_bk = {str(r["binding_key"]) for r in live_rows if r["binding_key"]}

    clauses: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    if category and category != "all":
        clauses.append("category = ?")
        params.append(category)
    if workspace_id:
        clauses.append("workspace_id = ?")
        params.append(workspace_id)
    if scope == "live":
        clauses.append(
            "EXISTS (SELECT 1 FROM space_bindings sb WHERE sb.workspace_id IS NOT NULL "
            "AND (sb.workspace_id = decisions.workspace_id "
            "OR sb.binding_key = decisions.binding_key))"
        )
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM decisions {where} ORDER BY updated_at DESC, id DESC LIMIT ?"
    rows = conn.execute(sql, (*params, max(1, min(limit, 500)))).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = _decision_to_dict(row)
        ws = item["workspace_id"]
        bk = item["binding_key"]
        item["live"] = bool((ws and ws in live_ws) or (bk and bk in live_bk))
        items.append(item)
    items.sort(
        key=lambda d: (
            0 if d["status"] == "open" else 1,
            _DECISION_CATEGORY_ORDER.get(d["category"], 9),
            -d["updated_at"],
            -d["id"],
        )
    )

    counts_rows = conn.execute(
        """
        SELECT
            status,
            category,
            EXISTS (
                SELECT 1 FROM space_bindings sb
                WHERE sb.workspace_id IS NOT NULL
                  AND (sb.workspace_id = decisions.workspace_id
                       OR sb.binding_key = decisions.binding_key)
            ) AS is_live,
            COUNT(*) AS cnt
        FROM decisions
        GROUP BY status, category, is_live
        """
    ).fetchall()
    by_category: dict[str, int] = {"blocked": 0, "approval": 0, "decision": 0, "escalation": 0}
    live_by_category: dict[str, int] = {
        "blocked": 0,
        "approval": 0,
        "decision": 0,
        "escalation": 0,
    }
    open_total = 0
    open_live_total = 0
    resolved_total = 0
    for r in counts_rows:
        cnt = int(r["cnt"])
        if r["status"] == "open":
            open_total += cnt
            cat = str(r["category"])
            by_category[cat] = by_category.get(cat, 0) + cnt
            if bool(r["is_live"]):
                open_live_total += cnt
                live_by_category[cat] = live_by_category.get(cat, 0) + cnt
        else:
            resolved_total += cnt
    return items, {
        "open_total": open_total,
        "open_live_total": open_live_total,
        "open_offline_total": open_total - open_live_total,
        "resolved_total": resolved_total,
        "open_by_category": by_category,
        "open_live_by_category": live_by_category,
    }


def _query_spaces(
    conn: sqlite3.Connection,
    meta: Mapping[str, str],
    *,
    scope: str = "live",
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    max_consecutive = _safe_int(meta.get("cb_max_consecutive"), DEFAULT_AUTO_MAX_CONSECUTIVE)
    cb_rows = conn.execute("SELECT * FROM circuit_breaker_spaces").fetchall()
    cb_by_ws: dict[str, sqlite3.Row] = {str(r["workspace_id"]): r for r in cb_rows}

    where = "WHERE workspace_id IS NOT NULL" if scope == "live" else ""
    binding_rows = conn.execute(
        f"SELECT * FROM space_bindings {where} ORDER BY last_seen_at DESC"
    ).fetchall()

    spaces: list[dict[str, Any]] = []
    seen_ws: set[str] = set()
    for row in binding_rows:
        ws_id = row["workspace_id"]
        cb = cb_by_ws.get(str(ws_id)) if ws_id else None
        if ws_id:
            seen_ws.add(str(ws_id))
        tracker_id = _opt_col(row, "tracker_id")
        spaces.append(
            {
                "binding_key": str(row["binding_key"]),
                "workspace_id": ws_id,
                "pane_id": row["pane_id"],
                "label": row["label"],
                "cwd": row["cwd"],
                "ticket": _opt_col(row, "ticket"),
                "pr_number": row["pr_number"],
                "tracker_id": int(tracker_id) if tracker_id is not None else None,
                "live": ws_id is not None,
                "attention": row["attention"],
                "agent_kind": row["agent_kind"],
                "agent_status": row["agent_status"],
                "subtabs_working": int(row["subtabs_working"] or 0),
                "subtabs_blocked": int(row["subtabs_blocked"] or 0),
                "paused": bool(row["paused"]),
                "excluded": bool(row["excluded"]),
                "pause_reason": row["pause_reason"],
                "last_handled_action": row["last_handled_action"],
                "last_auto_sent_at": (
                    round(float(row["last_auto_sent_at"]), 3)
                    if row["last_auto_sent_at"] is not None
                    else None
                ),
                "last_user_activity_at": (
                    round(float(row["last_user_activity_at"]), 3)
                    if row["last_user_activity_at"] is not None
                    else None
                ),
                "last_seen_at": round(float(row["last_seen_at"]), 3),
                "updated_at": round(float(row["updated_at"]), 3),
                "consecutive": int(cb["consecutive"]) if cb is not None else 0,
                "max_consecutive": max_consecutive,
                "tripped": bool(cb["tripped"]) if cb is not None else False,
                "cb_last_action": cb["last_action"] if cb is not None else None,
                "cb_last_reason": cb["last_reason"] if cb is not None else None,
                "cb_last_outcome": cb["last_outcome"] if cb is not None else None,
                "cb_updated_at": (round(float(cb["updated_at"]), 3) if cb is not None else None),
            }
        )

    if scope == "all":
        for ws_id, cb in sorted(cb_by_ws.items()):
            if ws_id in seen_ws:
                continue
            spaces.append(
                {
                    "binding_key": cb["binding_key"] or f"ws:{ws_id}",
                    "workspace_id": ws_id,
                    "pane_id": None,
                    "label": None,
                    "cwd": None,
                    "ticket": None,
                    "pr_number": None,
                    "tracker_id": None,
                    "live": False,
                    "attention": None,
                    "agent_kind": None,
                    "agent_status": None,
                    "subtabs_working": 0,
                    "subtabs_blocked": 0,
                    "paused": False,
                    "excluded": False,
                    "pause_reason": None,
                    "last_handled_action": None,
                    "last_auto_sent_at": None,
                    "last_user_activity_at": None,
                    "last_seen_at": round(float(cb["updated_at"]), 3),
                    "updated_at": round(float(cb["updated_at"]), 3),
                    "consecutive": int(cb["consecutive"]),
                    "max_consecutive": max_consecutive,
                    "tripped": bool(cb["tripped"]),
                    "cb_last_action": cb["last_action"],
                    "cb_last_reason": cb["last_reason"],
                    "cb_last_outcome": cb["last_outcome"],
                    "cb_updated_at": round(float(cb["updated_at"]), 3),
                }
            )

    spaces.sort(
        key=lambda s: (
            0 if s["live"] else 1,
            ATTENTION_ORDER.get(str(s["attention"] or "unknown"), 9),
            0 if (s["tripped"] or s["paused"]) else 1,
            str(s["label"] or s["workspace_id"] or s["binding_key"]).lower(),
        )
    )

    live_rows = conn.execute(
        "SELECT attention, paused, excluded, workspace_id FROM space_bindings "
        "WHERE workspace_id IS NOT NULL"
    ).fetchall()
    live_total = len(live_rows)
    working_count = sum(1 for r in live_rows if r["attention"] == "working")
    blocked_count = sum(1 for r in live_rows if r["attention"] == "blocked")
    done_count = sum(1 for r in live_rows if r["attention"] == "done")
    paused_count = sum(1 for r in live_rows if bool(r["paused"]))
    excluded_count = sum(1 for r in live_rows if bool(r["excluded"]))
    tripped_spaces = sum(1 for r in cb_rows if bool(r["tripped"]))
    return spaces, {
        "live_spaces": live_total,
        "working_spaces": working_count,
        "blocked_spaces": blocked_count,
        "done_spaces": done_count,
        "paused_spaces": paused_count,
        "excluded_spaces": excluded_count,
        "tripped_spaces": tripped_spaces,
    }


def _query_prs(conn: sqlite3.Connection, meta: Mapping[str, str]) -> list[dict[str, Any]]:
    max_pr_sync = _safe_int(meta.get("cb_max_pr_sync"), DEFAULT_AUTO_MAX_PR_SYNC)
    rows = conn.execute(
        "SELECT * FROM circuit_breaker_prs "
        "ORDER BY tripped DESC, sync_count DESC, CAST(pr_number AS INTEGER) DESC"
    ).fetchall()
    return [
        {
            "pr_number": str(row["pr_number"]),
            "sync_count": int(row["sync_count"]),
            "max_pr_sync": max_pr_sync,
            "tripped": bool(row["tripped"]),
            "last_workspace_id": row["last_workspace_id"],
            "updated_at": round(float(row["updated_at"]), 3),
        }
        for row in rows
    ]


def _query_audit(
    conn: sqlite3.Connection,
    *,
    workspace_id: str | None = None,
    action: str | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if workspace_id:
        clauses.append("workspace_id = ?")
        params.append(workspace_id)
    if action:
        clauses.append("action = ?")
        params.append(action)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ?"
    rows = conn.execute(sql, (*params, max(1, min(limit, 500)))).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        extra: dict[str, Any] = {}
        try:
            parsed = json.loads(row["raw_json"])
            if isinstance(parsed, dict):
                extra = parsed
        except (ValueError, TypeError):
            extra = {}
        tracker_id = _opt_col(row, "tracker_id")
        items.append(
            {
                "id": int(row["id"]),
                "ts": str(row["ts"]),
                "ts_epoch": round(float(row["ts_epoch"]), 3),
                "workspace_id": row["workspace_id"],
                "pr_number": row["pr_number"],
                "tracker_id": int(tracker_id) if tracker_id is not None else None,
                "action": str(row["action"]),
                "reason": str(row["reason"]),
                "outcome": str(row["outcome"]),
                "consecutive": (
                    int(row["consecutive"]) if row["consecutive"] is not None else None
                ),
                "pr_sync_count": (
                    int(row["pr_sync_count"]) if row["pr_sync_count"] is not None else None
                ),
                "policy": row["policy"],
                "decision_id": extra.get("decision_id"),
                "notify": extra.get("notify"),
                "binding_key": extra.get("binding_key"),
            }
        )
    return items


def _query_events(
    conn: sqlite3.Connection,
    *,
    workspace_id: str | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if workspace_id:
        clauses.append("workspace_id = ?")
        params.append(workspace_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM activity_events {where} ORDER BY id DESC LIMIT ?"
    rows = conn.execute(sql, (*params, max(1, min(limit, 500)))).fetchall()
    return [
        {
            "id": int(row["id"]),
            "ts": round(float(row["ts"]), 3),
            "binding_key": row["binding_key"],
            "workspace_id": row["workspace_id"],
            "label": row["label"],
            "event_type": str(row["event_type"]),
            "attention": row["attention"],
            "prev_attention": row["prev_attention"],
            "summary": str(row["summary"]),
            "detail": row["detail"],
            "source": str(row["source"]),
        }
        for row in rows
    ]


def _empty_status(
    db_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    now: float,
) -> dict[str, Any]:
    launcher_info = _resolve_launcher_info(None, env)
    return {
        "generated_at": round(now, 3),
        "db_exists": False,
        "effective_mode": "off",
        "auto_decide": False,
        "daemon_running": False,
        "daemon": {
            "running": False,
            "pid": None,
            "herdr_connected": None,
            "last_heartbeat_at": None,
            "last_report_at": None,
            "last_decide_at": None,
            "last_decide_summary": None,
            "commander_workspace_id": None,
            "commander_cwd": None,
            "db_path": str(db_path),
            "journal_mode": "missing",
        },
        "config": {
            "enabled": False,
            "auto_decide_enabled": False,
            "report_interval_seconds": DEFAULT_AUTO_REPORT_INTERVAL,
            "decide_interval_seconds": DEFAULT_AUTO_DECIDE_INTERVAL,
            "decide_launcher": None,
            "decide_model": DEFAULT_AUTO_DECIDE_MODEL,
            "user_cooldown_seconds": DEFAULT_AUTO_USER_COOLDOWN,
            "max_consecutive_auto_accept": DEFAULT_AUTO_MAX_AUTO_ACCEPT,
            "notify_enabled": True,
            "wake_policy": "all",
            "rotate_model": None,
            "rotate_effort": None,
            "updated_at": 0.0,
        },
        **launcher_info,
        "limits": {
            "max_consecutive": DEFAULT_AUTO_MAX_CONSECUTIVE,
            "max_pr_sync": DEFAULT_AUTO_MAX_PR_SYNC,
        },
        "summary": {
            "live_spaces": 0,
            "working_spaces": 0,
            "blocked_spaces": 0,
            "done_spaces": 0,
            "paused_spaces": 0,
            "excluded_spaces": 0,
            "tripped_spaces": 0,
            "tracked_prs": 0,
            "tripped_prs": 0,
            "open_decisions": 0,
            "open_decisions_live": 0,
            "open_decisions_offline": 0,
            "resolved_decisions": 0,
            "open_by_category": {
                "blocked": 0,
                "approval": 0,
                "decision": 0,
                "escalation": 0,
            },
            "open_live_by_category": {
                "blocked": 0,
                "approval": 0,
                "decision": 0,
                "escalation": 0,
            },
        },
        "decisions": [],
        "spaces": [],
        "prs": [],
        "recent_audit": [],
        "recent_events": [],
    }


def load_web_status(
    db_path: Path,
    lock_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    spaces_scope: str = "live",
    decision_status: str = "open",
    decision_scope: str = "live",
    audit_limit: int = 40,
    events_limit: int = 40,
    now: float | None = None,
) -> dict[str, Any]:
    """Return the complete read-only `hcmd auto` status snapshot for the web UI and API."""
    ts_now = time.time() if now is None else now
    if not db_path.is_file():
        return _empty_status(db_path, env=env, now=ts_now)

    with _connect_readonly(db_path) as conn:
        meta = _read_meta(conn)
        cfg = _read_config(conn)
        daemon = _read_daemon_health(conn, meta, db_path, lock_path)
        decisions, dec_summary = _query_decisions(
            conn, status=decision_status, scope=decision_scope, limit=100
        )
        spaces, space_summary = _query_spaces(conn, meta, scope=spaces_scope)
        prs = _query_prs(conn, meta)
        recent_audit = _query_audit(conn, limit=audit_limit)
        recent_events = _query_events(conn, limit=events_limit)

    launcher_info = _resolve_launcher_info(cfg, env)
    effective_mode = _compute_effective_mode(cfg, bool(daemon["running"]))
    tripped_prs = sum(1 for pr in prs if pr["tripped"])
    return {
        "generated_at": round(ts_now, 3),
        "db_exists": True,
        "effective_mode": effective_mode,
        "auto_decide": bool(cfg["enabled"] and cfg["auto_decide_enabled"]),
        "daemon_running": bool(daemon["running"]),
        "daemon": daemon,
        "config": cfg,
        **launcher_info,
        "limits": {
            "max_consecutive": _safe_int(
                meta.get("cb_max_consecutive"), DEFAULT_AUTO_MAX_CONSECUTIVE
            ),
            "max_pr_sync": _safe_int(meta.get("cb_max_pr_sync"), DEFAULT_AUTO_MAX_PR_SYNC),
        },
        "summary": {
            **space_summary,
            "tracked_prs": len(prs),
            "tripped_prs": tripped_prs,
            "open_decisions": dec_summary["open_total"],
            "open_decisions_live": dec_summary["open_live_total"],
            "open_decisions_offline": dec_summary["open_offline_total"],
            "resolved_decisions": dec_summary["resolved_total"],
            "open_by_category": dec_summary["open_by_category"],
            "open_live_by_category": dec_summary["open_live_by_category"],
        },
        "decisions": decisions,
        "spaces": spaces,
        "prs": prs,
        "recent_audit": recent_audit,
        "recent_events": recent_events,
    }


def load_web_decisions(
    db_path: Path,
    *,
    status: str = "open",
    category: str | None = None,
    workspace_id: str | None = None,
    scope: str = "live",
    limit: int = 100,
) -> dict[str, Any]:
    """Return filtered sticky decisions without mutating `auto.db`."""
    if not db_path.is_file():
        empty_cats = {"blocked": 0, "approval": 0, "decision": 0, "escalation": 0}
        return {
            "db_exists": False,
            "decisions": [],
            "open_total": 0,
            "open_live_total": 0,
            "open_offline_total": 0,
            "resolved_total": 0,
            "open_by_category": dict(empty_cats),
            "open_live_by_category": dict(empty_cats),
        }
    with _connect_readonly(db_path) as conn:
        items, summary = _query_decisions(
            conn,
            status=status,
            category=category,
            workspace_id=workspace_id,
            scope=scope,
            limit=limit,
        )
    return {"db_exists": True, "decisions": items, **summary}


def load_web_spaces(db_path: Path, *, scope: str = "live") -> dict[str, Any]:
    """Return Space bindings merged with circuit-breaker state."""
    if not db_path.is_file():
        return {"db_exists": False, "spaces": [], "prs": [], "summary": {}}
    with _connect_readonly(db_path) as conn:
        meta = _read_meta(conn)
        spaces, space_summary = _query_spaces(conn, meta, scope=scope)
        prs = _query_prs(conn, meta)
    return {"db_exists": True, "spaces": spaces, "prs": prs, "summary": space_summary}


def load_web_audit(
    db_path: Path,
    *,
    workspace_id: str | None = None,
    action: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Return recent `audit_log` entries."""
    if not db_path.is_file():
        return {"db_exists": False, "audit": []}
    with _connect_readonly(db_path) as conn:
        items = _query_audit(conn, workspace_id=workspace_id, action=action, limit=limit)
    return {"db_exists": True, "audit": items}


def load_web_events(
    db_path: Path,
    *,
    workspace_id: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Return recent `activity_events` entries."""
    if not db_path.is_file():
        return {"db_exists": False, "events": []}
    with _connect_readonly(db_path) as conn:
        items = _query_events(conn, workspace_id=workspace_id, limit=limit)
    return {"db_exists": True, "events": items}
