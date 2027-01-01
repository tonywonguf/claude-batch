#!/bin/bash
# Install claude-batch from origin/main, for this user only. Undo: scripts/install.sh --remove
set -euo pipefail
cd "$(dirname "$0")/.."
UNITS=$HOME/.config/systemd/user
BIN=$HOME/.local/bin/claude-batch
APPS=$HOME/.local/share/claude-batch
if [[ ${1:-} == --remove ]]; then
  systemctl --user disable --now claude-batch-collect.timer || true
  rm -f "$UNITS"/claude-batch-{collect.service,collect.timer,alarm.service} "$BIN"
  rm -rf "$APPS"
  systemctl --user daemon-reload
  exit 0
fi
git fetch -q origin main
APP=$APPS/$(git rev-parse --short origin/main)
mkdir -p "$APP" "$UNITS" "$(dirname "$BIN")"
git archive origin/main | tar -C "$APP" -x
# The lock file holds the hash of each package, and uv refuses a different file.
# The system Python if it is new enough, because a cleanup can remove a Python that uv manages.
PYTHON=/usr/bin/python3
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 13))' || PYTHON=3.13
uv sync -q --python "$PYTHON" --project "$APP" --locked --no-dev --no-editable --compile-bytecode
ln -sfn "$APP/.venv/bin/claude-batch" "$BIN"
cp "$APP"/systemd/claude-batch-* "$UNITS/"
systemctl --user daemon-reload
systemctl --user enable --now claude-batch-collect.timer
"$BIN" status
