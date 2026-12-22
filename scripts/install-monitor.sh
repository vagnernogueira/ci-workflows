#!/usr/bin/env bash
# Installs the monitoring layer next to the routines. Delivery stays as monitor.json says (off by default).
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
test "$PWD" = "$HOME/ci-workflows"
test -z "$(git status --porcelain)"
test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)"
test -x /usr/bin/python3
units="$HOME/.config/systemd/user"
dest="$HOME/.local/share/project-monitor"
config="$HOME/.config/project-delivery/monitor.json"
routines=(project-delivery-audit project-node-updates)
for unit in "${routines[@]}"; do
  test -s "$units/$unit.service"
  test -s "$units/$unit.timer"
done
install -d -m 700 "$dest" "$HOME/.local/state/project-monitor" "$HOME/.config/project-delivery" "$HOME/tmp/project-monitor"
install -m 600 scripts/monitor.py "$dest/"
git rev-parse HEAD > "$dest/REVISION"
test -e "$config" || install -m 600 examples/monitor.json "$config"
install -m 644 systemd/project-monitor-check.{service,timer} systemd/project-monitor-failure@.service "$units/"
for unit in "${routines[@]}"; do
  install -d -m 755 "$units/$unit.service.d"
  install -m 644 "systemd/$unit.service.d/project-monitor.conf" "$units/$unit.service.d/"
done
systemctl --user daemon-reload
systemctl --user enable --now project-monitor-check.timer
