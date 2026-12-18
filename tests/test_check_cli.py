from __future__ import annotations

import argparse
import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from test_cli_contract import FIXTURE_PATH, MockHerdrServer, run_cli

from herdr_commander.auto_store import AutoStore, resolve_auto_db_path
from herdr_commander.cli import _run_check
from herdr_commander.formatters import OutputMode
from herdr_commander.herdr_client import HerdrSocketClient
from herdr_commander.snapshot import parse_snapshot

# Fake script-mode launcher: answers every numbered target from the prompt's INPUT JSON,
# counts calls in $FAKE_CALLS, and fails with exit 1 when $FAKE_MODE == "fail".
FAKE_LLM = r"""
import json, os, sys
calls = os.environ["FAKE_CALLS"]
with open(calls, "a", encoding="utf-8") as fh:
    fh.write("call\n")
prompt = sys.stdin.read()
if os.environ.get("FAKE_MODE") == "fail":
    sys.stderr.write("quota exceeded\n")
    sys.exit(1)
payload = json.loads(prompt.split("INPUT JSON:\n", 1)[1])
items = [
    {
        "index": t["index"],
        "workspace_id": t["workspace_id"],
        "section": "decision" if t["attention"] == "blocked" else "status",
        "summary": f"요약 {t['workspace_id']}",
        "recommendation": "1번 승인" if t["attention"] == "blocked" else "",
        "reply_prompt": "1" if t["attention"] == "blocked" else "",
    }
    for t in payload["targets"]
]
print(json.dumps({"structured_output": {"items": items, "overview": "fake overview"}}))
"""


def _live_snapshot(tmp_path: Path, *, unblock: bool = False) -> dict:
    snapshot = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
    live_dir = tmp_path / "live-repo"
    live_dir.mkdir(exist_ok=True)
    for item in (*snapshot["panes"], *snapshot["agents"]):
        if item["workspace_id"] != "w3":
            item["cwd"] = str(live_dir)
            if "foreground_cwd" in item:
                item["foreground_cwd"] = str(live_dir)
    if unblock:
        for item in (*snapshot["tabs"], *snapshot["panes"], *snapshot["agents"]):
            if item.get("agent_status") == "blocked":
                item["agent_status"] = "idle"
    return snapshot


class CheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        fake = self.tmp / "fake_llm.py"
        fake.write_text(FAKE_LLM, encoding="utf-8")
        config = self.tmp / "config.toml"
        config.write_text(
            "[llm]\n"
            'check_launcher = "fake"\n'
            "[llm.launchers.fake]\n"
            'protocol = "argv_json"\n'
            f'command = ["{sys.executable}", "{fake}"]\n'
            "stdin_prompt = true\n",
            encoding="utf-8",
        )
        self.calls = self.tmp / "calls.txt"
        self.state = self.tmp / "state"
        self.cursor_dir = self.state / "herdr-commander" / "cursors"
        self.env = {
            "HERDR_WORKSPACE_ID": "w4",
            "XDG_STATE_HOME": str(self.state),
            "HCMD_CONFIG_PATH": str(config),
            "FAKE_CALLS": str(self.calls),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _check(self, sock: Path, *extra: str, env: dict | None = None):
        args = ["--socket", str(sock), "check", "--cursor", "slot", *extra]
        return run_cli(args, env={**self.env, **(env or {})})

    def _call_count(self) -> int:
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def test_brief_commits_cursor_then_zero_token_skip(self) -> None:
        sock = self.tmp / "herdr.sock"
        with MockHerdrServer(sock, _live_snapshot(self.tmp, unblock=True)):
            run1 = self._check(sock, "--json")
            self.assertEqual(run1.returncode, 0, run1.stderr)
            d1 = json.loads(run1.stdout)["data"]
            self.assertEqual((d1["status"], d1["llm_called"]), ("brief", True))
            self.assertEqual(d1["cursor"]["action"], "committed")
            self.assertEqual(d1["overview"], "fake overview")
            self.assertEqual(d1["status_items"][0]["workspace_id"], "w1")
            self.assertIn("### 3. Space 현황 요약", d1["brief"])
            self.assertTrue((self.cursor_dir / "named-slot.json").exists())
            self.assertFalse((self.cursor_dir / "named-slot.pending.json").exists())
            self.assertEqual(self._call_count(), 1)

            run2 = self._check(sock)
            self.assertEqual(run2.returncode, 0, run2.stderr)
            self.assertEqual(run2.stdout.strip(), "변경 없음 — 활성 1개, 유휴 4개")
            self.assertEqual(self._call_count(), 1, "pre-filter must skip the LLM")

    def test_llm_failure_rolls_back_cursor_and_keeps_delta(self) -> None:
        sock = self.tmp / "herdr.sock"
        with MockHerdrServer(sock, _live_snapshot(self.tmp)):
            failed = self._check(sock, "--json", env={"FAKE_MODE": "fail"})
            self.assertNotEqual(failed.returncode, 0)
            err = json.loads(failed.stderr.strip().splitlines()[-1])["error"]
            self.assertIn("digest cursor not advanced", err["message"])
            self.assertIn("quota exceeded", err["message"])
            self.assertFalse((self.cursor_dir / "named-slot.json").exists())
            self.assertFalse((self.cursor_dir / "named-slot.pending.json").exists())

            retry = self._check(sock, "--json")
            self.assertEqual(retry.returncode, 0, retry.stderr)
            data = json.loads(retry.stdout)["data"]
            self.assertEqual(data["status"], "brief")
            decision = data["decisions"][0]
            self.assertEqual((decision["workspace_id"], decision["reply_prompt"]), ("w1", "1"))
            self.assertEqual(decision["tab_label"], "3 review-pr-1234")
            self.assertIn("w1:p4", data["enriched_panes"])
            self.assertEqual(self._call_count(), 2)

            plain = self._check(sock, "--plain", "--no-advance")
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertTrue(plain.stdout.startswith("decision\t"))

    def test_no_advance_dry_run_json_skips_llm_and_cursor(self) -> None:
        sock = self.tmp / "herdr.sock"
        with MockHerdrServer(sock, _live_snapshot(self.tmp)):
            proc = self._check(sock, "--no-advance", "--dry-run", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)["data"]
            self.assertEqual((data["status"], data["llm_called"]), ("dry_run", False))
            self.assertEqual(data["launcher"], "fake")
            self.assertEqual(data["cursor"]["action"], "not_advanced")
            self.assertGreater(data["prompt_chars"], 0)
            self.assertTrue(data["llm_input"]["targets"])
            self.assertIn("[dry-run]", data["brief"])
            self.assertEqual(self._call_count(), 0)
            self.assertFalse((self.cursor_dir / "named-slot.json").exists())
            self.assertTrue((self.state / "herdr-commander" / "check" / "last-input.json").exists())

    def test_brief_is_persisted_to_auto_db_for_the_website(self) -> None:
        sock = self.tmp / "herdr.sock"
        store = AutoStore(resolve_auto_db_path(self.state / "herdr-commander"))
        store.ensure_schema()
        # The daemon saw the Space while it was idle, so no `blocked:` decision exists yet.
        store.sync_live_spaces(
            parse_snapshot(_live_snapshot(self.tmp, unblock=True), self_workspace_id="w4"),
            now=100.0,
        )
        with MockHerdrServer(sock, _live_snapshot(self.tmp)):
            run1 = self._check(sock, "--json")
            self.assertEqual(run1.returncode, 0, run1.stderr)
        w1 = store.get_space_binding_by_ws("w1")
        assert w1 is not None
        with sqlite3.connect(store.db_path) as conn:
            triage = conn.execute(
                "SELECT triage_section, triage_source, triage_summary, triage_reply_prompt "
                "FROM space_bindings WHERE workspace_id = 'w1'"
            ).fetchone()
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        self.assertEqual(triage[:2], ("decision", "check"))
        self.assertIn("요약 w1", triage[2])
        self.assertIsNone(triage[3], "blocked menu answers are never stored as sendable text")
        self.assertIn("last_check_at", meta)
        self.assertEqual(json.loads(meta["last_check_brief"])["overview"], "fake overview")
        opened = [
            d
            for d in store.list_decisions(status="open")
            if d.dedupe_key == f"hcmd-check:{w1.binding_key}"
        ]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].recommendation, "1번 승인")


class CheckRunnerInvocationTests(unittest.TestCase):
    def test_runner_receives_resolved_launcher_and_toolless_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sock = tmp / "herdr.sock"
            seen: dict = {}

            def runner(**kwargs):
                seen.update(kwargs)
                return {"structured_output": {"items": [], "overview": ""}}

            ns = argparse.Namespace(
                cursor="slot",
                no_advance=False,
                all=False,
                include_idle=False,
                workspace=None,
                with_auto_decisions=False,
                launcher="claude",
                model="haiku",
                effort="low",
                timeout=33,
                dry_run=False,
                verify_busy=False,
            )
            env = {
                "XDG_STATE_HOME": str(tmp / "state"),
                "HCMD_CONFIG_PATH": str(tmp / "missing.toml"),
            }
            mode = OutputMode(fmt="json", color=False, is_tty_stdout=False, is_tty_stderr=False)
            with MockHerdrServer(sock, _live_snapshot(tmp)):
                out = _run_check(
                    ns, HerdrSocketClient(str(sock)), env, "w4", mode, llm_runner=runner
                )
            self.assertEqual(seen["spec"].name, "claude")
            self.assertEqual(seen["spec"].protocol, "claude_print")
            self.assertEqual((seen["model"], seen["effort"]), ("haiku", "low"))
            self.assertEqual(seen["timeout_seconds"], 33)
            self.assertIn("Do NOT call any tools", seen["prompt"])
            self.assertTrue(Path(seen["schema_path"]).exists())
            data = json.loads(out)["data"]
            # LLM omitted everything: every numbered target still appears via fallback.
            self.assertTrue(all(item["source"] == "fallback" for item in data["decisions"]))
            cursor_file = tmp / "state" / "herdr-commander" / "cursors" / "named-slot.json"
            self.assertTrue(cursor_file.exists())


if __name__ == "__main__":
    unittest.main()
