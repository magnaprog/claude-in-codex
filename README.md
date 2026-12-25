# Claude in Codex

Pick Claude in Codex's own `/model` menu, in the same chat, with plain `codex`.
Claude turns run the official `claude` program, so they use your Claude plan and not
an API key. GPT and Claude can take turns in one chat.

## Install

Needs Linux with systemd, Codex signed in with ChatGPT, Claude Code signed in at
`~/.local/bin/claude`, [codex-chatgpt-web](https://github.com/miuuyy/codex-chatgpt-web)
set up and connected, and the Python package `zstandard`.

```
./install.sh      # also updates an existing install
./uninstall.sh
```

Tested on Ubuntu 24.04 with Codex 0.180.0 (also open 0.179.0 windows),
Claude Code 2.1.357 and codex-chatgpt-web 5.0.8.

## Use

| To do this | Do this |
|---|---|
| Switch model and effort | `/model`, then `s` for this session or Enter to save it as the default for every new chat |
| Compact | `/compact`; the selected model does it |
| Check, stop or restart | `claude-in-codex status`, `off`, `on` |
| Ask Claude once without switching | `!ask-claude "question"` or `$claude question` |

If Claude is missing from the menu, send one GPT message or wait 5 minutes (Codex caches
the list), then reopen the chat. After a codex-chatgpt-web update, run `claude-in-codex on`.

## How it works

```
codex -> gateway (port from config.toml) -> codex-chatgpt-web (neighbour port) -> OpenAI
             |
             +-> claude -p --resume <chat id>      (only for Claude models)
```

- **The two ports are swapped, and `config.toml` is never edited.** codex-chatgpt-web
  reports an error if anything else changes its URL there. Open chats and the Codex daemon
  also keep their connection, so nothing needs a restart.
- **No Claude credential is read or forwarded.** Proxies that reuse the plan login are
  against [Anthropic's terms](https://code.claude.com/docs/en/legal-and-compliance).
- **One Claude session per Codex chat**, with the same ID. Claude is sent only the
  messages it has not seen, so its prompt cache keeps working.
- **Compaction uses the selected model and effort**, as Codex does for GPT. It runs Claude
  Code's `/compact` in the same session, which can read the chat from cache. The summary
  goes back in codex-chatgpt-web's plain-text format, which GPT models can read.
- **Only Codex can start Claude.** Requests need Codex's own login token. A read-only
  Codex chat gives Claude no write access; a full-access chat uses your Claude settings.
- **A lost login repairs itself.** All Codex windows share one background service, and it
  does not notice `codex login`. When a message arrives without a login, the gateway makes
  the service read `auth.json` again. A Claude chat then asks you to send the message again.
- **Claude's background agents can finish.** The turn stays open until they are done. Claude
  Code alone would stop them after 10 minutes. Esc still ends the turn.

## Limits

- If the gateway stops, GPT stops too. systemd restarts it after 1 second, and
  `claude-in-codex off` removes it from the path.
- Claude's edits do not appear as Codex diffs, and pasted images do not reach Claude.
- **Never open a chat's Claude session in a second window.** The two would split the work,
  and closing that window later takes the chat back to where the window was. For a separate
  copy, use `claude --resume <chat id> --fork-session`.
- After a Claude usage limit resets, continue the chat yourself. unsnooze would open such a
  second window, so the gateway cancels its resume for that chat.
- Sending a message while Claude works stops its background agents. Their work so far is
  saved, and Claude can resume them.
- Chats compacted by Claude need codex-chatgpt-web to stay connected, because OpenAI
  cannot read that summary format directly.
- It reads Codex's internal files, so a Codex update can break it. Start with
  `state_5.sqlite` (`threads.rollout_path`), `history_base` and `turn_context` in the
  rollouts, and `journalctl --user -u codex-claude-gateway`.
- New Claude models must be added to `MODELS` in `skill/scripts/claude_gateway.py`.

## Files

| File | Purpose |
|---|---|
| `skill/scripts/claude_gateway.py` | The gateway: model list, Claude turns, compaction |
| `skill/scripts/claude_turn.py` | Reads the Codex chat and builds Claude's command; also `ask-claude` |
| `skill/scripts/route.py` | `claude-in-codex on`, `off`, `status` |
| `skill/SKILL.md` | The `$claude` skill |

`python3 tests/test_login.py` checks the login handling. To test other changes, use a
separate `CODEX_HOME` and `CODEX_CHATGPT_WEB_HOME` with a stand-in server. Real GPT turns
cost usage, and blind keystrokes can open real chats.
