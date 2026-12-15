from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from herdr_commander.herdr_client import (
    read_agent_transcript_lines,
    read_jsonl_tail_lines,
    resolve_agy_transcript_paths,
    resolve_claude_transcript_path,
)
from herdr_commander.models import CliError, PrimaryPane, SpaceSnapshot, SubTabRollup
from herdr_commander.orchestrate import (
    execute_digest_with_cursor,
    read_pane_with_fallback,
    scroll_pane_to_bottom,
)
from herdr_commander.snapshot import (
    detect_agy_scroll_indicator,
    detect_claude_scroll_indicator,
    extract_agy_transcript_tail,
    extract_claude_transcript_tail,
)


def _make_space(
    *,
    workspace_id: str = "w1",
    label: str = "demo",
    pane_id: str = "w1:p1",
    agent_kind: str = "agy",
    raw_status: str = "done",
    session_id: str | None = "sess-1",
    cwd: str = "/tmp/demo",
    revision: int = 10,
) -> SpaceSnapshot:
    pane = PrimaryPane(
        pane_id=pane_id,
        cwd=cwd,
        foreground_cwd=cwd,
        cwd_exists=True,
        agent_kind=agent_kind,
        agent_name=None,
        raw_status=raw_status,
        effective_status=raw_status,
        interactive_ready=True,
        session_id=session_id,
        revision=revision,
    )
    return SpaceSnapshot(
        workspace_id=workspace_id,
        label=label,
        number=1,
        focused=False,
        is_self=False,
        deleted_hint=False,
        primary_tab_id=f"{workspace_id}:t1",
        primary_tab_label="Tab 1",
        primary_pane=pane,
        sub_tabs=SubTabRollup(0, 0, {}, False, False, ()),
        attention=raw_status,
        tabs=(),
    )


class ScrollIndicatorDetectionTests(unittest.TestCase):
    def test_detect_agy_scroll_indicator_above_prompt_box_only(self) -> None:
        scrolled = (
            "Old prose talking about ↓ 54 lines · 2 turns earlier\n"
            "Some middle output line\n"
            "                                        ↓ 39 lines · 1 turn\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
            "Orchestrator (Neon) │ ctx 60%\n"
        )
        self.assertEqual(detect_agy_scroll_indicator(scrolled), "↓ 39 lines · 1 turn")

        prose_far_above = (
            "Earlier report mentioned ↓ 54 lines · 2 turns in text.\n"
            "line a\nline b\nline c\nline d\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
        )
        self.assertIsNone(detect_agy_scroll_indicator(prose_far_above))

    def test_detect_claude_scroll_indicator_ignores_normal_footer(self) -> None:
        normal_claude = (
            "● Done building target.\n"
            "────────────────────────────────────────\n"
            "❯ \n"
            "────────────────────────────────────────\n"
            "  Opus 5.5 │ ~/gh/cb │ ctx 31%\n"
            "  ⏵⏵ auto mode on · 1 shell · ↓ to manage\n"
        )
        self.assertIsNone(detect_claude_scroll_indicator(normal_claude))

        scrolled_claude = (
            "● Earlier turn line\n"
            "  ↓ 18 lines\n"
            "────────────────────────────────────────\n"
            "❯ \n"
            "────────────────────────────────────────\n"
            "  ⏵⏵ auto mode on · 1 shell · ↓ to manage\n"
        )
        self.assertEqual(detect_claude_scroll_indicator(scrolled_claude), "↓ 18 lines")


class TranscriptExtractionAndReadersTests(unittest.TestCase):
    def test_extract_agy_transcript_handles_malformed_prefix_error_and_ask_question(self) -> None:
        lines = [
            '{"truncated_mid_line": ',
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "first"}),
            json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "old reply"}),
            json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "second"}),
            json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "content": "latest text"}),
            json.dumps(
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "content": "",
                    "tool_calls": [
                        {
                            "name": "ask_question",
                            "args": {
                                "questions": json.dumps(
                                    [{"question": "Proceed?", "options": ["Yes", "No"]}]
                                )
                            },
                        }
                    ],
                }
            ),
        ]
        out = extract_agy_transcript_tail(lines, max_lines=20)
        assert out is not None
        self.assertIn("latest text", out)
        self.assertIn("[question] Proceed?", out)
        self.assertIn("1. Yes", out)

        err_lines = [
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "go"}),
            json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "ERROR",
                    "content": "",
                    "error": "response encountered a generation error",
                }
            ),
        ]
        err_out = extract_agy_transcript_tail(err_lines, max_lines=20)
        self.assertEqual(err_out, "[error] response encountered a generation error")

    def test_extract_claude_transcript_skips_tool_result_and_thinking_only_entries(self) -> None:
        lines = [
            '{"bad_json',
            json.dumps({"type": "user", "message": {"role": "user", "content": "Check tests"}}),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "thinking", "thinking": "hmm"}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "All tests passed."},
                            {
                                "type": "tool_use",
                                "name": "AskUserQuestion",
                                "input": {
                                    "questions": [
                                        {
                                            "question": "Merge now?",
                                            "options": [{"label": "Ship it"}],
                                        }
                                    ]
                                },
                            },
                        ],
                    },
                }
            ),
        ]
        out = extract_claude_transcript_tail(lines, max_lines=20)
        assert out is not None
        self.assertIn("All tests passed.", out)
        self.assertIn("[question] Merge now?", out)
        self.assertIn("1. Ship it", out)

    def test_readers_resolve_paths_handle_truncation_and_reject_traversal(self) -> None:
        self.assertIsNone(resolve_agy_transcript_paths("../escape"))
        self.assertIsNone(resolve_claude_transcript_path("bad/id"))

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            env = {"HOME": tmpdir}
            sid = "11111111-2222-3333-4444-555555555555"
            agy_paths = resolve_agy_transcript_paths(sid, env)
            assert agy_paths is not None
            compact_p, full_p = agy_paths
            compact_p.parent.mkdir(parents=True)
            compact_p.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "short\n<truncated 100 bytes>\ntail",
                        "truncated_fields": ["content"],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            full_p.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "content": "full complete answer"}) + "\n",
                encoding="utf-8",
            )
            lines = read_agent_transcript_lines("agy", sid, env=env)
            assert lines is not None
            self.assertEqual(extract_agy_transcript_tail(lines), "full complete answer")

            # Claude encoded-cwd hit + CLAUDE_CONFIG_DIR override + tail seek half-line drop
            cfg_dir = home / "custom-claude"
            cwd = "/home/user/my_repo"
            proj_dir = cfg_dir / "projects" / "-home-user-my-repo"
            proj_dir.mkdir(parents=True)
            cpath = proj_dir / f"{sid}.jsonl"
            filler = json.dumps({"type": "system", "note": "x" * 200})
            tail_row = json.dumps(
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                }
            )
            cpath.write_text("\n".join([filler] * 5 + [tail_row]) + "\n", encoding="utf-8")
            c_env = {"HOME": tmpdir, "CLAUDE_CONFIG_DIR": str(cfg_dir)}
            resolved = resolve_claude_transcript_path(sid, cwd=cwd, env=c_env)
            self.assertEqual(resolved, cpath)
            tail_lines = read_jsonl_tail_lines(cpath, max_bytes=300)
            assert tail_lines is not None
            self.assertEqual(extract_claude_transcript_tail(tail_lines), "done")


class FallbackOrchestrationTests(unittest.TestCase):
    def test_scrolled_agy_falls_back_preserves_blocked_dialog_and_respects_visible(self) -> None:
        scrolled_viewport = (
            "Old output\n"
            "Allow command `rm`?\n"
            "↑/↓ Navigate · tab Amend\n"
            "↓ 54 lines · 2 turns\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
        )
        transcript_lines = [
            json.dumps({"type": "USER_INPUT", "content": "run"}),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Latest hidden conclusion"}),
        ]

        def fake_read(
            pane_id: str, *, has_agent: bool, source: str = "recent-unwrapped", lines: int = 40
        ) -> dict[str, str]:
            return {"pane_id": pane_id, "text": scrolled_viewport}

        # 1. Blocked scrolled agy keeps viewport dialog below transcript tail.
        text, eff_src, hint, warn = read_pane_with_fallback(
            "w1:p1",
            read_pane=fake_read,
            has_agent=True,
            source="recent-unwrapped",
            lines=20,
            agent_kind="agy",
            agent_status="blocked",
            session_id="sess-1",
            read_transcript_lines=lambda *_args, **_kw: transcript_lines,
        )
        self.assertIsNone(warn)
        self.assertEqual(eff_src, "agy-transcript-fallback")
        self.assertEqual(hint, "↓ 54 lines · 2 turns")
        self.assertIn("Latest hidden conclusion", text)
        self.assertIn("--- [viewport dialog] ---", text)
        self.assertIn("Allow command `rm`?", text)

        # 2. `visible` and `detection` never fall back to transcript.
        for src in ("visible", "detection"):
            v_text, v_eff, v_hint, v_warn = read_pane_with_fallback(
                "w1:p1",
                read_pane=fake_read,
                has_agent=True,
                source=src,
                lines=20,
                agent_kind="agy",
                agent_status="done",
                session_id="sess-1",
                read_transcript_lines=lambda *_args, **_kw: transcript_lines,
            )
            self.assertEqual(v_text, scrolled_viewport)
            self.assertEqual(v_eff, src)
            self.assertIsNone(v_hint)
            self.assertIsNone(v_warn)

        # 3. Missing transcript falls back cleanly to viewport + warning.
        m_text, m_eff, m_hint, m_warn = read_pane_with_fallback(
            "w1:p1",
            read_pane=fake_read,
            has_agent=True,
            source="recent-unwrapped",
            lines=20,
            agent_kind="agy",
            agent_status="done",
            session_id="sess-1",
            read_transcript_lines=lambda *_args, **_kw: None,
        )
        self.assertEqual(m_text, scrolled_viewport)
        self.assertEqual(m_eff, "recent-unwrapped")
        self.assertEqual(m_hint, "↓ 54 lines · 2 turns")
        assert m_warn is not None
        self.assertIn("transcript unavailable", m_warn)

    def test_claude_socket_timeout_and_explicit_transcript_modes(self) -> None:
        claude_lines = [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Recovered from timeout"}],
                    },
                }
            )
        ]

        def timeout_read(
            pane_id: str, *, has_agent: bool, source: str = "recent-unwrapped", lines: int = 40
        ) -> dict[str, str]:
            raise CliError("HERDR_SOCKET_TIMEOUT", "Timed out", "Retry", transient=True)

        text, eff_src, hint, warn = read_pane_with_fallback(
            "w2:p1",
            read_pane=timeout_read,
            has_agent=True,
            source="recent-unwrapped",
            lines=20,
            agent_kind="claude",
            agent_status="done",
            session_id="sess-2",
            read_transcript_lines=lambda *_args, **_kw: claude_lines,
        )
        self.assertEqual(text, "Recovered from timeout")
        self.assertEqual(eff_src, "claude-transcript-timeout-fallback")
        self.assertIsNone(hint)
        self.assertIsNone(warn)

        with self.assertRaises(CliError) as ctx:
            read_pane_with_fallback(
                "w2:p1",
                read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "viewport"},
                has_agent=True,
                source="transcript",
                lines=20,
                agent_kind="claude",
                session_id="sess-2",
                read_transcript_lines=lambda *_args, **_kw: None,
                strict_transcript=True,
            )
        self.assertEqual(ctx.exception.code, "TRANSCRIPT_UNAVAILABLE")

        d_text, d_eff, _d_hint, d_warn = read_pane_with_fallback(
            "w2:p1",
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": "viewport"},
            has_agent=True,
            source="transcript",
            lines=20,
            agent_kind="claude",
            session_id="sess-2",
            read_transcript_lines=lambda *_args, **_kw: None,
            strict_transcript=False,
        )
        self.assertEqual(d_text, "viewport")
        self.assertEqual(d_eff, "recent-unwrapped")
        assert d_warn is not None

    def test_digest_since_last_updates_hash_from_transcript_when_scrolled(self) -> None:
        scrolled_viewport = (
            "Static viewport header\n"
            "↓ 20 lines · 1 turn\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
        )
        turn1 = [json.dumps({"type": "PLANNER_RESPONSE", "content": "Turn 1 complete"})]
        turn2 = [json.dumps({"type": "PLANNER_RESPONSE", "content": "Turn 2 complete"})]

        s1 = _make_space(revision=10)
        res1, cursor1, warns1 = execute_digest_with_cursor(
            [s1],
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": scrolled_viewport},
            since_last=True,
            read_transcript_lines=lambda *_args, **_kw: turn1,
        )
        self.assertEqual(warns1, [])
        self.assertEqual(res1.entries[0].peeks[0].text, "Turn 1 complete")
        self.assertEqual(res1.entries[0].peeks[0].effective_source, "agy-transcript-fallback")
        self.assertEqual(res1.entries[0].peeks[0].scrolled_hint, "↓ 20 lines · 1 turn")

        s2 = _make_space(revision=11)
        res2, _cursor2, _warns2 = execute_digest_with_cursor(
            [s2],
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": scrolled_viewport},
            since_last=True,
            prev_cursor=cursor1,
            read_transcript_lines=lambda *_args, **_kw: turn2,
        )
        self.assertTrue(res2.changed)
        self.assertEqual(res2.entries[0].change_reason, "output_updated")
        self.assertEqual(res2.entries[0].peeks[0].text, "Turn 2 complete")


class ScrollPaneToBottomTests(unittest.TestCase):
    def test_scroll_bottom_uses_ctrl_end_and_pagedown_fallback_and_guards_blocked(self) -> None:
        scrolled_view = (
            "Old output\n"
            "↓ 25 lines · 1 turn\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
        )
        bottom_view = (
            "Latest output\n"
            "────────────────────────────────────────\n"
            "> \n"
            "────────────────────────────────────────\n"
        )

        # 1. ctrl+end clears scroll indicator on first try.
        sent_keys: list[tuple[str, list[str]]] = []
        host_scrolled: list[str] = []
        reads = [scrolled_view, bottom_view]

        def fake_read_1(
            pane_id: str, *, has_agent: bool, source: str = "recent-unwrapped", lines: int = 40
        ) -> dict[str, str]:
            return {"pane_id": pane_id, "text": reads.pop(0)}

        did, method, warn = scroll_pane_to_bottom(
            "w1:p1",
            read_pane=fake_read_1,
            has_agent=True,
            agent_kind="agy",
            agent_status="done",
            send_keys=lambda pid, keys: sent_keys.append((pid, list(keys))) or {},
            scroll_host_bottom=lambda pid: host_scrolled.append(pid) or {},
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(did)
        self.assertEqual(method, "ctrl+end")
        self.assertIsNone(warn)
        self.assertEqual(host_scrolled, ["w1:p1"])
        self.assertEqual(sent_keys, [("w1:p1", ["ctrl+end"])])

        # 2. If ctrl+end raises CliError, falls back to pagedown bursts until bottom reached.
        sent_keys_2: list[list[str]] = []
        reads_2 = [scrolled_view, scrolled_view, bottom_view]

        def fake_send_2(pane_id: str, keys: list[str]) -> dict[str, str]:
            sent_keys_2.append(list(keys))
            if keys == ["ctrl+end"]:
                raise CliError("AGENT_SEND_KEYS_FAILED", "unsupported ctrl+end", "Use pagedown")
            return {}

        did2, method2, warn2 = scroll_pane_to_bottom(
            "w1:p1",
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": reads_2.pop(0)},
            has_agent=True,
            agent_kind="agy",
            agent_status="idle",
            send_keys=fake_send_2,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(did2)
        self.assertEqual(method2, "pagedown")
        self.assertIsNone(warn2)
        self.assertEqual(
            sent_keys_2,
            [
                ["ctrl+end"],
                ["pagedown", "pagedown", "pagedown"],
                ["pagedown", "pagedown", "pagedown"],
            ],
        )

        # 3. Blocked panes skip key injection, and un-scrolled panes send zero keys.
        sent_keys_3: list[list[str]] = []
        did3, method3, warn3 = scroll_pane_to_bottom(
            "w1:p1",
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": scrolled_view},
            has_agent=True,
            agent_kind="agy",
            agent_status="blocked",
            send_keys=lambda _pid, keys: sent_keys_3.append(list(keys)) or {},
        )
        self.assertFalse(did3)
        self.assertIsNone(method3)
        assert warn3 is not None
        self.assertEqual(sent_keys_3, [])

        did4, method4, warn4 = scroll_pane_to_bottom(
            "w1:p1",
            read_pane=lambda pid, **_kw: {"pane_id": pid, "text": bottom_view},
            has_agent=True,
            agent_kind="claude",
            agent_status="done",
            send_keys=lambda _pid, keys: sent_keys_3.append(list(keys)) or {},
        )
        self.assertFalse(did4)
        self.assertIsNone(method4)
        self.assertIsNone(warn4)
        self.assertEqual(sent_keys_3, [])


if __name__ == "__main__":
    unittest.main()
