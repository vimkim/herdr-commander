from __future__ import annotations

import http.cookiejar
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from herdr_commander.auto_daemon import process_pending_operator_commands
from herdr_commander.auto_store import AutoStore
from herdr_commander.models import CliError, PrimaryPane, SpaceSnapshot, SubTabRollup
from herdr_commander.web_auth import (
    ensure_web_token,
    is_request_authorized,
    sign_auth_cookie,
    verify_token,
)
from herdr_commander.web_openapi import PUBLIC_API_ROUTES, build_openapi_spec
from herdr_commander.web_server import ARCHIFY_THEME_DEFAULT, ARCHIFY_THEME_LIGHT, make_handler
from herdr_commander.web_snapshot import (
    load_web_audit,
    load_web_commands,
    load_web_decisions,
    load_web_events,
    load_web_spaces,
    load_web_status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_ASSETS = REPO_ROOT / "src" / "herdr_commander" / "web_assets"
DOCS_HTML = REPO_ROOT / "docs" / "architecture.html"


def _seed_store(db_path: Path) -> None:
    store = AutoStore(db_path)
    store.ensure_schema()
    store.update_config(
        enabled=True,
        auto_decide_enabled=True,
        decide_interval_seconds=600,
        decide_model="gemini-4-hydrogen-medium",
        user_cooldown_seconds=300,
        max_consecutive_auto_accept=5,
        notify_enabled=True,
        now=1000.0,
    )
    empty_rollup = SubTabRollup(
        extra_tab_count=0,
        extra_pane_count=0,
        status_counts={},
        any_blocked=False,
        any_working=False,
    )
    spaces = [
        SpaceSnapshot(
            workspace_id="w10",
            label="CBRD-100-pr-100",
            number=1,
            focused=False,
            is_self=False,
            deleted_hint=False,
            primary_tab_id="t1",
            primary_tab_label="main",
            primary_pane=None,
            sub_tabs=empty_rollup,
            attention="working",
            tabs=(),
        ),
        SpaceSnapshot(
            workspace_id="w20",
            label="CBRD-200-pr-200",
            number=2,
            focused=False,
            is_self=False,
            deleted_hint=False,
            primary_tab_id="t2",
            primary_tab_label="main",
            primary_pane=None,
            sub_tabs=empty_rollup,
            attention="blocked",
            tabs=(),
        ),
    ]
    store.sync_live_spaces(spaces, now=1010.0)
    store.set_space_paused("w20", paused=True, reason="auto_escalate:escalate_human", now=1015.0)
    store.add_decision(
        summary="Decision item",
        category="decision",
        workspace_id="w10",
        label="CBRD-100-pr-100",
        pr_number="100",
        recommendation="Accept option A",
        detail="Full context here",
        now=1020.0,
    )
    store.add_decision(
        summary="Approval item",
        category="approval",
        workspace_id="w10",
        label="CBRD-100-pr-100",
        pr_number="100",
        now=1021.0,
    )
    store.add_decision(
        summary="Blocked item",
        category="blocked",
        workspace_id="w20",
        label="CBRD-200-pr-200",
        pr_number="200",
        now=1022.0,
    )
    store.add_decision(
        summary="Offline decision item",
        category="decision",
        workspace_id="w99",
        label="old-closed-space",
        now=1023.0,
    )
    store.record_audit_entry(
        {
            "workspace_id": "w20",
            "pr": "200",
            "action": "escalate_human",
            "reason": "needs user choice",
            "outcome": "escalated",
            "policy": "auto-decider-a",
        },
        now=1025.0,
    )
    store.record_activity_event(
        event_type="attention_changed",
        summary="w20: working -> blocked",
        workspace_id="w20",
        label="CBRD-200-pr-200",
        attention="blocked",
        prev_attention="working",
        now=1026.0,
    )


class WebSnapshotTests(unittest.TestCase):
    def test_missing_db_returns_off_without_creating_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "missing" / "auto.db"
            lock_path = Path(tmp) / "missing" / "auto-daemon.lock"
            snap = load_web_status(db_path, lock_path, env={})
            self.assertFalse(db_path.exists())
            self.assertFalse(snap["db_exists"])
            self.assertEqual(snap["effective_mode"], "off")
            self.assertEqual(snap["decisions"], [])
            self.assertEqual(snap["spaces"], [])
            self.assertEqual(snap["summary"]["open_decisions"], 0)

    def test_populated_db_returns_ordered_decisions_spaces_audit_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            lock_path = Path(tmp) / "auto-daemon.lock"
            _seed_store(db_path)

            snap = load_web_status(db_path, lock_path, env={})
            self.assertTrue(snap["db_exists"])
            self.assertEqual(snap["effective_mode"], "configured_daemon_stopped")
            self.assertEqual(snap["summary"]["live_spaces"], 2)
            self.assertEqual(snap["summary"]["paused_spaces"], 1)
            self.assertEqual(snap["summary"]["open_decisions"], 5)
            self.assertEqual(snap["summary"]["open_decisions_live"], 4)
            self.assertEqual(snap["summary"]["open_decisions_offline"], 1)
            self.assertEqual(
                [d["category"] for d in snap["decisions"]],
                ["blocked", "blocked", "approval", "decision"],
            )
            self.assertTrue(all(d["live"] for d in snap["decisions"]))
            snap_all = load_web_status(db_path, lock_path, env={}, decision_scope="all")
            self.assertEqual(len(snap_all["decisions"]), 5)
            offline_items = [d for d in snap_all["decisions"] if d["workspace_id"] == "w99"]
            self.assertEqual(len(offline_items), 1)
            self.assertFalse(offline_items[0]["live"])
            self.assertEqual(snap["recent_audit"][0]["action"], "escalate_human")
            self.assertEqual(snap["recent_events"][0]["event_type"], "attention_changed")

            filtered_dec = load_web_decisions(db_path, category="approval", workspace_id="w10")
            self.assertEqual(len(filtered_dec["decisions"]), 1)
            self.assertEqual(filtered_dec["decisions"][0]["summary"], "Approval item")

            spaces_res = load_web_spaces(db_path, scope="live")
            self.assertEqual(len(spaces_res["spaces"]), 2)
            audit_res = load_web_audit(db_path, workspace_id="w20", action="escalate_human")
            self.assertEqual(len(audit_res["audit"]), 1)
            events_res = load_web_events(db_path, workspace_id="w20")
            self.assertGreaterEqual(len(events_res["events"]), 1)

    def test_triage_snapshot_last_check_and_decision_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            lock_path = Path(tmp) / "auto-daemon.lock"
            _seed_store(db_path)
            store = AutoStore(db_path)
            self.assertTrue(
                store.record_space_triage(
                    workspace_id="w10",
                    section="default",
                    summary="CI 대기",
                    recommendation="CI 통과 후 PR 머지 결정",
                    source="auto",
                    now=1030.0,
                )
            )
            self.assertFalse(
                store.record_space_triage(
                    workspace_id="w404", section="wait", summary="x", source="check"
                )
            )
            store.set_last_check_meta(
                1040.0, overview="2개 진행", section_counts={"decision": 1}, status="brief"
            )

            snap = load_web_status(db_path, lock_path, env={})
            w10 = next(sp for sp in snap["spaces"] if sp["workspace_id"] == "w10")
            self.assertEqual(
                w10["triage"],
                {
                    "section": "default",
                    "summary": "CI 대기",
                    "recommendation": "CI 통과 후 PR 머지 결정",
                    "reply_prompt": None,
                    "source": "auto",
                    "at": 1030.0,
                },
            )
            w20 = next(sp for sp in snap["spaces"] if sp["workspace_id"] == "w20")
            self.assertIsNone(w20["triage"])
            self.assertEqual(snap["summary"]["triage_live"]["default"], 1)
            self.assertEqual(snap["last_check"]["overview"], "2개 진행")
            self.assertEqual(snap["last_check"]["sections"], {"decision": 1})
            self.assertEqual({d["origin"] for d in snap["decisions"]}, {"manual", "blocked"})

            empty = load_web_status(Path(tmp) / "none.db", lock_path, env={})
            self.assertIsNone(empty["last_check"])
            self.assertEqual(empty["summary"]["triage_live"]["decision"], 0)

    def test_index_html_renders_space_brief(self) -> None:
        html = (WEB_ASSETS / "index.html").read_text(encoding="utf-8")
        for marker in (
            'id="brief-list"',
            "function renderBrief",
            "data-brief-filter",
            "last_check",
        ):
            self.assertIn(marker, html)


class WebServerTests(unittest.TestCase):
    def test_server_routes_openapi_scalar_and_archify_theme(self) -> None:
        self.assertTrue(
            DOCS_HTML.is_file(),
            "docs/architecture.html must exist; run 'just docs'",
        )
        self.assertIn(
            ARCHIFY_THEME_DEFAULT,
            DOCS_HTML.read_text(encoding="utf-8"),
            "docs/architecture.html must keep default theme line for light_by_default()",
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            lock_path = Path(tmp) / "auto-daemon.lock"
            token_path = Path(tmp) / "web-token"
            token, _ = ensure_web_token(token_path)
            _seed_store(db_path)

            handler = make_handler(
                db_path=db_path,
                lock_path=lock_path,
                architecture_path=DOCS_HTML,
                index_html=(WEB_ASSETS / "index.html").read_text(encoding="utf-8"),
                api_docs_html=(WEB_ASSETS / "api-docs.html").read_text(encoding="utf-8"),
                token_path=token_path,
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/") as resp:
                    self.assertEqual(resp.status, 200)
                    root_html = resp.read().decode("utf-8")
                self.assertIn('localStorage.getItem("hcmd-auto-web-theme")', root_html)
                self.assertNotIn("prefers-color-scheme", root_html)
                self.assertIn("#282c34", root_html)
                self.assertIn("#56b6c2", root_html)
                self.assertNotIn("cfg.decide_model", root_html)
                for marker in (
                    'id="nav-inbox"',
                    'id="nav-spaces"',
                    'id="nav-system"',
                    'id="panel-inbox"',
                    'id="panel-spaces"',
                    'id="panel-system"',
                ):
                    self.assertIn(marker, root_html)
                self.assertIn('href="/architecture"', root_html)
                self.assertIn('href="/api-docs"', root_html)

                with urllib.request.urlopen(base + "/healthz") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read().decode("utf-8"), "ok\n")

                api_routes = (
                    "/api/status",
                    "/api/decisions",
                    "/api/spaces",
                    "/api/audit",
                    "/api/events",
                )
                for route in api_routes:
                    with urllib.request.urlopen(base + route) as resp:
                        self.assertEqual(resp.status, 200)
                        payload = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(payload["db_exists"])

                with urllib.request.urlopen(base + "/openapi.json") as resp:
                    self.assertEqual(resp.status, 200)
                    spec = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(spec["openapi"], "3.1.0")
                self.assertTrue(spec["servers"][0]["url"].startswith("http://"))
                proto_req = urllib.request.Request(
                    base + "/openapi.json",
                    headers={"X-Forwarded-Proto": "https"},
                )
                with urllib.request.urlopen(proto_req) as resp:
                    self.assertEqual(resp.status, 200)
                    proto_spec = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(proto_spec["servers"][0]["url"].startswith("https://"))
                for route in PUBLIC_API_ROUTES:
                    self.assertIn(route, spec["paths"])
                self.assertEqual(set(build_openapi_spec()["paths"].keys()), set(PUBLIC_API_ROUTES))

                for docs_route in ("/api-docs", "/api-docs.html"):
                    with urllib.request.urlopen(base + docs_route) as resp:
                        self.assertEqual(resp.status, 200)
                        docs_html = resp.read().decode("utf-8")
                    self.assertIn("@scalar/api-reference@1.87.0", docs_html)
                    self.assertIn("/openapi.json", docs_html)
                    self.assertNotIn("prefers-color-scheme", docs_html)
                    self.assertIn("#282c34", docs_html)
                    self.assertIn("#56b6c2", docs_html)

                with urllib.request.urlopen(base + "/architecture") as resp:
                    self.assertEqual(resp.status, 200)
                    arch_html = resp.read().decode("utf-8")
                self.assertIn(ARCHIFY_THEME_LIGHT, arch_html)
                self.assertNotIn(ARCHIFY_THEME_DEFAULT, arch_html)

                with urllib.request.urlopen(base + "/api/decisions?scope=live") as resp:
                    dec_live = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(dec_live["decisions"]), 4)
                with urllib.request.urlopen(base + "/api/decisions?scope=all") as resp:
                    dec_all = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(dec_all["decisions"]), 5)
                dec_with_rec_id = next(
                    d["id"] for d in dec_all["decisions"] if d["summary"] == "Decision item"
                )
                dec_offline_id = next(
                    d["id"] for d in dec_all["decisions"] if d["summary"] == "Offline decision item"
                )

                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(base + "/api/status?decision_scope=invalid")
                self.assertEqual(ctx_400.exception.code, 400)
                ctx_400.exception.close()

                with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                    urllib.request.urlopen(base + "/does-not-exist")
                self.assertEqual(ctx_404.exception.code, 404)
                ctx_404.exception.close()

                req_post = urllib.request.Request(base + "/", data=b"{}", method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx_405:
                    urllib.request.urlopen(req_post)
                self.assertEqual(ctx_405.exception.code, 405)
                ctx_405.exception.close()

                # Auth status & unauthenticated POST -> 401
                with urllib.request.urlopen(base + "/api/auth/status") as resp:
                    auth_st = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(auth_st["authenticated"])
                self.assertTrue(auth_st["token_configured"])

                unauth_req = urllib.request.Request(
                    base + "/api/decisions/1/act",
                    data=json.dumps({"action": "accept_recommended"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_401:
                    urllib.request.urlopen(unauth_req)
                self.assertEqual(ctx_401.exception.code, 401)
                ctx_401.exception.close()

                # Login cookie flow + queue + cancel + logout
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

                bad_login = urllib.request.Request(
                    base + "/api/auth/login",
                    data=json.dumps({"token": "wrong-token"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad_login:
                    opener.open(bad_login)
                self.assertEqual(ctx_bad_login.exception.code, 401)
                ctx_bad_login.exception.close()

                good_login = urllib.request.Request(
                    base + "/api/auth/login",
                    data=json.dumps({"token": token}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(good_login) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["authenticated"])

                with opener.open(base + "/api/auth/status") as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["authenticated"])

                # Enqueue accept_recommended on Decision with recommendation (w10, live)
                act_req = urllib.request.Request(
                    base + f"/api/decisions/{dec_with_rec_id}/act",
                    data=json.dumps({"action": "accept_recommended"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(act_req) as resp:
                    self.assertEqual(resp.status, 202)
                    act_payload = json.loads(resp.read().decode("utf-8"))
                cmd_id = act_payload["command"]["id"]
                self.assertEqual(act_payload["command"]["status"], "pending")

                # Duplicate pending command -> 409
                dup_req = urllib.request.Request(
                    base + f"/api/decisions/{dec_with_rec_id}/act",
                    data=json.dumps({"action": "accept_recommended"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_dup:
                    opener.open(dup_req)
                self.assertEqual(ctx_dup.exception.code, 409)
                ctx_dup.exception.close()

                with urllib.request.urlopen(base + "/api/commands?status=pending") as resp:
                    cmds_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(cmds_res["commands"]), 1)

                # Cancel via Bearer token
                cancel_req = urllib.request.Request(
                    base + f"/api/commands/{cmd_id}/cancel",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(cancel_req) as resp:
                    self.assertEqual(resp.status, 200)
                    cancelled = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(cancelled["command"]["status"], "cancelled")

                # Second cancel -> 409
                with self.assertRaises(urllib.error.HTTPError) as ctx_cancel2:
                    urllib.request.urlopen(cancel_req)
                self.assertEqual(ctx_cancel2.exception.code, 409)
                ctx_cancel2.exception.close()

                # Offline decision (w99): custom_reply -> 409, resolve_only -> 202
                offline_send = urllib.request.Request(
                    base + f"/api/decisions/{dec_offline_id}/act",
                    data=json.dumps({"action": "custom_reply", "message": "hi"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_off:
                    opener.open(offline_send)
                self.assertEqual(ctx_off.exception.code, 409)
                ctx_off.exception.close()

                offline_resolve = urllib.request.Request(
                    base + f"/api/decisions/{dec_offline_id}/act",
                    data=json.dumps({"action": "resolve_only"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(offline_resolve) as resp:
                    self.assertEqual(resp.status, 202)

                # Logout clears cookie
                logout_req = urllib.request.Request(
                    base + "/api/auth/logout", data=b"{}", method="POST"
                )
                with opener.open(logout_req) as resp:
                    self.assertEqual(resp.status, 200)
                with opener.open(base + "/api/auth/status") as resp:
                    self.assertFalse(json.loads(resp.read().decode("utf-8"))["authenticated"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


class _FakeQueueClient:
    def __init__(self, snap_payload: dict[str, object], detections: dict[str, str] | None = None):
        self._snap = snap_payload
        self._detections = detections or {}

    def snapshot(self) -> dict[str, object]:
        return self._snap

    def read_detection(self, pane_id: str) -> str:
        return self._detections.get(pane_id, "")


class WebAuthAndQueueTests(unittest.TestCase):
    def test_token_auth_permissions_and_signing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "cfg" / "web-token"
            token, created = ensure_web_token(tpath)
            self.assertTrue(created)
            mode = stat.S_IMODE(os.stat(tpath).st_mode)
            self.assertEqual(mode, 0o600)
            token2, created2 = ensure_web_token(tpath)
            self.assertFalse(created2)
            self.assertEqual(token, token2)
            self.assertTrue(verify_token(token, token2))
            self.assertFalse(verify_token("nope", token))
            self.assertTrue(is_request_authorized({"Authorization": f"Bearer {token}"}, token))
            sig = sign_auth_cookie(token)
            self.assertTrue(is_request_authorized({"Cookie": f"hcmd_web_auth={sig}"}, token))
            self.assertFalse(is_request_authorized({"Cookie": "hcmd_web_auth=bad"}, token))

    def test_snapshot_excludes_commander_and_marks_label_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            store = AutoStore(db_path)
            store.ensure_schema()
            store.set_commander_identity("w_cmd", "/tmp/cmd")
            empty_rollup = SubTabRollup(
                extra_tab_count=0,
                extra_pane_count=0,
                status_counts={},
                any_blocked=False,
                any_working=False,
            )
            store.sync_live_spaces(
                [
                    SpaceSnapshot(
                        workspace_id="w_cmd",
                        label="herdr-commander",
                        number=1,
                        focused=True,
                        is_self=True,
                        deleted_hint=False,
                        primary_tab_id="t1",
                        primary_tab_label="main",
                        primary_pane=None,
                        sub_tabs=empty_rollup,
                        attention="idle",
                        tabs=(),
                    ),
                    SpaceSnapshot(
                        workspace_id="w10",
                        label="new-task",
                        number=2,
                        focused=False,
                        is_self=False,
                        deleted_hint=False,
                        primary_tab_id="t2",
                        primary_tab_label="main",
                        primary_pane=None,
                        sub_tabs=empty_rollup,
                        attention="idle",
                        tabs=(),
                    ),
                ],
                now=100.0,
            )
            store.add_decision(
                summary="Commander decision should be hidden from live worker view",
                workspace_id="w_cmd",
                label="herdr-commander",
                now=101.0,
            )
            store.add_decision(
                summary="Old task decision on w10",
                workspace_id="w10",
                label="old-task",
                recommendation="Run old option",
                now=102.0,
            )

            snap = load_web_status(db_path, env={})
            self.assertEqual([s["workspace_id"] for s in snap["spaces"]], ["w10"])
            self.assertEqual(snap["summary"]["live_spaces"], 1)
            self.assertEqual(len(snap["decisions"]), 1)
            dec = snap["decisions"][0]
            self.assertTrue(dec["label_mismatch"])
            self.assertEqual(dec["current_label"], "new-task")
            self.assertFalse(dec["can_dispatch"])
            self.assertEqual(snap["summary"]["open_decisions_stale"], 1)
            self.assertEqual(snap["summary"]["open_decisions_actionable"], 0)

    def test_daemon_processes_accept_custom_resolve_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            store = AutoStore(db_path)
            store.ensure_schema()
            store.set_commander_identity("w_cmd", "/tmp/cmd")
            empty_rollup = SubTabRollup(
                extra_tab_count=0,
                extra_pane_count=0,
                status_counts={},
                any_blocked=False,
                any_working=False,
            )
            store.sync_live_spaces(
                [
                    SpaceSnapshot(
                        workspace_id="w10",
                        label="task-one",
                        number=2,
                        focused=False,
                        is_self=False,
                        deleted_hint=False,
                        primary_tab_id="t2",
                        primary_tab_label="main",
                        primary_pane=None,
                        sub_tabs=empty_rollup,
                        attention="idle",
                        tabs=(),
                    ),
                    SpaceSnapshot(
                        workspace_id="w20",
                        label="task-two-renamed",
                        number=3,
                        focused=False,
                        is_self=False,
                        deleted_hint=False,
                        primary_tab_id="t3",
                        primary_tab_label="main",
                        primary_pane=None,
                        sub_tabs=empty_rollup,
                        attention="idle",
                        tabs=(),
                    ),
                ],
                now=100.0,
            )
            store.set_space_paused(
                "w10", paused=True, reason="auto_escalate:escalate_human", now=105.0
            )
            dec_ok = store.add_decision(
                summary="Proceed with option A?",
                workspace_id="w10",
                label="task-one",
                recommendation="Run option A",
                now=110.0,
            )
            dec_stale = store.add_decision(
                summary="Old prompt",
                workspace_id="w20",
                label="task-two-old",
                recommendation="Do old thing",
                now=111.0,
            )
            dec_resolve = store.add_decision(
                summary="Already handled",
                workspace_id="w99",
                label="gone",
                now=112.0,
            )

            # Missing recommendation rejects accept_recommended before enqueueing resolve_only
            with self.assertRaises(CliError) as ctx_empty:
                store.enqueue_operator_command(
                    decision_id=dec_resolve.id, action="accept_recommended", now=121.5
                )
            self.assertEqual(ctx_empty.exception.code, "NO_RECOMMENDATION")

            cmd_ok = store.enqueue_operator_command(
                decision_id=dec_ok.id, action="accept_recommended", now=120.0
            )
            cmd_stale = store.enqueue_operator_command(
                decision_id=dec_stale.id, action="accept_recommended", now=121.0
            )
            cmd_res = store.enqueue_operator_command(
                decision_id=dec_resolve.id, action="resolve_only", now=122.0
            )

            raw_snap = {
                "workspaces": [
                    {
                        "workspace_id": "w_cmd",
                        "number": 1,
                        "label": "herdr-commander",
                        "focused": True,
                    },
                    {
                        "workspace_id": "w10",
                        "number": 2,
                        "label": "task-one",
                        "focused": False,
                    },
                    {
                        "workspace_id": "w20",
                        "number": 3,
                        "label": "task-two-renamed",
                        "focused": False,
                    },
                ],
                "tabs": [
                    {"tab_id": "t1", "workspace_id": "w_cmd", "label": "main", "number": 1},
                    {"tab_id": "t2", "workspace_id": "w10", "label": "main", "number": 1},
                    {"tab_id": "t3", "workspace_id": "w20", "label": "main", "number": 1},
                ],
                "panes": [
                    {"pane_id": "w_cmd:p1", "tab_id": "t1", "cwd": tmp},
                    {"pane_id": "w10:p1", "tab_id": "t2", "cwd": tmp},
                    {"pane_id": "w20:p1", "tab_id": "t3", "cwd": tmp},
                ],
                "agents": [
                    {"pane_id": "w_cmd:p1", "agent": "agy", "agent_status": "idle"},
                    {"pane_id": "w10:p1", "agent": "claude", "agent_status": "idle"},
                    {"pane_id": "w20:p1", "agent": "claude", "agent_status": "idle"},
                ],
                "layouts": [],
            }
            sent_prompts: list[tuple[str, str]] = []

            def _fake_prompt(pid: str, prompt: str, **_kw: object) -> dict[str, object]:
                sent_prompts.append((pid, prompt))
                return {"status": "working"}

            client = _FakeQueueClient(raw_snap)
            outcomes = process_pending_operator_commands(
                store,
                client,  # type: ignore[arg-type]
                prompt_fn=_fake_prompt,
                now=130.0,
            )
            by_id = {o["id"]: o for o in outcomes}
            self.assertEqual(by_id[cmd_res["id"]]["status"], "dispatched")
            self.assertEqual(by_id[cmd_ok["id"]]["status"], "dispatched")
            self.assertEqual(by_id[cmd_stale["id"]]["status"], "failed")
            self.assertIn("label_mismatch", by_id[cmd_stale["id"]]["error"])
            self.assertEqual(len(sent_prompts), 1)
            self.assertEqual(sent_prompts[0][0], "w10:p1")
            self.assertIn("Run option A", sent_prompts[0][1])

            # Test custom_reply deferral while agent is busy, then dispatch when idle
            dec_custom = store.add_decision(
                summary="Need custom instruction",
                workspace_id="w10",
                label="task-one",
                now=135.0,
            )
            cmd_custom = store.enqueue_operator_command(
                decision_id=dec_custom.id,
                action="custom_reply",
                message="Please run just check",
                now=136.0,
            )
            raw_snap["agents"][1]["agent_status"] = "working"
            defer_out = process_pending_operator_commands(
                store,
                _FakeQueueClient(raw_snap),  # type: ignore[arg-type]
                prompt_fn=_fake_prompt,
                now=140.0,
            )
            self.assertEqual(defer_out[0]["status"], "pending")
            self.assertIn("waiting:", defer_out[0]["error"])

            raw_snap["agents"][1]["agent_status"] = "idle"
            done_out = process_pending_operator_commands(
                store,
                _FakeQueueClient(raw_snap),  # type: ignore[arg-type]
                prompt_fn=_fake_prompt,
                now=145.0,
            )
            self.assertEqual(done_out[0]["id"], cmd_custom["id"])
            self.assertEqual(done_out[0]["status"], "dispatched")
            self.assertEqual(sent_prompts[1], ("w10:p1", "Please run just check"))

            binding_w10 = store.get_space_binding("w10") or store.resolve_space_binding("w10")
            self.assertFalse(binding_w10.paused)
            open_left = store.list_decisions(status="open")
            self.assertEqual([d.id for d in open_left], [dec_stale.id])
            cmds = load_web_commands(db_path)["commands"]
            self.assertEqual(len(cmds), 4)

    def test_snapshot_ai3_ignores_legacy_ay_model_and_emits_herdr_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "auto.db"
            cfg_path = tmp_path / "config.toml"
            cfg_path.write_text(
                '[llm]\ndecider_launcher = "ai3"\n\n'
                '[web_ui]\nbase_url = "https://dev2.example.ts.net"\nview = "terminal"\n',
                encoding="utf-8",
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HCMD_CONFIG_PATH": str(cfg_path),
            }
            store = AutoStore(db_path)
            store.ensure_schema()
            store.update_config(
                enabled=True,
                auto_decide_enabled=True,
                decide_model="gemini-4-hydrogen-medium",
                now=100.0,
            )
            empty_rollup = SubTabRollup(
                extra_tab_count=0,
                extra_pane_count=0,
                status_counts={},
                any_blocked=False,
                any_working=False,
            )
            store.sync_live_spaces(
                [
                    SpaceSnapshot(
                        workspace_id="w10",
                        label="CBRD-100",
                        number=1,
                        focused=False,
                        is_self=False,
                        deleted_hint=False,
                        primary_tab_id="t1",
                        primary_tab_label="main",
                        primary_pane=None,
                        sub_tabs=empty_rollup,
                        attention="done",
                        tabs=(),
                    ),
                ],
                now=110.0,
            )
            store.add_decision(
                summary="Need choice",
                workspace_id="w10",
                label="CBRD-100",
                recommendation="이 초안을 등록할까요?",
                detail="이 초안을 등록할까요?",
                now=120.0,
            )
            store.add_decision(
                summary="Has concrete option",
                workspace_id="w10",
                label="CBRD-100",
                recommendation="Option B 진행",
                detail="옵션을 골라주세요.",
                now=121.0,
            )
            snap = load_web_status(db_path, env=env)
            self.assertEqual(snap["decider_launcher"], "ai3")
            self.assertEqual(snap["decider_launcher_source"], "config")
            self.assertIsNone(snap["effective_decide_model"])
            self.assertEqual(snap["herdr_web_ui_base_url"], "https://dev2.example.ts.net")
            self.assertTrue(
                snap["spaces"][0]["herdr_url"].startswith("https://dev2.example.ts.net/")
            )
            by_sum = {d["summary"]: d for d in snap["decisions"]}
            self.assertFalse(by_sum["Need choice"]["has_actionable_recommendation"])
            self.assertTrue(by_sum["Has concrete option"]["has_actionable_recommendation"])
            self.assertFalse(by_sum["Has concrete option"]["space_working"])
            self.assertTrue(
                by_sum["Has concrete option"]["herdr_url"].startswith(
                    "https://dev2.example.ts.net/"
                )
            )

    def test_daemon_aborts_accept_recommended_when_working_or_already_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            store = AutoStore(db_path)
            store.ensure_schema()
            empty_rollup = SubTabRollup(
                extra_tab_count=0,
                extra_pane_count=0,
                status_counts={},
                any_blocked=False,
                any_working=False,
            )
            store.sync_live_spaces(
                [
                    SpaceSnapshot(
                        workspace_id="w10",
                        label="task-one",
                        number=1,
                        focused=False,
                        is_self=False,
                        deleted_hint=False,
                        primary_tab_id="t1",
                        primary_tab_label="main",
                        primary_pane=None,
                        sub_tabs=empty_rollup,
                        attention="idle",
                        tabs=(),
                    ),
                ],
                now=100.0,
            )
            dec_work = store.add_decision(
                summary="Approve step 2?",
                workspace_id="w10",
                label="task-one",
                recommendation="Run step 2",
                now=110.0,
            )
            dec_resolved = store.add_decision(
                summary="Will resolve before daemon runs",
                workspace_id="w10",
                label="task-one",
                recommendation="Run old step",
                now=111.0,
            )
            cmd_work = store.enqueue_operator_command(
                decision_id=dec_work.id, action="accept_recommended", now=120.0
            )
            cmd_res = store.enqueue_operator_command(
                decision_id=dec_resolved.id, action="accept_recommended", now=121.0
            )
            store.resolve_decisions(
                decision_id=dec_resolved.id, note="handled in terminal", now=122.0
            )

            raw_snap = {
                "workspaces": [
                    {"workspace_id": "w10", "number": 1, "label": "task-one", "focused": False}
                ],
                "tabs": [{"tab_id": "t1", "workspace_id": "w10", "label": "main", "number": 1}],
                "panes": [{"pane_id": "w10:p1", "tab_id": "t1", "cwd": tmp}],
                "agents": [{"pane_id": "w10:p1", "agent": "claude", "agent_status": "working"}],
                "layouts": [],
            }
            sent_prompts: list[tuple[str, str]] = []
            outcomes = process_pending_operator_commands(
                store,
                _FakeQueueClient(raw_snap),  # type: ignore[arg-type]
                prompt_fn=lambda pid, prompt, **_kw: sent_prompts.append((pid, prompt)) or {},
                now=130.0,
            )
            by_id = {o["id"]: o for o in outcomes}
            self.assertEqual(by_id[cmd_work["id"]]["status"], "failed")
            self.assertEqual(by_id[cmd_work["id"]]["error"], "aborted_space_working")
            self.assertEqual(by_id[cmd_res["id"]]["status"], "failed")
            self.assertEqual(by_id[cmd_res["id"]]["error"], "decision_not_open:resolved")
            self.assertEqual(sent_prompts, [])

    def test_snapshot_excludes_mismatched_shared_cwd_backlog_and_renders_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            store = AutoStore(db_path)
            store.ensure_schema()
            empty_rollup = SubTabRollup(
                extra_tab_count=0,
                extra_pane_count=0,
                status_counts={},
                any_blocked=False,
                any_working=False,
            )
            shared_dir = str(Path(tmp) / "my-cubrid")
            store.sync_live_spaces(
                [
                    SpaceSnapshot(
                        workspace_id="w10",
                        label="today-open-triage",
                        number=1,
                        focused=False,
                        is_self=False,
                        deleted_hint=False,
                        primary_tab_id="t1",
                        primary_tab_label="main",
                        primary_pane=PrimaryPane(
                            pane_id="w10:p1",
                            cwd=shared_dir,
                            foreground_cwd=shared_dir,
                            cwd_exists=True,
                            agent_kind="claude",
                            agent_name="claude",
                            raw_status="idle",
                            effective_status="idle",
                            interactive_ready=True,
                            session_id=None,
                            revision=1,
                        ),
                        sub_tabs=empty_rollup,
                        attention="idle",
                        tabs=(),
                    ),
                ],
                now=100.0,
            )
            live_bkey = store.get_space_binding_by_ws("w10").binding_key  # type: ignore[union-attr]
            # Legacy mismatched-label decision sharing binding_key without live workspace_id
            store.add_decision(
                summary="Backlog order question",
                label="OOS-backlog",
                cwd=shared_dir,
                binding_key=live_bkey,
                now=110.0,
            )
            # In-place renamed decision on live workspace_id keeps label_mismatch=True
            store.add_decision(
                summary="Renamed in-place question",
                workspace_id="w10",
                label="old-task",
                now=111.0,
            )

            snap_live = load_web_status(db_path, env={}, decision_scope="live")
            self.assertEqual(
                [d["summary"] for d in snap_live["decisions"]],
                ["Renamed in-place question"],
            )
            self.assertEqual(snap_live["summary"]["open_decisions"], 2)
            self.assertEqual(snap_live["summary"]["open_decisions_live"], 1)
            self.assertEqual(snap_live["summary"]["open_decisions_stale"], 1)
            self.assertEqual(snap_live["summary"]["open_decisions_offline"], 1)

            snap_all = load_web_status(db_path, env={}, decision_scope="all")
            by_sum = {d["summary"]: d for d in snap_all["decisions"]}
            self.assertFalse(by_sum["Backlog order question"]["live"])
            self.assertIsNone(by_sum["Backlog order question"]["workspace_id"])
            self.assertTrue(by_sum["Renamed in-place question"]["live"])
            self.assertTrue(by_sum["Renamed in-place question"]["label_mismatch"])

            index_html = (WEB_ASSETS / "index.html").read_text(encoding="utf-8")
            self.assertIn("Space 없음", index_html)
            self.assertIn("연결된 Space가 없는 결정입니다.", index_html)

    def test_web_ui_preserves_reply_drafts_and_defers_poll_rerender(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is required to execute index.html script behavior test")

        index_html = (WEB_ASSETS / "index.html").read_text(encoding="utf-8")
        scripts = re.findall(r"<script>([\s\S]*?)</script>", index_html)
        self.assertGreaterEqual(len(scripts), 2)
        app_script = scripts[-1]

        harness = r"""
const assert = require("node:assert/strict");
const origSetTimeout = globalThis.setTimeout;
const origClearTimeout = globalThis.clearTimeout;

function toCamel(name) {
  return name.replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

class FakeElement {
  constructor(tagName, id = null) {
    this.tagName = tagName.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.dataset = {};
    this.listeners = {};
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.textContent = "";
    this._classes = new Set();
    this.replaceCount = 0;
    this.classList = {
      add: (...cls) => cls.forEach((c) => this._classes.add(c)),
      remove: (...cls) => cls.forEach((c) => this._classes.delete(c)),
      contains: (c) => this._classes.has(c),
    };
  }
  get className() {
    return Array.from(this._classes).join(" ");
  }
  set className(val) {
    this._classes = new Set(String(val || "").split(/\s+/).filter(Boolean));
  }
  setAttribute(k, v) {
    const str = String(v);
    this.attrs[k] = str;
    if (k === "value") this.value = str;
    if (k === "disabled") this.disabled = true;
    if (k === "hidden") this.hidden = true;
    if (k.startsWith("data-")) {
      this.dataset[toCamel(k.slice(5))] = str;
    }
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  }
  appendChild(child) {
    if (typeof child === "string") child = new FakeTextNode(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  replaceChildren(...nodes) {
    this.replaceCount += 1;
    for (const c of this.children) {
      if (c && typeof c === "object") c.parentNode = null;
    }
    this.children = [];
    for (const n of nodes) this.appendChild(n);
  }
  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  focus() {
    document.activeElement = this;
  }
  blur() {
    if (document.activeElement === this) {
      document.activeElement = document.body;
    }
  }
  closest() {
    return null;
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatchEvent(ev) {
    const event = {
      preventDefault: () => {},
      target: this,
      ...ev,
    };
    for (const fn of this.listeners[event.type] || []) {
      fn(event);
    }
  }
}

class FakeTextNode {
  constructor(text) {
    this.nodeType = 3;
    this.textContent = String(text);
    this.parentNode = null;
  }
}

function findAll(root, pred, out = []) {
  for (const child of root.children || []) {
    if (child instanceof FakeElement) {
      if (pred(child)) out.push(child);
      findAll(child, pred, out);
    }
  }
  return out;
}

const elementIds = [
  "subtitle", "error-banner", "filter", "auth-toggle-btn", "auth-panel",
  "auth-form", "auth-token-input", "auth-close-btn", "auth-error", "refresh-btn",
  "theme", "health-strip", "badge-inbox", "badge-spaces", "panel-inbox",
  "panel-spaces", "panel-system", "diag-daemon", "diag-config", "decisions-list",
  "decisions-more", "decisions-count", "spaces-body", "spaces-count", "prs-body",
  "prs-count", "logs-body", "logs-count", "footer-status", "brief-list", "brief-count",
  "brief-meta",
];
const elementsById = new Map(elementIds.map((id) => [id, new FakeElement("div", id)]));
const docListeners = {};
const winListeners = {};

globalThis.document = {
  documentElement: new FakeElement("html"),
  body: new FakeElement("body"),
  activeElement: null,
  getElementById: (id) => elementsById.get(id) || null,
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => new FakeTextNode(text),
  querySelectorAll: () => [],
  addEventListener: (type, fn) => {
    if (!docListeners[type]) docListeners[type] = [];
    docListeners[type].push(fn);
  },
  dispatchEvent: (ev) => {
    for (const fn of docListeners[ev.type] || []) fn(ev);
  },
};
globalThis.document.activeElement = globalThis.document.body;

globalThis.window = {
  addEventListener: (type, fn) => {
    if (!winListeners[type]) winListeners[type] = [];
    winListeners[type].push(fn);
  },
  dispatchEvent: (ev) => {
    for (const fn of winListeners[ev.type] || []) fn(ev);
  },
  confirm: () => true,
};

globalThis.localStorage = {
  getItem: () => null,
  setItem: () => {},
};

const pollTimers = new Map();
let nextTimerId = 1;
globalThis.setTimeout = (fn, delay = 0) => {
  if (delay >= 1000) {
    const id = nextTimerId++;
    pollTimers.set(id, fn);
    return id;
  }
  return origSetTimeout(fn, delay);
};
globalThis.clearTimeout = (id) => {
  if (pollTimers.has(id)) {
    pollTimers.delete(id);
    return;
  }
  return origClearTimeout(id);
};

function makeDecision(id, summary, updatedAt = 1000) {
  return {
    id,
    category: "decision",
    workspace_id: "w1",
    label: `space-${id}`,
    pr_number: null,
    summary,
    detail: "Choose one",
    recommendation: null,
    has_actionable_recommendation: false,
    status: "open",
    live: true,
    label_mismatch: false,
    current_label: `space-${id}`,
    space_attention: "blocked",
    space_agent_kind: "claude",
    space_agent_status: "idle",
    space_working: false,
    can_dispatch: true,
    pending_command: null,
    updated_at: updatedAt,
  };
}

let statusPayload = {
  db_exists: true,
  effective_mode: "full",
  daemon_running: true,
  generated_at: 1000,
  daemon: { running: true, pid: 123, herdr_connected: true, last_heartbeat_at: 1000 },
  config: {},
  summary: {
    open_decisions_actionable: 1,
    live_spaces: 1,
    working_spaces: 0,
    paused_spaces: 0,
    pending_commands: 0,
  },
  limits: {},
  decisions: [makeDecision(1, "First question", 1000)],
  spaces: [],
  prs: [],
  recent_audit: [],
  recent_events: [],
  recent_commands: [],
};

const actRequests = [];
let nextActResult = { ok: true, status: 200, body: { ok: true } };

globalThis.fetch = async (url, opts = {}) => {
  if (url === "/api/auth/status") {
    return {
      ok: true,
      status: 200,
      json: async () => ({ authenticated: true, token_configured: true }),
    };
  }
  if (url === "/api/auth/login") {
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true }),
    };
  }
  if (url.startsWith("/api/status")) {
    return {
      ok: true,
      status: 200,
      json: async () => structuredClone(statusPayload),
    };
  }
  if (url.startsWith("/api/decisions/") && url.endsWith("/act")) {
    const body = JSON.parse(opts.body || "{}");
    actRequests.push({ url, body });
    const res = nextActResult;
    return {
      ok: res.ok,
      status: res.status,
      json: async () => res.body,
    };
  }
  throw new Error(`Unexpected fetch: ${url}`);
};

const flushMicrotasks = () => new Promise((resolve) => origSetTimeout(resolve, 15));

async function runLatestPoll() {
  const entries = Array.from(pollTimers.entries());
  assert.ok(entries.length > 0, "expected a scheduled poll timer");
  const [id, fn] = entries[entries.length - 1];
  pollTimers.delete(id);
  await fn();
  await flushMicrotasks();
}

(async () => {
  __APP_SCRIPT__

  await flushMicrotasks();
  const decisionsList = elementsById.get("decisions-list");
  assert.equal(decisionsList.children.length, 1);

  // 1. Focused input stays intact across auto-poll even when decisions change.
  const inputs1 = findAll(decisionsList, (n) => n.classList.contains("reply-input"));
  assert.equal(inputs1.length, 1);
  const firstInput = inputs1[0];
  firstInput.focus();
  firstInput.value = "keep typing";
  firstInput.dispatchEvent({ type: "input" });

  const countBeforeDeferredPoll = decisionsList.replaceCount;
  statusPayload.decisions = [
    makeDecision(1, "First question (updated)", 1005),
    makeDecision(2, "Second question", 1006),
  ];
  await runLatestPoll();

  assert.equal(decisionsList.replaceCount, countBeforeDeferredPoll);
  const inputsDuringFocus = findAll(decisionsList, (n) => n.classList.contains("reply-input"));
  assert.equal(inputsDuringFocus[0], firstInput);
  assert.equal(firstInput.value, "keep typing");

  // 2. Blur / focusout flushes the deferred render and restores the draft.
  firstInput.blur();
  decisionsList.dispatchEvent({ type: "focusout" });
  await flushMicrotasks();

  assert.equal(decisionsList.replaceCount, countBeforeDeferredPoll + 1);
  const inputsAfterFlush = findAll(decisionsList, (n) => n.classList.contains("reply-input"));
  assert.equal(inputsAfterFlush.length, 2);
  assert.equal(inputsAfterFlush[0].value, "keep typing");
  assert.equal(inputsAfterFlush[1].value, "");

  // 3. Unchanged decision list on subsequent poll skips DOM replacement completely.
  const countBeforeUnchangedPoll = decisionsList.replaceCount;
  statusPayload.generated_at = 1020;
  statusPayload.daemon.last_heartbeat_at = 1020;
  await runLatestPoll();
  assert.equal(decisionsList.replaceCount, countBeforeUnchangedPoll);

  // 4. Clicking send while a deferred poll occurred preserves click and clears draft on 200 OK.
  inputsAfterFlush[0].focus();
  inputsAfterFlush[0].value = "send via click";
  inputsAfterFlush[0].dispatchEvent({ type: "input" });
  statusPayload.decisions = [
    makeDecision(1, "First question (updated again)", 1025),
    makeDecision(2, "Second question", 1006),
  ];
  await runLatestPoll();
  assert.equal(decisionsList.replaceCount, countBeforeUnchangedPoll);

  const sendBtns = findAll(
    decisionsList,
    (n) => n.tagName === "BUTTON" && n.textContent === "전송"
  );
  assert.equal(sendBtns.length, 2);
  decisionsList.dispatchEvent({ type: "pointerdown" });
  inputsAfterFlush[0].blur();
  decisionsList.dispatchEvent({ type: "focusout" });
  await flushMicrotasks();
  assert.equal(decisionsList.replaceCount, countBeforeUnchangedPoll);

  globalThis.window.dispatchEvent({ type: "pointerup" });
  sendBtns[0].dispatchEvent({ type: "click" });
  await flushMicrotasks();

  assert.equal(actRequests.length, 1);
  assert.equal(actRequests[0].url, "/api/decisions/1/act");
  assert.deepEqual(actRequests[0].body, { action: "custom_reply", message: "send via click" });
  const inputsAfterSend = findAll(decisionsList, (n) => n.classList.contains("reply-input"));
  assert.equal(inputsAfterSend[0].value, "");

  // 5. Failed submit (500 / 401) preserves the draft in replyDrafts.
  inputsAfterSend[1].focus();
  inputsAfterSend[1].value = "retry after error";
  inputsAfterSend[1].dispatchEvent({ type: "input" });
  nextActResult = { ok: false, status: 500, body: { error: "boom" } };
  const sendBtnsAfterSend = findAll(
    decisionsList,
    (n) => n.tagName === "BUTTON" && n.textContent === "전송"
  );
  sendBtnsAfterSend[1].dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(actRequests.length, 2);
  assert.equal(inputsAfterSend[1].value, "retry after error");

  nextActResult = { ok: false, status: 401, body: { error: "unauthorized" } };
  sendBtnsAfterSend[1].dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(inputsAfterSend[1].value, "retry after error");

  // Re-authenticate after 401; draft remains intact for IME/Enter test.
  const authTokenInput = elementsById.get("auth-token-input");
  const authForm = elementsById.get("auth-form");
  authTokenInput.value = "secret-token";
  authForm.dispatchEvent({ type: "submit" });
  await flushMicrotasks();

  // 6. IME composing Enter does not submit; non-composing Enter does submit and clears draft.
  nextActResult = { ok: true, status: 200, body: { ok: true } };
  const actCountBeforeIme = actRequests.length;
  inputsAfterSend[1].dispatchEvent({
    type: "keydown",
    key: "Enter",
    isComposing: true,
    keyCode: 229,
  });
  await flushMicrotasks();
  assert.equal(actRequests.length, actCountBeforeIme);

  inputsAfterSend[1].dispatchEvent({
    type: "keydown",
    key: "Enter",
    isComposing: false,
    keyCode: 13,
  });
  await flushMicrotasks();
  assert.equal(actRequests.length, actCountBeforeIme + 1);
  assert.equal(actRequests[actRequests.length - 1].url, "/api/decisions/2/act");
  assert.deepEqual(actRequests[actRequests.length - 1].body, {
    action: "custom_reply",
    message: "retry after error",
  });
  const finalInputs = findAll(decisionsList, (n) => n.classList.contains("reply-input"));
  assert.equal(finalInputs[1].value, "");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        script = harness.replace("__APP_SCRIPT__", app_script)
        proc = subprocess.run(
            [node_bin, "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"Node UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
