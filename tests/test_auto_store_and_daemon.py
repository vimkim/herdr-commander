from __future__ import annotations

import io
import json
import os
import socket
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
    evaluate_auto_doctor,
    run_auto_daemon,
    run_auto_dashboard,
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
from herdr_commander.herdr_client import (
    load_handoff_state,
    resolve_auto_audit_path,
    resolve_auto_state_path,
)
from herdr_commander.models import CliError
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
    label: str = "CBRD-27858-fix",
    status: str = "working",
    include_worker: bool = True,
) -> dict:
    work_dir = tmp_dir / "repo-27858"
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
                label="CBRD-27858-fix",
                status="blocked",
            )
            spaces1 = parse_snapshot(snap_blocked, self_workspace_id="w4")
            bkey = binding_key_for_space(next(s for s in spaces1 if not s.is_self))
            self.assertEqual(bkey, "ticket:CBRD-27858")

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
                label="CBRD-27858-fix",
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
            self.assertEqual(open_decs[0].binding_key, "ticket:CBRD-27858")

            # Direct ws ID shift from w1 -> w100 without intermediate close also counts rebind.
            snap_direct = _make_snapshot(
                tmp_path,
                ws_id="w100",
                pane_id="w100:p1",
                tab_id="w100:t1",
                label="CBRD-27858-fix",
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
            self.assertIn("Agent blocked in CBRD-27858-fix", report_text)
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
                    "--ticket",
                    "CBRD-27858",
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


if __name__ == "__main__":
    unittest.main()
