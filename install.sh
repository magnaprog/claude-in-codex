#!/bin/bash
# Install or update. Safe to run again.
set -euo pipefail
cd "$(dirname "$0")"

fail() { echo "$1" >&2; exit 1; }
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || fail "Needs /usr/bin/python3 3.10 or newer."
/usr/bin/python3 -c 'import zstandard' 2>/dev/null || fail "Needs the Python package zstandard (Ubuntu: sudo apt install python3-zstandard)."
[ -x ~/.local/bin/claude ] || fail "Needs Claude Code at ~/.local/bin/claude, signed in with your plan."
[ -f ~/.codex/auth.json ] || fail "Needs Codex, signed in with ChatGPT (no ~/.codex/auth.json found)."
[ -f ~/.codex-chatgpt-web/codex/integration-journal.json ] || fail "Needs codex-chatgpt-web, set up and connected."
systemctl --user show-environment >/dev/null || fail "Needs a systemd user session."
/usr/bin/python3 -B skill/scripts/route.py idle  # the restart below would interrupt a running turn

skill=~/.codex/skills/claude
mkdir -p "$skill" ~/.local/bin ~/.config/systemd/user
cp -r skill/. "$skill/"
chmod 755 "$skill"/scripts/*.py
ln -sfn "$skill/scripts/claude_turn.py" ~/.local/bin/ask-claude
ln -sfn "$skill/scripts/route.py" ~/.local/bin/claude-in-codex
cp codex-claude-gateway.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user try-restart codex-claude-gateway  # load new code when updating
sleep 1
~/.local/bin/claude-in-codex on
