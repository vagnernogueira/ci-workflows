#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
test "$PWD" = "$HOME/ci-workflows"
test -z "$(git status --porcelain)"
test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)"
test "$(git branch --show-current)" = main
units="$HOME/.config/systemd/user"
dest="$HOME/.local/share/project-usage"
install -d -m 700 "$dest/scripts" "$HOME/tmp/project-usage" "$units"
install -m 600 scripts/usage.py "$dest/scripts/"
git rev-parse HEAD > "$dest/REVISION"
install -m 644 systemd/project-usage.{service,timer} "$units/"
systemctl --user daemon-reload
systemctl --user enable --now project-usage.timer
