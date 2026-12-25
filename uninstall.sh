#!/bin/bash
# Put the bridge back on Codex's port, then remove everything install.sh added.
# Chat state in ~/.local/state/codex-claude and Claude's own sessions are kept.
set -euo pipefail
if [ -f ~/.codex-chatgpt-web/codex/integration-journal.json ]; then
  ~/.local/bin/claude-in-codex off
else  # the bridge was removed first, so there is no port to give back
  systemctl --user disable --now codex-claude-gateway
fi
rm -f ~/.local/bin/ask-claude ~/.local/bin/claude-in-codex ~/.config/systemd/user/codex-claude-gateway.service
rm -rf ~/.codex/skills/claude
systemctl --user daemon-reload
