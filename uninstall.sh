#!/bin/bash
# Put the bridge back on Codex's port, then remove everything install.sh added.
# Chat state in ~/.local/state/codex-claude, Claude's own sessions and your service settings are kept.
set -euo pipefail
if [ -f ~/.codex-chatgpt-web/codex/integration-journal.json ]; then
  ~/.local/bin/ask-either off
else  # the bridge was removed first, so there is no port to give back
  systemctl --user disable --now ask-either
fi
rm -f ~/.local/bin/ask-claude ~/.local/bin/ask-either ~/.config/systemd/user/ask-either.service
rm -rf ~/.codex/skills/claude
systemctl --user daemon-reload
