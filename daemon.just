# Manage the zero-token Herdr auto-mode watcher & 10-minute reporter daemon (systemd --user).

[private]
default:
    @just --list daemon

# Render ~/.config/systemd/user/herdr-commander-auto.service idempotently without starting it.
setup:
    scripts/setup-daemon-unit.sh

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
