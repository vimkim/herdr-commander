from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_ROOT = REPO_ROOT / "skills"
JUSTFILE_PATH = REPO_ROOT / "justfile"

EXPECTED_SKILLS = (
    "herdr-commander",
    "hcmd-init",
    "hcmd-check",
    "hcmd-auto",
)


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, flags=re.DOTALL)
    assert match is not None, "Missing YAML frontmatter delimiters"
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip()
    return meta, match.group(2)


class SkillPackagingTests(unittest.TestCase):
    def test_all_expected_skills_have_valid_frontmatter(self) -> None:
        discovered = sorted(p.name for p in SKILL_ROOT.iterdir() if (p / "SKILL.md").is_file())
        self.assertEqual(discovered, sorted(EXPECTED_SKILLS))
        for name in EXPECTED_SKILLS:
            text = (SKILL_ROOT / name / "SKILL.md").read_text(encoding="utf-8")
            meta, body = _split_frontmatter(text)
            self.assertEqual(meta.get("name"), name)
            self.assertTrue(meta.get("description"))
            self.assertTrue(body.strip())

    def test_herdr_commander_is_user_only_guide_skill(self) -> None:
        guide_text = (SKILL_ROOT / "herdr-commander" / "SKILL.md").read_text(encoding="utf-8")
        meta, body = _split_frontmatter(guide_text)
        self.assertEqual(meta.get("disable-model-invocation"), "true")
        for skill_name in ("hcmd-init", "hcmd-check", "hcmd-auto"):
            self.assertIn(skill_name, body)
        self.assertRegex(body, r"(?i)explanation-only.*do not run")

        openai_yaml = SKILL_ROOT / "herdr-commander" / "agents" / "openai.yaml"
        self.assertTrue(openai_yaml.is_file())
        self.assertIn("allow_implicit_invocation: false", openai_yaml.read_text(encoding="utf-8"))

        self.assertFalse((SKILL_ROOT / "herdr-commander-init").exists())
        for skill_name in ("hcmd-auto", "hcmd-init"):
            text = (SKILL_ROOT / skill_name / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("herdr-commander-init", text)

    def test_justfile_install_skill_iterates_over_skill_glob(self) -> None:
        just_text = JUSTFILE_PATH.read_text(encoding="utf-8")
        self.assertIn('for src in "$skill_root"/*', just_text)
        self.assertIn('[ -d "$src" ] && [ -f "$src/SKILL.md" ]', just_text)
        self.assertIn("retired_skills=(herdr-commander-init)", just_text)

    def test_hcmd_auto_documents_standing_allowlist_guardrails(self) -> None:
        text = (SKILL_ROOT / "hcmd-auto" / "SKILL.md").read_text(encoding="utf-8")
        required_markers = (
            "#### Conditional Standing Allowlist (CUBRID PR Sync & CI)",
            "vk/*",
            "tc/pr-<N>",
            "/run all",
            "/run rerun <run-id>",
            "cubrid-ci-watch register",
            "git merge origin/develop",
            "--force-with-lease",
            "conflict",
            "just build",
            "cubrid-pr-tc-base-check --pr <N>",
            "cubrid-tcr blockers",
            "READY",
            "max 2",
            "auto-audit.jsonl",
            "hcmd rotate --auto-config",
            "[AUTO-POLICY: standing-approved]",
            "--stage-cursor",
            "--commit-cursor",
            "--commit-pending",
            "--transitions-only",
            "--wait-subtabs-done",
            "--wake-policy urgent-only",
            "--settle-window",
            "--rotate-ctx",
            "--rotate-hard-ctx",
            "--rotate-tokens",
            "--model",
            "HCMD_ROTATE_MODEL",
            "--auto-action",
            "hcmd auto",
            "auto-state.json",
        )
        for marker in required_markers:
            self.assertIn(marker, text)

        init_text = (SKILL_ROOT / "hcmd-init" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("auto_mode", init_text)
        self.assertIn("foreground `hcmd wait`", init_text)
        self.assertIn("--rotate-tokens", init_text)

    def test_hcmd_auto_leads_with_daemon_first_default_and_prevents_duplicate_wait(self) -> None:
        text = (SKILL_ROOT / "hcmd-auto" / "SKILL.md").read_text(encoding="utf-8")
        meta, body = _split_frontmatter(text)
        self.assertIn("daemon-first", meta["description"].lower())
        self.assertIn("auto_decide_enabled=1", meta["description"])

        section_1_idx = body.find("## 1.")
        section_2_idx = body.find("## 2.")
        self.assertGreaterEqual(section_1_idx, 0)
        self.assertGreater(section_2_idx, section_1_idx)
        section_1 = body[section_1_idx:section_2_idx]

        daemon_markers = (
            "auto_decide_enabled",
            "--decide",
            "--cooldown 300",
            "cubrid pr merge",
            "/close-gate",
            "hermes-notify",
            "hcmd auto decide --dry-run",
            "hcmd auto status --json",
            "hcmd auto doctor --require-systemd",
            "hcmd auto enable --decide",
            "auto_decide_enabled == true",
            "hcmd wait",
        )
        for marker in daemon_markers:
            self.assertIn(marker, section_1)

        self.assertRegex(
            section_1,
            r"(?i)never.*duplicate.*foreground.*hcmd wait",
        )

    def test_hcmd_init_and_check_document_my_cubrid_prs_action_policy(self) -> None:
        init_text = (SKILL_ROOT / "hcmd-init" / "SKILL.md").read_text(encoding="utf-8")
        for marker in (
            "my-cubrid-prs",
            "my-cubrid-prs action",
            "--no-fallback",
            "my-cubrid-prs show",
            "ci_failed",
            "unresolved_threads",
            "draft_ready",
            "APPROVED",
        ):
            self.assertIn(marker, init_text)

        check_text = (SKILL_ROOT / "hcmd-check" / "SKILL.md").read_text(encoding="utf-8")
        for marker in (
            "my-cubrid-prs action",
            "--no-fallback",
            "Never auto-spawn new Spaces",
            "hcmd-auto",
        ):
            self.assertIn(marker, check_text)


if __name__ == "__main__":
    unittest.main()
