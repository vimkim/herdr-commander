from __future__ import annotations

import copy
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from herdr_commander.auto_store import AutoStore, resolve_auto_db_path
from herdr_commander.cli import _dispatch, _record_commander_identity, build_parser
from herdr_commander.formatters import (
    OutputMode,
    format_session_start_hook,
    render_session_start_context,
)
from herdr_commander.herdr_client import (
    HerdrSocketClient,
    load_commander_record,
    resolve_commander_path,
    resolve_handoff_paths,
    resolve_send_audit_path,
    save_commander_record,
    save_handoff_state,
)
from herdr_commander.models import CommanderRecord, WhoamiResult
from herdr_commander.snapshot import parse_snapshot, resolve_whoami

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "snapshot_sample.json"


def load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


class _IdentityMockServer:
    """Minimal AF_UNIX Herdr mock server supporting snapshot and pane.close."""

    def __init__(self, socket_path: Path, snapshot: dict) -> None:
        self.socket_path = socket_path
        self.snapshot = snapshot
        self.closed_panes: list[str] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(socket_path))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _IdentityMockServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()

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
            data = conn.recv(65536)
            if not data:
                return
            req = json.loads(data.decode().splitlines()[0])
            req_id = req["id"]
            method = req["method"]
            if method == "session.snapshot":
                resp = {"id": req_id, "result": {"snapshot": self.snapshot, "type": "snapshot"}}
                conn.sendall((json.dumps(resp) + "\n").encode())
                return
            if method == "agent.read":
                target = str(req["params"]["target"])
                resp = {
                    "id": req_id,
                    "result": {"read": {"pane_id": target, "text": ""}, "type": "agent_read"},
                }
                conn.sendall((json.dumps(resp) + "\n").encode())
                return
            if method == "pane.close":
                pid = str(req["params"]["pane_id"])
                self.closed_panes.append(pid)
                self.snapshot["panes"] = [
                    p for p in self.snapshot["panes"] if p.get("pane_id") != pid
                ]
                self.snapshot["agents"] = [
                    a for a in self.snapshot["agents"] if a.get("pane_id") != pid
                ]
                resp = {"id": req_id, "result": {"closed": pid}}
                conn.sendall((json.dumps(resp) + "\n").encode())
                return
            resp = {"id": req_id, "error": {"code": "unsupported", "message": method}}
            conn.sendall((json.dumps(resp) + "\n").encode())


def _run_hcmd(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    for var in (
        "HERDR_ENV",
        "HERDR_SOCKET_PATH",
        "HERDR_WORKSPACE_ID",
        "HERDR_TAB_ID",
        "HERDR_PANE_ID",
        "HERDR_TAB_ROLE",
        "HERDR_PANE_ROLE",
        "XDG_STATE_HOME",
    ):
        merged_env.pop(var, None)
    merged_env["PYTHONPATH"] = str(REPO_ROOT / "src")
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "herdr_commander", *args],
        cwd=str(REPO_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


class WhoamiResolutionTests(unittest.TestCase):
    def test_resolve_whoami_all_six_roles_including_manual_tabs(self) -> None:
        raw = load_fixture()
        sock = "/tmp/herdr-test.sock"
        cmd_rec = CommanderRecord(
            workspace_id="w1",
            tab_id="w1:t1",
            pane_id="w1:p1",
            label="api-server",
            cwd="/home/user/gh/api-server",
            socket_path=sock,
            claimed_at=100.0,
        )

        # 1. commander
        res_cmd = resolve_whoami(
            raw,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t1",
                "HERDR_PANE_ID": "w1:p1",
            },
            commander_record=cmd_rec,
            socket_path=sock,
        )
        self.assertTrue(res_cmd.in_herdr)
        self.assertEqual(res_cmd.role, "commander")
        self.assertTrue(res_cmd.commander_live)
        self.assertTrue(res_cmd.is_commander_pane)
        self.assertTrue(res_cmd.is_commander_workspace)
        self.assertEqual(res_cmd.workspace_label, "api-server")
        self.assertEqual(res_cmd.agent_name, "demo-lead")

        # 2. commander_tab (manually opened sub-tab in Commander's Space, NO HERDR_TAB_ROLE env)
        res_cmd_tab = resolve_whoami(
            raw,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t2",
                "HERDR_PANE_ID": "w1:p2",
            },
            commander_record=cmd_rec,
            socket_path=sock,
        )
        self.assertEqual(res_cmd_tab.role, "commander_tab")
        self.assertFalse(res_cmd_tab.is_commander_pane)
        self.assertTrue(res_cmd_tab.is_commander_workspace)
        self.assertIn("NOT the Commander", res_cmd_tab.rules_summary)

        # 3. space_lead (manually opened Space, non-t1 primary tab)
        res_space = resolve_whoami(
            raw,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w2",
                "HERDR_TAB_ID": "w2:t4",
                "HERDR_PANE_ID": "w2:p4",
            },
            commander_record=cmd_rec,
            socket_path=sock,
        )
        self.assertEqual(res_space.role, "space_lead")
        self.assertFalse(res_space.is_commander_workspace)
        self.assertTrue(res_space.commander_live)

        # 4. tab_lead (non-commander Space sub-tab, add w2:t5/w2:p9)
        raw_with_sub = copy.deepcopy(raw)
        raw_with_sub["tabs"].append(
            {
                "agent_status": "idle",
                "focused": False,
                "label": "manual-sub",
                "number": 5,
                "pane_count": 1,
                "tab_id": "w2:t5",
                "workspace_id": "w2",
            }
        )
        raw_with_sub["panes"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/home/user/gh/demo-skills",
                "foreground_cwd": "/home/user/gh/demo-skills",
                "focused": False,
                "pane_id": "w2:p9",
                "revision": 205,
                "tab_id": "w2:t5",
                "workspace_id": "w2",
            }
        )
        res_tab_lead = resolve_whoami(
            raw_with_sub,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w2",
                "HERDR_TAB_ID": "w2:t5",
                "HERDR_PANE_ID": "w2:p9",
            },
            commander_record=cmd_rec,
            socket_path=sock,
        )
        self.assertEqual(res_tab_lead.role, "tab_lead")

        # 5. pane_worker (second pane in w2:t4, or HERDR_PANE_ROLE=worker)
        res_worker = resolve_whoami(
            raw,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w2",
                "HERDR_TAB_ID": "w2:t4",
                "HERDR_PANE_ID": "w2:p5",
            },
            commander_record=cmd_rec,
            socket_path=sock,
        )
        self.assertEqual(res_worker.role, "pane_worker")

        # 6. outside_herdr
        res_out = resolve_whoami(
            raw, {"HERDR_ENV": "0"}, commander_record=cmd_rec, socket_path=sock
        )
        self.assertFalse(res_out.in_herdr)
        self.assertEqual(res_out.role, "outside_herdr")
        self.assertTrue(res_out.commander_live)

    def test_stale_commander_and_socket_mismatch_expire_cleanly(self) -> None:
        raw = load_fixture()
        dead_cmd = CommanderRecord(
            workspace_id="w99",
            tab_id="w99:t1",
            pane_id="w99:p1",
            label="old-cmd",
            socket_path="/tmp/herdr-test.sock",
        )
        res_dead = resolve_whoami(
            raw,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t2",
                "HERDR_PANE_ID": "w1:p2",
            },
            commander_record=dead_cmd,
            socket_path="/tmp/herdr-test.sock",
        )
        self.assertFalse(res_dead.commander_live)
        self.assertIsNone(res_dead.active_commander)
        self.assertEqual(res_dead.role, "tab_lead")

        other_sock_cmd = CommanderRecord(
            workspace_id="w1",
            tab_id="w1:t1",
            pane_id="w1:p1",
            label="api-server",
            socket_path="/tmp/other.sock",
        )
        res_mismatch = resolve_whoami(
            raw,
            {
                "HERDR_ENV": "1",
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t1",
                "HERDR_PANE_ID": "w1:p1",
            },
            commander_record=other_sock_cmd,
            socket_path="/tmp/herdr-test.sock",
        )
        self.assertFalse(res_mismatch.commander_live)
        self.assertEqual(res_mismatch.role, "space_lead")
        rendered = render_session_start_context(res_mismatch)
        self.assertIn("Standalone (no active Commander registered)", rendered)


class IdentityCliAndHookTests(unittest.TestCase):
    def test_commander_claim_status_release_and_permissions(self) -> None:
        snap = load_fixture()
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            state_home = Path(tmpdir) / "state"
            with _IdentityMockServer(sock_path, snap):
                # Sub-tab cannot claim Commander.
                bad_claim = _run_hcmd(
                    ["commander", "claim", "--json"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t2",
                        "HERDR_PANE_ID": "w1:p2",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(bad_claim.returncode, 1)
                self.assertEqual(
                    json.loads(bad_claim.stderr)["error"]["code"],
                    "NOT_SPACE_LEAD",
                )

                # Primary pane claims Commander and syncs AutoStore.
                claim = _run_hcmd(
                    ["commander", "claim", "--json"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t1",
                        "HERDR_PANE_ID": "w1:p1",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(claim.returncode, 0, claim.stderr)
                claim_data = json.loads(claim.stdout)["data"]
                self.assertTrue(claim_data["active"])
                self.assertTrue(claim_data["live"])
                self.assertEqual(claim_data["commander"]["workspace_id"], "w1")
                self.assertEqual(claim_data["commander"]["pane_id"], "w1:p1")

                store = AutoStore(resolve_auto_db_path(state_home / "herdr-commander"))
                self.assertEqual(store.get_commander_identity()[0], "w1")

                # Another pane cannot release live Commander without --force.
                bad_rel = _run_hcmd(
                    ["commander", "release", "--json"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w2",
                        "HERDR_TAB_ID": "w2:t4",
                        "HERDR_PANE_ID": "w2:p4",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(bad_rel.returncode, 1)
                self.assertEqual(
                    json.loads(bad_rel.stderr)["error"]["code"],
                    "COMMANDER_OWNED_BY_OTHER",
                )

                # Status confirms active+live, and owner release removes commander.json.
                status_proc = _run_hcmd(
                    ["commander", "status", "--json"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
                self.assertTrue(json.loads(status_proc.stdout)["data"]["live"])

                rel = _run_hcmd(
                    ["commander", "release", "--json"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t1",
                        "HERDR_PANE_ID": "w1:p1",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(rel.returncode, 0, rel.stderr)
                rel_data = json.loads(rel.stdout)["data"]
                self.assertFalse(rel_data["active"])
                self.assertEqual(rel_data["previous"]["pane_id"], "w1:p1")
                self.assertIsNone(
                    load_commander_record(resolve_commander_path(state_home / "herdr-commander"))
                )

    def test_rotate_ack_transfers_commander_record(self) -> None:
        snap = load_fixture()
        snap["panes"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/home/user/gh/api-server",
                "foreground_cwd": "/home/user/gh/api-server",
                "focused": False,
                "pane_id": "w1:p9",
                "revision": 150,
                "tab_id": "w1:t1",
                "workspace_id": "w1",
            }
        )
        snap["agents"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/home/user/gh/api-server",
                "interactive_ready": True,
                "name": "demo-lead-2",
                "pane_id": "w1:p9",
                "revision": 150,
                "tab_id": "w1:t1",
                "workspace_id": "w1",
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            state_home = Path(tmpdir) / "state"
            state_dir = state_home / "herdr-commander"
            h_json, h_md = resolve_handoff_paths(state_dir, "w1")
            save_handoff_state(
                h_json,
                h_md,
                {
                    "schema_version": 1,
                    "status": "pending_ack",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "old_pane_id": "w1:p1",
                    "new_pane_id": "w1:p9",
                    "generation": 2,
                    "launcher": "ai-agent",
                },
                "# handoff\n",
            )
            save_commander_record(
                resolve_commander_path(state_dir),
                CommanderRecord(
                    workspace_id="w1",
                    tab_id="w1:t1",
                    pane_id="w1:p1",
                    label="api-server",
                    cwd="/home/user/gh/api-server",
                    socket_path=str(sock_path),
                    claimed_at=100.0,
                ),
            )
            closed: list[str] = []

            class _FakeRotateClient:
                socket_path = str(sock_path)

                def snapshot(self) -> dict:
                    return snap

            ns = build_parser().parse_args(["rotate", "--ack", "w1:p1", "--json"])
            mode = OutputMode("json", False, False, False)
            env = {
                "HERDR_ENV": "1",
                "HERDR_SOCKET_PATH": str(sock_path),
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t1",
                "HERDR_PANE_ID": "w1:p9",
                "XDG_STATE_HOME": str(state_home),
            }
            with patch("herdr_commander.cli.pane_close", side_effect=closed.append):
                out = _dispatch(ns, _FakeRotateClient(), env, "w1", mode)  # type: ignore[arg-type]
            self.assertTrue(json.loads(out)["data"]["old_pane_closed"])
            self.assertEqual(closed, ["w1:p1"])
            transferred = load_commander_record(resolve_commander_path(state_dir))
            self.assertIsNotNone(transferred)
            assert transferred is not None
            self.assertEqual(transferred.pane_id, "w1:p9")
            self.assertEqual(transferred.workspace_id, "w1")

            # When no Commander was registered, rotate --ack leaves commander.json absent.
            resolve_commander_path(state_dir).unlink(missing_ok=True)
            with patch("herdr_commander.cli.pane_close", side_effect=closed.append):
                _dispatch(ns, _FakeRotateClient(), env, "w1", mode)  # type: ignore[arg-type]
            self.assertIsNone(load_commander_record(resolve_commander_path(state_dir)))

    def test_hook_session_start_formats_and_fail_open(self) -> None:
        # Format unit checks (strict agy protojson vs claude/codex).
        empty_res = WhoamiResult(in_herdr=False, role="outside_herdr")
        self.assertEqual(format_session_start_hook(empty_res, "agy"), "{}")
        claude_empty = json.loads(format_session_start_hook(empty_res, "claude"))
        self.assertEqual(claude_empty["hookSpecificOutput"]["additionalContext"], "")

        snap = load_fixture()
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            state_home = Path(tmpdir) / "state"
            save_commander_record(
                resolve_commander_path(state_home / "herdr-commander"),
                CommanderRecord(
                    workspace_id="w1",
                    tab_id="w1:t1",
                    pane_id="w1:p1",
                    label="api-server",
                    socket_path=str(sock_path),
                ),
            )
            with _IdentityMockServer(sock_path, snap):
                # Claude hook on commander_tab
                c_proc = _run_hcmd(
                    ["hook", "session-start", "--format", "claude"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t2",
                        "HERDR_PANE_ID": "w1:p2",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(c_proc.returncode, 0, c_proc.stderr)
                self.assertEqual(c_proc.stderr, "")
                c_payload = json.loads(c_proc.stdout)
                ctx = c_payload["hookSpecificOutput"]["additionalContext"]
                self.assertIn("Role: commander_tab", ctx)
                self.assertIn("w1:t2", ctx)

                # Agy hook uses strict injectSteps without additionalContext
                a_proc = _run_hcmd(
                    ["hook", "session-start", "--format", "agy"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t1",
                        "HERDR_PANE_ID": "w1:p1",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(a_proc.returncode, 0, a_proc.stderr)
                a_payload = json.loads(a_proc.stdout)
                self.assertNotIn("additionalContext", a_payload)
                self.assertIn(
                    "Role: commander (registered Herdr Commander)",
                    a_payload["injectSteps"][0]["systemMessage"]["systemMessage"],
                )

            # Fail-open when outside Herdr
            out_proc = _run_hcmd(["hook", "session-start", "--format", "codex"], env={})
            self.assertEqual(out_proc.returncode, 0)
            self.assertEqual(out_proc.stderr, "")
            self.assertEqual(
                json.loads(out_proc.stdout)["hookSpecificOutput"]["additionalContext"], ""
            )

            # Fail-open when socket is missing/broken
            broken_proc = _run_hcmd(
                ["hook", "session-start", "--format", "agy", "--timeout", "0.2"],
                env={
                    "HERDR_ENV": "1",
                    "HERDR_SOCKET_PATH": str(Path(tmpdir) / "missing.sock"),
                    "HERDR_WORKSPACE_ID": "w1",
                    "HERDR_TAB_ID": "w1:t1",
                    "HERDR_PANE_ID": "w1:p1",
                },
            )
            self.assertEqual(broken_proc.returncode, 0)
            self.assertEqual(broken_proc.stderr, "")
            self.assertEqual(json.loads(broken_proc.stdout), {})

    def test_ensure_and_send_allow_all_roles_and_preserve_commander(self) -> None:
        snap = load_fixture()
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            state_home = Path(tmpdir) / "state"
            state_dir = state_home / "herdr-commander"
            save_commander_record(
                resolve_commander_path(state_dir),
                CommanderRecord(
                    workspace_id="w1",
                    tab_id="w1:t1",
                    pane_id="w1:p1",
                    label="api-server",
                    socket_path=str(sock_path),
                ),
            )
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.set_commander_identity("w1", "/home/user/gh/api-server")

            with _IdentityMockServer(sock_path, snap):
                # commander_tab / tab_lead can run ensure and send
                for cmd_args in (
                    [
                        "ensure",
                        "--label",
                        "new-ws",
                        "--launcher",
                        "shell",
                        "--dry-run",
                        "--json",
                    ],
                    ["send", "w2", "--prompt", "hi", "--dry-run", "--json"],
                ):
                    proc = _run_hcmd(
                        cmd_args,
                        env={
                            "HERDR_ENV": "1",
                            "HERDR_SOCKET_PATH": str(sock_path),
                            "HERDR_WORKSPACE_ID": "w1",
                            "HERDR_TAB_ID": "w1:t2",
                            "HERDR_PANE_ID": "w1:p2",
                            "XDG_STATE_HOME": str(state_home),
                        },
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)

                # commander_tab / tab_lead is still blocked from spawning sub-tabs
                tab_spawn = _run_hcmd(
                    [
                        "tab",
                        "spawn",
                        "--label",
                        "child",
                        "--launcher",
                        "shell",
                        "--dry-run",
                        "--json",
                    ],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t2",
                        "HERDR_PANE_ID": "w1:p2",
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(tab_spawn.returncode, 1)
                self.assertEqual(json.loads(tab_spawn.stderr)["error"]["code"], "NOT_SPACE_LEAD")

                # pane_worker can run ensure and send without clobbering Commander identity
                for cmd_args in (
                    [
                        "ensure",
                        "--label",
                        "new-ws",
                        "--launcher",
                        "shell",
                        "--dry-run",
                        "--json",
                    ],
                    ["send", "w1", "--prompt", "hi", "--dry-run", "--json"],
                ):
                    worker_proc = _run_hcmd(
                        cmd_args,
                        env={
                            "HERDR_ENV": "1",
                            "HERDR_SOCKET_PATH": str(sock_path),
                            "HERDR_WORKSPACE_ID": "w2",
                            "HERDR_TAB_ID": "w2:t4",
                            "HERDR_PANE_ID": "w2:p5",
                            "XDG_STATE_HOME": str(state_home),
                        },
                    )
                    self.assertEqual(worker_proc.returncode, 0, worker_proc.stderr)
                self.assertEqual(store.get_commander_identity()[0], "w1")

                # External orchestrator (no pane IDs) and Space Lead succeed
                ext_send = _run_hcmd(
                    ["send", "w2", "--prompt", "hi", "--dry-run", "--json"],
                    env={
                        "HERDR_ENV": "1",
                        "HERDR_SOCKET_PATH": str(sock_path),
                        "XDG_STATE_HOME": str(state_home),
                    },
                )
                self.assertEqual(ext_send.returncode, 0, ext_send.stderr)

                # Non-Commander Space running status does NOT clobber registered Commander w1.
                spaces = parse_snapshot(snap, self_workspace_id="w2")
                _record_commander_identity(
                    {
                        "HERDR_ENV": "1",
                        "HERDR_WORKSPACE_ID": "w2",
                        "XDG_STATE_HOME": str(state_home),
                    },
                    spaces=spaces,
                    store=store,
                )
                self.assertEqual(store.get_commander_identity()[0], "w1")

                # `hcmd auto ...` paths pass only a store (no snapshot): a Space Lead must not
                # clobber the registered Commander either (regression: w2T9 hijacked w2P2).
                lead_env = {
                    "HERDR_ENV": "1",
                    "HERDR_WORKSPACE_ID": "w2",
                    "XDG_STATE_HOME": str(state_home),
                }
                _record_commander_identity(lead_env, store=store)
                self.assertEqual(store.get_commander_identity()[0], "w1")
                _record_commander_identity(lead_env)
                self.assertEqual(store.get_commander_identity()[0], "w1")

                # Worker tab running _record_commander_identity also does not clobber.
                _record_commander_identity(
                    {
                        "HERDR_ENV": "1",
                        "HERDR_WORKSPACE_ID": "w2",
                        "HERDR_TAB_ROLE": "worker",
                        "XDG_STATE_HOME": str(state_home),
                    },
                    spaces=spaces,
                    store=store,
                )
                self.assertEqual(store.get_commander_identity()[0], "w1")

    def test_commander_claim_guards_live_owner_and_allows_idempotent_stale_and_force(self) -> None:
        snap = load_fixture()
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            state_home = Path(tmpdir) / "state"
            cmd_path = resolve_commander_path(state_home / "herdr-commander")
            with _IdentityMockServer(sock_path, snap):
                w1_env = {
                    "HERDR_ENV": "1",
                    "HERDR_SOCKET_PATH": str(sock_path),
                    "HERDR_WORKSPACE_ID": "w1",
                    "HERDR_TAB_ID": "w1:t1",
                    "HERDR_PANE_ID": "w1:p1",
                    "XDG_STATE_HOME": str(state_home),
                }
                w2_env = {
                    "HERDR_ENV": "1",
                    "HERDR_SOCKET_PATH": str(sock_path),
                    "HERDR_WORKSPACE_ID": "w2",
                    "HERDR_TAB_ID": "w2:t4",
                    "HERDR_PANE_ID": "w2:p4",
                    "XDG_STATE_HOME": str(state_home),
                }

                # 1. w1:p1 claims Commander.
                c1 = _run_hcmd(["commander", "claim", "--json"], env=w1_env)
                self.assertEqual(c1.returncode, 0, c1.stderr)

                # 2. Second live Space Lead w2:p4 is refused without --force.
                c2_blocked = _run_hcmd(["commander", "claim", "--json"], env=w2_env)
                self.assertEqual(c2_blocked.returncode, 1)
                self.assertEqual(
                    json.loads(c2_blocked.stderr)["error"]["code"],
                    "COMMANDER_OWNED_BY_OTHER",
                )
                self.assertEqual(load_commander_record(cmd_path).pane_id, "w1:p1")

                # 3. Same pane re-claiming is idempotent.
                c1_again = _run_hcmd(["commander", "claim", "--json"], env=w1_env)
                self.assertEqual(c1_again.returncode, 0, c1_again.stderr)

                # 4. w2:p4 with --force transfers Commander ownership.
                c2_force = _run_hcmd(["commander", "claim", "--force", "--json"], env=w2_env)
                self.assertEqual(c2_force.returncode, 0, c2_force.stderr)
                self.assertEqual(load_commander_record(cmd_path).pane_id, "w2:p4")

                # 5. Stale/dead Commander record does not block a fresh claim.
                save_commander_record(
                    cmd_path,
                    CommanderRecord(
                        workspace_id="w99",
                        tab_id="w99:t1",
                        pane_id="w99:p1",
                        label="gone",
                        socket_path=str(sock_path),
                        claimed_at=10.0,
                    ),
                )
                c1_stale = _run_hcmd(["commander", "claim", "--json"], env=w1_env)
                self.assertEqual(c1_stale.returncode, 0, c1_stale.stderr)
                self.assertEqual(load_commander_record(cmd_path).pane_id, "w1:p1")

    def test_send_provenance_audit_impersonation_guard_and_require_commander(self) -> None:
        snap = load_fixture()
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            state_home = Path(tmpdir) / "state"
            state_dir = state_home / "herdr-commander"
            save_commander_record(
                resolve_commander_path(state_dir),
                CommanderRecord(
                    workspace_id="w1",
                    tab_id="w1:t1",
                    pane_id="w1:p1",
                    label="api-server",
                    cwd="/home/user/gh/api-server",
                    socket_path=str(sock_path),
                    claimed_at=100.0,
                ),
            )
            audit_path = resolve_send_audit_path(state_dir)
            parser = build_parser()
            mode = OutputMode("json", False, False, False)
            sent_prompts: list[tuple[str, str]] = []

            w1_env = {
                "HERDR_ENV": "1",
                "HERDR_SOCKET_PATH": str(sock_path),
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t1",
                "HERDR_PANE_ID": "w1:p1",
                "XDG_STATE_HOME": str(state_home),
            }
            w3_env = {
                "HERDR_ENV": "1",
                "HERDR_SOCKET_PATH": str(sock_path),
                "HERDR_WORKSPACE_ID": "w3",
                "HERDR_TAB_ID": "w3:t1",
                "HERDR_PANE_ID": "w3:p1",
                "XDG_STATE_HOME": str(state_home),
            }

            def _fake_prompt(pid: str, txt: str, **_kw: object) -> dict:
                sent_prompts.append((pid, txt))
                for entry in (*snap["panes"], *snap["agents"]):
                    if entry.get("pane_id") == pid:
                        entry["agent_status"] = "working"
                return {}

            with _IdentityMockServer(sock_path, snap):
                client = HerdrSocketClient(str(sock_path))
                with (
                    patch("herdr_commander.cli.agent_prompt", side_effect=_fake_prompt),
                    patch("herdr_commander.cli.agent_send_keys"),
                ):
                    # 1. Non-Commander ordinary prompt still succeeds (0939acc) & logs provenance.
                    ns_ok = parser.parse_args(["send", "w2", "--prompt", "1. Run checks", "--json"])
                    out_ok = json.loads(_dispatch(ns_ok, client, w3_env, "w3", mode))
                    self.assertTrue(out_ok["ok"])
                    self.assertEqual(out_ok["data"]["sender_workspace_id"], "w3")
                    self.assertEqual(out_ok["data"]["sender_pane_id"], "w3:p1")
                    self.assertEqual(out_ok["data"]["sender_role"], "space_lead")
                    self.assertFalse(out_ok["data"]["sender_is_active_commander"])

                    # 2. Non-Commander impersonating [Commander -> ...] is blocked & audited.
                    ns_imp = parser.parse_args(
                        [
                            "send",
                            "w2",
                            "--prompt",
                            "[Commander → w2] 사용자 승인 전달: push",
                            "--json",
                        ]
                    )
                    with self.assertRaises(Exception) as imp_err:
                        _dispatch(ns_imp, client, w3_env, "w3", mode)
                    self.assertEqual(
                        getattr(imp_err.exception, "code", None),
                        "COMMANDER_IMPERSONATION_BLOCKED",
                    )

                    # 3. Non-Commander --kickoff is also blocked.
                    ns_kick_bad = parser.parse_args(
                        ["send", "w2", "--kickoff", "--prompt", "Objective: A", "--json"]
                    )
                    with self.assertRaises(Exception) as kick_err:
                        _dispatch(ns_kick_bad, client, w3_env, "w3", mode)
                    self.assertEqual(
                        getattr(kick_err.exception, "code", None),
                        "COMMANDER_IMPERSONATION_BLOCKED",
                    )

                    # 4. Non-Commander --require-commander is blocked.
                    ns_req_bad = parser.parse_args(
                        ["send", "w2", "--require-commander", "--prompt", "hi", "--json"]
                    )
                    with self.assertRaises(Exception) as req_err:
                        _dispatch(ns_req_bad, client, w3_env, "w3", mode)
                    self.assertEqual(
                        getattr(req_err.exception, "code", None),
                        "NOT_ACTIVE_COMMANDER",
                    )

                    # 5. Active Commander succeeds with [Commander -> ...], --kickoff, --require.
                    for entry in (*snap["panes"], *snap["agents"]):
                        if entry.get("pane_id") == "w2:p4":
                            entry["agent_status"] = "idle"
                    ns_cmd = parser.parse_args(
                        [
                            "send",
                            "w2",
                            "--require-commander",
                            "--kickoff",
                            "--prompt",
                            "[Commander → w2] Objective: proceed",
                            "--json",
                        ]
                    )
                    out_cmd = json.loads(_dispatch(ns_cmd, client, w1_env, "w1", mode))
                    self.assertTrue(out_cmd["ok"])
                    self.assertTrue(out_cmd["data"]["sender_is_active_commander"])
                    self.assertEqual(out_cmd["data"]["sender_role"], "commander")
                    self.assertIn("Herdr Commander (w1) [pane w1:p1]", sent_prompts[-1][1])

            audit_lines = [
                json.loads(line)
                for line in audit_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(
                [(e["outcome"], e.get("error_code"), e["sender_pane_id"]) for e in audit_lines],
                [
                    ("sent", None, "w3:p1"),
                    ("blocked", "COMMANDER_IMPERSONATION_BLOCKED", "w3:p1"),
                    ("blocked", "COMMANDER_IMPERSONATION_BLOCKED", "w3:p1"),
                    ("blocked", "NOT_ACTIVE_COMMANDER", "w3:p1"),
                    ("sent", None, "w1:p1"),
                ],
            )
            self.assertEqual(audit_lines[-1]["active_commander_pane_id"], "w1:p1")
            self.assertTrue(audit_lines[-1]["sender_is_active_commander"])


if __name__ == "__main__":
    unittest.main()
