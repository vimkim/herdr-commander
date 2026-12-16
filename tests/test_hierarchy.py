from __future__ import annotations

import copy
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from herdr_commander.cli import _dispatch, _resolve_cap, build_parser
from herdr_commander.formatters import OutputMode
from herdr_commander.models import (
    DEFAULT_MAX_SESSION_AGENTS,
    DEFAULT_MAX_SPACE_AGENTS,
    DEFAULT_MAX_SUB_TABS,
    DEFAULT_MAX_WORKER_PANES,
    CliError,
)
from herdr_commander.orchestrate import (
    choose_split_target,
    execute_pane_close,
    execute_pane_spawn,
    execute_tab_close,
    execute_tab_send,
    execute_tab_spawn,
    execute_tab_wait,
    plan_pane_spawn,
    plan_tab_spawn,
)
from herdr_commander.snapshot import (
    count_session_agents,
    count_workspace_non_primary_agents,
    parse_workspace_tabs,
    resolve_caller_context,
    resolve_pane_target,
    resolve_tab_target,
    strip_tab_decorations,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "snapshot_sample.json"


def load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


class FakeClient:
    def __init__(self, snapshots: list[dict], *, detection_text: str = "") -> None:
        self._snapshots = snapshots
        self._idx = 0
        self._detection_text = detection_text

    def snapshot(self) -> dict:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    def read_detection(self, _pane_id: str) -> str:
        return self._detection_text


class HierarchySnapshotTests(unittest.TestCase):
    def test_strip_tab_decorations_and_target_resolution(self) -> None:
        self.assertEqual(strip_tab_decorations("2 ▶ review [t2]"), "review")
        self.assertEqual(strip_tab_decorations("1 ! lead [t4]"), "lead")
        self.assertEqual(strip_tab_decorations("build-worker"), "build-worker")

        raw = load_fixture()
        raw["tabs"][1]["label"] = "2 ▶ build-worker [t2]"
        tabs = parse_workspace_tabs(raw, "w1", path_exists=lambda _p: True)

        self.assertEqual(resolve_tab_target(tabs, "t2").tab_id, "w1:t2")
        self.assertEqual(resolve_tab_target(tabs, "w1:p4").tab_id, "w1:t4")
        self.assertEqual(resolve_tab_target(tabs, "build-worker").tab_id, "w1:t2")

        w2_tabs = parse_workspace_tabs(raw, "w2", path_exists=lambda _p: True)
        self.assertEqual(resolve_pane_target(w2_tabs[0].panes, "p5").pane_id, "w2:p5")
        self.assertEqual(resolve_pane_target(w2_tabs[0].panes, "2").pane_id, "w2:p5")

    def test_resolve_caller_context_roles_and_non_t1_lead(self) -> None:
        raw = load_fixture()

        # w2:t4/w2:p4 is the first tab even though its ID is t4.
        lead_ctx = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        self.assertEqual(lead_ctx.role, "space_lead")

        # Worker env override forces tab_lead even if index were 0.
        worker_tab_env = resolve_caller_context(
            raw,
            {
                "HERDR_WORKSPACE_ID": "w2",
                "HERDR_TAB_ID": "w2:t4",
                "HERDR_PANE_ID": "w2:p4",
                "HERDR_TAB_ROLE": "worker",
            },
        )
        self.assertEqual(worker_tab_env.role, "tab_lead")

        # Non-primary tab primary pane -> tab_lead.
        tab_lead_ctx = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t2", "HERDR_PANE_ID": "w1:p2"},
        )
        self.assertEqual(tab_lead_ctx.role, "tab_lead")

        # Second pane in a tab -> pane_worker.
        worker_ctx = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p5"},
        )
        self.assertEqual(worker_ctx.role, "pane_worker")

        # HERDR_PANE_ROLE=worker forces pane_worker.
        worker_env_ctx = resolve_caller_context(
            raw,
            {
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_TAB_ID": "w1:t2",
                "HERDR_PANE_ID": "w1:p2",
                "HERDR_PANE_ROLE": "worker",
            },
        )
        self.assertEqual(worker_env_ctx.role, "pane_worker")

    def test_workspace_and_session_agent_counts(self) -> None:
        raw = load_fixture()
        tabs = parse_workspace_tabs(raw, "w1", path_exists=lambda _p: True)
        # w1:p1 is primary; w1:p2 (agy) and w1:p4 (codex) are non-primary agents.
        self.assertEqual(count_workspace_non_primary_agents(tabs), 2)
        # Every AI agent pane counts regardless of status (done/working/blocked/idle);
        # shell panes w2:p5 and w5:p1 do not.
        self.assertEqual(count_session_agents(raw), 7)


class HierarchyOrchestrateTests(unittest.TestCase):
    def test_tab_spawn_caps_and_role_guards(self) -> None:
        raw = load_fixture()
        tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        space_lead = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"},
        )
        tab_lead = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t2", "HERDR_PANE_ID": "w1:p2"},
        )

        # Tab Lead cannot spawn tabs.
        with self.assertRaises(CliError) as ctx:
            plan_tab_spawn(
                caller=tab_lead,
                tabs=tabs,
                label="review",
                cwd="/tmp",
                launcher_name="ai-agent",
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "NOT_SPACE_LEAD")

        # Sub-tab cap enforced (w1 already has 2 sub-tabs).
        with self.assertRaises(CliError) as ctx:
            plan_tab_spawn(
                caller=space_lead,
                tabs=tabs,
                label="review",
                cwd="/tmp",
                launcher_name="shell",
                max_sub_tabs=2,
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "TAB_LIMIT_REACHED")

        # Space AI agent cap enforced for AI launchers, bypassed for shell.
        with self.assertRaises(CliError) as ctx:
            plan_tab_spawn(
                caller=space_lead,
                tabs=tabs,
                label="review",
                cwd="/tmp",
                launcher_name="ai-agent",
                max_space_agents=2,
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "SPACE_AGENT_LIMIT_REACHED")

        shell_plan = plan_tab_spawn(
            caller=space_lead,
            tabs=tabs,
            label="tests",
            cwd="/tmp",
            launcher_name="shell",
            max_space_agents=2,
            max_session_agents=1,
            dir_exists=lambda _p: True,
        )
        self.assertEqual(shell_plan.launcher, "shell")

        # Session working agent cap enforced for AI launchers.
        with self.assertRaises(CliError) as ctx:
            plan_tab_spawn(
                caller=space_lead,
                tabs=tabs,
                label="review",
                cwd="/tmp",
                launcher_name="ay",
                max_space_agents=4,
                max_session_agents=2,
                session_agents=2,
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "SESSION_AGENT_LIMIT_REACHED")

    def test_execute_tab_spawn_tags_worker_and_prompts(self) -> None:
        raw_before = load_fixture()
        raw_after = copy.deepcopy(raw_before)
        raw_after["tabs"].append(
            {
                "agent_status": "idle",
                "focused": False,
                "label": "review",
                "number": 5,
                "pane_count": 1,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        raw_after["panes"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp/repo",
                "foreground_cwd": "/tmp/repo",
                "focused": False,
                "pane_id": "w1:p5",
                "revision": 999,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        raw_after["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp/repo",
                "interactive_ready": True,
                "name": "review",
                "pane_id": "w1:p5",
                "revision": 999,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )

        caller = resolve_caller_context(
            raw_before,
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"},
        )
        tabs = parse_workspace_tabs(raw_before, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        plan = plan_tab_spawn(
            caller=caller,
            tabs=tabs,
            label="review",
            cwd="/tmp/repo",
            launcher_name="ai-agent",
            prompt="Review current diff.",
            dir_exists=lambda _p: True,
        )

        calls: list[tuple[str, object]] = []

        def fake_create_tab(workspace_id: str, *, label: str, cwd: str, env_vars=None):
            calls.append(("tab_create", (workspace_id, label, cwd, dict(env_vars or {}))))
            return {"workspace_id": workspace_id, "tab_id": "w1:t5", "pane_id": "w1:p5"}

        def fake_run_pane(pane_id: str, command: str):
            calls.append(("pane_run", (pane_id, command)))

        def fake_prompt(pane_id: str, prompt: str, *, wait: bool = False, timeout_ms=None):
            calls.append(("agent_prompt", (pane_id, prompt, wait)))
            return {}

        res = execute_tab_spawn(
            plan,
            client=FakeClient([raw_after]),
            create_tab=fake_create_tab,
            run_pane=fake_run_pane,
            start_agent=lambda *_a, **_kw: {},
            prompt_fn=fake_prompt,
            env={},
            select_backend=lambda: "ay",
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res.tab_id, "w1:t5")
        self.assertEqual(res.pane_id, "w1:p5")
        self.assertEqual(res.agent_kind, "agy")
        self.assertTrue(res.prompt_sent)
        self.assertEqual(
            calls[0],
            ("tab_create", ("w1", "review", "/tmp/repo", {"HERDR_TAB_ROLE": "worker"})),
        )
        self.assertEqual(calls[1], ("pane_run", ("w1:p5", "ai-agent")))
        self.assertEqual(calls[2], ("agent_prompt", ("w1:p5", "Review current diff.", False)))

    def test_pane_2x2_auto_layout_and_worker_caps(self) -> None:
        raw = load_fixture()
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        tab = tabs[0]
        # 1 pane -> right from p1
        self.assertEqual(choose_split_target(tab.panes[:1], "auto"), ("w2:p4", "right"))
        # 2 panes -> down from p2
        self.assertEqual(choose_split_target(tab.panes, "auto"), ("w2:p5", "down"))
        # 3 panes -> down from p1
        three_panes = (*tab.panes, tab.panes[1])
        self.assertEqual(choose_split_target(three_panes, "auto"), ("w2:p4", "down"))

        worker = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p5"},
        )
        with self.assertRaises(CliError) as ctx:
            plan_pane_spawn(
                caller=worker,
                tabs=tabs,
                cwd="/tmp",
                launcher_name="shell",
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "NOT_TAB_LEAD")

        tab_lead = resolve_caller_context(
            raw,
            {
                "HERDR_WORKSPACE_ID": "w2",
                "HERDR_TAB_ID": "w2:t4",
                "HERDR_PANE_ID": "w2:p4",
                "HERDR_TAB_ROLE": "worker",
            },
        )
        with self.assertRaises(CliError) as ctx:
            plan_pane_spawn(
                caller=tab_lead,
                tabs=tabs,
                cwd="/tmp",
                launcher_name="shell",
                max_worker_panes=1,
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "PANE_LIMIT_REACHED")

    def test_default_caps_only_limit_session_total(self) -> None:
        self.assertEqual(DEFAULT_MAX_SESSION_AGENTS, 50)
        self.assertEqual(DEFAULT_MAX_SPACE_AGENTS, 0)
        self.assertEqual(DEFAULT_MAX_SUB_TABS, 0)
        self.assertEqual(DEFAULT_MAX_WORKER_PANES, 0)

    def test_pane_auto_layout_splits_largest_pane_beyond_2x2(self) -> None:
        raw = load_fixture()
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        base = tabs[0].panes[0]

        def pane(pid: str, width: int | None, height: int | None):
            return dataclasses.replace(base, pane_id=pid, width=width, height=height)

        # 2x2 grid on a 184x56 tab: every quadrant is 92x28 -> wide, split the first right.
        grid = [pane(f"w2:q{i}", 92, 28) for i in range(4)]
        self.assertEqual(choose_split_target(grid, "auto"), ("w2:q0", "right"))
        # After that split, the largest remaining quadrant is chosen.
        grid_5 = [pane("w2:q0", 46, 28), pane("w2:q4", 46, 28), *grid[1:]]
        self.assertEqual(choose_split_target(grid_5, "auto"), ("w2:q1", "right"))
        # A tall pane is split down.
        tall = [pane("w2:a", 40, 56), pane("w2:b", 60, 50), *grid[2:]]
        self.assertEqual(choose_split_target(tall, "auto"), ("w2:b", "down"))
        # Without full geometry, fall back to splitting panes[0] down.
        partial = [pane("w2:x", None, None), *grid[1:]]
        self.assertEqual(choose_split_target(partial, "auto"), ("w2:x", "down"))

    def test_layout_rect_parsed_into_pane_size(self) -> None:
        raw = load_fixture()
        raw["layouts"][0]["panes"] = [
            {"pane_id": "w2:p4", "rect": {"x": 0, "y": 0, "width": 92, "height": 56}},
            {"pane_id": "w2:p5", "rect": {"x": 92, "y": 0, "width": 92, "height": 56}},
        ]
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        self.assertEqual([(p.width, p.height) for p in tabs[0].panes], [(92, 56), (92, 56)])
        # Legacy string layout entries leave sizes unset.
        legacy = parse_workspace_tabs(load_fixture(), "w2", self_tab_id="w2:t4")
        self.assertEqual([(p.width, p.height) for p in legacy[0].panes], [(None, None)] * 2)

    def test_pane_and_tab_spawn_defaults_are_unlimited_except_session(self) -> None:
        raw = load_fixture()
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        tab_lead = resolve_caller_context(
            raw,
            {
                "HERDR_WORKSPACE_ID": "w2",
                "HERDR_TAB_ID": "w2:t4",
                "HERDR_PANE_ID": "w2:p4",
                "HERDR_TAB_ROLE": "worker",
            },
        )
        base = tabs[0].panes[0]

        def with_workers(n: int):
            panes = (base, *(dataclasses.replace(base, pane_id=f"w2:w{i}") for i in range(n)))
            return [dataclasses.replace(tabs[0], panes=panes), *tabs[1:]]

        # 40 existing AI workers: no pane or Space cap applies by default.
        many = with_workers(40)
        plan = plan_pane_spawn(
            caller=tab_lead,
            tabs=many,
            cwd="/tmp",
            launcher_name="ai-agent",
            session_agents=49,
            dir_exists=lambda _p: True,
        )
        self.assertEqual((plan.max_worker_panes, plan.max_space_agents), (0, 0))
        self.assertEqual(plan.max_session_agents, 50)
        # The 51st live AI agent in the session is refused; shell is not.
        with self.assertRaises(CliError) as ctx:
            plan_pane_spawn(
                caller=tab_lead,
                tabs=many,
                cwd="/tmp",
                launcher_name="ai-agent",
                session_agents=50,
                dir_exists=lambda _p: True,
            )
        self.assertEqual(ctx.exception.code, "SESSION_AGENT_LIMIT_REACHED")
        shell = plan_pane_spawn(
            caller=tab_lead,
            tabs=many,
            cwd="/tmp",
            launcher_name="shell",
            session_agents=50,
            dir_exists=lambda _p: True,
        )
        self.assertEqual(shell.launcher, "shell")

        space_lead = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        many_tabs = [
            tabs[0],
            *(dataclasses.replace(tabs[0], tab_id=f"w2:x{i}", is_primary=False) for i in range(30)),
        ]
        tab_plan = plan_tab_spawn(
            caller=space_lead,
            tabs=many_tabs,
            label="extra",
            cwd="/tmp",
            launcher_name="ai-agent",
            session_agents=10,
            dir_exists=lambda _p: True,
        )
        self.assertEqual(tab_plan.max_sub_tabs, 0)

    def test_close_guards_for_primary_tab_and_primary_pane(self) -> None:
        raw = load_fixture()
        space_lead = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"},
        )
        tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")

        with self.assertRaises(CliError) as ctx:
            execute_tab_close(
                caller=space_lead,
                tab=tabs[0],
                dry_run=False,
                close_tab=lambda _id: None,
            )
        self.assertEqual(ctx.exception.code, "CANNOT_CLOSE_PRIMARY_TAB")

        closed: list[str] = []
        res = execute_tab_close(
            caller=space_lead,
            tab=tabs[1],
            dry_run=False,
            close_tab=closed.append,
        )
        self.assertEqual(res.tab_id, "w1:t2")
        self.assertEqual(closed, ["w1:t2"])

        w2_lead = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        w2_tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        with self.assertRaises(CliError) as ctx:
            execute_pane_close(
                caller=w2_lead,
                pane=w2_tabs[0].panes[0],
                dry_run=False,
                close_pane=lambda _id: None,
            )
        self.assertEqual(ctx.exception.code, "CANNOT_CLOSE_PRIMARY_PANE")

        with self.assertRaises(CliError) as ctx:
            execute_tab_send(
                caller=space_lead,
                tab=tabs[0],
                prompt="hi",
                wait=False,
                timeout=30.0,
                force=False,
                dry_run=True,
                prompt_fn=lambda *_a, **_kw: {},
            )
        self.assertEqual(ctx.exception.code, "CANNOT_SEND_TO_SELF")

    def test_cli_tab_and_pane_dry_run_dispatch(self) -> None:
        raw = load_fixture()
        parser = build_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "repo"
            repo_dir.mkdir()
            for item in (*raw["panes"], *raw["agents"]):
                if item["workspace_id"] == "w1":
                    item["cwd"] = str(repo_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(repo_dir)

            client = FakeClient([raw])
            mode = OutputMode("json", False, False, False)
            env = {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"}

            ns_tab = parser.parse_args(
                ["tab", "spawn", "--label", "ci", "--launcher", "ai-agent", "--dry-run", "--json"]
            )
            with patch("herdr_commander.cli.ai_agent_select_backend", return_value="ai-round"):
                tab_out = json.loads(_dispatch(ns_tab, client, env, "w1", mode))
            self.assertTrue(tab_out["data"]["dry_run"])
            self.assertEqual(tab_out["data"]["agent_kind"], "claude")

            ns_pane = parser.parse_args(
                [
                    "pane",
                    "spawn",
                    "--launcher",
                    "shell",
                    "--cmd",
                    "just test",
                    "--dry-run",
                    "--json",
                ]
            )
            pane_out = json.loads(_dispatch(ns_pane, client, env, "w1", mode))
            self.assertTrue(pane_out["data"]["dry_run"])
            self.assertEqual(pane_out["data"]["direction"], "right")
            self.assertEqual(pane_out["data"]["shell_cmd"], "just test")

            # Execute pane spawn shell runs pane_split + pane_run.
            split_calls: list[tuple[object, ...]] = []
            run_calls: list[tuple[str, str]] = []
            tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
            caller = resolve_caller_context(raw, env)
            plan = plan_pane_spawn(
                caller=caller,
                tabs=tabs,
                cwd=str(repo_dir),
                launcher_name="shell",
                shell_cmd="just test",
            )
            pane_res = execute_pane_spawn(
                plan,
                client=client,
                split_pane=lambda pid, *, direction, cwd, env_vars=None: (
                    split_calls.append((pid, direction, cwd, dict(env_vars or {})))
                    or {"pane_id": "w1:p9"}
                ),
                run_pane=lambda pid, cmd: run_calls.append((pid, cmd)),
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env=env,
            )
            self.assertEqual(pane_res.pane_id, "w1:p9")
            self.assertEqual(split_calls[0][3], {"HERDR_PANE_ROLE": "worker"})
            self.assertEqual(run_calls, [("w1:p9", "just test")])

    def test_cap_env_var_precedence_and_legacy_fallback(self) -> None:
        vars_tuple = ("HCMD_MAX_SUB_TABS", "HSS_MAX_SUB_TABS")
        self.assertEqual(_resolve_cap(None, {}, vars_tuple, 8), 8)
        self.assertEqual(_resolve_cap(None, {"HSS_MAX_SUB_TABS": "5"}, vars_tuple, 8), 5)
        self.assertEqual(
            _resolve_cap(None, {"HCMD_MAX_SUB_TABS": "6", "HSS_MAX_SUB_TABS": "5"}, vars_tuple, 8),
            6,
        )
        self.assertEqual(_resolve_cap(3, {"HCMD_MAX_SUB_TABS": "6"}, vars_tuple, 8), 3)

    def test_tab_and_pane_spawn_trigger_trust_only_for_agents(self) -> None:
        raw = load_fixture()
        after_tab = copy.deepcopy(raw)
        after_tab["tabs"].append(
            {
                "agent_status": "idle",
                "focused": False,
                "label": "review",
                "number": 5,
                "pane_count": 1,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        after_tab["panes"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp",
                "foreground_cwd": "/tmp",
                "focused": False,
                "pane_id": "w1:p5",
                "revision": 103,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        after_tab["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp",
                "interactive_ready": True,
                "name": "review",
                "pane_id": "w1:p5",
                "revision": 103,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        after_pane = copy.deepcopy(raw)
        after_pane["panes"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/tmp",
                "foreground_cwd": "/tmp",
                "focused": False,
                "pane_id": "w1:p6",
                "revision": 104,
                "tab_id": "w1:t1",
                "workspace_id": "w1",
            }
        )
        after_pane["agents"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/tmp",
                "interactive_ready": True,
                "name": "worker",
                "pane_id": "w1:p6",
                "revision": 104,
                "tab_id": "w1:t1",
                "workspace_id": "w1",
            }
        )

        trust_calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_trust(cwd: str, kinds: object, _env: object) -> list[str]:
            trust_calls.append((cwd, tuple(kinds)))  # type: ignore[arg-type]
            return []

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "repo"
            repo_dir.mkdir()
            env = {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"}
            tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
            caller = resolve_caller_context(raw, env)

            tab_plan = plan_tab_spawn(
                caller=caller,
                tabs=tabs,
                label="review",
                cwd=str(repo_dir),
                launcher_name="ay",
            )
            execute_tab_spawn(
                tab_plan,
                client=FakeClient([after_tab]),
                create_tab=lambda wid, *, label, cwd, env_vars=None: {
                    "tab_id": "w1:t5",
                    "pane_id": "w1:p5",
                },
                run_pane=lambda *_a: None,
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env=env,
                trust_workspace=fake_trust,
                poll_interval=0.0,
                sleep_fn=lambda _s: None,
            )

            pane_plan = plan_pane_spawn(
                caller=caller,
                tabs=tabs,
                cwd=str(repo_dir),
                launcher_name="ai-round",
            )
            execute_pane_spawn(
                pane_plan,
                client=FakeClient([after_pane]),
                split_pane=lambda pid, *, direction, cwd, env_vars=None: {"pane_id": "w1:p6"},
                run_pane=lambda *_a: None,
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env=env,
                trust_workspace=fake_trust,
                poll_interval=0.0,
                sleep_fn=lambda _s: None,
            )

            # Shell pane spawn does NOT call trust_workspace.
            shell_plan = plan_pane_spawn(
                caller=caller,
                tabs=tabs,
                cwd=str(repo_dir),
                launcher_name="shell",
                shell_cmd="just test",
            )
            execute_pane_spawn(
                shell_plan,
                client=FakeClient([raw]),
                split_pane=lambda pid, *, direction, cwd, env_vars=None: {"pane_id": "w1:p7"},
                run_pane=lambda *_a: None,
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env=env,
                trust_workspace=fake_trust,
            )

            self.assertEqual(
                trust_calls,
                [
                    (str(repo_dir), ("agy",)),
                    (str(repo_dir), ("claude",)),
                ],
            )

    def test_tab_workspace_target_from_external_orchestrator_and_guards(self) -> None:
        raw = load_fixture()
        parser = build_parser()
        mode = OutputMode("json", False, False, False)

        # External orchestrator (empty Herdr env) can list, spawn, send, and close sub-tabs.
        list_ns = parser.parse_args(["tab", "list", "--workspace", "w1", "--json"])
        list_out = json.loads(_dispatch(list_ns, FakeClient([raw]), {}, None, mode))
        self.assertTrue(list_out["ok"])
        self.assertEqual(list_out["data"]["workspace_id"], "w1")

        # Commander (Space Lead in w4) can also target w1 sub-tabs.
        commander_env = {
            "HERDR_WORKSPACE_ID": "w4",
            "HERDR_TAB_ID": "w4:t1",
            "HERDR_PANE_ID": "w4:p1",
        }
        list_cmd_out = json.loads(_dispatch(list_ns, FakeClient([raw]), commander_env, "w4", mode))
        self.assertEqual(list_cmd_out["data"]["workspace_id"], "w1")

        # External --workspace tab send refuses Tab 1 (primary tab).
        send_primary_ns = parser.parse_args(
            ["tab", "send", "--workspace", "w1", "w1:t1", "--prompt", "hi", "--json"]
        )
        with self.assertRaises(CliError) as primary_ctx:
            _dispatch(send_primary_ns, FakeClient([raw]), {}, None, mode)
        self.assertEqual(primary_ctx.exception.code, "CANNOT_TARGET_PRIMARY_TAB")

        # External --workspace tab close still refuses Tab 1 (primary tab).
        close_primary_ns = parser.parse_args(
            ["tab", "close", "--workspace", "w1", "w1:t1", "--json"]
        )
        with self.assertRaises(CliError) as close_ctx:
            _dispatch(close_primary_ns, FakeClient([raw]), {}, None, mode)
        self.assertEqual(close_ctx.exception.code, "CANNOT_CLOSE_PRIMARY_TAB")

        # Non-primary sub-tab send and close succeed with --workspace.
        idle_raw = copy.deepcopy(raw)
        for t in idle_raw["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "idle"
        for p in idle_raw["panes"]:
            if p["pane_id"] == "w1:p4":
                p["agent_status"] = "idle"
        for a in idle_raw["agents"]:
            if a["pane_id"] == "w1:p4":
                a["agent_status"] = "idle"
                a["status"] = "idle"
                a["interactive_ready"] = True
        sent_prompts: list[tuple[str, str]] = []
        closed_tabs: list[str] = []
        send_sub_ns = parser.parse_args(
            ["tab", "send", "--workspace", "w1", "w1:t4", "--prompt", "run review", "--json"]
        )
        with patch(
            "herdr_commander.cli.agent_prompt",
            side_effect=lambda pid, text, **_kw: sent_prompts.append((pid, text)) or {"ok": True},
        ):
            send_out = json.loads(_dispatch(send_sub_ns, FakeClient([idle_raw]), {}, None, mode))
        self.assertTrue(send_out["ok"])
        self.assertEqual(sent_prompts, [("w1:p4", "run review")])

        close_sub_ns = parser.parse_args(["tab", "close", "--workspace", "w1", "w1:t4", "--json"])
        with patch("herdr_commander.cli.tab_close", side_effect=closed_tabs.append):
            close_out = json.loads(_dispatch(close_sub_ns, FakeClient([raw]), {}, None, mode))
        self.assertTrue(close_out["ok"])
        self.assertEqual(closed_tabs, ["w1:t4"])

        # Tab Lead and Pane Worker inside Herdr are still rejected even with --workspace.
        for bad_env in (
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t2", "HERDR_PANE_ID": "w1:p2"},
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p5"},
        ):
            with self.assertRaises(CliError) as role_ctx:
                _dispatch(list_ns, FakeClient([raw]), bad_env, bad_env["HERDR_WORKSPACE_ID"], mode)
            self.assertEqual(role_ctx.exception.code, "NOT_SPACE_LEAD")

        # External tab spawn with --cwd works with empty env.
        after_tab = copy.deepcopy(raw)
        after_tab["tabs"].append(
            {
                "tab_id": "w1:t5",
                "workspace_id": "w1",
                "label": "2 review-pr-8504 [t5]",
                "number": 5,
                "pane_count": 1,
                "agent_status": "idle",
            }
        )
        after_tab["panes"].append(
            {
                "pane_id": "w1:p5",
                "tab_id": "w1:t5",
                "workspace_id": "w1",
                "agent": "agy",
                "cwd": "/tmp",
                "foreground_cwd": "/tmp",
                "focused": False,
                "agent_status": "idle",
            }
        )
        after_tab["agents"].append(
            {
                "pane_id": "w1:p5",
                "agent": "agy",
                "agent_status": "idle",
                "interactive_ready": True,
                "name": "review-pr-8504",
                "revision": 100,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        working_tab = copy.deepcopy(after_tab)
        working_tab["panes"][-1]["agent_status"] = "working"
        working_tab["agents"][-1]["agent_status"] = "working"
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "rev"
            repo_dir.mkdir()
            spawn_ns = parser.parse_args(
                [
                    "tab",
                    "spawn",
                    "--workspace",
                    "w1",
                    "--label",
                    "review-pr-8504",
                    "--cwd",
                    str(repo_dir),
                    "--launcher",
                    "ay",
                    "--prompt",
                    "review",
                    "--json",
                ]
            )
            with (
                patch(
                    "herdr_commander.cli.tab_create",
                    return_value={"tab_id": "w1:t5", "pane_id": "w1:p5"},
                ),
                patch("herdr_commander.cli.pane_run"),
                patch("herdr_commander.cli.agent_start"),
                patch("herdr_commander.cli.agent_prompt", return_value={"ok": True}),
                patch("herdr_commander.cli.agent_send_keys"),
                patch("herdr_commander.cli.ensure_trusted_workspace", return_value=[]),
            ):
                spawn_out = json.loads(
                    _dispatch(
                        spawn_ns,
                        FakeClient([raw, after_tab, working_tab]),
                        {},
                        None,
                        mode,
                    )
                )
        self.assertTrue(spawn_out["ok"])
        self.assertEqual(spawn_out["data"]["workspace_id"], "w1")
        self.assertEqual(spawn_out["data"]["tab_id"], "w1:t5")

    def test_tab_wait_send_close_resolve_alphanumeric_t_suffix_label(self) -> None:
        raw = copy.deepcopy(load_fixture())
        raw["tabs"].append(
            {
                "tab_id": "w1:t1D",
                "workspace_id": "w1",
                "label": "double-limits [t1D]",
                "number": 5,
                "pane_count": 1,
                "agent_status": "idle",
            }
        )
        raw["panes"].append(
            {
                "pane_id": "w1:p2G",
                "tab_id": "w1:t1D",
                "workspace_id": "w1",
                "agent": "claude",
                "cwd": "/tmp",
                "foreground_cwd": "/tmp",
                "focused": False,
                "agent_status": "idle",
            }
        )
        raw["agents"].append(
            {
                "pane_id": "w1:p2G",
                "agent": "claude",
                "agent_status": "idle",
                "interactive_ready": True,
                "name": "double-limits",
                "revision": 100,
                "tab_id": "w1:t1D",
                "workspace_id": "w1",
            }
        )
        caller = resolve_caller_context(
            raw, {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"}
        )

        class WaitClient:
            def snapshot(self) -> dict:
                return raw

            def read_detection(self, _pid: str) -> str:
                return ""

            def subscribe_events(self, _pids, *, deadline: float):
                return iter(())

        wait_res = execute_tab_wait(
            client=WaitClient(),
            caller=caller,
            until=("idle",),
            target="double-limits",
            timeout=5.0,
            verify_busy=False,
        )
        self.assertEqual([t.tab_id for t in wait_res.matched], ["w1:t1D"])

        tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        tab = resolve_tab_target(tabs, "double-limits")
        sent: list[tuple[str, str]] = []
        execute_tab_send(
            caller=caller,
            tab=tab,
            prompt="check",
            wait=False,
            timeout=10.0,
            force=False,
            dry_run=False,
            prompt_fn=lambda pid, txt, **_kw: sent.append((pid, txt)) or {},
        )
        self.assertEqual(sent, [("w1:p2G", "check")])

        closed: list[str] = []
        execute_tab_close(
            caller=caller,
            tab=tab,
            dry_run=False,
            close_tab=closed.append,
        )
        self.assertEqual(closed, ["w1:t1D"])


if __name__ == "__main__":
    unittest.main()
