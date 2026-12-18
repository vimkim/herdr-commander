from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from herdr_commander.auto_daemon import (
    check_stuck_rotation_handoffs,
    control_systemd_daemon,
    evaluate_auto_doctor,
    resolve_systemd_unit_path,
    run_auto_daemon,
    run_auto_dashboard,
    run_auto_serve_cycle,
)
from herdr_commander.auto_store import (
    AutoStore,
    acquire_daemon_lock,
    binding_key_for_space,
    resolve_auto_daemon_lock_path,
    resolve_auto_db_path,
    resolve_latest_report_path,
    resolve_reports_log_path,
)
from herdr_commander.cli import main as cli_main
from herdr_commander.cli import main_auto as cli_main_auto
from herdr_commander.formatters import format_auto_status, resolve_output_mode
from herdr_commander.herdr_client import (
    load_handoff_state,
    resolve_auto_audit_path,
    resolve_auto_state_path,
)
from herdr_commander.models import (
    AutoModeConfig,
    AutoState,
    AutoStatusResult,
    CliError,
    DaemonHealth,
)
from herdr_commander.orchestrate import apply_auto_record, plan_rotate
from herdr_commander.snapshot import parse_snapshot

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "snapshot_sample.json"
REPO_ROOT = Path(__file__).resolve().parent.parent


class _MockDaemonSocketServer:
    """Minimal AF_UNIX JSON-lines server for daemon and CLI report tests."""

    def __init__(
        self,
        socket_path: Path,
        snapshot: dict,
        *,
        read_texts: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.snapshot = snapshot
        self.read_texts = read_texts or {}
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(socket_path))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _MockDaemonSocketServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()
        self.socket_path.unlink(missing_ok=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            try:
                data = conn.recv(65536)
                if not data:
                    return
                req = json.loads(data.decode().splitlines()[0])
                req_id = req["id"]
                method = req["method"]
                if method == "session.snapshot":
                    resp = {
                        "id": req_id,
                        "result": {"snapshot": self.snapshot, "type": "snapshot"},
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode())
                elif method in {"agent.read", "pane.read"}:
                    target = req["params"].get("target") or req["params"].get("pane_id")
                    source = req["params"]["source"]
                    text = self.read_texts.get((target, source), "❯ ")
                    resp = {
                        "id": req_id,
                        "result": {
                            "type": "read",
                            "read": {"pane_id": target, "source": source, "text": text},
                        },
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode())
                elif method == "events.subscribe":
                    ack = {"id": req_id, "result": {"type": "subscription_started"}}
                    conn.sendall((json.dumps(ack) + "\n").encode())
                    while not self._stop.is_set():
                        time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return


def _run_hcmd(
    args: list[str],
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    proc_env = {k: v for k, v in env.items() if not k.startswith("HERDR_")}
    proc_env.update(
        {
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "PATH": env.get("PATH", os.environ.get("PATH", "")),
        }
    )
    for k, v in env.items():
        if k.startswith(("XDG_", "HERDR_")):
            proc_env[k] = v
    return subprocess.run(
        [sys.executable, "-m", "herdr_commander", *args],
        cwd=str(REPO_ROOT),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _make_snapshot(
    tmp_dir: Path,
    *,
    ws_id: str = "w1",
    pane_id: str = "w1:p1",
    tab_id: str = "w1:t1",
    label: str = "feat-auth-fix",
    status: str = "working",
    include_worker: bool = True,
) -> dict:
    work_dir = tmp_dir / "repo-auth"
    work_dir.mkdir(parents=True, exist_ok=True)
    cmd_dir = tmp_dir / "commander"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    workspaces = [
        {
            "workspace_id": "w4",
            "number": 4,
            "label": "herdr-spaces-status",
            "focused": True,
            "active_tab_id": "w4:t1",
            "tab_count": 1,
            "pane_count": 1,
            "agent_status": "working",
        }
    ]
    tabs = [
        {
            "tab_id": "w4:t1",
            "workspace_id": "w4",
            "number": 1,
            "label": "1 [t1]",
            "focused": True,
            "pane_count": 1,
            "agent_status": "working",
        }
    ]
    panes = [
        {
            "pane_id": "w4:p1",
            "tab_id": "w4:t1",
            "workspace_id": "w4",
            "cwd": str(cmd_dir),
            "foreground_cwd": str(cmd_dir),
            "focused": True,
            "agent": "agy",
            "agent_status": "working",
            "interactive_ready": True,
            "revision": 1,
        }
    ]
    if include_worker:
        workspaces.insert(
            0,
            {
                "workspace_id": ws_id,
                "number": 1,
                "label": label,
                "focused": False,
                "active_tab_id": tab_id,
                "tab_count": 1,
                "pane_count": 1,
                "agent_status": status,
            },
        )
        tabs.insert(
            0,
            {
                "tab_id": tab_id,
                "workspace_id": ws_id,
                "number": 1,
                "label": "1 [t1]",
                "focused": False,
                "pane_count": 1,
                "agent_status": status,
            },
        )
        panes.insert(
            0,
            {
                "pane_id": pane_id,
                "tab_id": tab_id,
                "workspace_id": ws_id,
                "cwd": str(work_dir),
                "foreground_cwd": str(work_dir),
                "focused": False,
                "agent": "agy",
                "agent_status": status,
                "interactive_ready": True,
                "revision": 10,
            },
        )
    return {
        "protocol": 22,
        "version": "0.9.5",
        "focused_workspace_id": "w4",
        "focused_tab_id": "w4:t1",
        "focused_pane_id": "w4:p1",
        "workspaces": workspaces,
        "tabs": tabs,
        "panes": panes,
        "layouts": [],
        "agents": [],
    }


class AutoStoreSqliteTests(unittest.TestCase):
    def test_wal_mode_legacy_migration_and_audit_dual_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            legacy_path = resolve_auto_state_path(state_dir)
            audit_path = resolve_auto_audit_path(state_dir)
            legacy_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "max_consecutive": 3,
                        "max_pr_sync": 2,
                        "updated_at": 100.0,
                        "spaces": {
                            "w1": {
                                "workspace_id": "w1",
                                "consecutive": 2,
                                "tripped": False,
                                "last_action": "dispatch_followup",
                                "last_reason": "legacy",
                                "last_outcome": "sent",
                                "updated_at": 100.0,
                            }
                        },
                        "prs": {
                            "1234": {
                                "pr_number": "1234",
                                "sync_count": 1,
                                "tripped": False,
                                "last_workspace_id": "w1",
                                "updated_at": 100.0,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            store = AutoStore(
                resolve_auto_db_path(state_dir),
                legacy_state_path=legacy_path,
                audit_jsonl_path=audit_path,
            )
            store.ensure_schema()
            ok, j_mode, q_msg = store.quick_check()
            self.assertTrue(ok)
            self.assertEqual(j_mode, "wal")
            self.assertEqual(q_msg, "ok")

            loaded = store.load_auto_state()
            self.assertEqual(loaded.spaces_map()["w1"].consecutive, 2)
            self.assertEqual(loaded.prs_map()["1234"].sync_count, 1)

            rec, err = store.mutate_auto_state(
                lambda s: (lambda ns, au, r, e: (ns, au, (r, e)))(
                    *apply_auto_record(
                        s,
                        workspace_id="w1",
                        action="dispatch_followup",
                        reason="recheck",
                        outcome="sent",
                        state_path=str(legacy_path),
                        audit_path=str(audit_path),
                    )
                )
            )
            self.assertIsNone(err)
            assert rec is not None
            self.assertEqual(rec.consecutive, 3)

            recent = store.read_recent_audit(limit=5)
            self.assertEqual(len(recent), 1)
            self.assertEqual(json.loads(recent[0])["consecutive"], 3)
            jsonl_lines = [
                line for line in audit_path.read_text(encoding="utf-8").splitlines() if line
            ]
            self.assertEqual(len(jsonl_lines), 1)
            self.assertEqual(json.loads(jsonl_lines[0])["reason"], "recheck")

    def test_decision_lifecycle_dedupe_and_sticky_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()

            d1 = store.add_decision(
                summary="Approve rebase on PR #99?",
                workspace_id="w1",
                pr_number="99",
                category="approval",
                recommendation="merge origin/develop",
                dedupe_key="pr99-rebase",
                now=1000.0,
            )
            d1_dup = store.add_decision(
                summary="Approve rebase on PR #99 (updated)?",
                workspace_id="w1",
                pr_number="99",
                category="approval",
                dedupe_key="pr99-rebase",
                now=1010.0,
            )
            self.assertEqual(d1.id, d1_dup.id)
            self.assertEqual(len(store.list_decisions(status="open")), 1)

            # Decision remains sticky across repeated 10-minute report windows.
            rep1 = store.build_report(now=1600.0, mark_reported=True)
            self.assertEqual(len(rep1.open_decisions), 1)
            rep2 = store.build_report(since_ts=2000.0, now=2200.0, mark_reported=True)
            self.assertEqual(len(rep2.open_decisions), 1)
            self.assertEqual(rep2.open_decisions[0].summary, "Approve rebase on PR #99 (updated)?")

            resolved = store.resolve_decisions(
                decision_id=d1.id,
                note="user merged manually",
                now=2300.0,
            )
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].status, "resolved")
            self.assertEqual(len(store.list_decisions(status="open")), 0)

            # Same dedupe_key can open a fresh decision once prior row is resolved.
            d2 = store.add_decision(
                summary="Approve rebase on PR #99 again?",
                workspace_id="w1",
                pr_number="99",
                dedupe_key="pr99-rebase",
                now=2400.0,
            )
            self.assertNotEqual(d2.id, d1.id)

            dismissed = store.resolve_decisions(
                dedupe_key="pr99-rebase",
                status="dismissed",
                note="no longer needed",
                now=2500.0,
            )
            self.assertEqual(dismissed[0].status, "dismissed")

    def test_reboot_natural_key_rebinding_and_blocked_auto_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            legacy_path = resolve_auto_state_path(state_dir)
            audit_path = resolve_auto_audit_path(state_dir)
            store = AutoStore(
                resolve_auto_db_path(state_dir),
                legacy_state_path=legacy_path,
                audit_jsonl_path=audit_path,
            )
            store.ensure_schema()

            # Seed circuit breaker for w1 before simulated Herdr restart.
            store.mutate_auto_state(
                lambda s: (lambda ns, au, r, e: (ns, au, (r, e)))(
                    *apply_auto_record(
                        s,
                        workspace_id="w1",
                        action="dispatch_followup",
                        reason="initial",
                        outcome="sent",
                        state_path=str(legacy_path),
                        audit_path=str(audit_path),
                    )
                )
            )

            snap_blocked = _make_snapshot(
                tmp_path,
                ws_id="w1",
                pane_id="w1:p1",
                label="feat-auth-fix",
                status="blocked",
            )
            spaces1 = parse_snapshot(snap_blocked, self_workspace_id="w4")
            bkey = binding_key_for_space(next(s for s in spaces1 if not s.is_self))
            expected_bkey = f"cwd:{os.path.normpath(os.path.abspath(tmp_path / 'repo-auth'))}"
            self.assertEqual(bkey, expected_bkey)

            res1 = store.sync_live_spaces(
                spaces1,
                blocked_snippets={"w1": "Confirm force-with-lease push?"},
                now=1000.0,
            )
            self.assertEqual(res1.auto_decisions_opened, 1)

            manual = store.add_decision(
                summary="Should we keep legacy fallback?",
                workspace_id="w1",
                category="decision",
                now=1005.0,
            )

            # Simulate server/Herdr restart: w1 vanishes and reappears later as w99.
            snap_empty = _make_snapshot(tmp_path, include_worker=False)
            res_down = store.sync_live_spaces(
                parse_snapshot(snap_empty, self_workspace_id="w4"),
                now=1100.0,
            )
            self.assertEqual(res_down.closed_spaces, 1)

            snap_rebooted = _make_snapshot(
                tmp_path,
                ws_id="w99",
                pane_id="w99:p7",
                tab_id="w99:t7",
                label="feat-auth-fix",
                status="working",
            )
            res_up = store.sync_live_spaces(
                parse_snapshot(snap_rebooted, self_workspace_id="w4"),
                now=1200.0,
            )
            # Rebound decision & auto-resolved blocked state; manual decision stayed open!
            self.assertEqual(res_up.auto_decisions_resolved, 1)

            open_decs = store.list_decisions(status="open")
            self.assertEqual([d.id for d in open_decs], [manual.id])
            self.assertEqual(open_decs[0].binding_key, expected_bkey)

            # Direct ws ID shift from w1 -> w100 without intermediate close also counts rebind.
            snap_direct = _make_snapshot(
                tmp_path,
                ws_id="w100",
                pane_id="w100:p1",
                tab_id="w100:t1",
                label="feat-auth-fix",
                status="working",
            )
            res_direct = store.sync_live_spaces(
                parse_snapshot(snap_direct, self_workspace_id="w4"),
                now=1300.0,
            )
            self.assertEqual(res_direct.rebound_spaces, 1)
            open_after = store.list_decisions(status="open")
            self.assertEqual(open_after[0].workspace_id, "w100")
            cb_spaces = store.load_auto_state().spaces_map()
            self.assertIn("w100", cb_spaces)
            self.assertEqual(cb_spaces["w100"].consecutive, 1)

    def test_sync_clears_stale_pr_and_rekeys_colliding_space(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shared_dir = tmp_path / "shared-repo"
            dev2_dir = tmp_path / "dev2.vimkim.dev"
            cmd_dir = tmp_path / "commander"
            shared_dir.mkdir(parents=True, exist_ok=True)
            dev2_dir.mkdir(parents=True, exist_ok=True)
            cmd_dir.mkdir(parents=True, exist_ok=True)

            store = AutoStore(resolve_auto_db_path(tmp_path / "state"))
            store.ensure_schema()

            def make_multi_snap(
                wg_label: str,
                wg_cwd: Path,
                *,
                tf_label: str = "feat-pr-8838",
                include_wg: bool = True,
            ) -> dict:
                workspaces = [
                    {
                        "workspace_id": "w_tf",
                        "number": 1,
                        "label": tf_label,
                        "focused": False,
                        "active_tab_id": "w_tf:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "idle",
                    },
                    {
                        "workspace_id": "w4",
                        "number": 4,
                        "label": "herdr-spaces-status",
                        "focused": True,
                        "active_tab_id": "w4:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "working",
                    },
                ]
                tabs = [
                    {
                        "tab_id": "w_tf:t1",
                        "workspace_id": "w_tf",
                        "number": 1,
                        "label": "1 [t1]",
                        "focused": False,
                        "pane_count": 1,
                        "agent_status": "idle",
                    },
                    {
                        "tab_id": "w4:t1",
                        "workspace_id": "w4",
                        "number": 1,
                        "label": "1 [t1]",
                        "focused": True,
                        "pane_count": 1,
                        "agent_status": "working",
                    },
                ]
                panes = [
                    {
                        "pane_id": "w_tf:p1",
                        "tab_id": "w_tf:t1",
                        "workspace_id": "w_tf",
                        "cwd": str(shared_dir),
                        "foreground_cwd": str(shared_dir),
                        "focused": False,
                        "agent": "claude",
                        "agent_status": "idle",
                        "interactive_ready": True,
                        "revision": 1,
                    },
                    {
                        "pane_id": "w4:p1",
                        "tab_id": "w4:t1",
                        "workspace_id": "w4",
                        "cwd": str(cmd_dir),
                        "foreground_cwd": str(cmd_dir),
                        "focused": True,
                        "agent": "agy",
                        "agent_status": "working",
                        "interactive_ready": True,
                        "revision": 1,
                    },
                ]
                if include_wg:
                    workspaces.insert(
                        1,
                        {
                            "workspace_id": "w_wg",
                            "number": 2,
                            "label": wg_label,
                            "focused": False,
                            "active_tab_id": "w_wg:t1",
                            "tab_count": 1,
                            "pane_count": 1,
                            "agent_status": "working",
                        },
                    )
                    tabs.insert(
                        1,
                        {
                            "tab_id": "w_wg:t1",
                            "workspace_id": "w_wg",
                            "number": 1,
                            "label": "1 [t1]",
                            "focused": False,
                            "pane_count": 1,
                            "agent_status": "working",
                        },
                    )
                    panes.insert(
                        1,
                        {
                            "pane_id": "w_wg:p1",
                            "tab_id": "w_wg:t1",
                            "workspace_id": "w_wg",
                            "cwd": str(wg_cwd),
                            "foreground_cwd": str(wg_cwd),
                            "focused": False,
                            "agent": "agy",
                            "agent_status": "working",
                            "interactive_ready": True,
                            "revision": 2,
                        },
                    )
                return {
                    "protocol": 22,
                    "version": "0.9.5",
                    "focused_workspace_id": "w4",
                    "focused_tab_id": "w4:t1",
                    "focused_pane_id": "w4:p1",
                    "workspaces": workspaces,
                    "tabs": tabs,
                    "panes": panes,
                    "layouts": [],
                    "agents": [],
                }

            # w_tf first claims cwd:{shared_dir}, then keeps it after -pr-8838 rename.
            store.sync_live_spaces(
                parse_snapshot(
                    make_multi_snap(
                        "dev2.vimkim.dev",
                        dev2_dir,
                        tf_label="shared-repo",
                        include_wg=False,
                    ),
                    self_workspace_id="w4",
                ),
                now=850.0,
            )
            store.sync_live_spaces(
                parse_snapshot(
                    make_multi_snap("dev2.vimkim.dev", dev2_dir, include_wg=False),
                    self_workspace_id="w4",
                ),
                now=860.0,
            )

            # Seed an offline closed row at cwd:{dev2_dir} first so re-key collision is covered.
            store.sync_live_spaces(
                parse_snapshot(
                    make_multi_snap("dev2.vimkim.dev", dev2_dir),
                    self_workspace_id="w4",
                ),
                now=900.0,
            )
            store.sync_live_spaces(
                parse_snapshot(
                    make_multi_snap("dev2.vimkim.dev", dev2_dir, include_wg=False),
                    self_workspace_id="w4",
                ),
                now=950.0,
            )

            # w_tf owns cwd:{shared_dir}, so w_wg gets cwd:{shared_dir}#ws:w_wg.
            store.sync_live_spaces(
                parse_snapshot(make_multi_snap("shared-repo", shared_dir), self_workspace_id="w4"),
                now=1000.0,
            )
            b_wg_init = store.get_space_binding_by_ws("w_wg")
            assert b_wg_init is not None
            shared_bkey = f"cwd:{os.path.normpath(os.path.abspath(shared_dir))}"
            self.assertEqual(b_wg_init.binding_key, f"{shared_bkey}#ws:w_wg")
            store.set_space_paused("w_wg", paused=True, reason="manual_pause", now=1005.0)
            store.add_decision(
                summary="Deploy dev2 change?",
                workspace_id="w_wg",
                category="decision",
                now=1006.0,
            )

            # w_wg gets mislabeled feat-pr-8838 while cd'd to dev2.vimkim.dev.
            store.sync_live_spaces(
                parse_snapshot(make_multi_snap("feat-pr-8838", dev2_dir), self_workspace_id="w4"),
                now=1010.0,
            )
            b_wg_mid = store.get_space_binding_by_ws("w_wg")
            assert b_wg_mid is not None
            self.assertEqual(b_wg_mid.pr_number, "8838")

            # Manual rename restores dev2.vimkim.dev; binding re-keys and clears stale pr_number.
            res_fixed = store.sync_live_spaces(
                parse_snapshot(
                    make_multi_snap("dev2.vimkim.dev", dev2_dir), self_workspace_id="w4"
                ),
                now=1020.0,
            )
            self.assertEqual(res_fixed.closed_spaces, 0)
            b_wg_fixed = store.get_space_binding_by_ws("w_wg")
            assert b_wg_fixed is not None
            expected_bkey = f"cwd:{os.path.normpath(os.path.abspath(dev2_dir))}"
            self.assertEqual(b_wg_fixed.binding_key, expected_bkey)
            self.assertEqual(b_wg_fixed.label, "dev2.vimkim.dev")
            self.assertIsNone(b_wg_fixed.pr_number)
            self.assertTrue(b_wg_fixed.paused)
            decs = store.list_decisions(status="open")
            self.assertEqual(len(decs), 1)
            self.assertEqual(decs[0].binding_key, expected_bkey)

    def test_sync_clears_stale_pr_when_space_drops_pr_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = AutoStore(resolve_auto_db_path(tmp_path / "state"))
            store.ensure_schema()

            snap_init = _make_snapshot(
                tmp_path,
                ws_id="w1",
                pane_id="w1:p1",
                label="feat-auth",
                status="working",
            )
            store.sync_live_spaces(parse_snapshot(snap_init, self_workspace_id="w4"), now=990.0)

            snap_pr = _make_snapshot(
                tmp_path,
                ws_id="w1",
                pane_id="w1:p1",
                label="feat-auth-pr-8838",
                status="working",
            )
            store.sync_live_spaces(parse_snapshot(snap_pr, self_workspace_id="w4"), now=1000.0)
            b1 = store.get_space_binding_by_ws("w1")
            assert b1 is not None
            expected_bkey = f"cwd:{os.path.normpath(os.path.abspath(tmp_path / 'repo-auth'))}"
            self.assertEqual(b1.binding_key, expected_bkey)
            self.assertEqual(b1.pr_number, "8838")

            snap_plain = _make_snapshot(
                tmp_path,
                ws_id="w1",
                pane_id="w1:p1",
                label="feat-auth",
                status="working",
            )
            store.sync_live_spaces(parse_snapshot(snap_plain, self_workspace_id="w4"), now=1010.0)
            b2 = store.get_space_binding_by_ws("w1")
            assert b2 is not None
            self.assertEqual(b2.binding_key, expected_bkey)
            self.assertIsNone(b2.pr_number)

    def test_legacy_auto_db_columns_are_tolerated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = resolve_auto_db_path(tmp_path / "state")
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE space_bindings (
                    binding_key TEXT PRIMARY KEY,
                    workspace_id TEXT,
                    pane_id TEXT,
                    label TEXT,
                    cwd TEXT,
                    ticket TEXT,
                    pr_number TEXT,
                    attention TEXT,
                    agent_kind TEXT,
                    agent_status TEXT,
                    subtabs_working INTEGER NOT NULL DEFAULT 0,
                    subtabs_blocked INTEGER NOT NULL DEFAULT 0,
                    last_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedupe_key TEXT,
                    binding_key TEXT,
                    workspace_id TEXT,
                    label TEXT,
                    cwd TEXT,
                    ticket TEXT,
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
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    ts_epoch REAL NOT NULL,
                    workspace_id TEXT,
                    ticket TEXT,
                    pr_number TEXT,
                    tracker_id TEXT,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    consecutive INTEGER,
                    pr_sync_count INTEGER,
                    policy TEXT,
                    raw_json TEXT NOT NULL
                );
                INSERT INTO space_bindings (
                    binding_key, workspace_id, label, cwd, ticket, pr_number,
                    last_seen_at, updated_at
                ) VALUES (
                    'cwd:/tmp/legacy', 'w1', 'legacy-space', '/tmp/legacy', 'OLD-1', '42',
                    100.0, 100.0
                );
                INSERT INTO decisions (
                    dedupe_key, binding_key, workspace_id, ticket,
                    category, summary, created_at, updated_at
                ) VALUES (
                    'legacy:1', 'cwd:/tmp/legacy', 'w1', 'OLD-1',
                    'decision', 'Legacy question?', 100.0, 100.0
                );
                INSERT INTO audit_log (
                    ts, ts_epoch, workspace_id, ticket, tracker_id,
                    action, reason, outcome, raw_json
                ) VALUES (
                    '2026-01-01T00:00:00Z', 100.0, 'w1', 'OLD-1', '#99',
                    'legacy_act', 'legacy_reason', 'ok', '{}'
                );
                """
            )
            conn.commit()
            conn.close()

            store = AutoStore(db_path)
            store.ensure_schema()
            snap = _make_snapshot(tmp_path, ws_id="w1", pane_id="w1:p1", label="feat-auth-fix")
            store.sync_live_spaces(parse_snapshot(snap, self_workspace_id="w4"), now=200.0)
            added = store.add_decision(summary="New question?", workspace_id="w1", now=201.0)
            open_decs = store.list_decisions(status="open")
            self.assertEqual({d.summary for d in open_decs}, {"Legacy question?", "New question?"})
            self.assertGreater(added.id, 0)

            def _mut(state):
                next_st, aud, rec, _err = apply_auto_record(
                    state,
                    workspace_id="w1",
                    action="dispatch_followup",
                    reason="legacy_ok",
                    outcome="sent",
                    now=202.0,
                )
                return next_st, aud, rec

            store.mutate_auto_state(_mut)

    def test_turn_based_auto_decisions_resolve_and_auto_unpause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = AutoStore(resolve_auto_db_path(tmp_path / "state"))
            store.ensure_schema()

            snap_done = _make_snapshot(
                tmp_path, ws_id="w1", pane_id="w1:p1", label="task-a", status="done"
            )
            store.sync_live_spaces(parse_snapshot(snap_done, self_workspace_id="w4"), now=100.0)
            bkey = binding_key_for_space(parse_snapshot(snap_done, self_workspace_id="w4")[0])

            # Add an auto-decision (hcmd-auto:...) and a manual sticky decision (dedupe_key=None).
            auto_dec = store.add_decision(
                summary="Auto turn question",
                workspace_id="w1",
                label="task-a",
                dedupe_key=f"hcmd-auto:{bkey}:1111aaaa",
                binding_key=bkey,
                now=110.0,
            )
            manual_dec = store.add_decision(
                summary="Manual sticky note",
                workspace_id="w1",
                label="task-a",
                dedupe_key=None,
                binding_key=bkey,
                now=111.0,
            )
            store.set_space_paused(
                bkey, paused=True, reason="auto_escalate:escalate_human", now=112.0
            )

            # 1) Space resumes working -> auto_dec resolves + auto_escalate pause clears;
            #    manual sticky decision remains open.
            snap_work = _make_snapshot(
                tmp_path, ws_id="w1", pane_id="w1:p1", label="task-a", status="working"
            )
            res_work = store.sync_live_spaces(
                parse_snapshot(snap_work, self_workspace_id="w4"), now=120.0
            )
            self.assertEqual(res_work.auto_decisions_resolved, 1)
            auto_after = store.get_decision(auto_dec.id)
            assert auto_after is not None
            self.assertEqual(auto_after.status, "resolved")
            self.assertIn("resumed working", auto_after.resolution_note or "")
            manual_after = store.get_decision(manual_dec.id)
            assert manual_after is not None
            self.assertEqual(manual_after.status, "open")
            binding_after = store.get_space_binding(bkey)
            assert binding_after is not None
            self.assertFalse(binding_after.paused)
            self.assertIsNone(binding_after.pause_reason)

            # Manual pause is NOT cleared when Space resumes working.
            store.set_space_paused(bkey, paused=True, reason="manual_pause", now=125.0)
            store.sync_live_spaces(parse_snapshot(snap_work, self_workspace_id="w4"), now=126.0)
            binding_manual = store.get_space_binding(bkey)
            assert binding_manual is not None
            self.assertTrue(binding_manual.paused)
            self.assertEqual(binding_manual.pause_reason, "manual_pause")
            store.set_space_paused(bkey, paused=False, reason=None, now=127.0)

            # 2) Historical attention_changed -> working after decision created_at resolves
            #    an open auto-decision even when Space is currently idle/done.
            store.sync_live_spaces(parse_snapshot(snap_done, self_workspace_id="w4"), now=130.0)
            hist_dec = store.add_decision(
                summary="Historical question",
                workspace_id="w1",
                label="task-a",
                dedupe_key=f"hcmd-auto:{bkey}:2222bbbb",
                binding_key=bkey,
                now=135.0,
            )
            store.record_activity_event(
                event_type="attention_changed",
                summary="task-a: done -> working",
                binding_key=bkey,
                workspace_id="w1",
                label="task-a",
                attention="working",
                prev_attention="done",
                now=140.0,
            )
            res_hist = store.sync_live_spaces(
                parse_snapshot(snap_done, self_workspace_id="w4"), now=150.0
            )
            self.assertEqual(res_hist.auto_decisions_resolved, 1)
            hist_after = store.get_decision(hist_dec.id)
            assert hist_after is not None
            self.assertEqual(hist_after.status, "resolved")
            self.assertIn("resumed working after decision", hist_after.resolution_note or "")

            # 3) Label change auto-resolves open auto-decision.
            lbl_dec = store.add_decision(
                summary="Old task question",
                workspace_id="w1",
                label="task-a",
                dedupe_key=f"hcmd-auto:{bkey}:3333cccc",
                binding_key=bkey,
                now=160.0,
            )
            snap_renamed = _make_snapshot(
                tmp_path, ws_id="w1", pane_id="w1:p1", label="task-b", status="done"
            )
            res_lbl = store.sync_live_spaces(
                parse_snapshot(snap_renamed, self_workspace_id="w4"), now=170.0
            )
            self.assertEqual(res_lbl.auto_decisions_resolved, 1)
            lbl_after = store.get_decision(lbl_dec.id)
            assert lbl_after is not None
            self.assertEqual(lbl_after.status, "resolved")
            self.assertIn("label changed", lbl_after.resolution_note or "")

            # 4) Space close and offline orphan sweep auto-resolve hcmd-auto decisions;
            #    manual sticky decisions are archived (dismissed) once the grace period ends.
            close_dec = store.add_decision(
                summary="Closing question",
                workspace_id="w1",
                label="task-b",
                dedupe_key=f"hcmd-auto:{bkey}:4444dddd",
                binding_key=bkey,
                now=180.0,
            )
            orphan_dec = store.add_decision(
                summary="Orphan offline question",
                workspace_id="w999",
                label="gone-space",
                dedupe_key="hcmd-auto:cwd:/tmp/gone:5555eeee",
                binding_key="cwd:/tmp/gone",
                now=181.0,
            )
            snap_empty = _make_snapshot(tmp_path, include_worker=False)
            res_close = store.sync_live_spaces(
                parse_snapshot(snap_empty, self_workspace_id="w4"), now=190.0
            )
            self.assertEqual(res_close.closed_spaces, 1)
            self.assertEqual(res_close.auto_decisions_resolved, 2)
            close_after = store.get_decision(close_dec.id)
            orphan_after = store.get_decision(orphan_dec.id)
            manual_final = store.get_decision(manual_dec.id)
            assert close_after is not None and orphan_after is not None and manual_final is not None
            self.assertEqual(close_after.status, "resolved")
            self.assertEqual(close_after.resolution_note, "auto-resolved: space closed")
            self.assertEqual(orphan_after.status, "resolved")
            self.assertEqual(orphan_after.resolution_note, "auto-resolved: space offline")
            self.assertEqual(manual_final.status, "open")  # grace period (Herdr restarts)

            store.sync_live_spaces(
                parse_snapshot(snap_empty, self_workspace_id="w4"), now=190.0 + 25 * 3600
            )
            manual_final = store.get_decision(manual_dec.id)
            assert manual_final is not None
            self.assertEqual(manual_final.status, "dismissed")
            self.assertEqual(manual_final.resolution_note, "auto-archived: space closed (task-b)")
            with sqlite3.connect(store.db_path) as conn:
                events = [r[0] for r in conn.execute("SELECT event_type FROM activity_events")]
            self.assertIn("decision_archived", events)

            # 5) Archived decisions can be reopened and are not re-archived by later sweeps.
            reopened = store.reopen_decision(manual_dec.id, now=190.0 + 26 * 3600)
            self.assertEqual(reopened.status, "open")
            self.assertIsNone(reopened.resolution_note)
            self.assertIsNone(reopened.resolved_at)
            self.assertEqual(store.reopen_decision(manual_dec.id).status, "open")
            store.sync_live_spaces(
                parse_snapshot(snap_empty, self_workspace_id="w4"), now=190.0 + 60 * 3600
            )
            self.assertEqual(store.get_decision(manual_dec.id).status, "open")

    def test_backfill_archives_open_decisions_of_already_closed_spaces_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            store = AutoStore(db_path)
            store.ensure_schema()
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO space_bindings (binding_key, workspace_id, label, attention, "
                    "last_seen_at, updated_at) VALUES "
                    "('pr:8845', NULL, 'oos-p1', 'closed', 1.0, 1.0), "
                    "('pr:9315', 'w34P', 'live-pr', 'done', 1.0, 1.0)"
                )
                conn.executemany(
                    "INSERT INTO decisions (dedupe_key, binding_key, workspace_id, label, "
                    "category, summary, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'approval', ?, 'open', 2.0, 2.0)",
                    [
                        ("oos:cleanup", "pr:8845", "w20N", "oos-p1", "closed-space ask"),
                        (None, "pr:9315", "w34P", "live-pr", "live-space ask"),
                        (None, None, None, None, "free-standing ask"),
                    ],
                )
                conn.execute("DELETE FROM meta WHERE key = 'closed_space_decisions_archived'")

            fresh = AutoStore(db_path)
            fresh.ensure_schema()
            by_summary = {d.summary: d for d in fresh.list_decisions(status="all")}
            self.assertEqual(by_summary["closed-space ask"].status, "dismissed")
            self.assertEqual(
                by_summary["closed-space ask"].resolution_note,
                "auto-archived: space closed (oos-p1)",
            )
            self.assertEqual(by_summary["live-space ask"].status, "open")
            self.assertEqual(by_summary["free-standing ask"].status, "open")

            # Runs once: a reopened decision on the closed binding stays open afterwards.
            fresh.reopen_decision(by_summary["closed-space ask"].id)
            again = AutoStore(db_path)
            again.ensure_schema()
            self.assertEqual(again.get_decision(by_summary["closed-space ask"].id).status, "open")

    def test_apply_check_triage_promotes_reclassifies_and_defers_to_other_decisions(self) -> None:
        from herdr_commander.check_brief import CheckTriageEntry

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = AutoStore(tmp_path / "auto.db")
            store.ensure_schema()
            snap = _make_snapshot(tmp_path, ws_id="w1", label="task-a", status="done")
            store.sync_live_spaces(parse_snapshot(snap, self_workspace_id="w4"), now=100.0)
            bkey = store.get_space_binding_by_ws("w1").binding_key

            ask = CheckTriageEntry("w1", "decision", "ADR 옵션 선택 필요", "옵션 B", "B로 진행")
            res = store.apply_check_triage([ask, CheckTriageEntry("w9", "status", "x")], now=110.0)
            self.assertEqual((res["recorded"], res["promoted"]), (1, 1))
            self.assertEqual(res["unknown_workspaces"], ["w9"])
            (dec,) = store.list_decisions(status="open")
            self.assertEqual(dec.dedupe_key, f"hcmd-check:{bkey}")
            self.assertEqual((dec.recommendation, dec.detail), ("옵션 B", "추천 응답: B로 진행"))

            # Re-running updates the same row instead of opening a duplicate.
            store.apply_check_triage([ask], now=120.0)
            self.assertEqual(len(store.list_decisions(status="open")), 1)

            # Reclassification to a non-decision resolves the open check decision.
            res = store.apply_check_triage(
                [CheckTriageEntry("w1", "default", "CI 대기")], now=130.0
            )
            self.assertEqual(res["superseded"], 1)
            self.assertEqual(store.get_decision(dec.id).status, "resolved")

            # Another open decision for the Space (manual or auto) takes precedence.
            store.add_decision(summary="manual ask", workspace_id="w1", now=140.0)
            res = store.apply_check_triage([ask], now=150.0)
            self.assertEqual(res["promoted"], 0)
            self.assertEqual(
                [d.summary for d in store.list_decisions(status="open")], ["manual ask"]
            )

            # Resuming work clears the triage snapshot.
            working = _make_snapshot(tmp_path, ws_id="w1", label="task-a", status="working")
            store.sync_live_spaces(parse_snapshot(working, self_workspace_id="w4"), now=160.0)
            with sqlite3.connect(store.db_path) as conn:
                row = conn.execute(
                    "SELECT triage_section FROM space_bindings WHERE workspace_id = 'w1'"
                ).fetchone()
            self.assertIsNone(row[0])

    def test_spaceless_label_isolation_and_shared_cwd_task_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shared_dir = tmp_path / "my-cubrid"
            shared_dir.mkdir(parents=True, exist_ok=True)
            norm_shared = os.path.normpath(os.path.abspath(shared_dir))
            store = AutoStore(resolve_auto_db_path(tmp_path / "state"))
            store.ensure_schema()

            def _snap_for(*entries: tuple[str, str, str]) -> dict:
                cmd_dir = tmp_path / "commander"
                cmd_dir.mkdir(parents=True, exist_ok=True)
                workspaces = [
                    {
                        "workspace_id": "w4",
                        "number": 99,
                        "label": "herdr-spaces-status",
                        "focused": True,
                        "active_tab_id": "w4:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "working",
                    }
                ]
                tabs = [
                    {
                        "tab_id": "w4:t1",
                        "workspace_id": "w4",
                        "number": 1,
                        "label": "1 [t1]",
                        "focused": True,
                        "pane_count": 1,
                        "agent_status": "working",
                    }
                ]
                panes = [
                    {
                        "pane_id": "w4:p1",
                        "tab_id": "w4:t1",
                        "workspace_id": "w4",
                        "cwd": str(cmd_dir),
                        "foreground_cwd": str(cmd_dir),
                        "focused": True,
                        "agent": "agy",
                        "agent_status": "working",
                        "interactive_ready": True,
                        "revision": 1,
                    }
                ]
                for idx, (ws_id, lbl, st) in enumerate(entries, start=1):
                    workspaces.append(
                        {
                            "workspace_id": ws_id,
                            "number": idx,
                            "label": lbl,
                            "focused": False,
                            "active_tab_id": f"{ws_id}:t1",
                            "tab_count": 1,
                            "pane_count": 1,
                            "agent_status": st,
                        }
                    )
                    tabs.append(
                        {
                            "tab_id": f"{ws_id}:t1",
                            "workspace_id": ws_id,
                            "number": 1,
                            "label": "1 [t1]",
                            "focused": False,
                            "pane_count": 1,
                            "agent_status": st,
                        }
                    )
                    panes.append(
                        {
                            "pane_id": f"{ws_id}:p1",
                            "tab_id": f"{ws_id}:t1",
                            "workspace_id": ws_id,
                            "cwd": str(shared_dir),
                            "foreground_cwd": str(shared_dir),
                            "focused": False,
                            "agent": "claude",
                            "agent_status": st,
                            "interactive_ready": True,
                            "revision": 10 + idx,
                        }
                    )
                return {
                    "protocol": 22,
                    "version": "0.9.5",
                    "focused_workspace_id": "w4",
                    "focused_tab_id": "w4:t1",
                    "focused_pane_id": "w4:p1",
                    "workspaces": workspaces,
                    "tabs": tabs,
                    "panes": panes,
                    "layouts": [],
                    "agents": [],
                }

            # 1) Spaceless backlog decision in shared_dir gets label:... key, never cwd:...
            backlog = store.add_decision(
                summary="Pick next OOS issue?",
                label="OOS-backlog",
                cwd=str(shared_dir),
                dedupe_key="oos:backlog:order",
                now=100.0,
            )
            self.assertEqual(backlog.binding_key, "label:oos-backlog")
            self.assertIsNone(backlog.workspace_id)

            # 2) Legacy pre-existing decision on cwd:<shared> with label OOS-backlog stays untouched
            #    when a differently-labeled Space syncs on shared_dir.
            legacy_dec = store.add_decision(
                summary="Legacy backlog item",
                label="OOS-backlog",
                cwd=str(shared_dir),
                binding_key=f"cwd:{norm_shared}",
                now=101.0,
            )
            store.sync_live_spaces(
                parse_snapshot(_snap_for(("w1", "CBRD-28276", "done")), self_workspace_id="w4"),
                now=110.0,
            )
            legacy_after = store.get_decision(legacy_dec.id)
            assert legacy_after is not None
            self.assertIsNone(legacy_after.workspace_id)

            # 3) Spaceless add_decision with a unique matching live Space adopts its workspace_id.
            matched_dec = store.add_decision(
                summary="Cleanup CBRD-28276?",
                label="CBRD-28276",
                cwd=str(shared_dir),
                now=115.0,
            )
            self.assertEqual(matched_dec.workspace_id, "w1")
            self.assertEqual(matched_dec.binding_key, f"cwd:{norm_shared}")
            store.set_space_paused("w1", paused=True, reason="manual_pause", now=116.0)

            # 4) Seed an offline oos-tracker row on #ws:w_old, then close w1 and open w2 & w3.
            store.sync_live_spaces(
                parse_snapshot(
                    _snap_for(("w1", "CBRD-28276", "done"), ("w_old", "oos-tracker", "idle")),
                    self_workspace_id="w4",
                ),
                now=120.0,
            )
            b_old = store.get_space_binding_by_ws("w_old")
            assert b_old is not None
            self.assertEqual(b_old.binding_key, f"cwd:{norm_shared}#ws:w_old")

            # Close both w1 and w_old.
            store.sync_live_spaces(
                parse_snapshot(_snap_for(), self_workspace_id="w4"),
                now=130.0,
            )

            # Open w2 (today-open-triage) and w3 (oos-tracker) in shared_dir:
            # - w2 must NOT reuse CBRD-28276's cwd:<shared> row or inherit paused=True/decision
            # - w3 must rebind to its own oos-tracker row (#ws:w_old), not CBRD-28276's row
            # - backlog decision must keep workspace_id=None
            store.sync_live_spaces(
                parse_snapshot(
                    _snap_for(
                        ("w2", "today-open-triage", "working"),
                        ("w3", "oos-tracker", "done"),
                    ),
                    self_workspace_id="w4",
                ),
                now=140.0,
            )
            b_w2 = store.get_space_binding_by_ws("w2")
            b_w3 = store.get_space_binding_by_ws("w3")
            assert b_w2 is not None and b_w3 is not None
            self.assertEqual(b_w2.binding_key, f"cwd:{norm_shared}#ws:w2")
            self.assertFalse(b_w2.paused)
            self.assertEqual(b_w3.binding_key, f"cwd:{norm_shared}#ws:w_old")
            self.assertFalse(b_w3.paused)

            backlog_after = store.get_decision(backlog.id)
            matched_after = store.get_decision(matched_dec.id)
            assert backlog_after is not None and matched_after is not None
            self.assertIsNone(backlog_after.workspace_id)
            self.assertEqual(matched_after.workspace_id, "w1")


class AutoDaemonAndCliTests(unittest.TestCase):
    def test_daemon_duplicate_instance_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            lock_path = resolve_auto_daemon_lock_path(state_dir)
            with acquire_daemon_lock(lock_path):
                with self.assertRaises(CliError) as ctx:
                    run_auto_daemon(
                        state_dir=state_dir,
                        socket_path=str(Path(tmp) / "missing.sock"),
                        once=True,
                        output_stream=io.StringIO(),
                        install_signals=False,
                    )
                self.assertEqual(ctx.exception.code, "DAEMON_ALREADY_RUNNING")

    def test_daemon_once_writes_report_and_handles_offline_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            sock_path = tmp_path / "herdr.sock"

            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()
            store.add_decision(
                summary="Keep sticky decision even offline",
                category="decision",
                recommendation="ack later",
            )

            # Offline socket run (--once) still emits latest-report.md with sticky decision.
            out_offline = io.StringIO()
            rc_off = run_auto_daemon(
                state_dir=state_dir,
                socket_path=str(tmp_path / "absent.sock"),
                once=True,
                output_stream=out_offline,
                install_signals=False,
            )
            self.assertEqual(rc_off, 0)
            self.assertIn("Keep sticky decision even offline", out_offline.getvalue())
            self.assertIn("Herdr: offline", out_offline.getvalue())

            # Live socket run (--once) detects blocked agent and renders detail.
            snap = _make_snapshot(tmp_path, status="blocked")
            out_live = io.StringIO()
            with _MockDaemonSocketServer(
                sock_path,
                snap,
                read_texts={("w1:p1", "recent_unwrapped"): "Allow deployment to staging? [y/N]"},
            ):
                rc_live = run_auto_daemon(
                    state_dir=state_dir,
                    socket_path=str(sock_path),
                    once=True,
                    output_stream=out_live,
                    install_signals=False,
                )
            self.assertEqual(rc_live, 0)
            report_text = resolve_latest_report_path(state_dir).read_text(encoding="utf-8")
            self.assertIn("Pending Decisions (2)", report_text)
            self.assertIn("Agent blocked in feat-auth-fix", report_text)
            self.assertIn("Allow deployment to staging", report_text)
            self.assertTrue(resolve_reports_log_path(state_dir).exists())

            # Graceful background daemon stop via stop_event writes daemon_stopped.
            stop_ev = threading.Event()
            stream = io.StringIO()
            with _MockDaemonSocketServer(sock_path, snap):
                t = threading.Thread(
                    target=run_auto_daemon,
                    kwargs={
                        "state_dir": state_dir,
                        "socket_path": str(sock_path),
                        "interval_override": 600,
                        "output_stream": stream,
                        "stop_event": stop_ev,
                        "install_signals": False,
                    },
                    daemon=True,
                )
                t.start()
                deadline = time.monotonic() + 3.0
                lock_p = resolve_auto_daemon_lock_path(state_dir)
                while time.monotonic() < deadline:
                    health = store.get_daemon_health(lock_path=lock_p)
                    if health.running and health.herdr_connected:
                        break
                    time.sleep(0.05)
                self.assertTrue(health.running)
                stop_ev.set()
                t.join(timeout=4.0)
                self.assertFalse(t.is_alive())

            rep_after = store.build_report(now=time.time() + 1.0)
            self.assertTrue(
                any(ev.event_type == "daemon_stopped" for ev in rep_after.recent_events)
            )

            # Shell dashboard --once exits 0 cleanly without needing Herdr LLM tokens.
            dash_out = io.StringIO()
            rc_dash = run_auto_dashboard(
                state_dir=state_dir,
                socket_path=None,
                live=False,
                clear_screen=False,
                once=True,
                output_stream=dash_out,
                install_signals=False,
            )
            self.assertEqual(rc_dash, 0)
            self.assertIn("# Herdr Auto Report", dash_out.getvalue())

    def test_cli_auto_enable_decision_report_doctor_and_rotate_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_home = tmp_path / "xdg_state"
            cfg_home = tmp_path / "xdg_config"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "XDG_STATE_HOME": str(state_home),
                "XDG_CONFIG_HOME": str(cfg_home),
            }

            en = _run_hcmd(
                [
                    "auto",
                    "enable",
                    "--interval",
                    "600",
                    "--wake-policy",
                    "urgent-only",
                    "--model",
                    "gemini-4-hydrogen-medium",
                    "--effort",
                    "low",
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(en.returncode, 0, en.stderr)
            en_data = json.loads(en.stdout)["data"]
            self.assertTrue(en_data["enabled"])
            self.assertEqual(en_data["report_interval_seconds"], 600)
            self.assertEqual(en_data["wake_policy"], "urgent-only")
            self.assertEqual(en_data["rotate_model"], "gemini-4-hydrogen-medium")

            dec = _run_hcmd(
                [
                    "auto",
                    "decision",
                    "add",
                    "Confirm deploy target?",
                    "--workspace",
                    "w1",
                    "--recommendation",
                    "staging",
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(dec.returncode, 0, dec.stderr)
            dec_id = json.loads(dec.stdout)["data"]["decision"]["id"]

            rep = _run_hcmd(["auto", "report", "--no-live", "--json"], env=env)
            self.assertEqual(rep.returncode, 0, rep.stderr)
            rep_data = json.loads(rep.stdout)["data"]
            self.assertEqual(len(rep_data["open_decisions"]), 1)
            self.assertEqual(rep_data["open_decisions"][0]["summary"], "Confirm deploy target?")

            # Rotate dry-run via mock socket merges SQLite open decision into handoff payload.
            sock_path = cfg_home / "herdr" / "herdr.sock"
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            snap = _make_snapshot(tmp_path)
            cmd_env = {
                "HERDR_ENV": "1",
                "HERDR_SOCKET_PATH": str(sock_path),
                "HERDR_WORKSPACE_ID": "w4",
                "HERDR_TAB_ID": "w4:t1",
                "HERDR_PANE_ID": "w4:p1",
                "XDG_STATE_HOME": str(state_home),
                "XDG_CONFIG_HOME": str(cfg_home),
                "PATH": os.environ.get("PATH", ""),
            }
            with _MockDaemonSocketServer(sock_path, snap):
                captured_decisions: list[tuple[str, ...]] = []
                real_plan_rotate = plan_rotate

                def _spy_plan_rotate(*args, **kwargs):
                    captured_decisions.append(tuple(kwargs.get("pending_decisions") or ()))
                    return real_plan_rotate(*args, **kwargs)

                rot_buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, cmd_env, clear=False),
                    mock.patch("herdr_commander.cli.sys.stdout", rot_buf),
                    mock.patch("herdr_commander.cli.plan_rotate", side_effect=_spy_plan_rotate),
                ):
                    rc_rot = cli_main(["rotate", "--dry-run", "--launcher", "ay", "--json"])
                self.assertEqual(rc_rot, 0, rot_buf.getvalue())
                rot_data = json.loads(rot_buf.getvalue())["data"]
                self.assertEqual(rot_data["status"], "dry_run")
                self.assertEqual(len(captured_decisions), 1)
                self.assertTrue(
                    any("Confirm deploy target?" in item for item in captured_decisions[0])
                )

            res = _run_hcmd(
                ["auto", "decision", "resolve", str(dec_id), "--note", "approved", "--json"],
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout)["data"]["decisions"][0]["status"], "resolved")

            dis = _run_hcmd(["auto", "disable", "--json"], env=env)
            self.assertEqual(dis.returncode, 0, dis.stderr)
            self.assertFalse(json.loads(dis.stdout)["data"]["enabled"])

            # Doctor works cleanly and fails required check with --require-systemd.
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", buf),
            ):
                rc_ok = cli_main(["auto", "doctor", "--json"])
                self.assertEqual(rc_ok, 0)
                doc_ok = json.loads(buf.getvalue())["data"]
                self.assertTrue(doc_ok["ok"])
                check_names = {c["name"] for c in doc_ok["checks"]}
                self.assertIn("config_toml", check_names)
                self.assertIn("decider_launcher_bin", check_names)

            doc_req = evaluate_auto_doctor(env=env, require_systemd=True)
            self.assertFalse(doc_req.ok)
            self.assertIsNone(
                load_handoff_state(state_home / "herdr-commander" / "handoff" / "w4.json")
            )

    def test_check_stuck_rotation_handoffs_alerts_once_and_auto_resolves(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()
            store.update_config(notify_enabled=True)

            handoff_dir = state_dir / "handoff"
            handoff_dir.mkdir(parents=True, exist_ok=True)
            handoff_path = handoff_dir / "w4.json"
            handoff_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "pending_ack",
                        "workspace_id": "w4",
                        "tab_id": "w4:t1",
                        "old_pane_id": "w4:p1",
                        "new_pane_id": "w4:p9",
                        "generation": 4,
                        "created_at": 1000.0,
                    }
                ),
                encoding="utf-8",
            )

            notifications: list[dict] = []

            def _fake_notify(**kwargs):
                notifications.append(kwargs)
                return {"ok": True}

            # Within timeout: no alert.
            early = check_stuck_rotation_handoffs(
                store, state_dir, timeout_seconds=120.0, now=1060.0, notify_fn=_fake_notify
            )
            self.assertEqual(early, [])
            self.assertEqual(notifications, [])

            # Past timeout: sticky decision + 1 notification.
            stuck1 = check_stuck_rotation_handoffs(
                store, state_dir, timeout_seconds=120.0, now=1150.0, notify_fn=_fake_notify
            )
            self.assertEqual(len(stuck1), 1)
            self.assertTrue(stuck1[0]["notified"])
            self.assertEqual(len(notifications), 1)
            self.assertEqual(notifications[0]["dedupe_key"], "rotate-stuck:w4:g4")
            self.assertEqual(len(store.list_decisions(status="open")), 1)

            # Repeat tick: no duplicate notification.
            stuck2 = check_stuck_rotation_handoffs(
                store, state_dir, timeout_seconds=120.0, now=1200.0, notify_fn=_fake_notify
            )
            self.assertEqual(len(stuck2), 1)
            self.assertFalse(stuck2[0]["notified"])
            self.assertEqual(len(notifications), 1)

            # Completion auto-resolves the stuck escalation decision.
            handoff_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "completed",
                        "workspace_id": "w4",
                        "generation": 4,
                        "created_at": 1000.0,
                    }
                ),
                encoding="utf-8",
            )
            after_ack = check_stuck_rotation_handoffs(
                store, state_dir, timeout_seconds=120.0, now=1220.0, notify_fn=_fake_notify
            )
            self.assertEqual(after_ack, [])
            self.assertEqual(store.list_decisions(status="open"), [])

    def test_control_systemd_daemon_unit_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_home = Path(tmpdir) / "cfg"
            env = {"PATH": os.environ.get("PATH", ""), "XDG_CONFIG_HOME": str(cfg_home)}

            # Missing systemctl binary -> unavailable.
            with mock.patch("herdr_commander.auto_daemon.shutil.which", return_value=None):
                act, detail = control_systemd_daemon("start", env=env)
                self.assertEqual(act, "unavailable")
                self.assertIn("systemctl", detail or "")

            # Missing unit file -> unit_missing.
            with mock.patch(
                "herdr_commander.auto_daemon.shutil.which", return_value="/usr/bin/systemctl"
            ):
                act, detail = control_systemd_daemon("start", env=env)
                self.assertEqual(act, "unit_missing")
                self.assertIn("herdr-commander-auto.service", detail or "")

                unit_path = resolve_systemd_unit_path(env)
                unit_path.parent.mkdir(parents=True, exist_ok=True)
                unit_path.write_text("[Unit]\n", encoding="utf-8")

                # Start when inactive -> started.
                calls: list[list[str]] = []

                def _runner_start(cmd, **_kw):
                    calls.append(list(cmd))
                    if "is-active" in cmd:
                        return subprocess.CompletedProcess(cmd, 3, stdout="inactive\n", stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                act, detail = control_systemd_daemon("start", env=env, runner=_runner_start)
                self.assertEqual(act, "started")
                self.assertIsNone(detail)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1][1:3], ["--user", "start"])

                # Start when already active -> already_running.
                def _runner_active(cmd, **_kw):
                    return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")

                act, detail = control_systemd_daemon("start", env=env, runner=_runner_active)
                self.assertEqual(act, "already_running")
                self.assertIsNone(detail)

                # Stop when active -> stopped; when inactive -> already_stopped.
                stop_calls: list[list[str]] = []

                def _runner_stop(cmd, **_kw):
                    stop_calls.append(list(cmd))
                    if "is-active" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                act, detail = control_systemd_daemon("stop", env=env, runner=_runner_stop)
                self.assertEqual(act, "stopped")
                self.assertIsNone(detail)
                self.assertEqual(stop_calls[1][1:3], ["--user", "stop"])

                def _runner_inactive(cmd, **_kw):
                    return subprocess.CompletedProcess(cmd, 3, stdout="inactive\n", stderr="")

                act, detail = control_systemd_daemon("stop", env=env, runner=_runner_inactive)
                self.assertEqual(act, "already_stopped")

                # Stop failure returns error + stderr.
                def _runner_fail(cmd, **_kw):
                    if "is-active" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="dbus down\n")

                act, detail = control_systemd_daemon("stop", env=env, runner=_runner_fail)
                self.assertEqual(act, "error")
                self.assertEqual(detail, "dbus down")

    def test_auto_on_off_and_main_auto_entrypoint_without_live_systemd(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "XDG_STATE_HOME": str(tmp_path / "state"),
                "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            }

            # Start failure (unit_missing) leaves SQLite flags untouched (still disabled).
            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stderr", err_buf),
                mock.patch(
                    "herdr_commander.cli.control_systemd_daemon",
                    return_value=("unit_missing", "missing unit"),
                ),
            ):
                rc_fail = cli_main_auto(["on", "--json"])
            self.assertEqual(rc_fail, 78)
            self.assertEqual(
                json.loads(err_buf.getvalue())["error"]["code"], "AUTO_DAEMON_START_FAILED"
            )
            store = AutoStore(resolve_auto_db_path(tmp_path / "state" / "herdr-commander"))
            store.ensure_schema()
            self.assertFalse(store.get_config().enabled)
            self.assertFalse(store.get_config().auto_decide_enabled)

            # `hcmd-auto on --no-daemon --json` enables both watcher and LLM decider.
            out_on = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_on),
            ):
                rc_on = cli_main_auto(["on", "--no-daemon", "--interval", "300", "--json"])
            self.assertEqual(rc_on, 0, out_on.getvalue())
            on_data = json.loads(out_on.getvalue())["data"]
            self.assertEqual(on_data["action"], "on")
            self.assertEqual(on_data["mode"], "full")
            self.assertTrue(on_data["auto_decide"])
            self.assertTrue(on_data["watcher_enabled"])
            self.assertEqual(on_data["daemon_action"], "skipped")
            self.assertEqual(on_data["config"]["decide_interval_seconds"], 300)

            # `hcmd-auto status --json` reflects configured_daemon_stopped when no daemon runs.
            out_st = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_st),
            ):
                rc_st = cli_main_auto(["status", "--tail", "0", "--json"])
            self.assertEqual(rc_st, 0)
            st_data = json.loads(out_st.getvalue())["data"]
            self.assertEqual(st_data["effective_mode"], "configured_daemon_stopped")
            self.assertTrue(st_data["auto_decide"])
            self.assertFalse(st_data["daemon_running"])

            # `hcmd-auto off --watch-only --json` keeps watcher enabled, disables LLM decider.
            out_wo = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_wo),
            ):
                rc_wo = cli_main_auto(["off", "--watch-only", "--json"])
            self.assertEqual(rc_wo, 0)
            wo_data = json.loads(out_wo.getvalue())["data"]
            self.assertEqual(wo_data["action"], "off")
            self.assertEqual(wo_data["mode"], "watch_only")
            self.assertFalse(wo_data["auto_decide"])
            self.assertTrue(wo_data["watcher_enabled"])

            # `hcmd-auto off --json` with mocked daemon stop turns everything off.
            out_off = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_off),
                mock.patch(
                    "herdr_commander.cli.control_systemd_daemon",
                    return_value=("stopped", None),
                ) as mock_ctrl,
            ):
                rc_off = cli_main_auto(["off", "--json"])
            self.assertEqual(rc_off, 0)
            mock_ctrl.assert_called_once_with("stop", env=mock.ANY)
            off_data = json.loads(out_off.getvalue())["data"]
            self.assertEqual(off_data["mode"], "off")
            self.assertFalse(off_data["auto_decide"])
            self.assertFalse(off_data["watcher_enabled"])
            self.assertEqual(off_data["daemon_action"], "stopped")

            # `hcmd-auto on --launcher claude --no-daemon --json` persists launcher cleanly.
            out_on_cl = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_on_cl),
            ):
                rc_on_cl = cli_main_auto(["on", "--launcher", "claude", "--no-daemon", "--json"])
            self.assertEqual(rc_on_cl, 0)
            on_cl_data = json.loads(out_on_cl.getvalue())["data"]
            self.assertEqual(on_cl_data["config"]["decide_launcher"], "claude")
            self.assertEqual(on_cl_data["config"]["decide_model"], "")

            # `hcmd-auto down --json` (alias for `off`) stops everything and returns action='down'.
            out_down = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_down),
                mock.patch(
                    "herdr_commander.cli.control_systemd_daemon",
                    return_value=("stopped", None),
                ) as mock_ctrl_down,
            ):
                rc_down = cli_main_auto(["down", "--json"])
            self.assertEqual(rc_down, 0)
            mock_ctrl_down.assert_called_once_with("stop", env=mock.ANY)
            down_data = json.loads(out_down.getvalue())["data"]
            self.assertEqual(down_data["action"], "down")
            self.assertEqual(down_data["mode"], "off")
            self.assertFalse(down_data["auto_decide"])
            self.assertFalse(down_data["watcher_enabled"])

            # `hcmd-auto --version` and `hcmd-auto` (no args) succeed cleanly.
            ver_buf = io.StringIO()
            with mock.patch("herdr_commander.cli.sys.stdout", ver_buf):
                rc_ver = cli_main_auto(["--version"])
            self.assertEqual(rc_ver, 0)
            self.assertTrue(ver_buf.getvalue().strip())

            help_buf = io.StringIO()
            with mock.patch("herdr_commander.cli.sys.stdout", help_buf):
                rc_help = cli_main_auto([])
            self.assertEqual(rc_help, 0)
            self.assertIn("on", help_buf.getvalue())
            self.assertIn("down", help_buf.getvalue())
            self.assertIn("serve", help_buf.getvalue())
            self.assertIn("config", help_buf.getvalue())

    def test_auto_status_effective_modes_and_human_banner(self) -> None:
        human_mode = resolve_output_mode(
            json_flag=False,
            plain_flag=False,
            no_color_flag=True,
            env={},
            is_tty_stdout=False,
            is_tty_stderr=False,
        )
        cases = [
            ("full", True, True, True, "Auto-decide (LLM): ON | Watcher daemon: RUNNING"),
            ("watch_only", True, False, True, "Auto-decide (LLM): OFF | Watcher daemon: RUNNING"),
            ("off", False, False, False, "Auto-decide (LLM): OFF | Watcher daemon: STOPPED"),
            (
                "configured_daemon_stopped",
                True,
                True,
                False,
                "Auto-decide (LLM): ON | Watcher daemon: STOPPED",
            ),
        ]
        for expected_mode, enabled, decide, running, expected_banner in cases:
            res = AutoStatusResult(
                state=AutoState(),
                state_path="/tmp/auto-state.json",
                audit_path="/tmp/auto-audit.jsonl",
                db_path="/tmp/auto.db",
                config=AutoModeConfig(enabled=enabled, auto_decide_enabled=decide),
                daemon=DaemonHealth(
                    running=running,
                    pid=1234 if running else None,
                    herdr_connected=True if running else None,
                    last_heartbeat_at=None,
                    last_report_at=None,
                    db_path="/tmp/auto.db",
                    journal_mode="wal",
                ),
            )
            self.assertEqual(res.effective_mode(), expected_mode)
            rendered = format_auto_status(res, human_mode)
            self.assertIn(expected_banner, rendered)
            self.assertIn("Lifecycle:", rendered)

    def test_run_auto_serve_cycle_wakes_on_daemon_tick_decision_and_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state" / "herdr-commander"
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()
            lock_path = resolve_auto_daemon_lock_path(state_dir)
            env = {
                "XDG_STATE_HOME": str(tmp_path / "state"),
                "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            }

            # 1) Immediate baseline advances watermark.
            r0 = run_auto_serve_cycle(
                store=store,
                lock_path=lock_path,
                state_dir=state_dir,
                env=env,
                immediate=True,
                no_live=True,
                now_fn=lambda: 100.0,
            )
            self.assertEqual(r0.reason, "immediate")
            self.assertEqual(r0.waited_seconds, 0.0)
            self.assertEqual(store.get_serve_watermark("default"), (100.0, 0))

            # 2) Wakes immediately with `daemon_tick` when daemon updates last_report_at.
            clock = {"now": 0.0}

            def _mono() -> float:
                return clock["now"]

            def _sleep_tick(dt: float) -> None:
                clock["now"] += dt
                store.build_report(mark_reported=True, now=200.0)

            r_tick = run_auto_serve_cycle(
                store=store,
                lock_path=lock_path,
                state_dir=state_dir,
                env=env,
                interval=600,
                poll_interval=1.0,
                no_live=True,
                sleep_fn=_sleep_tick,
                mono_fn=_mono,
                now_fn=lambda: 201.0,
            )
            self.assertEqual(r_tick.reason, "daemon_tick")
            self.assertEqual(r_tick.waited_seconds, 1.0)

            # 3) Wakes with `new_decision` when a new open decision lands.
            clock["now"] = 0.0

            def _sleep_dec(dt: float) -> None:
                clock["now"] += dt
                store.add_decision(summary="Need human input", category="decision")

            r_dec = run_auto_serve_cycle(
                store=store,
                lock_path=lock_path,
                state_dir=state_dir,
                env=env,
                interval=600,
                poll_interval=1.0,
                no_live=True,
                sleep_fn=_sleep_dec,
                mono_fn=_mono,
                now_fn=lambda: 301.0,
            )
            self.assertEqual(r_dec.reason, "new_decision")
            self.assertEqual(len(r_dec.new_decisions), 1)
            self.assertEqual(r_dec.new_decisions[0].summary, "Need human input")

            # 4) Falls back to `interval` when deadline expires cleanly.
            clock["now"] = 0.0

            def _sleep_idle(dt: float) -> None:
                clock["now"] += dt

            r_int = run_auto_serve_cycle(
                store=store,
                lock_path=lock_path,
                state_dir=state_dir,
                env=env,
                interval=5,
                poll_interval=2.0,
                no_live=True,
                sleep_fn=_sleep_idle,
                mono_fn=_mono,
                now_fn=lambda: 405.0,
            )
            self.assertEqual(r_int.reason, "interval")
            self.assertEqual(r_int.waited_seconds, 5.0)
            self.assertEqual(r_int.new_decisions, ())


if __name__ == "__main__":
    unittest.main()
