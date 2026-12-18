"""WAL-mode SQLite persistence for `/hcmd-auto` state, sticky decisions, and reports."""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from .models import (
    DEFAULT_AUTO_DECIDE_INTERVAL,
    DEFAULT_AUTO_DECIDE_MODEL,
    DEFAULT_AUTO_MAX_AUTO_ACCEPT,
    DEFAULT_AUTO_MAX_CONSECUTIVE,
    DEFAULT_AUTO_MAX_PR_SYNC,
    DEFAULT_AUTO_USER_COOLDOWN,
    EXIT_DOMAIN,
    EXIT_USAGE,
    LEGACY_AY_DEFAULT_MODEL,
    VALID_DECISION_CATEGORIES,
    VALID_DECISION_STATUSES,
    VALID_EFFORT_LEVELS,
    VALID_WAKE_POLICIES,
    ActivityEventRecord,
    AutoModeConfig,
    AutoPrState,
    AutoReportResult,
    AutoSpaceState,
    AutoState,
    CliError,
    DaemonHealth,
    DecisionRecord,
    RebindResult,
    SpaceBindingRecord,
    SpaceSnapshot,
)
from .triage_policy import TRIAGE_SECTIONS, TRIAGE_SOURCES

if TYPE_CHECKING:
    from .check_brief import CheckTriageEntry

_T = TypeVar("_T")

# Dedupe-key prefixes of machine-generated decisions that follow the live Space lifecycle
# (auto-resolved when the Space resumes working, changes label, closes, or goes offline).
CHECK_DEDUPE_PREFIX = "hcmd-check:"
AUTO_DEDUPE_PREFIXES = ("hcmd-auto:", CHECK_DEDUPE_PREFIX)
_AUTO_DEDUPE_SQL = "(" + " OR ".join(f"dedupe_key LIKE '{p}%'" for p in AUTO_DEDUPE_PREFIXES) + ")"
ARCHIVED_CLOSED_NOTE = "auto-archived: space closed"
_TRIAGE_CLEAR_SQL = (
    "triage_section = NULL, triage_summary = NULL, triage_recommendation = NULL, "
    "triage_reply_prompt = NULL, triage_source = NULL, triage_at = NULL"
)
# Closed Spaces keep open manual decisions this long before archiving (Herdr restarts rebind).
CLOSED_SPACE_ARCHIVE_GRACE = 24 * 3600.0
# A decision updated within this many seconds after a Space's last sighting predates the close.
_CLOSE_DETECTION_SLACK = 600.0
_PR_HINT_RE = re.compile(r"(?:^|[/\-_])pr[-_]?(\d+)(?:$|[^0-9])", re.IGNORECASE)


def resolve_auto_db_path(state_dir: Path) -> Path:
    """Return path to the WAL-mode SQLite database for `/hcmd-auto`."""
    return state_dir / "auto.db"


def resolve_auto_daemon_lock_path(state_dir: Path) -> Path:
    """Return path to the single-instance flock file for `hcmd auto daemon`."""
    return state_dir / "auto-daemon.lock"


def resolve_latest_report_path(state_dir: Path) -> Path:
    """Return path to the latest rendered 10-minute Markdown report."""
    return state_dir / "latest-report.md"


def resolve_reports_log_path(state_dir: Path) -> Path:
    """Return path to the rolling plain-text report history log."""
    return state_dir / "reports.log"


def extract_pr_hint(label: str | None = None, cwd: str | None = None) -> str | None:
    """Best-effort numeric PR extraction from workspace label or worktree path."""
    for text in (label or "", os.path.basename((cwd or "").rstrip("/"))):
        match = _PR_HINT_RE.search(text)
        if match:
            return str(int(match.group(1)))
    return None


def compute_space_binding_key(
    *,
    pr_number: str | None = None,
    cwd: str | None = None,
    label: str | None = None,
    workspace_id: str | None = None,
) -> str:
    """Compute a stable natural key for a workspace across Herdr/host restarts."""
    if pr_number and str(pr_number).strip().lstrip("#").isdigit():
        return f"pr:{int(str(pr_number).strip().lstrip('#'))}"
    if cwd and cwd.strip():
        norm_cwd = os.path.normpath(os.path.abspath(os.path.expanduser(cwd.strip())))
        return f"cwd:{norm_cwd}"
    if label and label.strip():
        return f"label:{label.strip().lower()}"
    if workspace_id and workspace_id.strip():
        return f"ws:{workspace_id.strip()}"
    return "ws:unknown"


def binding_key_for_space(space: SpaceSnapshot) -> str:
    """Compute natural binding key for a live parsed `SpaceSnapshot`.

    An implementation Space `<TICKET>-pr-<N>` and a fallback or legacy review
    Space `<TICKET>-pr-<N>-review` both yield `pr:<N>`. Under the normal
    `review-pr-<N>` sub-tab layout only one such Space exists. When both are
    live, binding reconciliation gives the second Space `pr:<N>#ws:<id>`, and
    rows owned by another live workspace are not reused, so state stays per
    Space. `-review` Spaces keep the PR hint on purpose: the decider uses it
    for PR status.
    """
    cwd = space.primary_pane.cwd if space.primary_pane else None
    pr_num = extract_pr_hint(space.label, cwd)
    return compute_space_binding_key(
        pr_number=pr_num,
        cwd=cwd,
        label=space.label,
        workspace_id=space.workspace_id,
    )


def _norm_pr(pr_number: str | None) -> str | None:
    if pr_number is None:
        return None
    clean = str(pr_number).strip().lstrip("#").strip()
    if not clean:
        return None
    if not clean.isdigit():
        raise CliError(
            "INVALID_PR",
            f"PR number must be numeric, got {pr_number!r}.",
            "Pass a numeric PR number such as `--pr 1234`.",
            exit_code=EXIT_USAGE,
        )
    return str(int(clean))


def _norm_cwd(cwd: str | None) -> str | None:
    if cwd is None or not cwd.strip():
        return None
    return os.path.normpath(os.path.abspath(os.path.expanduser(cwd.strip())))


def _labels_compatible(left: str | None, right: str | None) -> bool:
    """Return True when either label is blank or both match case-insensitively."""
    clean_left = (left or "").strip().lower()
    clean_right = (right or "").strip().lower()
    return not clean_left or not clean_right or clean_left == clean_right


def is_commander_self_space(
    space: SpaceSnapshot,
    *,
    commander_workspace_id: str | None = None,
    commander_cwd: str | None = None,
) -> bool:
    """Return True when `space` is the Commander's own workspace."""
    if space.is_self:
        return True
    if commander_workspace_id and space.workspace_id == commander_workspace_id:
        return True
    pane_cwd = _norm_cwd(space.primary_pane.cwd if space.primary_pane else None)
    norm_cmd_cwd = _norm_cwd(commander_cwd)
    if norm_cmd_cwd is not None:
        if pane_cwd == norm_cmd_cwd and space.label == "herdr-commander":
            return True
    elif (
        space.label == "herdr-commander"
        and pane_cwd is not None
        and (pane_cwd == "/temp/herdr-commander" or pane_cwd.endswith("/temp/herdr-commander"))
    ):
        return True
    return False


def _is_pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _probe_lock_pid(lock_path: Path) -> tuple[bool, int | None]:
    if not lock_path.exists():
        return False, None
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
    except OSError:
        return False, None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                raw = lock_path.read_text(encoding="utf-8").strip()
                pid = int(raw) if raw.isdigit() else None
            except OSError:
                pid = None
            return True, pid
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False, None
    finally:
        os.close(fd)


class AutoStore:
    """Thread/process-safe WAL-mode SQLite store for `/hcmd-auto`."""

    def __init__(
        self,
        db_path: Path,
        *,
        legacy_state_path: Path | None = None,
        audit_jsonl_path: Path | None = None,
    ) -> None:
        self.db_path = db_path
        self.legacy_state_path = legacy_state_path
        self.audit_jsonl_path = audit_jsonl_path
        self._schema_ready = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        existed = self.db_path.exists()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
            if not existed:
                try:
                    os.chmod(self.db_path, 0o600)
                except OSError:
                    pass
            if not self._schema_ready:
                self._ensure_schema_on(conn)
                self._schema_ready = True
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self, conn: sqlite3.Connection) -> Iterator[None]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            conn.execute("COMMIT")

    def ensure_schema(self) -> None:
        """Create SQLite WAL schema and migrate legacy `auto-state.json` once."""
        with self._connect():
            pass

    def _ensure_schema_on(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auto_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    report_interval_seconds INTEGER NOT NULL DEFAULT 600,
                    wake_policy TEXT NOT NULL DEFAULT 'all',
                    auto_config_summary TEXT,
                    rotate_model TEXT,
                    rotate_effort TEXT,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                INSERT OR IGNORE INTO auto_config (
                    id, enabled, report_interval_seconds, wake_policy, updated_at
                )
                VALUES (1, 0, 600, 'all', 0.0);

                CREATE TABLE IF NOT EXISTS space_bindings (
                    binding_key TEXT PRIMARY KEY,
                    workspace_id TEXT,
                    pane_id TEXT,
                    label TEXT,
                    cwd TEXT,
                    pr_number TEXT,
                    attention TEXT,
                    agent_kind TEXT,
                    agent_status TEXT,
                    subtabs_working INTEGER NOT NULL DEFAULT 0,
                    subtabs_blocked INTEGER NOT NULL DEFAULT 0,
                    last_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_space_bindings_ws ON space_bindings(workspace_id);

                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedupe_key TEXT,
                    binding_key TEXT,
                    workspace_id TEXT,
                    label TEXT,
                    cwd TEXT,
                    pr_number TEXT,
                    category TEXT NOT NULL DEFAULT 'decision',
                    summary TEXT NOT NULL,
                    recommendation TEXT,
                    detail TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    resolution_note TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    resolved_at REAL,
                    last_reported_at REAL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_decisions_open_dedupe
                    ON decisions(dedupe_key) WHERE status = 'open' AND dedupe_key IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions(status);

                CREATE TABLE IF NOT EXISTS activity_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    binding_key TEXT,
                    workspace_id TEXT,
                    label TEXT,
                    event_type TEXT NOT NULL,
                    attention TEXT,
                    prev_attention TEXT,
                    summary TEXT NOT NULL,
                    detail TEXT,
                    source TEXT NOT NULL DEFAULT 'daemon'
                );
                CREATE INDEX IF NOT EXISTS idx_activity_events_ts ON activity_events(ts);

                CREATE TABLE IF NOT EXISTS circuit_breaker_spaces (
                    workspace_id TEXT PRIMARY KEY,
                    binding_key TEXT,
                    consecutive INTEGER NOT NULL DEFAULT 0,
                    tripped INTEGER NOT NULL DEFAULT 0,
                    last_action TEXT,
                    last_reason TEXT,
                    last_outcome TEXT,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE TABLE IF NOT EXISTS circuit_breaker_prs (
                    pr_number TEXT PRIMARY KEY,
                    sync_count INTEGER NOT NULL DEFAULT 0,
                    tripped INTEGER NOT NULL DEFAULT 0,
                    last_workspace_id TEXT,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    ts_epoch REAL NOT NULL,
                    workspace_id TEXT,
                    pr_number TEXT,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    consecutive INTEGER,
                    pr_sync_count INTEGER,
                    policy TEXT,
                    raw_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operator_commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_id INTEGER,
                    workspace_id TEXT,
                    binding_key TEXT,
                    expected_label TEXT,
                    action TEXT NOT NULL,
                    message TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    error TEXT,
                    source TEXT NOT NULL DEFAULT 'web',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    processed_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_operator_commands_status
                    ON operator_commands(status, created_at);
                """
        )
        with self._write_tx(conn):
            self._ensure_column_locked(
                conn, "auto_config", "auto_decide_enabled", "INTEGER NOT NULL DEFAULT 0"
            )
            self._ensure_column_locked(
                conn,
                "auto_config",
                "decide_interval_seconds",
                f"INTEGER NOT NULL DEFAULT {DEFAULT_AUTO_DECIDE_INTERVAL}",
            )
            self._ensure_column_locked(
                conn,
                "auto_config",
                "decide_model",
                f"TEXT NOT NULL DEFAULT '{DEFAULT_AUTO_DECIDE_MODEL}'",
            )
            self._ensure_column_locked(
                conn,
                "auto_config",
                "user_cooldown_seconds",
                f"INTEGER NOT NULL DEFAULT {DEFAULT_AUTO_USER_COOLDOWN}",
            )
            self._ensure_column_locked(
                conn,
                "auto_config",
                "max_consecutive_auto_accept",
                f"INTEGER NOT NULL DEFAULT {DEFAULT_AUTO_MAX_AUTO_ACCEPT}",
            )
            self._ensure_column_locked(
                conn, "auto_config", "notify_enabled", "INTEGER NOT NULL DEFAULT 1"
            )
            self._ensure_column_locked(conn, "auto_config", "decide_launcher", "TEXT")
            self._ensure_column_locked(
                conn, "space_bindings", "paused", "INTEGER NOT NULL DEFAULT 0"
            )
            self._ensure_column_locked(
                conn, "space_bindings", "excluded", "INTEGER NOT NULL DEFAULT 0"
            )
            self._ensure_column_locked(conn, "space_bindings", "pause_reason", "TEXT")
            self._ensure_column_locked(conn, "space_bindings", "last_user_activity_at", "REAL")
            self._ensure_column_locked(conn, "space_bindings", "last_handled_hash", "TEXT")
            self._ensure_column_locked(conn, "space_bindings", "last_handled_revision", "INTEGER")
            self._ensure_column_locked(conn, "space_bindings", "last_handled_action", "TEXT")
            self._ensure_column_locked(conn, "space_bindings", "last_auto_sent_at", "REAL")
            self._ensure_column_locked(
                conn, "space_bindings", "was_focused", "INTEGER NOT NULL DEFAULT 0"
            )
            for column in (
                "triage_section",
                "triage_summary",
                "triage_recommendation",
                "triage_reply_prompt",
                "triage_source",
            ):
                self._ensure_column_locked(conn, "space_bindings", column, "TEXT")
            self._ensure_column_locked(conn, "space_bindings", "triage_at", "REAL")

            archived = conn.execute(
                "SELECT value FROM meta WHERE key = 'closed_space_decisions_archived'"
            ).fetchone()
            if archived is None:
                self._archive_closed_space_decisions_locked(
                    conn, ts=time.time(), source="migration", untouched_since_close=False
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) "
                    "VALUES ('closed_space_decisions_archived', '1')"
                )

            migrated = conn.execute(
                "SELECT value FROM meta WHERE key = 'legacy_migrated'"
            ).fetchone()
            if migrated is None:
                self._migrate_legacy_files_locked(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('legacy_migrated', '1')"
                )

    @staticmethod
    def _ensure_column_locked(
        conn: sqlite3.Connection,
        table: str,
        column: str,
        ddl: str,
    ) -> None:
        cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _migrate_legacy_files_locked(self, conn: sqlite3.Connection) -> None:
        if self.legacy_state_path and self.legacy_state_path.exists():
            try:
                parsed = json.loads(self.legacy_state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                state = AutoState.from_dict(parsed)
                self._write_auto_state_rows(conn, state)

    def _write_auto_state_rows(self, conn: sqlite3.Connection, state: AutoState) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('cb_max_consecutive', ?)",
            (str(state.max_consecutive),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('cb_max_pr_sync', ?)",
            (str(state.max_pr_sync),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('cb_updated_at', ?)",
            (str(state.updated_at),),
        )
        conn.execute("DELETE FROM circuit_breaker_spaces")
        for wid, sp in state.spaces_map().items():
            b_row = conn.execute(
                "SELECT binding_key FROM space_bindings WHERE workspace_id = ? LIMIT 1",
                (wid,),
            ).fetchone()
            bkey = str(b_row["binding_key"]) if b_row else None
            conn.execute(
                """
                INSERT INTO circuit_breaker_spaces (
                    workspace_id, binding_key, consecutive, tripped,
                    last_action, last_reason, last_outcome, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wid,
                    bkey,
                    sp.consecutive,
                    int(sp.tripped),
                    sp.last_action,
                    sp.last_reason,
                    sp.last_outcome,
                    sp.updated_at,
                ),
            )
        conn.execute("DELETE FROM circuit_breaker_prs")
        for pr_num, pr in state.prs_map().items():
            conn.execute(
                """
                INSERT INTO circuit_breaker_prs (
                    pr_number, sync_count, tripped, last_workspace_id, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    pr_num,
                    pr.sync_count,
                    int(pr.tripped),
                    pr.last_workspace_id,
                    pr.updated_at,
                ),
            )

    def _read_auto_state_locked(self, conn: sqlite3.Connection) -> AutoState:
        meta_rows = {
            str(r["key"]): str(r["value"])
            for r in conn.execute(
                "SELECT key, value FROM meta WHERE key IN "
                "('cb_max_consecutive', 'cb_max_pr_sync', 'cb_updated_at')"
            ).fetchall()
        }
        max_c = int(meta_rows.get("cb_max_consecutive") or DEFAULT_AUTO_MAX_CONSECUTIVE)
        max_p = int(meta_rows.get("cb_max_pr_sync") or DEFAULT_AUTO_MAX_PR_SYNC)
        updated_at = float(meta_rows.get("cb_updated_at") or 0.0)

        spaces: dict[str, AutoSpaceState] = {}
        for r in conn.execute("SELECT * FROM circuit_breaker_spaces").fetchall():
            wid = str(r["workspace_id"])
            spaces[wid] = AutoSpaceState(
                workspace_id=wid,
                consecutive=int(r["consecutive"]),
                tripped=bool(r["tripped"]),
                last_action=r["last_action"],
                last_reason=r["last_reason"],
                last_outcome=r["last_outcome"],
                updated_at=float(r["updated_at"]),
            )
        prs: dict[str, AutoPrState] = {}
        for r in conn.execute("SELECT * FROM circuit_breaker_prs").fetchall():
            pr_num = str(r["pr_number"])
            prs[pr_num] = AutoPrState(
                pr_number=pr_num,
                sync_count=int(r["sync_count"]),
                tripped=bool(r["tripped"]),
                last_workspace_id=r["last_workspace_id"],
                updated_at=float(r["updated_at"]),
            )
        return AutoState(
            schema_version=1,
            max_consecutive=max(1, max_c),
            max_pr_sync=max(1, max_p),
            updated_at=updated_at,
            spaces=spaces,
            prs=prs,
        )

    def _append_audit_jsonl(self, entry: Mapping[str, Any]) -> None:
        if self.audit_jsonl_path is None:
            return
        line = json.dumps(dict(entry), separators=(",", ":"), ensure_ascii=False) + "\n"
        self.audit_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.audit_jsonl_path.with_name(f".{self.audit_jsonl_path.name}.lock")
        lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            fd = os.open(
                str(self.audit_jsonl_path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def _insert_event_locked(
        self,
        conn: sqlite3.Connection,
        *,
        ts: float,
        binding_key: str | None,
        workspace_id: str | None,
        label: str | None,
        event_type: str,
        attention: str | None,
        prev_attention: str | None,
        summary: str,
        detail: str | None = None,
        source: str = "daemon",
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO activity_events (
                ts, binding_key, workspace_id, label, event_type,
                attention, prev_attention, summary, detail, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                binding_key,
                workspace_id,
                label,
                event_type,
                attention,
                prev_attention,
                summary,
                detail,
                source,
            ),
        )
        return int(cur.lastrowid or 0)

    def load_auto_state(self) -> AutoState:
        """Load persisted circuit-breaker state from SQLite WAL."""
        with self._connect() as conn:
            return self._read_auto_state_locked(conn)

    def mutate_auto_state(
        self,
        mutator: Callable[[AutoState], tuple[AutoState, dict[str, Any] | None, _T]],
    ) -> _T:
        """Atomically mutate circuit-breaker state and persist audit/activity rows."""
        with self._connect() as conn:
            with self._write_tx(conn):
                current = self._read_auto_state_locked(conn)
                next_state, audit_entry, result = mutator(current)
                self._write_auto_state_rows(conn, next_state)
                if audit_entry is not None:
                    raw_line = json.dumps(
                        dict(audit_entry), separators=(",", ":"), ensure_ascii=False
                    )
                    now = time.time()
                    conn.execute(
                        """
                        INSERT INTO audit_log (
                            ts, ts_epoch, workspace_id, pr_number,
                            action, reason, outcome, consecutive, pr_sync_count,
                            policy, raw_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(audit_entry.get("ts") or ""),
                            now,
                            audit_entry.get("workspace_id"),
                            audit_entry.get("pr"),
                            str(audit_entry.get("action") or ""),
                            str(audit_entry.get("reason") or ""),
                            str(audit_entry.get("outcome") or ""),
                            audit_entry.get("consecutive"),
                            audit_entry.get("pr_sync_count"),
                            audit_entry.get("policy"),
                            raw_line,
                        ),
                    )
                    ws_id = audit_entry.get("workspace_id")
                    bkey = None
                    label = None
                    if isinstance(ws_id, str) and ws_id:
                        row = conn.execute(
                            "SELECT binding_key, label FROM space_bindings "
                            "WHERE workspace_id = ? LIMIT 1",
                            (ws_id,),
                        ).fetchone()
                        if row:
                            bkey = row["binding_key"]
                            label = row["label"]
                    self._insert_event_locked(
                        conn,
                        ts=now,
                        binding_key=bkey,
                        workspace_id=ws_id if isinstance(ws_id, str) else None,
                        label=label,
                        event_type=f"auto:{audit_entry.get('action')}",
                        attention=None,
                        prev_attention=None,
                        summary=(
                            f"{audit_entry.get('action')} ({audit_entry.get('outcome')}): "
                            f"{audit_entry.get('reason')}"
                        ),
                        detail=raw_line,
                        source="cli",
                    )
        if audit_entry is not None:
            self._append_audit_jsonl(audit_entry)
        return result

    def read_recent_audit(self, limit: int = 10) -> list[str]:
        """Read the latest `limit` compact audit JSON lines."""
        if limit <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT raw_json FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        if rows:
            return [str(r["raw_json"]) for r in reversed(rows)]
        if self.audit_jsonl_path and self.audit_jsonl_path.exists():
            try:
                lines = [
                    line.strip()
                    for line in self.audit_jsonl_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                return lines[-limit:]
            except OSError:
                return []
        return []

    def get_config(self) -> AutoModeConfig:
        """Return persisted auto-mode configuration."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM auto_config WHERE id = 1").fetchone()
        assert row is not None
        return AutoModeConfig(
            enabled=bool(row["enabled"]),
            report_interval_seconds=int(row["report_interval_seconds"]),
            wake_policy=str(row["wake_policy"]),
            auto_config_summary=row["auto_config_summary"],
            rotate_model=row["rotate_model"],
            rotate_effort=row["rotate_effort"],
            updated_at=float(row["updated_at"]),
            auto_decide_enabled=bool(row["auto_decide_enabled"]),
            decide_interval_seconds=int(row["decide_interval_seconds"]),
            decide_model=(
                str(row["decide_model"])
                if row["decide_model"] is not None
                else DEFAULT_AUTO_DECIDE_MODEL
            ),
            user_cooldown_seconds=int(row["user_cooldown_seconds"]),
            max_consecutive_auto_accept=int(row["max_consecutive_auto_accept"]),
            notify_enabled=bool(row["notify_enabled"]),
            decide_launcher=(str(row["decide_launcher"]) if row["decide_launcher"] else None),
        )

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        report_interval_seconds: int | None = None,
        wake_policy: str | None = None,
        auto_config_summary: str | None = None,
        rotate_model: str | None = None,
        rotate_effort: str | None = None,
        auto_decide_enabled: bool | None = None,
        decide_interval_seconds: int | None = None,
        decide_model: str | None = None,
        decide_launcher: str | None = None,
        user_cooldown_seconds: int | None = None,
        max_consecutive_auto_accept: int | None = None,
        notify_enabled: bool | None = None,
        now: float | None = None,
    ) -> AutoModeConfig:
        """Atomically update auto-mode configuration in SQLite WAL."""
        if report_interval_seconds is not None and report_interval_seconds <= 0:
            raise CliError(
                "INVALID_INTERVAL",
                f"--interval must be a positive integer, got {report_interval_seconds!r}.",
                "Pass e.g. `--interval 600`.",
                exit_code=EXIT_USAGE,
            )
        if decide_interval_seconds is not None and decide_interval_seconds <= 0:
            raise CliError(
                "INVALID_INTERVAL",
                f"--interval must be a positive integer, got {decide_interval_seconds!r}.",
                "Pass e.g. `--interval 600`.",
                exit_code=EXIT_USAGE,
            )
        if user_cooldown_seconds is not None and user_cooldown_seconds < 0:
            raise CliError(
                "INVALID_COOLDOWN",
                f"--cooldown must be >= 0 seconds, got {user_cooldown_seconds!r}.",
                "Pass e.g. `--cooldown 300`.",
                exit_code=EXIT_USAGE,
            )
        if max_consecutive_auto_accept is not None and max_consecutive_auto_accept <= 0:
            raise CliError(
                "INVALID_CAP",
                f"--max-auto-accept must be >= 1, got {max_consecutive_auto_accept!r}.",
                "Pass e.g. `--max-auto-accept 5`.",
                exit_code=EXIT_USAGE,
            )
        if decide_model is not None and decide_model != "" and not decide_model.strip():
            raise CliError(
                "INVALID_MODEL",
                "--decide-model cannot be whitespace.",
                "Pass a model slug such as `sonnet`, or omit for the launcher default.",
                exit_code=EXIT_USAGE,
            )
        if decide_launcher is not None and decide_launcher != "" and not decide_launcher.strip():
            raise CliError(
                "INVALID_LAUNCHER",
                "--launcher cannot be whitespace.",
                "Pass a registered launcher name such as `claude`, `codex`, `agy`, or `auto`.",
                exit_code=EXIT_USAGE,
            )
        if wake_policy is not None and wake_policy not in VALID_WAKE_POLICIES:
            raise CliError(
                "INVALID_WAKE_POLICY",
                f"Unsupported wake policy {wake_policy!r}.",
                f"Choose one of: {', '.join(VALID_WAKE_POLICIES)}.",
                exit_code=EXIT_USAGE,
            )
        if rotate_effort is not None and rotate_effort not in VALID_EFFORT_LEVELS:
            raise CliError(
                "INVALID_EFFORT",
                f"Unsupported effort level {rotate_effort!r}.",
                f"Choose one of: {', '.join(VALID_EFFORT_LEVELS)}.",
                exit_code=EXIT_USAGE,
            )
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                cur = conn.execute("SELECT * FROM auto_config WHERE id = 1").fetchone()
                assert cur is not None
                new_enabled = int(bool(cur["enabled"]) if enabled is None else enabled)
                new_interval = (
                    int(cur["report_interval_seconds"])
                    if report_interval_seconds is None
                    else int(report_interval_seconds)
                )
                new_wake = str(cur["wake_policy"]) if wake_policy is None else wake_policy
                new_summary = (
                    cur["auto_config_summary"]
                    if auto_config_summary is None
                    else (auto_config_summary.strip() or None)
                )
                new_model = (
                    cur["rotate_model"] if rotate_model is None else (rotate_model.strip() or None)
                )
                new_effort = (
                    cur["rotate_effort"]
                    if rotate_effort is None
                    else (rotate_effort.strip() or None)
                )
                new_decide_enabled = int(
                    bool(cur["auto_decide_enabled"])
                    if auto_decide_enabled is None
                    else auto_decide_enabled
                )
                new_decide_interval = (
                    int(cur["decide_interval_seconds"])
                    if decide_interval_seconds is None
                    else int(decide_interval_seconds)
                )
                new_decide_launcher = (
                    cur["decide_launcher"]
                    if decide_launcher is None
                    else (decide_launcher.strip() or None)
                )
                cur_decide_model = (
                    str(cur["decide_model"])
                    if cur["decide_model"] is not None
                    else DEFAULT_AUTO_DECIDE_MODEL
                )
                if decide_model is None:
                    if (
                        decide_launcher is not None
                        and new_decide_launcher not in (None, "ay")
                        and cur["decide_launcher"] != new_decide_launcher
                        and cur_decide_model == LEGACY_AY_DEFAULT_MODEL
                    ):
                        new_decide_model = ""
                    else:
                        new_decide_model = cur_decide_model
                else:
                    new_decide_model = decide_model.strip()
                new_cooldown = (
                    int(cur["user_cooldown_seconds"])
                    if user_cooldown_seconds is None
                    else int(user_cooldown_seconds)
                )
                new_max_accept = (
                    int(cur["max_consecutive_auto_accept"])
                    if max_consecutive_auto_accept is None
                    else int(max_consecutive_auto_accept)
                )
                new_notify = int(
                    bool(cur["notify_enabled"]) if notify_enabled is None else notify_enabled
                )
                conn.execute(
                    """
                    UPDATE auto_config SET
                        enabled = ?,
                        report_interval_seconds = ?,
                        wake_policy = ?,
                        auto_config_summary = ?,
                        rotate_model = ?,
                        rotate_effort = ?,
                        updated_at = ?,
                        auto_decide_enabled = ?,
                        decide_interval_seconds = ?,
                        decide_model = ?,
                        decide_launcher = ?,
                        user_cooldown_seconds = ?,
                        max_consecutive_auto_accept = ?,
                        notify_enabled = ?
                    WHERE id = 1
                    """,
                    (
                        new_enabled,
                        new_interval,
                        new_wake,
                        new_summary,
                        new_model,
                        new_effort,
                        ts,
                        new_decide_enabled,
                        new_decide_interval,
                        new_decide_model,
                        new_decide_launcher,
                        new_cooldown,
                        new_max_accept,
                        new_notify,
                    ),
                )
        return self.get_config()

    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> DecisionRecord:
        return DecisionRecord(
            id=int(row["id"]),
            dedupe_key=row["dedupe_key"],
            binding_key=row["binding_key"],
            workspace_id=row["workspace_id"],
            label=row["label"],
            cwd=row["cwd"],
            pr_number=row["pr_number"],
            category=str(row["category"]),
            summary=str(row["summary"]),
            recommendation=row["recommendation"],
            detail=row["detail"],
            status=str(row["status"]),
            resolution_note=row["resolution_note"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            last_reported_at=(
                float(row["last_reported_at"]) if row["last_reported_at"] is not None else None
            ),
        )

    @staticmethod
    def _row_to_binding(row: sqlite3.Row) -> SpaceBindingRecord:
        return SpaceBindingRecord(
            binding_key=str(row["binding_key"]),
            workspace_id=row["workspace_id"],
            pane_id=row["pane_id"],
            label=row["label"],
            cwd=row["cwd"],
            pr_number=row["pr_number"],
            attention=row["attention"],
            agent_kind=row["agent_kind"],
            agent_status=row["agent_status"],
            subtabs_working=bool(row["subtabs_working"]),
            subtabs_blocked=bool(row["subtabs_blocked"]),
            last_seen_at=float(row["last_seen_at"]),
            updated_at=float(row["updated_at"]),
            paused=bool(row["paused"]),
            excluded=bool(row["excluded"]),
            pause_reason=row["pause_reason"],
            last_user_activity_at=(
                float(row["last_user_activity_at"])
                if row["last_user_activity_at"] is not None
                else None
            ),
            last_handled_hash=row["last_handled_hash"],
            last_handled_revision=(
                int(row["last_handled_revision"])
                if row["last_handled_revision"] is not None
                else None
            ),
            last_handled_action=row["last_handled_action"],
            last_auto_sent_at=(
                float(row["last_auto_sent_at"]) if row["last_auto_sent_at"] is not None else None
            ),
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> ActivityEventRecord:
        return ActivityEventRecord(
            id=int(row["id"]),
            ts=float(row["ts"]),
            binding_key=row["binding_key"],
            workspace_id=row["workspace_id"],
            label=row["label"],
            event_type=str(row["event_type"]),
            attention=row["attention"],
            prev_attention=row["prev_attention"],
            summary=str(row["summary"]),
            detail=row["detail"],
            source=str(row["source"]),
        )

    def add_decision(
        self,
        *,
        summary: str,
        category: str = "decision",
        workspace_id: str | None = None,
        label: str | None = None,
        cwd: str | None = None,
        pr_number: str | None = None,
        recommendation: str | None = None,
        detail: str | None = None,
        dedupe_key: str | None = None,
        binding_key: str | None = None,
        now: float | None = None,
    ) -> DecisionRecord:
        """Persist or update a pending human decision in SQLite WAL."""
        clean_summary = summary.strip()
        if not clean_summary:
            raise CliError(
                "EMPTY_DECISION",
                "Decision summary cannot be empty.",
                "Provide a non-empty summary describing what needs human judgment.",
                exit_code=EXIT_USAGE,
            )
        if category not in VALID_DECISION_CATEGORIES:
            raise CliError(
                "INVALID_CATEGORY",
                f"Unsupported decision category {category!r}.",
                f"Choose one of: {', '.join(sorted(VALID_DECISION_CATEGORIES))}.",
                exit_code=EXIT_USAGE,
            )
        norm_pr = _norm_pr(pr_number)
        norm_cwd = _norm_cwd(cwd)
        clean_ws = workspace_id.strip() if workspace_id and workspace_id.strip() else None
        clean_label = label.strip() if label and label.strip() else None
        clean_dedupe = dedupe_key.strip() if dedupe_key and dedupe_key.strip() else None
        ts = time.time() if now is None else now

        with self._connect() as conn:
            with self._write_tx(conn):
                if binding_key is None and clean_ws:
                    bound = conn.execute(
                        "SELECT binding_key, label, cwd, pr_number "
                        "FROM space_bindings WHERE workspace_id = ? LIMIT 1",
                        (clean_ws,),
                    ).fetchone()
                    if bound is not None:
                        binding_key = str(bound["binding_key"])
                        clean_label = clean_label or bound["label"]
                        norm_cwd = norm_cwd or bound["cwd"]
                        norm_pr = norm_pr or bound["pr_number"]
                if (
                    binding_key is None
                    and clean_ws is None
                    and norm_pr is None
                    and clean_label is not None
                ):
                    live_matches = conn.execute(
                        "SELECT binding_key, workspace_id, label, cwd, pr_number "
                        "FROM space_bindings "
                        "WHERE workspace_id IS NOT NULL "
                        "AND LOWER(TRIM(COALESCE(label, ''))) = LOWER(?)",
                        (clean_label,),
                    ).fetchall()
                    if norm_cwd is not None:
                        cwd_matches = [r for r in live_matches if _norm_cwd(r["cwd"]) == norm_cwd]
                        if cwd_matches:
                            live_matches = cwd_matches
                    if len(live_matches) == 1:
                        bound = live_matches[0]
                        binding_key = str(bound["binding_key"])
                        clean_ws = str(bound["workspace_id"])
                        norm_cwd = norm_cwd or bound["cwd"]
                        norm_pr = norm_pr or bound["pr_number"]
                    else:
                        binding_key = compute_space_binding_key(label=clean_label)
                if binding_key is None and any((norm_pr, norm_cwd, clean_label, clean_ws)):
                    binding_key = compute_space_binding_key(
                        pr_number=norm_pr,
                        cwd=norm_cwd,
                        label=clean_label,
                        workspace_id=clean_ws,
                    )

                existing = None
                if clean_dedupe is not None:
                    existing = conn.execute(
                        "SELECT id FROM decisions WHERE dedupe_key = ? AND status = 'open' LIMIT 1",
                        (clean_dedupe,),
                    ).fetchone()
                if existing is not None:
                    conn.execute(
                        """
                        UPDATE decisions SET
                            binding_key = COALESCE(?, binding_key),
                            workspace_id = COALESCE(?, workspace_id),
                            label = COALESCE(?, label),
                            cwd = COALESCE(?, cwd),
                            pr_number = COALESCE(?, pr_number),
                            category = ?,
                            summary = ?,
                            recommendation = COALESCE(?, recommendation),
                            detail = COALESCE(?, detail),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            binding_key,
                            clean_ws,
                            clean_label,
                            norm_cwd,
                            norm_pr,
                            category,
                            clean_summary,
                            recommendation.strip() if recommendation else None,
                            detail.strip() if detail else None,
                            ts,
                            existing["id"],
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM decisions WHERE id = ?", (existing["id"],)
                    ).fetchone()
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO decisions (
                            dedupe_key, binding_key, workspace_id, label, cwd,
                            pr_number, category, summary,
                            recommendation, detail, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                        """,
                        (
                            clean_dedupe,
                            binding_key,
                            clean_ws,
                            clean_label,
                            norm_cwd,
                            norm_pr,
                            category,
                            clean_summary,
                            recommendation.strip() if recommendation else None,
                            detail.strip() if detail else None,
                            ts,
                            ts,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM decisions WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                    self._insert_event_locked(
                        conn,
                        ts=ts,
                        binding_key=binding_key,
                        workspace_id=clean_ws,
                        label=clean_label,
                        event_type="decision_opened",
                        attention=None,
                        prev_attention=None,
                        summary=f"[{category}] {clean_summary}",
                        detail=recommendation,
                        source="cli",
                    )
        assert row is not None
        return self._row_to_decision(row)

    def get_decision(self, decision_id: int) -> DecisionRecord | None:
        """Return a single decision record by ID, or None if missing."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        return self._row_to_decision(row) if row is not None else None

    @staticmethod
    def _resolve_decisions_by_ids_locked(
        conn: sqlite3.Connection,
        ids: list[int],
        *,
        note: str,
        ts: float,
    ) -> int:
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"""
            UPDATE decisions SET
                status = 'resolved',
                resolution_note = ?,
                updated_at = ?,
                resolved_at = ?
            WHERE id IN ({placeholders}) AND status = 'open'
            """,
            [note, ts, ts, *ids],
        )
        return len(ids)

    def _archive_closed_space_decisions_locked(
        self,
        conn: sqlite3.Connection,
        *,
        ts: float,
        source: str,
        untouched_since_close: bool,
    ) -> int:
        """Dismiss open decisions of Spaces closed for `CLOSED_SPACE_ARCHIVE_GRACE` or longer.

        Machine-generated (`AUTO_DEDUPE_PREFIXES`) rows are resolved at close time; this archives
        the remaining manual and `blocked:` rows with an auditable note and event. The grace
        period keeps decisions across Herdr restarts, where Spaces vanish and rebind later.
        With `untouched_since_close`, rows created or reopened after the close are kept, so
        `hcmd auto decision reopen <id>` is stable. Free-standing rows (no binding) never match.
        """
        sql = (
            "SELECT d.id, d.binding_key, d.workspace_id, d.label, d.summary, "
            "b.label AS space_label FROM decisions d "
            "JOIN space_bindings b ON b.binding_key = d.binding_key "
            "WHERE d.status = 'open' AND b.workspace_id IS NULL AND b.attention = 'closed' "
            "AND b.last_seen_at <= ?"
        )
        if untouched_since_close:
            sql += " AND d.updated_at <= b.last_seen_at + ?"
            rows = conn.execute(
                sql, (ts - CLOSED_SPACE_ARCHIVE_GRACE, _CLOSE_DETECTION_SLACK)
            ).fetchall()
        else:
            rows = conn.execute(sql, (ts - CLOSED_SPACE_ARCHIVE_GRACE,)).fetchall()
        for row in rows:
            note = (
                f"{ARCHIVED_CLOSED_NOTE} "
                f"({row['space_label'] or row['label'] or row['binding_key']})"
            )
            conn.execute(
                "UPDATE decisions SET status = 'dismissed', resolution_note = ?, "
                "updated_at = ?, resolved_at = ? WHERE id = ? AND status = 'open'",
                (note, ts, ts, int(row["id"])),
            )
            self._insert_event_locked(
                conn,
                ts=ts,
                binding_key=row["binding_key"],
                workspace_id=row["workspace_id"],
                label=row["label"],
                event_type="decision_archived",
                attention="closed",
                prev_attention=None,
                summary=f"Decision #{row['id']} archived (space closed): {row['summary']}",
                detail=note,
                source=source,
            )
        return len(rows)

    def reopen_decision(self, decision_id: int, *, now: float | None = None) -> DecisionRecord:
        """Reopen a resolved or dismissed decision (for example one archived on Space close)."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                row = conn.execute(
                    "SELECT * FROM decisions WHERE id = ?", (decision_id,)
                ).fetchone()
                if row is None:
                    raise CliError(
                        "DECISION_NOT_FOUND",
                        f"Decision #{decision_id} was not found.",
                        "Run `hcmd auto decision list --status all` to inspect IDs.",
                        exit_code=EXIT_DOMAIN,
                    )
                if row["status"] == "open":
                    return self._row_to_decision(row)
                dedupe = row["dedupe_key"]
                if dedupe is not None:
                    clash = conn.execute(
                        "SELECT id FROM decisions WHERE dedupe_key = ? AND status = 'open' LIMIT 1",
                        (dedupe,),
                    ).fetchone()
                    if clash is not None:
                        raise CliError(
                            "DECISION_REOPEN_CONFLICT",
                            f"Decision #{clash['id']} is already open with the same dedupe key.",
                            f"Resolve #{clash['id']} first or keep using it.",
                            exit_code=EXIT_DOMAIN,
                        )
                conn.execute(
                    """
                    UPDATE decisions SET
                        status = 'open',
                        resolution_note = NULL,
                        resolved_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, decision_id),
                )
                self._insert_event_locked(
                    conn,
                    ts=ts,
                    binding_key=row["binding_key"],
                    workspace_id=row["workspace_id"],
                    label=row["label"],
                    event_type="decision_reopened",
                    attention=None,
                    prev_attention=None,
                    summary=f"Decision #{decision_id} reopened: {row['summary']}",
                    detail=row["resolution_note"],
                    source="cli",
                )
                updated = conn.execute(
                    "SELECT * FROM decisions WHERE id = ?", (decision_id,)
                ).fetchone()
        return self._row_to_decision(updated)

    def list_decisions(
        self,
        *,
        status: str = "open",
        workspace_id: str | None = None,
        pr_number: str | None = None,
        limit: int = 50,
    ) -> list[DecisionRecord]:
        """List stored decisions filtered by status, workspace, or PR."""
        if status != "all" and status not in VALID_DECISION_STATUSES:
            raise CliError(
                "INVALID_STATUS",
                f"Unsupported decision status {status!r}.",
                "Choose one of: open, resolved, dismissed, all.",
                exit_code=EXIT_USAGE,
            )
        norm_pr = _norm_pr(pr_number)
        clauses: list[str] = []
        params: list[Any] = []
        if status != "all":
            clauses.append("status = ?")
            params.append(status)
        if workspace_id:
            clauses.append("workspace_id = ?")
            params.append(workspace_id.strip())
        if norm_pr:
            clauses.append("pr_number = ?")
            params.append(norm_pr)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM decisions {where} "
            "ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, "
            "CASE WHEN category = 'blocked' THEN 0 ELSE 1 END, created_at ASC, id ASC "
            "LIMIT ?"
        )
        params.append(max(1, limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_decision(r) for r in rows]

    def resolve_decisions(
        self,
        *,
        decision_id: int | None = None,
        dedupe_key: str | None = None,
        workspace_id: str | None = None,
        resolve_all: bool = False,
        status: str = "resolved",
        note: str | None = None,
        now: float | None = None,
    ) -> list[DecisionRecord]:
        """Mark matching open decisions as resolved or dismissed."""
        if status not in ("resolved", "dismissed"):
            raise CliError(
                "INVALID_STATUS",
                f"Resolution status must be 'resolved' or 'dismissed', got {status!r}.",
                "Pass `resolved` or `dismissed`.",
                exit_code=EXIT_USAGE,
            )
        if (
            not resolve_all
            and decision_id is None
            and not (dedupe_key and dedupe_key.strip())
            and not (workspace_id and workspace_id.strip())
        ):
            raise CliError(
                "MISSING_TARGET",
                "Specify a decision ID, `--dedupe-key`, `--workspace`, or `--all`.",
                "Run `hcmd auto decision list` to see open decision IDs.",
                exit_code=EXIT_USAGE,
            )
        ts = time.time() if now is None else now
        clean_note = note.strip() if note and note.strip() else None

        clauses = ["status = 'open'"]
        params: list[Any] = []
        if decision_id is not None:
            clauses.append("id = ?")
            params.append(decision_id)
        if dedupe_key and dedupe_key.strip():
            clauses.append("dedupe_key = ?")
            params.append(dedupe_key.strip())
        if workspace_id and workspace_id.strip():
            clauses.append("workspace_id = ?")
            params.append(workspace_id.strip())

        where = " AND ".join(clauses)
        with self._connect() as conn:
            with self._write_tx(conn):
                targets = conn.execute(
                    f"SELECT * FROM decisions WHERE {where} ORDER BY id ASC", params
                ).fetchall()
                if decision_id is not None and not targets:
                    any_row = conn.execute(
                        "SELECT id, status FROM decisions WHERE id = ?", (decision_id,)
                    ).fetchone()
                    if any_row is None:
                        raise CliError(
                            "DECISION_NOT_FOUND",
                            f"Decision #{decision_id} was not found.",
                            "Run `hcmd auto decision list --status all` to inspect IDs.",
                            exit_code=EXIT_DOMAIN,
                        )
                    return []
                resolved_ids = [int(r["id"]) for r in targets]
                if not resolved_ids:
                    return []
                placeholders = ",".join("?" for _ in resolved_ids)
                conn.execute(
                    f"""
                    UPDATE decisions SET
                        status = ?,
                        resolution_note = COALESCE(?, resolution_note),
                        updated_at = ?,
                        resolved_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    [status, clean_note, ts, ts, *resolved_ids],
                )
                for row in targets:
                    self._insert_event_locked(
                        conn,
                        ts=ts,
                        binding_key=row["binding_key"],
                        workspace_id=row["workspace_id"],
                        label=row["label"],
                        event_type=f"decision_{status}",
                        attention=None,
                        prev_attention=None,
                        summary=f"Decision #{row['id']} {status}: {row['summary']}",
                        detail=clean_note,
                        source="cli",
                    )
                updated_rows = conn.execute(
                    f"SELECT * FROM decisions WHERE id IN ({placeholders}) ORDER BY id ASC",
                    resolved_ids,
                ).fetchall()
                affected_bkeys = {str(r["binding_key"]) for r in targets if r["binding_key"]}
                for bkey in affected_bkeys:
                    remaining_open = conn.execute(
                        "SELECT 1 FROM decisions WHERE binding_key = ? AND status = 'open' LIMIT 1",
                        (bkey,),
                    ).fetchone()
                    if remaining_open is None:
                        conn.execute(
                            """
                            UPDATE space_bindings SET
                                paused = 0,
                                pause_reason = NULL,
                                updated_at = ?
                            WHERE binding_key = ?
                              AND paused = 1
                              AND pause_reason LIKE 'auto_escalate:%'
                            """,
                            (ts, bkey),
                        )
        return [self._row_to_decision(r) for r in updated_rows]

    def sync_live_spaces(
        self,
        spaces: Sequence[SpaceSnapshot],
        *,
        blocked_snippets: Mapping[str, str] | None = None,
        source: str = "daemon",
        now: float | None = None,
    ) -> RebindResult:
        """Sync live Herdr spaces into SQLite WAL, rebinding natural keys after restarts."""
        ts = time.time() if now is None else now
        snippets = blocked_snippets or {}
        cmd_ws, cmd_cwd = self.get_commander_identity()
        live_spaces = [
            s
            for s in spaces
            if not s.deleted_hint
            and not is_commander_self_space(
                s,
                commander_workspace_id=cmd_ws,
                commander_cwd=cmd_cwd,
            )
        ]

        rebound_count = 0
        new_events = 0
        auto_opened = 0
        auto_resolved = 0
        closed_count = 0

        with self._connect() as conn:
            with self._write_tx(conn):
                existing_rows = conn.execute("SELECT * FROM space_bindings").fetchall()
                by_bkey = {str(r["binding_key"]): r for r in existing_rows}
                by_ws = {
                    str(r["workspace_id"]): r
                    for r in existing_rows
                    if r["workspace_id"] and str(r["workspace_id"]).strip()
                }
                by_pr: dict[str, list[sqlite3.Row]] = {}
                by_cwd: dict[str, list[sqlite3.Row]] = {}
                for r in existing_rows:
                    if r["pr_number"] and str(r["pr_number"]).strip():
                        by_pr.setdefault(str(r["pr_number"]), []).append(r)
                    if r["cwd"] and str(r["cwd"]).strip():
                        by_cwd.setdefault(str(r["cwd"]), []).append(r)

                live_ws_ids = {s.workspace_id for s in live_spaces}

                def _order_key(sp: SpaceSnapshot) -> tuple[int, int, int, str]:
                    existing_owner = by_ws.get(sp.workspace_id)
                    base_k = binding_key_for_space(sp)
                    owns_exact = existing_owner is not None and str(
                        existing_owner["binding_key"]
                    ) in {base_k, f"{base_k}#ws:{sp.workspace_id}"}
                    has_agent = 0 if (sp.primary_pane and sp.primary_pane.agent_kind) else 1
                    return (0 if owns_exact else 1, has_agent, sp.number, sp.workspace_id)

                ordered_spaces = sorted(live_spaces, key=_order_key)
                claimed_bkeys: set[str] = set()
                matched_prev_keys: set[str] = set()

                def _can_reuse_prev(
                    row: sqlite3.Row | None,
                    ws_id: str,
                    *,
                    space_label: str = "",
                    pr_num: str | None = None,
                ) -> bool:
                    if row is None:
                        return False
                    row_bkey = str(row["binding_key"])
                    if row_bkey in claimed_bkeys:
                        return False
                    row_ws = row["workspace_id"]
                    if row_ws is not None and str(row_ws) == ws_id:
                        return True
                    if row_ws is not None and str(row_ws) in live_ws_ids:
                        return False
                    if (
                        row_bkey.startswith("cwd:")
                        and not (pr_num and row["pr_number"] and str(row["pr_number"]) == pr_num)
                        and not _labels_compatible(row["label"], space_label)
                    ):
                        return False
                    return True

                for space in ordered_spaces:
                    base_bkey = binding_key_for_space(space)
                    disambig_bkey = f"{base_bkey}#ws:{space.workspace_id}"
                    cwd = _norm_cwd(space.primary_pane.cwd if space.primary_pane else None)
                    pr_num = extract_pr_hint(space.label, cwd)
                    pane_id = space.primary_pane.pane_id if space.primary_pane else None
                    agent_kind = space.primary_pane.agent_kind if space.primary_pane else None
                    agent_status = (
                        space.primary_pane.effective_status if space.primary_pane else None
                    )
                    subtabs_working = space.sub_tabs.any_working
                    subtabs_blocked = space.sub_tabs.any_blocked

                    ws_cand = by_ws.get(space.workspace_id)
                    prev: sqlite3.Row | None = None
                    if _can_reuse_prev(
                        ws_cand, space.workspace_id, space_label=space.label, pr_num=pr_num
                    ):
                        prev = ws_cand
                    else:
                        candidates: list[sqlite3.Row | None] = [
                            by_bkey.get(base_bkey),
                            by_bkey.get(disambig_bkey),
                        ]
                        if pr_num:
                            candidates.extend(by_pr.get(pr_num, ()))
                        if cwd:
                            candidates.extend(by_cwd.get(cwd, ()))

                        reusable = [
                            cand
                            for cand in candidates
                            if _can_reuse_prev(
                                cand, space.workspace_id, space_label=space.label, pr_num=pr_num
                            )
                        ]
                        clean_sp_label = space.label.strip().lower()
                        if clean_sp_label:
                            for cand in reusable:
                                assert cand is not None
                                if str(cand["label"] or "").strip().lower() == clean_sp_label:
                                    prev = cand
                                    break
                        if prev is None and reusable:
                            prev = reusable[0]

                    def _base_bkey_available(
                        bkey: str = base_bkey,
                        ws_id: str = space.workspace_id,
                        sp_label: str = space.label,
                    ) -> bool:
                        if bkey in claimed_bkeys:
                            return False
                        base_row = by_bkey.get(bkey)
                        base_owner_live = (
                            base_row is not None
                            and base_row["workspace_id"] is not None
                            and str(base_row["workspace_id"]) in live_ws_ids
                            and str(base_row["workspace_id"]) != ws_id
                        )
                        base_row_other_task = (
                            base_row is not None
                            and bkey.startswith("cwd:")
                            and not _labels_compatible(base_row["label"], sp_label)
                        )
                        return not base_owner_live and not base_row_other_task

                    if prev is not None:
                        effective_bkey = str(prev["binding_key"])
                        if str(prev["workspace_id"] or "") == space.workspace_id:
                            old_bkey = effective_bkey
                            old_prefix = old_bkey.split(":", 1)[0]
                            should_rekey = (
                                old_prefix == "pr" and pr_num is None and cwd is not None
                            ) or (
                                old_prefix == "cwd"
                                and "#ws:" in old_bkey
                                and cwd is not None
                                and base_bkey != old_bkey.split("#ws:", 1)[0]
                            )
                            if should_rekey:
                                new_bkey = base_bkey if _base_bkey_available() else disambig_bkey
                                if new_bkey != old_bkey:
                                    if new_bkey in by_bkey:
                                        conn.execute(
                                            "DELETE FROM space_bindings WHERE binding_key = ?",
                                            (new_bkey,),
                                        )
                                    conn.execute(
                                        "UPDATE space_bindings SET binding_key = ? "
                                        "WHERE binding_key = ?",
                                        (new_bkey, old_bkey),
                                    )
                                    conn.execute(
                                        "UPDATE decisions SET binding_key = ?, updated_at = ? "
                                        "WHERE binding_key = ?",
                                        (new_bkey, ts, old_bkey),
                                    )
                                    existing_new_blk = conn.execute(
                                        "SELECT 1 FROM decisions "
                                        "WHERE dedupe_key = ? AND status = 'open' LIMIT 1",
                                        (f"blocked:{new_bkey}",),
                                    ).fetchone()
                                    if existing_new_blk is None:
                                        conn.execute(
                                            "UPDATE decisions SET dedupe_key = ?, updated_at = ? "
                                            "WHERE dedupe_key = ? AND status = 'open'",
                                            (
                                                f"blocked:{new_bkey}",
                                                ts,
                                                f"blocked:{old_bkey}",
                                            ),
                                        )
                                    conn.execute(
                                        "UPDATE circuit_breaker_spaces SET binding_key = ? "
                                        "WHERE binding_key = ?",
                                        (new_bkey, old_bkey),
                                    )
                                    by_bkey.pop(old_bkey, None)
                                    by_bkey[new_bkey] = prev
                                    effective_bkey = new_bkey
                    else:
                        if _base_bkey_available():
                            effective_bkey = base_bkey
                        else:
                            effective_bkey = disambig_bkey
                            existing_disambig = by_bkey.get(effective_bkey)
                            if _can_reuse_prev(
                                existing_disambig,
                                space.workspace_id,
                                space_label=space.label,
                                pr_num=pr_num,
                            ):
                                prev = existing_disambig

                    claimed_bkeys.add(effective_bkey)

                    user_activity_ts: float | None = None
                    if prev is not None:
                        matched_prev_keys.add(effective_bkey)
                        prev_ws = prev["workspace_id"]
                        prev_att = prev["attention"]
                        if not bool(prev["was_focused"]) and space.focused:
                            user_activity_ts = ts
                        if (
                            prev_att in {"done", "idle", "blocked", "shell"}
                            and space.attention == "working"
                        ):
                            last_auto = prev["last_auto_sent_at"]
                            if last_auto is None or (ts - float(last_auto)) > 30.0:
                                user_activity_ts = ts
                        if prev_ws != space.workspace_id:
                            rebound_count += 1
                            self._rebind_circuit_breaker_locked(
                                conn,
                                prev_ws=str(prev_ws) if prev_ws else None,
                                new_ws=space.workspace_id,
                                binding_key=effective_bkey,
                            )
                            ws_from = str(prev_ws) if prev_ws else "offline"
                            self._insert_event_locked(
                                conn,
                                ts=ts,
                                binding_key=effective_bkey,
                                workspace_id=space.workspace_id,
                                label=space.label,
                                event_type="space_rebound",
                                attention=space.attention,
                                prev_attention=prev_att,
                                summary=(
                                    f"Rebound {space.label} ({ws_from} -> {space.workspace_id})"
                                ),
                                source=source,
                            )
                            new_events += 1
                        if prev_att != space.attention:
                            self._insert_event_locked(
                                conn,
                                ts=ts,
                                binding_key=effective_bkey,
                                workspace_id=space.workspace_id,
                                label=space.label,
                                event_type="attention_changed",
                                attention=space.attention,
                                prev_attention=prev_att,
                                summary=f"{space.label}: {prev_att} -> {space.attention}",
                                source=source,
                            )
                            new_events += 1
                        if not bool(prev["subtabs_blocked"]) and subtabs_blocked:
                            self._insert_event_locked(
                                conn,
                                ts=ts,
                                binding_key=effective_bkey,
                                workspace_id=space.workspace_id,
                                label=space.label,
                                event_type="subtab_blocked",
                                attention=space.attention,
                                prev_attention=prev_att,
                                summary=f"{space.label}: sub-tab entered blocked state",
                                source=source,
                            )
                            new_events += 1
                        elif bool(prev["subtabs_working"]) and not subtabs_working:
                            self._insert_event_locked(
                                conn,
                                ts=ts,
                                binding_key=effective_bkey,
                                workspace_id=space.workspace_id,
                                label=space.label,
                                event_type="subtabs_settled",
                                attention=space.attention,
                                prev_attention=prev_att,
                                summary=f"{space.label}: sub-tabs settled",
                                source=source,
                            )
                            new_events += 1
                    else:
                        self._insert_event_locked(
                            conn,
                            ts=ts,
                            binding_key=effective_bkey,
                            workspace_id=space.workspace_id,
                            label=space.label,
                            event_type="space_discovered",
                            attention=space.attention,
                            prev_attention=None,
                            summary=f"Discovered {space.label} ({space.attention})",
                            source=source,
                        )
                        new_events += 1

                    # Auto-resolve superseded turn-based auto-decisions before rebinding open rows.
                    clean_label = space.label.strip()
                    if clean_label:
                        label_stale_rows = conn.execute(
                            "SELECT id FROM decisions "
                            f"WHERE status = 'open' AND {_AUTO_DEDUPE_SQL} "
                            "AND (binding_key = ? OR workspace_id = ?) "
                            "AND label IS NOT NULL AND TRIM(label) != '' AND TRIM(label) != ?",
                            (effective_bkey, space.workspace_id, clean_label),
                        ).fetchall()
                        auto_resolved += self._resolve_decisions_by_ids_locked(
                            conn,
                            [int(r["id"]) for r in label_stale_rows],
                            note=f"auto-resolved: space label changed (-> {clean_label})",
                            ts=ts,
                        )
                    if space.attention == "working":
                        conn.execute(
                            f"UPDATE space_bindings SET {_TRIAGE_CLEAR_SQL} WHERE binding_key = ?",
                            (effective_bkey,),
                        )
                        working_rows = conn.execute(
                            "SELECT id FROM decisions "
                            f"WHERE status = 'open' AND {_AUTO_DEDUPE_SQL} "
                            "AND (binding_key = ? OR workspace_id = ?)",
                            (effective_bkey, space.workspace_id),
                        ).fetchall()
                        auto_resolved += self._resolve_decisions_by_ids_locked(
                            conn,
                            [int(r["id"]) for r in working_rows],
                            note="auto-resolved: space resumed working",
                            ts=ts,
                        )
                    else:
                        resumed_rows = conn.execute(
                            "SELECT id FROM decisions "
                            f"WHERE status = 'open' AND {_AUTO_DEDUPE_SQL} "
                            "AND (binding_key = ? OR workspace_id = ?) "
                            "AND EXISTS ("
                            "  SELECT 1 FROM activity_events ae "
                            "  WHERE ae.event_type = 'attention_changed' "
                            "    AND ae.attention = 'working' "
                            "    AND ae.ts > decisions.created_at "
                            "    AND (ae.binding_key = decisions.binding_key "
                            "         OR ae.workspace_id = decisions.workspace_id)"
                            ")",
                            (effective_bkey, space.workspace_id),
                        ).fetchall()
                        auto_resolved += self._resolve_decisions_by_ids_locked(
                            conn,
                            [int(r["id"]) for r in resumed_rows],
                            note="auto-resolved: space resumed working after decision",
                            ts=ts,
                        )

                    # Keep open decisions and circuit-breaker rows aligned with the live Space.
                    conn.execute(
                        "UPDATE decisions SET workspace_id = ?, updated_at = ? "
                        "WHERE binding_key = ? AND status = 'open' "
                        "AND (workspace_id IS NULL OR workspace_id != ?) "
                        "AND (label IS NULL OR TRIM(label) = '' OR ? = '' "
                        "OR LOWER(TRIM(label)) = LOWER(?))",
                        (
                            space.workspace_id,
                            ts,
                            effective_bkey,
                            space.workspace_id,
                            clean_label,
                            clean_label,
                        ),
                    )
                    conn.execute(
                        "UPDATE circuit_breaker_spaces SET binding_key = ? "
                        "WHERE workspace_id = ? AND (binding_key IS NULL OR binding_key != ?)",
                        (effective_bkey, space.workspace_id, effective_bkey),
                    )
                    self._rebind_circuit_breaker_locked(
                        conn,
                        prev_ws=None,
                        new_ws=space.workspace_id,
                        binding_key=effective_bkey,
                    )

                    has_identity = bool(space.label.strip()) or cwd is not None
                    eff_pr_num = (
                        pr_num
                        if has_identity
                        else (prev["pr_number"] if prev is not None else None)
                    )

                    conn.execute(
                        """
                        INSERT INTO space_bindings (
                            binding_key, workspace_id, pane_id, label, cwd,
                            pr_number, attention, agent_kind, agent_status,
                            subtabs_working, subtabs_blocked, last_seen_at, updated_at,
                            was_focused, last_user_activity_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(binding_key) DO UPDATE SET
                            workspace_id = excluded.workspace_id,
                            pane_id = excluded.pane_id,
                            label = excluded.label,
                            cwd = COALESCE(excluded.cwd, space_bindings.cwd),
                            pr_number = excluded.pr_number,
                            attention = excluded.attention,
                            agent_kind = excluded.agent_kind,
                            agent_status = excluded.agent_status,
                            subtabs_working = excluded.subtabs_working,
                            subtabs_blocked = excluded.subtabs_blocked,
                            last_seen_at = excluded.last_seen_at,
                            updated_at = excluded.updated_at,
                            was_focused = excluded.was_focused,
                            last_user_activity_at = COALESCE(
                                excluded.last_user_activity_at,
                                space_bindings.last_user_activity_at
                            )
                        """,
                        (
                            effective_bkey,
                            space.workspace_id,
                            pane_id,
                            space.label,
                            cwd,
                            eff_pr_num,
                            space.attention,
                            agent_kind,
                            agent_status,
                            int(subtabs_working),
                            int(subtabs_blocked),
                            ts,
                            ts,
                            int(space.focused),
                            user_activity_ts,
                        ),
                    )

                    if (
                        space.attention == "working"
                        and prev is not None
                        and bool(prev["paused"])
                        and str(prev["pause_reason"] or "").startswith("auto_escalate:")
                    ):
                        conn.execute(
                            "UPDATE space_bindings "
                            "SET paused = 0, pause_reason = NULL, updated_at = ? "
                            "WHERE binding_key = ?",
                            (ts, effective_bkey),
                        )
                        self._insert_event_locked(
                            conn,
                            ts=ts,
                            binding_key=effective_bkey,
                            workspace_id=space.workspace_id,
                            label=space.label,
                            event_type="auto_resumed",
                            attention=space.attention,
                            prev_attention=prev["attention"],
                            summary=f"{space.label}: auto-resumed after space started working",
                            source=source,
                        )
                        new_events += 1

                    blocked_key = f"blocked:{effective_bkey}"
                    is_blocked = space.attention == "blocked" or subtabs_blocked
                    if is_blocked:
                        summary = (
                            f"Sub-tab blocked in {space.label}"
                            if subtabs_blocked and space.attention != "blocked"
                            else f"Agent blocked in {space.label}"
                        )
                        detail = snippets.get(space.workspace_id)
                        existing_blk = conn.execute(
                            "SELECT id FROM decisions "
                            "WHERE dedupe_key = ? AND status = 'open' LIMIT 1",
                            (blocked_key,),
                        ).fetchone()
                        if existing_blk is not None:
                            conn.execute(
                                """
                                UPDATE decisions SET
                                    workspace_id = ?,
                                    label = ?,
                                    summary = ?,
                                    detail = COALESCE(?, detail),
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    space.workspace_id,
                                    space.label,
                                    summary,
                                    detail,
                                    ts,
                                    existing_blk["id"],
                                ),
                            )
                        else:
                            conn.execute(
                                """
                                INSERT INTO decisions (
                                    dedupe_key, binding_key, workspace_id, label, cwd,
                                    pr_number, category, summary,
                                    detail, status, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, 'blocked', ?, ?, 'open', ?, ?)
                                """,
                                (
                                    blocked_key,
                                    effective_bkey,
                                    space.workspace_id,
                                    space.label,
                                    cwd,
                                    eff_pr_num,
                                    summary,
                                    detail,
                                    ts,
                                    ts,
                                ),
                            )
                            auto_opened += 1
                    else:
                        open_blk = conn.execute(
                            "SELECT id FROM decisions WHERE dedupe_key = ? AND status = 'open'",
                            (blocked_key,),
                        ).fetchall()
                        if open_blk:
                            ids = [int(r["id"]) for r in open_blk]
                            placeholders = ",".join("?" for _ in ids)
                            conn.execute(
                                f"""
                                UPDATE decisions SET
                                    status = 'resolved',
                                    resolution_note = 'auto-resolved: space left blocked state',
                                    updated_at = ?,
                                    resolved_at = ?
                                WHERE id IN ({placeholders})
                                """,
                                [ts, ts, *ids],
                            )
                            auto_resolved += len(ids)

                # Mark previously-live spaces that vanished as closed (once).
                for bkey, prev in by_bkey.items():
                    if bkey in matched_prev_keys:
                        continue
                    if prev["attention"] == "closed" or prev["workspace_id"] is None:
                        continue
                    closed_count += 1
                    conn.execute(
                        """
                        UPDATE space_bindings SET
                            workspace_id = NULL,
                            pane_id = NULL,
                            attention = 'closed',
                            subtabs_working = 0,
                            subtabs_blocked = 0,
                            updated_at = ?
                        WHERE binding_key = ?
                        """,
                        (ts, bkey),
                    )
                    self._insert_event_locked(
                        conn,
                        ts=ts,
                        binding_key=bkey,
                        workspace_id=prev["workspace_id"],
                        label=prev["label"],
                        event_type="space_closed",
                        attention="closed",
                        prev_attention=prev["attention"],
                        summary=f"Closed {prev['label'] or prev['workspace_id']}",
                        source=source,
                    )
                    new_events += 1
                    closed_dec_rows = conn.execute(
                        "SELECT id FROM decisions "
                        f"WHERE status = 'open' AND {_AUTO_DEDUPE_SQL} "
                        "AND (binding_key = ? OR workspace_id = ?)",
                        (bkey, prev["workspace_id"]),
                    ).fetchall()
                    auto_resolved += self._resolve_decisions_by_ids_locked(
                        conn,
                        [int(r["id"]) for r in closed_dec_rows],
                        note="auto-resolved: space closed",
                        ts=ts,
                    )

                remaining_auto_rows = conn.execute(
                    "SELECT id, workspace_id, binding_key FROM decisions "
                    f"WHERE status = 'open' AND {_AUTO_DEDUPE_SQL}"
                ).fetchall()
                orphan_ids = [
                    int(r["id"])
                    for r in remaining_auto_rows
                    if (r["workspace_id"] not in live_ws_ids)
                    and (r["binding_key"] not in claimed_bkeys)
                ]
                auto_resolved += self._resolve_decisions_by_ids_locked(
                    conn,
                    orphan_ids,
                    note="auto-resolved: space offline",
                    ts=ts,
                )
                auto_resolved += self._archive_closed_space_decisions_locked(
                    conn, ts=ts, source=source, untouched_since_close=True
                )

        return RebindResult(
            rebound_spaces=rebound_count,
            new_events=new_events,
            auto_decisions_opened=auto_opened,
            auto_decisions_resolved=auto_resolved,
            closed_spaces=closed_count,
        )

    def _rebind_circuit_breaker_locked(
        self,
        conn: sqlite3.Connection,
        *,
        prev_ws: str | None,
        new_ws: str,
        binding_key: str,
    ) -> None:
        old_row = None
        if prev_ws:
            old_row = conn.execute(
                "SELECT * FROM circuit_breaker_spaces WHERE workspace_id = ?", (prev_ws,)
            ).fetchone()
        if old_row is None:
            old_row = conn.execute(
                "SELECT * FROM circuit_breaker_spaces WHERE binding_key = ? "
                "AND workspace_id != ? LIMIT 1",
                (binding_key, new_ws),
            ).fetchone()
        if old_row is None:
            return
        old_ws = str(old_row["workspace_id"])
        target_exists = conn.execute(
            "SELECT 1 FROM circuit_breaker_spaces WHERE workspace_id = ?", (new_ws,)
        ).fetchone()
        if target_exists is None:
            conn.execute(
                "UPDATE circuit_breaker_spaces SET workspace_id = ?, binding_key = ? "
                "WHERE workspace_id = ?",
                (new_ws, binding_key, old_ws),
            )
        else:
            conn.execute(
                "UPDATE circuit_breaker_spaces SET binding_key = ? WHERE workspace_id = ?",
                (binding_key, new_ws),
            )
        conn.execute(
            "UPDATE circuit_breaker_prs SET last_workspace_id = ? WHERE last_workspace_id = ?",
            (new_ws, old_ws),
        )

    def record_activity_event(
        self,
        *,
        event_type: str,
        summary: str,
        workspace_id: str | None = None,
        label: str | None = None,
        binding_key: str | None = None,
        attention: str | None = None,
        prev_attention: str | None = None,
        detail: str | None = None,
        source: str = "daemon",
        now: float | None = None,
    ) -> int:
        """Append one activity event row in SQLite WAL."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                return self._insert_event_locked(
                    conn,
                    ts=ts,
                    binding_key=binding_key,
                    workspace_id=workspace_id,
                    label=label,
                    event_type=event_type,
                    attention=attention,
                    prev_attention=prev_attention,
                    summary=summary,
                    detail=detail,
                    source=source,
                )

    def prune_old_events(
        self, *, retain_seconds: float = 7 * 86400.0, now: float | None = None
    ) -> int:
        """Remove `activity_events` older than `retain_seconds`."""
        cutoff = (time.time() if now is None else now) - max(60.0, retain_seconds)
        with self._connect() as conn:
            with self._write_tx(conn):
                cur = conn.execute("DELETE FROM activity_events WHERE ts < ?", (cutoff,))
                return int(cur.rowcount or 0)

    def set_daemon_heartbeat(
        self,
        *,
        pid: int | None,
        herdr_connected: bool | None,
        now: float | None = None,
    ) -> None:
        """Persist daemon PID, heartbeat timestamp, and Herdr socket status."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('daemon_pid', ?)",
                    ("" if pid is None else str(pid),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('daemon_heartbeat_at', ?)",
                    (str(ts),),
                )
                if herdr_connected is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) "
                        "VALUES ('daemon_herdr_connected', ?)",
                        ("1" if herdr_connected else "0",),
                    )

    def get_daemon_health(self, lock_path: Path | None = None) -> DaemonHealth:
        """Inspect daemon liveness, Herdr connectivity, and WAL journal mode."""
        with self._connect() as conn:
            journal_row = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = str(journal_row[0]).lower() if journal_row else "unknown"
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute(
                    "SELECT key, value FROM meta WHERE key IN "
                    "('daemon_pid', 'daemon_heartbeat_at', "
                    "'daemon_herdr_connected', 'last_report_at', 'last_decide_at')"
                ).fetchall()
            }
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

        hb = float(meta["daemon_heartbeat_at"]) if meta.get("daemon_heartbeat_at") else None
        last_rep = float(meta["last_report_at"]) if meta.get("last_report_at") else None
        last_dec = float(meta["last_decide_at"]) if meta.get("last_decide_at") else None
        hc_raw = meta.get("daemon_herdr_connected")
        herdr_conn = None if hc_raw is None else (hc_raw == "1")
        return DaemonHealth(
            running=running,
            pid=pid if running else None,
            herdr_connected=herdr_conn,
            last_heartbeat_at=hb,
            last_report_at=last_rep,
            db_path=str(self.db_path),
            journal_mode=journal_mode,
            last_decide_at=last_dec,
        )

    def build_report(
        self,
        *,
        since_ts: float | None = None,
        now: float | None = None,
        mark_reported: bool = False,
        live_refreshed: bool = False,
        lock_path: Path | None = None,
    ) -> AutoReportResult:
        """Build a periodic summary report with sticky open decisions."""
        ts = time.time() if now is None else now
        config = self.get_config()
        daemon = self.get_daemon_health(lock_path=lock_path)
        interval = config.report_interval_seconds
        window_start = (
            since_ts
            if since_ts is not None
            else (daemon.last_report_at if daemon.last_report_at is not None else ts - interval)
        )

        with self._connect() as conn:
            if mark_reported:
                with self._write_tx(conn):
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_report_at', ?)",
                        (str(ts),),
                    )
                    conn.execute(
                        "UPDATE decisions SET last_reported_at = ? WHERE status = 'open'",
                        (ts,),
                    )
            open_rows = conn.execute(
                """
                SELECT * FROM decisions WHERE status = 'open'
                ORDER BY CASE WHEN category = 'blocked' THEN 0 ELSE 1 END, created_at ASC, id ASC
                """
            ).fetchall()
            space_rows = conn.execute(
                """
                SELECT * FROM space_bindings
                WHERE workspace_id IS NOT NULL OR updated_at >= ?
                ORDER BY CASE WHEN attention = 'blocked' THEN 0
                              WHEN attention = 'done' THEN 1
                              WHEN attention = 'working' THEN 2
                              WHEN attention = 'closed' THEN 4
                              ELSE 3 END,
                         label ASC, binding_key ASC
                """,
                (window_start,),
            ).fetchall()
            event_rows = conn.execute(
                "SELECT * FROM activity_events WHERE ts >= ? ORDER BY ts DESC, id DESC LIMIT 40",
                (window_start,),
            ).fetchall()
            cb_state = self._read_auto_state_locked(conn)

        open_decisions = tuple(self._row_to_decision(r) for r in open_rows)
        spaces = tuple(self._row_to_binding(r) for r in space_rows)
        events = tuple(self._row_to_event(r) for r in reversed(event_rows))
        counts: dict[str, int] = {}
        for sp in spaces:
            if sp.workspace_id is None:
                continue
            key = sp.attention or "unknown"
            counts[key] = counts.get(key, 0) + 1
        if mark_reported:
            daemon = DaemonHealth(
                running=daemon.running,
                pid=daemon.pid,
                herdr_connected=daemon.herdr_connected,
                last_heartbeat_at=daemon.last_heartbeat_at,
                last_report_at=ts,
                db_path=daemon.db_path,
                journal_mode=daemon.journal_mode,
                last_decide_at=daemon.last_decide_at,
            )
        return AutoReportResult(
            generated_at=ts,
            window_start=window_start,
            interval_seconds=interval,
            live_refreshed=live_refreshed,
            config=config,
            daemon=daemon,
            open_decisions=open_decisions,
            spaces=spaces,
            recent_events=events,
            counts=counts,
            circuit_breaker=cb_state,
        )

    def list_space_bindings(self, *, live_only: bool = False) -> list[SpaceBindingRecord]:
        """Return stored Space bindings ordered by recency and binding key."""
        where = "WHERE workspace_id IS NOT NULL" if live_only else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM space_bindings {where} ORDER BY last_seen_at DESC, binding_key ASC"
            ).fetchall()
        return [self._row_to_binding(r) for r in rows]

    def get_space_binding_by_ws(self, workspace_id: str) -> SpaceBindingRecord | None:
        """Return the Space binding currently mapped to `workspace_id`, if any."""
        clean = workspace_id.strip()
        if not clean:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM space_bindings WHERE workspace_id = ? LIMIT 1",
                (clean,),
            ).fetchone()
        return self._row_to_binding(row) if row is not None else None

    def get_space_binding(self, binding_key: str) -> SpaceBindingRecord | None:
        """Return a Space binding by its primary `binding_key`."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM space_bindings WHERE binding_key = ? LIMIT 1",
                (binding_key,),
            ).fetchone()
        return self._row_to_binding(row) if row is not None else None

    def resolve_space_binding(self, selector: str) -> SpaceBindingRecord:
        """Resolve a Space binding by workspace ID, binding key, or label."""
        clean = selector.strip()
        if not clean:
            raise CliError(
                "INVALID_TARGET",
                "Workspace selector cannot be empty.",
                "Pass a workspace ID (e.g. w1), binding key, or label.",
                exit_code=EXIT_USAGE,
            )
        bindings = self.list_space_bindings(live_only=False)
        for matcher, err_label in (
            (lambda b: b.workspace_id == clean, "workspace ID"),
            (lambda b: b.binding_key == clean, "binding key"),
            (lambda b: (b.label or "") == clean, "label"),
            (lambda b: (b.label or "").lower() == clean.lower(), "label"),
        ):
            matches = [b for b in bindings if matcher(b)]
            live_matches = [b for b in matches if b.workspace_id is not None]
            pool = live_matches or matches
            if len(pool) == 1:
                return pool[0]
            if len(pool) > 1:
                raise CliError(
                    "SPACE_AMBIGUOUS",
                    f"Multiple spaces match {err_label} {selector!r}.",
                    "Pass an exact workspace ID or binding_key instead.",
                    details={"candidates": [b.binding_key for b in pool]},
                )
        raise CliError(
            "SPACE_NOT_FOUND",
            f"No tracked space found matching {selector!r}.",
            "Run `hcmd auto report` or `hcmd status` to inspect active workspace IDs.",
        )

    def set_space_paused(
        self,
        selector: str,
        *,
        paused: bool,
        reason: str | None = None,
        now: float | None = None,
        source: str = "cli",
    ) -> SpaceBindingRecord:
        """Pause or resume autonomous auto-decider actions for a Space."""
        ts = time.time() if now is None else now
        target = self.resolve_space_binding(selector)
        clean_reason = (reason or ("manual_pause" if paused else "manual_resume")).strip()
        action = "space_paused" if paused else "space_resumed"
        ts_iso = datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")

        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    """
                    UPDATE space_bindings SET
                        paused = ?,
                        pause_reason = ?,
                        updated_at = ?
                    WHERE binding_key = ?
                    """,
                    (
                        1 if paused else 0,
                        clean_reason if paused else None,
                        ts,
                        target.binding_key,
                    ),
                )
                if not paused:
                    if target.workspace_id:
                        conn.execute(
                            """
                            UPDATE circuit_breaker_spaces SET
                                consecutive = 0,
                                tripped = 0,
                                last_action = 'space_resumed',
                                last_reason = ?,
                                last_outcome = 'reset',
                                updated_at = ?
                            WHERE workspace_id = ? OR binding_key = ?
                            """,
                            (clean_reason, ts, target.workspace_id, target.binding_key),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE circuit_breaker_spaces SET
                                consecutive = 0,
                                tripped = 0,
                                last_action = 'space_resumed',
                                last_reason = ?,
                                last_outcome = 'reset',
                                updated_at = ?
                            WHERE binding_key = ?
                            """,
                            (clean_reason, ts, target.binding_key),
                        )
                row = conn.execute(
                    "SELECT * FROM space_bindings WHERE binding_key = ?",
                    (target.binding_key,),
                ).fetchone()

        audit_entry: dict[str, Any] = {
            "ts": ts_iso,
            "workspace_id": target.workspace_id,
            "binding_key": target.binding_key,
            "action": action,
            "reason": clean_reason,
            "outcome": "paused" if paused else "resumed",
        }
        self.record_audit_entry(
            audit_entry,
            source=source,
            binding_key=target.binding_key,
            label=target.label,
            now=ts,
        )
        assert row is not None
        return self._row_to_binding(row)

    def mark_space_user_activity(self, binding_key: str, ts: float) -> None:
        """Record recent human input/interaction timestamp for a Space."""
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    """
                    UPDATE space_bindings SET
                        last_user_activity_at = ?,
                        updated_at = ?
                    WHERE binding_key = ?
                    """,
                    (ts, ts, binding_key),
                )

    def mark_space_auto_sent(self, binding_key: str, ts: float) -> None:
        """Record timestamp of an autonomous prompt dispatch so daemon ignores self-induced work."""
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    """
                    UPDATE space_bindings SET
                        last_auto_sent_at = ?,
                        updated_at = ?
                    WHERE binding_key = ?
                    """,
                    (ts, ts, binding_key),
                )

    def mark_space_handled(
        self,
        binding_key: str,
        *,
        content_hash: str,
        revision: int | None,
        action: str,
        auto_sent_at: float | None = None,
        now: float | None = None,
    ) -> None:
        """Persist content hash, revision, and action after handling a Space snapshot."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    """
                    UPDATE space_bindings SET
                        last_handled_hash = ?,
                        last_handled_revision = ?,
                        last_handled_action = ?,
                        last_auto_sent_at = COALESCE(?, last_auto_sent_at),
                        updated_at = ?
                    WHERE binding_key = ?
                    """,
                    (content_hash, revision, action, auto_sent_at, ts, binding_key),
                )

    def set_last_decide_meta(self, ts: float, summary: str) -> None:
        """Record last auto-decider run timestamp and concise summary in meta."""
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_decide_at', ?)",
                    (str(ts),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_decide_summary', ?)",
                    (summary,),
                )

    def record_space_triage(
        self,
        *,
        section: str,
        summary: str,
        source: str,
        binding_key: str | None = None,
        workspace_id: str | None = None,
        recommendation: str = "",
        reply_prompt: str = "",
        now: float | None = None,
    ) -> bool:
        """Store the latest triage verdict for a Space; return False when no binding matches."""
        if section not in TRIAGE_SECTIONS or source not in TRIAGE_SOURCES:
            raise ValueError(f"invalid triage section/source: {section!r}/{source!r}")
        ts = time.time() if now is None else now
        if binding_key is not None:
            where, key = "binding_key = ?", binding_key
        elif workspace_id:
            where, key = "workspace_id = ?", workspace_id
        else:
            return False
        with self._connect() as conn:
            with self._write_tx(conn):
                cur = conn.execute(
                    f"""
                    UPDATE space_bindings SET
                        triage_section = ?,
                        triage_summary = ?,
                        triage_recommendation = ?,
                        triage_reply_prompt = ?,
                        triage_source = ?,
                        triage_at = ?
                    WHERE {where}
                    """,
                    (
                        section,
                        summary.strip(),
                        recommendation.strip() or None,
                        reply_prompt.strip() or None,
                        source,
                        ts,
                        key,
                    ),
                )
        return cur.rowcount > 0

    def apply_check_triage(
        self,
        entries: Sequence[CheckTriageEntry],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist `hcmd check` verdicts: triage snapshots plus promoted `decision` rows.

        A `decision` entry becomes one open `hcmd-check:<binding_key>` decision per Space
        (no notification, no pause) unless another open decision already covers that Space.
        A later non-decision verdict for the Space resolves its open check decision.
        Returns counts plus workspace IDs without a binding (the daemon has not seen them).
        """
        ts = time.time() if now is None else now
        recorded = promoted = superseded = 0
        unknown: list[str] = []
        with self._connect() as conn:
            with self._write_tx(conn):
                for entry in entries:
                    if entry.section not in TRIAGE_SECTIONS:
                        continue
                    row = conn.execute(
                        "SELECT binding_key, label, cwd, pr_number FROM space_bindings "
                        "WHERE workspace_id = ? LIMIT 1",
                        (entry.workspace_id,),
                    ).fetchone()
                    if row is None:
                        unknown.append(entry.workspace_id)
                        continue
                    bkey = str(row["binding_key"])
                    conn.execute(
                        """
                        UPDATE space_bindings SET
                            triage_section = ?, triage_summary = ?,
                            triage_recommendation = ?, triage_reply_prompt = ?,
                            triage_source = 'check', triage_at = ?
                        WHERE binding_key = ?
                        """,
                        (
                            entry.section,
                            entry.summary.strip(),
                            entry.recommendation.strip() or None,
                            entry.reply_prompt.strip() or None,
                            ts,
                            bkey,
                        ),
                    )
                    recorded += 1
                    dedupe = f"{CHECK_DEDUPE_PREFIX}{bkey}"
                    open_check = conn.execute(
                        "SELECT id FROM decisions WHERE dedupe_key = ? AND status = 'open'",
                        (dedupe,),
                    ).fetchone()
                    if entry.section != "decision":
                        if open_check is not None:
                            superseded += self._resolve_decisions_by_ids_locked(
                                conn,
                                [int(open_check["id"])],
                                note=f"auto-resolved: check reclassified as {entry.section}",
                                ts=ts,
                            )
                        continue
                    other_open = conn.execute(
                        "SELECT 1 FROM decisions WHERE binding_key = ? AND status = 'open' "
                        "AND (dedupe_key IS NULL OR dedupe_key != ?) LIMIT 1",
                        (bkey, dedupe),
                    ).fetchone()
                    if other_open is not None:
                        continue
                    detail = (
                        f"추천 응답: {entry.reply_prompt.strip()}"
                        if entry.reply_prompt.strip()
                        else None
                    )
                    recommendation = entry.recommendation.strip() or None
                    if open_check is not None:
                        conn.execute(
                            "UPDATE decisions SET summary = ?, recommendation = ?, detail = ?, "
                            "workspace_id = ?, label = ?, updated_at = ? WHERE id = ?",
                            (
                                entry.summary.strip(),
                                recommendation,
                                detail,
                                entry.workspace_id,
                                row["label"],
                                ts,
                                int(open_check["id"]),
                            ),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO decisions (
                                dedupe_key, binding_key, workspace_id, label, cwd, pr_number,
                                category, summary, recommendation, detail, status,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'decision', ?, ?, ?, 'open', ?, ?)
                            """,
                            (
                                dedupe,
                                bkey,
                                entry.workspace_id,
                                row["label"],
                                row["cwd"],
                                row["pr_number"],
                                entry.summary.strip(),
                                recommendation,
                                detail,
                                ts,
                                ts,
                            ),
                        )
                        self._insert_event_locked(
                            conn,
                            ts=ts,
                            binding_key=bkey,
                            workspace_id=entry.workspace_id,
                            label=row["label"],
                            event_type="decision_opened",
                            attention=None,
                            prev_attention=None,
                            summary=f"hcmd check decision: {entry.summary.strip()}",
                            source="check",
                        )
                    promoted += 1
        return {
            "recorded": recorded,
            "promoted": promoted,
            "superseded": superseded,
            "unknown_workspaces": unknown,
        }

    def set_last_check_meta(
        self,
        ts: float,
        *,
        overview: str,
        section_counts: Mapping[str, int],
        status: str,
    ) -> None:
        """Record the latest `hcmd check` run (time, overview, per-section counts) in meta."""
        payload = json.dumps(
            {"overview": overview, "sections": dict(section_counts), "status": status},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_check_at', ?)",
                    (str(ts),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_check_brief', ?)",
                    (payload,),
                )

    def set_commander_identity(self, workspace_id: str | None, cwd: str | None) -> None:
        """Persist Commander workspace_id and normalized cwd in `meta`."""
        ws = workspace_id.strip() if workspace_id and workspace_id.strip() else None
        norm_cwd = _norm_cwd(cwd)
        if ws is None and norm_cwd is None:
            return
        with self._connect() as conn:
            with self._write_tx(conn):
                if ws is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) "
                        "VALUES ('commander_workspace_id', ?)",
                        (ws,),
                    )
                if norm_cwd is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('commander_cwd', ?)",
                        (norm_cwd,),
                    )

    def get_commander_identity(self) -> tuple[str | None, str | None]:
        """Return persisted `(commander_workspace_id, commander_cwd)` from `meta`."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM meta "
                "WHERE key IN ('commander_workspace_id', 'commander_cwd')"
            ).fetchall()
        mapping = {str(r["key"]): str(r["value"]) for r in rows}
        ws = mapping.get("commander_workspace_id") or None
        cwd = _norm_cwd(mapping.get("commander_cwd"))
        return ws, cwd

    def get_serve_watermark(self, cursor_name: str = "default") -> tuple[float | None, int]:
        """Return `(seen_ts, last_decision_id)` for the given `auto serve` cursor."""
        clean = (cursor_name or "default").strip() or "default"
        ts_key = f"serve_seen_ts:{clean}"
        dec_key = f"serve_seen_decision_id:{clean}"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM meta WHERE key IN (?, ?)",
                (ts_key, dec_key),
            ).fetchall()
        mapping = {str(r["key"]): str(r["value"]) for r in rows}
        seen_ts: float | None = None
        if ts_key in mapping:
            try:
                seen_ts = float(mapping[ts_key])
            except ValueError:
                seen_ts = None
        last_dec_id = 0
        if dec_key in mapping:
            try:
                last_dec_id = int(mapping[dec_key])
            except ValueError:
                last_dec_id = 0
        return seen_ts, last_dec_id

    def set_serve_watermark(
        self,
        cursor_name: str = "default",
        *,
        seen_ts: float,
        last_decision_id: int,
    ) -> None:
        """Persist `(seen_ts, last_decision_id)` watermark for `auto serve`."""
        clean = (cursor_name or "default").strip() or "default"
        ts_key = f"serve_seen_ts:{clean}"
        dec_key = f"serve_seen_decision_id:{clean}"
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (ts_key, str(float(seen_ts))),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (dec_key, str(int(last_decision_id))),
                )

    def record_audit_entry(
        self,
        entry: Mapping[str, Any],
        *,
        source: str = "decider",
        binding_key: str | None = None,
        label: str | None = None,
        now: float | None = None,
    ) -> None:
        """Write an audit entry to SQLite `audit_log`, `activity_events`, and `auto-audit.jsonl`."""
        ts = time.time() if now is None else now
        payload = dict(entry)
        if not payload.get("ts"):
            payload["ts"] = datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
        raw_line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        ws_id = payload.get("workspace_id")
        ws_str = ws_id if isinstance(ws_id, str) and ws_id else None
        action = str(payload.get("action") or "")
        reason = str(payload.get("reason") or "")
        outcome = str(payload.get("outcome") or "")

        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    """
                    INSERT INTO audit_log (
                        ts, ts_epoch, workspace_id, pr_number,
                        action, reason, outcome, consecutive, pr_sync_count,
                        policy, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(payload["ts"]),
                        ts,
                        ws_str,
                        payload.get("pr"),
                        action,
                        reason,
                        outcome,
                        payload.get("consecutive"),
                        payload.get("pr_sync_count"),
                        payload.get("policy"),
                        raw_line,
                    ),
                )
                bkey = binding_key
                lbl = label
                if (bkey is None or lbl is None) and ws_str:
                    row = conn.execute(
                        "SELECT binding_key, label FROM space_bindings "
                        "WHERE workspace_id = ? LIMIT 1",
                        (ws_str,),
                    ).fetchone()
                    if row is not None:
                        bkey = bkey or row["binding_key"]
                        lbl = lbl or row["label"]
                self._insert_event_locked(
                    conn,
                    ts=ts,
                    binding_key=bkey,
                    workspace_id=ws_str,
                    label=lbl,
                    event_type=f"auto:{action}" if action else "auto:event",
                    attention=None,
                    prev_attention=None,
                    summary=(
                        f"{action} ({outcome}): {reason}" if reason else f"{action} ({outcome})"
                    ),
                    detail=raw_line,
                    source=source,
                )
        self._append_audit_jsonl(payload)

    def quick_check(self) -> tuple[bool, str, str]:
        """Run SQLite WAL pragma & `PRAGMA quick_check` diagnostics."""
        with self._connect() as conn:
            j_row = conn.execute("PRAGMA journal_mode").fetchone()
            q_row = conn.execute("PRAGMA quick_check").fetchone()
        j_mode = str(j_row[0]).lower() if j_row else "unknown"
        q_msg = str(q_row[0]).lower() if q_row else "unknown"
        ok = j_mode == "wal" and q_msg == "ok"
        return ok, j_mode, q_msg

    @staticmethod
    def _row_to_operator_command(row: sqlite3.Row) -> dict[str, Any]:
        return {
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

    def enqueue_operator_command(
        self,
        *,
        decision_id: int | None = None,
        action: str,
        message: str | None = None,
        workspace_id: str | None = None,
        binding_key: str | None = None,
        expected_label: str | None = None,
        source: str = "web",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Queue an operator command from the web UI for the daemon to execute."""
        valid_actions = ("accept_recommended", "custom_reply", "resolve_only")
        if action not in valid_actions:
            raise CliError(
                "INVALID_OPERATOR_ACTION",
                f"Operator action must be one of {valid_actions}, got {action!r}.",
                "Use accept_recommended, custom_reply, or resolve_only.",
                exit_code=EXIT_USAGE,
            )
        ts = time.time() if now is None else now
        clean_msg = message.strip() if isinstance(message, str) and message.strip() else None

        with self._connect() as conn:
            with self._write_tx(conn):
                ws_id = workspace_id.strip() if workspace_id and workspace_id.strip() else None
                bkey = binding_key.strip() if binding_key and binding_key.strip() else None
                exp_label = (
                    expected_label.strip() if expected_label and expected_label.strip() else None
                )
                if decision_id is not None:
                    dec_row = conn.execute(
                        "SELECT * FROM decisions WHERE id = ?",
                        (decision_id,),
                    ).fetchone()
                    if dec_row is None:
                        raise CliError(
                            "DECISION_NOT_FOUND",
                            f"Decision #{decision_id} was not found.",
                            "Refresh the status page.",
                            exit_code=EXIT_DOMAIN,
                        )
                    if dec_row["status"] != "open":
                        raise CliError(
                            "DECISION_NOT_OPEN",
                            f"Decision #{decision_id} is already {dec_row['status']}.",
                            "Refresh the status page.",
                            exit_code=EXIT_DOMAIN,
                        )
                    existing = conn.execute(
                        "SELECT id FROM operator_commands "
                        "WHERE decision_id = ? AND status = 'pending' LIMIT 1",
                        (decision_id,),
                    ).fetchone()
                    if existing is not None:
                        raise CliError(
                            "COMMAND_ALREADY_PENDING",
                            f"Command #{existing['id']} is already pending "
                            f"for decision #{decision_id}.",
                            "Wait for the daemon or cancel the pending command first.",
                            exit_code=EXIT_DOMAIN,
                        )
                    ws_id = ws_id or dec_row["workspace_id"]
                    bkey = bkey or dec_row["binding_key"]
                    exp_label = exp_label or dec_row["label"]
                    if action == "accept_recommended" and clean_msg is None:
                        rec = (dec_row["recommendation"] or "").strip()
                        if not rec:
                            raise CliError(
                                "NO_RECOMMENDATION",
                                f"Decision #{decision_id} has no recommendation text.",
                                "Use custom_reply with an explicit message instead.",
                                exit_code=EXIT_USAGE,
                            )
                        clean_msg = f"권장안대로 진행해 주세요: {rec}"

                if action == "custom_reply" and clean_msg is None:
                    raise CliError(
                        "EMPTY_MESSAGE",
                        "custom_reply requires a non-empty message.",
                        "Enter a prompt message to send.",
                        exit_code=EXIT_USAGE,
                    )
                if action == "accept_recommended" and clean_msg is None:
                    raise CliError(
                        "NO_RECOMMENDATION",
                        "accept_recommended requires a decision recommendation or message.",
                        "Pass a decision_id with a recommendation or an explicit message.",
                        exit_code=EXIT_USAGE,
                    )

                cur = conn.execute(
                    """
                    INSERT INTO operator_commands (
                        decision_id, workspace_id, binding_key, expected_label,
                        action, message, status, error, source,
                        created_at, updated_at, processed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?, ?, NULL)
                    """,
                    (
                        decision_id,
                        ws_id,
                        bkey,
                        exp_label,
                        action,
                        clean_msg,
                        source,
                        ts,
                        ts,
                    ),
                )
                cmd_id = int(cur.lastrowid)
                self._insert_event_locked(
                    conn,
                    ts=ts,
                    binding_key=bkey,
                    workspace_id=ws_id,
                    label=exp_label,
                    event_type="operator_command_queued",
                    attention=None,
                    prev_attention=None,
                    summary=f"Queued #{cmd_id} ({action}) for decision #{decision_id}",
                    detail=clean_msg,
                    source=source,
                )
                row = conn.execute(
                    "SELECT * FROM operator_commands WHERE id = ?",
                    (cmd_id,),
                ).fetchone()
                assert row is not None
                return self._row_to_operator_command(row)

    def list_operator_commands(
        self,
        *,
        status: str | None = None,
        decision_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return queued/processed operator commands."""
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if decision_id is not None:
            clauses.append("decision_id = ?")
            params.append(decision_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ASC" if status == "pending" else "DESC"
        sql = f"SELECT * FROM operator_commands {where} ORDER BY id {order} LIMIT ?"
        with self._connect() as conn:
            rows = conn.execute(sql, (*params, max(1, min(limit, 500)))).fetchall()
        return [self._row_to_operator_command(r) for r in rows]

    def cancel_operator_command(
        self,
        command_id: int,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Cancel a pending operator command atomically."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                cur = conn.execute(
                    """
                    UPDATE operator_commands SET
                        status = 'cancelled',
                        updated_at = ?,
                        processed_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (ts, ts, command_id),
                )
                row = conn.execute(
                    "SELECT * FROM operator_commands WHERE id = ?",
                    (command_id,),
                ).fetchone()
                if row is None:
                    raise CliError(
                        "COMMAND_NOT_FOUND",
                        f"Operator command #{command_id} was not found.",
                        "Refresh the status page.",
                        exit_code=EXIT_DOMAIN,
                    )
                if int(cur.rowcount or 0) == 0:
                    raise CliError(
                        "COMMAND_NOT_PENDING",
                        f"Command #{command_id} is already {row['status']}.",
                        "Only pending commands can be cancelled.",
                        exit_code=EXIT_DOMAIN,
                    )
                return self._row_to_operator_command(row)

    def update_operator_command_note(
        self,
        command_id: int,
        *,
        error: str | None,
        now: float | None = None,
    ) -> None:
        """Update waiting/retry note on a still-pending operator command."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    "UPDATE operator_commands SET error = ?, updated_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (error, ts, command_id),
                )

    def complete_operator_command(
        self,
        command_id: int,
        *,
        status: str,
        error: str | None = None,
        now: float | None = None,
    ) -> None:
        """Mark an operator command as `dispatched` or `failed`."""
        if status not in ("dispatched", "failed"):
            raise ValueError(f"invalid completion status: {status!r}")
        ts = time.time() if now is None else now
        with self._connect() as conn:
            with self._write_tx(conn):
                conn.execute(
                    """
                    UPDATE operator_commands SET
                        status = ?,
                        error = ?,
                        updated_at = ?,
                        processed_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (status, error, ts, ts, command_id),
                )


@contextmanager
def acquire_daemon_lock(lock_path: Path) -> Iterator[int]:
    """Acquire an exclusive non-blocking flock so only one daemon runs per state dir."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            existing_pid: int | None = None
            try:
                raw = lock_path.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    existing_pid = int(raw)
            except OSError:
                pass
            pid_note = f" (PID {existing_pid})" if existing_pid else ""
            raise CliError(
                "DAEMON_ALREADY_RUNNING",
                f"Another `hcmd auto daemon` instance{pid_note} holds {lock_path}.",
                "Inspect it with `just daemon::status` or stop it before starting another.",
                exit_code=EXIT_DOMAIN,
                details={"lock_path": str(lock_path), "pid": existing_pid},
            ) from exc
        pid = os.getpid()
        os.ftruncate(fd, 0)
        os.write(fd, f"{pid}\n".encode("ascii"))
        try:
            yield pid
        finally:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


def format_epoch_hm(ts: float | None) -> str:
    """Format an epoch timestamp as local `HH:MM:SS` or `-` when absent."""
    if ts is None or ts <= 0:
        return "-"
    return datetime.fromtimestamp(ts).astimezone().strftime("%H:%M:%S")


def install_stop_signal_handlers(on_stop: Callable[[], None]) -> Callable[[], None]:
    """Install SIGINT/SIGTERM handlers triggering `on_stop` and return a restore callback."""
    prev_term = signal.getsignal(signal.SIGTERM)
    prev_int = signal.getsignal(signal.SIGINT)

    def _handler(_signum: int, _frame: Any) -> None:
        on_stop()

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

    def _restore() -> None:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)

    return _restore
