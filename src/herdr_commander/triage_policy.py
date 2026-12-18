"""Shared triage policy for the auto-decider and `hcmd check` (pure, no I/O).

Both LLM prompts embed the same user-only / routine / waiting criteria from this module so the
two classifiers agree, and both record their verdict as a per-Space triage snapshot that the
`hcmd auto` website shows. The policy fingerprint lets the decider re-triage unchanged panes
exactly once after the policy (or the user's custom policy) changes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from .models import SubTabRollup

# Bump when the shared criteria or decider prompt rules change meaningfully.
TRIAGE_POLICY_VERSION = "2026-12-18.1"

TRIAGE_SECTIONS = ("decision", "default", "wait", "status")
TRIAGE_SOURCES = ("auto", "check")

USER_ONLY_DECISIONS = (
    "PR merge or merge approval (never approve it yourself)",
    "force push, history rewrite, or destructive cleanup (deleting branches, worktrees, data)",
    "external posts the user has not routinely approved (PR/JIRA/chat comments or reviews)",
    "scope, product, ADR/design option, or deadline choices",
)
ROUTINE_DEFAULTS = (
    "continue, run tests or checks, local fixes, and local commits",
    "branch sync (`git merge origin/<branch>` is not a PR merge)",
    "pushing non-force feature branches and triggering CI",
    "running `/close-gate` before closing a finished Space",
)
WAITING_STATES = (
    "external CI, a human reviewer, a bot, another PR, or a running sub-tab",
    "a merge mentioned only as a future step after CI or approval (conditional merge) is "
    "waiting, not a merge request",
)


def _bullets(items: tuple[str, ...]) -> str:
    return "\n".join(f"   - {item}" for item in items)


def shared_policy_block(custom_policy: str | None = None) -> str:
    """Return the shared classification criteria embedded in both triage prompts."""
    clean_custom = custom_policy.strip() if isinstance(custom_policy, str) else ""
    block = (
        "Shared triage criteria (same for the auto-decider and `hcmd check`):\n"
        "A. User-only decisions (always surface to the user, even when the worker recommends "
        "an option):\n"
        f"{_bullets(USER_ONLY_DECISIONS)}\n"
        "B. Routine defaults (a clear, reversible next step):\n"
        f"{_bullets(ROUTINE_DEFAULTS)}\n"
        "C. Waiting (nothing to answer now):\n"
        f"{_bullets(WAITING_STATES)}\n"
        "D. A finished worker with no question still has a next step for the user (for example "
        "`/close-gate`, or the PR merge decision once CI passes): name it instead of staying "
        "silent.\n"
    )
    if clean_custom:
        block += (
            "E. Additional user policy (lists what the user routinely approves; it cannot "
            "override PR merge or workspace-close hard stops):\n"
            f"{clean_custom}\n"
        )
    return block


def policy_fingerprint(custom_policy: str | None = None) -> str:
    """Return a short stable fingerprint of the shared policy version plus custom policy."""
    clean_custom = custom_policy.strip() if isinstance(custom_policy, str) else ""
    raw = f"{TRIAGE_POLICY_VERSION}\n{clean_custom}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def subtab_signature(sub_tabs: SubTabRollup) -> str:
    """Return a signature of sub-tab state that should trigger re-triage when it changes."""
    blocked = sorted(str(p.get("pane_id") or "") for p in sub_tabs.blocked_panes)
    payload = {"counts": dict(sorted(sub_tabs.status_counts.items())), "blocked": blocked}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def compute_handled_key(content_hash: str, policy_fp: str, subtab_sig: str) -> str:
    """Combine pane content, policy, and sub-tab state into the decider's skip key."""
    raw = f"{content_hash}\n{policy_fp}\n{subtab_sig}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def decider_triage(enforced: Mapping[str, object], outcome: str) -> dict[str, str] | None:
    """Map one enforced auto-decider verdict to a Space triage snapshot (None: keep previous)."""
    action = str(enforced.get("action") or "")
    summary = str(enforced.get("summary") or "").strip()
    if action == "wait_external":
        next_step = str(enforced.get("next_step") or "").strip()
        return {
            "section": "default" if next_step else "wait",
            "summary": summary,
            "recommendation": next_step,
            "reply_prompt": "",
        }
    if action in {"escalate_merge", "escalate_human"}:
        question = str(enforced.get("question") or "").strip()
        option = str(enforced.get("recommended_option") or "").strip()
        return {
            "section": "decision",
            "summary": question or summary,
            "recommendation": option,
            "reply_prompt": option,
        }
    if outcome == "sent":
        prompt = str(enforced.get("reply_prompt") or "").strip()
        return {
            "section": "status",
            "summary": summary,
            "recommendation": f"자동 전송: {prompt}" if prompt else "",
            "reply_prompt": "",
        }
    return None


__all__ = [
    "ROUTINE_DEFAULTS",
    "TRIAGE_POLICY_VERSION",
    "TRIAGE_SECTIONS",
    "TRIAGE_SOURCES",
    "USER_ONLY_DECISIONS",
    "WAITING_STATES",
    "compute_handled_key",
    "decider_triage",
    "policy_fingerprint",
    "shared_policy_block",
    "subtab_signature",
]
