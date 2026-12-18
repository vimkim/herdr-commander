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
from .config import (
    build_web_ui_url,
    load_commander_config,
    resolve_config_path,
    resolve_decider_selection,
    resolve_web_ui_settings,
)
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
    sanitize_recommendation,
)
from .triage_policy import TRIAGE_SECTIONS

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


def _resolve_web_ui_config(
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str, str | None]:
    env_map = env if env is not None else os.environ
    try:
        cmd_cfg = load_commander_config(env_map)
        return resolve_web_ui_settings(cmd_cfg, env_map)
    except CliError:
        return None, "terminal", None


def _has_actionable_recommendation(recommendation: str | None, detail: str | None) -> bool:
    return sanitize_recommendation(recommendation, detail) is not None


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
        spec, eff_model, eff_effort, eff_src = resolve_decider_selection(
            cmd_cfg,
            stored_launcher=stored_launcher,
            stored_model=stored_model,
            env=env_map,
            executable_resolver=lambda exe: resolve_executable(exe, env_map),
        )
        base_url, view, machine = resolve_web_ui_settings(cmd_cfg, env_map)
        return {
            "config_path": cmd_cfg.config_path,
            "decider_launcher": spec.name,
            "decider_launcher_source": eff_src,
            "effective_decide_model": eff_model,
            "effective_decide_effort": eff_effort,
            "rotate_launcher": cmd_cfg.rotate_launcher,
            "herdr_web_ui_base_url": base_url,
            "herdr_web_ui_view": view,
            "herdr_web_ui_machine": machine,
        }
    except CliError:
        return {
            "config_path": str(resolve_config_path(env_map)),
            "decider_launcher": None,
            "decider_launcher_source": None,
            "effective_decide_model": None,
            "effective_decide_effort": None,
            "rotate_launcher": None,
            "herdr_web_ui_base_url": None,
            "herdr_web_ui_view": "terminal",
            "herdr_web_ui_machine": None,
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


def _decision_origin(dedupe_key: str | None) -> str:
    """Classify who opened a decision: auto-decider, hcmd check, blocked watcher, or manual."""
    key = str(dedupe_key or "")
    for prefix, origin in (
        ("hcmd-auto:", "auto"),
        ("hcmd-check:", "check"),
        ("blocked:", "blocked"),
    ):
        if key.startswith(prefix):
            return origin
    return "manual"


def _space_triage(row: sqlite3.Row) -> dict[str, Any] | None:
    """Return the latest auto-decider / `hcmd check` triage verdict stored for a Space."""
    section = _opt_col(row, "triage_section")
    if not section:
        return None
    triage_at = _safe_float(_opt_col(row, "triage_at"))
    return {
        "section": section,
        "summary": _opt_col(row, "triage_summary") or "",
        "recommendation": _opt_col(row, "triage_recommendation"),
        "reply_prompt": _opt_col(row, "triage_reply_prompt"),
        "source": _opt_col(row, "triage_source"),
        "at": round(triage_at, 3) if triage_at is not None else None,
    }


def _read_last_check(meta: Mapping[str, str]) -> dict[str, Any] | None:
    """Return the latest persisted `hcmd check` run summary from meta, if any."""
    at = _safe_float(meta.get("last_check_at"))
    if at is None:
        return None
    try:
        brief = json.loads(meta.get("last_check_brief") or "{}")
    except ValueError:
        brief = {}
    if not isinstance(brief, dict):
        brief = {}
    sections = brief.get("sections")
    return {
        "at": round(at, 3),
        "status": brief.get("status"),
        "overview": brief.get("overview") or "",
        "sections": dict(sections) if isinstance(sections, dict) else {},
    }


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _query_commands(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "operator_commands"):
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM operator_commands {where} ORDER BY id DESC LIMIT ?"
    rows = conn.execute(sql, (*params, max(1, min(limit, 500)))).fetchall()
    return [
        {
            "id": int(row["id"]),
            "decision_id": (int(row["decision_id"]) if row["decision_id"] is not None else None),
            "workspace_id": row["workspace_id"],
            "binding_key": row["binding_key"],
            "expected_label": row["expected_label"],
            "action": str(row["action"]),
            "message": row["message"],
            "status": str(row["status"]),
            "error": row["error"],
            "source": str(row["source"]),
            "created_at": round(float(row["created_at"]), 3),
            "updated_at": round(float(row["updated_at"]), 3),
            "processed_at": (
                round(float(row["processed_at"]), 3) if row["processed_at"] is not None else None
            ),
        }
        for row in rows
    ]


def _match_live_space(
    ws: Any,
    bk: Any,
    dec_label: Any,
    live_by_ws: Mapping[str, dict[str, str | None]],
    live_by_bk: Mapping[str, dict[str, str | None]],
) -> dict[str, str | None] | None:
    """Resolve a decision's live Space by workspace ID or compatible binding key."""
    if ws and str(ws) in live_by_ws:
        return live_by_ws[str(ws)]
    if bk and str(bk) in live_by_bk:
        cand = live_by_bk[str(bk)]
        clean_dec = str(dec_label or "").strip().lower()
        clean_cur = str(cand.get("label") or "").strip().lower()
        if not clean_dec or not clean_cur or clean_dec == clean_cur:
            return cand
    return None


def _query_decisions(
    conn: sqlite3.Connection,
    *,
    status: str = "open",
    category: str | None = None,
    workspace_id: str | None = None,
    scope: str = "live",
    exclude_workspace_id: str | None = None,
    limit: int = 100,
    web_ui: tuple[str | None, str, str | None] = (None, "terminal", None),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    base_url, view, machine = web_ui
    live_rows = conn.execute(
        "SELECT binding_key, workspace_id, label, pane_id, attention, agent_kind, agent_status "
        "FROM space_bindings "
        "WHERE workspace_id IS NOT NULL AND (? IS NULL OR workspace_id != ?)",
        (exclude_workspace_id, exclude_workspace_id),
    ).fetchall()
    live_by_ws: dict[str, dict[str, str | None]] = {}
    live_by_bk: dict[str, dict[str, str | None]] = {}
    for r in live_rows:
        ws_val = str(r["workspace_id"])
        lbl_val = str(r["label"]) if r["label"] else None
        bk_val = str(r["binding_key"]) if r["binding_key"] else None
        info: dict[str, str | None] = {
            "workspace_id": ws_val,
            "label": lbl_val,
            "pane_id": str(r["pane_id"]) if r["pane_id"] else None,
            "attention": str(r["attention"]) if r["attention"] else None,
            "agent_kind": str(r["agent_kind"]) if r["agent_kind"] else None,
            "agent_status": str(r["agent_status"]) if r["agent_status"] else None,
        }
        live_by_ws[ws_val] = info
        if bk_val:
            live_by_bk[bk_val] = info

    pending_by_dec: dict[int, dict[str, Any]] = {}
    for cmd in _query_commands(conn, status="pending", limit=200):
        did = cmd.get("decision_id")
        if did is not None and did not in pending_by_dec:
            pending_by_dec[int(did)] = cmd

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
            "EXISTS (SELECT 1 FROM space_bindings sb "
            "WHERE sb.workspace_id IS NOT NULL "
            "AND (? IS NULL OR sb.workspace_id != ?) "
            "AND ("
            "sb.workspace_id = decisions.workspace_id "
            "OR ("
            "sb.binding_key = decisions.binding_key "
            "AND ("
            "decisions.label IS NULL OR TRIM(decisions.label) = '' "
            "OR sb.label IS NULL OR TRIM(sb.label) = '' "
            "OR LOWER(TRIM(decisions.label)) = LOWER(TRIM(sb.label))"
            ")"
            ")"
            "))"
        )
        params.extend([exclude_workspace_id, exclude_workspace_id])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM decisions {where} ORDER BY updated_at DESC, id DESC LIMIT ?"
    rows = conn.execute(sql, (*params, max(1, min(limit, 500)))).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = _decision_to_dict(row)
        ws = item["workspace_id"]
        bk = item["binding_key"]
        live_info = _match_live_space(ws, bk, item["label"], live_by_ws, live_by_bk)
        is_live = live_info is not None
        current_label = live_info["label"] if live_info else None
        resolved_ws = (live_info["workspace_id"] if live_info else None) or ws
        pane_id = live_info["pane_id"] if live_info else None
        space_attention = live_info["attention"] if live_info else None
        space_agent_kind = live_info["agent_kind"] if live_info else None
        space_agent_status = live_info["agent_status"] if live_info else None
        space_working = bool(
            is_live
            and (space_attention == "working" or space_agent_status in {"working", "busy_bg"})
        )
        exp_label = (item["label"] or "").strip()
        cur_label_clean = (current_label or "").strip()
        label_mismatch = bool(
            is_live and exp_label and cur_label_clean and exp_label != cur_label_clean
        )
        item["live"] = is_live
        item["current_label"] = current_label
        item["label_mismatch"] = label_mismatch
        item["space_attention"] = space_attention
        item["space_agent_kind"] = space_agent_kind
        item["space_agent_status"] = space_agent_status
        item["space_pane_id"] = pane_id
        item["space_working"] = space_working
        item["has_actionable_recommendation"] = _has_actionable_recommendation(
            item["recommendation"], item["detail"]
        )
        item["is_auto_decision"] = bool(str(item["dedupe_key"] or "").startswith("hcmd-auto:"))
        item["origin"] = _decision_origin(item["dedupe_key"])
        item["herdr_url"] = (
            build_web_ui_url(
                base_url,
                workspace_id=str(resolved_ws),
                label=current_label or item["label"],
                pane_id=pane_id,
                view=view,
                machine=machine,
            )
            if (is_live and base_url and resolved_ws)
            else None
        )
        item["can_dispatch"] = bool(item["status"] == "open" and is_live and not label_mismatch)
        item["pending_command"] = pending_by_dec.get(int(item["id"]))
        items.append(item)
    items.sort(
        key=lambda d: (
            0 if d["status"] == "open" else 1,
            0 if d["can_dispatch"] else 1,
            _DECISION_CATEGORY_ORDER.get(d["category"], 9),
            -d["updated_at"],
            -d["id"],
        )
    )

    all_dec_rows = conn.execute(
        "SELECT status, category, workspace_id, binding_key, label FROM decisions"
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
    open_actionable_total = 0
    open_stale_total = 0
    resolved_total = 0
    for r in all_dec_rows:
        if r["status"] != "open":
            resolved_total += 1
            continue
        open_total += 1
        cat = str(r["category"])
        by_category[cat] = by_category.get(cat, 0) + 1
        ws = r["workspace_id"]
        bk = r["binding_key"]
        live_info_cnt = _match_live_space(ws, bk, r["label"], live_by_ws, live_by_bk)
        is_live = live_info_cnt is not None
        cur_lbl = live_info_cnt["label"] if live_info_cnt else None
        if is_live:
            open_live_total += 1
            live_by_category[cat] = live_by_category.get(cat, 0) + 1
            exp_lbl = str(r["label"] or "").strip()
            cur_lbl_clean = str(cur_lbl or "").strip()
            if exp_lbl and cur_lbl_clean and exp_lbl != cur_lbl_clean:
                open_stale_total += 1
            else:
                open_actionable_total += 1
    return items, {
        "open_total": open_total,
        "open_live_total": open_live_total,
        "open_actionable_total": open_actionable_total,
        "open_stale_total": open_stale_total,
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
    exclude_workspace_id: str | None = None,
    web_ui: tuple[str | None, str, str | None] = (None, "terminal", None),
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    base_url, view, machine = web_ui
    max_consecutive = _safe_int(meta.get("cb_max_consecutive"), DEFAULT_AUTO_MAX_CONSECUTIVE)
    cb_rows = conn.execute("SELECT * FROM circuit_breaker_spaces").fetchall()
    cb_by_ws: dict[str, sqlite3.Row] = {str(r["workspace_id"]): r for r in cb_rows}

    if scope == "live":
        binding_rows = conn.execute(
            "SELECT * FROM space_bindings "
            "WHERE workspace_id IS NOT NULL AND (? IS NULL OR workspace_id != ?) "
            "ORDER BY last_seen_at DESC",
            (exclude_workspace_id, exclude_workspace_id),
        ).fetchall()
    else:
        binding_rows = conn.execute(
            "SELECT * FROM space_bindings ORDER BY last_seen_at DESC"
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
                "herdr_url": (
                    build_web_ui_url(
                        base_url,
                        workspace_id=str(ws_id),
                        label=row["label"],
                        pane_id=row["pane_id"],
                        view=view,
                        machine=machine,
                    )
                    if (ws_id is not None and base_url)
                    else None
                ),
                "attention": row["attention"],
                "agent_kind": row["agent_kind"],
                "agent_status": row["agent_status"],
                "subtabs_working": int(row["subtabs_working"] or 0),
                "subtabs_blocked": int(row["subtabs_blocked"] or 0),
                "paused": bool(row["paused"]),
                "excluded": bool(row["excluded"]),
                "pause_reason": row["pause_reason"],
                "last_handled_action": row["last_handled_action"],
                "triage": _space_triage(row),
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
                    "herdr_url": None,
                    "attention": None,
                    "agent_kind": None,
                    "agent_status": None,
                    "subtabs_working": 0,
                    "subtabs_blocked": 0,
                    "paused": False,
                    "excluded": False,
                    "pause_reason": None,
                    "last_handled_action": None,
                    "triage": None,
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
        "SELECT * FROM space_bindings "
        "WHERE workspace_id IS NOT NULL AND (? IS NULL OR workspace_id != ?)",
        (exclude_workspace_id, exclude_workspace_id),
    ).fetchall()
    triage_live = dict.fromkeys(TRIAGE_SECTIONS, 0)
    for r in live_rows:
        section = _opt_col(r, "triage_section")
        if section in triage_live:
            triage_live[section] += 1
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
        "triage_live": triage_live,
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
            "triage_live": dict.fromkeys(TRIAGE_SECTIONS, 0),
            "tracked_prs": 0,
            "tripped_prs": 0,
            "open_decisions": 0,
            "open_decisions_live": 0,
            "open_decisions_actionable": 0,
            "open_decisions_stale": 0,
            "open_decisions_offline": 0,
            "pending_commands": 0,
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
        "last_check": None,
        "decisions": [],
        "spaces": [],
        "prs": [],
        "recent_audit": [],
        "recent_events": [],
        "recent_commands": [],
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
        cmd_ws = meta.get("commander_workspace_id") or None
        cfg = _read_config(conn)
        launcher_info = _resolve_launcher_info(cfg, env)
        web_ui = (
            launcher_info.get("herdr_web_ui_base_url"),
            launcher_info.get("herdr_web_ui_view") or "terminal",
            launcher_info.get("herdr_web_ui_machine"),
        )
        daemon = _read_daemon_health(conn, meta, db_path, lock_path)
        decisions, dec_summary = _query_decisions(
            conn,
            status=decision_status,
            scope=decision_scope,
            exclude_workspace_id=cmd_ws,
            limit=100,
            web_ui=web_ui,
        )
        spaces, space_summary = _query_spaces(
            conn,
            meta,
            scope=spaces_scope,
            exclude_workspace_id=cmd_ws,
            web_ui=web_ui,
        )
        prs = _query_prs(conn, meta)
        recent_audit = _query_audit(conn, limit=audit_limit)
        recent_events = _query_events(conn, limit=events_limit)
        recent_commands = _query_commands(conn, status="all", limit=40)
        pending_count = sum(1 for c in _query_commands(conn, status="pending", limit=200))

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
            "open_decisions_actionable": dec_summary["open_actionable_total"],
            "open_decisions_stale": dec_summary["open_stale_total"],
            "open_decisions_offline": dec_summary["open_offline_total"],
            "pending_commands": pending_count,
            "resolved_decisions": dec_summary["resolved_total"],
            "open_by_category": dec_summary["open_by_category"],
            "open_live_by_category": dec_summary["open_live_by_category"],
        },
        "last_check": _read_last_check(meta),
        "decisions": decisions,
        "spaces": spaces,
        "prs": prs,
        "recent_audit": recent_audit,
        "recent_events": recent_events,
        "recent_commands": recent_commands,
    }


def load_web_decisions(
    db_path: Path,
    *,
    status: str = "open",
    category: str | None = None,
    workspace_id: str | None = None,
    scope: str = "live",
    limit: int = 100,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return filtered sticky decisions without mutating `auto.db`."""
    if not db_path.is_file():
        empty_cats = {"blocked": 0, "approval": 0, "decision": 0, "escalation": 0}
        return {
            "db_exists": False,
            "decisions": [],
            "open_total": 0,
            "open_live_total": 0,
            "open_actionable_total": 0,
            "open_stale_total": 0,
            "open_offline_total": 0,
            "resolved_total": 0,
            "open_by_category": dict(empty_cats),
            "open_live_by_category": dict(empty_cats),
        }
    web_ui = _resolve_web_ui_config(env)
    with _connect_readonly(db_path) as conn:
        meta = _read_meta(conn)
        cmd_ws = meta.get("commander_workspace_id") or None
        items, summary = _query_decisions(
            conn,
            status=status,
            category=category,
            workspace_id=workspace_id,
            scope=scope,
            exclude_workspace_id=cmd_ws,
            limit=limit,
            web_ui=web_ui,
        )
    return {"db_exists": True, "decisions": items, **summary}


def load_web_spaces(
    db_path: Path,
    *,
    scope: str = "live",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return Space bindings merged with circuit-breaker state."""
    if not db_path.is_file():
        return {"db_exists": False, "spaces": [], "prs": [], "summary": {}}
    web_ui = _resolve_web_ui_config(env)
    with _connect_readonly(db_path) as conn:
        meta = _read_meta(conn)
        cmd_ws = meta.get("commander_workspace_id") or None
        spaces, space_summary = _query_spaces(
            conn, meta, scope=scope, exclude_workspace_id=cmd_ws, web_ui=web_ui
        )
        prs = _query_prs(conn, meta)
    return {"db_exists": True, "spaces": spaces, "prs": prs, "summary": space_summary}


def load_web_commands(
    db_path: Path,
    *,
    status: str = "all",
    limit: int = 50,
) -> dict[str, Any]:
    """Return recent queued/processed operator commands."""
    if not db_path.is_file():
        return {"db_exists": False, "commands": []}
    with _connect_readonly(db_path) as conn:
        items = _query_commands(conn, status=status, limit=limit)
    return {"db_exists": True, "commands": items}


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
