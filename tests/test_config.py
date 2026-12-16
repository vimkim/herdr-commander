from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_commander.cli import main as cli_main
from herdr_commander.config import (
    DEFAULT_DECIDER_LAUNCHER,
    DEFAULT_ROTATE_LAUNCHER,
    DEFAULT_WEB_UI_VIEW,
    LlmLauncherSpec,
    build_decider_argv,
    build_web_ui_url,
    load_commander_config,
    parse_commander_config_text,
    render_default_config_toml,
    resolve_config_path,
    resolve_decider_selection,
    resolve_web_ui_settings,
    web_ui_workspace_slug,
)
from herdr_commander.models import AI_SLOT_LAUNCHERS, LEGACY_AY_DEFAULT_MODEL, CliError


class ConfigAndLauncherTests(unittest.TestCase):
    def test_missing_config_returns_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp) / "cfg"
            env = {"XDG_CONFIG_HOME": str(cfg_home)}
            cfg = load_commander_config(env)
            self.assertFalse(cfg.exists)
            self.assertEqual(cfg.decider_launcher, DEFAULT_DECIDER_LAUNCHER)
            self.assertEqual(cfg.rotate_launcher, DEFAULT_ROTATE_LAUNCHER)
            self.assertEqual(
                Path(cfg.config_path),
                cfg_home / "herdr-commander" / "config.toml",
            )
            for name in ("claude", "codex", "agy", "ay", "ai-round", "ai-best", "ai-agent"):
                self.assertIn(name, cfg.resolved_launchers())
            for name in AI_SLOT_LAUNCHERS:
                spec = cfg.resolved_launchers()[name]
                self.assertEqual(spec.protocol, "claude_print")
                self.assertEqual(spec.executable, name)
                self.assertTrue(spec.stdin_prompt)
                self.assertTrue(spec.builtin)

    def test_auto_decider_selection_probes_installed_clis_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_commander_config({"XDG_CONFIG_HOME": tmp})
        self.assertEqual(cfg.decider_launcher, "auto")

        # 1. Multiple CLIs installed -> prefers claude first.
        spec_cl, model_cl, _eff, src_cl = resolve_decider_selection(
            cfg,
            executable_resolver=lambda exe: f"/usr/bin/{exe}" if exe in {"claude", "ay"} else None,
        )
        self.assertEqual(spec_cl.name, "claude")
        self.assertIsNone(model_cl)
        self.assertEqual(src_cl, "auto")

        # 2. Only codex installed -> selects codex.
        spec_cx, _model_cx, _eff, src_cx = resolve_decider_selection(
            cfg,
            executable_resolver=lambda exe: f"/usr/bin/{exe}" if exe == "codex" else None,
        )
        self.assertEqual(spec_cx.name, "codex")
        self.assertEqual(src_cx, "auto")

        # 3. Only agy installed -> selects agy.
        spec_agy, _model_agy, _eff, src_agy = resolve_decider_selection(
            cfg,
            executable_resolver=lambda exe: f"/usr/bin/{exe}" if exe == "agy" else None,
        )
        self.assertEqual(spec_agy.name, "agy")
        self.assertEqual(src_agy, "auto")

        # 4. Only ay installed -> selects ay with legacy default model.
        spec_ay, model_ay, _eff, src_ay = resolve_decider_selection(
            cfg,
            executable_resolver=lambda exe: f"/usr/bin/{exe}" if exe == "ay" else None,
        )
        self.assertEqual(spec_ay.name, "ay")
        self.assertEqual(model_ay, LEGACY_AY_DEFAULT_MODEL)
        self.assertEqual(src_ay, "auto")

        # 5. None installed -> falls back cleanly to claude with source="auto".
        spec_fb, model_fb, _eff, src_fb = resolve_decider_selection(
            cfg,
            executable_resolver=lambda _exe: None,
        )
        self.assertEqual(spec_fb.name, "claude")
        self.assertIsNone(model_fb)
        self.assertEqual(src_fb, "auto")

    def test_rotate_launcher_accepts_ai_slots(self) -> None:
        for name in (f"ai{n}" for n in range(10)):
            cfg = parse_commander_config_text(
                f'[llm]\nrotate_launcher = "{name}"\n', config_path="/tmp/config.toml"
            )
            self.assertEqual(cfg.rotate_launcher, name)
        with self.assertRaises(CliError) as ctx:
            parse_commander_config_text(
                '[llm]\nrotate_launcher = "ai10"\n', config_path="/tmp/config.toml"
            )
        self.assertEqual(ctx.exception.code, "INVALID_CONFIG")

    def test_decider_launcher_accepts_ai_slots_and_ignores_stale_ay_model(self) -> None:
        for name in AI_SLOT_LAUNCHERS:
            cfg = parse_commander_config_text(
                f'[llm]\ndecider_launcher = "{name}"\n', config_path="/tmp/config.toml"
            )
            self.assertEqual(cfg.decider_launcher, name)
        with self.assertRaises(CliError) as ctx:
            parse_commander_config_text(
                '[llm]\ndecider_launcher = "ai10"\n', config_path="/tmp/config.toml"
            )
        self.assertEqual(ctx.exception.code, "INVALID_CONFIG")

        cfg_ai3 = parse_commander_config_text(
            '[llm]\ndecider_launcher = "ai3"\n', config_path="/tmp/config.toml"
        )
        spec, model, effort, source = resolve_decider_selection(
            cfg_ai3,
            stored_launcher=None,
            stored_model=LEGACY_AY_DEFAULT_MODEL,
        )
        self.assertEqual(spec.name, "ai3")
        self.assertEqual(spec.protocol, "claude_print")
        self.assertIsNone(model)
        self.assertIsNone(effort)
        self.assertEqual(source, "config")

        argv, stdin_text = build_decider_argv(
            spec,
            executable_path="/home/vimkim/.config/my-scripts/bin/ai3",
            prompt="triage please",
            schema_path=Path("/tmp/schema.json"),
            schema_json='{"type":"object"}',
            model=model,
            effort=effort,
            timeout_seconds=120,
        )
        self.assertEqual(stdin_text, "triage please")
        self.assertEqual(argv[:2], ["/home/vimkim/.config/my-scripts/bin/ai3", "-p"])
        self.assertIn("--output-format", argv)
        self.assertIn("json", argv)
        self.assertIn("--json-schema", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--tools", argv)

    def test_resolve_config_path_honors_hcmd_config_path(self) -> None:
        env = {"HCMD_CONFIG_PATH": "/tmp/custom-hcmd/my.toml", "XDG_CONFIG_HOME": "/tmp/ignored"}
        self.assertEqual(resolve_config_path(env), Path("/tmp/custom-hcmd/my.toml"))

    def test_parse_valid_custom_launchers_and_reject_invalid(self) -> None:
        toml_text = """
[llm]
decider_launcher = "claude-haiku"
decider_model = "haiku"
decider_effort = "low"
decider_timeout_seconds = 90
rotate_launcher = "claude"
rotate_model = "sonnet"
rotate_effort = "medium"

[llm.launchers.claude-haiku]
protocol = "claude_print"
executable = "ai-round"
default_model = "haiku"
extra_args = ["--max-turns", "1"]

[llm.launchers.custom-argv]
protocol = "argv_json"
executable = "my-cli"
command = [
    "my-cli", "--model", "{model}", "--effort", "{effort}",
    "-p", "{prompt}", "--schema", "{schema_path}",
]
stdin_prompt = false
"""
        cfg = parse_commander_config_text(toml_text, config_path="/tmp/config.toml")
        self.assertEqual(cfg.decider_launcher, "claude-haiku")
        self.assertEqual(cfg.decider_model, "haiku")
        self.assertEqual(cfg.decider_effort, "low")
        self.assertEqual(cfg.decider_timeout_seconds, 90)
        self.assertEqual(cfg.rotate_launcher, "claude")
        self.assertEqual(cfg.rotate_model, "sonnet")
        self.assertEqual(cfg.rotate_effort, "medium")

        launchers = cfg.resolved_launchers()
        self.assertEqual(launchers["claude-haiku"].executable, "ai-round")
        self.assertEqual(launchers["claude-haiku"].extra_args, ("--max-turns", "1"))
        self.assertFalse(launchers["claude-haiku"].builtin)
        self.assertEqual(launchers["custom-argv"].protocol, "argv_json")

        with self.assertRaises(CliError) as bad_toml:
            parse_commander_config_text("[llm\nbroken", config_path="/tmp/bad.toml")
        self.assertEqual(bad_toml.exception.code, "INVALID_CONFIG")

        with self.assertRaises(CliError) as unknown_decider:
            parse_commander_config_text(
                '[llm]\ndecider_launcher = "nonexistent"\n',
                config_path="/tmp/bad.toml",
            )
        self.assertEqual(unknown_decider.exception.code, "INVALID_CONFIG")

        with self.assertRaises(CliError) as missing_cmd:
            parse_commander_config_text(
                '[llm.launchers.bad-argv]\nprotocol = "argv_json"\n',
                config_path="/tmp/bad.toml",
            )
        self.assertEqual(missing_cmd.exception.code, "INVALID_CONFIG")

    def test_resolve_decider_selection_prevents_cross_launcher_model_leaks(self) -> None:
        cfg = parse_commander_config_text(
            '[llm]\ndecider_launcher = "ay"\ndecider_model = "gemini-4-hydrogen-medium"\n',
            config_path="/tmp/config.toml",
        )
        # Switching to `claude` via CLI must NOT inherit `ay` SQLite default or `ay` config model.
        spec, model, effort, source = resolve_decider_selection(
            cfg,
            cli_launcher="claude",
            stored_launcher=None,
            stored_model=LEGACY_AY_DEFAULT_MODEL,
            env={},
        )
        self.assertEqual(spec.name, "claude")
        self.assertIsNone(model)
        self.assertIsNone(effort)
        self.assertEqual(source, "cli")

        # Switching from stored `claude` (`sonnet`) to CLI `codex` must NOT leak `sonnet`.
        spec2, model2, _eff2, src2 = resolve_decider_selection(
            cfg,
            cli_launcher="codex",
            stored_launcher="claude",
            stored_model="sonnet",
            env={},
        )
        self.assertEqual(spec2.name, "codex")
        self.assertIsNone(model2)
        self.assertEqual(src2, "cli")

        # Explicit stored launcher + stored model applies when launcher matches.
        spec3, model3, _eff3, src3 = resolve_decider_selection(
            cfg,
            stored_launcher="claude",
            stored_model="haiku",
            env={},
        )
        self.assertEqual(spec3.name, "claude")
        self.assertEqual(model3, "haiku")
        self.assertEqual(src3, "auto_db")

        # Env overrides config/db.
        spec4, model4, effort4, src4 = resolve_decider_selection(
            cfg,
            stored_launcher="claude",
            stored_model="haiku",
            env={
                "HCMD_DECIDE_LAUNCHER": "ai-round",
                "HCMD_DECIDE_MODEL": "opus",
                "HCMD_DECIDE_EFFORT": "high",
            },
        )
        self.assertEqual(spec4.name, "ai-round")
        self.assertEqual(model4, "opus")
        self.assertEqual(effort4, "high")
        self.assertEqual(src4, "env")

    def test_build_decider_argv_for_all_protocols(self) -> None:
        schema_path = Path("/tmp/decider-schema.json")
        schema_json = '{"type":"object"}'

        ay_spec = load_commander_config().resolved_launchers()["ay"]
        ay_argv, ay_stdin = build_decider_argv(
            ay_spec,
            executable_path="/usr/bin/ay",
            prompt="hello",
            schema_path=schema_path,
            schema_json=schema_json,
            model="gemini-4-hydrogen-medium",
            effort=None,
            timeout_seconds=120,
        )
        self.assertIsNone(ay_stdin)
        self.assertEqual(ay_argv[0], "/usr/bin/ay")
        self.assertIn("--print=hello", ay_argv)
        self.assertIn(str(schema_path.resolve()), ay_argv)

        claude_spec = load_commander_config().resolved_launchers()["claude"]
        cl_argv, cl_stdin = build_decider_argv(
            claude_spec,
            executable_path="/usr/bin/claude",
            prompt="triage please",
            schema_path=schema_path,
            schema_json=schema_json,
            model="sonnet",
            effort="low",
            timeout_seconds=120,
        )
        self.assertEqual(cl_stdin, "triage please")
        self.assertEqual(cl_argv[:2], ["/usr/bin/claude", "-p"])
        self.assertIn("--json-schema", cl_argv)
        self.assertIn(schema_json, cl_argv)
        self.assertIn("--no-session-persistence", cl_argv)
        self.assertIn("--tools", cl_argv)

        codex_spec = load_commander_config().resolved_launchers()["codex"]
        out_file = Path("/tmp/codex-out.json")
        cx_argv, cx_stdin = build_decider_argv(
            codex_spec,
            executable_path="/usr/bin/codex",
            prompt="codex triage",
            schema_path=schema_path,
            schema_json=schema_json,
            model=None,
            effort=None,
            timeout_seconds=120,
            output_file=out_file,
        )
        self.assertEqual(cx_stdin, "codex triage")
        self.assertEqual(cx_argv[:2], ["/usr/bin/codex", "exec"])
        self.assertIn("--output-schema", cx_argv)
        self.assertIn(str(out_file.resolve()), cx_argv)
        self.assertEqual(cx_argv[-1], "-")

        argv_spec = LlmLauncherSpec(
            name="custom",
            protocol="argv_json",
            executable="my-cli",
            command=(
                "my-cli",
                "--model",
                "{model}",
                "--effort",
                "{effort}",
                "--schema",
                "{schema_path}",
                "-p",
                "{prompt}",
            ),
            stdin_prompt=False,
        )
        # Empty model/effort cleanly drops `--model {model}` and `--effort {effort}`.
        cu_argv, cu_stdin = build_decider_argv(
            argv_spec,
            executable_path="/opt/bin/my-cli",
            prompt="p",
            schema_path=schema_path,
            schema_json=schema_json,
            model=None,
            effort=None,
            timeout_seconds=45,
        )
        self.assertIsNone(cu_stdin)
        self.assertEqual(
            cu_argv,
            ["/opt/bin/my-cli", "--schema", str(schema_path.resolve()), "-p", "p"],
        )

    def test_cli_auto_config_init_and_show(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_home = tmp_path / "state"
            cfg_path = tmp_path / "cfg" / "herdr-commander" / "config.toml"
            env = {
                "XDG_STATE_HOME": str(state_home),
                "HCMD_CONFIG_PATH": str(cfg_path),
                "PATH": os.environ.get("PATH", ""),
            }

            # Before init, `config show` succeeds with exists=False and falls back via auto.
            out_show0 = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_show0),
                mock.patch("herdr_commander.cli.resolve_executable", return_value=None),
            ):
                rc0 = cli_main(["auto", "config", "show", "--json"])
            self.assertEqual(rc0, 0)
            data0 = json.loads(out_show0.getvalue())["data"]
            self.assertFalse(data0["exists"])
            self.assertEqual(data0["effective_decider_launcher"], "claude")
            self.assertEqual(data0["effective_decider_source"], "auto")
            self.assertEqual(data0["rotate_launcher"], "claude")

            # `config init` writes default template.
            out_init = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stdout", out_init),
            ):
                rc1 = cli_main(["auto", "config", "init", "--json"])
            self.assertEqual(rc1, 0)
            data1 = json.loads(out_init.getvalue())["data"]
            self.assertTrue(data1["exists"])
            self.assertTrue(data1["created"])
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), render_default_config_toml())

            # Re-running without --force fails with CONFIG_EXISTS.
            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("herdr_commander.cli.sys.stderr", err_buf),
            ):
                rc_dup = cli_main(["auto", "config", "init", "--json"])
            self.assertEqual(rc_dup, 1)
            self.assertEqual(json.loads(err_buf.getvalue())["error"]["code"], "CONFIG_EXISTS")

    def test_web_ui_config_parsing_env_overrides_and_deep_links(self) -> None:
        cfg = parse_commander_config_text(
            "[web_ui]\n"
            'base_url = "https://dev2.baboon-rudd.ts.net/"\n'
            'view = "chat"\n'
            'machine = "box1"\n',
            config_path="/tmp/config.toml",
        )
        self.assertEqual(cfg.web_ui_base_url, "https://dev2.baboon-rudd.ts.net")
        self.assertEqual(cfg.web_ui_view, "chat")
        self.assertEqual(cfg.web_ui_machine, "box1")

        # Invalid URL scheme and invalid view are rejected.
        with self.assertRaises(CliError) as bad_url:
            parse_commander_config_text(
                '[web_ui]\nbase_url = "ftp://example.com"\n', config_path="/tmp/config.toml"
            )
        self.assertEqual(bad_url.exception.code, "INVALID_CONFIG")
        with self.assertRaises(CliError) as bad_view:
            parse_commander_config_text(
                '[web_ui]\nbase_url = "https://example.com"\nview = "split"\n',
                config_path="/tmp/config.toml",
            )
        self.assertEqual(bad_view.exception.code, "INVALID_CONFIG")

        # Environment overrides and explicit disable via empty HCMD_WEB_UI_BASE_URL.
        base, view, machine = resolve_web_ui_settings(
            cfg,
            {
                "HCMD_WEB_UI_BASE_URL": "https://override.ts.net/",
                "HCMD_WEB_UI_VIEW": "terminal",
                "HCMD_WEB_UI_MACHINE": "",
            },
        )
        self.assertEqual((base, view, machine), ("https://override.ts.net", "terminal", None))
        disabled = resolve_web_ui_settings(cfg, {"HCMD_WEB_UI_BASE_URL": ""})
        self.assertEqual(disabled, (None, "chat", "box1"))

        # Slug mirroring & URL construction.
        self.assertEqual(web_ui_workspace_slug("Herdr Web UI"), "herdr-web-ui")
        self.assertEqual(web_ui_workspace_slug("한글 Space 123"), "space-123")
        self.assertEqual(
            web_ui_workspace_slug("alpha-beta-gamma-delta-epsilon-zeta"),
            "alpha-beta-gamma-delta",
        )
        self.assertEqual(
            build_web_ui_url(
                "https://dev2.baboon-rudd.ts.net",
                workspace_id="w2K",
                label="Herdr Web UI",
                pane_id="w2K:p1",
                view=DEFAULT_WEB_UI_VIEW,
            ),
            "https://dev2.baboon-rudd.ts.net/?ws=w2K-herdr-web-ui&pane=w2K%3Ap1&view=terminal",
        )
        self.assertEqual(
            build_web_ui_url(
                "https://dev2.baboon-rudd.ts.net",
                workspace_id="w2K",
                label="한글",
                pane_id="w2K:p1",
                view="chat",
                machine="box1",
            ),
            "https://dev2.baboon-rudd.ts.net/?machine=box1&ws=w2K&pane=w2K%3Ap1&view=chat",
        )
        self.assertIsNone(build_web_ui_url(None, workspace_id="w1", label="x", pane_id="w1:p1"))


if __name__ == "__main__":
    unittest.main()
