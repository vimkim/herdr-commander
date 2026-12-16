"""Regression tests for multiline prompt submit verification."""

from __future__ import annotations

import copy
import unittest
from collections.abc import Sequence

from test_orchestrate import load_fixture

from herdr_commander.models import CliError
from herdr_commander.orchestrate import (
    execute_ensure,
    execute_send,
    execute_tab_send,
    execute_tab_spawn,
    plan_ensure,
    plan_tab_spawn,
    prompt_needs_submit_check,
)
from herdr_commander.snapshot import (
    parse_snapshot,
    parse_workspace_tabs,
    resolve_caller_context,
)

MULTILINE = "Objective: review the diff.\n\n1. Read files.\n2. Report findings."
CALLER_ENV = {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"}


def _with_worker_pane(base: dict, status: str, *, agent: str = "claude") -> dict:
    """Return `base` plus sub-tab w1:t5 whose pane w1:p5 runs `agent` in `status`."""
    raw = copy.deepcopy(base)
    raw["tabs"].append(
        {
            "agent_status": status,
            "focused": False,
            "label": "review",
            "number": 5,
            "pane_count": 1,
            "tab_id": "w1:t5",
            "workspace_id": "w1",
        }
    )
    common = {
        "agent": agent,
        "agent_status": status,
        "cwd": "/tmp/repo",
        "pane_id": "w1:p5",
        "revision": 10,
        "tab_id": "w1:t5",
        "workspace_id": "w1",
    }
    raw["panes"].append({**common, "foreground_cwd": "/tmp/repo", "focused": False})
    raw["agents"].append({**common, "interactive_ready": True, "name": "review"})
    return raw


class PasteClient:
    """Fake Herdr snapshot source for a pane whose paste may swallow Enter.

    The pane reports `after_paste` once the prompt is delivered and switches to
    `working` after `enters_needed` Enter nudges. `enters_needed=None` never submits.
    """

    def __init__(
        self,
        base: dict,
        *,
        after_paste: str = "idle",
        enters_needed: int | None = 1,
    ) -> None:
        self.idle = _with_worker_pane(base, "idle")
        self.after_paste = _with_worker_pane(base, after_paste)
        self.working = _with_worker_pane(base, "working")
        self.enters_needed = enters_needed
        self.prompts: list[str] = []
        self.keys: list[tuple[str, tuple[str, ...]]] = []

    def snapshot(self) -> dict:
        if not self.prompts:
            return self.idle
        if self.enters_needed is not None and len(self.keys) >= self.enters_needed:
            return self.working
        return self.after_paste

    def read_detection(self, _pane_id: str) -> str:
        return ""

    def prompt(self, _pane_id: str, prompt: str, *, wait: bool = False, timeout_ms=None) -> dict:
        self.prompts.append(prompt)
        return {}

    def send_keys(self, pane_id: str, keys: Sequence[str]) -> dict:
        self.keys.append((pane_id, tuple(keys)))
        return {}


def _spawn_claude(client: PasteClient, prompt: str):
    raw = load_fixture()
    caller = resolve_caller_context(raw, CALLER_ENV)
    tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
    plan = plan_tab_spawn(
        caller=caller,
        tabs=tabs,
        label="review",
        cwd="/tmp/repo",
        launcher_name="claude",
        prompt=prompt,
        dir_exists=lambda _p: True,
    )
    return execute_tab_spawn(
        plan,
        client=client,
        create_tab=lambda wid, **_kw: {"workspace_id": wid, "tab_id": "w1:t5", "pane_id": "w1:p5"},
        run_pane=lambda _pid, _cmd: None,
        start_agent=lambda *_a, **_kw: {},
        prompt_fn=client.prompt,
        env={},
        send_keys=client.send_keys,
        verify_timeout=0.03,
        poll_interval=0.01,
        sleep_fn=lambda _s: None,
    )


class MultilinePromptSubmitTests(unittest.TestCase):
    """#15: Enter after a multiline paste can be swallowed while the paste settles."""

    def test_needs_submit_check_for_multiline_or_long_prompts(self) -> None:
        self.assertTrue(prompt_needs_submit_check("a\nb"))
        self.assertTrue(prompt_needs_submit_check("x" * 501))
        self.assertFalse(prompt_needs_submit_check("Run checks"))

    def test_tab_spawn_presses_enter_when_multiline_paste_left_pane_idle(self) -> None:
        client = PasteClient(load_fixture(), enters_needed=1)
        res = _spawn_claude(client, MULTILINE)
        self.assertTrue(res.prompt_sent)
        self.assertEqual(res.agent_status, "working")
        # The prompt is pasted once; the stalled submission is completed with Enter only.
        self.assertEqual(client.prompts, [MULTILINE])
        self.assertEqual(client.keys, [("w1:p5", ("enter",))])

    def test_tab_spawn_does_not_press_enter_when_agent_already_working(self) -> None:
        client = PasteClient(load_fixture(), after_paste="working", enters_needed=None)
        res = _spawn_claude(client, MULTILINE)
        self.assertEqual(res.agent_status, "working")
        self.assertEqual(client.keys, [])
        self.assertEqual(len(client.prompts), 1)

    def test_tab_spawn_reports_prompt_not_accepted_after_bounded_enter_retries(self) -> None:
        client = PasteClient(load_fixture(), enters_needed=None)
        with self.assertRaises(CliError) as err:
            _spawn_claude(client, MULTILINE)
        self.assertEqual(err.exception.code, "PROMPT_NOT_ACCEPTED")
        self.assertIn("send-keys w1:p5 enter", err.exception.fix)
        self.assertEqual(len(client.prompts), 1)
        self.assertEqual(client.keys, [("w1:p5", ("enter",))] * 2)

    def test_tab_spawn_single_line_prompt_keeps_fire_and_return(self) -> None:
        client = PasteClient(load_fixture(), enters_needed=None)
        res = _spawn_claude(client, "Review current diff.")
        self.assertTrue(res.prompt_sent)
        self.assertEqual(client.keys, [])

    def test_send_presses_enter_for_multiline_prompt_to_idle_claude(self) -> None:
        raw = load_fixture()
        idle = copy.deepcopy(raw)
        working = copy.deepcopy(raw)
        for entry in (*working["panes"], *working["agents"]):
            if entry.get("pane_id") == "w2:p4":
                entry["agent_status"] = "working"
        keys: list[tuple[str, tuple[str, ...]]] = []
        prompts: list[str] = []

        class Client:
            def snapshot(self) -> dict:
                return working if keys else idle

        space = next(
            s for s in parse_snapshot(raw, self_workspace_id="w4") if s.workspace_id == "w2"
        )
        res = execute_send(
            space,
            prompt=MULTILINE,
            wait=False,
            timeout=30.0,
            force=False,
            dry_run=False,
            prompt_fn=lambda _pid, p, **_kw: prompts.append(p) or {},
            client=Client(),
            send_keys=lambda pid, k: keys.append((pid, tuple(k))) or {},
            submit_window=0.03,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res.dry_run)
        self.assertEqual(prompts, [MULTILINE])
        self.assertEqual(keys, [("w2:p4", ("enter",))])

    def test_send_skips_check_for_single_line_and_wait(self) -> None:
        raw = load_fixture()

        class ExplodingClient:
            def snapshot(self) -> dict:
                raise AssertionError("single-line or --wait sends must not poll")

        space = next(
            s for s in parse_snapshot(raw, self_workspace_id="w4") if s.workspace_id == "w2"
        )
        for prompt, wait in (("Run checks", False), (MULTILINE, True)):
            execute_send(
                space,
                prompt=prompt,
                wait=wait,
                timeout=30.0,
                force=False,
                dry_run=False,
                prompt_fn=lambda *_a, **_kw: {},
                client=ExplodingClient(),
                send_keys=lambda *_a: self.fail("no Enter expected"),
            )

    def test_tab_send_verifies_multiline_submission(self) -> None:
        base = load_fixture()
        client = PasteClient(base, enters_needed=1)
        raw = _with_worker_pane(base, "idle")
        caller = resolve_caller_context(raw, CALLER_ENV)
        tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        tab = next(t for t in tabs if t.tab_id == "w1:t5")
        execute_tab_send(
            caller=caller,
            tab=tab,
            prompt=MULTILINE,
            wait=False,
            timeout=30.0,
            force=False,
            dry_run=False,
            prompt_fn=client.prompt,
            client=client,
            send_keys=client.send_keys,
            submit_window=0.03,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(client.prompts, [MULTILINE])
        self.assertEqual(client.keys, [("w1:p5", ("enter",))])


class AgyReadinessAndPromptDeliveryTests(unittest.TestCase):
    """#89: Do not inject kickoff prompts into booting `agy` panes before TUI readiness."""

    _READY_SCREEN = "\n".join(
        [
            "────────────────────────────────────────",
            ">",
            "────────────────────────────────────────",
            "Orchestrator (Neon) │ ~/repo │ ? for shortcuts",
        ]
    )

    def test_tab_spawn_ay_waits_for_two_ready_reads_and_dismisses_overlay(self) -> None:
        base = load_fixture()
        idle = _with_worker_pane(base, "idle", agent="agy")
        for entry in idle["agents"]:
            if entry.get("pane_id") == "w1:p5":
                entry["interactive_ready"] = False
        working = copy.deepcopy(idle)
        for entry in (*working["panes"], *working["agents"]):
            if entry.get("pane_id") == "w1:p5":
                entry["agent_status"] = "working"
                entry["revision"] = 11

        screens = [
            "~/repo> ay",
            "⠋ Starting Antigravity CLI...",
            "Introducing Gemini 4 Neon\nesc to dismiss",
            self._READY_SCREEN,
            self._READY_SCREEN,
        ]
        reads: list[str] = []
        prompts: list[str] = []
        keys: list[tuple[str, tuple[str, ...]]] = []

        class BootingAgyClient:
            def snapshot(self) -> dict:
                return working if prompts else idle

        def fake_read_pane(pane_id: str, **_kw) -> dict:
            text = screens[min(len(reads), len(screens) - 1)]
            reads.append(text)
            return {"pane_id": pane_id, "text": text}

        def fake_send_keys(pane_id: str, k: Sequence[str]) -> dict:
            keys.append((pane_id, tuple(k)))
            return {}

        def fake_prompt(_pane_id: str, prompt: str, **_kw) -> dict:
            self.assertGreaterEqual(len(reads), len(screens))
            prompts.append(prompt)
            return {}

        caller = resolve_caller_context(base, CALLER_ENV)
        tabs = parse_workspace_tabs(base, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        plan = plan_tab_spawn(
            caller=caller,
            tabs=tabs,
            label="container-limits",
            cwd="/tmp/repo",
            launcher_name="ay",
            prompt=MULTILINE,
            dir_exists=lambda _p: True,
        )
        res = execute_tab_spawn(
            plan,
            client=BootingAgyClient(),
            create_tab=lambda wid, **_kw: {
                "workspace_id": wid,
                "tab_id": "w1:t5",
                "pane_id": "w1:p5",
            },
            run_pane=lambda _pid, _cmd: None,
            start_agent=lambda *_a, **_kw: {},
            prompt_fn=fake_prompt,
            env={},
            read_pane=fake_read_pane,
            send_keys=fake_send_keys,
            ready_timeout=1.0,
            verify_timeout=0.05,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res.prompt_sent)
        self.assertEqual(res.agent_status, "working")
        self.assertEqual(prompts, [MULTILINE])
        self.assertEqual(keys, [("w1:p5", ("esc",))])

    def test_ensure_ay_waits_for_visible_prompt_readiness(self) -> None:
        base = load_fixture()
        shell_created = copy.deepcopy(base)
        shell_created["workspaces"].append(
            {
                "active_tab_id": "w9:t1",
                "agent_status": "unknown",
                "focused": False,
                "label": "repo-ay",
                "number": 9,
                "pane_count": 1,
                "tab_count": 1,
                "workspace_id": "w9",
            }
        )
        shell_created["tabs"].append(
            {
                "agent_status": "unknown",
                "focused": False,
                "label": "1 [t1]",
                "number": 1,
                "pane_count": 1,
                "tab_id": "w9:t1",
                "workspace_id": "w9",
            }
        )
        shell_created["panes"].append(
            {
                "agent": None,
                "agent_status": "unknown",
                "cwd": "/tmp/repo-ay",
                "foreground_cwd": "/tmp/repo-ay",
                "focused": False,
                "pane_id": "w9:p1",
                "revision": 1,
                "tab_id": "w9:t1",
                "workspace_id": "w9",
            }
        )

        after_launch = copy.deepcopy(shell_created)
        after_launch["workspaces"][-1]["agent_status"] = "idle"
        after_launch["tabs"][-1]["agent_status"] = "idle"
        after_launch["panes"][-1]["agent"] = "agy"
        after_launch["panes"][-1]["agent_status"] = "idle"
        after_launch["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp/repo-ay",
                "interactive_ready": False,
                "name": "repo-ay",
                "pane_id": "w9:p1",
                "revision": 1,
                "tab_id": "w9:t1",
                "workspace_id": "w9",
            }
        )

        screens = ["~/repo-ay> ay", self._READY_SCREEN, self._READY_SCREEN]
        reads: list[str] = []

        class EnsureClient:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                return shell_created if self.calls == 1 else after_launch

        spaces = parse_snapshot(base, self_workspace_id="w4", path_exists=lambda _p: True)
        plan = plan_ensure(
            spaces,
            label="repo-ay",
            cwd="/tmp/repo-ay",
            launcher_name="ay",
            dir_exists=lambda _p: True,
        )
        res = execute_ensure(
            plan,
            client=EnsureClient(),
            create_cwd=lambda label, cwd: {"workspace_id": "w9", "label": label, "cwd": cwd},
            run_pane=lambda _pid, _cmd: None,
            start_agent=lambda *_a, **_kw: {},
            env={},
            read_pane=lambda pid, **_kw: (
                reads.append(screens[min(len(reads), len(screens) - 1)])
                or {"pane_id": pid, "text": reads[-1]}
            ),
            send_keys=lambda _pid, _k: {},
            self_workspace_id="w4",
            ready_timeout=1.0,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res.agent_kind, "agy")
        self.assertEqual(len(reads), 3)

    def test_tab_spawn_ay_nudges_enter_instead_of_repasting_draft_in_prompt_box(self) -> None:
        base = load_fixture()
        idle = _with_worker_pane(base, "idle", agent="agy")
        pasted_idle = copy.deepcopy(idle)
        for entry in (*pasted_idle["panes"], *pasted_idle["agents"]):
            if entry.get("pane_id") == "w1:p5":
                entry["revision"] = 11
        working = copy.deepcopy(pasted_idle)
        for entry in (*working["panes"], *working["agents"]):
            if entry.get("pane_id") == "w1:p5":
                entry["agent_status"] = "working"
                entry["revision"] = 12

        prompts: list[str] = []
        keys: list[tuple[str, tuple[str, ...]]] = []

        class DraftStuckClient:
            def snapshot(self) -> dict:
                if not prompts:
                    return idle
                if keys:
                    return working
                return pasted_idle

        def fake_read_pane(pane_id: str, **_kw) -> dict:
            if prompts and not keys:
                return {
                    "pane_id": pane_id,
                    "text": (
                        "────────────────────────────────────────\n"
                        "> Objective: review the diff.\n"
                        "────────────────────────────────────────\n"
                    ),
                }
            return {"pane_id": pane_id, "text": self._READY_SCREEN}

        caller = resolve_caller_context(base, CALLER_ENV)
        tabs = parse_workspace_tabs(base, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        plan = plan_tab_spawn(
            caller=caller,
            tabs=tabs,
            label="review",
            cwd="/tmp/repo",
            launcher_name="ay",
            prompt=MULTILINE,
            dir_exists=lambda _p: True,
        )
        res = execute_tab_spawn(
            plan,
            client=DraftStuckClient(),
            create_tab=lambda wid, **_kw: {
                "workspace_id": wid,
                "tab_id": "w1:t5",
                "pane_id": "w1:p5",
            },
            run_pane=lambda _pid, _cmd: None,
            start_agent=lambda *_a, **_kw: {},
            prompt_fn=lambda _pid, p, **_kw: prompts.append(p) or {},
            env={},
            read_pane=fake_read_pane,
            send_keys=lambda pid, k: keys.append((pid, tuple(k))) or {},
            ready_timeout=1.0,
            verify_timeout=0.03,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res.prompt_sent)
        self.assertEqual(res.agent_status, "working")
        self.assertEqual(prompts, [MULTILINE])
        self.assertEqual(keys, [("w1:p5", ("enter",))])

    def test_execute_send_agy_nudges_enter_when_draft_remains_in_prompt_box(self) -> None:
        raw = load_fixture()
        for entry in (*raw["panes"], *raw["agents"]):
            if entry.get("pane_id") == "w3:p1":
                entry["agent_status"] = "idle"
        working = copy.deepcopy(raw)
        for entry in (*working["panes"], *working["agents"]):
            if entry.get("pane_id") == "w3:p1":
                entry["agent_status"] = "working"

        prompts: list[str] = []
        keys: list[tuple[str, tuple[str, ...]]] = []

        class AgySendClient:
            def snapshot(self) -> dict:
                return working if keys else raw

        space = next(
            s
            for s in parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
            if s.workspace_id == "w3"
        )
        res = execute_send(
            space,
            prompt=MULTILINE,
            wait=False,
            timeout=30.0,
            force=False,
            dry_run=False,
            prompt_fn=lambda _pid, p, **_kw: prompts.append(p) or {},
            client=AgySendClient(),
            send_keys=lambda pid, k: keys.append((pid, tuple(k))) or {},
            read_pane=lambda pid, **_kw: {
                "pane_id": pid,
                "text": "───\n> Objective: review the diff.\n───\n",
            },
            submit_window=0.03,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res.dry_run)
        self.assertEqual(prompts, [MULTILINE])
        self.assertEqual(keys, [("w3:p1", ("enter",))])
