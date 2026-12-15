from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path

from herdr_commander.check_brief import (
    CHECK_BRIEF_JSON_SCHEMA,
    CHECK_ENRICH_LINES,
    assemble_check_items,
    build_check_input,
    build_check_prompt,
    count_active_idle,
    execute_check_enrichment,
    filter_live_auto_decisions,
    parse_check_response,
    plan_check_enrichment,
    should_skip_llm,
)
from herdr_commander.config import (
    CommanderConfig,
    load_commander_config,
    parse_commander_config_text,
    resolve_check_selection,
)
from herdr_commander.formatters import OutputMode, format_check, render_check_brief
from herdr_commander.models import CheckBriefItem, CheckResult, CliError, DecisionRecord
from herdr_commander.orchestrate import build_jump_targets_from_digest, execute_digest_with_cursor
from herdr_commander.snapshot import filter_spaces, parse_snapshot

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "snapshot_sample.json"
WEB = "https://herdr.example"


def _spaces():
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    spaces = parse_snapshot(raw, self_workspace_id="w4", path_exists=lambda p: "w3" not in p)
    return filter_spaces(spaces, workers_only=True, sort="attention")


def _reader(texts: dict[str, str] | None = None, calls: list | None = None):
    def read_pane(pane_id: str, *, has_agent: bool, source: str = "x", lines: int = 40):
        if calls is not None:
            calls.append((pane_id, lines))
        return {"text": (texts or {}).get(pane_id, f"tail of {pane_id}")}

    return read_pane


def _digest(*, max_peek_chars: int | None = None, texts: dict[str, str] | None = None):
    spaces = _spaces()
    result, cursor, _warn = execute_digest_with_cursor(
        spaces,
        read_pane=_reader(texts),
        since_last=True,
        compact=True,
        peek_lines=20,
        max_peek_chars=max_peek_chars,
        web_ui_base_url=WEB,
    )
    targets = build_jump_targets_from_digest(result, spaces, web_ui_base_url=WEB)
    return spaces, result, cursor, targets


def _decision(ws: str | None, *, status: str = "open", did: int = 1) -> DecisionRecord:
    return DecisionRecord(
        id=did,
        dedupe_key=None,
        binding_key=None,
        workspace_id=ws,
        label=f"label-{ws}",
        cwd=None,
        pr_number="1234",
        category="decision",
        summary="PR 머지 여부",
        recommendation="리뷰 후 머지",
        detail=None,
        status=status,
        resolution_note=None,
        created_at=1.0,
        updated_at=1.0,
    )


class PreFilterTests(unittest.TestCase):
    def test_count_active_idle(self) -> None:
        self.assertEqual(count_active_idle({"working": 2, "blocked": 1, "idle": 4}, 9), (3, 6))
        self.assertEqual(count_active_idle({}, 0), (0, 0))

    def test_skip_only_when_unchanged_and_nothing_blocked(self) -> None:
        _spaces_, result, _c, _t = _digest()
        self.assertTrue(result.changed)
        self.assertFalse(should_skip_llm(result))
        quiet = replace(result, changed=False, entries=(), still_blocked=())
        self.assertTrue(should_skip_llm(quiet))
        still = replace(quiet, still_blocked=({"workspace_id": "w1", "label": "x"},))
        self.assertFalse(should_skip_llm(still))
        self.assertFalse(should_skip_llm(quiet, (_decision("w1"),)))

    def test_auto_decisions_filtered_to_live_open(self) -> None:
        decisions = [
            _decision("w1", did=1),
            _decision("w-closed", did=2),
            _decision(None, did=3),
            _decision("w2", status="resolved", did=4),
        ]
        kept = filter_live_auto_decisions(decisions, {"w1", "w2"})
        self.assertEqual([d.id for d in kept], [1])


class EnrichmentTests(unittest.TestCase):
    def test_plan_selects_blocked_subtab_and_truncated(self) -> None:
        _s, result, _c, targets = _digest()
        reqs = plan_check_enrichment(result, targets)
        self.assertEqual([r.pane_id for r in reqs], ["w1:p4"])
        self.assertEqual(reqs[0].agent_status, "blocked")

        long_text = "\n".join(f"line {i} " + "x" * 60 for i in range(80))
        _s, result2, _c, targets2 = _digest(max_peek_chars=200, texts={"w1:p1": long_text})
        reqs2 = plan_check_enrichment(result2, targets2)
        self.assertEqual({r.pane_id for r in reqs2}, {"w1:p1", "w1:p4"})

    def test_execute_reads_60_lines_and_reports_failures(self) -> None:
        _s, result, _c, targets = _digest()
        reqs = plan_check_enrichment(result, targets)
        calls: list = []
        texts, warnings = execute_check_enrichment(
            reqs, read_pane=_reader({"w1:p4": "Approve? 1. yes 2. no"}, calls)
        )
        self.assertEqual(calls, [("w1:p4", CHECK_ENRICH_LINES)])
        self.assertEqual(texts, {"w1:p4": "Approve? 1. yes 2. no"})
        self.assertEqual(warnings, [])

        def broken(pane_id: str, **_kw):
            raise CliError("HERDR_READ_FAILED", "boom", "retry")

        texts2, warnings2 = execute_check_enrichment(reqs, read_pane=broken)
        self.assertEqual(texts2, {})
        self.assertIn("deep peek failed: boom", warnings2[0])

    def test_input_uses_deep_peek_and_has_no_urls(self) -> None:
        _s, result, _c, targets = _digest()
        payload = build_check_input(
            result, targets, enriched={"w1:p4": "DEEP"}, auto_decisions=(_decision("w1"),)
        )
        rows = {row["index"]: row for row in payload["targets"]}
        self.assertEqual([t.index for t in targets], sorted(rows))
        sub = next(row for row in rows.values() if row.get("sub_tab"))
        self.assertEqual(sub["peek"], "DEEP")
        self.assertEqual(sub["workspace_id"], "w1")
        self.assertEqual(payload["auto_decisions"][0]["pr_number"], "1234")
        self.assertNotIn(WEB, json.dumps(payload))
        prompt = build_check_prompt(payload)
        self.assertIn("Do NOT call any tools", prompt)
        self.assertIn('"DEEP"', prompt)


class ResponseTests(unittest.TestCase):
    BODY = {"items": [], "overview": "ok"}

    def test_parse_envelopes(self) -> None:
        body, usage = parse_check_response(
            {"structured_output": self.BODY, "usage": {"input_tokens": 5}}, launcher_name="claude"
        )
        self.assertEqual(body["overview"], "ok")
        self.assertEqual(usage, {"input_tokens": 5})
        body2, _ = parse_check_response(self.BODY, launcher_name="codex")
        self.assertEqual(body2["overview"], "ok")
        text = "done\n```json\n" + json.dumps(self.BODY) + "\n```"
        body3, _ = parse_check_response({"response": text}, launcher_name="ay")
        self.assertEqual(body3["overview"], "ok")

    def test_parse_errors(self) -> None:
        with self.assertRaises(CliError) as ctx:
            parse_check_response({"is_error": True, "result": "quota"}, launcher_name="claude")
        self.assertEqual(ctx.exception.code, "CHECK_LLM_FAILED")
        self.assertTrue(ctx.exception.transient)
        with self.assertRaises(CliError) as ctx2:
            parse_check_response({"result": "no json"}, launcher_name="claude")
        self.assertEqual(ctx2.exception.code, "CHECK_LLM_INVALID_JSON")

    def test_schema_requires_all_item_fields(self) -> None:
        item = CHECK_BRIEF_JSON_SCHEMA["properties"]["items"]["items"]
        self.assertEqual(set(item["required"]), set(item["properties"]))


class AssembleTests(unittest.TestCase):
    def test_links_numbers_and_fallback_coverage(self) -> None:
        _s, _r, _c, targets = _digest()
        sub = next(t for t in targets if not t.is_primary)
        primary = next(t for t in targets if t.is_primary)
        body = {
            "items": [
                {
                    "index": sub.index,
                    "workspace_id": "w1",
                    "section": "decision",
                    "summary": "승인 필요",
                    "recommendation": "1번 승인",
                    "reply_prompt": "1",
                    "web_url": "https://evil.example",
                },
                {
                    "index": 99,
                    "workspace_id": "w-unknown",
                    "section": "status",
                    "summary": "hallucinated",
                    "recommendation": "",
                    "reply_prompt": "",
                },
            ],
            "overview": "전체 요약",
        }
        items, overview, warnings = assemble_check_items(body, targets)
        self.assertEqual(overview, "전체 요약")
        self.assertEqual(len(items), len(targets))
        first = items[0]
        self.assertEqual(
            (first.section, first.index, first.reply_prompt), ("decision", sub.index, "1")
        )
        self.assertTrue(first.blocked)
        self.assertIn(
            f"   - 선택: `1` (승인 메뉴 — `hcmd focus {sub.index}`에서 직접 응답)",
            render_check_brief(
                CheckResult(
                    status="brief",
                    llm_called=True,
                    active_count=0,
                    idle_count=0,
                    total_workspaces=0,
                    counts={},
                    cursor_scope="s",
                    cursor_action="committed",
                    items=items,
                )
            ),
        )
        self.assertEqual(first.web_url, sub.web_url)
        self.assertEqual(first.tab_label, sub.tab_label)
        missing = next(it for it in items if it.index == primary.index)
        self.assertEqual(missing.source, "fallback")
        self.assertIn("LLM 응답 누락", missing.summary)
        self.assertIn("w-unknown", warnings[0])

    def test_dry_run_fallback_and_auto_decisions(self) -> None:
        _s, _r, _c, targets = _digest()
        items, overview, _w = assemble_check_items(
            None,
            targets,
            auto_decisions=(_decision("w2", did=7),),
            space_links={"w2": ("demo-skills", f"{WEB}/w2")},
        )
        self.assertEqual(overview, "")
        decisions = [it for it in items if it.section == "decision"]
        self.assertEqual(decisions[0].source, "fallback")
        self.assertIn("--tab", decisions[0].recommendation)
        auto = decisions[-1]
        self.assertEqual((auto.index, auto.workspace_id, auto.source), (0, "w2", "auto_decision"))
        self.assertEqual(auto.web_url, f"{WEB}/w2")
        self.assertNotIn("LLM 응답 누락", decisions[0].summary)


def _mode(fmt: str) -> OutputMode:
    return OutputMode(fmt=fmt, color=False, is_tty_stdout=False, is_tty_stderr=False)


class FormatTests(unittest.TestCase):
    def _result(self) -> CheckResult:
        return CheckResult(
            status="brief",
            llm_called=True,
            active_count=2,
            idle_count=3,
            total_workspaces=5,
            counts={"working": 2, "idle": 3},
            cursor_scope="slot",
            cursor_action="committed",
            items=(
                CheckBriefItem(
                    section="decision",
                    index=2,
                    workspace_id="w2YZ",
                    label="api",
                    tab_label="review",
                    summary="PR 머지?",
                    recommendation="머지 보류",
                    reply_prompt="리뷰 먼저\n진행",
                    web_url="https://h/x",
                ),
                CheckBriefItem(
                    section="status", index=1, workspace_id="w1", label="docs", summary="완료"
                ),
            ),
            overview="순항",
            closed_workspaces=({"workspace_id": "w9", "label": "old"},),
        )

    def test_human_brief(self) -> None:
        text = render_check_brief(self._result())
        self.assertIn("### 1. 사용자 결정 필요", text)
        self.assertIn("2. [api / review](<https://h/x>) (w2YZ) PR 머지? -> 추천: 머지 보류", text)
        self.assertIn("   - 회신: `리뷰 먼저 진행`", text)
        self.assertIn("### 2. 자동 처리 / 기본값\n- 없음", text)
        self.assertIn("1. [docs] (w1) 완료", text)
        self.assertIn("- 닫힘: w9 (old)", text)
        self.assertIn("- 활성 2개, 유휴 3개 — 순항", text)
        self.assertEqual(format_check(self._result(), _mode("human")), text)

    def test_no_change_plain_and_json(self) -> None:
        quiet = replace(self._result(), status="no_change", items=(), llm_called=False)
        self.assertEqual(format_check(quiet, _mode("human")), "변경 없음 — 활성 2개, 유휴 3개")
        self.assertEqual(format_check(quiet, _mode("plain")), "no_change\t-\t-\t2\t3")
        rows = format_check(self._result(), _mode("plain")).splitlines()
        self.assertEqual(rows[0].split("\t")[:4], ["decision", "2", "w2YZ", "api / review"])
        data = json.loads(format_check(self._result(), _mode("json"), warnings=["w"]))["data"]
        self.assertEqual(data["decisions"][0]["workspace_id"], "w2YZ")
        self.assertEqual(data["status_items"][0]["index"], 1)
        self.assertEqual(data["cursor"], {"scope": "slot", "action": "committed"})
        self.assertIn("### 1. 사용자 결정 필요", data["brief"])
        self.assertEqual(data["warnings"], ["w"])


class CheckSelectionTests(unittest.TestCase):
    def test_precedence_and_decider_fallback(self) -> None:
        cfg = parse_commander_config_text(
            '[llm]\ndecider_launcher = "codex"\ndecider_model = "gpt-x"\n'
            "decider_timeout_seconds = 50\n",
            config_path="c.toml",
        )
        spec, model, effort, timeout, source = resolve_check_selection(cfg, env={})
        self.assertEqual(
            (spec.name, model, effort, timeout, source), ("codex", "gpt-x", None, 50, "config")
        )

        cfg2 = parse_commander_config_text(
            '[llm]\ndecider_launcher = "codex"\ndecider_model = "gpt-x"\n'
            'check_launcher = "claude"\ncheck_model = "haiku"\ncheck_effort = "low"\n'
            "check_timeout_seconds = 30\n",
            config_path="c.toml",
        )
        spec2, model2, effort2, timeout2, _ = resolve_check_selection(cfg2, env={})
        self.assertEqual((spec2.name, model2, effort2, timeout2), ("claude", "haiku", "low", 30))

        spec3, model3, _e, timeout3, source3 = resolve_check_selection(
            cfg2,
            cli_launcher="ay",
            cli_model="m",
            cli_timeout=9,
            env={"HCMD_CHECK_LAUNCHER": "codex"},
        )
        self.assertEqual((spec3.name, model3, timeout3, source3), ("ay", "m", 9, "cli"))
        spec4, model4, *_ = resolve_check_selection(
            cfg2, env={"HCMD_CHECK_LAUNCHER": "codex", "HCMD_CHECK_MODEL": "o"}
        )
        self.assertEqual((spec4.name, model4), ("codex", "o"))

    def test_auto_probe_and_invalid_values(self) -> None:
        cfg = load_commander_config({}, config_path=Path("/nonexistent/hcmd.toml"))
        self.assertIsInstance(cfg, CommanderConfig)
        spec, *_rest, source = resolve_check_selection(
            cfg, env={}, executable_resolver=lambda exe: exe if exe == "agy" else None
        )
        self.assertEqual((spec.name, source), ("agy", "auto"))
        with self.assertRaises(CliError):
            resolve_check_selection(cfg, cli_launcher="nope", env={})
        for bad in ('check_launcher = "nope"', 'check_effort = "max"', "check_timeout_seconds = 0"):
            with self.assertRaises(CliError):
                parse_commander_config_text(f"[llm]\n{bad}\n", config_path="c.toml")


if __name__ == "__main__":
    unittest.main()
