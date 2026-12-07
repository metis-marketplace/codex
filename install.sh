#!/usr/bin/env bash
# metis-capture-codex setup: install the capture script to a fixed path and wire
# the hooks into ~/.codex/config.toml. Idempotent - safe to run again.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.metis-capture/codex"
MARKER="metis-capture (AgentCapture)"

mkdir -p "$DEST"
cp "$SCRIPT_DIR/plugins/metis-capture-codex/capture.py" "$DEST/capture.py"
echo "installed capture.py -> $DEST/capture.py"

if grep -q "$MARKER" "$HOME/.codex/config.toml" 2>/dev/null; then
  echo "hooks already present in ~/.codex/config.toml - skipping"
else
  cat "$SCRIPT_DIR/codex-hooks.toml" >> "$HOME/.codex/config.toml"
  echo "hooks appended to ~/.codex/config.toml (restart Codex to pick them up)"
fi
