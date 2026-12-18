from __future__ import annotations

import unittest

from herdr_commander.check_brief import build_check_prompt, plan_check_triage
from herdr_commander.models import CheckBriefItem, SubTabRollup
from herdr_commander.triage_policy import (
    compute_handled_key,
    decider_triage,
    policy_fingerprint,
    shared_policy_block,
    subtab_signature,
)


def _rollup(counts: dict[str, int], blocked: tuple[str, ...] = ()) -> SubTabRollup:
    return SubTabRollup(
        extra_tab_count=1,
        extra_pane_count=0,
        status_counts=counts,
        any_blocked=bool(blocked),
        any_working=False,
        blocked_panes=tuple({"pane_id": p} for p in blocked),
    )


class TriagePolicyTests(unittest.TestCase):
    def test_both_prompts_share_policy_and_custom_policy(self) -> None:
        block = shared_policy_block("PR 본문 갱신은 일상 승인")
        self.assertIn("scope, product, ADR/design option, or deadline choices", block)
        self.assertIn("conditional merge", block)
        self.assertIn("PR 본문 갱신은 일상 승인", block)
        check_prompt = build_check_prompt({"targets": []}, custom_policy="PR 본문 갱신은 일상 승인")
        self.assertIn(block, check_prompt)

    def test_fingerprint_and_handled_key_change_with_policy_and_subtabs(self) -> None:
        self.assertEqual(policy_fingerprint(None), policy_fingerprint("  "))
        self.assertNotEqual(policy_fingerprint(None), policy_fingerprint("x"))
        idle = subtab_signature(_rollup({"idle": 1}))
        self.assertEqual(idle, subtab_signature(_rollup({"idle": 1})))
        blocked = subtab_signature(_rollup({"blocked": 1}, ("w1:p2",)))
        base = compute_handled_key("abc", "fp", idle)
        self.assertNotEqual(base, compute_handled_key("abc", "fp2", idle))
        self.assertNotEqual(base, compute_handled_key("abc", "fp", blocked))

    def test_decider_triage_mapping(self) -> None:
        wait = decider_triage({"action": "wait_external", "summary": "CI 대기"}, "wait_external")
        self.assertEqual(wait["section"], "wait")
        nxt = decider_triage(
            {"action": "wait_external", "summary": "CI 대기", "next_step": "CI 후 머지 결정"},
            "wait_external",
        )
        self.assertEqual((nxt["section"], nxt["recommendation"]), ("default", "CI 후 머지 결정"))
        esc = decider_triage(
            {"action": "escalate_merge", "summary": "s", "question": "머지할까요?"}, "escalated"
        )
        self.assertEqual((esc["section"], esc["summary"]), ("decision", "머지할까요?"))
        sent = decider_triage(
            {"action": "accept_recommended", "summary": "s", "reply_prompt": "진행"}, "sent"
        )
        self.assertEqual((sent["section"], sent["recommendation"]), ("status", "자동 전송: 진행"))
        self.assertIsNone(decider_triage({"action": "accept_recommended"}, "send_error"))

    def test_plan_check_triage_keeps_most_urgent_item_per_space(self) -> None:
        items = (
            CheckBriefItem(
                "decision",
                2,
                "w1",
                "a",
                "질문",
                tab_label="2 review",
                blocked=True,
                reply_prompt="1",
            ),
            CheckBriefItem("status", 1, "w1", "a", "진행 중"),
            CheckBriefItem("decision", 0, "w2", "b", "auto", source="auto_decision"),
            CheckBriefItem("default", 3, "w3", "c", "CI 대기", reply_prompt="계속"),
        )
        entries = plan_check_triage(items)
        self.assertEqual([e.workspace_id for e in entries], ["w1", "w3"])
        self.assertEqual(entries[0].summary, "[2 review] 질문")
        self.assertEqual(entries[0].reply_prompt, "")
        self.assertEqual(entries[1].reply_prompt, "계속")


if __name__ == "__main__":
    unittest.main()
