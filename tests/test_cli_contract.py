from __future__ import annotations

import atexit
import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "snapshot_sample.json"
REPO_ROOT = Path(__file__).resolve().parent.parent


class MockHerdrServer:
    """Minimal AF_UNIX JSON-lines Herdr server for CLI contract testing."""

    def __init__(
        self,
        socket_path: Path,
        snapshot: dict,
        *,
        emit_done_event: bool = False,
        read_texts: dict[tuple[str, str], str] | None = None,
        custom_events: list[dict] | None = None,
        burst_events: bool = False,
    ) -> None:
        self.socket_path = socket_path
        self.snapshot = snapshot
        self.emit_done_event = emit_done_event
        self.read_texts = read_texts or {}
        self.custom_events = custom_events
        self.burst_events = burst_events
        self.focused_panes: list[str] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(socket_path))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> MockHerdrServer:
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
            elif method == "agent.read":
                target = req["params"]["target"]
                source = req["params"]["source"]
                if source not in {"visible", "recent", "recent_unwrapped", "detection"}:
                    resp = {
                        "id": req_id,
                        "error": {
                            "code": "invalid_request",
                            "message": f"unknown variant {source}",
                        },
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode())
                    return
                default_text = (
                    "────────\n❯ \n────────\n⏵⏵ bypass on · 1 background agent"
                    if source == "detection" and target == "w6:p2"
                    else "Mock agent output line"
                )
                text = self.read_texts.get(
                    (target, source),
                    self.read_texts.get((target, "*"), default_text),
                )
                resp = {
                    "id": req_id,
                    "result": {"read": {"pane_id": target, "text": text}, "type": "agent_read"},
                }
                conn.sendall((json.dumps(resp) + "\n").encode())
            elif method == "pane.focus":
                pane_id = req.get("params", {}).get("pane_id")
                pane_match = next(
                    (p for p in self.snapshot.get("panes", []) if p.get("pane_id") == pane_id),
                    None,
                )
                if pane_match is None:
                    resp = {
                        "id": req_id,
                        "error": {"code": "not_found", "message": f"unknown pane {pane_id}"},
                    }
                else:
                    self.focused_panes.append(str(pane_id))
                    self.snapshot["focused_pane_id"] = pane_id
                    self.snapshot["focused_tab_id"] = pane_match.get("tab_id")
                    self.snapshot["focused_workspace_id"] = pane_match.get("workspace_id")
                    for p in self.snapshot.get("panes", []):
                        p["focused"] = p.get("pane_id") == pane_id
                    resp = {"id": req_id, "result": {"type": "ok"}}
                conn.sendall((json.dumps(resp) + "\n").encode())
            elif method == "events.subscribe":
                ack = {"id": req_id, "result": {"type": "subscription_started"}}
                conn.sendall((json.dumps(ack) + "\n").encode())
                if self.custom_events:
                    if self.burst_events:
                        wire_chunks: list[bytes] = []
                        for item in self.custom_events:
                            for p in self.snapshot["panes"]:
                                if p["pane_id"] == item.get("pane_id") and "agent_status" in item:
                                    p["agent_status"] = item["agent_status"]
                                    p["revision"] = int(p.get("revision") or 0) + 1
                            for a in self.snapshot["agents"]:
                                if a["pane_id"] == item.get("pane_id") and "agent_status" in item:
                                    a["agent_status"] = item["agent_status"]
                                    a["revision"] = int(a.get("revision") or 0) + 1
                            for t in self.snapshot["tabs"]:
                                if t["tab_id"] == item.get("tab_id") and "agent_status" in item:
                                    t["agent_status"] = item["agent_status"]
                            ev = {
                                "event": item.get("event", "pane.agent_status_changed"),
                                "data": item,
                            }
                            wire_chunks.append((json.dumps(ev) + "\n").encode())
                        conn.sendall(b"".join(wire_chunks))
                    else:
                        for item in self.custom_events:
                            time.sleep(0.03)
                            for p in self.snapshot["panes"]:
                                if p["pane_id"] == item.get("pane_id") and "agent_status" in item:
                                    p["agent_status"] = item["agent_status"]
                                    p["revision"] = int(p.get("revision") or 0) + 1
                            for a in self.snapshot["agents"]:
                                if a["pane_id"] == item.get("pane_id") and "agent_status" in item:
                                    a["agent_status"] = item["agent_status"]
                                    a["revision"] = int(a.get("revision") or 0) + 1
                            for t in self.snapshot["tabs"]:
                                if t["tab_id"] == item.get("tab_id") and "agent_status" in item:
                                    t["agent_status"] = item["agent_status"]
                            ev = {
                                "event": item.get("event", "pane.agent_status_changed"),
                                "data": item,
                            }
                            conn.sendall((json.dumps(ev) + "\n").encode())
                elif self.emit_done_event:
                    time.sleep(0.05)
                    for p in self.snapshot["panes"]:
                        if p["pane_id"] == "w6:p2":
                            p["agent_status"] = "done"
                    for a in self.snapshot["agents"]:
                        if a["pane_id"] == "w6:p2":
                            a["agent_status"] = "done"
                    ev = {"event": "pane.agent_status_changed", "data": {"pane_id": "w6:p2"}}
                    conn.sendall((json.dumps(ev) + "\n").encode())
                while not self._stop.is_set():
                    time.sleep(0.05)


# Default state dir and home for CLI subprocesses: tests must never touch the user's real
# auto.db or agent settings (for example ~/.gemini/antigravity-cli/settings.json trust).
_ISOLATED_STATE_HOME = tempfile.mkdtemp(prefix="hcmd-test-state-")
_ISOLATED_HOME = tempfile.mkdtemp(prefix="hcmd-test-home-")
atexit.register(shutil.rmtree, _ISOLATED_STATE_HOME, ignore_errors=True)
atexit.register(shutil.rmtree, _ISOLATED_HOME, ignore_errors=True)


def run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    for var in (
        "HERDR_WORKSPACE_ID",
        "HERDR_TAB_ID",
        "HERDR_PANE_ID",
        "HERDR_ACTIVE_PANE_ID",
        "HERDR_TAB_ROLE",
        "HERDR_PANE_ROLE",
        "HCMD_WEB_UI_BASE_URL",
        "HCMD_WEB_UI_VIEW",
        "HCMD_WEB_UI_MACHINE",
        "HCMD_CONFIG_PATH",
    ):
        merged_env.pop(var, None)
    merged_env["HCMD_CONFIG_PATH"] = "/nonexistent/herdr-commander-test/config.toml"
    merged_env["PYTHONPATH"] = str(REPO_ROOT / "src")
    merged_env["XDG_STATE_HOME"] = _ISOLATED_STATE_HOME
    merged_env["HOME"] = _ISOLATED_HOME
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "herdr_commander", *args],
        cwd=str(REPO_ROOT),
        env=merged_env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


class CliContractTests(unittest.TestCase):
    def test_not_in_herdr_returns_exit_78_and_json_error_on_stderr(self) -> None:
        proc = run_cli(["status", "--json"], env={"HERDR_ENV": "0", "HERDR_SOCKET_PATH": ""})
        self.assertEqual(proc.returncode, 78)
        self.assertEqual(proc.stdout, "")
        err = json.loads(proc.stderr.strip().splitlines()[-1])
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "NOT_IN_HERDR")

    def test_status_json_plain_and_invalid_field(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        with tempfile.TemporaryDirectory() as tmpdir:
            live_dir = Path(tmpdir) / "live-repo"
            live_dir.mkdir()
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["workspace_id"] != "w3":
                    item["cwd"] = str(live_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(live_dir)
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "status",
                        "--workers-only",
                        "--verify-busy",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")
                payload = json.loads(proc.stdout)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["schema_version"], 1)
                wids = [w["workspace_id"] for w in payload["data"]["workspaces"]]
                self.assertNotIn("w4", wids)
                w6 = next(w for w in payload["data"]["workspaces"] if w["workspace_id"] == "w6")
                self.assertEqual(w6["primary_pane"]["effective_status"], "busy_bg")

                plain = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "status",
                        "--plain",
                        "--fields",
                        "workspace_id,attention,agent_kind",
                    ]
                )
                self.assertEqual(plain.returncode, 0, plain.stderr)
                self.assertNotIn("\033", plain.stdout)
                self.assertIn("w1\tdone\tagy", plain.stdout)

                bad_field = run_cli(
                    ["--socket", str(sock_path), "status", "--plain", "--fields", "bogus"]
                )
                self.assertEqual(bad_field.returncode, 2)
                self.assertEqual(bad_field.stdout, "")

    def test_peek_and_wait_via_events(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        for p in snapshot["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "working"
        for a in snapshot["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "working"

        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot, emit_done_event=True):
                peek_proc = run_cli(
                    ["--socket", str(sock_path), "peek", "w6", "--lines", "10", "--json"]
                )
                self.assertEqual(peek_proc.returncode, 0, peek_proc.stderr)
                peek_data = json.loads(peek_proc.stdout)["data"]
                self.assertEqual(peek_data["pane_id"], "w6:p2")
                self.assertIn("Mock agent output line", peek_data["text"])

                wait_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--workspace",
                        "w6",
                        "--until",
                        "done",
                        "--timeout",
                        "3",
                        "--json",
                    ]
                )
                self.assertEqual(wait_proc.returncode, 0, wait_proc.stderr)
                wait_data = json.loads(wait_proc.stdout)["data"]
                self.assertFalse(wait_data["from_initial_snapshot"])
                self.assertEqual(wait_data["matched"][0]["workspace_id"], "w6")

    def test_send_stdin_dry_run(self) -> None:
        snapshot = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--prompt",
                        "-",
                        "--dry-run",
                        "--json",
                    ],
                    stdin_text="Line 1\nLine 2\n",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(proc.stdout)["data"]
                self.assertTrue(data["dry_run"])
                self.assertEqual(data["prompt_chars"], len("Line 1\nLine 2\n"))

    def test_tab_and_pane_list_via_socket(self) -> None:
        snapshot = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                tab_proc = run_cli(
                    ["--socket", str(sock_path), "tab", "list", "--json"],
                    env={
                        "HERDR_WORKSPACE_ID": "w1",
                        "HERDR_TAB_ID": "w1:t1",
                        "HERDR_PANE_ID": "w1:p1",
                    },
                )
                self.assertEqual(tab_proc.returncode, 0, tab_proc.stderr)
                tab_data = json.loads(tab_proc.stdout)["data"]
                self.assertEqual(tab_data["caller"]["role"], "space_lead")
                self.assertEqual(tab_data["sub_tab_count"], 2)

                pane_proc = run_cli(
                    ["--socket", str(sock_path), "pane", "list", "--json"],
                    env={
                        "HERDR_WORKSPACE_ID": "w2",
                        "HERDR_TAB_ID": "w2:t4",
                        "HERDR_PANE_ID": "w2:p4",
                        "HERDR_TAB_ROLE": "worker",
                    },
                )
                self.assertEqual(pane_proc.returncode, 0, pane_proc.stderr)
                pane_data = json.loads(pane_proc.stdout)["data"]
                self.assertEqual(pane_data["caller"]["role"], "tab_lead")
                self.assertEqual(pane_data["worker_pane_count"], 1)

    def test_find_json_plain_human_and_errors(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        with tempfile.TemporaryDirectory() as tmpdir:
            live_dir = Path(tmpdir) / "demo-skills"
            live_dir.mkdir()
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["workspace_id"] == "w2":
                    item["cwd"] = str(live_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(live_dir)
                elif item["workspace_id"] != "w3":
                    other_dir = Path(tmpdir) / item["workspace_id"]
                    other_dir.mkdir(exist_ok=True)
                    item["cwd"] = str(other_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(other_dir)

            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                found_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "demo-skills",
                        "--pwd",
                        str(live_dir),
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(found_proc.returncode, 0, found_proc.stderr)
                self.assertEqual(found_proc.stderr, "")
                found_data = json.loads(found_proc.stdout)["data"]
                self.assertTrue(found_data["found"])
                self.assertEqual(found_data["count"], 1)
                self.assertEqual(found_data["recommendation"], "ask_reuse")
                match = found_data["matches"][0]
                self.assertEqual(match["workspace"]["workspace_id"], "w2")
                self.assertIn("label_exact", match["match_reasons"])
                self.assertIn("cwd_exact", match["match_reasons"])

                busy_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "worker-docs",
                        "--verify-busy",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(busy_proc.returncode, 0, busy_proc.stderr)
                busy_data = json.loads(busy_proc.stdout)["data"]
                self.assertEqual(busy_data["recommendation"], "warn_busy")
                self.assertEqual(
                    busy_data["matches"][0]["workspace"]["primary_pane"]["effective_status"],
                    "busy_bg",
                )

                shell_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "cli-tools",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(shell_proc.returncode, 0, shell_proc.stderr)
                shell_data = json.loads(shell_proc.stdout)["data"]
                self.assertEqual(shell_data["recommendation"], "reuse_empty_shell")

                miss_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "does-not-exist",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(miss_proc.returncode, 0, miss_proc.stderr)
                miss_data = json.loads(miss_proc.stdout)["data"]
                self.assertFalse(miss_data["found"])
                self.assertEqual(miss_data["count"], 0)
                self.assertEqual(miss_data["recommendation"], "create_new")
                self.assertEqual(miss_data["matches"], [])

                plain_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "demo-skills",
                        "--plain",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(plain_proc.returncode, 0, plain_proc.stderr)
                self.assertNotIn("\033", plain_proc.stdout)
                self.assertIn("w2\texact\tlabel_exact\tidle\tclaude", plain_proc.stdout)

                human_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "demo-skills",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(human_proc.returncode, 0, human_proc.stderr)
                self.assertNotIn("\033", human_proc.stdout)
                self.assertIn("recommendation: ask_reuse", human_proc.stdout)
                self.assertIn("Ask the user whether to reuse", human_proc.stdout)

                self_excluded = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "herdr-spaces-status",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(self_excluded.returncode, 0, self_excluded.stderr)
                self.assertFalse(json.loads(self_excluded.stdout)["data"]["found"])

                self_included = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "find",
                        "--label",
                        "herdr-spaces-status",
                        "--include-self",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(self_included.returncode, 0, self_included.stderr)
                self_data = json.loads(self_included.stdout)["data"]
                self.assertTrue(self_data["found"])
                self.assertEqual(self_data["matches"][0]["workspace"]["workspace_id"], "w4")

                err_proc = run_cli(["--socket", str(sock_path), "find", "--json"])
                self.assertEqual(err_proc.returncode, 2)
                self.assertEqual(err_proc.stdout, "")
                err_payload = json.loads(err_proc.stderr.strip().splitlines()[-1])
                self.assertEqual(err_payload["error"]["code"], "MISSING_QUERY")

    def test_ensure_on_existing_fail_and_reuse_via_socket(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        with tempfile.TemporaryDirectory() as tmpdir:
            live_dir = Path(tmpdir) / "demo-skills"
            live_dir.mkdir()
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["workspace_id"] == "w2":
                    item["cwd"] = str(live_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(live_dir)
                elif item["workspace_id"] != "w3":
                    other_dir = Path(tmpdir) / item["workspace_id"]
                    other_dir.mkdir(exist_ok=True)
                    item["cwd"] = str(other_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(other_dir)

            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                fail_busy = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--label",
                        "worker-docs",
                        "--on-existing",
                        "fail",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(fail_busy.returncode, 1)
                self.assertEqual(fail_busy.stdout, "")
                busy_err = json.loads(fail_busy.stderr.strip().splitlines()[-1])["error"]
                self.assertEqual(busy_err["code"], "EXISTING_WORKSPACE_FOUND")
                self.assertEqual(busy_err["details"]["recommendation"], "warn_busy")
                self.assertEqual(
                    busy_err["details"]["matches"][0]["workspace"]["primary_pane"][
                        "effective_status"
                    ],
                    "busy_bg",
                )

                fail_shell = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--label",
                        "cli-tools",
                        "--on-existing",
                        "fail",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(fail_shell.returncode, 1)
                shell_err = json.loads(fail_shell.stderr.strip().splitlines()[-1])["error"]
                self.assertEqual(shell_err["details"]["recommendation"], "reuse_empty_shell")

                reuse_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--reuse",
                        "w2",
                        "--launcher",
                        "ai-agent",
                        "--dry-run",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(reuse_proc.returncode, 0, reuse_proc.stderr)
                reuse_data = json.loads(reuse_proc.stdout)["data"]
                self.assertEqual(reuse_data["workspace_action"], "reuse")
                self.assertEqual(reuse_data["agent_action"], "reuse")
                self.assertEqual(reuse_data["workspace_id"], "w2")

                new_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--pwd",
                        str(live_dir),
                        "--label",
                        "demo-skills-2",
                        "--on-existing",
                        "new",
                        "--launcher",
                        "shell",
                        "--dry-run",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(new_proc.returncode, 0, new_proc.stderr)
                new_data = json.loads(new_proc.stdout)["data"]
                self.assertEqual(new_data["workspace_action"], "create_cwd")
                self.assertEqual(new_data["label"], "demo-skills-2")

    def test_digest_and_peek_tab_via_socket(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        with tempfile.TemporaryDirectory() as tmpdir:
            live_dir = Path(tmpdir) / "live-repo"
            live_dir.mkdir()
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["workspace_id"] != "w3":
                    item["cwd"] = str(live_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(live_dir)
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                digest_json = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(digest_json.returncode, 0, digest_json.stderr)
                data = json.loads(digest_json.stdout)["data"]
                self.assertEqual(data["total_workspaces"], 5)
                self.assertEqual(data["count"], 1)
                self.assertEqual(data["sub_tabs_blocked_count"], 1)
                entry = data["entries"][0]
                self.assertEqual(entry["workspace"]["workspace_id"], "w1")
                self.assertTrue(entry["needs_attention"])
                self.assertEqual([p["pane_id"] for p in entry["peeks"]], ["w1:p1", "w1:p4"])

                digest_plain = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--peek-lines",
                        "0",
                        "--plain",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(digest_plain.returncode, 0, digest_plain.stderr)
                self.assertIn(
                    "w1\tdone\tagy\t+2t/2p(1!,1w)\tapi-server\t0",
                    digest_plain.stdout,
                )

                digest_human = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--no-color",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(digest_human.returncode, 0, digest_human.stderr)
                self.assertIn("Workers: 5", digest_human.stdout)
                self.assertIn("sub_tabs_blocked=1", digest_human.stdout)
                self.assertIn(
                    "[blocked sub-tab 3 review-pr-1234 (w1:t4/w1:p4)]", digest_human.stdout
                )

                peek_tab = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "peek",
                        "w1",
                        "--tab",
                        "3 review-pr-1234",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(peek_tab.returncode, 0, peek_tab.stderr)
                peek_data = json.loads(peek_tab.stdout)["data"]
                self.assertEqual(peek_data["tab_id"], "w1:t4")
                self.assertEqual(peek_data["pane_id"], "w1:p4")
                self.assertEqual(peek_data["agent_status"], "blocked")

                peek_busy = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "peek",
                        "w6",
                        "--verify-busy",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(peek_busy.returncode, 0, peek_busy.stderr)
                self.assertEqual(json.loads(peek_busy.stdout)["data"]["agent_status"], "busy_bg")

    def test_no_trust_flag_parses_on_ensure_tab_and_pane(self) -> None:
        from herdr_commander.cli import build_parser

        parser = build_parser()
        ns_ensure = parser.parse_args(["ensure", "--label", "api-server", "--no-trust"])
        ns_tab = parser.parse_args(["tab", "spawn", "--label", "ci", "--no-trust"])
        ns_pane = parser.parse_args(["pane", "spawn", "--no-trust"])
        self.assertFalse(ns_ensure.auto_trust)
        self.assertFalse(ns_tab.auto_trust)
        self.assertFalse(ns_pane.auto_trust)
        self.assertTrue(parser.parse_args(["ensure", "--label", "api-server"]).auto_trust)

    def test_digest_since_last_compact_and_cursor_flags(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        for p in snapshot["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "working"
        for a in snapshot["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "working"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            live_dir = tmp_path / "live-repo"
            live_dir.mkdir()
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["workspace_id"] != "w3":
                    item["cwd"] = str(live_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(live_dir)
            sock_path = tmp_path / "herdr.sock"
            env = {
                "HERDR_WORKSPACE_ID": "w4",
                "XDG_STATE_HOME": str(tmp_path / "state"),
            }
            with MockHerdrServer(sock_path, snapshot) as srv:
                run1 = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "test-slot",
                        "--compact",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(run1.returncode, 0, run1.stderr)
                d1 = json.loads(run1.stdout)["data"]
                self.assertTrue(d1["since_last"])
                self.assertTrue(d1["compact"])
                self.assertTrue(d1["changed"])
                self.assertEqual(d1["count"], 1)

                # 2nd run with no changes -> changed=False and still_blocked populated.
                run2 = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "test-slot",
                        "--compact",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(run2.returncode, 0, run2.stderr)
                d2 = json.loads(run2.stdout)["data"]
                self.assertFalse(d2["changed"])
                self.assertEqual(d2["entries"], [])
                self.assertEqual(len(d2["still_blocked"]), 1)

                # Transition w6 working -> idle, preview with --no-advance, then consume.
                for p in srv.snapshot["panes"]:
                    if p["pane_id"] == "w6:p2":
                        p["agent_status"] = "idle"
                        p["revision"] = 601
                for a in srv.snapshot["agents"]:
                    if a["pane_id"] == "w6:p2":
                        a["agent_status"] = "idle"
                        a["revision"] = 601

                preview = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "test-slot",
                        "--no-advance",
                        "--no-verify-busy",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(preview.returncode, 0, preview.stderr)
                dp = json.loads(preview.stdout)["data"]
                self.assertTrue(dp["changed"])
                self.assertEqual(dp["entries"][0]["workspace"]["workspace_id"], "w6")
                self.assertEqual(dp["entries"][0]["change_reason"], "settled_idle")

                # Because preview used --no-advance, the next advancing call still sees w6!
                consume = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "test-slot",
                        "--no-verify-busy",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(consume.returncode, 0, consume.stderr)
                dc = json.loads(consume.stdout)["data"]
                self.assertTrue(dc["changed"])
                self.assertEqual(dc["entries"][0]["workspace"]["workspace_id"], "w6")

                # Reset cursor restores initial baseline behavior.
                reset = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "test-slot",
                        "--reset-cursor",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(reset.returncode, 0, reset.stderr)
                dr = json.loads(reset.stdout)["data"]
                self.assertEqual(dr["entries"][0]["change_reason"], "initial")

    def test_wait_since_last_subtabs_and_self_context_via_socket(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        for p in snapshot["panes"]:
            if p["pane_id"] == "w1:p4":
                p["agent_status"] = "working"
        for a in snapshot["agents"]:
            if a["pane_id"] == "w1:p4":
                a["agent_status"] = "working"
        for t in snapshot["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "working"

        status_text = (
            "Orchestrator (Neon) [bypass] │ ~/gh/herdr-commander (feat) │ "
            "ctx ██░░░░░░░░ 18% 180k/1.0M │ gemini-5h 82% ·2h50m │ gemini-7d 70% ·4d"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["pane_id"] == "w6:p2":
                    item["cwd"] = str(tmp_path)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(tmp_path)
            sock_path = tmp_path / "herdr.sock"
            env = {
                "HERDR_WORKSPACE_ID": "w4",
                "HERDR_TAB_ID": "w4:t1",
                "HERDR_PANE_ID": "w4:p1",
                "XDG_STATE_HOME": str(tmp_path / "state"),
            }
            events = [{"pane_id": "w1:p4", "tab_id": "w1:t4", "agent_status": "blocked"}]
            with MockHerdrServer(
                sock_path,
                snapshot,
                read_texts={("w4:p1", "visible"): status_text},
                custom_events=events,
            ):
                ctx_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "self-context",
                        "--rotate-ctx",
                        "15",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(ctx_proc.returncode, 0, ctx_proc.stderr)
                ctx_data = json.loads(ctx_proc.stdout)["data"]
                self.assertTrue(ctx_data["parsed"])
                self.assertEqual(ctx_data["ctx_percent"], 18)
                self.assertTrue(ctx_data["should_rotate"])

                wait_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--since-last",
                        "--cursor",
                        "watch-slot",
                        "--include-subtabs",
                        "--emit-digest",
                        "--compact",
                        "--allow-timeout",
                        "--timeout",
                        "2",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(wait_proc.returncode, 0, wait_proc.stderr)
                w_data = json.loads(wait_proc.stdout)["data"]
                self.assertEqual(w_data["reason"], "changed")
                self.assertFalse(w_data["timed_out"])
                self.assertEqual(w_data["digest"]["entries"][0]["change_reason"], "subtab_blocked")

    def test_send_kickoff_envelope_and_flag_validation(self) -> None:
        snapshot = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(sock_path, snapshot):
                plain = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--prompt",
                        "1. yes",
                        "--dry-run",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(plain.returncode, 0, plain.stderr)
                plain_data = json.loads(plain.stdout)["data"]
                self.assertEqual(plain_data["prompt_chars"], len("1. yes"))
                self.assertNotIn("kickoff", plain_data)

                kickoff = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--kickoff",
                        "--context",
                        "Tracker: #1124",
                        "--context",
                        "Use flock",
                        "--prompt",
                        "Objective: X",
                        "--dry-run",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(kickoff.returncode, 0, kickoff.stderr)
                kickoff_data = json.loads(kickoff.stdout)["data"]
                self.assertTrue(kickoff_data["kickoff"])
                self.assertGreater(kickoff_data["prompt_chars"], len("Objective: X"))

                bad = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--context",
                        "Use flock",
                        "--prompt",
                        "hi",
                        "--json",
                    ],
                    env={"HERDR_WORKSPACE_ID": "w4"},
                )
                self.assertEqual(bad.returncode, 2)
                err = json.loads(bad.stderr.strip().splitlines()[-1])
                self.assertEqual(err["error"]["code"], "INVALID_FLAGS")

    def test_wait_burst_drain_and_two_phase_cursor_commit(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        for p in snapshot["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "working"
        for a in snapshot["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "working"

        burst = [
            {
                "event": "pane.updated",
                "workspace_id": "w6",
                "pane_id": "w6:p2",
                "seq": i,
            }
            for i in range(50)
        ]
        burst.append(
            {
                "event": "pane.agent_status_changed",
                "pane_id": "w6:p2",
                "agent_status": "done",
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["pane_id"] == "w6:p2":
                    item["cwd"] = str(tmp_path)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(tmp_path)
            sock_path = tmp_path / "herdr.sock"
            env = {
                "HERDR_WORKSPACE_ID": "w4",
                "XDG_STATE_HOME": str(tmp_path / "state"),
            }
            with MockHerdrServer(
                sock_path,
                snapshot,
                read_texts={("w6:p2", "detection"): "❯ "},
                custom_events=burst,
                burst_events=True,
            ):
                # Establish initial committed baseline while w6 is working.
                baseline_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "staged-slot",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(baseline_proc.returncode, 0, baseline_proc.stderr)

                wait_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--since-last",
                        "--stage-cursor",
                        "--cursor",
                        "staged-slot",
                        "--emit-digest",
                        "--compact",
                        "--allow-timeout",
                        "--timeout",
                        "3",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(wait_proc.returncode, 0, wait_proc.stderr)
                w_data = json.loads(wait_proc.stdout)["data"]
                self.assertEqual(w_data["reason"], "changed")
                self.assertTrue(w_data["cursor_staged"])
                self.assertLess(w_data["elapsed_seconds"], 2.0)

                # Before commit, --since-last --no-advance still sees the uncommitted delta.
                peek_delta = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--no-advance",
                        "--cursor",
                        "staged-slot",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(peek_delta.returncode, 0, peek_delta.stderr)
                pd = json.loads(peek_delta.stdout)["data"]
                self.assertTrue(pd["changed"])
                self.assertEqual(pd["entries"][0]["workspace"]["workspace_id"], "w6")

                # Commit the staged cursor without needing socket RPC.
                commit1 = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--commit-cursor",
                        "--cursor",
                        "staged-slot",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(commit1.returncode, 0, commit1.stderr)
                c1 = json.loads(commit1.stdout)["data"]
                self.assertTrue(c1["committed"])

                # Next digest sees no new changes.
                after_commit = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--since-last",
                        "--cursor",
                        "staged-slot",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(after_commit.returncode, 0, after_commit.stderr)
                self.assertFalse(json.loads(after_commit.stdout)["data"]["changed"])

                # Repeated commit is idempotent no-op.
                commit2 = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--commit-cursor",
                        "--cursor",
                        "staged-slot",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(commit2.returncode, 0, commit2.stderr)
                c2 = json.loads(commit2.stdout)["data"]
                self.assertFalse(c2["committed"])
                self.assertEqual(c2["reason"], "no_pending_cursor")

                # Verify wait --commit-pending + --rotate-ctx + compact matched payload.
                status_text = (
                    "Orchestrator (Neon) │ ~/gh/herdr-commander │ "
                    "ctx ██░░░░░░░░ 22% 220k/1.0M │ gemini-5h 80%"
                )
                for p in snapshot["panes"]:
                    if p["pane_id"] == "w6:p2":
                        p["agent_status"] = "working"
                for a in snapshot["agents"]:
                    if a["pane_id"] == "w6:p2":
                        a["agent_status"] = "working"
                env2 = {
                    "HERDR_WORKSPACE_ID": "w4",
                    "HERDR_TAB_ID": "w4:t1",
                    "HERDR_PANE_ID": "w4:p1",
                    "XDG_STATE_HOME": str(tmp_path / "state"),
                }
                with MockHerdrServer(
                    tmp_path / "herdr2.sock",
                    snapshot,
                    read_texts={("w4:p1", "visible"): status_text},
                    custom_events=[
                        {
                            "event": "pane.agent_status_changed",
                            "pane_id": "w6:p2",
                            "agent_status": "done",
                        }
                    ],
                ):
                    wait2 = run_cli(
                        [
                            "--socket",
                            str(tmp_path / "herdr2.sock"),
                            "wait",
                            "--since-last",
                            "--commit-pending",
                            "--stage-cursor",
                            "--transitions-only",
                            "--cursor",
                            "staged-slot",
                            "--emit-digest",
                            "--compact",
                            "--rotate-ctx",
                            "20",
                            "--allow-timeout",
                            "--timeout",
                            "3",
                            "--json",
                        ],
                        env=env2,
                    )
                    self.assertEqual(wait2.returncode, 0, wait2.stderr)
                    w2_data = json.loads(wait2.stdout)["data"]
                    self.assertEqual(w2_data["reason"], "changed")
                    self.assertEqual(w2_data["self_context"]["ctx_percent"], 22)
                    self.assertTrue(w2_data["self_context"]["should_rotate"])
                    self.assertEqual(
                        set(w2_data["matched"][0].keys()),
                        {"workspace_id", "label", "attention"},
                    )

    def test_auto_subcommand_and_send_flag_validation_without_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            env = {"HERDR_ENV": "0", "HERDR_SOCKET_PATH": "", "XDG_STATE_HOME": str(state_dir)}

            # hcmd auto works even with HERDR_ENV=0.
            st0 = run_cli(["auto", "status", "--json"], env=env)
            self.assertEqual(st0.returncode, 0, st0.stderr)
            st0_data = json.loads(st0.stdout)["data"]
            self.assertEqual(st0_data["state"]["spaces"], {})
            self.assertEqual(st0_data["effective_mode"], "off")

            # `hcmd auto on --no-daemon` and `hcmd auto off --no-daemon` work without socket.
            on0 = run_cli(["auto", "on", "--no-daemon", "--json"], env=env)
            self.assertEqual(on0.returncode, 0, on0.stderr)
            self.assertEqual(json.loads(on0.stdout)["data"]["mode"], "full")

            off_wo = run_cli(["auto", "off", "--watch-only", "--json"], env=env)
            self.assertEqual(off_wo.returncode, 0, off_wo.stderr)
            self.assertEqual(json.loads(off_wo.stdout)["data"]["mode"], "watch_only")

            off0 = run_cli(["auto", "off", "--no-daemon", "--json"], env=env)
            self.assertEqual(off0.returncode, 0, off0.stderr)
            self.assertEqual(json.loads(off0.stdout)["data"]["mode"], "off")

            # Record 3 autonomous dispatches -> 4th --enforce trips circuit breaker.
            for idx in range(1, 4):
                rec = run_cli(
                    [
                        "auto",
                        "record",
                        "w1",
                        "--action",
                        "dispatch_followup",
                        "--reason",
                        f"repro_{idx}",
                        "--outcome",
                        "sent",
                        "--enforce",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(rec.returncode, 0, rec.stderr)
                self.assertEqual(json.loads(rec.stdout)["data"]["consecutive"], idx)

            chk = run_cli(["auto", "check", "w1", "--json"], env=env)
            self.assertEqual(chk.returncode, 0, chk.stderr)
            chk_data = json.loads(chk.stdout)["data"]
            self.assertFalse(chk_data["allowed"])
            self.assertEqual(chk_data["reason"], "space_circuit_breaker_tripped")

            tripped = run_cli(
                [
                    "auto",
                    "record",
                    "w1",
                    "--action",
                    "dispatch_followup",
                    "--reason",
                    "repro_4",
                    "--outcome",
                    "sent",
                    "--enforce",
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(tripped.returncode, 1)
            trip_err = json.loads(tripped.stderr.strip().splitlines()[-1])
            self.assertEqual(trip_err["error"]["code"], "CIRCUIT_BREAKER_TRIPPED")

            audit_path = state_dir / "herdr-commander" / "auto-audit.jsonl"
            audit_lines = [json.loads(line) for line in audit_path.read_text().splitlines() if line]
            self.assertEqual(len(audit_lines), 4)
            self.assertEqual(audit_lines[-1]["action"], "circuit_breaker_tripped")

            # Reset restores budget.
            rst = run_cli(["auto", "reset", "--workspace", "w1", "--json"], env=env)
            self.assertEqual(rst.returncode, 0, rst.stderr)
            self.assertEqual(json.loads(rst.stdout)["data"]["spaces_reset"], ["w1"])

            chk2 = run_cli(["auto", "check", "w1", "--json"], env=env)
            self.assertTrue(json.loads(chk2.stdout)["data"]["allowed"])

        # Flag validation checks on send, wait, and digest.
        snapshot = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "herdr.sock"
            env_sock = {"HERDR_WORKSPACE_ID": "w4", "XDG_STATE_HOME": str(Path(tmpdir) / "state")}
            with MockHerdrServer(sock_path, snapshot):
                invalid_cases = [
                    ["--socket", str(sock_path), "wait", "--stage-cursor", "--json"],
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--since-last",
                        "--stage-cursor",
                        "--no-advance",
                        "--json",
                    ],
                    ["--socket", str(sock_path), "wait", "--commit-pending", "--json"],
                    ["--socket", str(sock_path), "wait", "--transitions-only", "--json"],
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--settle-window",
                        "-1",
                        "--json",
                    ],
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--rotate-ctx",
                        "0",
                        "--json",
                    ],
                    [
                        "--socket",
                        str(sock_path),
                        "digest",
                        "--commit-cursor",
                        "--reset-cursor",
                        "--json",
                    ],
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--auto-reason",
                        "test",
                        "--prompt",
                        "hi",
                        "--json",
                    ],
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--auto-action",
                        "dispatch_pr_sync",
                        "--prompt",
                        "hi",
                        "--json",
                    ],
                    ["--socket", str(sock_path), "wait", "--wait-subtabs-done", "--json"],
                    [
                        "--socket",
                        str(sock_path),
                        "wait",
                        "--wake-policy",
                        "urgent-only",
                        "--json",
                    ],
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--cwd",
                        str(tmpdir),
                        "--launcher",
                        "shell",
                        "--model",
                        "sonnet",
                        "--dry-run",
                        "--json",
                    ],
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--cwd",
                        str(tmpdir),
                        "--effort",
                        "invalid",
                        "--dry-run",
                        "--json",
                    ],
                ]
                for args in invalid_cases:
                    bad_proc = run_cli(args, env=env_sock)
                    self.assertEqual(bad_proc.returncode, 2, f"Expected exit 2 for {args}")

                # Pre-trip w2 in state and verify send --auto-action --dry-run rejects it.
                for idx in range(3):
                    ok_rec = run_cli(
                        [
                            "auto",
                            "record",
                            "w2",
                            "--action",
                            "dispatch_followup",
                            "--reason",
                            f"r{idx}",
                            "--outcome",
                            "sent",
                            "--json",
                        ],
                        env=env_sock,
                    )
                    self.assertEqual(ok_rec.returncode, 0, ok_rec.stderr)

                blocked_send = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "send",
                        "w2",
                        "--auto-action",
                        "dispatch_followup",
                        "--prompt",
                        "1. continue",
                        "--dry-run",
                        "--json",
                    ],
                    env=env_sock,
                )
                self.assertEqual(blocked_send.returncode, 1)
                send_err = json.loads(blocked_send.stderr.strip().splitlines()[-1])
                self.assertEqual(send_err["error"]["code"], "CIRCUIT_BREAKER_TRIPPED")

                # Verify rotate --dry-run resolves --model/--effort and HCMD_ROTATE_* env vars.
                rot_env = {
                    **env_sock,
                    "HERDR_WORKSPACE_ID": "w4",
                    "HERDR_TAB_ID": "w4:t1",
                    "HERDR_PANE_ID": "w4:p1",
                    "HCMD_ROTATE_MODEL": "gemini-4-hydrogen-medium",
                    "HCMD_ROTATE_EFFORT": "low",
                }
                rot_dry = run_cli(
                    ["--socket", str(sock_path), "rotate", "--dry-run", "--json"],
                    env=rot_env,
                )
                self.assertEqual(rot_dry.returncode, 0, rot_dry.stderr)
                rot_data = json.loads(rot_dry.stdout)["data"]
                self.assertEqual(rot_data["model"], "gemini-4-hydrogen-medium")
                self.assertEqual(rot_data["effort"], "low")

                ens_dry = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "ensure",
                        "--cwd",
                        str(tmpdir),
                        "--launcher",
                        "ay",
                        "--model",
                        "gemini-4-hydrogen-medium",
                        "--effort",
                        "low",
                        "--dry-run",
                        "--json",
                    ],
                    env=env_sock,
                )
                self.assertEqual(ens_dry.returncode, 0, ens_dry.stderr)

    def test_rotate_hard_ceiling_token_threshold_unparsed_streak_and_inheritance(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        for p in snapshot["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "working"
        for a in snapshot["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "working"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            for item in (*snapshot["panes"], *snapshot["agents"]):
                if item["pane_id"] == "w6:p2":
                    item["cwd"] = str(tmp_path)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(tmp_path)
            state_dir = tmp_path / "state"
            env = {
                "HERDR_WORKSPACE_ID": "w4",
                "HERDR_TAB_ID": "w4:t1",
                "HERDR_PANE_ID": "w4:p1",
                "XDG_STATE_HOME": str(state_dir),
            }

            # 1. Hard ceiling refuses wait with ROTATE_REQUIRED at 38%.
            sock1 = tmp_path / "herdr1.sock"
            with MockHerdrServer(
                sock1,
                snapshot,
                read_texts={
                    (
                        "w4:p1",
                        "visible",
                    ): "Orchestrator (Neon) │ ~/repo │ ctx ████░░░░░░ 38% 180k/1.0M"
                },
            ):
                hard_fail = run_cli(
                    [
                        "--socket",
                        str(sock1),
                        "wait",
                        "--rotate-ctx",
                        "20",
                        "--rotate-hard-ctx",
                        "35",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(hard_fail.returncode, 1)
                hard_err = json.loads(hard_fail.stderr.strip().splitlines()[-1])
                self.assertEqual(hard_err["error"]["code"], "ROTATE_REQUIRED")

            # 2. Below hard ceiling (22%) succeeds and sets should_rotate=true.
            sock2 = tmp_path / "herdr2.sock"
            with MockHerdrServer(
                sock2,
                snapshot,
                read_texts={
                    (
                        "w4:p1",
                        "visible",
                    ): "Orchestrator (Neon) │ ~/repo │ ctx ██░░░░░░░░ 22% 220k/1.0M"
                },
                custom_events=[
                    {
                        "event": "pane.agent_status_changed",
                        "pane_id": "w6:p2",
                        "agent_status": "done",
                    }
                ],
            ):
                ok_wait = run_cli(
                    [
                        "--socket",
                        str(sock2),
                        "wait",
                        "--rotate-ctx",
                        "20",
                        "--rotate-hard-ctx",
                        "35",
                        "--allow-timeout",
                        "--timeout",
                        "2",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(ok_wait.returncode, 0, ok_wait.stderr)
                ok_data = json.loads(ok_wait.stdout)["data"]
                self.assertTrue(ok_data["self_context"]["should_rotate"])
                self.assertEqual(ok_data["self_context"]["rotate_trigger"], "ctx_percent")

            # 3. Token threshold triggers even when percent < rotate_ctx.
            sock3 = tmp_path / "herdr3.sock"
            with MockHerdrServer(
                sock3,
                snapshot,
                read_texts={
                    (
                        "w4:p1",
                        "visible",
                    ): "Orchestrator (Neon) │ ~/repo │ ctx █░░░░░░░░░ 18% 180k/1.0M"
                },
            ):
                tok_ctx = run_cli(
                    [
                        "--socket",
                        str(sock3),
                        "self-context",
                        "--rotate-ctx",
                        "20",
                        "--rotate-tokens",
                        "60k",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(tok_ctx.returncode, 0, tok_ctx.stderr)
                tok_data = json.loads(tok_ctx.stdout)["data"]
                self.assertTrue(tok_data["should_rotate"])
                self.assertEqual(tok_data["rotate_trigger"], "tokens_used")
                self.assertEqual(tok_data["rotate_tokens"], 60_000)

            # 4. 3 consecutive unparsed checks emit unparsed_streak=3 and warning; parsed resets.
            sock4 = tmp_path / "herdr4.sock"
            with MockHerdrServer(
                sock4,
                snapshot,
                read_texts={("w4:p1", "visible"): "plain text without statusline"},
            ):
                for expected_streak in (1, 2, 3):
                    res = run_cli(
                        [
                            "--socket",
                            str(sock4),
                            "self-context",
                            "--rotate-ctx",
                            "20",
                            "--json",
                        ],
                        env=env,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    payload = json.loads(res.stdout)["data"]
                    self.assertFalse(payload["parsed"])
                    self.assertEqual(payload["unparsed_streak"], expected_streak)
                    if expected_streak < 3:
                        self.assertNotIn("warning", payload)
                    else:
                        self.assertIn("3 consecutive checks", payload["warning"])

            sock5 = tmp_path / "herdr5.sock"
            with MockHerdrServer(
                sock5,
                snapshot,
                read_texts={
                    ("w4:p1", "visible"): "Orchestrator │ ~/repo │ ctx █░░░░░░░░░ 10% 100k/1.0M"
                },
            ):
                reset_res = run_cli(
                    ["--socket", str(sock5), "self-context", "--rotate-ctx", "20", "--json"],
                    env=env,
                )
                self.assertEqual(reset_res.returncode, 0, reset_res.stderr)
                reset_data = json.loads(reset_res.stdout)["data"]
                self.assertTrue(reset_data["parsed"])
                self.assertNotIn("unparsed_streak", reset_data)

            # 5. rotate --dry-run inherits launcher, rotate_ctx, rotate_tokens, auto_mode.
            handoff_dir = state_dir / "herdr-commander" / "handoff"
            handoff_dir.mkdir(parents=True, exist_ok=True)
            (handoff_dir / "w4.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "completed",
                        "workspace_id": "w4",
                        "generation": 2,
                        "created_at": 1.0,
                        "launcher": "claude",
                        "rotate_ctx": 18,
                        "rotate_tokens": 60_000,
                        "cursor_name": "watch-slot",
                        "auto_config": "standing-v1",
                        "auto_mode": "foreground",
                    }
                ),
                encoding="utf-8",
            )
            sock6 = tmp_path / "herdr6.sock"
            with MockHerdrServer(sock6, snapshot):
                rot_dry = run_cli(
                    ["--socket", str(sock6), "rotate", "--dry-run", "--json"],
                    env=env,
                )
                self.assertEqual(rot_dry.returncode, 0, rot_dry.stderr)
                rot_data = json.loads(rot_dry.stdout)["data"]
                self.assertEqual(rot_data["launcher"], "claude")
                self.assertEqual(rot_data["rotate_ctx"], 18)
                self.assertEqual(rot_data["rotate_tokens"], 60_000)
                self.assertEqual(rot_data["auto_mode"], "foreground")

            # 6. `hcmd auto serve --immediate --json` reports daemon/spaces + 20% rotate telemetry,
            #    and refuses to wait with ROTATE_REQUIRED once hard ceiling is reached.
            sock7 = tmp_path / "herdr7.sock"
            with MockHerdrServer(
                sock7,
                snapshot,
                read_texts={
                    (
                        "w4:p1",
                        "visible",
                    ): "Orchestrator (Neon) │ ~/repo │ ctx ██░░░░░░░░ 22% 220k/1.0M"
                },
            ):
                serve_res = run_cli(
                    [
                        "--socket",
                        str(sock7),
                        "auto",
                        "serve",
                        "--immediate",
                        "--cursor",
                        "fg-serve",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(serve_res.returncode, 0, serve_res.stderr)
                serve_data = json.loads(serve_res.stdout)["data"]
                self.assertEqual(serve_data["reason"], "immediate")
                self.assertTrue(serve_data["self_context"]["should_rotate"])
                self.assertEqual(serve_data["self_context"]["rotate_ctx"], 20)

                # Add a decision after watermark advance; next `--immediate` lists it as new.
                add_dec = run_cli(
                    [
                        "auto",
                        "decision",
                        "add",
                        "Approve PR #999?",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(add_dec.returncode, 0, add_dec.stderr)

                serve_next = run_cli(
                    [
                        "--socket",
                        str(sock7),
                        "auto",
                        "serve",
                        "--immediate",
                        "--cursor",
                        "fg-serve",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(serve_next.returncode, 0, serve_next.stderr)
                next_data = json.loads(serve_next.stdout)["data"]
                self.assertEqual(len(next_data["new_decisions"]), 1)
                self.assertEqual(next_data["new_decisions"][0]["summary"], "Approve PR #999?")

            sock8 = tmp_path / "herdr8.sock"
            with MockHerdrServer(
                sock8,
                snapshot,
                read_texts={
                    (
                        "w4:p1",
                        "visible",
                    ): "Orchestrator (Neon) │ ~/repo │ ctx ████░░░░░░ 38% 180k/1.0M"
                },
            ):
                hard_serve = run_cli(
                    [
                        "--socket",
                        str(sock8),
                        "auto",
                        "serve",
                        "--rotate-ctx",
                        "20",
                        "--rotate-hard-ctx",
                        "35",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(hard_serve.returncode, 1)
                hard_err = json.loads(hard_serve.stderr.strip().splitlines()[-1])
                self.assertEqual(hard_err["error"]["code"], "ROTATE_REQUIRED")

    def test_web_ui_links_and_focus_jump_back_workflow(self) -> None:
        snapshot = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        # Mark w6:p2 as blocked so second `--since-last` produces a `still_blocked` item too.
        for p in snapshot["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "blocked"
        for a in snapshot["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "blocked"
        for t in snapshot["tabs"]:
            if t["tab_id"] == "w6:t2":
                t["agent_status"] = "blocked"
        for w in snapshot["workspaces"]:
            if w["workspace_id"] == "w6":
                w["agent_status"] = "blocked"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            sock = tmp_path / "herdr.sock"
            state_dir = tmp_path / "state"
            cfg_path = tmp_path / "config.toml"
            cfg_path.write_text(
                '[web_ui]\nbase_url = "https://dev2.baboon-rudd.ts.net"\nview = "terminal"\n',
                encoding="utf-8",
            )
            base_env = {
                "HERDR_ENV": "1",
                "HERDR_SOCKET_PATH": str(sock),
                "HERDR_WORKSPACE_ID": "w4",
                "HERDR_TAB_ID": "w4:t1",
                "HERDR_PANE_ID": "w4:p1",
                "XDG_STATE_HOME": str(state_dir),
            }
            configured_env = {**base_env, "HCMD_CONFIG_PATH": str(cfg_path)}

            with MockHerdrServer(
                sock,
                snapshot,
                read_texts={
                    ("w6:p2", "detection"): "Allow running tests? [y/n]",
                    ("w1:p4", "recent_unwrapped"): "Approve PR merge?",
                    ("w1:p1", "recent_unwrapped"): "All tests passed.",
                    ("w6:p2", "recent_unwrapped"): "Waiting for approval.",
                },
            ) as srv:
                # 1. Without [web_ui], digest omits `web_url`.
                no_cfg = run_cli(["digest", "--compact", "--json"], env=base_env)
                self.assertEqual(no_cfg.returncode, 0, no_cfg.stderr)
                no_cfg_data = json.loads(no_cfg.stdout)["data"]
                self.assertNotIn("web_url", no_cfg_data["entries"][0])

                # 2. With [web_ui], status emits `web_url` in JSON and --plain --fields.
                st_json = run_cli(["status", "--workers-only", "--json"], env=configured_env)
                self.assertEqual(st_json.returncode, 0, st_json.stderr)
                st_rows = json.loads(st_json.stdout)["data"]["workspaces"]
                w1_row = next(r for r in st_rows if r["workspace_id"] == "w1")
                self.assertEqual(
                    w1_row["web_url"],
                    "https://dev2.baboon-rudd.ts.net/?ws=w1-api-server&pane=w1%3Ap1&view=terminal",
                )
                st_plain = run_cli(
                    ["status", "--workers-only", "--plain", "--fields", "workspace_id,web_url"],
                    env=configured_env,
                )
                self.assertEqual(st_plain.returncode, 0, st_plain.stderr)
                self.assertIn(
                    "w1\thttps://dev2.baboon-rudd.ts.net/?ws=w1-api-server&pane=w1%3Ap1&view=terminal",
                    st_plain.stdout,
                )

                # 3. `digest --since-last --compact --json` emits `web_url` on entries, peeks,
                #    and caches numbered jump targets; second call puts `w6` in `still_blocked`.
                dg1 = run_cli(["digest", "--since-last", "--compact", "--json"], env=configured_env)
                self.assertEqual(dg1.returncode, 0, dg1.stderr)
                dg1_data = json.loads(dg1.stdout)["data"]
                self.assertTrue(dg1_data["entries"])
                for entry in dg1_data["entries"]:
                    self.assertIn("web_url", entry)
                    for peek in entry["peeks"]:
                        self.assertIn("web_url", peek)
                        self.assertTrue(
                            peek["web_url"].startswith("https://dev2.baboon-rudd.ts.net/?ws=")
                        )

                dg2 = run_cli(["digest", "--since-last", "--compact", "--json"], env=configured_env)
                self.assertEqual(dg2.returncode, 0, dg2.stderr)
                dg2_data = json.loads(dg2.stdout)["data"]
                self.assertFalse(dg2_data["changed"])
                self.assertTrue(dg2_data["still_blocked"])
                sb0 = dg2_data["still_blocked"][0]
                self.assertIn("pane_id", sb0)
                self.assertTrue(sb0["web_url"].startswith("https://dev2.baboon-rudd.ts.net/?ws="))

                # 4. `jump --list --json` shows cached targets; `--dry-run` skips pane.focus.
                jlist = run_cli(["jump", "--list", "--json"], env=configured_env)
                self.assertEqual(jlist.returncode, 0, jlist.stderr)
                jdata = json.loads(jlist.stdout)["data"]
                self.assertEqual(jdata["source"], "recent_digest")
                self.assertGreaterEqual(jdata["count"], 1)
                first_pane = jdata["targets"][0]["pane_id"]

                dry_res = run_cli(["focus", "1", "--dry-run", "--json"], env=configured_env)
                self.assertEqual(dry_res.returncode, 0, dry_res.stderr)
                self.assertEqual(srv.focused_panes, [])
                self.assertTrue(json.loads(dry_res.stdout)["data"]["dry_run"])

                # 5. `focus 1 --json` invokes `pane.focus` and records `previous_pane_id = w4:p1`.
                f1 = run_cli(["focus", "1", "--json"], env=configured_env)
                self.assertEqual(f1.returncode, 0, f1.stderr)
                f1_data = json.loads(f1.stdout)["data"]
                self.assertEqual(f1_data["pane_id"], first_pane)
                self.assertEqual(f1_data["previous_pane_id"], "w4:p1")
                self.assertEqual(f1_data["resolved_from"], "jump_index")
                self.assertEqual(srv.focused_panes[-1], first_pane)

                # 6. `jump --back --json` returns to `w4:p1`.
                back_env = {**configured_env, "HERDR_PANE_ID": first_pane}
                b1 = run_cli(["jump", "--back", "--json"], env=back_env)
                self.assertEqual(b1.returncode, 0, b1.stderr)
                b1_data = json.loads(b1.stdout)["data"]
                self.assertEqual(b1_data["pane_id"], "w4:p1")
                self.assertEqual(b1_data["resolved_from"], "previous_pane")
                self.assertEqual(srv.focused_panes[-1], "w4:p1")

                # 7. `focus <pane_id>` and `focus <label> --tab <tab>` resolve directly.
                f_pane = run_cli(["focus", "w1:p4", "--json"], env=configured_env)
                self.assertEqual(f_pane.returncode, 0, f_pane.stderr)
                self.assertEqual(json.loads(f_pane.stdout)["data"]["resolved_from"], "pane_id")
                self.assertEqual(srv.focused_panes[-1], "w1:p4")

                f_tab = run_cli(
                    ["focus", "api-server", "--tab", "t2", "--json"],
                    env=configured_env,
                )
                self.assertEqual(f_tab.returncode, 0, f_tab.stderr)
                self.assertEqual(json.loads(f_tab.stdout)["data"]["pane_id"], "w1:p2")

                # 8. `jump --popup` without a TTY fails cleanly with NOT_A_TTY (exit 2).
                non_tty = run_cli(["jump", "--popup", "--json"], env=configured_env)
                self.assertEqual(non_tty.returncode, 2)
                err_payload = json.loads(non_tty.stderr.strip().splitlines()[-1])
                self.assertEqual(err_payload["error"]["code"], "NOT_A_TTY")

    def test_peek_transcript_and_scrolled_fallback_via_socket(self) -> None:
        snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
        scrolled_viewport = (
            "Old scrolled viewport\n"
            "↓ 54 lines · 2 turns\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            home_dir = Path(tmpdir) / "home"
            logs_dir = (
                home_dir
                / ".gemini"
                / "antigravity-cli"
                / "brain"
                / "sess-demo-1"
                / ".system_generated"
                / "logs"
            )
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "USER_INPUT", "content": "status?"})
                + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "Latest hidden answer"})
                + "\n",
                encoding="utf-8",
            )
            sock_path = Path(tmpdir) / "herdr.sock"
            with MockHerdrServer(
                sock_path,
                snapshot,
                read_texts={("w1:p1", "recent_unwrapped"): scrolled_viewport},
            ):
                env = {"HOME": str(home_dir), "HERDR_WORKSPACE_ID": "w4"}
                fb_proc = run_cli(
                    ["--socket", str(sock_path), "peek", "w1", "--json"],
                    env=env,
                )
                self.assertEqual(fb_proc.returncode, 0, fb_proc.stderr)
                fb_data = json.loads(fb_proc.stdout)["data"]
                self.assertEqual(fb_data["text"], "Latest hidden answer")
                self.assertEqual(fb_data["effective_source"], "agy-transcript-fallback")
                self.assertEqual(fb_data["scrolled_hint"], "↓ 54 lines · 2 turns")

                tr_proc = run_cli(
                    [
                        "--socket",
                        str(sock_path),
                        "peek",
                        "w1",
                        "--source",
                        "transcript",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(tr_proc.returncode, 0, tr_proc.stderr)
                tr_data = json.loads(tr_proc.stdout)["data"]
                self.assertEqual(tr_data["text"], "Latest hidden answer")
                self.assertEqual(tr_data["source"], "transcript")
                self.assertEqual(tr_data["effective_source"], "agy-transcript")

    def test_scroll_bottom_flag_accepted_on_peek_tab_peek_and_pane_peek(self) -> None:
        from herdr_commander.cli import build_parser

        parser = build_parser()
        for argv in (
            ["peek", "w1", "--scroll-bottom"],
            ["tab", "peek", "t1", "--scroll-bottom"],
            ["pane", "peek", "p1", "--scroll-bottom"],
        ):
            ns = parser.parse_args(argv)
            self.assertTrue(ns.scroll_bottom)


if __name__ == "__main__":
    unittest.main()
