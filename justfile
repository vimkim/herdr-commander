ARCHIFY := env("ARCHIFY", env("HOME") + "/.agents/skills/archify")

mod hcmd
mod daemon

# Show available recipes.
default:
    @just --list --list-submodules

alias install := sync

# Install CLI tools and copy bundled skills from main.
sync:
    @scripts/require-main-checkout.sh
    just hcmd::install
    "{{just_executable()}}" install-skills

alias install-skill := install-skills

# Install bundled skills (copy to ~/.agents/skills and link for Claude, Codex, and Antigravity).
install-skills:
    scripts/install-skills.sh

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
