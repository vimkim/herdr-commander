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
    "hcmd-auto-on",
    "hcmd-auto-off",
    "hcmd-auto-status",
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
        for skill_name in (
            "hcmd-init",
            "hcmd-check",
            "hcmd-auto-on",
            "hcmd-auto-off",
            "hcmd-auto-status",
        ):
            self.assertIn(skill_name, body)
        self.assertRegex(body, r"(?i)explanation-only.*do not run")

        openai_yaml = SKILL_ROOT / "herdr-commander" / "agents" / "openai.yaml"
        self.assertTrue(openai_yaml.is_file())
        self.assertIn("allow_implicit_invocation: false", openai_yaml.read_text(encoding="utf-8"))

        self.assertFalse((SKILL_ROOT / "herdr-commander-init").exists())
        self.assertFalse((SKILL_ROOT / "hcmd-auto").exists())
        for skill_name in ("hcmd-auto-on", "hcmd-auto-off", "hcmd-auto-status", "hcmd-init"):
            text = (SKILL_ROOT / skill_name / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("herdr-commander-init", text)

    def test_justfile_install_skill_iterates_over_skill_glob(self) -> None:
        just_text = JUSTFILE_PATH.read_text(encoding="utf-8")
        self.assertIn('for src in "$skill_root"/*', just_text)
        self.assertIn('[ -d "$src" ] && [ -f "$src/SKILL.md" ]', just_text)
        self.assertIn("retired_skills=(herdr-commander-init hcmd-auto)", just_text)

    def test_hcmd_auto_on_documents_persistent_daemon_policy_and_foreground_fallback(self) -> None:
        text = (SKILL_ROOT / "hcmd-auto-on" / "SKILL.md").read_text(encoding="utf-8")
        meta, body = _split_frontmatter(text)
        self.assertIn("hcmd-auto on", meta["description"])
        self.assertIn("/hcmd-auto-off", meta["description"])

        section_1_idx = body.find("## 1.")
        section_2_idx = body.find("## 2.")
        self.assertGreaterEqual(section_1_idx, 0)
        self.assertGreater(section_2_idx, section_1_idx)
        section_1 = body[section_1_idx:section_2_idx]

        required_section_1 = (
            "hcmd-auto on --json",
            "--watch-only",
            "hcmd-auto status --tail 0 --json",
            "hcmd-auto doctor --require-systemd --json",
            "--cooldown 300",
            "cubrid pr merge",
            "/close-gate",
            "hermes-notify",
            "hcmd-auto decide --dry-run",
            "hcmd-auto off --watch-only --json",
            "hcmd-auto off --json",
            "hcmd wait",
        )
        for marker in required_section_1:
            self.assertIn(marker, section_1)
        self.assertRegex(section_1, r"(?i)never.*duplicate.*foreground.*hcmd wait")

        required_body = (
            "stays ON across sessions",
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
            "hcmd rotate",
        )
        for marker in required_body:
            self.assertIn(marker, body)

        init_text = (SKILL_ROOT / "hcmd-init" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("auto_mode", init_text)
        self.assertIn("foreground `hcmd wait`", init_text)
        self.assertIn("--rotate-tokens", init_text)

    def test_hcmd_auto_off_and_status_skills_document_cli_contracts(self) -> None:
        off_text = (SKILL_ROOT / "hcmd-auto-off" / "SKILL.md").read_text(encoding="utf-8")
        for marker in (
            "hcmd-auto off --json",
            "--watch-only",
            "open sticky decisions",
            "/hcmd-auto-on",
        ):
            self.assertIn(marker, off_text)

        status_text = (SKILL_ROOT / "hcmd-auto-status" / "SKILL.md").read_text(encoding="utf-8")
        for marker in ("hcmd-auto status --tail 5 --json", "read-only", "latest-report.md"):
            self.assertIn(marker, status_text)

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
