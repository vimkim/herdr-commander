host := env_var_or_default("HOST", "0.0.0.0")
dev2_host := "192.168.4.2"
port := env_var_or_default("PORT", "8776")
web_unit := "herdr-commander-web.service"
ARCHIFY := env("ARCHIFY", env("HOME") + "/.agents/skills/archify")

mod hcmd
mod daemon

# Show available recipes.
[private]
default:
    @just --list --list-submodules

alias install := sync

# Install CLI tools and skills from main and restart active services.
sync:
    scripts/sync.sh

alias install-skill := install-skills

# Install bundled skills (copy to ~/.agents/skills and link for Claude, Codex, and Antigravity).
install-skills:
    scripts/install-skills.sh

# Serve the hcmd auto status website in the foreground on 0.0.0.0.
serve:
    exec uv run --locked hcmd-web --host {{host}} --port {{port}}

# Serve the hcmd auto status website in the foreground on 192.168.4.2 (used by systemd).
serve-dev2:
    exec uv run --locked hcmd-web --host {{dev2_host}} --port {{port}}

# Render and register the web systemd user unit without starting it.
setup:
    scripts/setup-web-unit.sh {{port}}

# Ensure the 0o600 web write-auth token file exists without printing the secret.
init-token:
    uv run --locked hcmd-web --init-token

# Check prerequisites, bind address, port, docs, and systemd unit for the status website.
doctor:
    scripts/doctor-web.sh {{dev2_host}} {{port}}

# Start the status website now and enable it at boot.
up:
    systemctl --user enable --now {{web_unit}}

# Stop the status website and disable it at boot.
down:
    systemctl --user disable --now {{web_unit}}

# Restart the status website service.
restart:
    systemctl --user restart {{web_unit}}

# Inspect the status website service and HTTP health without mutating state.
status:
    @scripts/status-web.sh {{dev2_host}} {{port}} {{web_unit}}

# Follow live journald logs for the status website service.
logs:
    journalctl --user -f -u {{web_unit}}

# Rebuild docs/architecture.html from docs/architecture.archify.md.
docs:
    ARCHIFY="{{ARCHIFY}}" scripts/build-docs.sh

# Check lint and formatting.
lint:
    uv run ruff check .
    uv run ruff format --check .

# Auto-fix lint and formatting.
fmt:
    uv run ruff check --fix .
    uv run ruff format .

# Run unit and CLI contract tests.
test:
    uv run python -m unittest discover -s tests -v

# Build distribution artifacts.
build:
    uv build

# Regenerate code-backed README Archify diagrams (light/dark SVGs).
readme-diagrams:
    ARCHIFY="{{ARCHIFY}}" ./scripts/render-readme-diagrams.sh

# Run all verification checks.
check: lint test build
