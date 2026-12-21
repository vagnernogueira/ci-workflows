#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
test "$PWD" = "$HOME/ci-workflows"
test -x .venv/bin/python
test -s "$HOME/.config/project-delivery/fleet.json"
test -z "$(git status --porcelain)"
test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)"
units="$HOME/.config/systemd/user"
dest="$HOME/.local/share/project-node-updates"
install -d -m 700 "$dest/scripts" "$dest/schemas" "$units"
install -m 600 scripts/{delivery,node_updates}.py "$dest/scripts/"
install -m 600 schemas/delivery.schema.json "$dest/schemas/"
git rev-parse HEAD > "$dest/REVISION"
install -m 644 systemd/project-node-updates.{service,timer} "$units/"
systemctl --user daemon-reload
systemctl --user enable --now project-node-updates.timer
