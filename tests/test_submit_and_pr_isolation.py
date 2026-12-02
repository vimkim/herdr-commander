"""Regression tests for failure-tracker #15 (multiline prompt submit) and #30 (ensure --pr)."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from collections.abc import Sequence
from unittest.mock import patch

from test_orchestrate import _append_workspace, load_fixture

from herdr_commander.herdr_client import (
    create_workspace_cubrid_pr,
    resolve_cubrid_pr_name,
)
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


REVIEW_CWD = "/tmp/cb/CBRD-28281-pr-8493"


def _ticket_space_snapshot(*, lead_cwd: str = "/tmp/cb/CBRD-28281") -> dict:
    """Snapshot with the caller's ticket Space w7 (`CBRD-28281`) whose lead Claude is working."""
    return _append_workspace(
        load_fixture(),
        workspace_id="w7",
        label="CBRD-28281",
        number=7,
        tab_id="w7:t1",
        pane_id="w7:p1",
        cwd=lead_cwd,
        agent_kind="claude",
        agent_status="working",
        agent_name="cbrd-28281",
        interactive_ready=True,
    )


def _with_pr_space(
    snapshot: dict,
    *,
    label: str = "CBRD-28281-pr-8493",
    cwd: str = REVIEW_CWD,
    agent_kind: str | None = None,
) -> dict:
    return _append_workspace(
        snapshot,
        workspace_id="w8",
        label=label,
        number=8,
        tab_id="w8:t1",
        pane_id="w8:p1",
        cwd=cwd,
        agent_kind=agent_kind,
        agent_status="idle" if agent_kind else "unknown",
        agent_name=label.lower() if agent_kind else None,
        interactive_ready=agent_kind is not None,
    )


class SnapshotSequence:
    def __init__(self, snapshots: list[dict]) -> None:
        self._snapshots = snapshots
        self._idx = 0

    def snapshot(self) -> dict:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap


def _ensure_pr(
    snapshots: list[dict],
    *,
    review_meta: dict,
    create_cwd,
    self_ws: str = "w7",
    label: str | None = None,
    started_names: list[str] | None = None,
):
    before = snapshots[0]
    plan = plan_ensure(
        parse_snapshot(before, self_workspace_id=self_ws, path_exists=lambda _p: True),
        label=label,
        cwd=None,
        ticket=None,
        pr_number="8493",
        launcher_name="claude",
    )
    started: list[str] = []

    def fake_start_agent(name: str, _kind: str, pane_id: str, _args: object, **_kw: object) -> dict:
        started.append(pane_id)
        if started_names is not None:
            started_names.append(name)
        return {}

    result = execute_ensure(
        plan,
        client=SnapshotSequence(snapshots),
        create_cwd=create_cwd,
        create_ticket=lambda *_a, **_kw: AssertionError("ticket path not expected"),
        create_pr=lambda _pr: dict(review_meta),
        run_pane=lambda *_a: None,
        start_agent=fake_start_agent,
        env={},
        self_workspace_id=self_ws,
        sleep_fn=lambda _s: None,
    )
    return plan, result, started


class EnsurePrIsolationTests(unittest.TestCase):
    """#30: `ensure --pr` must be idempotent and never target an implementation lead pane."""

    def test_review_worktree_is_reused_and_not_placed_into_ticket_space(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args: Sequence[str], **_kw: object) -> str:
            calls.append(list(args))
            return json.dumps(
                {
                    "data": {
                        "path": REVIEW_CWD,
                        "ticket": "CBRD-28281",
                        "space_label": "CBRD-28281-pr-8493",
                        "reused": True,
                    }
                }
            )

        with patch("herdr_commander.herdr_client._run_subprocess", side_effect=fake_run):
            meta = create_workspace_cubrid_pr("8493")
            name_meta = resolve_cubrid_pr_name("8493")
        self.assertEqual(
            calls,
            [
                ["cubrid-worktree", "review", "8493", "--reuse", "--no-herdr", "--json"],
                ["cubrid-worktree", "name", "--pr", "8493", "--json"],
            ],
        )
        self.assertEqual(meta["cwd"], REVIEW_CWD)
        self.assertEqual(meta["space_label"], "CBRD-28281-pr-8493")
        self.assertIsNone(meta["workspace_id"])
        self.assertEqual(name_meta["space_label"], "CBRD-28281-pr-8493")

    def test_creates_isolated_pr_space_instead_of_returning_caller_lead_pane(self) -> None:
        before = _ticket_space_snapshot()
        created = _with_pr_space(before)
        launched = _with_pr_space(before, agent_kind="claude")
        created_spaces: list[tuple[str, str]] = []
        started_names: list[str] = []

        def create_cwd(label: str, cwd: str) -> dict:
            created_spaces.append((label, cwd))
            return {"workspace_id": "w8", "tab_id": "w8:t1", "pane_id": "w8:p1", "cwd": cwd}

        # Even if an older cubrid-worktree reports the ticket Space, hcmd ignores it.
        plan, result, started = _ensure_pr(
            [before, created, launched],
            review_meta={
                "workspace_id": "w7",
                "pane_id": "w7:p9",
                "cwd": REVIEW_CWD,
                "ticket": "CBRD-28281",
            },
            create_cwd=create_cwd,
            started_names=started_names,
        )
        self.assertEqual(plan.workspace_action, "create_cubrid_pr")
        self.assertEqual(created_spaces, [("CBRD-28281-pr-8493", REVIEW_CWD)])
        self.assertEqual(started, ["w8:p1"])
        self.assertEqual(started_names, ["cbrd-28281-pr-8493"])
        self.assertEqual(result.workspace_id, "w8")
        self.assertEqual(result.label, "CBRD-28281-pr-8493")
        self.assertEqual(result.pane_id, "w8:p1")
        self.assertEqual(result.agent_name, "cbrd-28281-pr-8493")
        self.assertNotEqual(result.pane_id, "w7:p1")

    def test_retry_reuses_existing_pr_space_without_creating_another(self) -> None:
        existing = _with_pr_space(_ticket_space_snapshot(), agent_kind="claude")
        # Plan stage already finds the CBRD-28281-pr-8493 Space; nothing is created.
        plan, result, started = _ensure_pr(
            [existing],
            review_meta={"cwd": REVIEW_CWD},
            create_cwd=lambda *_a: self.fail("must not create a second PR Space"),
        )
        self.assertEqual(plan.workspace_action, "reuse")
        self.assertEqual(plan.label, "CBRD-28281-pr-8493")
        self.assertEqual(result.workspace_id, "w8")
        self.assertEqual(result.label, "CBRD-28281-pr-8493")
        self.assertEqual(result.agent_name, "cbrd-28281-pr-8493")
        self.assertEqual(started, [])

    def test_falls_back_to_pr_label_when_review_has_no_ticket(self) -> None:
        before = _ticket_space_snapshot()
        no_ticket_cwd = "/tmp/cb/PR-8493"
        created = _with_pr_space(before, label="PR-8493", cwd=no_ticket_cwd)
        launched = _with_pr_space(before, label="PR-8493", cwd=no_ticket_cwd, agent_kind="claude")
        created_spaces: list[tuple[str, str]] = []
        started_names: list[str] = []

        def create_cwd(label: str, cwd: str) -> dict:
            created_spaces.append((label, cwd))
            return {"workspace_id": "w8", "tab_id": "w8:t1", "pane_id": "w8:p1", "cwd": cwd}

        plan, result, started = _ensure_pr(
            [before, created, launched],
            review_meta={"cwd": no_ticket_cwd, "ticket": None},
            create_cwd=create_cwd,
            started_names=started_names,
        )
        self.assertEqual(plan.workspace_action, "create_cubrid_pr")
        self.assertEqual(created_spaces, [("PR-8493", no_ticket_cwd)])
        self.assertEqual(started, ["w8:p1"])
        self.assertEqual(started_names, ["pr-8493"])
        self.assertEqual(result.label, "PR-8493")
        self.assertEqual(result.agent_name, "pr-8493")

    def test_ticket_present_normalizes_case_and_reuses_by_pr_label(self) -> None:
        before = _ticket_space_snapshot()
        ticket_only_cwd = "/tmp/cb/CBRD-28281"
        created = _with_pr_space(before, label="CBRD-28281-pr-8493", cwd=ticket_only_cwd)
        launched = _with_pr_space(
            before, label="CBRD-28281-pr-8493", cwd=ticket_only_cwd, agent_kind="claude"
        )
        created_spaces: list[tuple[str, str]] = []
        started_names: list[str] = []

        def create_cwd(label: str, cwd: str) -> dict:
            created_spaces.append((label, cwd))
            return {"workspace_id": "w8", "tab_id": "w8:t1", "pane_id": "w8:p1", "cwd": cwd}

        _plan, result, started = _ensure_pr(
            [before, created, launched],
            review_meta={"cwd": ticket_only_cwd, "ticket": " cbrd-28281 "},
            create_cwd=create_cwd,
            started_names=started_names,
        )
        self.assertEqual(created_spaces, [("CBRD-28281-pr-8493", ticket_only_cwd)])
        self.assertEqual(started, ["w8:p1"])
        self.assertEqual(started_names, ["cbrd-28281-pr-8493"])
        self.assertEqual(result.label, "CBRD-28281-pr-8493")

        reuse_plan = plan_ensure(
            parse_snapshot(launched, self_workspace_id="w7", path_exists=lambda _p: True),
            label=None,
            cwd=None,
            ticket=None,
            pr_number="8493",
            launcher_name="claude",
        )
        self.assertEqual(reuse_plan.workspace_action, "reuse")
        self.assertEqual(reuse_plan.existing_workspace_id, "w8")
        self.assertEqual(reuse_plan.label, "CBRD-28281-pr-8493")

    def test_explicit_label_override_is_preserved_for_pr_space(self) -> None:
        before = _ticket_space_snapshot()
        created = _with_pr_space(before, label="custom-pr-review")
        launched = _with_pr_space(before, label="custom-pr-review", agent_kind="claude")
        created_spaces: list[tuple[str, str]] = []

        def create_cwd(label: str, cwd: str) -> dict:
            created_spaces.append((label, cwd))
            return {"workspace_id": "w8", "tab_id": "w8:t1", "pane_id": "w8:p1", "cwd": cwd}

        _plan, result, _started = _ensure_pr(
            [before, created, launched],
            review_meta={"cwd": REVIEW_CWD, "ticket": "CBRD-28281"},
            create_cwd=create_cwd,
            label="custom-pr-review",
        )
        self.assertEqual(created_spaces, [("custom-pr-review", REVIEW_CWD)])
        self.assertEqual(result.label, "custom-pr-review")

    def test_locate_ensured_pr_space_never_falls_back_to_ticket_space_without_wid(self) -> None:
        before = _ticket_space_snapshot()
        with self.assertRaises(CliError) as err:
            _ensure_pr(
                [before],
                review_meta={"cwd": "/tmp/cb/missing-review-dir", "ticket": "CBRD-28281"},
                create_cwd=lambda _label, _cwd: {},
                self_ws="w4",
            )
        self.assertEqual(err.exception.code, "ENSURE_SPACE_MISSING")
        self.assertIn("CBRD-28281-pr-8493", err.exception.message)

    def test_space_label_present_wins_over_ticket_derivation(self) -> None:
        before = _ticket_space_snapshot()
        created = _with_pr_space(before, label="APIS-1087-pr-8493")
        launched = _with_pr_space(before, label="APIS-1087-pr-8493", agent_kind="claude")
        created_spaces: list[tuple[str, str]] = []
        started_names: list[str] = []

        def create_cwd(label: str, cwd: str) -> dict:
            created_spaces.append((label, cwd))
            return {"workspace_id": "w8", "tab_id": "w8:t1", "pane_id": "w8:p1", "cwd": cwd}

        _plan, result, started = _ensure_pr(
            [before, created, launched],
            review_meta={
                "cwd": REVIEW_CWD,
                "ticket": "CBRD-28281",
                "space_label": "APIS-1087-pr-8493",
            },
            create_cwd=create_cwd,
            started_names=started_names,
        )
        self.assertEqual(created_spaces, [("APIS-1087-pr-8493", REVIEW_CWD)])
        self.assertEqual(started, ["w8:p1"])
        self.assertEqual(started_names, ["apis-1087-pr-8493"])
        self.assertEqual(result.label, "APIS-1087-pr-8493")
        self.assertEqual(result.agent_name, "apis-1087-pr-8493")

    def test_dry_run_resolves_pr_space_label_via_naming_command_and_falls_back_gracefully(
        self,
    ) -> None:
        before = _ticket_space_snapshot()
        plan = plan_ensure(
            parse_snapshot(before, self_workspace_id="w7", path_exists=lambda _p: True),
            label=None,
            cwd=None,
            ticket=None,
            pr_number="8493",
            launcher_name="claude",
        )
        resolved = execute_ensure(
            plan,
            client=SnapshotSequence([before]),
            create_cwd=lambda *_a: self.fail("dry_run must not create Space"),
            create_ticket=lambda *_a, **_kw: self.fail("dry_run must not create ticket"),
            create_pr=lambda *_a: self.fail("dry_run must not call create_pr"),
            resolve_pr_name=lambda _pr: {
                "cwd": REVIEW_CWD,
                "ticket": "CBRD-28281",
                "space_label": "CBRD-28281-pr-8493",
            },
            run_pane=lambda *_a: None,
            start_agent=lambda *_a, **_kw: self.fail("dry_run must not start agent"),
            env={},
            self_workspace_id="w7",
            dry_run=True,
        )
        self.assertTrue(resolved.dry_run)
        self.assertEqual(resolved.label, "CBRD-28281-pr-8493")
        self.assertEqual(resolved.agent_name, "cbrd-28281-pr-8493")
        self.assertEqual(resolved.cwd, REVIEW_CWD)

        def fail_name(_pr: str) -> dict:
            raise CliError("CUBRID_WORKTREE_FAILED", "unsupported", "upgrade cubrid-worktree")

        fallback = execute_ensure(
            plan,
            client=SnapshotSequence([before]),
            create_cwd=lambda *_a: self.fail("dry_run must not create Space"),
            create_ticket=lambda *_a, **_kw: self.fail("dry_run must not create ticket"),
            create_pr=lambda *_a: self.fail("dry_run must not call create_pr"),
            resolve_pr_name=fail_name,
            run_pane=lambda *_a: None,
            start_agent=lambda *_a, **_kw: self.fail("dry_run must not start agent"),
            env={},
            self_workspace_id="w7",
            dry_run=True,
        )
        self.assertTrue(fallback.dry_run)
        self.assertEqual(fallback.label, "PR-8493")
        self.assertEqual(fallback.agent_name, "pr-8493")

    def test_reuses_unlabelled_space_already_running_in_review_worktree(self) -> None:
        # A review worktree named after its ticket carries no `pr-N` token, so only the
        # post-creation cwd lookup can bind it to the Space already running there.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ticket_named_cwd = os.path.join(tmp.name, "CBRD-28290")
        os.mkdir(ticket_named_cwd)
        snap = _append_workspace(
            _ticket_space_snapshot(),
            workspace_id="w9",
            label="review-scratch",
            number=9,
            tab_id="w9:t1",
            pane_id="w9:p1",
            cwd=ticket_named_cwd,
            agent_kind="claude",
            agent_status="idle",
            agent_name="review-scratch",
            interactive_ready=True,
        )
        plan, result, started = _ensure_pr(
            [snap],
            review_meta={"cwd": ticket_named_cwd},
            create_cwd=lambda *_a: self.fail("must reuse the Space bound to the review cwd"),
        )
        self.assertEqual(plan.workspace_action, "create_cubrid_pr")
        self.assertEqual(result.workspace_id, "w9")
        self.assertEqual(result.agent_action, "reuse")
        self.assertEqual(started, [])

    def test_caller_space_in_review_worktree_is_never_reused(self) -> None:
        # The caller's own Space lead runs in the review worktree cwd.
        before = _ticket_space_snapshot(lead_cwd=REVIEW_CWD)
        with self.assertRaises(CliError) as err:
            _ensure_pr(
                [before],
                review_meta={"cwd": REVIEW_CWD},
                # A misbehaving placement that hands back the caller's Space is refused.
                create_cwd=lambda label, cwd: {"workspace_id": "w7", "cwd": cwd},
            )
        self.assertEqual(err.exception.code, "ENSURE_TARGETS_CALLER")

    def test_plan_does_not_reuse_ticket_space_matched_only_by_agent_name(self) -> None:
        snap = _append_workspace(
            load_fixture(),
            workspace_id="w7",
            label="CBRD-28281",
            number=7,
            tab_id="w7:t1",
            pane_id="w7:p1",
            cwd="/tmp/cb/CBRD-28281",
            agent_kind="claude",
            agent_status="working",
            agent_name="lead-pr-8493",
            interactive_ready=True,
        )
        plan = plan_ensure(
            parse_snapshot(snap, self_workspace_id="w4", path_exists=lambda _p: True),
            label=None,
            cwd=None,
            ticket=None,
            pr_number="8493",
            launcher_name="claude",
        )
        self.assertEqual(plan.workspace_action, "create_cubrid_pr")
        self.assertIsNone(plan.existing_workspace_id)

    def test_missing_review_path_fails_clearly(self) -> None:
        before = _ticket_space_snapshot()
        with self.assertRaises(CliError) as err:
            _ensure_pr([before], review_meta={"cwd": None}, create_cwd=lambda *_a: {})
        self.assertEqual(err.exception.code, "CUBRID_WORKTREE_FAILED")


if __name__ == "__main__":
    unittest.main()
