"""TOML configuration and registered script-mode LLM launchers for `herdr-commander`."""

from __future__ import annotations

import os
import re
import tomllib
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .models import (
    AI_SLOT_LAUNCHERS,
    EXIT_CONFIG,
    EXIT_USAGE,
    LEGACY_AY_DEFAULT_MODEL,
    VALID_EFFORT_LEVELS,
    CliError,
)

DEFAULT_DECIDER_LAUNCHER = "auto"
DEFAULT_ROTATE_LAUNCHER = "claude"
DEFAULT_DECIDER_TIMEOUT_SECONDS = 120
DEFAULT_WEB_UI_VIEW = "terminal"
VALID_WEB_UI_VIEWS = ("terminal", "chat")
_WEB_UI_SLUG_MAX = 24
_WEB_UI_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
AUTO_DECIDER_CANDIDATES: tuple[str, ...] = ("claude", "codex", "agy", "ay")
VALID_LLM_PROTOCOLS = ("claude_print", "codex_exec", "ay_print", "argv_json")
VALID_ROTATE_LAUNCHERS = (
    "claude",
    "codex",
    "agy",
    "ai-agent",
    "ai-round",
    "ai-best",
    *AI_SLOT_LAUNCHERS,
    "ay",
)


@dataclass(frozen=True)
class LlmLauncherSpec:
    """Registered non-interactive (`-p` / script-mode) LLM launcher specification."""

    name: str
    protocol: str
    executable: str
    default_model: str | None = None
    default_effort: str | None = None
    extra_args: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    stdin_prompt: bool = False
    builtin: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "protocol": self.protocol,
            "executable": self.executable,
            "default_model": self.default_model,
            "default_effort": self.default_effort,
            "extra_args": list(self.extra_args),
            "command": list(self.command),
            "stdin_prompt": self.stdin_prompt,
            "builtin": self.builtin,
        }


BUILTIN_DECIDER_LAUNCHERS: dict[str, LlmLauncherSpec] = {
    "claude": LlmLauncherSpec(
        name="claude",
        protocol="claude_print",
        executable="claude",
        default_model=None,
        stdin_prompt=True,
        builtin=True,
    ),
    "codex": LlmLauncherSpec(
        name="codex",
        protocol="codex_exec",
        executable="codex",
        default_model=None,
        stdin_prompt=True,
        builtin=True,
    ),
    "agy": LlmLauncherSpec(
        name="agy",
        protocol="ay_print",
        executable="agy",
        default_model=None,
        stdin_prompt=False,
        builtin=True,
    ),
    "ay": LlmLauncherSpec(
        name="ay",
        protocol="ay_print",
        executable="ay",
        default_model=LEGACY_AY_DEFAULT_MODEL,
        stdin_prompt=False,
        builtin=True,
    ),
    "ai-round": LlmLauncherSpec(
        name="ai-round",
        protocol="claude_print",
        executable="ai-round",
        default_model=None,
        stdin_prompt=True,
        builtin=True,
    ),
    "ai-best": LlmLauncherSpec(
        name="ai-best",
        protocol="claude_print",
        executable="ai-best",
        default_model=None,
        stdin_prompt=True,
        builtin=True,
    ),
    "ai-agent": LlmLauncherSpec(
        name="ai-agent",
        protocol="claude_print",
        executable="ai-agent",
        default_model=None,
        stdin_prompt=True,
        builtin=True,
    ),
    **{
        name: LlmLauncherSpec(
            name=name,
            protocol="claude_print",
            executable=name,
            default_model=None,
            stdin_prompt=True,
            builtin=True,
        )
        for name in AI_SLOT_LAUNCHERS
    },
}


@dataclass(frozen=True)
class CommanderConfig:
    """Resolved `herdr-commander` configuration from TOML and built-in defaults."""

    config_path: str
    exists: bool
    decider_launcher: str = DEFAULT_DECIDER_LAUNCHER
    decider_model: str | None = None
    decider_effort: str | None = None
    decider_timeout_seconds: int = DEFAULT_DECIDER_TIMEOUT_SECONDS
    rotate_launcher: str = DEFAULT_ROTATE_LAUNCHER
    rotate_model: str | None = None
    rotate_effort: str | None = None
    check_launcher: str | None = None
    check_model: str | None = None
    check_effort: str | None = None
    check_timeout_seconds: int | None = None
    launchers: dict[str, LlmLauncherSpec] | None = None
    web_ui_base_url: str | None = None
    web_ui_view: str = DEFAULT_WEB_UI_VIEW
    web_ui_machine: str | None = None

    def resolved_launchers(self) -> dict[str, LlmLauncherSpec]:
        if self.launchers is None:
            return dict(BUILTIN_DECIDER_LAUNCHERS)
        return dict(self.launchers)

    def to_dict(self) -> dict[str, Any]:
        launchers = self.resolved_launchers()
        return {
            "config_path": self.config_path,
            "exists": self.exists,
            "decider_launcher": self.decider_launcher,
            "decider_model": self.decider_model,
            "decider_effort": self.decider_effort,
            "decider_timeout_seconds": self.decider_timeout_seconds,
            "rotate_launcher": self.rotate_launcher,
            "rotate_model": self.rotate_model,
            "rotate_effort": self.rotate_effort,
            "check_launcher": self.check_launcher,
            "check_model": self.check_model,
            "check_effort": self.check_effort,
            "check_timeout_seconds": self.check_timeout_seconds,
            "web_ui_base_url": self.web_ui_base_url,
            "web_ui_view": self.web_ui_view,
            "web_ui_machine": self.web_ui_machine,
            "launchers": {name: spec.to_dict() for name, spec in sorted(launchers.items())},
        }


def resolve_config_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve `config.toml` path (`HCMD_CONFIG_PATH` or `XDG_CONFIG_HOME/herdr-commander`)."""
    source = env if env is not None else os.environ
    explicit = source.get("HCMD_CONFIG_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    config_home = source.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    return Path(config_home).expanduser() / "herdr-commander" / "config.toml"


def _opt_nonempty_str(
    mapping: Mapping[str, Any],
    key: str,
    *,
    section: str,
    config_path: str,
) -> str | None:
    if key not in mapping:
        return None
    val = mapping[key]
    if not isinstance(val, str):
        raise CliError(
            "INVALID_CONFIG",
            f"[{section}].{key} in {config_path} must be a string.",
            f"Fix `{key}` in {config_path} and retry.",
            exit_code=EXIT_CONFIG,
        )
    cleaned = val.strip()
    return cleaned or None


def _str_tuple(
    mapping: Mapping[str, Any],
    key: str,
    *,
    section: str,
    config_path: str,
) -> tuple[str, ...]:
    if key not in mapping:
        return ()
    raw = mapping[key]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise CliError(
            "INVALID_CONFIG",
            f"[{section}].{key} in {config_path} must be a list of strings.",
            f"Fix `{key}` in {config_path} and retry.",
            exit_code=EXIT_CONFIG,
        )
    return tuple(item for item in raw if item != "")


def parse_commander_config_text(
    text: str,
    *,
    config_path: str,
    exists: bool = True,
) -> CommanderConfig:
    """Parse and validate `herdr-commander` TOML configuration text."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CliError(
            "INVALID_CONFIG",
            f"Failed to parse {config_path}: {exc}",
            f"Fix TOML syntax errors in {config_path} and retry.",
            exit_code=EXIT_CONFIG,
        ) from exc

    if not isinstance(raw, Mapping):
        raise CliError(
            "INVALID_CONFIG",
            f"Config root in {config_path} must be a TOML table.",
            f"Check {config_path} formatting.",
            exit_code=EXIT_CONFIG,
        )

    llm_raw = raw.get("llm")
    if llm_raw is None:
        llm_tbl: Mapping[str, Any] = {}
    elif isinstance(llm_raw, Mapping):
        llm_tbl = llm_raw
    else:
        raise CliError(
            "INVALID_CONFIG",
            f"[llm] in {config_path} must be a TOML table.",
            f"Fix `[llm]` in {config_path}.",
            exit_code=EXIT_CONFIG,
        )

    launchers = dict(BUILTIN_DECIDER_LAUNCHERS)
    raw_launchers = llm_tbl.get("launchers")
    if raw_launchers is not None:
        if not isinstance(raw_launchers, Mapping):
            raise CliError(
                "INVALID_CONFIG",
                f"[llm.launchers] in {config_path} must be a TOML table.",
                f"Fix `[llm.launchers]` in {config_path}.",
                exit_code=EXIT_CONFIG,
            )
        for raw_name, entry in raw_launchers.items():
            name = str(raw_name).strip()
            section = f"llm.launchers.{name}"
            if not name:
                raise CliError(
                    "INVALID_CONFIG",
                    f"Launcher name in [llm.launchers] ({config_path}) cannot be empty.",
                    f"Give every `[llm.launchers.<name>]` table a non-empty name in {config_path}.",
                    exit_code=EXIT_CONFIG,
                )
            if not isinstance(entry, Mapping):
                raise CliError(
                    "INVALID_CONFIG",
                    f"[{section}] in {config_path} must be a TOML table.",
                    f"Fix `[{section}]` in {config_path}.",
                    exit_code=EXIT_CONFIG,
                )

            base = launchers.get(name)
            protocol = _opt_nonempty_str(
                entry, "protocol", section=section, config_path=config_path
            )
            if protocol is None:
                protocol = base.protocol if base is not None else "argv_json"
            if protocol not in VALID_LLM_PROTOCOLS:
                valid = ", ".join(VALID_LLM_PROTOCOLS)
                raise CliError(
                    "INVALID_CONFIG",
                    f"[{section}].protocol in {config_path} has unsupported value {protocol!r}.",
                    f"Use one of: {valid}.",
                    exit_code=EXIT_CONFIG,
                )

            command = _str_tuple(entry, "command", section=section, config_path=config_path)
            if not command and base is not None:
                command = base.command

            executable = _opt_nonempty_str(
                entry, "executable", section=section, config_path=config_path
            )
            if executable is None:
                if command:
                    executable = command[0]
                elif base is not None:
                    executable = base.executable
                else:
                    executable = name

            if protocol == "argv_json" and not command:
                raise CliError(
                    "INVALID_CONFIG",
                    f"[{section}] uses protocol='argv_json' without a non-empty `command` array.",
                    f'Add `command = ["{executable}", ...]` under `[{section}]`.',
                    exit_code=EXIT_CONFIG,
                )

            default_model = (
                _opt_nonempty_str(entry, "default_model", section=section, config_path=config_path)
                if "default_model" in entry
                else (base.default_model if base is not None else None)
            )
            default_effort = (
                _opt_nonempty_str(entry, "default_effort", section=section, config_path=config_path)
                if "default_effort" in entry
                else (base.default_effort if base is not None else None)
            )
            if default_effort is not None and default_effort not in VALID_EFFORT_LEVELS:
                raise CliError(
                    "INVALID_CONFIG",
                    f"[{section}].default_effort must be one of "
                    f"{', '.join(VALID_EFFORT_LEVELS)}, got {default_effort!r}.",
                    f"Fix `default_effort` in [{section}].",
                    exit_code=EXIT_CONFIG,
                )

            extra_args = (
                _str_tuple(entry, "extra_args", section=section, config_path=config_path)
                if "extra_args" in entry
                else (base.extra_args if base is not None else ())
            )
            if "stdin_prompt" in entry:
                raw_stdin = entry["stdin_prompt"]
                if not isinstance(raw_stdin, bool):
                    raise CliError(
                        "INVALID_CONFIG",
                        f"[{section}].stdin_prompt in {config_path} must be a boolean.",
                        f"Set `stdin_prompt = true` or `false` in [{section}].",
                        exit_code=EXIT_CONFIG,
                    )
                stdin_prompt = raw_stdin
            elif base is not None:
                stdin_prompt = base.stdin_prompt
            else:
                stdin_prompt = protocol in {"claude_print", "codex_exec"}

            launchers[name] = LlmLauncherSpec(
                name=name,
                protocol=protocol,
                executable=executable,
                default_model=default_model,
                default_effort=default_effort,
                extra_args=extra_args,
                command=command,
                stdin_prompt=stdin_prompt,
                builtin=(base.builtin if base is not None else False),
            )

    decider_launcher = (
        _opt_nonempty_str(llm_tbl, "decider_launcher", section="llm", config_path=config_path)
        or DEFAULT_DECIDER_LAUNCHER
    )
    if decider_launcher != "auto" and decider_launcher not in launchers:
        valid = ", ".join(["auto", *sorted(launchers)])
        raise CliError(
            "INVALID_CONFIG",
            f"[llm].decider_launcher {decider_launcher!r} in {config_path} is not registered.",
            (
                f"Choose a registered launcher ({valid}) or define "
                f"`[llm.launchers.{decider_launcher}]`."
            ),
            exit_code=EXIT_CONFIG,
        )

    decider_model = _opt_nonempty_str(
        llm_tbl, "decider_model", section="llm", config_path=config_path
    )
    decider_effort = _opt_nonempty_str(
        llm_tbl, "decider_effort", section="llm", config_path=config_path
    )
    if decider_effort is not None and decider_effort not in VALID_EFFORT_LEVELS:
        raise CliError(
            "INVALID_CONFIG",
            f"[llm].decider_effort must be one of {', '.join(VALID_EFFORT_LEVELS)}, "
            f"got {decider_effort!r}.",
            f"Fix `decider_effort` in {config_path}.",
            exit_code=EXIT_CONFIG,
        )

    decider_timeout_seconds = DEFAULT_DECIDER_TIMEOUT_SECONDS
    if "decider_timeout_seconds" in llm_tbl:
        raw_to = llm_tbl["decider_timeout_seconds"]
        if isinstance(raw_to, bool) or not isinstance(raw_to, int) or raw_to <= 0:
            raise CliError(
                "INVALID_CONFIG",
                f"[llm].decider_timeout_seconds in {config_path} must be a positive integer.",
                f"Set e.g. `decider_timeout_seconds = 120` in {config_path}.",
                exit_code=EXIT_CONFIG,
            )
        decider_timeout_seconds = raw_to

    rotate_launcher = (
        _opt_nonempty_str(llm_tbl, "rotate_launcher", section="llm", config_path=config_path)
        or DEFAULT_ROTATE_LAUNCHER
    )
    if rotate_launcher not in VALID_ROTATE_LAUNCHERS:
        raise CliError(
            "INVALID_CONFIG",
            f"[llm].rotate_launcher {rotate_launcher!r} in {config_path} is unsupported.",
            f"Choose one of: {', '.join(VALID_ROTATE_LAUNCHERS)}.",
            exit_code=EXIT_CONFIG,
        )

    rotate_model = _opt_nonempty_str(
        llm_tbl, "rotate_model", section="llm", config_path=config_path
    )
    rotate_effort = _opt_nonempty_str(
        llm_tbl, "rotate_effort", section="llm", config_path=config_path
    )
    if rotate_effort is not None and rotate_effort not in VALID_EFFORT_LEVELS:
        raise CliError(
            "INVALID_CONFIG",
            f"[llm].rotate_effort must be one of {', '.join(VALID_EFFORT_LEVELS)}, "
            f"got {rotate_effort!r}.",
            f"Fix `rotate_effort` in {config_path}.",
            exit_code=EXIT_CONFIG,
        )

    check_launcher = _opt_nonempty_str(
        llm_tbl, "check_launcher", section="llm", config_path=config_path
    )
    if check_launcher is not None and check_launcher != "auto" and check_launcher not in launchers:
        valid = ", ".join(["auto", *sorted(launchers)])
        raise CliError(
            "INVALID_CONFIG",
            f"[llm].check_launcher {check_launcher!r} in {config_path} is not registered.",
            (
                f"Choose a registered launcher ({valid}) or define "
                f"`[llm.launchers.{check_launcher}]`."
            ),
            exit_code=EXIT_CONFIG,
        )
    check_model = _opt_nonempty_str(llm_tbl, "check_model", section="llm", config_path=config_path)
    check_effort = _opt_nonempty_str(
        llm_tbl, "check_effort", section="llm", config_path=config_path
    )
    if check_effort is not None and check_effort not in VALID_EFFORT_LEVELS:
        raise CliError(
            "INVALID_CONFIG",
            f"[llm].check_effort must be one of {', '.join(VALID_EFFORT_LEVELS)}, "
            f"got {check_effort!r}.",
            f"Fix `check_effort` in {config_path}.",
            exit_code=EXIT_CONFIG,
        )
    check_timeout_seconds: int | None = None
    if "check_timeout_seconds" in llm_tbl:
        raw_cto = llm_tbl["check_timeout_seconds"]
        if isinstance(raw_cto, bool) or not isinstance(raw_cto, int) or raw_cto <= 0:
            raise CliError(
                "INVALID_CONFIG",
                f"[llm].check_timeout_seconds in {config_path} must be a positive integer.",
                f"Set e.g. `check_timeout_seconds = 120` in {config_path}.",
                exit_code=EXIT_CONFIG,
            )
        check_timeout_seconds = raw_cto

    web_raw = raw.get("web_ui")
    if web_raw is None:
        web_tbl: Mapping[str, Any] = {}
    elif isinstance(web_raw, Mapping):
        web_tbl = web_raw
    else:
        raise CliError(
            "INVALID_CONFIG",
            f"[web_ui] in {config_path} must be a TOML table.",
            f"Fix `[web_ui]` in {config_path}.",
            exit_code=EXIT_CONFIG,
        )

    web_ui_base_url = _opt_nonempty_str(
        web_tbl, "base_url", section="web_ui", config_path=config_path
    )
    if web_ui_base_url is not None:
        web_ui_base_url = _validate_web_ui_base_url(
            web_ui_base_url, source=f"[web_ui].base_url in {config_path}"
        )

    web_ui_view = (
        _opt_nonempty_str(web_tbl, "view", section="web_ui", config_path=config_path)
        or DEFAULT_WEB_UI_VIEW
    )
    if web_ui_view not in VALID_WEB_UI_VIEWS:
        raise CliError(
            "INVALID_CONFIG",
            f"[web_ui].view must be one of {', '.join(VALID_WEB_UI_VIEWS)}, got {web_ui_view!r}.",
            f"Fix `view` in {config_path}.",
            exit_code=EXIT_CONFIG,
        )

    web_ui_machine = _opt_nonempty_str(
        web_tbl, "machine", section="web_ui", config_path=config_path
    )

    return CommanderConfig(
        config_path=config_path,
        exists=exists,
        decider_launcher=decider_launcher,
        decider_model=decider_model,
        decider_effort=decider_effort,
        decider_timeout_seconds=decider_timeout_seconds,
        rotate_launcher=rotate_launcher,
        rotate_model=rotate_model,
        rotate_effort=rotate_effort,
        check_launcher=check_launcher,
        check_model=check_model,
        check_effort=check_effort,
        check_timeout_seconds=check_timeout_seconds,
        launchers=launchers,
        web_ui_base_url=web_ui_base_url,
        web_ui_view=web_ui_view,
        web_ui_machine=web_ui_machine,
    )


def load_commander_config(
    env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
) -> CommanderConfig:
    """Load `herdr-commander` TOML config, returning defaults when missing."""
    target = config_path or resolve_config_path(env)
    if not target.exists():
        return CommanderConfig(
            config_path=str(target),
            exists=False,
            launchers=dict(BUILTIN_DECIDER_LAUNCHERS),
        )
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(
            "INVALID_CONFIG",
            f"Could not read {target}: {exc}",
            f"Verify permissions on {target} and retry.",
            exit_code=EXIT_CONFIG,
        ) from exc
    return parse_commander_config_text(text, config_path=str(target), exists=True)


def resolve_decider_selection(
    cfg: CommanderConfig,
    *,
    cli_launcher: str | None = None,
    stored_launcher: str | None = None,
    cli_model: str | None = None,
    stored_model: str | None = None,
    cli_effort: str | None = None,
    env: Mapping[str, str] | None = None,
    executable_resolver: Callable[[str], str | None] | None = None,
) -> tuple[LlmLauncherSpec, str | None, str | None, str]:
    """Resolve effective script-mode launcher, model, effort, and launcher source."""
    env_map = env if env is not None else os.environ
    launchers = cfg.resolved_launchers()

    env_launcher = env_map.get("HCMD_DECIDE_LAUNCHER", "").strip() or None
    if cli_launcher is not None and cli_launcher.strip():
        chosen_name = cli_launcher.strip()
        source = "cli"
    elif env_launcher is not None:
        chosen_name = env_launcher
        source = "env"
    elif stored_launcher is not None and stored_launcher.strip():
        chosen_name = stored_launcher.strip()
        source = "auto_db"
    else:
        chosen_name = cfg.decider_launcher
        source = "config" if cfg.exists else "default"

    if chosen_name == "auto":
        detected: str | None = None
        if executable_resolver is not None:
            for cand_name in AUTO_DECIDER_CANDIDATES:
                cand_spec = launchers.get(cand_name)
                if cand_spec is not None and executable_resolver(cand_spec.executable):
                    detected = cand_name
                    break
        spec = launchers[detected or "claude"]
        source = "auto"
    else:
        spec = launchers.get(chosen_name)
        if spec is None:
            valid = ", ".join(["auto", *sorted(launchers)])
            raise CliError(
                "INVALID_LAUNCHER",
                f"Unknown decider launcher {chosen_name!r}.",
                f"Choose one of: {valid}, or register `[llm.launchers.{chosen_name}]` in "
                f"{cfg.config_path}.",
                exit_code=EXIT_USAGE,
            )

    clean_cli_model = (
        cli_model.strip() if isinstance(cli_model, str) and cli_model.strip() else None
    )
    env_model = env_map.get("HCMD_DECIDE_MODEL", "").strip() or None
    clean_stored_model = (
        stored_model.strip() if isinstance(stored_model, str) and stored_model.strip() else None
    )
    # Never leak the legacy SQLite default `ay` model or a different launcher's stored model
    # onto the selected launcher unless explicitly requested via CLI/env or matching launcher.
    clean_stored_launcher = (
        stored_launcher.strip()
        if isinstance(stored_launcher, str) and stored_launcher.strip()
        else None
    )
    stale_ay_default = (
        spec.name != "ay"
        and clean_stored_model == LEGACY_AY_DEFAULT_MODEL
        and clean_stored_launcher != spec.name
    )
    stored_for_other_launcher = (
        clean_stored_launcher is not None and clean_stored_launcher != spec.name
    )
    if clean_cli_model is not None:
        resolved_model: str | None = clean_cli_model
    elif env_model is not None:
        resolved_model = env_model
    elif clean_stored_model is not None and not stale_ay_default and not stored_for_other_launcher:
        resolved_model = clean_stored_model
    elif cfg.decider_model is not None and chosen_name == cfg.decider_launcher:
        resolved_model = cfg.decider_model
    else:
        resolved_model = spec.default_model

    clean_cli_effort = (
        cli_effort.strip() if isinstance(cli_effort, str) and cli_effort.strip() else None
    )
    env_effort = env_map.get("HCMD_DECIDE_EFFORT", "").strip() or None
    if clean_cli_effort is not None:
        resolved_effort: str | None = clean_cli_effort
    elif env_effort is not None:
        resolved_effort = env_effort
    elif cfg.decider_effort is not None and chosen_name == cfg.decider_launcher:
        resolved_effort = cfg.decider_effort
    else:
        resolved_effort = spec.default_effort

    return spec, resolved_model, resolved_effort, source


def resolve_check_selection(
    cfg: CommanderConfig,
    *,
    cli_launcher: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_timeout: int | None = None,
    env: Mapping[str, str] | None = None,
    executable_resolver: Callable[[str], str | None] | None = None,
) -> tuple[LlmLauncherSpec, str | None, str | None, int, str]:
    """Resolve the `hcmd check` launcher, model, effort, timeout, and launcher source.

    Precedence: CLI flag > `HCMD_CHECK_*` env > `[llm].check_*` > `[llm].decider_*` > auto.
    """
    env_map = env if env is not None else os.environ
    launchers = cfg.resolved_launchers()

    def _clean(value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    env_launcher = _clean(env_map.get("HCMD_CHECK_LAUNCHER"))
    if _clean(cli_launcher) is not None:
        chosen_name, source = str(_clean(cli_launcher)), "cli"
    elif env_launcher is not None:
        chosen_name, source = env_launcher, "env"
    elif cfg.check_launcher is not None:
        chosen_name, source = cfg.check_launcher, "config"
    else:
        chosen_name = cfg.decider_launcher
        source = "config" if cfg.exists else "default"
    # Model/effort set for the decider only apply when check falls back to the decider launcher.
    inherits_decider = chosen_name == cfg.decider_launcher and cfg.check_launcher is None

    if chosen_name == "auto":
        detected: str | None = None
        if executable_resolver is not None:
            for cand_name in AUTO_DECIDER_CANDIDATES:
                cand_spec = launchers.get(cand_name)
                if cand_spec is not None and executable_resolver(cand_spec.executable):
                    detected = cand_name
                    break
        spec = launchers[detected or "claude"]
        source = "auto"
    else:
        found = launchers.get(chosen_name)
        if found is None:
            valid = ", ".join(["auto", *sorted(launchers)])
            raise CliError(
                "INVALID_LAUNCHER",
                f"Unknown check launcher {chosen_name!r}.",
                f"Choose one of: {valid}, or register `[llm.launchers.{chosen_name}]` in "
                f"{cfg.config_path}.",
                exit_code=EXIT_USAGE,
            )
        spec = found

    model = (
        _clean(cli_model)
        or _clean(env_map.get("HCMD_CHECK_MODEL"))
        or cfg.check_model
        or (cfg.decider_model if inherits_decider else None)
        or spec.default_model
    )
    effort = (
        _clean(cli_effort)
        or _clean(env_map.get("HCMD_CHECK_EFFORT"))
        or cfg.check_effort
        or (cfg.decider_effort if inherits_decider else None)
        or spec.default_effort
    )
    if effort is not None and effort not in VALID_EFFORT_LEVELS:
        raise CliError(
            "INVALID_EFFORT",
            f"Unsupported check effort {effort!r}.",
            f"Choose one of: {', '.join(VALID_EFFORT_LEVELS)}.",
            exit_code=EXIT_USAGE,
        )
    timeout = cli_timeout or cfg.check_timeout_seconds or cfg.decider_timeout_seconds
    return spec, model, effort, int(timeout), source


def _expand_argv_template(
    command: Sequence[str],
    *,
    executable_path: str,
    placeholders: Mapping[str, str],
    model: str | None,
    effort: str | None,
) -> list[str]:
    argv: list[str] = []
    for idx, raw_token in enumerate(command):
        token = executable_path if idx == 0 else raw_token
        if "{model}" in token and not model:
            if token == "{model}" and argv and argv[-1] in {"--model", "-m"}:
                argv.pop()
            continue
        if "{effort}" in token and not effort:
            if token == "{effort}" and argv and argv[-1] in {"--effort", "-e"}:
                argv.pop()
            continue
        rendered = token
        for key, value in placeholders.items():
            rendered = rendered.replace(f"{{{key}}}", value)
        argv.append(rendered)
    return argv


def build_decider_argv(
    spec: LlmLauncherSpec,
    *,
    executable_path: str,
    prompt: str,
    schema_path: Path,
    schema_json: str,
    model: str | None,
    effort: str | None,
    timeout_seconds: int,
    output_file: Path | None = None,
) -> tuple[list[str], str | None]:
    """Build argv and optional stdin payload for a 1-shot script-mode LLM decider call."""
    if spec.protocol == "ay_print":
        argv = [executable_path]
        if model:
            argv.extend(["--model", model])
        if effort:
            argv.extend(["--effort", effort])
        argv.extend(
            [
                "--output-format",
                "json",
                "--json-schema",
                str(schema_path.resolve()),
                "--disable-slash-commands",
                "--print-timeout",
                f"{int(timeout_seconds)}s",
                *spec.extra_args,
                f"--print={prompt}",
            ]
        )
        return argv, None

    if spec.protocol == "claude_print":
        argv = [executable_path, "-p"]
        if model:
            argv.extend(["--model", model])
        if effort:
            argv.extend(["--effort", effort])
        argv.extend(
            [
                "--output-format",
                "json",
                "--json-schema",
                schema_json,
                "--no-session-persistence",
                "--disable-slash-commands",
                "--tools",
                "",
                *spec.extra_args,
            ]
        )
        return argv, prompt

    if spec.protocol == "codex_exec":
        argv = [
            executable_path,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--output-schema",
            str(schema_path.resolve()),
        ]
        if output_file is not None:
            argv.extend(["--output-last-message", str(output_file.resolve())])
        if model:
            argv.extend(["--model", model])
        argv.extend([*spec.extra_args, "-"])
        return argv, prompt

    if spec.protocol == "argv_json":
        placeholders = {
            "prompt": prompt,
            "schema_path": str(schema_path.resolve()),
            "schema_json": schema_json,
            "model": model or "",
            "effort": effort or "",
            "timeout": str(int(timeout_seconds)),
        }
        argv = _expand_argv_template(
            spec.command,
            executable_path=executable_path,
            placeholders=placeholders,
            model=model,
            effort=effort,
        )
        if spec.extra_args:
            argv.extend(spec.extra_args)
        return argv, (prompt if spec.stdin_prompt else None)

    raise CliError(
        "INVALID_CONFIG",
        f"Unsupported LLM protocol {spec.protocol!r} on launcher {spec.name!r}.",
        f"Choose one of: {', '.join(VALID_LLM_PROTOCOLS)}.",
        exit_code=EXIT_CONFIG,
    )


def render_default_config_toml() -> str:
    """Return an annotated default `~/.config/herdr-commander/config.toml` template."""
    return (
        "# herdr-commander configuration\n"
        "# Stored separately from ~/.config/herdr/config.toml (herdr config check rejects\n"
        "# unknown sections). Override path via HCMD_CONFIG_PATH.\n\n"
        "[llm]\n"
        "# Non-interactive (-p / script-mode) launcher used by the 10-minute auto-decider.\n"
        '# "auto" probes installed CLIs in order: claude -> codex -> agy -> ay.\n'
        '# Built-in: "auto", "claude", "codex", "agy", "ay", "ai-round", "ai-best", "ai-agent", '
        '"ai0".."ai9".\n'
        'decider_launcher = "auto"\n'
        "# Optional model/effort override for the decider launcher (omit for launcher default).\n"
        '# decider_model = "sonnet"\n'
        '# decider_effort = "medium"\n'
        "decider_timeout_seconds = 120\n\n"
        "# Default launcher used by `hcmd rotate` when --launcher / HCMD_ROTATE_LAUNCHER\n"
        "# and previous handoff state do not specify one.\n"
        'rotate_launcher = "claude"\n'
        '# rotate_model = "sonnet"\n'
        '# rotate_effort = "medium"\n\n'
        "# Toolless 1-shot launcher used by `hcmd check` (defaults to decider_launcher).\n"
        '# check_launcher = "claude"\n'
        '# check_model = "sonnet"\n'
        '# check_effort = "low"\n'
        "# check_timeout_seconds = 120\n\n"
        "# Register custom script-mode (-p) launchers or override built-in defaults:\n"
        "# [llm.launchers.claude-haiku]\n"
        '# protocol = "claude_print"\n'
        '# executable = "claude"\n'
        '# default_model = "haiku"\n'
        '# extra_args = ["--max-turns", "1"]\n'
        "#\n"
        "# [llm.launchers.custom-print]\n"
        '# protocol = "argv_json"\n'
        '# executable = "my-llm-cli"\n'
        '# command = ["my-llm-cli", "-p", "{prompt}", "--json-schema", "{schema_path}"]\n'
        "# stdin_prompt = false\n\n"
        "# [web_ui]\n"
        "# Base URL of Herdr Web UI (e.g., Tailscale Serve HTTPS URL) for clickable pane links.\n"
        '# base_url = "https://dev2.baboon-rudd.ts.net"\n'
        '# Default view opened by deep links: "terminal" or "chat".\n'
        '# view = "terminal"\n'
        "# Optional machine id for remote machines (omit for local).\n"
        '# machine = "local"\n'
    )


def _validate_web_ui_base_url(value: str, *, source: str) -> str:
    cleaned = value.strip().rstrip("/")
    if not (cleaned.startswith("http://") or cleaned.startswith("https://")) or len(cleaned) <= 8:
        raise CliError(
            "INVALID_CONFIG",
            f"{source} must start with http:// or https://, got {value!r}.",
            "Set a valid Web UI URL such as https://host.ts.net.",
            exit_code=EXIT_CONFIG,
        )
    return cleaned


def resolve_web_ui_settings(
    cfg: CommanderConfig,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str, str | None]:
    """Resolve effective `(base_url, view, machine)` with `HCMD_WEB_UI_*` overrides."""
    source = env if env is not None else os.environ
    if "HCMD_WEB_UI_BASE_URL" in source:
        raw_base = source["HCMD_WEB_UI_BASE_URL"].strip()
        base_url = (
            _validate_web_ui_base_url(raw_base, source="HCMD_WEB_UI_BASE_URL") if raw_base else None
        )
    else:
        base_url = cfg.web_ui_base_url

    raw_view = source.get("HCMD_WEB_UI_VIEW", "").strip()
    view = raw_view or cfg.web_ui_view or DEFAULT_WEB_UI_VIEW
    if view not in VALID_WEB_UI_VIEWS:
        raise CliError(
            "INVALID_CONFIG",
            f"Web UI view must be one of {', '.join(VALID_WEB_UI_VIEWS)}, got {view!r}.",
            "Set HCMD_WEB_UI_VIEW or [web_ui].view to 'terminal' or 'chat'.",
            exit_code=EXIT_CONFIG,
        )

    if "HCMD_WEB_UI_MACHINE" in source:
        machine = source["HCMD_WEB_UI_MACHINE"].strip() or None
    else:
        machine = cfg.web_ui_machine

    return base_url, view, machine


def web_ui_workspace_slug(label: str | None) -> str:
    """Mirror `herdr-web-ui`'s `slugOf()` helper for safe workspace deep links."""
    normalized = unicodedata.normalize("NFKD", label or "")
    stripped = "".join(ch for ch in normalized if not unicodedata.combining(ch)).lower()
    words = _WEB_UI_SLUG_NON_ALNUM_RE.sub("-", stripped).strip("-")
    if len(words) <= _WEB_UI_SLUG_MAX:
        return words
    cut = words[: _WEB_UI_SLUG_MAX + 1]
    end = cut.rfind("-")
    bounded = cut[:end] if end > _WEB_UI_SLUG_MAX // 2 else words[:_WEB_UI_SLUG_MAX]
    return bounded.rstrip("-")


def build_web_ui_url(
    base_url: str | None,
    *,
    workspace_id: str,
    label: str | None = None,
    pane_id: str | None = None,
    view: str = DEFAULT_WEB_UI_VIEW,
    machine: str | None = None,
) -> str | None:
    """Build a canonical Herdr Web UI deep link (`/?ws=...&pane=...&view=...`)."""
    if not base_url or not workspace_id:
        return None
    slug = web_ui_workspace_slug(label)
    ws_param = f"{workspace_id}-{slug}" if slug else workspace_id
    params: list[tuple[str, str]] = []
    if machine and machine != "local":
        params.append(("machine", machine))
    params.append(("ws", ws_param))
    if pane_id:
        params.append(("pane", pane_id))
        if view in VALID_WEB_UI_VIEWS:
            params.append(("view", view))
    return f"{base_url.rstrip('/')}/?{urlencode(params)}"


__all__ = [
    "AUTO_DECIDER_CANDIDATES",
    "BUILTIN_DECIDER_LAUNCHERS",
    "CommanderConfig",
    "DEFAULT_DECIDER_LAUNCHER",
    "DEFAULT_DECIDER_TIMEOUT_SECONDS",
    "DEFAULT_ROTATE_LAUNCHER",
    "DEFAULT_WEB_UI_VIEW",
    "LlmLauncherSpec",
    "VALID_LLM_PROTOCOLS",
    "VALID_ROTATE_LAUNCHERS",
    "VALID_WEB_UI_VIEWS",
    "build_decider_argv",
    "build_web_ui_url",
    "load_commander_config",
    "parse_commander_config_text",
    "render_default_config_toml",
    "resolve_config_path",
    "resolve_check_selection",
    "resolve_decider_selection",
    "resolve_web_ui_settings",
    "web_ui_workspace_slug",
]
