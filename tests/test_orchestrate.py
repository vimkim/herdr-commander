from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

from herdr_commander.cli import _dispatch, build_parser
from herdr_commander.formatters import OutputMode
from herdr_commander.herdr_client import ai_agent_select_backend, coalesce_events
from herdr_commander.models import (
    EXIT_CONFIG,
    EXIT_DOMAIN,
    EXIT_USAGE,
    AutoState,
    CliError,
    CommanderRecord,
    DigestResult,
    JumpState,
    WaitResult,
    WhoamiResult,
)
from herdr_commander.orchestrate import (
    LAUNCHERS,
    apply_auto_record,
    apply_auto_reset,
    build_agent_start_args,
    build_commander_kickoff_envelope,
    build_jump_targets_from_digest,
    build_jump_targets_from_spaces,
    build_pane_run_command,
    build_rotate_bootstrap_prompt,
    build_send_audit_entry,
    compact_peek_text,
    compose_send_prompt,
    detect_startup_overlay,
    evaluate_auto_budget,
    execute_digest,
    execute_digest_with_cursor,
    execute_ensure,
    execute_pane_spawn,
    execute_rotate,
    execute_rotate_ack,
    execute_send,
    execute_tab_spawn,
    execute_wait_with_cursor,
    filter_live_jump_targets,
    hash_peek_text,
    normalize_peek_text,
    plan_ensure,
    plan_pane_spawn,
    plan_rotate,
    plan_tab_spawn,
    prompt_claims_commander_identity,
    render_handoff_markdown,
    resolve_back_target,
    resolve_backend_agent,
    resolve_focus_target,
    sanitize_agent_name,
    validate_send,
    validate_send_provenance,
)
from herdr_commander.snapshot import (
    collect_workspace_panes,
    parse_snapshot,
    parse_workspace_tabs,
    resolve_caller_context,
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


class OrchestrateTests(unittest.TestCase):
    def test_launcher_commands_and_env_forwarding(self) -> None:
        cmd = build_pane_run_command(
            LAUNCHERS["ai-round"],
            {
                "CLAUDE_ACCOUNTS_DIR": "/tmp/accounts",
                "CLAUDE_CONFIG_DIR": "/tmp/claude cfg",
                "XDG_STATE_HOME": "/tmp/state",
            },
        )
        self.assertIn("CLAUDE_ACCOUNTS_DIR=/tmp/accounts", cmd)
        self.assertIn("CLAUDE_CONFIG_DIR='/tmp/claude cfg'", cmd)
        self.assertIn("XDG_STATE_HOME=/tmp/state", cmd)
        self.assertTrue(cmd.endswith(" ai-round"))

        codex_args = build_agent_start_args(LAUNCHERS["codex"], {})
        self.assertEqual(
            codex_args,
            ["--profile", "local", "--dangerously-bypass-approvals-and-sandbox"],
        )

        claude_args = build_agent_start_args(
            LAUNCHERS["claude"],
            {"CLAUDE_CONFIG_DIR": "/tmp/custom-claude"},
        )
        self.assertEqual(
            claude_args,
            [
                "--settings",
                "/tmp/custom-claude/local-settings.json",
                "--dangerously-skip-permissions",
            ],
        )

    def test_plan_ensure_reuses_and_guards_occupied_pane(self) -> None:
        raw = load_fixture()
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)

        # Reuse running ay (agy) on api-server.
        plan_reuse = plan_ensure(
            spaces,
            label="api-server",
            cwd=None,
            launcher_name="ay",
        )
        self.assertEqual(plan_reuse.workspace_action, "reuse")
        self.assertEqual(plan_reuse.agent_action, "reuse")
        self.assertEqual(plan_reuse.existing_workspace_id, "w1")

        # Launch ay into existing empty shell workspace cli-tools.
        plan_launch = plan_ensure(
            spaces,
            label="cli-tools",
            cwd=None,
            launcher_name="ay",
        )
        self.assertEqual(plan_launch.workspace_action, "reuse")
        self.assertEqual(plan_launch.agent_action, "launch")
        self.assertEqual(plan_launch.existing_pane_id, "w5:p1")

        # Refuse overwriting claude pane with codex.
        with self.assertRaises(CliError) as ctx:
            plan_ensure(
                spaces,
                label="worker-docs",
                cwd=None,
                launcher_name="codex",
            )
        self.assertEqual(ctx.exception.code, "OCCUPIED_BY_OTHER_AGENT")

        # New workspace plan.
        plan_new = plan_ensure(
            spaces,
            label="new-feature",
            cwd=None,
            launcher_name="ai-best",
        )
        self.assertEqual(plan_new.workspace_action, "create_cwd")
        self.assertEqual(plan_new.agent_action, "launch")
        self.assertEqual(plan_new.label, "new-feature")

    def test_plan_ensure_enforces_session_agent_cap_only_for_new_agents(self) -> None:
        raw = load_fixture()
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)

        # A new Space with an AI launcher is refused at the default cap of 50.
        with self.assertRaises(CliError) as ctx:
            plan_ensure(
                spaces, label="new-feature", cwd=None, launcher_name="ai-best", session_agents=50
            )
        self.assertEqual(ctx.exception.code, "SESSION_AGENT_LIMIT_REACHED")
        ok = plan_ensure(
            spaces, label="new-feature", cwd=None, launcher_name="ai-best", session_agents=49
        )
        self.assertEqual(ok.workspace_action, "create_cwd")

        # Launching an agent into an existing shell Space is a new agent too.
        with self.assertRaises(CliError) as ctx:
            plan_ensure(spaces, label="cli-tools", cwd=None, launcher_name="ay", session_agents=50)
        self.assertEqual(ctx.exception.code, "SESSION_AGENT_LIMIT_REACHED")

        # Reusing a running agent, shell launches, and 0=unlimited are never refused.
        reuse = plan_ensure(
            spaces, label="api-server", cwd=None, launcher_name="ay", session_agents=99
        )
        self.assertEqual(reuse.agent_action, "reuse")
        shell = plan_ensure(
            spaces, label="new-shell", cwd=None, launcher_name="shell", session_agents=99
        )
        self.assertEqual(shell.agent_action, "none")
        unlimited = plan_ensure(
            spaces,
            label="new-feature",
            cwd=None,
            launcher_name="ai-best",
            session_agents=99,
            max_session_agents=0,
        )
        self.assertEqual(unlimited.agent_action, "launch")

    def test_execute_ensure_launches_and_waits_until_ready(self) -> None:
        snap0 = load_fixture()
        snap1 = copy.deepcopy(snap0)
        for p in snap1["panes"]:
            if p["pane_id"] == "w5:p1":
                p["agent"] = "agy"
                p["agent_status"] = "idle"
        snap1["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/home/user/gh/cli-tools",
                "interactive_ready": True,
                "name": "cli-tools",
                "pane_id": "w5:p1",
                "revision": 505,
                "tab_id": "w5:t1",
                "workspace_id": "w5",
            }
        )

        spaces0 = parse_snapshot(snap0, path_exists=lambda _p: True)
        plan = plan_ensure(
            spaces0,
            label="cli-tools",
            cwd=None,
            launcher_name="ay",
        )
        ran: list[tuple[str, str]] = []
        result = execute_ensure(
            plan,
            client=FakeClient([snap0, snap1]),
            create_cwd=lambda _l, _c: {},
            run_pane=lambda pid, cmd: ran.append((pid, cmd)),
            start_agent=lambda _name, _kind, _pane_id, _extra_args, *, timeout_ms=45000: {},
            env={},
            dry_run=False,
            ready_timeout=5.0,
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(ran, [("w5:p1", "ay")])
        self.assertEqual(result.workspace_action, "reuse")
        self.assertEqual(result.agent_action, "launch")
        self.assertEqual(result.agent_kind, "agy")
        self.assertEqual(result.agent_status, "idle")

    def test_validate_and_execute_send_guards(self) -> None:
        raw = load_fixture()
        for p in raw["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "blocked"
        for a in raw["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "blocked"
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
        by_id = {s.workspace_id: s for s in spaces}

        with self.assertRaises(CliError) as self_err:
            validate_send(by_id["w4"], prompt="hi", force=False)
        self.assertEqual(self_err.exception.code, "CANNOT_SEND_TO_SELF")

        with self.assertRaises(CliError) as shell_err:
            validate_send(by_id["w5"], prompt="hi", force=False)
        self.assertEqual(shell_err.exception.code, "NO_AGENT")

        with self.assertRaises(CliError) as blocked_err:
            validate_send(by_id["w6"], prompt="hi", force=True)
        self.assertEqual(blocked_err.exception.code, "AGENT_BLOCKED")

        sent_calls: list[tuple[str, str, bool, int | None]] = []

        def record_prompt(
            pid: str,
            txt: str,
            *,
            wait: bool = False,
            timeout_ms: int | None = None,
        ) -> dict[str, object]:
            sent_calls.append((pid, txt, wait, timeout_ms))
            return {}

        res = execute_send(
            by_id["w2"],
            prompt="Check tests",
            wait=False,
            timeout=30.0,
            force=False,
            dry_run=False,
            prompt_fn=record_prompt,
        )
        self.assertEqual(sent_calls, [("w2:p4", "Check tests", False, None)])
        self.assertEqual(res.pane_id, "w2:p4")
        self.assertEqual(res.prompt_chars, len("Check tests"))

    def test_sanitize_agent_name_avoids_collisions(self) -> None:
        name = sanitize_agent_name("demo-lead", {"demo-lead"})
        self.assertEqual(name, "demo-lead-2")
        numeric = sanitize_agent_name("1234", set())
        self.assertTrue(numeric[0].isalpha())

    def test_plan_ensure_rejects_review_subtab_label_for_space(self) -> None:
        raw = load_fixture()
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)

        with tempfile.TemporaryDirectory() as tmpdir:
            ticket_dir = Path(tmpdir) / "CBRD-27508"
            ticket_dir.mkdir()
            plain_dir = Path(tmpdir) / "develop"
            plain_dir.mkdir()

            # A ticket worktree yields an exact canonical suggestion.
            with self.assertRaises(CliError) as ctx:
                plan_ensure(
                    spaces,
                    label="review-pr-8052",
                    cwd=str(ticket_dir),
                    launcher_name="ai-round",
                    on_existing="fail",
                )
            self.assertEqual(ctx.exception.code, "RESERVED_REVIEW_LABEL")
            self.assertEqual(ctx.exception.exit_code, EXIT_USAGE)
            self.assertIn("CBRD-27508-pr-8052-review", ctx.exception.fix)
            self.assertEqual(
                (ctx.exception.details or {}).get("suggested_label"), "CBRD-27508-pr-8052-review"
            )

            # Case and separator variants are caught; without a ticket dir no exact guess is made.
            for variant in ("Review-PR-8052", "review_pr_8052", "reviewpr8052"):
                with self.assertRaises(CliError) as ctx:
                    plan_ensure(spaces, label=variant, cwd=str(plain_dir), launcher_name="ai-round")
                self.assertEqual(ctx.exception.code, "RESERVED_REVIEW_LABEL")
                self.assertIn("PR-8052-review", ctx.exception.fix)
                self.assertIsNone((ctx.exception.details or {}).get("suggested_label"))

            # Canonical review Space labels and ordinary labels pass the guard.
            ok_labels = ("CBRD-27508-pr-8052-review", "PR-8052-review", "review", "my-review-pr")
            for ok_label in ok_labels:
                plan = plan_ensure(
                    spaces, label=ok_label, cwd=str(ticket_dir), launcher_name="ai-round"
                )
                self.assertEqual(plan.label, ok_label)

    def test_plan_ensure_force_new_for_cwd(self) -> None:
        raw = load_fixture()
        parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)

        with tempfile.TemporaryDirectory() as tmpdir:
            resolved_dir = str(Path(tmpdir).resolve())
            raw_with_existing = _append_workspace(
                raw,
                workspace_id="w8",
                label="existing-demo",
                number=8,
                tab_id="w8:t1",
                pane_id="w8:p1",
                cwd=resolved_dir,
                agent_kind="claude",
                agent_status="idle",
            )
            spaces_with_existing = parse_snapshot(
                raw_with_existing, self_workspace_id="w4", path_exists=lambda _p: True
            )

            # Default behavior reuses matching cwd.
            reused = plan_ensure(
                spaces_with_existing,
                label="new-demo",
                cwd=resolved_dir,
                launcher_name="ai-agent",
            )
            self.assertEqual(reused.workspace_action, "reuse")
            self.assertEqual(reused.existing_workspace_id, "w8")

            # force_new=True forces a fresh cwd workspace instead of reusing w8.
            forced = plan_ensure(
                spaces_with_existing,
                label="new-demo",
                cwd=resolved_dir,
                launcher_name="ai-agent",
                force_new=True,
            )
            self.assertEqual(forced.workspace_action, "create_cwd")
            self.assertIsNone(forced.existing_workspace_id)
            self.assertEqual(forced.label, "new-demo")

    def test_plan_ensure_on_existing_fail_reuse_and_matcher_unification(self) -> None:
        raw = load_fixture()
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
        panes_by_ws = collect_workspace_panes(raw, path_exists=lambda _p: True)

        # on_existing="fail" surfaces structured EXISTING_WORKSPACE_FOUND with busy_bg verification.
        with self.assertRaises(CliError) as busy_err:
            plan_ensure(
                spaces,
                label="worker-docs",
                cwd=None,
                launcher_name="ai-agent",
                on_existing="fail",
                panes_by_workspace=panes_by_ws,
                read_detection=lambda pid: (
                    "────────\n❯ \n────────\n⏵⏵ bypass on · 1 background agent"
                    if pid == "w6:p2"
                    else "────────\n❯ \n────────\n⏵⏵ bypass on"
                ),
            )
        self.assertEqual(busy_err.exception.code, "EXISTING_WORKSPACE_FOUND")
        self.assertEqual(busy_err.exception.exit_code, EXIT_DOMAIN)
        assert busy_err.exception.details is not None
        self.assertTrue(busy_err.exception.details["found"])
        self.assertEqual(busy_err.exception.details["count"], 1)
        self.assertEqual(busy_err.exception.details["recommendation"], "warn_busy")
        self.assertEqual(
            busy_err.exception.details["matches"][0]["workspace"]["primary_pane"][
                "effective_status"
            ],
            "busy_bg",
        )

        # Derived label / sub-pane cwd match also triggers on_existing="fail".
        with tempfile.TemporaryDirectory() as tmpdir:
            sub_dir = Path(tmpdir) / "sub-repo"
            sub_dir.mkdir()
            raw_sub = copy.deepcopy(raw)
            for item in (*raw_sub["panes"], *raw_sub["agents"]):
                if item["pane_id"] == "w1:p2":
                    item["cwd"] = str(sub_dir)
                    if "foreground_cwd" in item:
                        item["foreground_cwd"] = str(sub_dir)
            spaces_sub = parse_snapshot(
                raw_sub, self_workspace_id="w4", path_exists=lambda _p: True
            )
            panes_sub = collect_workspace_panes(raw_sub, path_exists=lambda _p: True)

            with self.assertRaises(CliError) as sub_err:
                plan_ensure(
                    spaces_sub,
                    label=None,
                    cwd=str(sub_dir),
                    launcher_name="ai-agent",
                    on_existing="fail",
                    panes_by_workspace=panes_sub,
                    home_dir=tmpdir,
                )
            self.assertEqual(sub_err.exception.code, "EXISTING_WORKSPACE_FOUND")
            assert sub_err.exception.details is not None
            self.assertIn(
                "sub_pane_cwd_exact",
                sub_err.exception.details["matches"][0]["match_reasons"],
            )

        # on_existing="fail" proceeds to create when no workspace matches.
        fresh_plan = plan_ensure(
            spaces,
            label="fresh-task",
            cwd=None,
            launcher_name="ai-agent",
            on_existing="fail",
            panes_by_workspace=panes_by_ws,
        )
        self.assertEqual(fresh_plan.workspace_action, "create_cwd")
        self.assertEqual(fresh_plan.agent_action, "launch")

        # Partial substring label must NOT auto-reuse under "reuse", but DOES fail under "fail".
        partial_create = plan_ensure(
            spaces,
            label="demo",
            cwd=None,
            launcher_name="shell",
            on_existing="reuse",
            panes_by_workspace=panes_by_ws,
        )
        self.assertEqual(partial_create.workspace_action, "create_cwd")

        with self.assertRaises(CliError) as partial_fail:
            plan_ensure(
                spaces,
                label="demo",
                cwd=None,
                launcher_name="shell",
                on_existing="fail",
                panes_by_workspace=panes_by_ws,
            )
        self.assertEqual(partial_fail.exception.code, "EXISTING_WORKSPACE_FOUND")

        # Explicit --reuse targets an existing workspace directly and rejects conflicting flags.
        reuse_shell = plan_ensure(
            spaces,
            label=None,
            cwd=None,
            launcher_name="ay",
            reuse_target="w5",
        )
        self.assertEqual(reuse_shell.workspace_action, "reuse")
        self.assertEqual(reuse_shell.agent_action, "launch")
        self.assertEqual(reuse_shell.existing_workspace_id, "w5")

        with self.assertRaises(CliError) as reuse_target_err:
            plan_ensure(
                spaces,
                label="cli-tools",
                cwd=None,
                launcher_name="ay",
                reuse_target="w5",
            )
        self.assertEqual(reuse_target_err.exception.code, "CONFLICTING_TARGET")
        self.assertEqual(reuse_target_err.exception.exit_code, EXIT_USAGE)

        with self.assertRaises(CliError) as reuse_policy_err:
            plan_ensure(
                spaces,
                label=None,
                cwd=None,
                launcher_name="ay",
                reuse_target="w5",
                on_existing="new",
            )
        self.assertEqual(reuse_policy_err.exception.code, "CONFLICTING_POLICY")
        self.assertEqual(reuse_policy_err.exception.exit_code, EXIT_USAGE)

        with self.assertRaises(CliError) as conflict_policy_err:
            plan_ensure(
                spaces,
                label="demo",
                cwd=None,
                launcher_name="shell",
                on_existing="fail",
                force_new=True,
            )
        self.assertEqual(conflict_policy_err.exception.code, "CONFLICTING_POLICY")


def _append_workspace(
    snapshot: dict,
    *,
    workspace_id: str,
    label: str,
    number: int,
    tab_id: str,
    pane_id: str,
    cwd: str,
    agent_kind: str | None = None,
    agent_status: str = "unknown",
    agent_name: str | None = None,
    interactive_ready: bool = False,
) -> dict:
    snap = copy.deepcopy(snapshot)
    snap["workspaces"].append(
        {
            "active_tab_id": tab_id,
            "agent_status": agent_status,
            "focused": False,
            "label": label,
            "number": number,
            "pane_count": 1,
            "tab_count": 1,
            "workspace_id": workspace_id,
        }
    )
    snap["tabs"].append(
        {
            "agent_status": agent_status,
            "focused": False,
            "label": f"1 [{tab_id.split(':')[-1]}]",
            "number": 1,
            "pane_count": 1,
            "tab_id": tab_id,
            "workspace_id": workspace_id,
        }
    )
    snap["panes"].append(
        {
            "agent": agent_kind,
            "agent_status": agent_status,
            "cwd": cwd,
            "foreground_cwd": cwd,
            "focused": False,
            "pane_id": pane_id,
            "revision": number * 100,
            "tab_id": tab_id,
            "workspace_id": workspace_id,
        }
    )
    if agent_kind is not None:
        agent_entry: dict[str, object] = {
            "agent": agent_kind,
            "agent_status": agent_status,
            "cwd": cwd,
            "interactive_ready": interactive_ready,
            "pane_id": pane_id,
            "revision": number * 100,
            "tab_id": tab_id,
            "workspace_id": workspace_id,
        }
        if agent_name is not None:
            agent_entry["name"] = agent_name
        snap["agents"].append(agent_entry)
    return snap


class CliWiringRegressionTests(unittest.TestCase):
    _JSON_MODE = OutputMode(fmt="json", color=False, is_tty_stdout=False, is_tty_stderr=False)

    def test_ensure_cwd_ay_exercises_real_create_cwd_and_pane_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            resolved_dir = str(Path(tmpdir).resolve())
            label = Path(resolved_dir).name
            snap0 = load_fixture()
            snap1 = _append_workspace(
                snap0,
                workspace_id="w9",
                label=label,
                number=9,
                tab_id="w9:t1",
                pane_id="w9:p1",
                cwd=resolved_dir,
            )
            snap2 = _append_workspace(
                snap0,
                workspace_id="w9",
                label=label,
                number=9,
                tab_id="w9:t1",
                pane_id="w9:p1",
                cwd=resolved_dir,
                agent_kind="agy",
                agent_status="idle",
                agent_name=label.lower(),
                interactive_ready=True,
            )

            calls: list[list[str]] = []

            def fake_run(args: Sequence[str], **_kwargs: object) -> str:
                argv = list(args)
                calls.append(argv)
                if argv[:3] == ["herdr", "workspace", "create"]:
                    return json.dumps(
                        {
                            "result": {
                                "workspace": {"workspace_id": "w9", "label": label},
                                "tab": {"tab_id": "w9:t1"},
                                "root_pane": {"pane_id": "w9:p1"},
                            }
                        }
                    )
                if argv[:3] == ["herdr", "pane", "run"]:
                    return ""
                raise AssertionError(f"Unexpected subprocess call: {argv}")

            ns = build_parser().parse_args(
                ["ensure", "--cwd", resolved_dir, "--launcher", "ay", "--json"]
            )
            fake_home = Path(tmpdir) / "home"
            fake_home.mkdir()
            with (
                patch("herdr_commander.herdr_client.shutil.which", return_value=None),
                patch("herdr_commander.herdr_client._run_subprocess", side_effect=fake_run),
                # The real launch path trusts the workspace in ~/.gemini; keep it off the
                # developer's real home directory.
                patch.dict(os.environ, {"HOME": str(fake_home)}),
            ):
                raw_out = _dispatch(
                    ns,
                    FakeClient([snap0, snap1, snap2]),
                    {},
                    "w4",
                    self._JSON_MODE,
                )

        self.assertEqual(
            calls,
            [
                [
                    "herdr",
                    "workspace",
                    "create",
                    "--cwd",
                    resolved_dir,
                    "--label",
                    label,
                    "--no-focus",
                ],
                ["herdr", "pane", "run", "w9:p1", "ay"],
            ],
        )
        payload = json.loads(raw_out)
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["workspace_action"], "create_cwd")
        self.assertEqual(data["agent_action"], "launch")
        self.assertEqual(data["agent_kind"], "agy")

    def test_send_exercises_real_agent_prompt_signature(self) -> None:
        snap = load_fixture()
        eligible_detection = "────────\n❯ \n────────\n⏵⏵ bypass permissions on"
        calls: list[list[str]] = []

        def fake_run(args: Sequence[str], **_kwargs: object) -> str:
            argv = list(args)
            calls.append(argv)
            if "--wait" in argv:
                return json.dumps({"result": {"agent_status": "done"}})
            return json.dumps({"result": {"status": "sent"}})

        ns_nowait = build_parser().parse_args(["send", "w2", "--prompt", "Run checks", "--json"])
        ns_wait = build_parser().parse_args(
            ["send", "w2", "--prompt", "Run checks", "--wait", "--timeout", "30", "--json"]
        )
        with patch("herdr_commander.herdr_client._run_subprocess", side_effect=fake_run):
            out_nowait = _dispatch(
                ns_nowait,
                FakeClient([snap], detection_text=eligible_detection),
                {},
                "w4",
                self._JSON_MODE,
            )
            out_wait = _dispatch(
                ns_wait,
                FakeClient([snap], detection_text=eligible_detection),
                {},
                "w4",
                self._JSON_MODE,
            )

        self.assertEqual(
            calls,
            [
                ["herdr", "agent", "prompt", "w2:p4", "Run checks"],
                [
                    "herdr",
                    "agent",
                    "prompt",
                    "w2:p4",
                    "Run checks",
                    "--wait",
                    "--timeout",
                    "30000",
                ],
            ],
        )
        data_nowait = json.loads(out_nowait)["data"]
        self.assertFalse(data_nowait["waited"])
        data_wait = json.loads(out_wait)["data"]
        self.assertTrue(data_wait["waited"])
        self.assertEqual(data_wait["settled_status"], "done")


def _noop_ensure_callbacks(
    created: list[str] | None = None,
    ran: list[tuple[str, str]] | None = None,
) -> dict[str, object]:
    created_log = created if created is not None else []
    ran_log = ran if ran is not None else []

    def create_cwd(label: str, _cwd: str) -> dict[str, object]:
        created_log.append(label)
        return {}

    return {
        "create_cwd": create_cwd,
        "run_pane": lambda pid, cmd: ran_log.append((pid, cmd)),
        "start_agent": lambda _n, _k, _p, _a, *, timeout_ms=45000: {},
    }


class AiAgentLauncherTests(unittest.TestCase):
    def _spaces(self, raw: dict | None = None) -> list:
        return parse_snapshot(raw or load_fixture(), path_exists=lambda _p: True)

    def test_spec_accepts_agy_and_claude_but_never_codex(self) -> None:
        spec = LAUNCHERS["ai-agent"]
        self.assertTrue(spec.launches_agent)
        self.assertTrue(spec.accepts("agy"))
        self.assertTrue(spec.accepts("claude"))
        self.assertFalse(spec.accepts("codex"))
        self.assertFalse(spec.accepts(None))
        self.assertEqual(resolve_backend_agent("ay"), "agy")
        self.assertEqual(resolve_backend_agent("ai-round"), "claude")
        with self.assertRaises(CliError) as ctx:
            resolve_backend_agent("codex")
        self.assertEqual(ctx.exception.code, "AI_AGENT_UNKNOWN_BACKEND")

    def test_pane_run_command_forwards_claude_and_ai_agent_env(self) -> None:
        cmd = build_pane_run_command(
            LAUNCHERS["ai-agent"],
            {
                "CLAUDE_CONFIG_DIR": "/tmp/claude cfg",
                "AI_AGENT_PREFER": "ai-round",
                "AI_AGENT_MIN_REMAINING": "30",
                "AI_AGENT_BACKEND": "",
            },
        )
        self.assertIn("CLAUDE_CONFIG_DIR='/tmp/claude cfg'", cmd)
        self.assertIn("AI_AGENT_PREFER=ai-round", cmd)
        self.assertIn("AI_AGENT_MIN_REMAINING=30", cmd)
        self.assertNotIn("AI_AGENT_BACKEND", cmd)
        self.assertTrue(cmd.endswith(" ai-agent"))
        self.assertEqual(build_pane_run_command(LAUNCHERS["ai-agent"], {}), "ai-agent")

    def test_plan_reuses_agy_or_claude_and_launches_into_shell(self) -> None:
        spaces = self._spaces()
        common = {"cwd": None, "launcher_name": "ai-agent"}

        agy = plan_ensure(spaces, label="api-server", **common)
        self.assertEqual((agy.agent_action, agy.expected_agent), ("reuse", "agy"))

        claude = plan_ensure(spaces, label="worker-docs", **common)
        self.assertEqual((claude.agent_action, claude.expected_agent), ("reuse", "claude"))

        shell = plan_ensure(spaces, label="cli-tools", **common)
        self.assertEqual((shell.agent_action, shell.expected_agent), ("launch", None))

        new = plan_ensure(spaces, label="fresh-task", **common)
        self.assertEqual(new.workspace_action, "create_cwd")
        self.assertEqual(new.agent_action, "launch")

    def test_plan_refuses_codex_occupied_pane(self) -> None:
        raw = _append_workspace(
            load_fixture(),
            workspace_id="w9",
            label="codex-space",
            number=9,
            tab_id="w9:t1",
            pane_id="w9:p1",
            cwd="/tmp/codex-space",
            agent_kind="codex",
            agent_status="idle",
        )
        with self.assertRaises(CliError) as ctx:
            plan_ensure(
                self._spaces(raw),
                label="codex-space",
                cwd=None,
                launcher_name="ai-agent",
            )
        self.assertEqual(ctx.exception.code, "OCCUPIED_BY_OTHER_AGENT")
        assert ctx.exception.details is not None
        self.assertEqual(ctx.exception.details["expected_agents"], ["agy", "claude"])

    def test_dry_run_reports_predicted_agent_without_side_effects(self) -> None:
        plan = plan_ensure(
            self._spaces(),
            label="fresh-task",
            cwd=None,
            launcher_name="ai-agent",
        )
        created: list[str] = []
        ran: list[tuple[str, str]] = []
        result = execute_ensure(
            plan,
            client=FakeClient([load_fixture()]),
            env={},
            select_backend=lambda: "ai-round",
            dry_run=True,
            **_noop_ensure_callbacks(created, ran),
        )
        self.assertTrue(result.dry_run)
        self.assertEqual(result.launcher, "ai-agent")
        self.assertEqual(result.agent_kind, "claude")
        self.assertEqual((created, ran), ([], []))

    def test_preflight_failure_aborts_before_workspace_creation(self) -> None:
        plan = plan_ensure(
            self._spaces(),
            label="fresh-task",
            cwd=None,
            launcher_name="ai-agent",
        )

        def failing_select() -> str:
            raise CliError("AI_AGENT_NO_ELIGIBLE_BACKEND", "no quota", "wait")

        created: list[str] = []
        with self.assertRaises(CliError) as ctx:
            execute_ensure(
                plan,
                client=FakeClient([load_fixture()]),
                env={},
                select_backend=failing_select,
                **_noop_ensure_callbacks(created),
            )
        self.assertEqual(ctx.exception.code, "AI_AGENT_NO_ELIGIBLE_BACKEND")
        self.assertEqual(created, [])

    def test_reuse_skips_preflight(self) -> None:
        plan = plan_ensure(
            self._spaces(),
            label="worker-docs",
            cwd=None,
            launcher_name="ai-agent",
        )

        def unexpected_select() -> str:
            raise AssertionError("preflight must not run when reusing an agent")

        result = execute_ensure(
            plan,
            client=FakeClient([load_fixture()]),
            env={},
            select_backend=unexpected_select,
            **_noop_ensure_callbacks(),
        )
        self.assertEqual((result.agent_action, result.agent_kind), ("reuse", "claude"))

    def test_launch_accepts_whichever_agent_ai_agent_started(self) -> None:
        snap0 = load_fixture()
        snap1 = copy.deepcopy(snap0)
        for p in snap1["panes"]:
            if p["pane_id"] == "w5:p1":
                p["agent"] = "claude"
                p["agent_status"] = "idle"
        snap1["agents"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/home/user/gh/cli-tools",
                "interactive_ready": True,
                "name": "cli-tools",
                "pane_id": "w5:p1",
                "revision": 505,
                "tab_id": "w5:t1",
                "workspace_id": "w5",
            }
        )
        plan = plan_ensure(
            self._spaces(snap0),
            label="cli-tools",
            cwd=None,
            launcher_name="ai-agent",
        )
        ran: list[tuple[str, str]] = []
        # Even if the preflight predicted agy, a claude pane started by ai-agent is accepted.
        result = execute_ensure(
            plan,
            client=FakeClient([snap0, snap1]),
            env={"AI_AGENT_PREFER": "ay"},
            select_backend=lambda: "ay",
            ready_timeout=5.0,
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
            **_noop_ensure_callbacks(ran=ran),
        )
        self.assertEqual(ran, [("w5:p1", "AI_AGENT_PREFER=ay ai-agent")])
        self.assertEqual(result.agent_action, "launch")
        self.assertEqual(result.agent_kind, "claude")


class _FakeProc:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class AiAgentClientTests(unittest.TestCase):
    _TARGET = "herdr_commander.herdr_client.subprocess.run"

    def test_select_backend_parses_dry_run_json(self) -> None:
        payload = {"ok": True, "schema_version": 1, "data": {"selected": {"name": "ay"}}}
        with patch(self._TARGET, return_value=_FakeProc(0, json.dumps(payload))) as run:
            self.assertEqual(ai_agent_select_backend(), "ay")
        self.assertEqual(run.call_args.args[0], ["ai-agent", "--dry-run", "--json"])

    def test_select_backend_surfaces_structured_error(self) -> None:
        err = {
            "ok": False,
            "error": {
                "code": "NO_ELIGIBLE_BACKEND",
                "message": "No backend qualifies at the 20% minimum remaining threshold.",
                "fix": "Force a backend.",
                "transient": False,
            },
        }
        with patch(self._TARGET, return_value=_FakeProc(1, stderr=json.dumps(err) + "\n")):
            with self.assertRaises(CliError) as ctx:
                ai_agent_select_backend()
        self.assertEqual(ctx.exception.code, "AI_AGENT_NO_ELIGIBLE_BACKEND")
        self.assertEqual(ctx.exception.fix, "Force a backend.")
        self.assertIn("20% minimum", ctx.exception.message)

    def test_select_backend_missing_executable_is_config_error(self) -> None:
        with patch(self._TARGET, side_effect=FileNotFoundError("ai-agent")):
            with self.assertRaises(CliError) as ctx:
                ai_agent_select_backend()
        self.assertEqual(ctx.exception.code, "DEPENDENCY_MISSING")
        self.assertEqual(ctx.exception.exit_code, EXIT_CONFIG)

    def test_cli_ensure_defaults_to_ai_agent(self) -> None:
        ns = build_parser().parse_args(["ensure", "--label", "fresh-task"])
        self.assertEqual(ns.launcher, "ai-agent")

    def test_cli_ensure_ai_agent_dry_run_uses_preflight(self) -> None:
        ns = build_parser().parse_args(
            ["ensure", "--label", "fresh-task", "--launcher", "ai-agent", "--dry-run", "--json"]
        )
        payload = {"ok": True, "schema_version": 1, "data": {"selected": {"name": "ai-round"}}}
        mode = OutputMode(fmt="json", color=False, is_tty_stdout=False, is_tty_stderr=False)
        with patch(self._TARGET, return_value=_FakeProc(0, json.dumps(payload))):
            raw_out = _dispatch(ns, FakeClient([load_fixture()]), {}, "w4", mode)
        data = json.loads(raw_out)["data"]
        self.assertEqual(data["launcher"], "ai-agent")
        self.assertEqual(data["agent_action"], "launch")
        self.assertEqual(data["agent_kind"], "claude")


class AiSlotLauncherTests(unittest.TestCase):
    SLOTS = tuple(f"ai{n}" for n in range(10))

    def _space_lead(self) -> tuple:
        raw = load_fixture()
        caller = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w1", "HERDR_TAB_ID": "w1:t1", "HERDR_PANE_ID": "w1:p1"},
        )
        tabs = parse_workspace_tabs(raw, "w1", self_tab_id="w1:t1", self_pane_id="w1:p1")
        return caller, tabs

    def test_slot_specs_mirror_ai_best(self) -> None:
        best = LAUNCHERS["ai-best"]
        for name in self.SLOTS:
            spec = LAUNCHERS[name]
            self.assertEqual(spec.name, name)
            self.assertEqual(spec.command, name)
            self.assertEqual(spec.mode, best.mode)
            self.assertEqual(spec.expected_agents, ("claude",))
            self.assertTrue(spec.forward_claude_env)
            self.assertEqual(spec.forward_env, ())
            self.assertFalse(spec.selects_backend)
        self.assertNotIn("ai10", LAUNCHERS)

    def test_build_pane_run_command_for_ai3(self) -> None:
        self.assertEqual(build_pane_run_command(LAUNCHERS["ai3"], {}), "ai3")
        cmd = build_pane_run_command(
            LAUNCHERS["ai3"],
            {"CLAUDE_CONFIG_DIR": "/tmp/claude cfg", "AI_AGENT_BACKEND": "ay"},
            model="opus",
            effort="high",
        )
        self.assertIn("CLAUDE_CONFIG_DIR='/tmp/claude cfg'", cmd)
        self.assertNotIn("AI_AGENT_BACKEND", cmd)
        self.assertTrue(cmd.startswith("CLAUDE_CONFIG_DIR="))
        self.assertIn(" ai3 ", cmd)
        self.assertIn("opus", cmd)
        self.assertIn("high", cmd)

    def test_plan_ensure_launches_every_slot(self) -> None:
        spaces = parse_snapshot(load_fixture(), self_workspace_id="w4", path_exists=lambda _p: True)
        for name in self.SLOTS:
            plan = plan_ensure(spaces, label="new-feature", cwd=None, launcher_name=name)
            self.assertEqual(plan.launcher, name)
            self.assertEqual(plan.workspace_action, "create_cwd")
            self.assertEqual(plan.agent_action, "launch")
        # A slot launcher reuses a running Claude pane and refuses an agy-occupied one.
        reuse = plan_ensure(spaces, label="worker-docs", cwd=None, launcher_name="ai3")
        self.assertEqual(reuse.agent_action, "reuse")
        with self.assertRaises(CliError) as ctx:
            plan_ensure(spaces, label="api-server", cwd=None, launcher_name="ai3")
        self.assertEqual(ctx.exception.code, "OCCUPIED_BY_OTHER_AGENT")

    def test_plan_tab_pane_and_rotate_accept_ai3(self) -> None:
        caller, tabs = self._space_lead()
        tab_plan = plan_tab_spawn(
            caller=caller,
            tabs=tabs,
            label="slot-worker",
            cwd="/tmp/repo",
            launcher_name="ai3",
            dir_exists=lambda _p: True,
        )
        self.assertEqual(tab_plan.launcher, "ai3")
        pane_plan = plan_pane_spawn(
            caller=caller,
            tabs=tabs,
            cwd="/tmp/repo",
            launcher_name="ai3",
            dir_exists=lambda _p: True,
        )
        self.assertEqual(pane_plan.launcher, "ai3")
        rot_plan = plan_rotate(caller=caller, tabs=tabs, launcher_name="ai3")
        self.assertEqual(rot_plan.launcher, "ai3")
        inherited = plan_rotate(caller=caller, tabs=tabs, prev_handoff={"launcher": "ai7"})
        self.assertEqual(inherited.launcher, "ai7")

    def test_cli_parses_ai_slot_launchers(self) -> None:
        parser = build_parser()
        for name in self.SLOTS:
            argvs = (
                ["ensure", "--label", "slot-task", "--launcher", name],
                ["tab", "spawn", "--label", "slot-task", "--launcher", name],
                ["pane", "spawn", "--launcher", name],
                ["rotate", "--launcher", name],
            )
            for argv in argvs:
                self.assertEqual(parser.parse_args(argv).launcher, name, argv)
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            parser.parse_args(["ensure", "--label", "slot-task", "--launcher", "ai10"])

    def test_cli_ensure_ai3_dry_run_json(self) -> None:
        ns = build_parser().parse_args(
            [
                "ensure",
                "--label",
                "ai3-dryrun",
                "--launcher",
                "ai3",
                "--on-existing",
                "new",
                "--dry-run",
                "--json",
            ]
        )
        mode = OutputMode(fmt="json", color=False, is_tty_stdout=False, is_tty_stderr=False)
        raw_out = _dispatch(ns, FakeClient([load_fixture()]), {}, "w4", mode)
        payload = json.loads(raw_out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["launcher"], "ai3")
        self.assertEqual(payload["data"]["agent_action"], "launch")


class DigestAndTrustOrchestrateTests(unittest.TestCase):
    def test_execute_digest_filters_attention_and_peeks_blocked_subtabs(self) -> None:
        raw = load_fixture()
        spaces = [
            s
            for s in parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
            if not s.is_self
        ]
        reads: list[tuple[str, bool, str, int]] = []

        def fake_read(
            pane_id: str,
            *,
            has_agent: bool,
            source: str = "recent-unwrapped",
            lines: int = 40,
        ) -> dict:
            reads.append((pane_id, has_agent, source, lines))
            if pane_id == "w3:p1":
                raise CliError("HERDR_API_ERROR", "pane gone", "check status")
            return {"pane_id": pane_id, "text": f"output:{pane_id}"}

        result, warnings = execute_digest(spaces, read_pane=fake_read, peek_lines=25)
        self.assertEqual(warnings, [])
        self.assertEqual(result.total_workspaces, 5)
        self.assertEqual(result.sub_tabs_blocked_count, 1)
        # Only w1 (primary done + sub-tab w1:t4 blocked) needs attention.
        self.assertEqual([e.space.workspace_id for e in result.entries], ["w1"])
        self.assertEqual([p.pane_id for p in result.entries[0].peeks], ["w1:p1", "w1:p4"])
        self.assertEqual(
            reads,
            [
                ("w1:p1", True, "recent-unwrapped", 25),
                ("w1:p4", True, "recent-unwrapped", 25),
            ],
        )

        # --all with --peek-lines 0 returns all spaces without reading panes.
        all_result, all_warnings = execute_digest(
            spaces, read_pane=fake_read, include_all=True, peek_lines=0
        )
        self.assertEqual(all_warnings, [])
        self.assertEqual(len(all_result.entries), 5)
        self.assertTrue(all(not e.peeks for e in all_result.entries))

        # Single-workspace digest surfaces graceful read_pane warning on error.
        w3_result, w3_warnings = execute_digest(
            [s for s in spaces if s.workspace_id == "w3"],
            read_pane=fake_read,
            workspace="w3",
            peek_lines=10,
        )
        self.assertEqual(len(w3_result.entries), 1)
        self.assertEqual(w3_warnings, ["w3 (w3:p1): pane gone"])

    def test_execute_ensure_calls_trust_only_on_real_agent_launch(self) -> None:
        raw = load_fixture()
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
        trust_calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_trust(cwd: str, kinds: Sequence[str], _env: dict[str, str]) -> list[str]:
            trust_calls.append((cwd, tuple(kinds)))
            return []

        # Dry run does not trust.
        plan_new = plan_ensure(
            spaces,
            label="cli-tools",
            cwd=None,
            launcher_name="ai-agent",
        )
        execute_ensure(
            plan_new,
            client=FakeClient([raw]),
            env={},
            select_backend=lambda: "ay",
            trust_workspace=fake_trust,
            dry_run=True,
            create_cwd=lambda _l, _c: {},
            run_pane=lambda _p, _c: None,
            start_agent=lambda _n, _k, _p, _a, timeout_ms=45000: {},
        )
        self.assertEqual(trust_calls, [])

        # Shell launcher does not trust.
        plan_shell = plan_ensure(
            spaces,
            label="cli-tools",
            cwd=None,
            launcher_name="shell",
        )
        execute_ensure(
            plan_shell,
            client=FakeClient([raw]),
            env={},
            trust_workspace=fake_trust,
            create_cwd=lambda _l, _c: {},
            run_pane=lambda _p, _c: None,
            start_agent=lambda _n, _k, _p, _a, timeout_ms=45000: {},
        )
        self.assertEqual(trust_calls, [])

        # Reuse does not trust.
        plan_reuse = plan_ensure(
            spaces,
            label="worker-docs",
            cwd=None,
            launcher_name="ai-agent",
        )
        execute_ensure(
            plan_reuse,
            client=FakeClient([raw]),
            env={},
            trust_workspace=fake_trust,
            create_cwd=lambda _l, _c: {},
            run_pane=lambda _p, _c: None,
            start_agent=lambda _n, _k, _p, _a, timeout_ms=45000: {},
        )
        self.assertEqual(trust_calls, [])

        # Real codex agent_start launch triggers trust for ("codex",).
        plan_codex = plan_ensure(
            spaces,
            label="cli-tools",
            cwd=None,
            launcher_name="codex",
        )
        execute_ensure(
            plan_codex,
            client=FakeClient([raw, raw]),
            env={},
            trust_workspace=fake_trust,
            create_cwd=lambda _l, _c: {},
            run_pane=lambda _p, _c: None,
            start_agent=lambda _n, _k, _p, _a, timeout_ms=45000: {},
        )
        self.assertEqual(trust_calls, [("/home/user/gh/cli-tools", ("codex",))])


class DeltaDigestWaitAndRotateTests(unittest.TestCase):
    def test_normalize_and_compact_peek_text(self) -> None:
        raw_text = (
            "\x1b[32mPrevious verbose logs\x1b[0m\n"
            "- Status: done\n"
            "- Summary: Built and verified feature.\n"
            "- Evidence: 42 tests passed.\n"
            "- Blockers / Next: none\n"
            "────────────────────────\n"
            "❯ \n"
            "Orchestrator (Neon) │ ~/repo │ ctx ██░░░░ 17% 181k/1.0M │ gemini-5h 81% ·3h1m\n"
        )
        raw_text_tick = raw_text.replace("·3h1m", "·3h0m").replace("81%", "80%")
        self.assertEqual(hash_peek_text(raw_text), hash_peek_text(raw_text_tick))
        self.assertNotIn("gemini-5h", normalize_peek_text(raw_text))

        compacted, truncated = compact_peek_text(raw_text, max_chars=200)
        self.assertFalse(truncated)
        self.assertTrue(compacted.startswith("- Status: done"))
        self.assertNotIn("Previous verbose logs", compacted)

        long_body = "\n".join(f"line {i:03d}: output payload" for i in range(60))
        bounded, was_trunc = compact_peek_text(long_body, max_chars=120)
        self.assertTrue(was_trunc)
        self.assertTrue(bounded.startswith("...(truncated)...\n"))
        self.assertLessEqual(len(bounded), 120)

    def test_execute_digest_with_cursor_deltas_and_idle_transitions(self) -> None:
        raw = copy.deepcopy(load_fixture())
        pane_outputs: dict[str, str] = {
            "w1:p1": "- Status: done\n- Summary: Done w1\n- Evidence: ok\n- Blockers / Next: none",
            "w1:p4": "Allow command? [y/N]",
            "w2:p4": "Parked idle",
            "w6:p2": "Initial idle",
        }
        # Set w6 working initially so we can test working -> idle transition.
        for p in raw["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "working"
        for a in raw["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "working"

        def fake_read(
            pane_id: str,
            *,
            has_agent: bool = True,
            source: str = "recent-unwrapped",
            lines: int = 40,
        ) -> dict:
            return {"pane_id": pane_id, "text": pane_outputs.get(pane_id, "")}

        spaces1 = [
            s
            for s in parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
            if not s.is_self
        ]
        res1, cursor1, warns1 = execute_digest_with_cursor(
            spaces1,
            read_pane=fake_read,
            compact=True,
            since_last=True,
            prev_cursor=None,
            cursor_scope="test",
        )
        self.assertEqual(warns1, [])
        self.assertTrue(res1.changed)
        self.assertTrue(res1.has_active_work)
        self.assertEqual([e.space.workspace_id for e in res1.entries], ["w1"])
        self.assertEqual(res1.entries[0].change_reason, "initial")

        # Second identical run -> zero delta, zero re-peeks.
        reads_before = dict(pane_outputs)
        peek_calls: list[str] = []

        def tracked_read(
            pane_id: str,
            *,
            has_agent: bool = True,
            source: str = "recent-unwrapped",
            lines: int = 40,
        ) -> dict:
            peek_calls.append(pane_id)
            return {"pane_id": pane_id, "text": reads_before.get(pane_id, "")}

        res2, cursor2, _ = execute_digest_with_cursor(
            spaces1,
            read_pane=tracked_read,
            compact=True,
            since_last=True,
            prev_cursor=cursor1,
            cursor_scope="test",
        )
        self.assertFalse(res2.changed)
        self.assertEqual(res2.entries, ())
        self.assertEqual(peek_calls, [])
        self.assertEqual(
            res2.still_blocked,
            ({"workspace_id": "w1", "label": "api-server", "reason": "subtab_blocked"},),
        )

        # Spurious revision tick with identical normalized text -> suppressed.
        raw_tick = copy.deepcopy(raw)
        for p in raw_tick["panes"]:
            if p["pane_id"] == "w1:p1":
                p["revision"] = 101
        for a in raw_tick["agents"]:
            if a["pane_id"] == "w1:p1":
                a["revision"] = 101
        reads_before["w1:p1"] = (
            reads_before["w1:p1"]
            + "\nOrchestrator │ ~/r │ ctx █ 10% 10k/1.0M │ gemini-5h 80% ·2h59m"
        )
        spaces_tick = [
            s
            for s in parse_snapshot(raw_tick, self_workspace_id="w4", path_exists=lambda _p: True)
            if not s.is_self
        ]
        res_tick, cursor3, _ = execute_digest_with_cursor(
            spaces_tick,
            read_pane=tracked_read,
            compact=True,
            since_last=True,
            prev_cursor=cursor2,
            cursor_scope="test",
        )
        self.assertFalse(res_tick.changed)
        self.assertEqual(peek_calls, ["w1:p1"])

        # w6 transitions working -> idle (settled_idle), while parked w2 stays suppressed.
        # Also remove w3 to verify closed_workspaces reporting.
        raw_next = copy.deepcopy(raw_tick)
        raw_next["workspaces"] = [w for w in raw_next["workspaces"] if w["workspace_id"] != "w3"]
        for p in raw_next["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "idle"
                p["revision"] = 605
        for a in raw_next["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "idle"
                a["revision"] = 605
        reads_before["w6:p2"] = "Claude finished task cleanly."
        spaces_next = [
            s
            for s in parse_snapshot(raw_next, self_workspace_id="w4", path_exists=lambda _p: True)
            if not s.is_self
        ]
        res_next, _cursor4, _ = execute_digest_with_cursor(
            spaces_next,
            read_pane=tracked_read,
            compact=True,
            since_last=True,
            prev_cursor=cursor3,
            cursor_scope="test",
        )
        self.assertTrue(res_next.changed)
        self.assertEqual([e.space.workspace_id for e in res_next.entries], ["w6"])
        self.assertEqual(res_next.entries[0].change_reason, "settled_idle")
        self.assertIn("Claude finished task cleanly.", res_next.entries[0].peeks[0].text)
        self.assertEqual(
            res_next.closed_workspaces,
            ({"workspace_id": "w3", "label": "old-experiment (deleted)"},),
        )

    def test_execute_wait_with_cursor_subtabs_idle_and_timeout(self) -> None:
        base = copy.deepcopy(load_fixture())
        # Make w1:p4 working initially and w6:p2 working; w1:p1 is already done.
        for p in base["panes"]:
            if p["pane_id"] in {"w1:p4", "w6:p2"}:
                p["agent_status"] = "working"
        for a in base["agents"]:
            if a["pane_id"] in {"w1:p4", "w6:p2"}:
                a["agent_status"] = "working"
        for t in base["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "working"

        # Step 2 snapshot: self-workspace pane update ignored, then w1:p4 subtab becomes blocked.
        after_subtab_blocked = copy.deepcopy(base)
        for p in after_subtab_blocked["panes"]:
            if p["pane_id"] == "w1:p4":
                p["agent_status"] = "blocked"
                p["revision"] = 999
        for a in after_subtab_blocked["agents"]:
            if a["pane_id"] == "w1:p4":
                a["agent_status"] = "blocked"
                a["revision"] = 999
        for t in after_subtab_blocked["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "blocked"

        class SubtabWaitClient:
            def __init__(self) -> None:
                self.calls = 0
                self.subscribed_panes: list[str] = []

            def snapshot(self) -> dict:
                self.calls += 1
                return base if self.calls == 1 else after_subtab_blocked

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, pane_ids, *, deadline: float):
                self.subscribed_panes = list(pane_ids)
                # Self-workspace pane.updated must be ignored; subtab status change wakes.
                yield {"event": "pane.updated", "data": {"workspace_id": "w4", "pane_id": "w4:p1"}}
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p4"}}

        client = SubtabWaitClient()
        res, _cur, warns = execute_wait_with_cursor(
            client=client,
            until=("blocked", "done"),
            workspace=None,
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            include_subtabs=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": f"text:{pid}"},
            debounce_seconds=0.0,
        )
        self.assertEqual(warns, [])
        self.assertIn("w1:p4", client.subscribed_panes)
        self.assertFalse(res.from_initial_snapshot)
        self.assertEqual(res.reason, "changed")
        self.assertIsNotNone(res.digest)
        assert res.digest is not None
        self.assertEqual(res.digest.entries[0].change_reason, "subtab_blocked")

        # --stop-when-idle exits immediately when no worker is active.
        idle_snap = copy.deepcopy(base)
        for p in idle_snap["panes"]:
            if p["agent_status"] == "working":
                p["agent_status"] = "idle"
        for a in idle_snap["agents"]:
            if a["agent_status"] == "working":
                a["agent_status"] = "idle"

        class IdleClient:
            def snapshot(self) -> dict:
                return idle_snap

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                raise AssertionError("subscribe_events should not be called when already idle")
                yield {}

        idle_res, _, _ = execute_wait_with_cursor(
            client=IdleClient(),
            until=("blocked", "done"),
            workspace=None,
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            stop_when_idle=True,
        )
        self.assertEqual(idle_res.reason, "no_active_work")
        self.assertFalse(idle_res.timed_out)

        # --allow-timeout returns timed_out=True instead of raising WAIT_TIMEOUT.
        class EmptyEventsClient:
            def snapshot(self) -> dict:
                return base

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                return iter(())

        to_res, _, _ = execute_wait_with_cursor(
            client=EmptyEventsClient(),
            until=("blocked", "done"),
            workspace=None,
            workers_only=True,
            timeout=1.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            allow_timeout=True,
        )
        self.assertTrue(to_res.timed_out)
        self.assertEqual(to_res.reason, "timeout")

    def test_ay_startup_overlay_dismiss_retry_and_failure(self) -> None:
        self.assertTrue(detect_startup_overlay("Introducing Gemini 4 Neon\nesc to dismiss"))
        self.assertFalse(detect_startup_overlay("Ready at prompt >"))

        raw_before = copy.deepcopy(load_fixture())
        raw_idle = copy.deepcopy(raw_before)
        raw_idle["tabs"].append(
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
        raw_idle["panes"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp/repo",
                "foreground_cwd": "/tmp/repo",
                "focused": False,
                "pane_id": "w1:p5",
                "revision": 10,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        raw_idle["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/tmp/repo",
                "interactive_ready": True,
                "name": "review",
                "pane_id": "w1:p5",
                "revision": 10,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        raw_working = copy.deepcopy(raw_idle)
        raw_working["panes"][-1]["agent_status"] = "working"
        raw_working["panes"][-1]["revision"] = 11
        raw_working["agents"][-1]["agent_status"] = "working"
        raw_working["agents"][-1]["revision"] = 11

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
            launcher_name="ay",
            prompt="Inspect diff",
            dir_exists=lambda _p: True,
        )

        # Simulate late banner swallowing first prompt, dismissed via esc, then second prompt works.
        class OverlayClient:
            def __init__(self) -> None:
                self.prompts_sent = 0

            def snapshot(self) -> dict:
                return raw_working if self.prompts_sent >= 2 else raw_idle

        oc = OverlayClient()
        keys_sent: list[tuple[str, tuple[str, ...]]] = []
        overlay_state = {"visible": True}

        def fake_read_pane(pane_id: str, **_kw) -> dict:
            if overlay_state["visible"]:
                return {"pane_id": pane_id, "text": "Introducing Gemini 4 Neon\nesc to dismiss"}
            return {"pane_id": pane_id, "text": "Orchestrator (Neon) │ >"}

        def fake_send_keys(pane_id: str, keys) -> dict:
            keys_sent.append((pane_id, tuple(keys)))
            overlay_state["visible"] = False
            return {}

        def fake_prompt(pane_id: str, _prompt: str, *, wait: bool = False, timeout_ms=None) -> dict:
            oc.prompts_sent += 1
            if oc.prompts_sent == 1:
                # Re-appear banner right after 1st prompt simulation.
                overlay_state["visible"] = True
            return {}

        res = execute_tab_spawn(
            plan,
            client=oc,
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
            verify_timeout=0.05,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res.prompt_sent)
        self.assertEqual(res.agent_status, "working")
        self.assertEqual(oc.prompts_sent, 2)
        self.assertGreaterEqual(len(keys_sent), 2)
        self.assertEqual(keys_sent[0], ("w1:p5", ("esc",)))

        # If both attempts stay idle, raise PROMPT_NOT_ACCEPTED.
        class StuckIdleClient:
            def snapshot(self) -> dict:
                return raw_idle

        with self.assertRaises(CliError) as stuck_err:
            execute_pane_spawn(
                plan_pane_spawn(
                    caller=caller,
                    tabs=tabs,
                    cwd="/tmp/repo",
                    launcher_name="ay",
                    prompt="Inspect diff",
                    dir_exists=lambda _p: True,
                ),
                client=StuckIdleClient(),
                split_pane=lambda *_a, **_kw: {"pane_id": "w1:p5"},
                run_pane=lambda _pid, _cmd: None,
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env={},
                read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Ready >"},
                send_keys=lambda _pid, _keys: {},
                verify_timeout=0.02,
                poll_interval=0.01,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(stuck_err.exception.code, "PROMPT_NOT_ACCEPTED")

    def test_rotate_cooldown_same_tab_split_and_ack(self) -> None:
        raw = copy.deepcopy(load_fixture())
        caller = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")

        # Cooldown rejects rapid repeat rotation unless --force.
        with self.assertRaises(CliError) as cd_err:
            plan_rotate(
                caller=caller,
                tabs=tabs,
                prev_handoff={"generation": 2, "created_at": 1000.0},
                cooldown=300.0,
                now=1050.0,
            )
        self.assertEqual(cd_err.exception.code, "ROTATE_COOLDOWN_ACTIVE")
        forced_plan = plan_rotate(
            caller=caller,
            tabs=tabs,
            prev_handoff={"generation": 2, "created_at": 1000.0},
            cooldown=300.0,
            force=True,
            now=1050.0,
        )
        self.assertEqual(forced_plan.generation, 3)

        # Full rotate flow: splits caller tab without HERDR_PANE_ROLE=worker.
        raw_after_launch = copy.deepcopy(raw)
        raw_after_launch["panes"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/home/user/gh/demo-skills",
                "foreground_cwd": "/home/user/gh/demo-skills",
                "focused": False,
                "pane_id": "w2:p9",
                "revision": 300,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )
        raw_after_launch["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/home/user/gh/demo-skills",
                "interactive_ready": True,
                "name": "cmd-g3",
                "pane_id": "w2:p9",
                "revision": 300,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )
        raw_after_prompt = copy.deepcopy(raw_after_launch)
        raw_after_prompt["panes"][-1]["agent_status"] = "working"
        raw_after_prompt["panes"][-1]["revision"] = 301
        raw_after_prompt["agents"][-1]["agent_status"] = "working"
        raw_after_prompt["agents"][-1]["revision"] = 301

        class RotateClient:
            def __init__(self) -> None:
                self.prompted = False

            def snapshot(self) -> dict:
                return raw_after_prompt if self.prompted else raw_after_launch

        rc = RotateClient()
        split_calls: list[dict] = []
        saved: list[tuple[dict, str]] = []

        def fake_prompt(pane_id: str, prompt: str, *, wait: bool = False, timeout_ms=None) -> dict:
            rc.prompted = True
            self.assertIn("hcmd rotate --ack w2:p4", prompt)
            return {}

        rotate_res = execute_rotate(
            forced_plan,
            client=rc,
            split_pane=lambda target_pid, *, direction, cwd, env_vars=None: (
                split_calls.append(
                    {"target": target_pid, "direction": direction, "cwd": cwd, "env": env_vars}
                )
                or {"pane_id": "w2:p9"}
            ),
            run_pane=lambda _pid, _cmd: None,
            start_agent=lambda *_a, **_kw: {},
            prompt_fn=fake_prompt,
            env={},
            handoff_json_path="/tmp/w2.json",
            handoff_md_path="/tmp/w2.md",
            save_handoff=lambda p, m: saved.append((dict(p), m)),
            recent_audit=['{"action":"check"}'],
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Orchestrator │ >"},
            send_keys=lambda _pid, _keys: {},
            verify_timeout=0.05,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
            now=1200.0,
        )
        self.assertEqual(rotate_res.status, "pending_ack")
        self.assertFalse(rotate_res.old_pane_closed)
        self.assertEqual(rotate_res.new_pane_id, "w2:p9")
        self.assertIsNone(split_calls[0]["env"])
        self.assertEqual(saved[0][0]["status"], "pending_ack")

        # Phase 2 --ack guards: no self-ack, reject mismatch, successor closes old.
        with self.assertRaises(CliError) as self_ack_err:
            execute_rotate_ack(
                caller=caller,
                tabs=tabs,
                ack_pane_id="w2:p4",
                prev_handoff=saved[0][0],
                handoff_json_path="/tmp/w2.json",
                handoff_md_path="/tmp/w2.md",
                save_handoff=lambda p, m: saved.append((dict(p), m)),
                close_pane=lambda _pid: None,
            )
        self.assertEqual(self_ack_err.exception.code, "CANNOT_ACK_SELF")

        wrong_caller = resolve_caller_context(
            raw_after_prompt,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p5"},
        )
        tabs_after = parse_workspace_tabs(
            raw_after_prompt, "w2", self_tab_id="w2:t4", self_pane_id="w2:p9"
        )
        with self.assertRaises(CliError) as mismatch_err:
            execute_rotate_ack(
                caller=wrong_caller,
                tabs=tabs_after,
                ack_pane_id="w2:p4",
                prev_handoff=saved[0][0],
                handoff_json_path="/tmp/w2.json",
                handoff_md_path="/tmp/w2.md",
                save_handoff=lambda p, m: saved.append((dict(p), m)),
                close_pane=lambda _pid: None,
            )
        self.assertEqual(mismatch_err.exception.code, "HANDOFF_MISMATCH")

        successor_caller = resolve_caller_context(
            raw_after_prompt,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p9"},
        )
        closed_panes: list[str] = []
        ack_res = execute_rotate_ack(
            caller=successor_caller,
            tabs=tabs_after,
            ack_pane_id="w2:p4",
            prev_handoff=saved[0][0],
            handoff_json_path="/tmp/w2.json",
            handoff_md_path="/tmp/w2.md",
            save_handoff=lambda p, m: saved.append((dict(p), m)),
            close_pane=closed_panes.append,
            now=1210.0,
        )
        self.assertEqual(ack_res.status, "completed")
        self.assertTrue(ack_res.old_pane_closed)
        self.assertEqual(closed_panes, ["w2:p4"])
        self.assertEqual(saved[-1][0]["status"], "completed")

    def test_rotate_inheritance_failed_cooldown_bypass_and_rollback(self) -> None:
        raw = copy.deepcopy(load_fixture())
        caller = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")

        default_plan = plan_rotate(caller=caller, tabs=tabs)
        self.assertEqual(default_plan.rotate_ctx, 20)
        self.assertEqual(default_plan.auto_mode, "foreground")
        self.assertEqual(default_plan.launcher, "ai-agent")

        # Inherit launcher, rotate_ctx, rotate_tokens, cursor_name, auto_config, auto_mode.
        prev = {
            "generation": 2,
            "status": "failed",
            "created_at": 1000.0,
            "launcher": "ay",
            "rotate_ctx": 18,
            "rotate_tokens": 60_000,
            "cursor_name": "watch-slot",
            "auto_config": "standing-v1",
            "auto_mode": "foreground",
        }
        inherited = plan_rotate(
            caller=caller,
            tabs=tabs,
            prev_handoff=prev,
            cooldown=300.0,
            now=1010.0,
        )
        self.assertEqual(inherited.generation, 3)
        self.assertEqual(inherited.launcher, "ay")
        self.assertEqual(inherited.rotate_ctx, 18)
        self.assertEqual(inherited.rotate_tokens, 60_000)
        self.assertEqual(inherited.cursor_name, "watch-slot")
        self.assertEqual(inherited.auto_config, "standing-v1")
        self.assertEqual(inherited.auto_mode, "foreground")

        inherited_claude = plan_rotate(
            caller=caller,
            tabs=tabs,
            prev_handoff={**prev, "launcher": "claude"},
            cooldown=300.0,
            now=1010.0,
        )
        self.assertEqual(inherited_claude.launcher, "claude")

        # Explicit flags override inherited values.
        overridden = plan_rotate(
            caller=caller,
            tabs=tabs,
            prev_handoff=prev,
            launcher_name="ai-round",
            rotate_ctx=25,
            rotate_tokens=80_000,
            cursor_name="custom",
            auto_config="custom-cfg",
            auto_mode="daemon",
            cooldown=300.0,
            now=1010.0,
        )
        self.assertEqual(overridden.launcher, "ai-round")
        self.assertEqual(overridden.rotate_ctx, 25)
        self.assertEqual(overridden.rotate_tokens, 80_000)
        self.assertEqual(overridden.cursor_name, "custom")
        self.assertEqual(overridden.auto_config, "custom-cfg")
        self.assertEqual(overridden.auto_mode, "daemon")

        # Cooldown remains enforced for completed/pending_ack handoffs.
        with self.assertRaises(CliError) as cd_completed:
            plan_rotate(
                caller=caller,
                tabs=tabs,
                prev_handoff={**prev, "status": "completed"},
                cooldown=300.0,
                now=1010.0,
            )
        self.assertEqual(cd_completed.exception.code, "ROTATE_COOLDOWN_ACTIVE")

        fg_prompt = build_rotate_bootstrap_prompt(
            handoff_md_path="/tmp/w2.md",
            old_pane_id="w2:p4",
            cursor_name="watch-slot",
            rotate_ctx=20,
            rotate_tokens=60_000,
            auto_mode="foreground",
        )
        self.assertIn("/hcmd-auto-serve", fg_prompt)
        self.assertIn("hcmd auto serve", fg_prompt)
        self.assertIn("--rotate-tokens 60000", fg_prompt)
        self.assertIn("/hcmd-init", fg_prompt)
        self.assertNotIn("/herdr-commander-init", fg_prompt)

        md_fg = render_handoff_markdown(
            {
                "workspace_id": "w2",
                "tab_id": "w2:t4",
                "old_pane_id": "w2:p4",
                "new_pane_id": "w2:p9",
                "generation": 3,
                "rotate_ctx": 20,
                "rotate_tokens": 60_000,
                "auto_mode": "foreground",
                "status": "failed",
                "error": "kickoff stalled",
            }
        )
        self.assertIn("/hcmd-auto-serve", md_fg)
        self.assertIn("hcmd auto serve", md_fg)
        self.assertIn("--rotate-tokens 60000", md_fg)
        self.assertIn("/hcmd-init", md_fg)
        self.assertNotIn("/herdr-commander-init", md_fg)
        self.assertIn("**Status**: `failed`", md_fg)

        # Rollback on launch failure closes new pane and writes no handoff.
        closed_on_launch: list[str] = []
        saved_on_launch: list[tuple[dict, str]] = []

        class SnapOnlyClient:
            def snapshot(self) -> dict:
                return raw

        with self.assertRaises(CliError):
            execute_rotate(
                inherited,
                client=SnapOnlyClient(),
                split_pane=lambda _pid, **_kw: {"pane_id": "w2:p9"},
                run_pane=lambda _pid, _cmd: (_ for _ in ()).throw(
                    CliError("RUN_FAILED", "launch failed", "retry")
                ),
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env={},
                handoff_json_path="/tmp/w2.json",
                handoff_md_path="/tmp/w2.md",
                save_handoff=lambda p, m: saved_on_launch.append((dict(p), m)),
                close_pane=closed_on_launch.append,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(closed_on_launch, ["w2:p9"])
        self.assertEqual(saved_on_launch, [])

        # Rollback on kickoff prompt failure closes new pane and marks handoff failed.
        raw_after_launch = copy.deepcopy(raw)
        raw_after_launch["panes"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/home/user/gh/demo-skills",
                "foreground_cwd": "/home/user/gh/demo-skills",
                "focused": False,
                "pane_id": "w2:p9",
                "revision": 300,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )
        raw_after_launch["agents"].append(
            {
                "agent": "agy",
                "agent_status": "idle",
                "cwd": "/home/user/gh/demo-skills",
                "interactive_ready": True,
                "name": "cmd-g3",
                "pane_id": "w2:p9",
                "revision": 300,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )

        class LaunchOkClient:
            def snapshot(self) -> dict:
                return raw_after_launch

        closed_on_prompt: list[str] = []
        saved_on_prompt: list[tuple[dict, str]] = []
        with self.assertRaises(CliError) as prompt_err:
            execute_rotate(
                inherited,
                client=LaunchOkClient(),
                split_pane=lambda _pid, **_kw: {"pane_id": "w2:p9"},
                run_pane=lambda _pid, _cmd: None,
                start_agent=lambda *_a, **_kw: {},
                prompt_fn=lambda *_a, **_kw: {},
                env={},
                handoff_json_path="/tmp/w2.json",
                handoff_md_path="/tmp/w2.md",
                save_handoff=lambda p, m: saved_on_prompt.append((dict(p), m)),
                read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Orchestrator │ >"},
                send_keys=lambda _pid, _keys: {},
                close_pane=closed_on_prompt.append,
                verify_timeout=0.05,
                poll_interval=0.01,
                sleep_fn=lambda _s: None,
                now=1200.0,
            )
        self.assertEqual(prompt_err.exception.code, "PROMPT_NOT_ACCEPTED")
        self.assertEqual(closed_on_prompt, ["w2:p9"])
        self.assertEqual(saved_on_prompt[0][0]["status"], "pending_ack")
        self.assertEqual(saved_on_prompt[-1][0]["status"], "failed")

    def test_send_kickoff_envelope_and_raw_followup(self) -> None:
        raw = load_fixture()
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)
        target_space = next(s for s in spaces if s.workspace_id == "w2")

        envelope = build_commander_kickoff_envelope(
            space=target_space,
            commander_workspace_id="w4",
            context_notes=["Tracker: #1124", "Use flock on shared cache", "Sibling w1 owns parser"],
        )
        env_lines = envelope.splitlines()
        self.assertLessEqual(len(env_lines), 10)
        self.assertIn("w2 (demo-skills)", envelope)
        self.assertIn("Herdr Commander (w4)", envelope)
        self.assertIn("Human-in-the-loop:", envelope)
        self.assertIn("hcmd tab", envelope)
        self.assertIn("Context: Tracker: #1124", envelope)
        self.assertIn("Context: Use flock on shared cache", envelope)
        self.assertIn("Context: Sibling w1 owns parser", envelope)
        self.assertIn("Status / Summary / Evidence / Decision / Next", envelope)

        self.assertEqual(
            compose_send_prompt("1. yes", space=target_space, kickoff=False),
            "1. yes",
        )
        with self.assertRaises(CliError) as empty_err:
            compose_send_prompt("   ", space=target_space, kickoff=True)
        self.assertEqual(empty_err.exception.code, "EMPTY_PROMPT")

        decision_tail = (
            "Old noise\n"
            "- Status: blocked\n"
            "- Summary: Need choice.\n"
            "- Evidence: test.log\n"
            "- Decision / Next: Approve option A?\n"
        )
        compacted, truncated = compact_peek_text(decision_tail, max_chars=500)
        self.assertFalse(truncated)
        self.assertTrue(compacted.startswith("- Status: blocked"))
        self.assertNotIn("Old noise", compacted)

        raw_working = copy.deepcopy(raw)
        for entry in (*raw_working["panes"], *raw_working["agents"]):
            if entry.get("pane_id") == "w2:p4":
                entry["agent_status"] = "working"
        sent_prompts: list[str] = []
        turn = {"started": False}

        class SnapClient:
            def snapshot(self) -> dict:
                # The multiline kickoff prompt is verified: the pane must leave `idle`.
                return raw_working if turn["started"] else raw

            def read_detection(self, _pane_id: str) -> str:
                return ""

        parser = build_parser()
        mode = OutputMode("json", False, False, False)

        def fake_agent_prompt(_pid: str, prompt: str, *, wait: bool = False, timeout_ms=None):
            sent_prompts.append(prompt)
            turn["started"] = True
            return {}

        ns_plain = parser.parse_args(["send", "w2", "--prompt", "1. yes", "--json"])
        with patch("herdr_commander.cli.agent_prompt", side_effect=fake_agent_prompt):
            plain_out = json.loads(_dispatch(ns_plain, SnapClient(), {}, "w4", mode))
        self.assertEqual(sent_prompts[-1], "1. yes")
        self.assertNotIn("kickoff", plain_out["data"])

        ns_kickoff = parser.parse_args(
            [
                "send",
                "w2",
                "--kickoff",
                "--context",
                "Tracker: #1124",
                "--context",
                "Own file A",
                "--context",
                "Use flock",
                "--prompt",
                "Objective: run tests",
                "--json",
            ]
        )
        turn["started"] = False
        with (
            patch("herdr_commander.cli.agent_prompt", side_effect=fake_agent_prompt),
            patch("herdr_commander.cli.agent_send_keys") as kick_keys,
        ):
            kick_out = json.loads(_dispatch(ns_kickoff, SnapClient(), {}, "w4", mode))
        kick_keys.assert_not_called()
        self.assertTrue(kick_out["data"]["kickoff"])
        self.assertIn("Herdr Commander (w4)", sent_prompts[-1])
        self.assertIn("w2 (demo-skills)", sent_prompts[-1])
        self.assertIn("Context: Tracker: #1124", sent_prompts[-1])
        self.assertIn("Context: Own file A", sent_prompts[-1])
        self.assertIn("Context: Use flock", sent_prompts[-1])
        self.assertTrue(sent_prompts[-1].endswith("\n\nObjective: run tests"))

    def test_coalesce_events_prioritizes_status_and_collapses_pane_updates(self) -> None:
        burst = [
            {"event": "pane.updated", "data": {"workspace_id": "w1", "pane_id": "w1:p1", "seq": i}}
            for i in range(50)
        ]
        burst.append({"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p1"}})
        burst.append(
            {"event": "pane.updated", "data": {"workspace_id": "w2", "pane_id": "w2:p1", "seq": 7}}
        )
        burst.append({"event": "pane.created", "data": {"pane_id": "w1:p5"}})

        coalesced = coalesce_events(burst)
        self.assertEqual(
            [ev["event"] for ev in coalesced],
            ["pane.agent_status_changed", "pane.created", "pane.updated", "pane.updated"],
        )
        self.assertEqual(coalesced[2]["data"]["seq"], 49)
        self.assertEqual(coalesced[3]["data"]["seq"], 7)

    def test_execute_wait_filters_unwatched_updates_and_resubscribes_new_panes(self) -> None:
        snap1 = copy.deepcopy(load_fixture())
        for p in snap1["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "working"
        for a in snap1["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "working"

        # Snap2 adds a brand-new working sub-tab pane w1:p9 mid-wait.
        snap2 = copy.deepcopy(snap1)
        snap2["tabs"].append(
            {
                "agent_status": "working",
                "focused": False,
                "label": "ci",
                "number": 5,
                "pane_count": 1,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        snap2["panes"].append(
            {
                "agent": "claude",
                "agent_status": "working",
                "cwd": "/tmp/repo",
                "foreground_cwd": "/tmp/repo",
                "focused": False,
                "pane_id": "w1:p9",
                "revision": 10,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )
        snap2["agents"].append(
            {
                "agent": "claude",
                "agent_status": "working",
                "cwd": "/tmp/repo",
                "interactive_ready": True,
                "name": "ci",
                "pane_id": "w1:p9",
                "revision": 10,
                "tab_id": "w1:t5",
                "workspace_id": "w1",
            }
        )

        # Snap3 sets w1:p9 to blocked.
        snap3 = copy.deepcopy(snap2)
        for p in snap3["panes"]:
            if p["pane_id"] == "w1:p9":
                p["agent_status"] = "blocked"
                p["revision"] = 11
        for a in snap3["agents"]:
            if a["pane_id"] == "w1:p9":
                a["agent_status"] = "blocked"
                a["revision"] = 11
        for t in snap3["tabs"]:
            if t["tab_id"] == "w1:t5":
                t["agent_status"] = "blocked"

        class DynamicSubtabClient:
            def __init__(self) -> None:
                self.snap_calls = 0
                self.subscriptions: list[list[str]] = []

            def snapshot(self) -> dict:
                self.snap_calls += 1
                if self.snap_calls == 1:
                    return snap1
                if self.snap_calls == 2:
                    return snap2
                return snap3

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, pane_ids, *, deadline: float):
                self.subscriptions.append(list(pane_ids))
                if len(self.subscriptions) == 1:
                    # Unwatched workspace w99 update must not trigger extra snapshot.
                    yield {
                        "event": "pane.updated",
                        "data": {"workspace_id": "w99", "pane_id": "w99:p1"},
                    }
                    yield {
                        "event": "pane.created",
                        "data": {"workspace_id": "w1", "pane_id": "w1:p9"},
                    }
                else:
                    yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p9"}}

        client = DynamicSubtabClient()
        res, _cur, _warns = execute_wait_with_cursor(
            client=client,
            until=("blocked", "done"),
            workspace="w1",
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            include_subtabs=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": f"blocked:{pid}"},
            debounce_seconds=0.0,
        )
        self.assertEqual(len(client.subscriptions), 2)
        self.assertNotIn("w1:p9", client.subscriptions[0])
        self.assertIn("w1:p9", client.subscriptions[1])
        self.assertEqual(client.snap_calls, 3)
        self.assertEqual(res.reason, "changed")
        assert res.digest is not None
        self.assertEqual(res.digest.entries[0].change_reason, "subtab_blocked")

    def test_auto_circuit_breaker_and_rotate_handoff_integration(self) -> None:
        state = AutoState()
        # Non-dispatch audit entries do not consume consecutive budget.
        state, audit0, rec0, err0 = apply_auto_record(
            state,
            workspace_id="w1",
            action="skip_blocklist",
            reason="needs_human",
            outcome="escalated",
            enforce=True,
            now=100.0,
        )
        self.assertIsNone(err0)
        assert rec0 is not None
        self.assertFalse(rec0.counted_space)
        self.assertEqual(rec0.consecutive, 0)
        self.assertEqual(audit0["action"], "skip_blocklist")

        # 3 autonomous dispatches succeed; 4th trips circuit breaker.
        for i in range(1, 4):
            state, _audit, rec, err = apply_auto_record(
                state,
                workspace_id="w1",
                action="dispatch_followup",
                reason=f"step_{i}",
                outcome="sent",
                enforce=True,
                now=100.0 + i,
            )
            self.assertIsNone(err)
            assert rec is not None
            self.assertEqual(rec.consecutive, i)

        tripped_state, trip_audit, rec_fail, err_trip = apply_auto_record(
            state,
            workspace_id="w1",
            action="dispatch_followup",
            reason="step_4",
            outcome="sent",
            enforce=True,
            now=105.0,
        )
        self.assertIsNone(rec_fail)
        self.assertIsNotNone(err_trip)
        assert err_trip is not None
        self.assertEqual(err_trip.code, "CIRCUIT_BREAKER_TRIPPED")
        self.assertEqual(trip_audit["action"], "circuit_breaker_tripped")
        self.assertTrue(tripped_state.spaces_map()["w1"].tripped)

        # PR sync cap = 2 even across different workspaces.
        pr_state = AutoState()
        for idx, ws in enumerate(("w2", "w3"), start=1):
            pr_state, _a, rec_p, err_p = apply_auto_record(
                pr_state,
                workspace_id=ws,
                action="dispatch_pr_sync",
                reason="tcr_ready",
                outcome="sent",
                pr_number="#1234",
                policy="standing-approved",
                enforce=True,
                now=200.0 + idx,
            )
            self.assertIsNone(err_p)
            assert rec_p is not None
            self.assertEqual(rec_p.pr_sync_count, idx)

        chk = evaluate_auto_budget(pr_state, workspace_id="w5", pr_number="1234", is_pr_sync=True)
        self.assertFalse(chk.allowed)
        self.assertEqual(chk.reason, "pr_sync_cap_reached")

        # Reset clears specified workspace and PR counters.
        reset_state, reset_audit, reset_res = apply_auto_reset(
            tripped_state, workspace_id="w1", reason="user_confirmed", now=300.0
        )
        self.assertEqual(reset_res.spaces_reset, ("w1",))
        self.assertEqual(reset_audit["action"], "human_reset")
        self.assertNotIn("w1", reset_state.spaces_map())

        # Rotate handoff embeds auto_state and has_pending_cursor.
        raw = copy.deepcopy(load_fixture())
        caller = resolve_caller_context(
            raw,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        tabs = parse_workspace_tabs(raw, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        plan = plan_rotate(caller=caller, tabs=tabs, now=1000.0)
        raw_after = copy.deepcopy(raw)
        raw_after["panes"].append(
            {
                "agent": "agy",
                "agent_status": "working",
                "cwd": "/tmp/repo",
                "foreground_cwd": "/tmp/repo",
                "focused": False,
                "pane_id": "w2:p9",
                "revision": 301,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )
        raw_after["agents"].append(
            {
                "agent": "agy",
                "agent_status": "working",
                "cwd": "/tmp/repo",
                "interactive_ready": True,
                "name": "cmd-g1",
                "pane_id": "w2:p9",
                "revision": 301,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )

        class RotClient:
            def snapshot(self) -> dict:
                return raw_after

        saved: list[tuple[dict, str]] = []
        execute_rotate(
            plan,
            client=RotClient(),
            split_pane=lambda *_a, **_kw: {"pane_id": "w2:p9"},
            run_pane=lambda _pid, _cmd: None,
            start_agent=lambda *_a, **_kw: {},
            prompt_fn=lambda *_a, **_kw: {},
            env={},
            handoff_json_path="/tmp/w2.json",
            handoff_md_path="/tmp/w2.md",
            save_handoff=lambda p, m: saved.append((dict(p), m)),
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Orchestrator │ >"},
            send_keys=lambda _pid, _keys: {},
            verify_timeout=0.05,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
            auto_state=tripped_state.to_dict(),
            has_pending_cursor=True,
        )
        self.assertTrue(saved[0][0]["has_pending_cursor"])
        self.assertEqual(saved[0][0]["auto_state"]["spaces"]["w1"]["consecutive"], 3)
        self.assertIn("Pending Uncommitted Cursor", saved[0][1])
        self.assertIn("Space `w1`: consecutive=3 [TRIPPED]", saved[0][1])

    def test_send_auto_action_enforces_and_records_via_dispatch(self) -> None:
        raw = load_fixture()

        class SnapClient:
            def snapshot(self) -> dict:
                return raw

            def read_detection(self, _pane_id: str) -> str:
                return ""

        parser = build_parser()
        mode = OutputMode("json", False, False, False)
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {"XDG_STATE_HOME": tmpdir}
            with patch("herdr_commander.cli.agent_prompt", return_value={}):
                for idx in (1, 2):
                    ns = parser.parse_args(
                        [
                            "send",
                            "w2",
                            "--auto-action",
                            "dispatch_pr_sync",
                            "--auto-pr",
                            "1234",
                            "--auto-reason",
                            f"sync_{idx}",
                            "--auto-policy",
                            "standing-approved",
                            "--prompt",
                            "Sync PR",
                            "--json",
                        ]
                    )
                    out = json.loads(_dispatch(ns, SnapClient(), env, "w4", mode))
                    self.assertEqual(out["data"]["auto_consecutive"], idx)
                    self.assertEqual(out["data"]["auto_pr_sync_count"], idx)

                ns_trip = parser.parse_args(
                    [
                        "send",
                        "w2",
                        "--auto-action",
                        "dispatch_pr_sync",
                        "--auto-pr",
                        "1234",
                        "--auto-reason",
                        "sync_3",
                        "--prompt",
                        "Sync PR again",
                        "--json",
                    ]
                )
                with self.assertRaises(CliError) as trip_err:
                    _dispatch(ns_trip, SnapClient(), env, "w4", mode)
                self.assertEqual(trip_err.exception.code, "CIRCUIT_BREAKER_TRIPPED")

    def test_transitions_only_settle_window_and_compact_wait_result(self) -> None:
        base = copy.deepcopy(load_fixture())
        for p in base["panes"]:
            if p["workspace_id"] in {"w1", "w2", "w6"}:
                p["cwd"] = "/tmp"
                if "foreground_cwd" in p:
                    p["foreground_cwd"] = "/tmp"
            if p["pane_id"] in {"w1:p1", "w6:p2"}:
                p["agent_status"] = "working"
        for a in base["agents"]:
            if a["workspace_id"] in {"w1", "w2", "w6"}:
                a["cwd"] = "/tmp"
            if a["pane_id"] in {"w1:p1", "w6:p2"}:
                a["agent_status"] = "working"

        # 1) transitions_only ignores output_updated on already-idle w2:p4.
        idle_redraw = copy.deepcopy(base)
        for p in idle_redraw["panes"]:
            if p["pane_id"] == "w2:p4":
                p["revision"] = 201
        for a in idle_redraw["agents"]:
            if a["pane_id"] == "w2:p4":
                a["revision"] = 201

        spaces_base = parse_snapshot(base, self_workspace_id="w4", path_exists=lambda _p: True)
        _, cur0, _ = execute_digest_with_cursor(
            [s for s in spaces_base if not s.is_self],
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Prompt >"},
            since_last=True,
            prev_cursor=None,
            cursor_scope="t",
        )
        spaces_redraw = parse_snapshot(
            idle_redraw, self_workspace_id="w4", path_exists=lambda _p: True
        )
        res_ignored, _, _ = execute_digest_with_cursor(
            [s for s in spaces_redraw if not s.is_self],
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Spinner updated"},
            since_last=True,
            prev_cursor=cur0,
            cursor_scope="t",
            ignore_output_updates=True,
        )
        self.assertFalse(res_ignored.changed)

        # 2) settle_window batches w6 done + w1 done into one wakeup.
        snap_w6_done = copy.deepcopy(base)
        for p in snap_w6_done["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "done"
        for a in snap_w6_done["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "done"

        snap_both_done = copy.deepcopy(snap_w6_done)
        for p in snap_both_done["panes"]:
            if p["pane_id"] == "w1:p1":
                p["agent_status"] = "done"
        for a in snap_both_done["agents"]:
            if a["pane_id"] == "w1:p1":
                a["agent_status"] = "done"

        class BatchClient:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                if self.calls == 1:
                    return base
                if self.calls == 2:
                    return snap_w6_done
                return snap_both_done

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                if self.calls == 1:
                    yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w6:p2"}}
                else:
                    yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p1"}}

        batch_res, _, _ = execute_wait_with_cursor(
            client=BatchClient(),
            until=("blocked", "done"),
            workspace=None,
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": f"done:{pid}"},
            debounce_seconds=0.0,
            transitions_only=True,
            settle_window=1.0,
        )
        self.assertEqual(batch_res.reason, "changed")
        assert batch_res.digest is not None
        matched_ids = sorted(s.workspace_id for s in batch_res.matched)
        self.assertEqual(matched_ids, ["w1", "w6"])

        # Compact WaitResult trims `matched` entries when compact digest is attached.
        compact_payload = WaitResult(
            until=("blocked", "done"),
            matched=batch_res.matched,
            elapsed_seconds=0.1,
            from_initial_snapshot=False,
            reason="changed",
            digest=DigestResult(
                total_workspaces=2,
                counts={"done": 2},
                sub_tabs_blocked_count=0,
                entries=(),
                peek_lines=15,
                include_all=False,
                compact=True,
            ),
        ).to_dict()
        self.assertEqual(
            set(compact_payload["matched"][0].keys()),
            {"workspace_id", "label", "attention"},
        )

        # 3) Urgent newly_blocked bypasses settle_window immediately.
        snap_blocked = copy.deepcopy(base)
        for p in snap_blocked["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "blocked"
        for a in snap_blocked["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "blocked"

        class UrgentClient:
            def __init__(self) -> None:
                self.calls = 0
                self.sub_calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                return base if self.calls == 1 else snap_blocked

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                self.sub_calls += 1
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w6:p2"}}

        uc = UrgentClient()
        urgent_res, _, _ = execute_wait_with_cursor(
            client=uc,
            until=("blocked", "done"),
            workspace=None,
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Allow?"},
            debounce_seconds=0.0,
            settle_window=10.0,
        )
        self.assertEqual(uc.sub_calls, 1)
        self.assertEqual([s.workspace_id for s in urgent_res.matched], ["w6"])

    def test_model_effort_launch_args_wait_filters_and_compact_pruning(self) -> None:
        # 1) Model & effort command building across launchers.
        self.assertEqual(
            build_pane_run_command(
                LAUNCHERS["ay"], {}, model="gemini-4-hydrogen-medium", effort="low"
            ),
            "ay --model gemini-4-hydrogen-medium --effort low",
        )
        self.assertEqual(
            build_pane_run_command(LAUNCHERS["ai-round"], {}, model="sonnet", effort="medium"),
            "ai-round --model sonnet --effort medium",
        )
        self.assertEqual(
            build_pane_run_command(
                LAUNCHERS["ai-agent"], {}, model="gemini-4-hydrogen-medium", effort="low"
            ),
            "ai-agent -- --model gemini-4-hydrogen-medium --effort low",
        )
        self.assertEqual(
            build_agent_start_args(LAUNCHERS["claude"], {}, model="sonnet", effort="low")[2:],
            ["--dangerously-skip-permissions", "--model", "sonnet", "--effort", "low"],
        )
        self.assertEqual(
            build_agent_start_args(LAUNCHERS["codex"], {}, model="gpt-5-codex", effort="high"),
            [
                "--profile",
                "local",
                "--dangerously-bypass-approvals-and-sandbox",
                "-m",
                "gpt-5-codex",
            ],
        )
        with self.assertRaises(CliError) as shell_err:
            build_agent_start_args(LAUNCHERS["shell"], {}, model="sonnet")
        self.assertEqual(shell_err.exception.code, "CONFLICTING_OPTIONS")

        # 2) wait_subtabs_done suppresses Tab 1 settled_done while subtab w1:p4 is working,
        # wakes with subtabs_settled once w1:p4 finishes, and never suppresses subtab_blocked.
        base = copy.deepcopy(load_fixture())
        for p in base["panes"]:
            if p["workspace_id"] in {"w1", "w6"}:
                p["cwd"] = "/tmp"
                if "foreground_cwd" in p:
                    p["foreground_cwd"] = "/tmp"
            if p["pane_id"] in {"w1:p1", "w1:p4", "w6:p2"}:
                p["agent_status"] = "working"
            elif p["pane_id"] == "w1:p2":
                p["agent_status"] = "done"
        for a in base["agents"]:
            if a["workspace_id"] in {"w1", "w6"}:
                a["cwd"] = "/tmp"
            if a["pane_id"] in {"w1:p1", "w1:p4", "w6:p2"}:
                a["agent_status"] = "working"
            elif a["pane_id"] == "w1:p2":
                a["agent_status"] = "done"
        for t in base["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "working"
            elif t["tab_id"] == "w1:t2":
                t["agent_status"] = "done"

        snap_tab1_done = copy.deepcopy(base)
        for p in snap_tab1_done["panes"]:
            if p["pane_id"] == "w1:p1":
                p["agent_status"] = "done"
                p["revision"] = 101
        for a in snap_tab1_done["agents"]:
            if a["pane_id"] == "w1:p1":
                a["agent_status"] = "done"
                a["revision"] = 101

        snap_subtab_done = copy.deepcopy(snap_tab1_done)
        for p in snap_subtab_done["panes"]:
            if p["pane_id"] == "w1:p4":
                p["agent_status"] = "done"
                p["revision"] = 102
        for a in snap_subtab_done["agents"]:
            if a["pane_id"] == "w1:p4":
                a["agent_status"] = "done"
                a["revision"] = 102
        for t in snap_subtab_done["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "done"

        class SubtabGateClient:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                if self.calls == 1:
                    return base
                if self.calls == 2:
                    return snap_tab1_done
                return snap_subtab_done

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p1"}}
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p4"}}

        sub_res, _, _ = execute_wait_with_cursor(
            client=SubtabGateClient(),
            until=("blocked", "done"),
            workspace="w1",
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            include_subtabs=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "All subtabs done."},
            debounce_seconds=0.0,
            wait_subtabs_done=True,
        )
        self.assertEqual(sub_res.reason, "changed")
        assert sub_res.digest is not None
        self.assertEqual(sub_res.digest.entries[0].change_reason, "subtabs_settled")
        # Compact entry omits empty/null optional keys and compact peek omits redundant keys.
        compact_entry = sub_res.digest.to_dict()["entries"][0]
        self.assertNotIn("work_item_ids", compact_entry["workspace"])
        self.assertNotIn("deleted_hint", compact_entry["workspace"])
        self.assertNotIn("lines", compact_entry["peeks"][0])
        self.assertNotIn("is_primary", compact_entry["peeks"][0])

        # Subtab blocked still wakes immediately even when wait_subtabs_done=True.
        snap_subtab_blocked = copy.deepcopy(base)
        for p in snap_subtab_blocked["panes"]:
            if p["pane_id"] == "w1:p4":
                p["agent_status"] = "blocked"
        for a in snap_subtab_blocked["agents"]:
            if a["pane_id"] == "w1:p4":
                a["agent_status"] = "blocked"
        for t in snap_subtab_blocked["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "blocked"

        class SubtabBlockedClient:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                return base if self.calls == 1 else snap_subtab_blocked

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p4"}}

        sb_res, _, _ = execute_wait_with_cursor(
            client=SubtabBlockedClient(),
            until=("blocked", "done"),
            workspace="w1",
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            include_subtabs=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Approve?"},
            debounce_seconds=0.0,
            wait_subtabs_done=True,
        )
        assert sb_res.digest is not None
        self.assertEqual(sb_res.digest.entries[0].change_reason, "subtab_blocked")

        # 3) wake_policy="urgent-only" sleeps past w6 done while w1 is still working,
        # waking once with both w1 and w6 when all workers settle.
        snap_w6_done = copy.deepcopy(base)
        for p in snap_w6_done["panes"]:
            if p["pane_id"] == "w6:p2":
                p["agent_status"] = "done"
        for a in snap_w6_done["agents"]:
            if a["pane_id"] == "w6:p2":
                a["agent_status"] = "done"

        snap_all_done = copy.deepcopy(snap_w6_done)
        for p in snap_all_done["panes"]:
            if p["pane_id"] in {"w1:p1", "w1:p4"}:
                p["agent_status"] = "done"
        for a in snap_all_done["agents"]:
            if a["pane_id"] in {"w1:p1", "w1:p4"}:
                a["agent_status"] = "done"
        for t in snap_all_done["tabs"]:
            if t["tab_id"] == "w1:t4":
                t["agent_status"] = "done"

        class UrgentOnlyClient:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                if self.calls == 1:
                    return base
                if self.calls == 2:
                    return snap_w6_done
                return snap_all_done

            def read_detection(self, _pane_id: str) -> str:
                return ""

            def subscribe_events(self, _pane_ids, *, deadline: float):
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w6:p2"}}
                yield {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p1"}}

        uo_res, _, _ = execute_wait_with_cursor(
            client=UrgentOnlyClient(),
            until=("blocked", "done"),
            workspace=None,
            workers_only=True,
            timeout=5.0,
            verify_busy=False,
            self_workspace_id="w4",
            changes_only=True,
            emit_digest=True,
            compact=True,
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": f"done:{pid}"},
            debounce_seconds=0.0,
            wake_policy="urgent-only",
        )
        self.assertEqual(uo_res.reason, "changed")
        self.assertEqual(sorted(s.workspace_id for s in uo_res.matched), ["w1", "w6"])

        # 4) Rotate stores model and effort in handoff JSON and Markdown.
        raw_rot = copy.deepcopy(load_fixture())
        caller = resolve_caller_context(
            raw_rot,
            {"HERDR_WORKSPACE_ID": "w2", "HERDR_TAB_ID": "w2:t4", "HERDR_PANE_ID": "w2:p4"},
        )
        tabs = parse_workspace_tabs(raw_rot, "w2", self_tab_id="w2:t4", self_pane_id="w2:p4")
        rot_plan = plan_rotate(
            caller=caller,
            tabs=tabs,
            launcher_name="ay",
            model="gemini-4-hydrogen-medium",
            effort="low",
            now=1000.0,
        )
        raw_rot_after = copy.deepcopy(raw_rot)
        raw_rot_after["panes"].append(
            {
                "agent": "agy",
                "agent_status": "working",
                "cwd": "/tmp",
                "foreground_cwd": "/tmp",
                "focused": False,
                "pane_id": "w2:p9",
                "revision": 301,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )
        raw_rot_after["agents"].append(
            {
                "agent": "agy",
                "agent_status": "working",
                "cwd": "/tmp",
                "interactive_ready": True,
                "name": "cmd-g1",
                "pane_id": "w2:p9",
                "revision": 301,
                "tab_id": "w2:t4",
                "workspace_id": "w2",
            }
        )

        class RotClient:
            def snapshot(self) -> dict:
                return raw_rot_after

        saved_rot: list[tuple[dict, str]] = []
        run_cmds: list[str] = []
        rot_res = execute_rotate(
            rot_plan,
            client=RotClient(),
            split_pane=lambda *_a, **_kw: {"pane_id": "w2:p9"},
            run_pane=lambda _pid, cmd: run_cmds.append(cmd),
            start_agent=lambda *_a, **_kw: {},
            prompt_fn=lambda *_a, **_kw: {},
            env={},
            handoff_json_path="/tmp/w2.json",
            handoff_md_path="/tmp/w2.md",
            save_handoff=lambda p, m: saved_rot.append((dict(p), m)),
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Orchestrator │ >"},
            send_keys=lambda _pid, _keys: {},
            verify_timeout=0.05,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(rot_res.model, "gemini-4-hydrogen-medium")
        self.assertEqual(rot_res.effort, "low")
        self.assertEqual(run_cmds[0], "ay --model gemini-4-hydrogen-medium --effort low")
        self.assertEqual(saved_rot[0][0]["model"], "gemini-4-hydrogen-medium")
        self.assertIn("model=gemini-4-hydrogen-medium effort=low", saved_rot[0][1])

    def test_jump_targets_and_focus_back_resolution(self) -> None:
        raw = copy.deepcopy(load_fixture())
        spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda _p: True)

        digest_res, _cursor, _warns = execute_digest_with_cursor(
            [s for s in spaces if not s.is_self],
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "Needs approval?"},
            since_last=True,
            compact=True,
            web_ui_base_url="https://dev2.baboon-rudd.ts.net",
        )
        targets = build_jump_targets_from_digest(
            digest_res,
            spaces,
            web_ui_base_url="https://dev2.baboon-rudd.ts.net",
        )
        self.assertTrue(targets)
        self.assertEqual([t.index for t in targets], list(range(1, len(targets) + 1)))
        # Blocked sub-tab w1:p4 in api-server should be included with its web_url.
        subtab_target = next(t for t in targets if t.pane_id == "w1:p4")
        self.assertFalse(subtab_target.is_primary)
        self.assertEqual(
            subtab_target.web_url,
            "https://dev2.baboon-rudd.ts.net/?ws=w1-api-server&pane=w1%3Ap4&view=terminal",
        )

        # Filtering removes closed panes and preserves live ones.
        live_only = filter_live_jump_targets(
            targets,
            {
                **raw,
                "panes": [p for p in raw["panes"] if p["pane_id"] != "w1:p4"],
            },
            spaces,
            web_ui_base_url="https://dev2.baboon-rudd.ts.net",
        )
        self.assertFalse(any(t.pane_id == "w1:p4" for t in live_only))
        self.assertEqual([t.index for t in live_only], list(range(1, len(live_only) + 1)))

        # `resolve_focus_target` handles jump index, exact pane ID, and workspace label.
        idx_res = resolve_focus_target(raw, spaces, "1", jump_targets=targets)
        self.assertEqual(idx_res[4], targets[0].pane_id)
        self.assertEqual(idx_res[5], "jump_index")

        pane_res = resolve_focus_target(raw, spaces, "w1:p4")
        self.assertEqual((pane_res[0], pane_res[4], pane_res[5]), ("w1", "w1:p4", "pane_id"))

        ws_res = resolve_focus_target(raw, spaces, "demo-skills")
        self.assertEqual((ws_res[0], ws_res[4], ws_res[5]), ("w2", "w2:p4", "workspace"))

        # `build_jump_targets_from_spaces` excludes caller pane when requested.
        all_targets = build_jump_targets_from_spaces(spaces, exclude_pane_id="w4:p1")
        self.assertFalse(any(t.pane_id == "w4:p1" for t in all_targets))

        # `resolve_back_target` prefers previous_pane_id, then live commander, else raises.
        back_prev = resolve_back_target(
            raw,
            spaces,
            jump_state=JumpState(previous_pane_id="w2:p4"),
            current_pane_id="w1:p4",
        )
        self.assertEqual((back_prev[4], back_prev[5]), ("w2:p4", "previous_pane"))

        cmd_rec = CommanderRecord(
            workspace_id="w4",
            tab_id="w4:t1",
            pane_id="w4:p1",
            label="herdr-spaces-status",
            socket_path="/tmp/herdr.sock",
            claimed_at=100.0,
        )
        back_cmd = resolve_back_target(
            raw,
            spaces,
            jump_state=JumpState(previous_pane_id="w99:p1"),
            current_pane_id="w1:p4",
            commander_record=cmd_rec,
        )
        self.assertEqual((back_cmd[4], back_cmd[5]), ("w4:p1", "commander"))

        with self.assertRaises(CliError) as no_back:
            resolve_back_target(
                raw,
                spaces,
                jump_state=JumpState(),
                current_pane_id="w4:p1",
                commander_record=cmd_rec,
            )
        self.assertEqual(no_back.exception.code, "NO_PREVIOUS_PANE")

    def test_ensure_reuse_guards_starting_agents_and_busy_panes_and_accepts_no_focus(self) -> None:
        raw_shell = copy.deepcopy(load_fixture())
        raw_claude_ready = copy.deepcopy(raw_shell)
        for p in raw_claude_ready["panes"]:
            if p["pane_id"] == "w5:p1":
                p["agent"] = "claude"
                p["agent_status"] = "idle"
        raw_claude_ready["agents"].append(
            {
                "agent": "claude",
                "agent_status": "idle",
                "cwd": "/home/user/gh/cli-tools",
                "interactive_ready": True,
                "name": "cli-tools",
                "pane_id": "w5:p1",
                "revision": 505,
                "tab_id": "w5:t1",
                "workspace_id": "w5",
            }
        )

        spaces = parse_snapshot(raw_shell, self_workspace_id="w4", path_exists=lambda _p: True)
        plan = plan_ensure(
            spaces,
            label=None,
            cwd=None,
            launcher_name="ai-round",
            reuse_target="w5",
        )

        # 1. Compatible agent starting (`ai3` -> claude): waits without calling run_pane.
        class StartingClaudeClient:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot(self) -> dict:
                self.calls += 1
                return raw_shell if self.calls == 1 else raw_claude_ready

        ran_cmds: list[str] = []
        res = execute_ensure(
            plan,
            client=StartingClaudeClient(),
            create_cwd=lambda *_a: {},
            run_pane=lambda _pid, cmd: ran_cmds.append(cmd),
            start_agent=lambda *_a, **_kw: {},
            env={},
            pane_process_info=lambda _pid: {
                "shell_pid": 100,
                "foreground_process_group_id": 200,
                "foreground_processes": [
                    {
                        "pid": 200,
                        "name": "python3",
                        "cmdline": "python-modern /home/vimkim/.config/my-scripts/bin/ai3",
                    }
                ],
            },
            self_workspace_id="w4",
            ready_timeout=1.0,
            poll_interval=0.01,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(ran_cmds, [])
        self.assertEqual(res.agent_action, "reuse")
        self.assertEqual(res.agent_kind, "claude")

        # 2. Incompatible agent starting (`codex`) raises OCCUPIED_BY_OTHER_AGENT without run_pane.
        with self.assertRaises(CliError) as other_err:
            execute_ensure(
                plan,
                client=FakeClient([raw_shell]),
                create_cwd=lambda *_a: {},
                run_pane=lambda _pid, cmd: ran_cmds.append(cmd),
                start_agent=lambda *_a, **_kw: {},
                env={},
                pane_process_info=lambda _pid: {
                    "shell_pid": 100,
                    "foreground_process_group_id": 201,
                    "foreground_processes": [
                        {"pid": 201, "name": "codex", "cmdline": "codex --profile local"}
                    ],
                },
                self_workspace_id="w4",
            )
        self.assertEqual(other_err.exception.code, "OCCUPIED_BY_OTHER_AGENT")
        self.assertEqual(ran_cmds, [])

        # 3. Non-agent foreground process (`ssh`) raises PANE_BUSY without run_pane.
        with self.assertRaises(CliError) as busy_err:
            execute_ensure(
                plan,
                client=FakeClient([raw_shell]),
                create_cwd=lambda *_a: {},
                run_pane=lambda _pid, cmd: ran_cmds.append(cmd),
                start_agent=lambda *_a, **_kw: {},
                env={},
                pane_process_info=lambda _pid: {
                    "shell_pid": 100,
                    "foreground_process_group_id": 202,
                    "foreground_processes": [
                        {"pid": 202, "name": "ssh", "cmdline": "/usr/bin/ssh 100.90.75.34"}
                    ],
                },
                self_workspace_id="w4",
            )
        self.assertEqual(busy_err.exception.code, "PANE_BUSY")
        self.assertEqual(ran_cmds, [])

        # 4. Parser accepts `--no-focus` on `ensure`.
        ns = build_parser().parse_args(["ensure", "--reuse", "w5", "--no-focus", "--json"])
        self.assertEqual(ns.reuse, "w5")

    def test_prompt_claims_commander_identity_and_validate_send_provenance(self) -> None:
        self.assertTrue(prompt_claims_commander_identity("[Commander → CBRD-28280] approve"))
        self.assertTrue(prompt_claims_commander_identity("[Commander] follow up"))
        self.assertTrue(prompt_claims_commander_identity("[Herdr Commander Kickoff]\nRole: ..."))
        self.assertFalse(prompt_claims_commander_identity("1. Proceed with local tests"))
        self.assertFalse(prompt_claims_commander_identity("Note about [other] tag"))

        cmd = CommanderRecord(
            workspace_id="w1",
            tab_id="w1:t1",
            pane_id="w1:p1",
            label="cmd",
            socket_path="/tmp/h.sock",
            claimed_at=1.0,
        )
        other = WhoamiResult(
            in_herdr=True,
            role="space_lead",
            workspace_id="w3",
            tab_id="w3:t1",
            pane_id="w3:p1",
            active_commander=cmd,
            commander_live=True,
            is_commander_pane=False,
        )
        validate_send_provenance(
            prompt="Normal prompt",
            kickoff=False,
            force=False,
            require_commander=False,
            sender_whoami=other,
        )
        validate_send_provenance(
            prompt="[Commander → w2] override",
            kickoff=False,
            force=True,
            require_commander=False,
            sender_whoami=other,
        )
        with self.assertRaises(CliError) as imp:
            validate_send_provenance(
                prompt="[Commander → w2] relay",
                kickoff=False,
                force=False,
                require_commander=False,
                sender_whoami=other,
            )
        self.assertEqual(imp.exception.code, "COMMANDER_IMPERSONATION_BLOCKED")

        spaces = parse_snapshot(load_fixture(), self_workspace_id="w1", path_exists=lambda _p: True)
        w2 = next(s for s in spaces if s.workspace_id == "w2")
        entry = build_send_audit_entry(
            space=w2,
            prompt="hello",
            sender_whoami=other,
            kickoff=False,
            force=False,
            auto_action=None,
            outcome="sent",
            now=1000.0,
        )
        self.assertEqual(entry["target_workspace_id"], "w2")
        self.assertEqual(entry["sender_pane_id"], "w3:p1")
        self.assertEqual(entry["active_commander_pane_id"], "w1:p1")
        self.assertEqual(entry["outcome"], "sent")


if __name__ == "__main__":
    unittest.main()
