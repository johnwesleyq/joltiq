#!/bin/bash
# Double-click to install (or update) the JoltIQ Mac companion into ~/.joltiq-agent/venv.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
VENV="$HOME/.joltiq-agent/venv"
command -v python3 >/dev/null || { echo "Install Python 3 first (https://www.python.org/downloads/macos/)"; exit 1; }
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q "$REPO/apps/desktop-agent[mac]"
mkdir -p "$HOME/.local/bin"
ln -sf "$VENV/bin/joltiq-agent" "$HOME/.local/bin/joltiq-agent"
echo
echo "Installed. Next steps:"
echo "  1. $VENV/bin/joltiq-agent permissions     (grant Screen Recording + Accessibility, then reopen Terminal)"
echo "  2. $VENV/bin/joltiq-agent selftest        (saves one screenshot; nothing is clicked)"
echo "  3. $VENV/bin/joltiq-agent enroll --server http://localhost:8000 --code <code from Devices > Add device>"
echo "  4. $VENV/bin/joltiq-agent run             (menu-bar app; Stop = ctrl+option+cmd+S)"
