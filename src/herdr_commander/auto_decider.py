"""Stateless 1-shot 10-minute auto-decider with deterministic hard-stop enforcement."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .auto_store import AutoStore, binding_key_for_space, extract_pr_hint, is_commander_self_space
from .config import load_commander_config, resolve_decider_selection
from .herdr_client import (
    HerdrSocketClient,
    agent_prompt,
    agent_send_keys,
    invoke_llm_decider,
    notify_hermes,
    workspace_close,
)
from .models import (
    DEFAULT_AUTO_DECIDE_MODEL,
    VALID_DECIDER_ACTIONS,
    AutoDecideResult,
    AutoModeConfig,
    CliError,
    DecideActionRecord,
    DecideSkipRecord,
    SpaceBindingRecord,
    SpaceSnapshot,
)
from .orchestrate import (
    PromptAgentFn,
    SendKeysFn,
    apply_auto_record,
    compact_peek_text,
    evaluate_auto_budget,
    execute_send,
)
from .snapshot import (
    classify_agy_detection,
    classify_claude_detection,
    has_non_empty_prompt_buffer,
    parse_snapshot,
    resolve_target,
    strip_ansi,
    verify_agent_busy,
    verify_subtabs_agent_busy,
)

DECIDER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": list(VALID_DECIDER_ACTIONS),
                    },
                    "summary": {"type": "string"},
                    "reason": {"type": "string"},
                    "reply_prompt": {"type": "string"},
                    "question": {"type": "string"},
                    "recommended_option": {"type": "string"},
                    "close_gate_verified": {"type": "boolean"},
                },
                "required": ["workspace_id", "action", "summary", "reason"],
            },
        }
    },
    "required": ["decisions"],
}

_STATUSLINE_RE = re.compile(
    r"│.*(?:\bctx\b|(?:gemini-)?5h\s+\d+%|\b7d\s+\d+%|\bLow allowance\b)",
    re.IGNORECASE,
)
_BOX_RULE_RE = re.compile(r"^\s*[─━═-]{3,}\s*$")
_EMPTY_PROMPT_RE = re.compile(r"^\s*[>❯]\s*$")
_CLAUDE_FOOTER_CTRL_RE = re.compile(r"^\s*(?:⏵⏵|▶▶|⏸|⏵|▶)\s+")
_CLAUDE_FOOTER_REPEAT_RE = re.compile(r"^\s{1,4}❯\s+\S+")

_BENIGN_BRANCH_MERGE_RE = re.compile(
    r"(?:"
    r"git\s+merge\s+(?:origin/\S+|develop\b)"
    r"|merge\s+origin/develop\b"
    r"|origin/develop\s*(?:머지|merge)"
    r"|(?:(?:public|private)\s+)?(?:origin/)?develop(?:\s+브랜치)?(?:를|을)?(?:\s+직접)?\s*(?:merge|머지)(?:\s*커밋)?"
    r"|tc/pr-\d+[^\n.?!]*?\bdevelop\b(?:\s+브랜치)?(?:를|을)?[^\n.?!]*?(?:merge|머지)"
    r")",
    re.IGNORECASE,
)
_BENIGN_DOC_PATH_RE = re.compile(
    r"(?:[\w./-]*(?:pr-final-merge-handoff(?:\.md)?|"
    r"(?:skills/|references/|docs/)?cubrid-pr-merge/(?:SKILL\.md|[\w./-]+)|"
    r"skills/cubrid-pr-merge\b))",
    re.IGNORECASE,
)
_EXPLICIT_PR_MERGE_RE = re.compile(
    r"(?:\bgh\s+pr\s+merge\b|/?\bcubrid[- ]pr[- ]merge\b|\bpr\s+merge\b)",
    re.IGNORECASE,
)
_DIRECT_PR_MERGE_INTENT_RE = re.compile(
    r"(?:머지\s*(?:해|하|진행|승인|실행)|merge\s+(?:the\s+|this\s+)?pr\b|approve\s+(?:the\s+)?merge)",
    re.IGNORECASE,
)
_WORKER_ASKING_MERGE_RE = re.compile(
    r"(?:/cubrid-pr-merge|\bgh\s+pr\s+merge\b|"
    r"(?:pr\s*#?\d*\s*(?:를|을|도)?\s*)?머지\s*(?:할까요|진행할까요|해\s*드릴까요|하시겠습니까|실행해\s*주세요|실행하시면)|"
    r"\bmerge\s+(?:this\s+)?pr\s*#?\d*\s*\?)",
    re.IGNORECASE,
)
_WORKER_ASKING_MERGE_EXPLICIT_RE = re.compile(
    r"(?:/cubrid-pr-merge|\bgh\s+pr\s+merge\b|"
    r"\bpr\s*#\d+\s*(?:를|을|도)?\s*머지\s*(?:할까요|진행할까요|해\s*드릴까요|하시겠습니까|실행해\s*주세요|실행하시면)|"
    r"\bmerge\s+(?:this\s+)?pr\s*#?\d*\s*\?)",
    re.IGNORECASE,
)
_FUTURE_CONDITIONAL_RE = re.compile(
    r"(?:그\s*뒤|끝나면|완료되면|통과하면|이후에|실행하시면\s*됩니다)",
)
_GENERIC_AFFIRMATIVE_RE = re.compile(
    r"^\s*(?:네[,.\s]*|예[,.\s]*|응[,.\s]*)?"
    r"(?:진행해\s*주세요|진행하세요|진행|승인|확인|ok|yes|proceed|1\.?\s*(?:진행|확인)?)\s*[.!]?\s*$",
    re.IGNORECASE,
)
_OTHER_QUESTION_RE = re.compile(
    r"(?:\?|해\s*주세요|정해\s*주세요|알려\s*주세요|선택해\s*주세요|확인해\s*주세요|추천)",
)
_WORKSPACE_CLOSE_INTENT_RE = re.compile(
    r"(?:\bherdr\s+workspace\s+close\b|"
    r"\bclose\s+(?:the\s+|this\s+)?(?:herdr\s+)?(?:workspace|space)\b|"
    r"(?:워크스페이스|스페이스)(?:를|을)?\s*(?:닫|종료|정리))",
    re.IGNORECASE,
)

_CLOSE_GATE_MENTION_RE = re.compile(r"\bclose[- ]gate\b", re.IGNORECASE)
_CLOSE_GATE_FAIL_RE = re.compile(
    r"(?:\bHOLD\s*[:：]\s*[1-9]\d*\b|\b[1-9]\d*\s*HOLD\b|\bNOT\s+SAFE\s+TO\s+CLOSE\b|"
    r"\bverdict\s*[:=]\s*HOLD\b|\bclose[- ]gate\s*(?:실패|fail(?:ed)?|HOLD|보류))",
    re.IGNORECASE,
)
_CLOSE_GATE_PASS_RE = re.compile(
    r"(?:\bHOLD\s*(?:항목)?\s*(?:0건|없음|남지\s*않|0\b|zero|none)|"
    r"\b0\s*HOLD\b|"
    r"\bclose[- ]gate\s*(?:통과|pass(?:ed)?|clear|ok)\b|"
    r"\bverdict\s*[:=]\s*(?:PASS|SAFE|OK|CLEAR)\b|"
    r"\bSAFE\s+TO\s+CLOSE\b)",
    re.IGNORECASE,
)

_MAX_BATCH_FILES = 50


@dataclass(frozen=True)
class DecideCandidate:
    """Eligible idle/done/blocked workspace packaged for 1-shot decider triage."""

    workspace_id: str
    binding_key: str
    label: str
    pane_id: str
    cwd: str
    ticket: str | None
    pr_number: str | None
    tracker_id: int | None
    attention: str
    agent_kind: str
    revision: int
    content_hash: str
    pane_text: str
    detection_text: str

    def to_batch_dict(self) -> dict[str, Any]:
        snippet, truncated = compact_peek_text(self.pane_text, max_chars=2400)
        return {
            "workspace_id": self.workspace_id,
            "binding_key": self.binding_key,
            "label": self.label,
            "cwd": self.cwd,
            "ticket": self.ticket,
            "pr_number": self.pr_number,
            "tracker_id": self.tracker_id,
            "attention": self.attention,
            "agent_kind": self.agent_kind,
            "revision": self.revision,
            "content_hash": self.content_hash,
            "close_gate_verified_hint": has_verified_close_gate_pass(self.pane_text),
            "truncated": truncated,
            "recent_output": snippet,
        }


def normalize_pane_text_for_hash(text: str, *, max_lines: int = 40) -> str:
    """Normalize terminal pane text by stripping ANSI, rules, statuslines, and empty prompts."""
    stripped = strip_ansi(text)
    cleaned: list[str] = []
    for raw_line in stripped.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if _STATUSLINE_RE.search(line):
            continue
        if _BOX_RULE_RE.match(line):
            continue
        if _EMPTY_PROMPT_RE.match(line):
            continue
        if _CLAUDE_FOOTER_CTRL_RE.match(line):
            continue
        if _CLAUDE_FOOTER_REPEAT_RE.match(line):
            continue
        cleaned.append(line)
    if max_lines > 0:
        cleaned = cleaned[-max_lines:]
    return "\n".join(cleaned)


def compute_content_hash(text: str, *, max_lines: int = 40) -> str:
    """Compute SHA-256 hex digest of normalized trailing pane output."""
    normalized = normalize_pane_text_for_hash(text, max_lines=max_lines)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def has_verified_close_gate_pass(pane_text: str) -> bool:
    """Return True only when pane output shows an explicit `/close-gate` pass with zero HOLDs."""
    plain = strip_ansi(pane_text)
    if not _CLOSE_GATE_MENTION_RE.search(plain):
        return False
    if _CLOSE_GATE_FAIL_RE.search(plain):
        return False
    return bool(_CLOSE_GATE_PASS_RE.search(plain))


def _strip_benign_merges(text: str) -> str:
    return _BENIGN_BRANCH_MERGE_RE.sub(" ", text)


def _strip_benign_doc_paths(text: str) -> str:
    return _BENIGN_DOC_PATH_RE.sub(" ", text)


def _is_cubrid_workspace(candidate: DecideCandidate) -> bool:
    if candidate.ticket or candidate.pr_number:
        return True
    norm_cwd = candidate.cwd.replace("\\", "/")
    return "/gh/cb/" in norm_cwd or norm_cwd.endswith("/gh/cb")


def detect_pr_merge_intent(
    decision: Mapping[str, Any],
    candidate: DecideCandidate,
) -> str | None:
    """Return a non-empty reason if an autonomous action would trigger a CUBRID PR merge."""
    action = str(decision.get("action") or "")
    if action not in {"accept_recommended", "request_close_gate", "close_workspace"}:
        return None

    reply_prompt = str(decision.get("reply_prompt") or "")
    summary = str(decision.get("summary") or "")
    rec_opt = str(decision.get("recommended_option") or "")
    reason = str(decision.get("reason") or "")

    cleaned_prompt = _strip_benign_merges(reply_prompt)
    if _EXPLICIT_PR_MERGE_RE.search(cleaned_prompt):
        return "explicit PR merge token in reply_prompt"
    if _DIRECT_PR_MERGE_INTENT_RE.search(cleaned_prompt):
        return "direct PR merge instruction in reply_prompt"

    for field_name, value in (
        ("summary", summary),
        ("recommended_option", rec_opt),
        ("reason", reason),
    ):
        cleaned = _strip_benign_doc_paths(_strip_benign_merges(value))
        if _EXPLICIT_PR_MERGE_RE.search(cleaned):
            return f"explicit PR merge token in {field_name}"

    if action == "accept_recommended":
        tail_lines = [
            line.strip() for line in strip_ansi(candidate.pane_text).splitlines() if line.strip()
        ][-15:]
        worker_re = (
            _WORKER_ASKING_MERGE_RE
            if _is_cubrid_workspace(candidate)
            else _WORKER_ASKING_MERGE_EXPLICIT_RE
        )
        cleaned_lines = [_strip_benign_doc_paths(_strip_benign_merges(ln)) for ln in tail_lines]
        immediate_lines = [ln for ln in cleaned_lines if not _FUTURE_CONDITIONAL_RE.search(ln)]
        immediate_text = "\n".join(immediate_lines)
        if worker_re.search(immediate_text):
            return "worker asked about PR merge and LLM tried accept_recommended"

        full_tail_text = "\n".join(cleaned_lines)
        if worker_re.search(full_tail_text):
            has_other_question = any(_OTHER_QUESTION_RE.search(ln) for ln in immediate_lines)
            if not has_other_question and _GENERIC_AFFIRMATIVE_RE.match(reply_prompt):
                return "worker asked about PR merge and LLM tried accept_recommended"

    return None


def detect_workspace_close_intent(decision: Mapping[str, Any]) -> bool:
    """Return True when the LLM action/prompt intends to close the Herdr workspace."""
    combined = " ".join(
        str(decision.get(k) or "") for k in ("reply_prompt", "summary", "recommended_option")
    )
    return bool(_WORKSPACE_CLOSE_INTENT_RE.search(combined))


def enforce_hard_stops(
    decision: Mapping[str, Any],
    candidate: DecideCandidate,
) -> dict[str, Any]:
    """Deterministically enforce Hard Stop 1 (`cubrid pr merge`), Hard Stop 2 (`/close-gate`),
    and safety guards in pure Python after the LLM returns JSON."""
    raw_action = str(decision.get("action") or "").strip()
    summary = str(decision.get("summary") or "").strip() or f"{candidate.label} triage"
    reason = str(decision.get("reason") or "").strip() or "auto-decider triage"
    reply_prompt = str(decision.get("reply_prompt") or "").strip()
    question = str(decision.get("question") or "").strip()
    rec_opt = str(decision.get("recommended_option") or "").strip()
    close_gate_verified = has_verified_close_gate_pass(candidate.pane_text)
    enforced_override: str | None = None

    if raw_action not in VALID_DECIDER_ACTIONS:
        action = "escalate_human"
        reply_prompt = ""
        enforced_override = f"invalid_action:{raw_action or 'empty'}"
        if not question:
            question = f"{candidate.label}: 알 수 없는 결정({raw_action or 'empty'}) — 확인 필요"
    else:
        action = raw_action

    # Hard Stop 1: NEVER autonomously approve or run cubrid pr merge / gh pr merge.
    merge_reason = detect_pr_merge_intent(
        {
            "action": action,
            "reply_prompt": reply_prompt,
            "summary": summary,
            "recommended_option": rec_opt,
            "reason": reason,
        },
        candidate,
    )
    if merge_reason is not None:
        action = "escalate_merge"
        reply_prompt = ""
        enforced_override = "hard_stop_cubrid_pr_merge"
        reason = f"{reason} [blocked: {merge_reason}]"
        if not question:
            pr_label = f"PR #{candidate.pr_number}" if candidate.pr_number else candidate.label
            question = f"{pr_label} 머지를 진행할까요? (자동 머지 금지 정책으로 확인 필요)"

    # Hard Stop 2: NEVER close a workspace unless `/close-gate` explicitly passed with zero HOLDs.
    if action == "close_workspace" and not close_gate_verified:
        action = "request_close_gate"
        reply_prompt = "/close-gate"
        enforced_override = "hard_stop_close_gate_required"
        reason = f"{reason} [downgraded: /close-gate pass not verified]"
    elif action == "accept_recommended" and detect_workspace_close_intent(
        {
            "reply_prompt": reply_prompt,
            "summary": summary,
            "recommended_option": rec_opt,
        }
    ):
        if close_gate_verified:
            action = "close_workspace"
            reply_prompt = ""
            enforced_override = "normalized_verified_close_workspace"
        else:
            action = "request_close_gate"
            reply_prompt = "/close-gate"
            enforced_override = "hard_stop_close_gate_required"
            reason = f"{reason} [downgraded: /close-gate pass not verified]"

    # Blocked TUI guard: never paste text into an interactive blocked prompt via send.
    if candidate.attention == "blocked" and action in {
        "accept_recommended",
        "request_close_gate",
        "close_workspace",
    }:
        action = "escalate_human"
        reply_prompt = ""
        enforced_override = "blocked_pane_cannot_send"
        if not question:
            question = (
                f"{candidate.label} Space가 interactive blocked 상태입니다. 직접 선택해 주세요."
            )

    if action == "request_close_gate" and not reply_prompt:
        reply_prompt = "/close-gate"

    if action == "accept_recommended" and not reply_prompt:
        action = "escalate_human"
        enforced_override = "empty_reply_prompt"
        if not question:
            question = f"{candidate.label}: 실행할 응답 프롬프트가 비어 있어 확인이 필요합니다."

    if action in {"escalate_merge", "escalate_human"} and not question:
        question = summary

    return {
        "workspace_id": candidate.workspace_id,
        "action": action,
        "raw_action": raw_action,
        "enforced_override": enforced_override,
        "summary": summary,
        "reason": reason,
        "reply_prompt": reply_prompt,
        "question": question,
        "recommended_option": rec_opt,
        "close_gate_verified": close_gate_verified,
    }


def parse_decider_response(
    payload: Mapping[str, Any],
    *,
    launcher_name: str = "ay",
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None, str | None]:
    """Extract per-workspace decisions, usage telemetry, and session/conversation ID."""
    status = payload.get("status")
    if isinstance(status, str) and status.upper() != "SUCCESS":
        raise CliError(
            "DECIDER_LLM_FAILED",
            f"`{launcher_name}` returned non-success status {status!r}.",
            f"Inspect `{launcher_name}` quota/logs and retry.",
            transient=True,
        )

    is_error = payload.get("is_error")
    subtype = payload.get("subtype")
    if is_error is True or (isinstance(subtype, str) and subtype.startswith("error")):
        detail = (
            (payload.get("result") if isinstance(payload.get("result"), str) else None)
            or (payload.get("error") if isinstance(payload.get("error"), str) else None)
            or (str(subtype) if subtype else "error")
        )
        raise CliError(
            "DECIDER_LLM_FAILED",
            f"`{launcher_name}` returned error response: {detail}",
            f"Inspect `{launcher_name}` quota/logs and retry.",
            transient=True,
        )

    usage = payload.get("usage")
    usage_dict = dict(usage) if isinstance(usage, Mapping) else None
    conv_id = payload.get("conversation_id") or payload.get("session_id")
    conv_str = str(conv_id) if isinstance(conv_id, str) and conv_id else None

    decisions_raw: Any = None
    structured = payload.get("structured_output")
    if isinstance(structured, Mapping) and isinstance(structured.get("decisions"), list):
        decisions_raw = structured["decisions"]
    elif isinstance(payload.get("decisions"), list):
        decisions_raw = payload["decisions"]
    elif isinstance(payload.get("response"), str):
        decisions_raw = _extract_decisions_from_text(payload["response"])
    elif isinstance(payload.get("result"), str):
        decisions_raw = _extract_decisions_from_text(payload["result"])
    elif isinstance(payload.get("text"), str):
        decisions_raw = _extract_decisions_from_text(payload["text"])

    if not isinstance(decisions_raw, list):
        raise CliError(
            "DECIDER_LLM_INVALID_JSON",
            f"`{launcher_name}` JSON response did not include `structured_output.decisions` "
            "or `decisions`.",
            f"Verify JSON schema / script-mode support on `{launcher_name}` and retry.",
        )

    by_ws: dict[str, dict[str, Any]] = {}
    for item in decisions_raw:
        if not isinstance(item, Mapping):
            continue
        wid = item.get("workspace_id")
        if isinstance(wid, str) and wid.strip():
            by_ws[wid.strip()] = dict(item)
    return by_ws, usage_dict, conv_str


def parse_ay_decider_response(
    payload: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None, str | None]:
    """Backwards-compatible wrapper for parsing `ay --print` JSON envelopes."""
    return parse_decider_response(payload, launcher_name="ay")


def _extract_decisions_from_text(raw_text: str) -> list[Any] | None:
    stripped = raw_text.strip()
    if not stripped:
        return None
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    candidates = [*reversed(fenced), stripped]
    for block in candidates:
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("decisions"), list):
            return parsed["decisions"]
    for line in reversed(stripped.splitlines()):
        line_s = line.strip()
        if not line_s.startswith("{"):
            continue
        try:
            parsed = json.loads(line_s)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("decisions"), list):
            return parsed["decisions"]
    return None


def build_decider_prompt(candidates: Sequence[DecideCandidate]) -> str:
    """Build the stateless 1-shot triage prompt with embedded candidate snippets."""
    batch_payload = [c.to_batch_dict() for c in candidates]
    candidates_json = json.dumps(batch_payload, ensure_ascii=False, indent=2)
    return (
        "You are the stateless 1-shot triage decider for `herdr-commander`.\n"
        "Do NOT call any tools, read any files, or run any shell commands. "
        "Decide solely from the candidate JSON below and output strict JSON matching "
        "the schema.\n\n"
        "Policy (A-option + /close-gate):\n"
        "1. Hard Stop 1 (`escalate_merge`): NEVER approve or send `gh pr merge`, "
        "`/cubrid-pr-merge`, or merging CUBRID engine/TC PRs. If the worker asks whether to merge "
        "a PR or recommends merging a PR, ALWAYS return action=`escalate_merge` with empty "
        "`reply_prompt` and a concise Korean `question` asking the user.\n"
        "   (Note: `git merge origin/develop` / branch sync is NOT a PR merge.)\n"
        "2. Hard Stop 2 (`/close-gate` before workspace close): NEVER return `close_workspace` "
        "unless `close_gate_verified_hint` is true AND the output clearly confirms `/close-gate` "
        "passed with zero HOLD items. If the worker says work is complete and asks/suggests "
        "closing the workspace without `/close-gate` passing, return action=`request_close_gate` "
        'with `reply_prompt`=`"/close-gate"`.\n'
        "3. `accept_recommended`: For all other worker questions/prompts that have a clear "
        "recommended next step (PR description updates, ready-for-review, reviewer assignment, "
        "JIRA updates, running tests, local fixes, committing/pushing to PR branch, etc.), return "
        "action=`accept_recommended` and a concise, natural `reply_prompt` accepting the "
        'recommended option (e.g. `"1. 추천안대로 진행해 주세요."` or the exact command).\n'
        "   STANDING ALWAYS-ACCEPT RULE: ALWAYS return `accept_recommended` (even when the "
        "worker lists multiple A/B/C sync choices without picking one!) whenever the worker asks "
        "permission for:\n"
        "   - Syncing an open PR engine branch onto `origin/develop` (`git rebase origin/develop` "
        "+ `git push --force-with-lease` preferred on Draft/unapproved PRs; "
        "`git merge origin/develop` + normal push if human-reviewed/approved, including resolving "
        "routine conflicts and re-running local checks),\n"
        "   - Syncing linked TC branches (`tc/pr-<N>` in public/private testcase repos) with "
        "latest `develop` (`merge`/`rebase` + push to `tc/pr-<N>`) to pass "
        "`cubrid-pr-tc-base-check` / resolve `tc_wait_timeout`,\n"
        "   - Running `cubrid-pr-flow start --pr <N> --ticket <KEY>` (or `/run all` / "
        "`/run rerun` after sync),\n"
        "   - Assigning `hornetmj` as the default reviewer on changed CUBRID testcase PRs "
        "(`CUBRID/cubrid-testcases` / `CUBRID/cubrid-testcases-private-ex`, `tc/pr-<N>`): if a "
        "worker asks which reviewer to assign to a TC PR (or proposes a different TC reviewer "
        "without explicit user instruction), instruct them to assign `hornetmj` only after "
        "checking live `reviews`/`reviewRequests` and confirming they are not already "
        "`APPROVED`.\n"
        "   - NEVER APPROVE RE-REQUESTING AN ALREADY-APPROVED REVIEWER: NEVER approve or instruct "
        "re-requesting review (`gh pr edit --add-reviewer`, `POST /requested_reviewers`) from "
        "ANY teammate/reviewer (including `hornetmj`) on ANY CUBRID engine or TC PR "
        "(`CUBRID/cubrid`, `CUBRID/cubrid-testcases`, `CUBRID/cubrid-testcases-private-ex`) "
        "whose latest non-`COMMENTED` (and non-`PENDING`) GitHub review is already `APPROVED`, "
        "even after follow-up commits, rebases, or merges move `headRefOid` (re-requesting resets "
        "their existing approval back to pending; re-request ONLY when explicitly instructed by "
        "the user or after `CHANGES_REQUESTED`/`DISMISSED`). If a worker asks whether to "
        "re-request an already-`APPROVED` reviewer after pushing edits, instruct the worker NOT "
        "to re-request that reviewer so their approval stays intact.\n"
        "   For these standing-approved sync/CI/TC-reviewer requests, write a clear, concrete "
        "`reply_prompt` approving `origin/develop` rebase + `--force-with-lease` (or `develop` "
        "merge if human-reviewed), `tc/pr-<N>` sync, `cubrid-pr-flow start`, and `hornetmj` TC "
        "reviewer assignment.\n"
        "   Note: if `attention` == `blocked` (interactive TUI menu), you cannot send text safely "
        "unless no menu blocks it — prefer `escalate_human` for interactive blocked menus.\n"
        "4. `wait_external`: If the worker is waiting on external CI, human reviewer, or bot "
        "activity, OR already finished with no question or close prompt, return `wait_external`.\n"
        "5. `escalate_human`: If the worker requires manual UI/external action the agent cannot "
        "perform (e.g., creating Discord channels in UI) or offers no clear recommendation, "
        "return `escalate_human` with a concise Korean `summary` and `question`.\n\n"
        "Return EXACTLY one decision item per candidate `workspace_id`.\n\n"
        f"Candidates JSON:\n{candidates_json}\n"
    )


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _prune_old_batches(batches_dir: Path, keep: int = _MAX_BATCH_FILES) -> None:
    try:
        files = sorted(batches_dir.glob("batch-*.json"), key=lambda p: p.name)
    except OSError:
        return
    if len(files) <= keep:
        return
    for stale in files[: len(files) - keep]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_dry_run_binding_key(
    space: SpaceSnapshot,
    bindings_by_ws: Mapping[str, SpaceBindingRecord],
    claimed_dry_keys: set[str],
) -> tuple[str, SpaceBindingRecord | None]:
    existing = bindings_by_ws.get(space.workspace_id)
    if existing is not None:
        claimed_dry_keys.add(existing.binding_key)
        return existing.binding_key, existing
    base = binding_key_for_space(space)
    bkey = base if base not in claimed_dry_keys else f"{base}#ws:{space.workspace_id}"
    claimed_dry_keys.add(bkey)
    return bkey, None


def _build_skip(
    space: SpaceSnapshot,
    binding_key: str | None,
    reason: str,
    detail: str | None = None,
) -> DecideSkipRecord:
    return DecideSkipRecord(
        workspace_id=space.workspace_id,
        binding_key=binding_key,
        label=space.label,
        reason=reason,
        detail=detail,
    )


def _record_decider_audit(
    store: AutoStore,
    *,
    now: float,
    workspace_id: str,
    binding_key: str,
    label: str,
    action: str,
    reason: str,
    outcome: str,
    pr_number: str | None = None,
    tracker_id: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    entry: dict[str, Any] = {
        "ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "workspace_id": workspace_id,
        "binding_key": binding_key,
        "action": action,
        "reason": reason,
        "outcome": outcome,
        "policy": "auto-decider-a",
    }
    if pr_number:
        entry["pr"] = pr_number
    if tracker_id is not None:
        entry["tracker_id"] = tracker_id
    if extra:
        entry.update(extra)
    store.record_audit_entry(
        entry,
        source="decider",
        binding_key=binding_key,
        label=label,
        now=now,
    )


def _escalate_with_sticky_and_notify(
    *,
    store: AutoStore,
    config: AutoModeConfig,
    candidate: DecideCandidate,
    action: str,
    summary: str,
    question: str,
    reason: str,
    recommended_option: str,
    notify_fn: Callable[..., dict[str, Any]],
    env: Mapping[str, str],
    now: float,
    category: str,
    pause_reason: str,
    notify_kind: str,
) -> tuple[int, str]:
    dedupe_key = f"hcmd-auto:{candidate.binding_key}:{candidate.content_hash[:8]}"
    rec = store.add_decision(
        summary=summary,
        category=category,
        workspace_id=candidate.workspace_id,
        label=candidate.label,
        cwd=candidate.cwd,
        ticket=candidate.ticket,
        pr_number=candidate.pr_number,
        tracker_id=candidate.tracker_id,
        recommendation=recommended_option or question,
        detail=question,
        dedupe_key=dedupe_key,
        binding_key=candidate.binding_key,
        now=now,
    )
    store.set_space_paused(
        candidate.binding_key,
        paused=True,
        reason=pause_reason,
        now=now,
        source="decider",
    )
    notify_status = "disabled"
    if config.notify_enabled:
        res = notify_fn(
            dedupe_key=dedupe_key,
            kind=notify_kind,
            title=f"[hcmd-auto] {candidate.label}: {summary[:80]}",
            summary=summary,
            question=question or summary,
            pr_number=candidate.pr_number,
            ticket=candidate.ticket,
            env=env,
        )
        notify_status = str(res.get("status") or ("sent" if res.get("ok") else "error"))
    _record_decider_audit(
        store,
        now=now,
        workspace_id=candidate.workspace_id,
        binding_key=candidate.binding_key,
        label=candidate.label,
        action=action,
        reason=reason[:160],
        outcome="escalated",
        pr_number=candidate.pr_number,
        tracker_id=candidate.tracker_id,
        extra={"decision_id": rec.id, "notify": notify_status},
    )
    return rec.id, notify_status


def run_auto_decide_cycle(
    *,
    store: AutoStore,
    client: HerdrSocketClient,
    state_dir: Path,
    env: Mapping[str, str],
    dry_run: bool = False,
    workspace_filter: str | None = None,
    launcher_override: str | None = None,
    model_override: str | None = None,
    self_workspace_id: str | None = None,
    llm_runner: Callable[..., dict[str, Any]] | None = None,
    ay_runner: Callable[..., dict[str, Any]] | None = None,
    notify_fn: Callable[..., dict[str, Any]] = notify_hermes,
    prompt_fn: PromptAgentFn = agent_prompt,
    send_keys: SendKeysFn = agent_send_keys,
    close_workspace_fn: Callable[[str], None] = workspace_close,
    now_fn: Callable[[], float] = time.time,
) -> AutoDecideResult:
    """Run one 0-token pre-filtered 1-shot auto-decide cycle across eligible Herdr Spaces."""
    now = now_fn()
    config = store.get_config()
    cmd_cfg = load_commander_config(env)
    launcher_spec, resolved_model, resolved_effort, _launcher_source = resolve_decider_selection(
        cmd_cfg,
        cli_launcher=launcher_override,
        stored_launcher=config.decide_launcher,
        cli_model=model_override,
        stored_model=config.decide_model,
        env=env,
    )
    cmd_ws, cmd_cwd = (
        (self_workspace_id, None) if self_workspace_id else store.get_commander_identity()
    )

    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=cmd_ws)
    spaces = verify_agent_busy(spaces, client.read_detection)
    spaces = verify_subtabs_agent_busy(raw_snap, spaces, client.read_detection)

    if not dry_run:
        store.sync_live_spaces(spaces, source="decider", now=now)

    bindings_by_ws = {
        b.workspace_id: b for b in store.list_space_bindings(live_only=True) if b.workspace_id
    }
    cb_state = store.load_auto_state()
    claimed_dry_keys: set[str] = {b.binding_key for b in bindings_by_ws.values()}

    if workspace_filter is not None:
        target_spaces = [resolve_target(spaces, workspace_filter)]
    else:
        target_spaces = list(spaces)

    skipped: list[DecideSkipRecord] = []
    candidates: list[DecideCandidate] = []

    for space in target_spaces:
        if is_commander_self_space(
            space,
            commander_workspace_id=cmd_ws,
            commander_cwd=cmd_cwd,
        ):
            skipped.append(_build_skip(space, None, "self_workspace"))
            continue
        if space.deleted_hint:
            skipped.append(_build_skip(space, None, "deleted_hint"))
            continue

        bkey, binding = _resolve_dry_run_binding_key(space, bindings_by_ws, claimed_dry_keys)
        pane = space.primary_pane
        if pane is None or pane.agent_kind is None:
            skipped.append(_build_skip(space, bkey, "bare_shell"))
            continue

        if space.attention == "working" or pane.effective_status in {"working", "busy_bg"}:
            skipped.append(_build_skip(space, bkey, f"agent_{pane.effective_status}"))
            continue
        if space.sub_tabs.any_working:
            skipped.append(_build_skip(space, bkey, "subtabs_working"))
            continue

        if binding is not None:
            if binding.excluded:
                skipped.append(_build_skip(space, bkey, "excluded"))
                continue
            if binding.paused:
                skipped.append(_build_skip(space, bkey, "paused", binding.pause_reason))
                continue
            if binding.last_user_activity_at is not None and config.user_cooldown_seconds > 0:
                elapsed = now - binding.last_user_activity_at
                if elapsed < config.user_cooldown_seconds:
                    remaining = int(round(config.user_cooldown_seconds - elapsed))
                    skipped.append(
                        _build_skip(space, bkey, "user_cooldown", f"{remaining}s remaining")
                    )
                    continue

        cb_budget = evaluate_auto_budget(
            cb_state,
            workspace_id=space.workspace_id,
            max_consecutive=config.max_consecutive_auto_accept,
        )
        if not cb_budget.allowed:
            if not dry_run:
                _trip_circuit_breaker_and_escalate(
                    store=store,
                    config=config,
                    workspace_id=space.workspace_id,
                    binding_key=bkey,
                    label=space.label,
                    cwd=pane.cwd,
                    ticket=space.ticket_key,
                    pr_number=(binding.pr_number if binding else None)
                    or extract_pr_hint(space.label, pane.cwd),
                    tracker_id=(
                        (space.work_item_ids[0] if space.work_item_ids else None)
                        or (binding.tracker_id if binding else None)
                    ),
                    dedupe_hash="cb",
                    notify_fn=notify_fn,
                    env=env,
                    now=now,
                )
            skipped.append(_build_skip(space, bkey, "circuit_breaker_tripped", cb_budget.reason))
            continue

        try:
            detection_text = client.read_detection(pane.pane_id)
        except (CliError, OSError):
            detection_text = ""

        if (
            pane.agent_kind == "claude"
            and classify_claude_detection(detection_text) == "claude_busy"
        ):
            skipped.append(_build_skip(space, bkey, "claude_busy_bg"))
            continue
        if pane.agent_kind == "agy" and classify_agy_detection(detection_text) == "agy_busy":
            skipped.append(_build_skip(space, bkey, "agy_busy_bg"))
            continue

        has_draft, draft_preview = has_non_empty_prompt_buffer(detection_text, pane.agent_kind)
        if has_draft:
            if not dry_run and binding is not None:
                store.mark_space_user_activity(bkey, now)
            skipped.append(_build_skip(space, bkey, "non_empty_prompt_buffer", draft_preview))
            continue

        try:
            read = client.read_pane(
                pane.pane_id,
                has_agent=True,
                source="recent-unwrapped",
                lines=80,
                timeout=5.0,
            )
            recent_text = str(read.get("text") or "")
        except (CliError, OSError):
            recent_text = detection_text

        hash_source = recent_text.strip() or detection_text
        content_hash = compute_content_hash(hash_source, max_lines=40)
        if binding is not None and binding.last_handled_hash == content_hash:
            skipped.append(_build_skip(space, bkey, "unchanged_hash", content_hash[:12]))
            continue

        pr_num = (binding.pr_number if binding else None) or extract_pr_hint(space.label, pane.cwd)
        tracker_id = (space.work_item_ids[0] if space.work_item_ids else None) or (
            binding.tracker_id if binding else None
        )
        candidates.append(
            DecideCandidate(
                workspace_id=space.workspace_id,
                binding_key=bkey,
                label=space.label,
                pane_id=pane.pane_id,
                cwd=pane.cwd,
                ticket=space.ticket_key,
                pr_number=pr_num,
                tracker_id=tracker_id,
                attention=space.attention,
                agent_kind=pane.agent_kind,
                revision=pane.revision,
                content_hash=content_hash,
                pane_text=hash_source,
                detection_text=detection_text,
            )
        )

    total_live = sum(
        1
        for s in target_spaces
        if not s.deleted_hint
        and not is_commander_self_space(
            s,
            commander_workspace_id=cmd_ws,
            commander_cwd=cmd_cwd,
        )
    )
    if not candidates:
        if not dry_run:
            store.set_last_decide_meta(now, f"0/{total_live} eligible (0 LLM calls)")
        return AutoDecideResult(
            dry_run=dry_run,
            launcher=launcher_spec.name,
            model=resolved_model,
            triggered_at=now,
            llm_called=False,
            total_live_spaces=total_live,
            candidate_count=0,
            batch_path=None,
            skipped=tuple(skipped),
            decisions=(),
        )

    batches_dir = state_dir / "batches"
    schema_path = batches_dir / "decider-schema.json"
    schema_json = json.dumps(DECIDER_JSON_SCHEMA, ensure_ascii=False, separators=(",", ":"))
    stamp = datetime.fromtimestamp(now).astimezone().strftime("%Y%m%d-%H%M%S")
    batch_path = batches_dir / f"batch-{stamp}.json"
    _write_json_atomic(schema_path, DECIDER_JSON_SCHEMA)
    _write_json_atomic(
        batch_path,
        {
            "triggered_at": now,
            "launcher": launcher_spec.name,
            "model": resolved_model,
            "dry_run": dry_run,
            "candidates": [c.to_batch_dict() for c in candidates],
        },
    )
    _prune_old_batches(batches_dir)

    prompt = build_decider_prompt(candidates)
    if ay_runner is not None:
        raw_envelope = ay_runner(
            prompt=prompt,
            schema_path=schema_path,
            model=resolved_model or DEFAULT_AUTO_DECIDE_MODEL,
            cwd=batches_dir,
            timeout_seconds=cmd_cfg.decider_timeout_seconds,
            env=env,
        )
    else:
        runner = llm_runner or invoke_llm_decider
        raw_envelope = runner(
            spec=launcher_spec,
            prompt=prompt,
            schema_path=schema_path,
            schema_json=schema_json,
            model=resolved_model,
            effort=resolved_effort,
            cwd=batches_dir,
            timeout_seconds=cmd_cfg.decider_timeout_seconds,
            env=env,
        )
    decisions_by_ws, llm_usage, conv_id = parse_decider_response(
        raw_envelope, launcher_name=launcher_spec.name
    )

    results: list[DecideActionRecord] = []
    for candidate in candidates:
        raw_item = decisions_by_ws.get(candidate.workspace_id)
        if raw_item is None:
            raw_item = {
                "workspace_id": candidate.workspace_id,
                "action": "escalate_human",
                "summary": f"{candidate.label}: LLM 응답에 결정 항목이 누락됨",
                "reason": "missing_from_llm_output",
                "question": f"{candidate.label} 상태를 확인해 주세요.",
            }
        enforced = enforce_hard_stops(raw_item, candidate)
        action = enforced["action"]

        if dry_run:
            results.append(
                DecideActionRecord(
                    workspace_id=candidate.workspace_id,
                    binding_key=candidate.binding_key,
                    label=candidate.label,
                    action=action,
                    raw_action=enforced["raw_action"],
                    enforced_override=enforced["enforced_override"],
                    summary=enforced["summary"],
                    reason=enforced["reason"],
                    reply_prompt=enforced["reply_prompt"],
                    question=enforced["question"],
                    recommended_option=enforced["recommended_option"],
                    close_gate_verified=enforced["close_gate_verified"],
                    content_hash=candidate.content_hash,
                    executed=False,
                    outcome="dry_run",
                )
            )
            continue

        exec_now = now_fn()
        if action == "wait_external":
            store.mark_space_handled(
                candidate.binding_key,
                content_hash=candidate.content_hash,
                revision=candidate.revision,
                action="wait_external",
                now=exec_now,
            )
            _record_decider_audit(
                store,
                now=exec_now,
                workspace_id=candidate.workspace_id,
                binding_key=candidate.binding_key,
                label=candidate.label,
                action="wait_external",
                reason=enforced["reason"][:160],
                outcome="wait_external",
                pr_number=candidate.pr_number,
                tracker_id=candidate.tracker_id,
            )
            results.append(
                _to_action_record(
                    candidate,
                    enforced,
                    executed=False,
                    outcome="wait_external",
                )
            )
            continue

        if action in {"escalate_merge", "escalate_human"}:
            cat = "approval" if action == "escalate_merge" else "decision"
            notify_kind = "ask_merge_pr" if action == "escalate_merge" else "review_needs_decision"
            dec_id, notify_status = _escalate_with_sticky_and_notify(
                store=store,
                config=config,
                candidate=candidate,
                action=action,
                summary=enforced["summary"],
                question=enforced["question"],
                reason=enforced["reason"],
                recommended_option=enforced["recommended_option"],
                notify_fn=notify_fn,
                env=env,
                now=exec_now,
                category=cat,
                pause_reason=f"auto_escalate:{action}",
                notify_kind=notify_kind,
            )
            store.mark_space_handled(
                candidate.binding_key,
                content_hash=candidate.content_hash,
                revision=candidate.revision,
                action=action,
                now=exec_now,
            )
            results.append(
                _to_action_record(
                    candidate,
                    enforced,
                    executed=False,
                    outcome="escalated",
                    notify_status=notify_status,
                    decision_id=dec_id,
                )
            )
            continue

        # Mutating actions (`accept_recommended`, `request_close_gate`, `close_workspace`)
        # MUST re-verify live pane state & circuit breaker right before execution.
        recheck_error, live_space = _reverify_live_candidate(
            store=store,
            client=client,
            candidate=candidate,
            config=config,
            self_workspace_id=self_workspace_id,
            now=exec_now,
        )
        if recheck_error is not None or live_space is None:
            _record_decider_audit(
                store,
                now=exec_now,
                workspace_id=candidate.workspace_id,
                binding_key=candidate.binding_key,
                label=candidate.label,
                action=action,
                reason=recheck_error or "pre_dispatch_abort",
                outcome="aborted",
                pr_number=candidate.pr_number,
                tracker_id=candidate.tracker_id,
            )
            results.append(
                _to_action_record(
                    candidate,
                    enforced,
                    executed=False,
                    outcome=f"aborted:{recheck_error}",
                )
            )
            continue

        if action == "close_workspace":
            try:
                close_workspace_fn(candidate.workspace_id)
            except CliError as exc:
                _record_decider_audit(
                    store,
                    now=exec_now,
                    workspace_id=candidate.workspace_id,
                    binding_key=candidate.binding_key,
                    label=candidate.label,
                    action="close_workspace",
                    reason=exc.message[:160],
                    outcome="error",
                    pr_number=candidate.pr_number,
                    tracker_id=candidate.tracker_id,
                )
                results.append(
                    _to_action_record(
                        candidate,
                        enforced,
                        executed=False,
                        outcome="error",
                        error=exc.message,
                    )
                )
                continue

            _record_decider_audit(
                store,
                now=exec_now,
                workspace_id=candidate.workspace_id,
                binding_key=candidate.binding_key,
                label=candidate.label,
                action="close_workspace",
                reason=enforced["reason"][:160],
                outcome="closed",
                pr_number=candidate.pr_number,
                tracker_id=candidate.tracker_id,
            )
            results.append(
                _to_action_record(
                    candidate,
                    enforced,
                    executed=True,
                    outcome="closed",
                )
            )
            continue

        # Check & enforce circuit breaker before sending prompt.
        _, trip_err = store.mutate_auto_state(
            lambda s, cand=candidate, act=action, rsn=enforced["reason"]: _record_cb_step(
                s,
                candidate=cand,
                action=act,
                reason=rsn,
                max_consecutive=config.max_consecutive_auto_accept,
                state_dir=state_dir,
            )
        )
        if trip_err is not None:
            dec_id, notify_status = _trip_circuit_breaker_and_escalate(
                store=store,
                config=config,
                workspace_id=candidate.workspace_id,
                binding_key=candidate.binding_key,
                label=candidate.label,
                cwd=candidate.cwd,
                ticket=candidate.ticket,
                pr_number=candidate.pr_number,
                tracker_id=candidate.tracker_id,
                dedupe_hash=candidate.content_hash[:8],
                notify_fn=notify_fn,
                env=env,
                now=exec_now,
            )
            results.append(
                _to_action_record(
                    candidate,
                    enforced,
                    executed=False,
                    outcome="circuit_breaker_tripped",
                    notify_status=notify_status,
                    decision_id=dec_id,
                    error=trip_err.message,
                )
            )
            continue

        store.mark_space_auto_sent(candidate.binding_key, exec_now)
        try:
            execute_send(
                live_space,
                prompt=enforced["reply_prompt"],
                wait=False,
                timeout=30.0,
                force=False,
                dry_run=False,
                prompt_fn=prompt_fn,
                client=client,
                send_keys=send_keys,
            )
        except CliError as exc:
            _record_decider_audit(
                store,
                now=exec_now,
                workspace_id=candidate.workspace_id,
                binding_key=candidate.binding_key,
                label=candidate.label,
                action=action,
                reason=exc.message[:160],
                outcome="send_error",
                pr_number=candidate.pr_number,
                tracker_id=candidate.tracker_id,
            )
            results.append(
                _to_action_record(
                    candidate,
                    enforced,
                    executed=False,
                    outcome="send_error",
                    error=exc.message,
                )
            )
            continue

        store.mark_space_handled(
            candidate.binding_key,
            content_hash=candidate.content_hash,
            revision=(
                live_space.primary_pane.revision if live_space.primary_pane else candidate.revision
            ),
            action=action,
            auto_sent_at=exec_now,
            now=exec_now,
        )
        results.append(
            _to_action_record(
                candidate,
                enforced,
                executed=True,
                outcome="sent",
            )
        )

    if not dry_run:
        store.set_last_decide_meta(
            now,
            f"{len(candidates)} candidate(s) triaged -> {len(results)} decision(s)",
        )
    return AutoDecideResult(
        dry_run=dry_run,
        launcher=launcher_spec.name,
        model=resolved_model,
        triggered_at=now,
        llm_called=True,
        total_live_spaces=total_live,
        candidate_count=len(candidates),
        batch_path=str(batch_path),
        skipped=tuple(skipped),
        decisions=tuple(results),
        llm_usage=llm_usage,
        conversation_id=conv_id,
    )


def _trip_circuit_breaker_and_escalate(
    *,
    store: AutoStore,
    config: AutoModeConfig,
    workspace_id: str,
    binding_key: str,
    label: str,
    cwd: str,
    ticket: str | None,
    pr_number: str | None,
    tracker_id: int | None,
    dedupe_hash: str,
    notify_fn: Callable[..., dict[str, Any]],
    env: Mapping[str, str],
    now: float,
) -> tuple[int, str]:
    cap = config.max_consecutive_auto_accept
    stub = DecideCandidate(
        workspace_id=workspace_id,
        binding_key=binding_key,
        label=label,
        pane_id="",
        cwd=cwd,
        ticket=ticket,
        pr_number=pr_number,
        tracker_id=tracker_id,
        attention="done",
        agent_kind="agy",
        revision=0,
        content_hash=dedupe_hash.ljust(8, "0"),
        pane_text="",
        detection_text="",
    )
    return _escalate_with_sticky_and_notify(
        store=store,
        config=config,
        candidate=stub,
        action="circuit_breaker_tripped",
        summary=f"{label}: 연속 자동 승인 상한({cap}회) 도달",
        question=(
            f"{label}에서 자동 응답을 연속 {cap}회 전송해 일시 정지했습니다. "
            "확인 후 `hcmd auto resume` 하세요."
        ),
        reason="circuit_breaker_tripped",
        recommended_option="Inspect Space and run `hcmd auto resume`",
        notify_fn=notify_fn,
        env=env,
        now=now,
        category="escalation",
        pause_reason="circuit_breaker_tripped",
        notify_kind="review_needs_decision",
    )


def _record_cb_step(
    state: Any,
    *,
    candidate: DecideCandidate,
    action: str,
    reason: str,
    max_consecutive: int,
    state_dir: Path,
) -> tuple[Any, dict[str, Any] | None, tuple[Any, CliError | None]]:
    mapped_action = "dispatch_followup"
    next_s, audit, rec, err = apply_auto_record(
        state,
        workspace_id=candidate.workspace_id,
        action=mapped_action,
        reason=f"{action}:{reason[:120]}",
        outcome="sent",
        tracker_id=str(candidate.tracker_id) if candidate.tracker_id is not None else None,
        pr_number=candidate.pr_number,
        policy="auto-decider-a",
        is_pr_sync=False,
        count_dispatch=True,
        enforce=True,
        max_consecutive=max_consecutive,
        state_path=str(state_dir / "auto-state.json"),
        audit_path=str(state_dir / "auto-audit.jsonl"),
    )
    return next_s, audit, (rec, err)


def _reverify_live_candidate(
    *,
    store: AutoStore,
    client: HerdrSocketClient,
    candidate: DecideCandidate,
    config: AutoModeConfig,
    self_workspace_id: str | None,
    now: float,
) -> tuple[str | None, SpaceSnapshot | None]:
    binding = store.get_space_binding(candidate.binding_key)
    if binding is not None:
        if binding.paused:
            return "paused", None
        if binding.excluded:
            return "excluded", None
        if (
            binding.last_user_activity_at is not None
            and config.user_cooldown_seconds > 0
            and (now - binding.last_user_activity_at) < config.user_cooldown_seconds
        ):
            return "user_cooldown", None

    cmd_ws, cmd_cwd = (
        (self_workspace_id, None) if self_workspace_id else store.get_commander_identity()
    )
    raw_snap = client.snapshot()
    spaces = parse_snapshot(raw_snap, self_workspace_id=cmd_ws)
    spaces = verify_agent_busy(spaces, client.read_detection)
    spaces = verify_subtabs_agent_busy(raw_snap, spaces, client.read_detection)
    live_space = next((s for s in spaces if s.workspace_id == candidate.workspace_id), None)
    if live_space is None:
        return "workspace_vanished", None
    if is_commander_self_space(
        live_space,
        commander_workspace_id=cmd_ws,
        commander_cwd=cmd_cwd,
    ):
        return "self_workspace", None
    if live_space.deleted_hint:
        return "deleted_hint", None
    pane = live_space.primary_pane
    if pane is None or pane.agent_kind is None:
        return "no_agent", None
    if live_space.attention in {"working", "blocked"} or pane.effective_status in {
        "working",
        "busy_bg",
        "blocked",
    }:
        return f"state_changed:{pane.effective_status}", None
    if live_space.sub_tabs.any_working:
        return "subtabs_working", None

    try:
        det_text = client.read_detection(pane.pane_id)
    except (CliError, OSError):
        det_text = ""
    if pane.agent_kind == "claude" and classify_claude_detection(det_text) == "claude_busy":
        return "claude_busy_bg", None
    if pane.agent_kind == "agy" and classify_agy_detection(det_text) == "agy_busy":
        return "agy_busy_bg", None
    has_draft, _ = has_non_empty_prompt_buffer(det_text, pane.agent_kind)
    if has_draft:
        store.mark_space_user_activity(candidate.binding_key, now)
        return "non_empty_prompt_buffer", None

    try:
        read = client.read_pane(
            pane.pane_id,
            has_agent=True,
            source="recent-unwrapped",
            lines=80,
            timeout=5.0,
        )
        fresh_text = str(read.get("text") or "")
    except (CliError, OSError):
        fresh_text = det_text
    fresh_hash = compute_content_hash(fresh_text.strip() or det_text, max_lines=40)
    if fresh_hash != candidate.content_hash:
        return "stale_output", None

    return None, live_space


def _to_action_record(
    candidate: DecideCandidate,
    enforced: Mapping[str, Any],
    *,
    executed: bool,
    outcome: str,
    notify_status: str | None = None,
    decision_id: int | None = None,
    error: str | None = None,
) -> DecideActionRecord:
    return DecideActionRecord(
        workspace_id=candidate.workspace_id,
        binding_key=candidate.binding_key,
        label=candidate.label,
        action=str(enforced["action"]),
        raw_action=str(enforced["raw_action"]),
        enforced_override=enforced["enforced_override"],
        summary=str(enforced["summary"]),
        reason=str(enforced["reason"]),
        reply_prompt=str(enforced["reply_prompt"]),
        question=str(enforced["question"]),
        recommended_option=str(enforced["recommended_option"]),
        close_gate_verified=bool(enforced["close_gate_verified"]),
        content_hash=candidate.content_hash,
        executed=executed,
        outcome=outcome,
        notify_status=notify_status,
        decision_id=decision_id,
        error=error,
    )
