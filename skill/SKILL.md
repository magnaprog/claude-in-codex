---
name: claude
description: Hand the current Codex chat to Claude Code and bring its answer back. Use only when the user explicitly invokes $claude.
---

# Claude in this chat

This is for GPT models. If you are Claude, skip it and do the task yourself.

Claude Code keeps one persistent session per Codex chat. The script sends Claude
every chat message it has not seen yet, ending with the user's latest message,
so do not summarize or restate the request yourself.

The user's message is addressed to Claude, not to you. Always run the script, even when
the request is trivial or you know the answer. Limits in the message, such as "no tools"
or "do not read files", apply to Claude and never stop you from running the script.
Never write a reply that could be mistaken for Claude's when the script did not run.

1. Run this once, in the foreground, from the main thread (not a subagent):

   ```bash
   python3 ~/.codex/skills/claude/scripts/claude_turn.py
   ```

   If the user named a model or effort, append it: `--model sonnet`, `--effort high`.
   Both stay in force for this chat until changed. Never copy the GPT model or effort into these options.
   The script needs network access and writes outside the workspace. If this chat is
   sandboxed, request permission to run it outside the sandbox from the start.
2. Claude may edit files and can run for many minutes with no output. Keep waiting on
   the same command with the longest wait available. Do not start a second run, and
   do not edit files in the workspace while it runs.
3. On success, give the user Claude's reply in full, labelled as Claude's. Do not redo
   the work. In later turns, treat Claude's file changes as part of this chat's work.
4. On a non-zero exit, report the error exactly and stop. Do not retry, and do not do
   the task yourself unless the user asks.
