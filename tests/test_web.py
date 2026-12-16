from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from herdr_commander.auto_store import AutoStore
from herdr_commander.models import SpaceSnapshot, SubTabRollup
from herdr_commander.web_openapi import PUBLIC_API_ROUTES, build_openapi_spec
from herdr_commander.web_server import ARCHIFY_THEME_DEFAULT, ARCHIFY_THEME_LIGHT, make_handler
from herdr_commander.web_snapshot import (
    load_web_audit,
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
            _seed_store(db_path)

            handler = make_handler(
                db_path=db_path,
                lock_path=lock_path,
                architecture_path=DOCS_HTML,
                index_html=(WEB_ASSETS / "index.html").read_text(encoding="utf-8"),
                api_docs_html=(WEB_ASSETS / "api-docs.html").read_text(encoding="utf-8"),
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
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
