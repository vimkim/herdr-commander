#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
archify_dir="${ARCHIFY:-$HOME/.agents/skills/archify}"
tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir:?}" "${repo_root}/.archify"' EXIT

if [ -z "${ARCHIFY_CHROME:-}" ]; then
    for candidate in \
        "$HOME"/.cache/ms-playwright/chromium-*/chrome-linux64/chrome \
        "$HOME"/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell; do
        if [ -x "$candidate" ]; then
            export ARCHIFY_CHROME="$candidate"
            break
        fi
    done
fi

render_one() {
    local slug="$1"
    local src="${repo_root}/assets/readme/source/${slug}.json"
    local html="${tmp_dir}/${slug}.html"
    node "${archify_dir}/bin/archify.mjs" finalize architecture "$src" "$html" \
        --repo-root "$repo_root" --quality showcase --json
    rm -f "${repo_root}/assets/readme/${slug}-light.svg" "${repo_root}/assets/readme/${slug}-dark.svg"
    node "${archify_dir}/bin/export-svg.mjs" "$html" "${repo_root}/assets/readme/${slug}-light.svg" light
    node "${archify_dir}/bin/export-svg.mjs" "$html" "${repo_root}/assets/readme/${slug}-dark.svg" dark
}

render_one "how-it-works"
render_one "auto-mode"
