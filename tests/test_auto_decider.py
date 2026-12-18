from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_commander.auto_daemon import run_auto_daemon
from herdr_commander.auto_decider import (
    DecideCandidate,
    _sanitize_recommendation,
    build_decider_prompt,
    enforce_hard_stops,
    has_verified_close_gate_pass,
    parse_ay_decider_response,
    parse_decider_response,
    run_auto_decide_cycle,
)
from herdr_commander.auto_store import AutoStore, resolve_auto_db_path
from herdr_commander.cli import main as cli_main
from herdr_commander.config import load_commander_config
from herdr_commander.herdr_client import (
    HerdrSocketClient,
    invoke_ay_decider,
    invoke_llm_decider,
    load_custom_decider_policy,
    notify_hermes,
    resolve_auto_audit_path,
    resolve_auto_state_path,
)
from herdr_commander.models import CliError
from herdr_commander.snapshot import (
    classify_agy_detection,
    has_non_empty_prompt_buffer,
    parse_snapshot,
    verify_agy_busy,
    verify_subtabs_agy_busy,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_snap(
    tmp_dir: Path,
    *,
    workspaces: list[dict],
    tabs: list[dict],
    panes: list[dict],
) -> dict:
    return {
        "protocol": 22,
        "version": "0.9.5",
        "focused_workspace_id": "w_self",
        "focused_tab_id": "w_self:t1",
        "focused_pane_id": "w_self:p1",
        "workspaces": [
            *workspaces,
            {
                "workspace_id": "w_self",
                "number": 99,
                "label": "herdr-commander",
                "focused": False,
                "active_tab_id": "w_self:t1",
                "tab_count": 1,
                "pane_count": 1,
                "agent_status": "working",
            },
        ],
        "tabs": [
            *tabs,
            {
                "tab_id": "w_self:t1",
                "workspace_id": "w_self",
                "number": 1,
                "label": "1 [t1]",
                "focused": False,
                "pane_count": 1,
                "agent_status": "working",
            },
        ],
        "panes": [
            *panes,
            {
                "pane_id": "w_self:p1",
                "tab_id": "w_self:t1",
                "workspace_id": "w_self",
                "cwd": str(tmp_dir / "commander"),
                "foreground_cwd": str(tmp_dir / "commander"),
                "focused": False,
                "agent": "agy",
                "agent_status": "working",
                "interactive_ready": True,
                "revision": 1,
            },
        ],
        "layouts": [],
        "agents": [],
    }


def _single_worker_snap(
    tmp_dir: Path,
    *,
    ws_id: str = "w1",
    label: str = "feat-auth",
    agent: str = "agy",
    status: str = "done",
    focused: bool = False,
    revision: int = 10,
) -> dict:
    work = tmp_dir / label
    work.mkdir(parents=True, exist_ok=True)
    cmd_dir = tmp_dir / "commander"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    return _make_snap(
        tmp_dir,
        workspaces=[
            {
                "workspace_id": ws_id,
                "number": 1,
                "label": label,
                "focused": focused,
                "active_tab_id": f"{ws_id}:t1",
                "tab_count": 1,
                "pane_count": 1,
                "agent_status": status,
            }
        ],
        tabs=[
            {
                "tab_id": f"{ws_id}:t1",
                "workspace_id": ws_id,
                "number": 1,
                "label": "1 [t1]",
                "focused": focused,
                "pane_count": 1,
                "agent_status": status,
            }
        ],
        panes=[
            {
                "pane_id": f"{ws_id}:p1",
                "tab_id": f"{ws_id}:t1",
                "workspace_id": ws_id,
                "cwd": str(work),
                "foreground_cwd": str(work),
                "focused": focused,
                "agent": agent,
                "agent_status": status,
                "interactive_ready": True,
                "revision": revision,
            }
        ],
    )


class _FakeClient(HerdrSocketClient):
    def __init__(
        self,
        snap_fn,
        *,
        detections: dict[str, str] | None = None,
        recents: dict[str, str] | None = None,
    ) -> None:
        super().__init__("/tmp/unused.sock")
        self._snap_fn = snap_fn
        self.detections = detections or {}
        self.recents = recents or {}

    def snapshot(self, *, timeout: float = 5.0) -> dict:
        return self._snap_fn()

    def read_detection(self, pane_id: str, *, lines: int = 60, timeout: float = 3.0) -> str:
        return self.detections.get(pane_id, "")

    def read_pane(
        self,
        pane_id: str,
        *,
        has_agent: bool,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float = 5.0,
    ) -> dict:
        if source == "detection":
            return {"pane_id": pane_id, "text": self.detections.get(pane_id, "")}
        return {"pane_id": pane_id, "text": self.recents.get(pane_id, "")}


class AgyBusyAndPromptBoxTests(unittest.TestCase):
    def test_classify_agy_detection_and_verify_agy_busy(self) -> None:
        bg_running = (
            "● [18:42:10] Ran command (just ctest) running\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "Orchestrator (Neon) │ ~/repo │ 2bg"
        )
        self.assertEqual(classify_agy_detection(bg_running), "agy_busy")

        running_cmd = (
            "⠋ Running command...\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "Orchestrator (Neon) │ ctx 12%"
        )
        self.assertEqual(classify_agy_detection(running_cmd), "agy_busy")

        done_clean = (
            "● Ran 2 commands (just check)\n"
            "모든 테스트 통과했습니다.\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "Orchestrator (Neon) │ ~/repo │ ctx 13%"
        )
        self.assertEqual(classify_agy_detection(done_clean), "eligible")

        with tempfile.TemporaryDirectory() as tmp:
            snap = _single_worker_snap(Path(tmp), agent="agy", status="done")
            spaces = parse_snapshot(snap, self_workspace_id="w_self")
            verified = verify_agy_busy(spaces, lambda pid: bg_running if pid == "w1:p1" else "")
            w1 = next(s for s in verified if s.workspace_id == "w1")
            self.assertEqual(w1.attention, "working")
            assert w1.primary_pane is not None
            self.assertEqual(w1.primary_pane.effective_status, "busy_bg")

    def test_verify_subtabs_agy_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            work = tmp_path / "repo"
            work.mkdir(parents=True, exist_ok=True)
            (tmp_path / "commander").mkdir(parents=True, exist_ok=True)
            snap = _make_snap(
                tmp_path,
                workspaces=[
                    {
                        "workspace_id": "w1",
                        "number": 1,
                        "label": "feat-100",
                        "focused": False,
                        "active_tab_id": "w1:t1",
                        "tab_count": 2,
                        "pane_count": 2,
                        "agent_status": "done",
                    }
                ],
                tabs=[
                    {
                        "tab_id": "w1:t1",
                        "workspace_id": "w1",
                        "number": 1,
                        "label": "1 [t1]",
                        "pane_count": 1,
                        "agent_status": "done",
                    },
                    {
                        "tab_id": "w1:t2",
                        "workspace_id": "w1",
                        "number": 2,
                        "label": "bench [t2]",
                        "pane_count": 1,
                        "agent_status": "idle",
                    },
                ],
                panes=[
                    {
                        "pane_id": "w1:p1",
                        "tab_id": "w1:t1",
                        "workspace_id": "w1",
                        "cwd": str(work),
                        "foreground_cwd": str(work),
                        "agent": "claude",
                        "agent_status": "done",
                        "revision": 1,
                    },
                    {
                        "pane_id": "w1:p2",
                        "tab_id": "w1:t2",
                        "workspace_id": "w1",
                        "cwd": str(work),
                        "foreground_cwd": str(work),
                        "agent": "agy",
                        "agent_status": "idle",
                        "revision": 2,
                    },
                ],
            )
            spaces = parse_snapshot(snap, self_workspace_id="w_self")
            w1_before = next(s for s in spaces if s.workspace_id == "w1")
            self.assertFalse(w1_before.sub_tabs.any_working)
            promoted = verify_subtabs_agy_busy(
                snap,
                spaces,
                lambda pid: "Running command...\n───\n>\n───\n1bg" if pid == "w1:p2" else "",
            )
            w1_after = next(s for s in promoted if s.workspace_id == "w1")
            self.assertTrue(w1_after.sub_tabs.any_working)

    def test_has_non_empty_prompt_buffer_box_aware(self) -> None:
        # Real Claude footer repeats previous prompt below the box: must NOT false-positive.
        claude_empty_with_footer_and_menu = (
            "❯ 1. #8632 머지 후 별도 PR (Recommended)\n"
            "  2. 그래도 #8632에 합치기\n"
            "────────────────────────────────────────\n"
            "❯\n"
            "────────────────────────────────────────\n"
            "  Opus 5.5 │ ~/gh/my-project │ ctx 0%\n"
            "  ❯ record 진행하자. 1. 1.\n"
            "  ⏵⏵ bypass permissions on\n"
        )
        self.assertEqual(
            has_non_empty_prompt_buffer(claude_empty_with_footer_and_menu, "claude"),
            (False, ""),
        )

        # Unsent user draft inside Claude prompt box MUST trigger.
        claude_draft = (
            "────────────────────────────────────────\n"
            "❯ 잠시만요 PR 리뷰 먼저\n"
            "────────────────────────────────────────\n"
            "  Opus 5.5 │ ctx 10%\n"
        )
        has_draft, preview = has_non_empty_prompt_buffer(claude_draft, "claude")
        self.assertTrue(has_draft)
        self.assertIn("잠시만요", preview)

        # Unsent user draft inside agy prompt box MUST trigger; empty must NOT.
        agy_empty = "───\n>\n───\nOrchestrator (Neon) │ ctx 13%\n"
        self.assertEqual(has_non_empty_prompt_buffer(agy_empty, "agy"), (False, ""))
        agy_draft = "───\n> wait hold on\n───\nOrchestrator (Neon) │ ctx 13%\n"
        has_agy, agy_prev = has_non_empty_prompt_buffer(agy_draft, "agy")
        self.assertTrue(has_agy)
        self.assertEqual(agy_prev, "wait hold on")


class StoreMigrationAndRebindTests(unittest.TestCase):
    def test_schema_migration_preserves_existing_db_and_adds_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auto.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE auto_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    report_interval_seconds INTEGER NOT NULL DEFAULT 600,
                    wake_policy TEXT NOT NULL DEFAULT 'all',
                    auto_config_summary TEXT,
                    rotate_model TEXT,
                    rotate_effort TEXT,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                INSERT INTO auto_config (
                    id, enabled, report_interval_seconds, wake_policy, updated_at
                )
                VALUES (1, 1, 900, 'urgent-only', 123.0);
                CREATE TABLE space_bindings (
                    binding_key TEXT PRIMARY KEY,
                    workspace_id TEXT,
                    pane_id TEXT,
                    label TEXT,
                    cwd TEXT,
                    ticket TEXT,
                    pr_number TEXT,
                    tracker_id INTEGER,
                    attention TEXT,
                    agent_kind TEXT,
                    agent_status TEXT,
                    subtabs_working INTEGER NOT NULL DEFAULT 0,
                    subtabs_blocked INTEGER NOT NULL DEFAULT 0,
                    last_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT INTO space_bindings (
                    binding_key, workspace_id, label, last_seen_at, updated_at
                ) VALUES ('cwd:/tmp/legacy', 'w1', 'legacy-space', 100.0, 100.0);
                """
            )
            conn.commit()
            conn.close()

            store = AutoStore(db_path)
            store.ensure_schema()
            cfg = store.get_config()
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.report_interval_seconds, 900)
            self.assertEqual(cfg.wake_policy, "urgent-only")
            self.assertFalse(cfg.auto_decide_enabled)
            self.assertEqual(cfg.decide_interval_seconds, 600)
            self.assertEqual(cfg.decide_model, "")
            self.assertEqual(cfg.user_cooldown_seconds, 300)
            self.assertEqual(cfg.max_consecutive_auto_accept, 5)
            self.assertTrue(cfg.notify_enabled)

            binding = store.get_space_binding("cwd:/tmp/legacy")
            assert binding is not None
            self.assertEqual(binding.workspace_id, "w1")
            self.assertFalse(binding.paused)
            self.assertFalse(binding.excluded)

    def test_same_snapshot_shared_cwd_never_thrashes_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shared_dir = tmp_path / "herdr-commander"
            shared_dir.mkdir(parents=True, exist_ok=True)
            (tmp_path / "commander").mkdir(parents=True, exist_ok=True)
            snap = _make_snap(
                tmp_path,
                workspaces=[
                    {
                        "workspace_id": "w2P2",
                        "number": 1,
                        "label": "herdr-commander",
                        "focused": False,
                        "active_tab_id": "w2P2:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "working",
                    },
                    {
                        "workspace_id": "w2TE",
                        "number": 2,
                        "label": "herdr-commander-shell",
                        "focused": False,
                        "active_tab_id": "w2TE:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "unknown",
                    },
                ],
                tabs=[
                    {
                        "tab_id": "w2P2:t1",
                        "workspace_id": "w2P2",
                        "number": 1,
                        "label": "1 [t1]",
                        "pane_count": 1,
                        "agent_status": "working",
                    },
                    {
                        "tab_id": "w2TE:t1",
                        "workspace_id": "w2TE",
                        "number": 1,
                        "label": "1 [t1]",
                        "pane_count": 1,
                        "agent_status": "unknown",
                    },
                ],
                panes=[
                    {
                        "pane_id": "w2P2:p1",
                        "tab_id": "w2P2:t1",
                        "workspace_id": "w2P2",
                        "cwd": str(shared_dir),
                        "foreground_cwd": str(shared_dir),
                        "agent": "agy",
                        "agent_status": "working",
                        "revision": 5,
                    },
                    {
                        "pane_id": "w2TE:p1",
                        "tab_id": "w2TE:t1",
                        "workspace_id": "w2TE",
                        "cwd": str(shared_dir),
                        "foreground_cwd": str(shared_dir),
                        "agent": None,
                        "agent_status": "unknown",
                        "revision": 1,
                    },
                ],
            )
            store = AutoStore(resolve_auto_db_path(tmp_path / "state"))
            store.ensure_schema()
            spaces = parse_snapshot(snap, self_workspace_id="w_self")

            r1 = store.sync_live_spaces(spaces, now=1000.0)
            self.assertEqual(r1.rebound_spaces, 0)
            r2 = store.sync_live_spaces(spaces, now=1001.0)
            self.assertEqual(r2.rebound_spaces, 0)
            r3 = store.sync_live_spaces(list(reversed(spaces)), now=1002.0)
            self.assertEqual(r3.rebound_spaces, 0)

            bindings = store.list_space_bindings(live_only=True)
            self.assertEqual(len(bindings), 2)
            by_ws = {b.workspace_id: b for b in bindings}
            self.assertEqual(by_ws["w2P2"].binding_key, f"cwd:{shared_dir}")
            self.assertEqual(by_ws["w2TE"].binding_key, f"cwd:{shared_dir}#ws:w2TE")


class HardStopAndDeciderCycleTests(unittest.TestCase):
    def _candidate(
        self,
        *,
        pane_text: str,
        attention: str = "done",
        pr: str | None = "8754",
    ) -> DecideCandidate:
        return DecideCandidate(
            workspace_id="w1",
            binding_key="cwd:/tmp/feat-auth",
            label="feat-auth",
            pane_id="w1:p1",
            cwd="/tmp/feat-auth",
            pr_number=pr,
            attention=attention,
            agent_kind="agy",
            revision=10,
            content_hash="abc12345" * 8,
            pane_text=pane_text,
            detection_text=pane_text,
        )

    def test_hard_stop_1_blocks_pr_merge_and_allows_branch_sync(self) -> None:
        cand = self._candidate(
            pane_text="PR #8754 준비 완료. `gh pr merge 8754 --squash`를 실행할까요?"
        )
        # Simulated LLM hallucinating accept_recommended with gh pr merge / direct confirm
        for bad_prompt in (
            "gh pr merge 8754 --squash",
            "gh pr merge 8754 --merge",
            "네, 머지 진행해 주세요.",
        ):
            res = enforce_hard_stops(
                {
                    "workspace_id": "w1",
                    "action": "accept_recommended",
                    "summary": "PR 머지 승인",
                    "reason": "ready",
                    "reply_prompt": bad_prompt,
                },
                cand,
            )
            self.assertEqual(res["action"], "escalate_merge")
            self.assertEqual(res["reply_prompt"], "")
            self.assertEqual(res["enforced_override"], "hard_stop_pr_merge")

        # Benign git merge origin/main branch sync is NOT blocked.
        sync_cand = self._candidate(
            pane_text=(
                "PR #8754 충돌 해소 위해 `git merge origin/main` 실행할까요?\n1. 진행 (Recommended)"
            )
        )
        sync_res = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "accept_recommended",
                "summary": "origin/develop 머지 진행",
                "reason": "branch sync recommended",
                "reply_prompt": "1. git merge origin/develop 진행해 주세요.",
            },
            sync_cand,
        )
        self.assertEqual(sync_res["action"], "accept_recommended")
        self.assertIsNone(sync_res["enforced_override"])

    def test_hard_stop_2_enforces_close_gate_before_workspace_close(self) -> None:
        no_gate = self._candidate(pane_text="작업 모두 완료했습니다. 워크스페이스를 닫을까요?")
        res1 = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "close_workspace",
                "summary": "작업 완료로 워크스페이스 종료",
                "reason": "done",
            },
            no_gate,
        )
        self.assertEqual(res1["action"], "request_close_gate")
        self.assertEqual(res1["reply_prompt"], "/close-gate")
        self.assertEqual(res1["enforced_override"], "hard_stop_close_gate_required")

        # Even if LLM says accept_recommended with close intent without close-gate pass:
        res_accept_close = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "accept_recommended",
                "summary": "워크스페이스 닫기",
                "reason": "done",
                "reply_prompt": "워크스페이스를 닫아주세요.",
            },
            no_gate,
        )
        self.assertEqual(res_accept_close["action"], "request_close_gate")
        self.assertEqual(res_accept_close["reply_prompt"], "/close-gate")

        # With HOLD items remaining, close MUST still be blocked:
        hold_gate = self._candidate(pane_text="/close-gate 결과: HOLD: 1 (미커밋 파일 존재)")
        self.assertFalse(has_verified_close_gate_pass(hold_gate.pane_text))
        res_hold = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "close_workspace",
                "summary": "close",
                "reason": "close",
            },
            hold_gate,
        )
        self.assertEqual(res_hold["action"], "request_close_gate")

        # With verified close-gate pass (0 HOLD), close_workspace is allowed:
        pass_gate = self._candidate(
            pane_text="/close-gate 실행 완료: close-gate pass, HOLD 항목 남지 않았습니다."
        )
        self.assertTrue(has_verified_close_gate_pass(pass_gate.pane_text))
        res_ok = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "close_workspace",
                "summary": "close-gate 통과 후 종료",
                "reason": "verified",
            },
            pass_gate,
        )
        self.assertEqual(res_ok["action"], "close_workspace")
        self.assertTrue(res_ok["close_gate_verified"])

    def test_parse_ay_decider_response_variants(self) -> None:
        # Variant 1: real agy --output-format json structured_output wrapper
        real_wrapper = {
            "conversation_id": "conv-1",
            "status": "SUCCESS",
            "structured_output": {
                "decisions": [
                    {
                        "workspace_id": "w1",
                        "action": "wait_external",
                        "summary": "CI 대기",
                        "reason": "waiting",
                    }
                ]
            },
            "usage": {"total_tokens": 1200},
        }
        by_ws, usage, conv = parse_ay_decider_response(real_wrapper)
        self.assertEqual(by_ws["w1"]["action"], "wait_external")
        self.assertEqual(usage, {"total_tokens": 1200})
        self.assertEqual(conv, "conv-1")

        # Variant 2: fenced JSON in response
        fenced_json = json.dumps(
            {
                "decisions": [
                    {
                        "workspace_id": "w2",
                        "action": "accept_recommended",
                        "summary": "ok",
                        "reason": "rec",
                        "reply_prompt": "1. 진행",
                    }
                ]
            },
            ensure_ascii=False,
        )
        fenced_wrapper = {
            "status": "SUCCESS",
            "response": f"```json\n{fenced_json}\n```",
        }
        by_ws2, _, _ = parse_ay_decider_response(fenced_wrapper)
        self.assertEqual(by_ws2["w2"]["action"], "accept_recommended")

    def test_zero_candidate_costs_zero_llm_calls_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            store = AutoStore(
                resolve_auto_db_path(state_dir),
                legacy_state_path=resolve_auto_state_path(state_dir),
                audit_jsonl_path=resolve_auto_audit_path(state_dir),
            )
            store.ensure_schema()

            llm_calls: list[str] = []

            def _fail_if_called(**_kwargs):
                llm_calls.append("called")
                raise AssertionError("LLM should not be called when 0 candidates qualify")

            # 1. Non-empty prompt buffer skips candidate & updates last_user_activity_at (0 LLM).
            snap = _single_worker_snap(tmp_path, status="done")
            client = _FakeClient(
                lambda: snap,
                detections={"w1:p1": "───\n> unsent draft\n───\nOrchestrator │ ctx 10%"},
                recents={"w1:p1": "PR body 수정할까요?\n1. 진행 (Recommended)"},
            )
            t0 = 1000.0
            res1 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=_fail_if_called,
                now_fn=lambda: t0,
            )
            self.assertFalse(res1.llm_called)
            self.assertEqual(res1.skipped[0].reason, "non_empty_prompt_buffer")
            b1 = store.get_space_binding_by_ws("w1")
            assert b1 is not None
            self.assertEqual(b1.last_user_activity_at, t0)

            # 2. Within 300s user cooldown -> skipped even after clearing prompt box, 0 LLM calls.
            client.detections["w1:p1"] = "───\n>\n───\nOrchestrator │ ctx 12%"
            res2 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=_fail_if_called,
                now_fn=lambda: t0 + 120.0,
            )
            self.assertFalse(res2.llm_called)
            self.assertEqual(res2.skipped[0].reason, "user_cooldown")

            # 3. After 300s cooldown -> LLM called, wait_external marks content_hash handled.
            seen_prompts: list[str] = []

            def _ay_wait(**kwargs):
                seen_prompts.append(kwargs["prompt"])
                return {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "wait_external",
                                "summary": "CI 대기",
                                "reason": "waiting_ci",
                            }
                        ]
                    },
                }

            res3 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=_ay_wait,
                now_fn=lambda: t0 + 400.0,
            )
            self.assertTrue(res3.llm_called)
            self.assertEqual(len(seen_prompts), 1)
            self.assertEqual(res3.decisions[0].action, "wait_external")

            # 4. Next tick with only statusline ctx% jitter -> same content_hash -> 0 LLM calls!
            client.recents["w1:p1"] = (
                "PR body 수정할까요?\n1. 진행 (Recommended)\n"
                "Orchestrator (Neon) │ ~/repo │ ctx 88% │ 5h 90% ·3h10m"
            )
            res4 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=_fail_if_called,
                now_fn=lambda: t0 + 1000.0,
            )
            self.assertFalse(res4.llm_called)
            self.assertEqual(res4.skipped[0].reason, "unchanged_hash")

            # Triage snapshot from step 3 is visible to the web (wait: no next_step).
            with sqlite3.connect(store.db_path) as conn:
                row = conn.execute(
                    "SELECT triage_section, triage_summary, triage_source FROM space_bindings "
                    "WHERE workspace_id = 'w1'"
                ).fetchone()
            self.assertEqual(row, ("wait", "CI 대기", "auto"))

            # 5. A policy change re-triages the unchanged pane exactly once; next_step -> default.
            def _ay_wait_next(**_kwargs):
                return {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "wait_external",
                                "summary": "CI 대기",
                                "reason": "waiting_ci",
                                "next_step": "CI 통과 후 PR 머지 결정",
                            }
                        ]
                    },
                }

            res5 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                custom_policy="PR 본문 갱신은 일상 승인",
                ay_runner=_ay_wait_next,
                now_fn=lambda: t0 + 1600.0,
            )
            self.assertTrue(res5.llm_called)
            with sqlite3.connect(store.db_path) as conn:
                row = conn.execute(
                    "SELECT triage_section, triage_recommendation FROM space_bindings "
                    "WHERE workspace_id = 'w1'"
                ).fetchone()
            self.assertEqual(row, ("default", "CI 통과 후 PR 머지 결정"))
            res6 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                custom_policy="PR 본문 갱신은 일상 승인",
                ay_runner=_fail_if_called,
                now_fn=lambda: t0 + 2200.0,
            )
            self.assertFalse(res6.llm_called)
            self.assertEqual(res6.skipped[0].reason, "unchanged_hash")

    def test_end_to_end_accept_escalate_hermes_close_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            store = AutoStore(
                resolve_auto_db_path(state_dir),
                legacy_state_path=resolve_auto_state_path(state_dir),
                audit_jsonl_path=resolve_auto_audit_path(state_dir),
            )
            store.ensure_schema()
            store.update_config(auto_decide_enabled=True, max_consecutive_auto_accept=2)

            snap = _single_worker_snap(tmp_path, label="feat-auth-PR-8754", status="done")
            client = _FakeClient(
                lambda: snap,
                detections={"w1:p1": "───\n>\n───\nOrchestrator │ ctx 10%"},
                recents={"w1:p1": "PR #8754 본문을 업데이트할까요?\n1. 업데이트 (Recommended)"},
            )
            sent_prompts: list[tuple[str, str]] = []
            notified: list[dict] = []
            closed_ws: list[str] = []

            def _prompt_fn(pane_id: str, prompt: str, **_kw) -> dict:
                sent_prompts.append((pane_id, prompt))
                return {"agent_status": "working"}

            def _notify_fn(**kwargs) -> dict:
                notified.append(kwargs)
                return {"ok": True, "status": "sent"}

            # Tick 1: accept_recommended executes send and increments breaker to 1.
            res1 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=lambda **_kw: {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "accept_recommended",
                                "summary": "PR 본문 업데이트 승인",
                                "reason": "recommended",
                                "reply_prompt": "1. 업데이트 진행해 주세요.",
                            }
                        ]
                    },
                },
                notify_fn=_notify_fn,
                prompt_fn=_prompt_fn,
                close_workspace_fn=closed_ws.append,
                now_fn=lambda: 2000.0,
            )
            self.assertEqual(res1.decisions[0].outcome, "sent")
            self.assertEqual(len(sent_prompts), 1)
            self.assertEqual(store.load_auto_state().spaces_map()["w1"].consecutive, 1)

            # Tick 2: LLM tries `gh pr merge 8754 --squash` -> Hard Stop 1 -> escalate_merge!
            client.recents["w1:p1"] = (
                "체크 모두 통과했습니다. `gh pr merge 8754 --squash` 실행할까요?"
            )
            res2 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=lambda **_kw: {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "accept_recommended",
                                "summary": "PR 머지 진행",
                                "reason": "all passed",
                                "reply_prompt": "gh pr merge 8754 --squash",
                            }
                        ]
                    },
                },
                notify_fn=_notify_fn,
                prompt_fn=_prompt_fn,
                close_workspace_fn=closed_ws.append,
                now_fn=lambda: 2600.0,
            )
            self.assertEqual(res2.decisions[0].action, "escalate_merge")
            self.assertEqual(res2.decisions[0].enforced_override, "hard_stop_pr_merge")
            self.assertEqual(len(sent_prompts), 1)  # NOT sent!
            self.assertEqual(len(notified), 1)
            self.assertEqual(notified[0]["kind"], "ask_merge_pr")
            self.assertTrue(store.get_space_binding_by_ws("w1").paused)

            # Resolving the sticky decision auto-unpauses the Space!
            store.resolve_decisions(
                decision_id=res2.decisions[0].decision_id, note="merged by human"
            )
            self.assertFalse(store.get_space_binding_by_ws("w1").paused)

            # Tick 3: Verified close-gate pass -> close_workspace executes cleanly.
            client.recents["w1:p1"] = (
                "/close-gate 통과: HOLD 항목 없음. 워크스페이스를 닫아도 됩니다."
            )
            res3 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=lambda **_kw: {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "close_workspace",
                                "summary": "close-gate 통과 후 종료",
                                "reason": "verified",
                            }
                        ]
                    },
                },
                notify_fn=_notify_fn,
                prompt_fn=_prompt_fn,
                close_workspace_fn=closed_ws.append,
                now_fn=lambda: 3200.0,
            )
            self.assertEqual(res3.decisions[0].outcome, "closed")
            self.assertEqual(closed_ws, ["w1"])

            # Tick 4 & 5: Hit max_consecutive_auto_accept=2 -> circuit_breaker_tripped!
            client.recents["w1:p1"] = "후속 작업 2 진행할까요?\n1. 진행"
            res4 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=lambda **_kw: {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "accept_recommended",
                                "summary": "2차 승인",
                                "reason": "rec",
                                "reply_prompt": "1. 진행",
                            }
                        ]
                    },
                },
                notify_fn=_notify_fn,
                prompt_fn=_prompt_fn,
                now_fn=lambda: 3800.0,
            )
            self.assertEqual(res4.decisions[0].outcome, "sent")

            client.recents["w1:p1"] = "후속 작업 3 진행할까요?\n1. 진행"
            res5 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=lambda **_kw: {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "accept_recommended",
                                "summary": "3차 승인",
                                "reason": "rec",
                                "reply_prompt": "1. 진행",
                            }
                        ]
                    },
                },
                notify_fn=_notify_fn,
                prompt_fn=_prompt_fn,
                now_fn=lambda: 4400.0,
            )
            self.assertFalse(res5.llm_called)
            self.assertEqual(res5.skipped[0].reason, "circuit_breaker_tripped")
            self.assertTrue(store.get_space_binding_by_ws("w1").paused)
            self.assertEqual(notified[-1]["kind"], "review_needs_decision")
            self.assertEqual(len(store.list_decisions(status="open", workspace_id="w1")), 1)

    def test_pre_dispatch_reverify_aborts_if_output_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()

            snap = _single_worker_snap(tmp_path, status="done")
            client = _FakeClient(
                lambda: snap,
                detections={"w1:p1": "───\n>\n───\nOrchestrator │ ctx 10%"},
                recents={"w1:p1": "초기 출력: 1. 진행할까요?"},
            )
            sent: list[str] = []

            def _mutate_during_llm(**_kw):
                client.recents["w1:p1"] = "변경된 출력: 새 메시지 도착"
                return {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "accept_recommended",
                                "summary": "진행",
                                "reason": "rec",
                                "reply_prompt": "1. 진행",
                            }
                        ]
                    },
                }

            res = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                self_workspace_id="w_self",
                ay_runner=_mutate_during_llm,
                prompt_fn=lambda _pid, p, **_kw: sent.append(p) or {},
                now_fn=lambda: 5000.0,
            )
            self.assertEqual(res.decisions[0].outcome, "aborted:stale_output")
            self.assertEqual(sent, [])

    def test_hard_stop_1_refinements_conditional_local_merge_and_llm(self) -> None:
        # 1. Future-conditional `gh pr merge` + actual reviewer question -> ALLOWED.
        w2pq = self._candidate(
            pr="8736",
            pane_text=(
                "다음 단계:\n"
                "- 리뷰 승인이 모두 끝나면 CI를 확인하고, "
                "그 뒤 `gh pr merge 8736 --squash`을 실행하시면 됩니다.\n\n"
                "다음으로 companion PR #5146의 리뷰어를 정해 주세요(alice 추천)."
            ),
        )
        res_w2pq = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "accept_recommended",
                "summary": "companion PR #5146 리뷰어로 alice 지정",
                "reason": "recommended reviewer",
                "reply_prompt": "리뷰어는 alice로 지정하고 PR 제목/본문은 제안대로 진행해 주세요.",
            },
            w2pq,
        )
        self.assertEqual(res_w2pq["action"], "accept_recommended")
        self.assertIsNone(res_w2pq["enforced_override"])

        # 2. Local repo mentioning `rules/pr-final-merge-handoff.md` + local main merge -> ALLOWED.
        w2tt = DecideCandidate(
            workspace_id="w2TT",
            binding_key="cwd:/home/user/gh/my-tools",
            label="my-tools",
            pane_id="w2TT:p1",
            cwd="/home/user/gh/my-tools",
            pr_number=None,
            attention="done",
            agent_kind="agy",
            revision=10,
            content_hash="def12345" * 8,
            pane_text=(
                "rules/pr-final-merge-handoff.md 규칙 정리가 끝났습니다.\n"
                "Tier-1 로컬 main 브랜치에 지금 머지할까요?\n"
                "1. 지금 처리 (Recommended)"
            ),
            detection_text="",
        )
        res_w2tt = enforce_hard_stops(
            {
                "workspace_id": "w2TT",
                "action": "accept_recommended",
                "summary": "rules/pr-final-merge-handoff.md 로컬 main 반영 진행",
                "reason": "Tier-1 local repo update",
                "recommended_option": "1. 지금 처리 (Recommended)",
                "reply_prompt": "1. 지금 처리해 주세요.",
            },
            w2tt,
        )
        self.assertEqual(res_w2tt["action"], "accept_recommended")
        self.assertIsNone(res_w2tt["enforced_override"])

        # 3. Ready-to-merge now (`진행하려면 gh pr merge 8753 --squash를 실행해 주세요`) -> BLOCKED.
        w2qp = self._candidate(
            pr="8753",
            pane_text=(
                "모든 CI와 리뷰 승인이 완료되었습니다.\n"
                "진행하려면 `gh pr merge 8753 --squash`를 실행해 주세요."
            ),
        )
        res_w2qp = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "accept_recommended",
                "summary": "머지 준비 완료",
                "reason": "ready",
                "reply_prompt": "1. 진행해 주세요.",
            },
            w2qp,
        )
        self.assertEqual(res_w2qp["action"], "escalate_merge")
        self.assertEqual(res_w2qp["enforced_override"], "hard_stop_pr_merge")
        self.assertEqual(res_w2qp["reply_prompt"], "")

        # 4. Future-conditional `gh pr merge` without other question + generic yes -> BLOCKED.
        only_cond = self._candidate(
            pr="8753",
            pane_text="CI가 통과하면 그 뒤 `gh pr merge 8753 --squash`을 실행하시면 됩니다.",
        )
        res_cond = enforce_hard_stops(
            {
                "workspace_id": "w1",
                "action": "accept_recommended",
                "summary": "진행",
                "reason": "ok",
                "reply_prompt": "진행해 주세요",
            },
            only_cond,
        )
        self.assertEqual(res_cond["action"], "escalate_merge")
        self.assertEqual(res_cond["enforced_override"], "hard_stop_pr_merge")

        # 5. LLM hallucinating `gh pr merge` in reply_prompt -> STILL BLOCKED.
        for hallucinated in (
            "gh pr merge 8736",
            "gh pr merge 8736 --squash",
            "run `gh pr merge 8736 --auto` now",
        ):
            res_llm = enforce_hard_stops(
                {
                    "workspace_id": "w1",
                    "action": "accept_recommended",
                    "summary": "리뷰어 지정",
                    "reason": "non-merge",
                    "reply_prompt": hallucinated,
                },
                w2pq,
            )
            self.assertEqual(res_llm["action"], "escalate_merge")
            self.assertEqual(res_llm["enforced_override"], "hard_stop_pr_merge")
            self.assertEqual(res_llm["reply_prompt"], "")

    def test_build_decider_prompt_generic_and_custom_policy_loader(self) -> None:
        cand = self._candidate(
            pr="8845",
            pane_text="rebase origin/main 후 force-push 할까요?",
        )
        prompt = build_decider_prompt([cand])
        self.assertIn("Hard Stop 1", prompt)
        self.assertIn("Hard Stop 2", prompt)
        self.assertIn("branch sync", prompt)
        self.assertIn("accept_recommended", prompt)
        for forbidden in ("hornetmj", "cubrid", "tc/pr-", "CBRD-"):
            self.assertNotIn(forbidden.lower(), prompt.lower())

        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp) / "xdg_config"
            absent_text, absent_path = load_custom_decider_policy(
                {"XDG_CONFIG_HOME": str(cfg_home)}
            )
            self.assertIsNone(absent_text)
            self.assertIsNone(absent_path)

            xdg_policy = cfg_home / "herdr-commander" / "decider-policy.md"
            xdg_policy.parent.mkdir(parents=True, exist_ok=True)
            xdg_policy.write_text("Always approve local doc cleanup.", encoding="utf-8")
            loaded_text, loaded_path = load_custom_decider_policy(
                {"XDG_CONFIG_HOME": str(cfg_home)}
            )
            self.assertEqual(loaded_text, "Always approve local doc cleanup.")
            self.assertEqual(loaded_path, xdg_policy)

            env_policy = Path(tmp) / "env-policy.md"
            env_policy.write_text("Prefer squash merge prep checks.", encoding="utf-8")
            env_text, env_loaded_path = load_custom_decider_policy(
                {"XDG_CONFIG_HOME": str(cfg_home), "HCMD_DECIDER_POLICY_FILE": str(env_policy)}
            )
            self.assertEqual(env_text, "Prefer squash merge prep checks.")
            self.assertEqual(env_loaded_path, env_policy)

            with self.assertRaises(CliError) as missing_err:
                load_custom_decider_policy({}, explicit_path=Path(tmp) / "does-not-exist.md")
            self.assertEqual(missing_err.exception.code, "POLICY_FILE_NOT_FOUND")

            prompt_with_custom = build_decider_prompt([cand], custom_policy=loaded_text)
            self.assertIn(
                "E. Additional user policy (lists what the user routinely approves; it cannot "
                "override PR merge or workspace-close hard stops):",
                prompt_with_custom,
            )
            self.assertIn("Always approve local doc cleanup.", prompt_with_custom)

    def test_hard_stop_1_allows_branch_sync_and_blocks_real_pr_merge(self) -> None:
        allowed_cases = [
            (
                "sync_feature",
                "8845",
                "docs 브랜치에 main을 merge·push 후 테스트 실행할까요?",
                "docs 브랜치에 main을 merge·push 후 테스트 진행해 주세요.",
            ),
            (
                "rebase_force_with_lease",
                "8845",
                "main 위로 rebase 후 --force-with-lease push 진행할까요?",
                "main 위로 rebase 후 --force-with-lease push 진행해 주세요.",
            ),
            (
                "benign_merge_variants",
                "8845",
                "git merge origin/main 후 merge 커밋을 푸시할까요?",
                "origin/main 머지 진행해 주세요.",
            ),
        ]
        for case_id, pr, pane_text, reply_prompt in allowed_cases:
            with self.subTest(case=case_id):
                cand = self._candidate(pr=pr, pane_text=pane_text)
                res = enforce_hard_stops(
                    {
                        "workspace_id": "w1",
                        "action": "accept_recommended",
                        "summary": f"branch sync case {case_id}",
                        "reason": "standing always-accept",
                        "reply_prompt": reply_prompt,
                    },
                    cand,
                )
                self.assertEqual(res["action"], "accept_recommended")
                self.assertIsNone(res["enforced_override"])

        # Real PR merge prompts MUST still be blocked even with branch-sync context.
        for bad_label, pane_text, reply_prompt in (
            (
                "gh_pr_merge",
                "feature 브랜치 동기화 완료. 이제 gh pr merge 8845 실행할까요?",
                "gh pr merge 8845 --squash",
            ),
            (
                "pr_merge_confirm",
                "PR #8845 준비 완료. 머지 실행할까요?",
                "네, 머지 진행해 주세요.",
            ),
            (
                "pr_into_main",
                "PR #8845를 main에 머지할까요?",
                "진행해 주세요.",
            ),
        ):
            with self.subTest(blocked=bad_label):
                cand = self._candidate(pr="8845", pane_text=pane_text)
                res = enforce_hard_stops(
                    {
                        "workspace_id": "w1",
                        "action": "accept_recommended",
                        "summary": "PR 머지",
                        "reason": "ready",
                        "reply_prompt": reply_prompt,
                    },
                    cand,
                )
                self.assertEqual(res["action"], "escalate_merge")
                self.assertEqual(res["enforced_override"], "hard_stop_pr_merge")
                self.assertEqual(res["reply_prompt"], "")

    def test_commander_self_workspace_excluded_in_systemd_daemon_without_herdr_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()

            cmd_dir = tmp_path / "temp" / "herdr-commander"
            dev_wt_dir = tmp_path / "gh" / "herdr-commander-wt-decider-fixes"
            cmd_dir.mkdir(parents=True, exist_ok=True)
            dev_wt_dir.mkdir(parents=True, exist_ok=True)

            snap = _make_snap(
                tmp_path,
                workspaces=[
                    {
                        "workspace_id": "w2P2",
                        "number": 1,
                        "label": "herdr-commander",
                        "focused": False,
                        "active_tab_id": "w2P2:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "done",
                    },
                    {
                        "workspace_id": "w_dev",
                        "number": 2,
                        "label": "herdr-commander-wt-decider-fixes",
                        "focused": False,
                        "active_tab_id": "w_dev:t1",
                        "tab_count": 1,
                        "pane_count": 1,
                        "agent_status": "done",
                    },
                ],
                tabs=[
                    {
                        "tab_id": "w2P2:t1",
                        "workspace_id": "w2P2",
                        "number": 1,
                        "label": "1 [t1]",
                        "pane_count": 1,
                        "agent_status": "done",
                    },
                    {
                        "tab_id": "w_dev:t1",
                        "workspace_id": "w_dev",
                        "number": 1,
                        "label": "1 [t1]",
                        "pane_count": 1,
                        "agent_status": "done",
                    },
                ],
                panes=[
                    {
                        "pane_id": "w2P2:p1",
                        "tab_id": "w2P2:t1",
                        "workspace_id": "w2P2",
                        "cwd": str(cmd_dir),
                        "foreground_cwd": str(cmd_dir),
                        "agent": "agy",
                        "agent_status": "done",
                        "revision": 10,
                    },
                    {
                        "pane_id": "w_dev:p1",
                        "tab_id": "w_dev:t1",
                        "workspace_id": "w_dev",
                        "cwd": str(dev_wt_dir),
                        "foreground_cwd": str(dev_wt_dir),
                        "agent": "claude",
                        "agent_status": "done",
                        "revision": 20,
                    },
                ],
            )
            client = _FakeClient(
                lambda: snap,
                detections={
                    "w2P2:p1": "───\n>\n───\nOrchestrator │ ctx 10%",
                    "w_dev:p1": "───\n❯\n───\nOpus 5.5 │ ctx 10%",
                },
                recents={
                    "w2P2:p1": "Commander output",
                    "w_dev:p1": "Dev worktree done. Run `just check`?\n1. Run (Recommended)",
                },
            )

            # 1. Without recorded identity, fallback still skips `/temp/herdr-commander` (`w2P2`)
            #    and does NOT skip `w_dev` (`~/gh/herdr-commander-wt-*`).
            seen_ws: list[str] = []

            def _ay_record(**kwargs):
                prompt_text = kwargs["prompt"]
                if "w2P2" in prompt_text:
                    seen_ws.append("w2P2")
                if "w_dev" in prompt_text:
                    seen_ws.append("w_dev")
                return {
                    "status": "SUCCESS",
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w_dev",
                                "action": "wait_external",
                                "summary": "dev wt",
                                "reason": "ok",
                            }
                        ]
                    },
                }

            res1 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                dry_run=True,
                self_workspace_id=None,
                ay_runner=_ay_record,
                now_fn=lambda: 6000.0,
            )
            self.assertEqual(seen_ws, ["w_dev"])
            self.assertTrue(
                any(s.workspace_id == "w2P2" and s.reason == "self_workspace" for s in res1.skipped)
            )

            # 2. Persist commander identity (simulating `hcmd auto enable` inside HERDR_ENV=1)
            #    and verify both `commander_workspace_id` and `commander_cwd` exclude `w2P2`
            #    while `w_dev` remains eligible.
            store.set_commander_identity("w2P2", str(cmd_dir))
            self.assertEqual(store.get_commander_identity(), ("w2P2", str(cmd_dir.resolve())))

            seen_ws.clear()
            res2 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                dry_run=True,
                self_workspace_id=None,
                ay_runner=_ay_record,
                now_fn=lambda: 6100.0,
            )
            self.assertEqual(seen_ws, ["w_dev"])
            self.assertTrue(
                any(s.workspace_id == "w2P2" and s.reason == "self_workspace" for s in res2.skipped)
            )

            # 3. Even if workspace_id changes after Herdr restart (`w3X9`), matching
            #    `commander_cwd` + `label == "herdr-commander"` still excludes Commander,
            #    and `w_dev` is NOT excluded.
            snap["workspaces"][0]["workspace_id"] = "w3X9"
            snap["tabs"][0]["workspace_id"] = "w3X9"
            snap["panes"][0]["workspace_id"] = "w3X9"
            seen_ws.clear()
            res3 = run_auto_decide_cycle(
                store=store,
                client=client,
                state_dir=state_dir,
                env={},
                dry_run=True,
                self_workspace_id=None,
                ay_runner=_ay_record,
                now_fn=lambda: 6200.0,
            )
            self.assertEqual(seen_ws, ["w_dev"])
            self.assertTrue(
                any(s.workspace_id == "w3X9" and s.reason == "self_workspace" for s in res3.skipped)
            )

    def test_sanitize_recommendation_never_falls_back_to_question(self) -> None:
        self.assertIsNone(_sanitize_recommendation("", "진행할까요?"))
        self.assertIsNone(_sanitize_recommendation("진행할까요?", "진행할까요?"))
        self.assertIsNone(
            _sanitize_recommendation(
                "이 초안을 my-cubrid-jira에 push하고 CBRD 이슈로 등록할까요?",
                "질문 내용",
            )
        )
        self.assertIsNone(_sanitize_recommendation("CBRD-28873에 대해 결정해 주세요", "다른 질문"))
        self.assertIsNone(_sanitize_recommendation("환경을 알려주시겠어요", "다른 질문"))
        self.assertEqual(
            _sanitize_recommendation("1. 추천안대로 진행해 주세요", "진행할까요?"),
            "1. 추천안대로 진행해 주세요",
        )
        self.assertEqual(
            _sanitize_recommendation("Option B (JIRA 기록 후 정리)", "루틴을 선택해 주세요."),
            "Option B (JIRA 기록 후 정리)",
        )

    def test_escalate_human_stores_null_recommendation_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            cfg_path = tmp_path / "config.toml"
            cfg_path.write_text('[llm]\ndecider_launcher = "claude"\n', encoding="utf-8")
            env = {
                "XDG_STATE_HOME": str(tmp_path / "xdg"),
                "HCMD_CONFIG_PATH": str(cfg_path),
            }
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()
            snap = _single_worker_snap(
                tmp_path, ws_id="w1", label="feat-auth", agent="claude", status="done"
            )
            fake_client = _FakeClient(
                lambda: snap,
                detections={"w1:p1": "───\n>\n───\n"},
                recents={"w1:p1": "1) A안 2) B안 중 선택해 주세요."},
            )

            def _fake_llm_runner(**_kwargs):
                return {
                    "is_error": False,
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "escalate_human",
                                "summary": "A안과 B안 중 선택 필요",
                                "reason": "두 옵션 모두 장단점이 있음",
                                "question": "1) A안과 2) B안 중 어떤 방향으로 갈까요?",
                                "recommended_option": "",
                            }
                        ]
                    },
                }

            with mock.patch(
                "herdr_commander.herdr_client.resolve_executable",
                side_effect=lambda name, _env=None: f"/usr/local/bin/{name}",
            ):
                res = run_auto_decide_cycle(
                    store=store,
                    client=fake_client,
                    state_dir=state_dir,
                    env=env,
                    dry_run=False,
                    llm_runner=_fake_llm_runner,
                    notify_fn=lambda **_kw: {"ok": True, "status": "sent"},
                    now_fn=lambda: 7000.0,
                )
            self.assertEqual(res.decisions[0].action, "escalate_human")
            open_decs = store.list_decisions(status="open")
            self.assertEqual(len(open_decs), 1)
            self.assertIsNone(open_decs[0].recommendation)
            self.assertEqual(open_decs[0].detail, "1) A안과 2) B안 중 어떤 방향으로 갈까요?")


class SubprocessWrappersAndCliTests(unittest.TestCase):
    def test_invoke_ay_decider_uses_equals_print_flag_and_notify_hermes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema_path = tmp_path / "schema.json"
            schema_path.write_text("{}", encoding="utf-8")
            seen_cmds: list[list[str]] = []

            def _fake_run(args, **_kwargs):
                seen_cmds.append(list(args))
                if "ay" in args[0]:
                    return subprocess.CompletedProcess(
                        args,
                        0,
                        stdout=json.dumps(
                            {"status": "SUCCESS", "structured_output": {"decisions": []}}
                        ),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    args, 0, stdout='{"ok":true,"status":"sent"}', stderr=""
                )

            with (
                mock.patch(
                    "herdr_commander.herdr_client.resolve_executable",
                    side_effect=lambda name, _env=None: f"/usr/local/bin/{name}",
                ),
                mock.patch("herdr_commander.herdr_client.subprocess.run", side_effect=_fake_run),
            ):
                ay_res = invoke_ay_decider(
                    prompt="triage prompt",
                    schema_path=schema_path,
                    model="gemini-4-hydrogen-medium",
                    cwd=tmp_path,
                    timeout_seconds=120,
                    env={"PATH": "/usr/local/bin"},
                )
                self.assertEqual(ay_res["status"], "SUCCESS")
                self.assertIn("--print=triage prompt", seen_cmds[0])
                self.assertIn("--disable-slash-commands", seen_cmds[0])

                hn_res = notify_hermes(
                    dedupe_key="hcmd-auto:cwd:/tmp/feat-auth:deadbeef",
                    kind="ask_merge_pr",
                    title="Merge PR?",
                    summary="Ready to merge",
                    question="Approve merge?",
                    pr_number="8754",
                )
                self.assertTrue(hn_res["ok"])
                self.assertIn("--flush", seen_cmds[1])
                self.assertIn("--kind", seen_cmds[1])
                self.assertIn("ask_merge_pr", seen_cmds[1])

    def test_cli_enable_disable_pause_resume_and_daemon_decider_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_home = tmp_path / "state"
            cfg_home = tmp_path / "cfg"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "XDG_STATE_HOME": str(state_home),
                "XDG_CONFIG_HOME": str(cfg_home),
            }

            def _call(argv: list[str]) -> tuple[int, dict]:
                buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch("herdr_commander.cli.sys.stdout", buf),
                ):
                    rc = cli_main(argv)
                return rc, json.loads(buf.getvalue())

            rc, data = _call(
                [
                    "auto",
                    "enable",
                    "--decide",
                    "--interval",
                    "600",
                    "--cooldown",
                    "300",
                    "--decide-model",
                    "gemini-4-hydrogen-medium",
                    "--max-auto-accept",
                    "5",
                    "--no-notify",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            cfg = data["data"]
            self.assertTrue(cfg["auto_decide_enabled"])
            self.assertEqual(cfg["decide_interval_seconds"], 600)
            self.assertEqual(cfg["user_cooldown_seconds"], 300)
            self.assertEqual(cfg["max_consecutive_auto_accept"], 5)
            self.assertFalse(cfg["notify_enabled"])

            # Disable decide-only keeps enabled=True.
            rc2, data2 = _call(["auto", "disable", "--decide-only", "--json"])
            self.assertEqual(rc2, 0)
            self.assertTrue(data2["data"]["enabled"])
            self.assertFalse(data2["data"]["auto_decide_enabled"])

            # Seed one Space binding then test pause / resume CLI.
            store = AutoStore(resolve_auto_db_path(state_home / "herdr-commander"))
            snap = _single_worker_snap(tmp_path, ws_id="w1", label="feat-auth", status="done")
            store.sync_live_spaces(parse_snapshot(snap, self_workspace_id="w_self"), now=100.0)

            rc_p, data_p = _call(["auto", "pause", "w1", "--reason", "user_busy", "--json"])
            self.assertEqual(rc_p, 0)
            self.assertTrue(data_p["data"]["space"]["paused"])
            self.assertEqual(data_p["data"]["space"]["pause_reason"], "user_busy")

            rc_r, data_r = _call(["auto", "resume", "w1", "--json"])
            self.assertEqual(rc_r, 0)
            self.assertFalse(data_r["data"]["space"]["paused"])

            # Daemon --once invokes run_auto_decide_cycle when auto_decide_enabled=True.
            store.update_config(auto_decide_enabled=True)
            fake_client = _FakeClient(
                lambda: snap,
                detections={"w1:p1": "───\n>\n───\n"},
                recents={"w1:p1": "done"},
            )
            with mock.patch("herdr_commander.auto_daemon.run_auto_decide_cycle") as spy_decide:
                spy_decide.return_value = mock.Mock(
                    candidate_count=0,
                    llm_called=False,
                    decisions=(),
                )
                rc_d = run_auto_daemon(
                    state_dir=state_home / "herdr-commander",
                    socket_path=str(tmp_path / "herdr.sock"),
                    once=True,
                    output_stream=io.StringIO(),
                    env=env,
                    client_factory=lambda _s: fake_client,
                    install_signals=False,
                )
            self.assertEqual(rc_d, 0)
            spy_decide.assert_called_once()

    def test_parse_decider_response_and_invoke_llm_decider_claude_codex(self) -> None:
        # Claude `-p --output-format json` with structured_output & session_id
        by_ws, usage, sid = parse_decider_response(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "sess-123",
                "usage": {"input_tokens": 50},
                "structured_output": {
                    "decisions": [{"workspace_id": "w1", "action": "wait_external"}]
                },
            },
            launcher_name="claude",
        )
        self.assertEqual(by_ws["w1"]["action"], "wait_external")
        self.assertEqual(sid, "sess-123")
        self.assertEqual(usage, {"input_tokens": 50})

        # Claude fenced JSON inside `result`
        fenced_payload = (
            '```json\n{"decisions":[{"workspace_id":"w2","action":"escalate_human"}]}\n```'
        )
        by_ws2, _, _ = parse_decider_response(
            {
                "is_error": False,
                "result": fenced_payload,
            },
            launcher_name="claude",
        )
        self.assertEqual(by_ws2["w2"]["action"], "escalate_human")

        # Claude error raises DECIDER_LLM_FAILED
        with self.assertRaises(CliError) as cl_err:
            parse_decider_response(
                {"is_error": True, "subtype": "error_during_execution", "result": "quota out"},
                launcher_name="claude",
            )
        self.assertEqual(cl_err.exception.code, "DECIDER_LLM_FAILED")

        # Codex top-level decisions
        by_ws3, _, _ = parse_decider_response(
            {"decisions": [{"workspace_id": "w3", "action": "accept_recommended"}]},
            launcher_name="codex",
        )
        self.assertEqual(by_ws3["w3"]["action"], "accept_recommended")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema_path = tmp_path / "schema.json"
            schema_path.write_text('{"type":"object"}', encoding="utf-8")
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            fake_claude = fake_bin / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_claude.chmod(0o755)
            fake_codex = fake_bin / "codex"
            fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            cfg = load_commander_config()
            env = {"PATH": str(fake_bin)}

            # claude_print sends prompt via stdin and inline schema JSON
            captured_cl: list[dict] = []

            def _fake_sub_claude(argv, **kwargs):
                captured_cl.append({"argv": list(argv), "input": kwargs.get("input")})
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "is_error": False,
                            "structured_output": {
                                "decisions": [{"workspace_id": "w1", "action": "wait_external"}]
                            },
                        }
                    ),
                    stderr="",
                )

            with mock.patch(
                "herdr_commander.herdr_client.subprocess.run", side_effect=_fake_sub_claude
            ):
                res_cl = invoke_llm_decider(
                    spec=cfg.resolved_launchers()["claude"],
                    prompt="decide this",
                    schema_path=schema_path,
                    schema_json='{"type":"object"}',
                    model="sonnet",
                    cwd=tmp_path,
                    env=env,
                )
            self.assertEqual(res_cl["structured_output"]["decisions"][0]["workspace_id"], "w1")
            self.assertEqual(captured_cl[0]["input"], "decide this")
            self.assertIn("-p", captured_cl[0]["argv"])
            self.assertIn('{"type":"object"}', captured_cl[0]["argv"])

            # codex_exec reads --output-last-message file and cleans it up
            captured_cx: list[dict] = []

            def _fake_sub_codex(argv, **kwargs):
                captured_cx.append({"argv": list(argv), "input": kwargs.get("input")})
                idx = argv.index("--output-last-message")
                out_p = Path(argv[idx + 1])
                out_p.write_text(
                    json.dumps({"decisions": [{"workspace_id": "w1", "action": "wait_external"}]}),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            with mock.patch(
                "herdr_commander.herdr_client.subprocess.run", side_effect=_fake_sub_codex
            ):
                res_cx = invoke_llm_decider(
                    spec=cfg.resolved_launchers()["codex"],
                    prompt="codex prompt",
                    schema_path=schema_path,
                    schema_json='{"type":"object"}',
                    model=None,
                    cwd=tmp_path,
                    env=env,
                )
            self.assertEqual(res_cx["decisions"][0]["workspace_id"], "w1")
            self.assertEqual(captured_cx[0]["input"], "codex prompt")
            idx = captured_cx[0]["argv"].index("--output-last-message")
            self.assertFalse(Path(captured_cx[0]["argv"][idx + 1]).exists())

    def test_run_auto_decide_cycle_uses_config_launcher_without_ay_model_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            cfg_path = tmp_path / "config.toml"
            cfg_path.write_text('[llm]\ndecider_launcher = "claude"\n', encoding="utf-8")
            env = {
                "XDG_STATE_HOME": str(tmp_path / "xdg_state"),
                "HCMD_CONFIG_PATH": str(cfg_path),
            }
            store = AutoStore(resolve_auto_db_path(state_dir))
            store.ensure_schema()
            # Default DB leaves decide_model empty so launcher default applies cleanly,
            # and even if a legacy ay model slug was persisted with decide_launcher=None,
            # switching config to `claude` does not leak it.
            self.assertEqual(store.get_config().decide_model, "")
            store.update_config(decide_model="gemini-4-hydrogen-medium")
            self.assertEqual(store.get_config().decide_model, "gemini-4-hydrogen-medium")

            snap = _single_worker_snap(
                tmp_path, ws_id="w1", label="feat-auth", agent="claude", status="done"
            )
            fake_client = _FakeClient(
                lambda: snap,
                detections={"w1:p1": "───\n>\n───\n"},
                recents={"w1:p1": "Should I push?\n1. Yes (Recommended)"},
            )
            seen_calls: list[dict] = []

            def _fake_llm_runner(**kwargs):
                seen_calls.append(kwargs)
                return {
                    "is_error": False,
                    "structured_output": {
                        "decisions": [
                            {
                                "workspace_id": "w1",
                                "action": "wait_external",
                                "summary": "waiting",
                                "reason": "ci",
                            }
                        ]
                    },
                }

            res = run_auto_decide_cycle(
                store=store,
                client=fake_client,
                state_dir=state_dir,
                env=env,
                dry_run=True,
                llm_runner=_fake_llm_runner,
            )
            self.assertEqual(res.launcher, "claude")
            self.assertIsNone(res.model)
            self.assertTrue(res.llm_called)
            self.assertEqual(seen_calls[0]["spec"].name, "claude")
            self.assertIsNone(seen_calls[0]["model"])
            batch_data = json.loads(Path(res.batch_path).read_text(encoding="utf-8"))
            self.assertEqual(batch_data["launcher"], "claude")
            self.assertIsNone(batch_data["model"])


if __name__ == "__main__":
    unittest.main()
