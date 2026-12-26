#!/bin/bash
# Install or update. Safe to run again.
set -euo pipefail
cd "$(dirname "$0")"

fail() { echo "$1" >&2; exit 1; }
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || fail "Needs /usr/bin/python3 3.10 or newer."
/usr/bin/python3 -c 'import zstandard' 2>/dev/null || fail "Needs the Python package zstandard (Ubuntu: sudo apt install python3-zstandard)."
[ -x ~/.local/bin/claude ] || fail "Needs Claude Code at ~/.local/bin/claude, signed in."
[ -f ~/.codex/auth.json ] || fail "Needs Codex, signed in with ChatGPT (no ~/.codex/auth.json found)."
[ -f ~/.codex-chatgpt-web/codex/integration-journal.json ] || fail "Needs codex-chatgpt-web, set up and connected."
systemctl --user show-environment >/dev/null || fail "Needs a systemd user session."
/usr/bin/python3 -B skill/scripts/route.py idle  # the restart below would interrupt a running turn
old=codex-claude-gateway  # the service's name before this project was renamed on 25 December 2026
if pgrep -P "$(systemctl --user show --property=MainPID --value $old)" -x claude >/dev/null; then
  fail "Claude is working in a chat. Try again when it has finished, or press Esc there."
fi

skill=~/.codex/skills/claude units=~/.config/systemd/user
mkdir -p "$skill" ~/.local/bin "$units"
cp -r skill/. "$skill/"
chmod 755 "$skill"/scripts/*.py
ln -sfn "$skill/scripts/claude_turn.py" ~/.local/bin/ask-claude
ln -sfn "$skill/scripts/route.py" ~/.local/bin/ask-either
cp ask-either.service "$units/"
if [ -d "$units/$old.service.d" ] && [ ! -e "$units/ask-either.service.d" ]; then  # your own settings
  mv "$units/$old.service.d" "$units/ask-either.service.d"
fi
if [ -e "$units/$old.service" ]; then
  sed -i '/^\[Service\]/a KillMode=process' "$units/$old.service"  # its end must not end what Claude left running
  systemctl --user daemon-reload
  systemctl --user start ask-either  # tries every second until the old one has left the port
  systemctl --user --quiet enable ask-either
  systemctl --user --quiet disable --now $old
  rm -f "$units/$old.service" ~/.local/bin/claude-in-codex
  echo "The command claude-in-codex is now called ask-either."
fi
systemctl --user daemon-reload
systemctl --user try-restart ask-either  # load new code when updating
sleep 1
~/.local/bin/ask-either on
