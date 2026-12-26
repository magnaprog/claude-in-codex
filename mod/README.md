# Ask Either: GPT models in Claude Code

Pick a GPT model in Claude Code's own `/model` menu and go on in the same chat. GPT uses your
ChatGPT plan through OpenAI's
[Sign in with ChatGPT](https://learn.chatgpt.com/docs/sign-in-with-chatgpt), so you need no API
key. Claude Code still runs the tools, asks for permission and keeps the chat.

This is a [mod](https://code.claude.com/docs/en/plugins/mods/overview) for Claude Code. Independent project,
not affiliated with, endorsed by or sponsored by Anthropic or OpenAI.

## Install

Needs Claude Code 2.1.358 or later, signed in to Claude, `python3` 3.9 or later, and a ChatGPT Go,
Plus, Pro or Business plan. In a Business workspace, an admin may have to allow it. It does not run
on Windows, or with Claude through Amazon Bedrock or Google Cloud. With a Claude Team or Enterprise
plan, or on a computer that an organization manages, Claude Code
[keeps its requests from mods that you install yourself](https://code.claude.com/docs/en/plugins/mods/admin#know-what-happens-by-default),
so GPT answers there only if the organization installs the mod.

Type these in Claude Code, one after the other:

```
/plugin install ask-either --marketplace magnaprog/ask-either
/gpt login
```

When the first one asks, choose `Install for you (user scope)`. The second one opens your browser,
where you sign in to ChatGPT and allow Ask Either to use your plan. The GPT models are then at the
end of the `/model` menu, also in windows that are already open. When OpenAI has new models, run
`/gpt login` again to get them into the menu.

If you work over SSH, first run `ssh -L 11455:127.0.0.1:11455 <that computer>` on the computer in
front of you and leave it open. After `/gpt login`, open the address that Claude Code shows below
the input line in your own browser.

It does not update by itself. To update it, run `/plugin marketplace update ask-either`, and then
`/reload-plugins` in the other windows that are open.

To remove it, run `/gpt logout` first, because that takes the models out of the menu, and then
`/plugin uninstall ask-either@ask-either`.

Tested on Ubuntu 24.04 with Claude Code 2.1.358.

## Use

| To do this | Do this |
|---|---|
| Switch model and effort | `/model`, then `s` for this session or Enter to save it as the default for every new chat |
| Compact | `/compact`; the selected model does it |
| Change to another ChatGPT account | `/gpt login other` |
| See or limit what it uses | [ChatGPT's usage page](https://chatgpt.com/settings/usage) |

Subagents use the chat's model too, unless they have one of their own.

If you set a limit for Ask Either in ChatGPT, set it again after `/gpt login other`.

## Usage limits

If you have allowed apps to use ChatGPT credits, GPT spends them here once your plan's limit is
reached. In a Business workspace it can use the workspace's credits.

When GPT has to stop at a limit, the turn stays open and Claude Code shows `ChatGPT limit reached,
waiting`. The mod asks again every 15 minutes for up to 24 hours, and GPT goes on by itself. Leave
the window open and the computer awake and online. ChatGPT's usage page shows when the limit ends.

To go on with Claude instead, pick it in `/model` and then press Esc. If your message comes back
into the input line, press Enter to send it again. If not, send `continue`. It works the other way
round as well: when your Claude plan reaches its limit, pick GPT.

`claude -p` does not wait. It ends with a message.

## Your data

- When GPT answers, this computer sends the chat straight to OpenAI, with Claude Code's
  instructions, the descriptions of your tools and what the tools returned, such as the files it
  read. Claude Code also puts the e-mail address of your Claude account into the chat. This project
  has no server and collects nothing.
- Anthropic still gets parts of the chat while you use GPT: a small Claude model writes its title
  and can search and read the web for GPT, and in auto mode a Claude model checks GPT's actions.
  When you go back to Claude, it gets the whole chat with GPT's answers in it.
- Neither company gets your password or tokens for the other one.
- The sign-in is in `~/.config/ask-either/chatgpt.json`, which only you can read. `/gpt logout`
  ends it at OpenAI and deletes the tokens from that file.

## How it works

```
Claude Code -> gpt.py, on a private socket -> api.openai.com     (only for GPT models)
           \-> Anthropic, as without the mod                     (for Claude)
```

- `hooks/register.ts` catches Claude Code's requests for a GPT model. `gpt.py` turns them into
  requests to OpenAI's Responses API, and the answers back into the form that Claude Code reads.
- Each request begins with exactly the one before it, so OpenAI's prompt cache keeps working.
- GPT's reasoning comes encrypted. It stays in memory while the window is open and goes back to
  OpenAI with the next request. After a restart, GPT goes on from the visible chat.

## Limits

- GPT's context is set to 272,000 tokens. For another size, change
  `CLAUDE_CODE_MAX_CONTEXT_TOKENS` under `env` in `~/.claude/settings.json`. It applies to all GPT
  models, and larger requests use up more of your plan.
- A chat that is larger than that is compacted when you switch to GPT, in several steps if needed.
- In auto mode a Claude model checks GPT's actions. From 16 February 2027 Claude Code
  [needs a check](https://code.claude.com/docs/en/auto-mode-classifier-billing) that only comes
  with Claude's answers. Once GPT has done something in a window, it then asks you about every such
  action there, Claude's too, or refuses it. A new window has the check again.
- Claude Code still uses a small Claude model for things such as titles and the web, and that
  counts against your Claude plan.
- GPT's thinking is not shown, and the dollar amounts that Claude Code shows for it are not what
  you pay.
- An update of Claude Code or a change at OpenAI can break this. Then update the mod. If that does
  not help, `claude --debug` writes OpenAI's error codes to the debug log.

## Testing

`python3 tests/test_gpt.py` in the repository checks the mod with a stand-in for OpenAI. It
changes nothing outside a temporary folder and uses nothing of your plan.

## License

Free for noncommercial use under the
[PolyForm Noncommercial License 1.0.0](https://github.com/magnaprog/ask-either/blob/main/LICENSE.md),
like the rest of the project.
