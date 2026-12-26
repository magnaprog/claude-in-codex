# Ask Either

Independent project, not affiliated with, endorsed by or sponsored by Anthropic or OpenAI.

Ask either GPT or Claude in one chat. You pick who answers next in the `/model` menu of the
program you are in:

- **Claude in Codex**, with plain `codex`. A local gateway runs Claude's turns with the official
  `claude` program that you installed, so they use its login, such as your Claude plan. The rest of
  this page is about this half.
- **GPT in Claude Code**, with plain `claude`. A mod for Claude Code asks OpenAI on your ChatGPT
  plan. It has [its own page](mod/README.md).

Neither half needs the other.

## Install

Claude in Codex needs Linux with systemd, Codex signed in with ChatGPT, Claude Code 2.1.354 or later at
`~/.local/bin/claude` and signed in, the Python package `zstandard`, and
[codex-chatgpt-web](https://github.com/miuuyy/codex-chatgpt-web) set up and connected. Its
app is called Codex Web GPT, and messages here call it the bridge.

That app also offers models ending in `(Web)`. They automate the ChatGPT website, which
OpenAI's [terms](https://openai.com/policies/terms-of-use/) restrict. This project does not
need them, but the app's setup asks you to send one test message that way.

```
./install.sh      # also updates an existing install
./uninstall.sh
```

Both refuse while GPT is answering or Claude works in a chat, because they would interrupt it.

Until 25 December 2026 this project was called `claude-in-codex`. If you have it under that name,
run `git pull` and `./install.sh`: your chats and settings stay, and the command is now `ask-either`.

Tested on Ubuntu 24.04 with Codex 0.180.0, Claude Code 2.1.358 and codex-chatgpt-web 5.0.8.

## Use

| To do this | Do this |
|---|---|
| Switch model and effort | `/model`, then `s` for this session or Enter to save it as the default for every new chat. In a running chat, a change of effort alone is never saved |
| Compact | `/compact`; the selected model does it, as with GPT |
| Correct Claude while it works | Press Enter to send. Claude stops, keeps its work so far, and goes on with your message |
| Send a message once the turn is done | Press Tab instead, keep the window open and close any `/side` chat |
| Ask something without stopping Claude | `/side` |
| Let Claude work without the window | `/quit` |
| Ask Claude once without switching | `!ask-claude "question"` or `$claude question` |
| Check, stop or start the gateway | `ask-either status`, `off`, `on` |

Claude's models are at the end of the menu, so scroll down. If they are missing, send one GPT
message or wait 5 minutes, then open the menu again. Codex caches the list.

## Usage limits

When your Claude plan reaches a limit, the turn stays open and shows `Claude usage limit,
continues at 04:50`. Claude goes on by itself after the reset, or within 10 minutes if the
limit is lifted earlier, for example by an upgrade. You can quit Codex in the meantime, but do
not log out of the computer, and leave it on and awake: time asleep does not count.

Press Esc to end the wait. To switch to GPT, do that first: until then your messages still go
to Claude. GPT sees what Claude wrote in the chat, but not its commands and edits, so tell it
to look at the changed files.

If the reset is more than 24 hours away, the turn ends with Claude's message instead. Send
`continue` after the reset. `/compact`, `!ask-claude`, `$claude` and Claude subagents of a GPT
chat end that way at every limit, because Codex could not show the wait. `codex exec` does
wait, but prints nothing meanwhile.

Claude also keeps trying while its API is overloaded, and for about 3 hours while it is down
or out of reach. Esc ends that as well.

[unsnooze](https://github.com/saaranshM/unsnooze), an optional tool that resumes chats after
a reset, would open Claude's session in a second window (see Limits). If you have it, the
gateway cancels its resume for a chat whenever Claude takes a turn there.

## Permissions

| Codex chat | What Claude may do |
|---|---|
| Full access | Whatever your Claude settings allow |
| Workspace write | Read and edit files in the project, and run commands that your Claude settings allow |
| Read only | Read files in the project, and run commands that your Claude settings allow. File editing tools are off |

Nobody can approve anything here, so what Claude Code would ask about is refused. With its
default settings that is every edit and most commands in a full-access chat. To allow them,
set `permissions.defaultMode` in `~/.claude/settings.json`, for example to `auto`.

In the other two, Claude Code runs a command without an allow rule only if it knows it to be
harmless, such as `ls`, and in a workspace-write chat also `mkdir`, `cp`, `rm` and the like on
the project's files. Claude ignores the project's own Claude settings, hooks, MCP servers and
skills there, but reads its `AGENTS.md` and `CLAUDE.md`. Outside the project it can read the
Codex chat files, every `AGENTS*.md`, `CLAUDE.md` and folder named `skills`, pasted images,
and any file named with `@` in the chat, such as `@~/notes.txt`.
Your own Codex permission profiles are not applied: Claude follows the closest of the three
rows, so it can read or change files that such a profile protects.

In Codex's Plan mode Claude cannot edit files, but in a full-access chat a command it runs
still can. `!ask-claude` and `$claude` do not apply the chat's limits; your Claude settings
count there.

## How it works

```
codex -> gateway (port from config.toml) -> codex-chatgpt-web (neighbour port) -> OpenAI
             |
             +-> claude -p --resume <chat id>      (only for Claude models)
```

- The bridge moves to the neighbour port and the gateway takes its place. `config.toml` is never
  edited, because codex-chatgpt-web reports an error if anything else changes its URL there. Open
  chats and Codex's background server also keep their connection, so nothing needs a restart.
- No Claude credential is read or forwarded. You sign in to Claude Code yourself. Today
  `claude -p` [draws from your plan's limits](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan),
  but for third-party tools Anthropic
  [prefers API keys](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account)
  and may change what a plan covers. To use a key, set `apiKeyHelper` in
  `~/.claude/settings.json`. The variable `ANTHROPIC_API_KEY` is ignored, so that a key meant
  for other programs is not billed.
- Only Codex can start Claude. Requests need Codex's own login token.
- Each Codex chat has one Claude session, with the same ID. Claude is sent only the messages
  it has not seen, so its prompt cache keeps working.
- A lost login repairs itself. All Codex windows share one background server, and it does not
  notice `codex login`. When a message arrives without a login, the gateway makes the server
  read `auth.json` again. A Claude chat then asks you to send the message again.
- A Codex update does not lose the turn. When Codex restarts its background server, it starts
  the interrupted turn again by itself. Commands that were running are stopped.

## Limits

- **Never open a chat's Claude session in a second window.** The two would split the work,
  and closing that window can take the chat back to where the window was. While one is open,
  the gateway refuses to start Claude and says how to end it. For a separate copy, use
  `claude --resume <chat id> --fork-session`.
- The turn stays open until Claude's background agents and commands are done. Esc or a new
  message stops them. A background command also stops after 10 minutes, or after up to a day
  if Claude asks for more time. For longer jobs, tell Claude to use `setsid -f nohup ...`.
- If the gateway stops, GPT stops too. systemd restarts it within about 2 seconds. If it does
  not come back, `ask-either off` makes Codex call codex-chatgpt-web directly.
- After `off` or uninstalling, chats set to Claude cannot answer. Pick a GPT model with
  `/model`, and press Enter to save it if Claude was your default.
- Run `ask-either off` before you update codex-chatgpt-web or change its settings, and
  `on` afterwards. If you forgot `off`, run `on`, then restart Codex's background server with
  `/daemon`. Otherwise Claude is missing from the menu and from open chats. If you remove
  codex-chatgpt-web, run `./uninstall.sh` too.
- Claude is started by a systemd service, which does not read your `~/.bashrc`. If Claude does not get
  the programs your terminal has, such as `node` from nvm, or needs a variable such as
  `HTTPS_PROXY` or `CLAUDE_CONFIG_DIR`, run `systemctl --user edit ask-either`, add
  `[Service]` and lines like `Environment="PATH=<what echo $PATH prints>"`, then run
  `./install.sh` again.
- Codex goals (`/goal`) do not run on Claude models. Pick a GPT model for them.
- Codex's `developer_instructions` setting, also in the file of a custom agent, does not reach
  Claude. Put such rules in `AGENTS.md` or in the task.
- Codex's automatic recaps of Claude chats use a GPT model.
- GPT can pick a Claude model for its subagents, which counts against your Claude plan. To
  prevent that, forbid it in `AGENTS.md`. Such a subagent gets its task, but not the earlier
  chat.
- Claude's edits do not appear as Codex diffs. In a Git repository, `/diff` shows them with
  all other uncommitted changes.
- Codex stops `!` commands after one hour. For long work pick Claude in `/model`, not
  `!ask-claude`.
- Chats compacted by Claude need codex-chatgpt-web to stay connected, because OpenAI
  cannot read that summary format directly.
- Deleting a chat in Codex does not delete Claude's copies, and neither does uninstalling:
  `~/.local/state/codex-claude/<chat id>/` and `~/.claude/projects/*/<chat id>*`.
- The gateway reads Codex's internal files, so a Codex update can break it. If that happens,
  start with `state_5.sqlite` (`threads.rollout_path`), `history_base` and `turn_context` in
  the rollouts, and `journalctl --user -u ask-either -t python3 -t systemd`.
- New Claude models must be added to `MODELS` in `skill/scripts/claude_gateway.py`. Then run
  `./install.sh`, send one GPT message and open the menu again.

## Testing

`python3 tests/test_login.py` and `python3 tests/test_turns.py` check the gateway with
stand-ins and change nothing outside a temporary folder. To test with Codex itself, start both
the gateway and Codex's background server with a separate `HOME`, `CODEX_HOME` and
`CODEX_CHATGPT_WEB_HOME`, a stand-in server, and a stand-in `claude` in that home's
`.local/bin`. Do not run `install.sh`, `uninstall.sh` or `ask-either on` or `off` that
way: `systemctl --user` still controls your real gateway. Real turns use up your GPT or Claude
limits.

## License

Free for noncommercial use under the [PolyForm Noncommercial License 1.0.0](LICENSE.md), for
example for study and hobby projects, and for charities, schools, universities and government
offices. Work for a business or for paying clients is commercial use and needs separate
permission from the owner.

If you send a change, you allow the owner to use it and to license it to others under any
terms, including commercial ones.

You use this project with your own accounts, so the terms of Anthropic and OpenAI apply to
you. Neither company has reviewed it.
