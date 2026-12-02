# Manage the zero-token Herdr auto-mode watcher & 10-minute reporter daemon (systemd --user).

[private]
default:
    @just --list daemon

# Render ~/.config/systemd/user/herdr-commander-auto.service idempotently without starting it.
setup:
    #!/usr/bin/env bash
    set -euo pipefail
    hcmd_bin="$(command -v hcmd || true)"
    if [ -z "$hcmd_bin" ]; then
        echo "hcmd not found on PATH. Run 'just sync' from main first." >&2
        exit 1
    fi
    cfg_home="${XDG_CONFIG_HOME:-$HOME/.config}"
    state_home="${XDG_STATE_HOME:-$HOME/.local/state}"
    herdr_sock="${HERDR_SOCKET_PATH:-$cfg_home/herdr/herdr.sock}"
    unit_dir="$cfg_home/systemd/user"
    unit_path="$unit_dir/herdr-commander-auto.service"
    template="{{justfile_directory()}}/assets/systemd/herdr-commander-auto.service.in"
    mkdir -p "$unit_dir" "$state_home/herdr-commander"
    tmp_unit="$(mktemp "${unit_dir}/.herdr-commander-auto.XXXXXX")"
    trap 'rm -f "${tmp_unit:?}"' EXIT
    path_entries="$HOME/.local/bin:$HOME/.config/my-scripts/bin:$HOME/.local/share/mise/shims:$HOME/.gemini/antigravity-cli/bin:/usr/local/bin:/usr/bin:/bin"
    HCMD_BIN="$hcmd_bin" HERDR_SOCKET="$herdr_sock" XDG_CONFIG_HOME="$cfg_home" XDG_STATE_HOME="$state_home" PATH_ENV="$path_entries" \
        python3 -c '
    import os, pathlib, sys
    tpl = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
    out = (
        tpl.replace("@HCMD_BIN@", os.environ["HCMD_BIN"])
        .replace("@HERDR_SOCKET@", os.environ["HERDR_SOCKET"])
        .replace("@XDG_CONFIG_HOME@", os.environ["XDG_CONFIG_HOME"])
        .replace("@XDG_STATE_HOME@", os.environ["XDG_STATE_HOME"])
        .replace("@PATH_ENV@", os.environ["PATH_ENV"])
    )
    pathlib.Path(sys.argv[2]).write_text(out, encoding="utf-8")
    ' "$template" "$tmp_unit"
    mv "$tmp_unit" "$unit_path"
    systemctl --user daemon-reload
    printf 'Installed systemd user unit -> %s\n' "$unit_path"
    printf 'Next: just daemon::doctor && just daemon::enable && just daemon::up\n'

# Verify SQLite WAL health, hcmd binary, Herdr socket, and systemd unit prerequisites.
doctor:
    hcmd auto doctor --require-systemd
    @loginctl show-user "$USER" -p Linger 2>/dev/null || true

# Start the auto-mode watcher & 10-minute reporter service.
up:
    systemctl --user start herdr-commander-auto.service

# Stop the auto-mode watcher & 10-minute reporter service.
down:
    systemctl --user stop herdr-commander-auto.service

# Restart the auto-mode watcher & 10-minute reporter service.
restart:
    systemctl --user restart herdr-commander-auto.service

# Inspect systemd unit status and WAL SQLite state without mutating state.
status:
    @systemctl --user status herdr-commander-auto.service --no-pager || true
    @hcmd auto status --tail 5

# Show recent journald logs for the auto-mode daemon.
logs:
    journalctl --user -u herdr-commander-auto.service -n 80 --no-pager

# Follow live journald logs for the auto-mode daemon.
follow:
    journalctl --user -u herdr-commander-auto.service -f

# Run the auto-mode daemon in the foreground (enforces single-instance lock).
serve:
    hcmd auto daemon

# Enable autostart at user login/boot (requires loginctl linger for reboot survival).
enable:
    systemctl --user enable herdr-commander-auto.service

# Disable autostart for the auto-mode daemon.
disable:
    systemctl --user disable herdr-commander-auto.service

# Launch the zero-token 10-minute periodic summary dashboard in the current terminal.
dashboard:
    hcmd auto dashboard --interval 600
