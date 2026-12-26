#!/usr/bin/env python3
"""Adds Claude models to Codex's /model menu.

Codex -> this gateway -> the ChatGPT web bridge -> OpenAI. The gateway listens on the port
in Codex's config.toml and the bridge on the port in its own config.json; route.py keeps
the two apart. What it does besides passing requests on:
- GET /v1/models gains the Claude entries below, and its version tag is marked.
- A turn on one of those models runs the official `claude` program, which signs in and
  uses the plan by itself. This gateway never reads or sends a Claude credential.
- Codex's background requests on those models, such as recaps, go to a GPT model.
- After a logout it makes Codex read its new login.
"""
import asyncio
import base64
import functools
import glob
import hashlib
import hmac
import html
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import claude_turn
import zstandard
from route import SERVICE, bridge_port, codex_port

VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:8].encode()
HEARTBEAT = 15  # Codex drops a stream after 300 s without an event
EFFORTS = {
    "low": "Quick answers and small edits",
    "medium": "Everyday work",
    "high": "Complex work",
    "xhigh": "Hard, long-running work",
    "max": "Deepest reasoning; uses the plan limit fastest",
}
MODELS = {
    "claude-opus-5-6": ("Claude Opus 5.6", "high", "Claude Code on your Claude plan. Strongest."),
    "claude-sonnet-5-6": ("Claude Sonnet 5.6", "medium", "Claude Code on your Claude plan. Lighter on limits."),
    "claude-haiku-5-5": ("Claude Haiku 5.5", "medium", "Claude Code on your Claude plan. Fastest."),
}
BACKGROUND_GPT = "gpt-6.2-sol"
CODEX_BLOCKS = (  # how the texts begin that Codex itself puts under the user's role
    "<environment_context>", "# AGENTS.md", "<turn_aborted>", "<image", "</image>",
    '<codex_internal_context source="goal">',
)
# At a usage limit, wait in the open turn and go on after the reset, as a Claude Code window
# does. Like there, a reset more than 24 hours away ends the turn instead. Every 10 minutes
# Claude checks whether the limit was lifted early, for example by an upgrade.
os.environ.setdefault("CLAUDE_CODE_RETRY_WATCHDOG", "1")
os.environ.setdefault("CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS", "86400000")
os.environ.setdefault("CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS", "600000")
# In the service's own group, a restart would end what every Claude left running, such as a browser, and one chat
# out of memory would end them all. Delegate=yes: a command that runs out of memory does not end its Claude.
# TimeoutStopSec: a leftover job that hangs holds up a logout for 15 s, not for the default 90 s.
OWN_GROUP = "systemd-run --user --scope --quiet --collect --description=Claude".split()
OWN_GROUP += ["--property=Delegate=yes", "--property=TimeoutStopSec=15"]
if os.environ.get("SYSTEMD_EXEC_PID") != str(os.getpid()):  # not started by systemd, such as in a test
    OWN_GROUP = []


own_port = functools.cache(codex_port)  # open chats keep calling it after a bridge update gave Codex another one


def upstream():
    port = bridge_port()
    if port == own_port():
        raise RuntimeError("the bridge and this gateway are set to the same port")
    return "127.0.0.1", port


def catalog(raw):
    """Append the Claude entries, cloned from a GPT entry so every field Codex needs exists."""
    data = json.loads(raw)
    base = next(m for m in data["models"] if m["slug"].startswith("gpt-") and m["visibility"] == "list")
    for offset, (slug, (name, effort, description)) in enumerate(MODELS.items()):
        entry = dict(base)
        # No comp_hash and a large window: switching to or from Claude never forces a
        # compaction by itself, which would spend GPT usage.
        entry.pop("comp_hash", None)
        entry.update(
            slug=slug, display_name=name, description=description, priority=100 + offset,
            default_reasoning_level=effort,
            supported_reasoning_levels=[{"effort": e, "description": d} for e, d in EFFORTS.items()],
            context_window=1_000_000, max_context_window=1_000_000, auto_compact_token_limit=None,
            base_instructions="This turn is handled by Claude Code.", model_messages=None,
            service_tiers=[], additional_speed_tiers=[], default_service_tier=None,
            input_modalities=["text", "image"],  # Claude gets an image's path and opens the file
            supports_reasoning_effort_updates=False,  # else Codex keeps sending the first effort
            tool_mode=None, use_responses_lite=False, upgrade=None, availability_nux=None,
        )
        data["models"].append(entry)
    return json.dumps(data).encode()


async def read_request(reader):
    head = await reader.readuntil(b"\r\n\r\n")
    first, *lines = head.decode("latin-1").split("\r\n")
    headers = [line.split(":", 1) for line in lines if line]
    fields = {name.strip().lower(): value.strip() for name, value in headers}
    body = b""
    if "chunked" in fields.get("transfer-encoding", "").lower():
        while size := int((await reader.readline()).split(b";")[0], 16):
            body += await reader.readexactly(size)
            await reader.readline()
        await reader.readuntil(b"\r\n")
    elif length := int(fields.get("content-length", 0)):
        body = await reader.readexactly(length)
    return first, headers, fields, body


def request_bytes(first, headers, body, drop=()):
    """Re-send a request, one per connection so that every request passes inspection."""
    drop = {"connection", "content-length", "transfer-encoding", *drop}
    kept = [f"{name}:{value}" for name, value in headers if name.strip().lower() not in drop]
    kept += ["Connection: close"] + ([f"Content-Length: {len(body)}"] if body else [])
    return "\r\n".join([first, *kept, "", ""]).encode("latin-1") + body


async def respond(writer, status, body, content_type="application/json", extra=""):
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
        f"{extra}Connection: close\r\n\r\n".encode() + body
    )
    await writer.drain()


def mark_etag(head):
    """Give the extended model list its own version, in the list and wherever GPT replies
    mention it. Otherwise Codex keeps renewing a cached list without Claude, or with the
    entries of an older gateway."""
    return re.sub(rb'(?im)^((?:x-models-)?etag:[^\r\n]*?)("?)(?=\r$)', rb"\1+claude" + VERSION + rb"\2", head)


async def forward(reader, writer, data):
    """Relay one request and its response, until either side closes."""
    up_reader, up_writer = await asyncio.open_connection(*upstream())

    async def relay():
        writer.write(mark_etag(await up_reader.readuntil(b"\r\n\r\n")))
        while chunk := await up_reader.read(65536):
            writer.write(chunk)
            await writer.drain()

    try:
        up_writer.write(data)
        await up_writer.drain()
        await first_done(relay(), reader.read())
    finally:
        up_writer.close()


async def first_done(*coroutines):
    tasks = [asyncio.ensure_future(c) for c in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def models(writer, first, headers):
    up_reader, up_writer = await asyncio.open_connection(*upstream())
    try:
        up_writer.write(request_bytes(first, headers, b"", drop=("accept-encoding", "if-none-match")))
        await up_writer.drain()
        raw = await up_reader.read()
    finally:
        up_writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    try:
        if b" 200 " not in head.split(b"\r\n")[0]:
            raise ValueError(head.split(b"\r\n")[0].decode("latin-1"))
        chunked = re.search(rb"(?im)^transfer-encoding:.*chunked", head)
        body = catalog(dechunk(body) if chunked else body)
    except Exception as error:  # the GPT models must keep working whatever happens here
        print(f"model list passed through unchanged: {error}", file=sys.stderr, flush=True)
        writer.write(raw)
        return await writer.drain()
    etag = re.search(rb"(?im)^etag:[^\r\n]*", mark_etag(head + b"\r\n"))
    await respond(writer, "200 OK", body, extra=etag[0].decode() + "\r\n" if etag else "")


def dechunk(data):
    body = b""
    while size := int((parts := data.partition(b"\r\n"))[0].split(b";")[0], 16):
        body, data = body + parts[2][:size], parts[2][size + 2:]
    return body


def chat_tokens(items):
    """Rough size of the chat, so Codex knows when a later GPT turn must compact.

    Tool definitions are left out because Codex sends a different set to GPT; the
    constant stands for those and for GPT's instructions. GPT does not count its earlier
    reasoning either.
    """
    return 12_000 + sum(estimate_tokens(i) for i in items if i.get("type") not in ("additional_tools", "reasoning"))


def estimate_tokens(value):
    if isinstance(value, dict):
        return sum(estimate_tokens(v) for v in value.values())
    if isinstance(value, list):
        return sum(estimate_tokens(v) for v in value)
    if isinstance(value, str):
        return 2000 if value.startswith("data:") else len(value) // 4
    return 0


def texts_of(item):
    return [part["text"] for part in item.get("content") or [] if part.get("text")]


def known(text):
    """Whether Claude has this user-role text from elsewhere, or could not use it."""
    if text.startswith("<user_shell_command>\n<command>\nask-claude"):  # Claude's own reply, if it printed one
        return "\nExit code: 0\n" in text
    return text.startswith(CODEX_BLOCKS)


def latest_input(items):
    """The user texts this request adds since the last reply."""
    fresh = []
    for item in reversed(items):
        kind = item.get("type") or ""
        if item.get("role") == "assistant" or kind.endswith("_output") or "compaction" in kind:
            break
        if item.get("role") == "user":
            fresh[:0] = [text for text in texts_of(item) if not known(text)]
    return fresh


def permission_options(metadata, items):
    """Limit Claude to this Codex chat's mode. Allow rules in the user's own Claude settings still apply.

    A permission profile of the user's own arrives here as the closest of the three modes.
    """
    modes = [t for i in items if i.get("role") == "developer" for t in texts_of(i) if t.startswith("<collaboration_mode>")]
    plan = modes and re.match(r"<collaboration_mode>\s*.*\bplan", modes[-1], re.I)  # its title; the text names other modes
    sandbox = metadata.get("sandbox_mode")
    if sandbox == "danger-full-access":
        return ["--permission-mode", "plan"] if plan else []  # the user's own Claude settings apply
    # Without a window Claude Code runs a project's hooks and MCP servers without asking. Plan mode
    # would also run every command that Claude Code's safety classifier approves.
    options = ["--setting-sources", "user", "--settings", '{"useAutoModeDuringPlan": false}']
    if plan:
        return [*options, "--permission-mode", "plan"]
    if sandbox == "workspace-write":
        # Read-only for GPT too: Codex starts the MCP servers it finds there, outside its sandbox.
        own = "--disallowedTools", "Edit(**/.codex/**)", "Edit(**/.agents/**)"
        return [*options, *own, "--permission-mode", "acceptEdits"]
    return [*options, "--disallowedTools", "Edit,Write,NotebookEdit", "--permission-mode", "dontAsk"]


def join_desktop():
    """Take over what systemd learns only after it has started this service at login: Claude's windows and SSH need it."""
    ask = functools.partial(subprocess.run, capture_output=True, text=True)
    own = ask(["systemctl", "--user", "show", "--property=Environment", SERVICE]).stdout  # what the user set for it stays
    desktop = ask(["systemctl", "--user", "show-environment"]).stdout
    for name, value in re.findall(r"^(DISPLAY|WAYLAND_DISPLAY|XAUTHORITY|SSH_AUTH_SOCK)=([^$].*)$", desktop, re.M):
        if not re.search(rf"\b{name}=", own):
            os.environ[name] = value


def prepare(thread, body, metadata):
    if metadata.get("turn_trigger") == "goal" and metadata.get("thread_source") != "subagent":
        # Codex repeats a goal until the model reports it as done. This error stops it.
        sys.exit("Claude cannot report a Codex goal as done, so the goal has stopped. Pick a GPT model, then use /goal resume.")
    join_desktop()
    items = body["input"]
    options = ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    options += permission_options(metadata, items)
    effort = (body.get("reasoning") or {}).get("effort")
    effort = effort if effort in EFFORTS else None
    try:
        claude_turn.current_rollout(thread)
    except SystemExit:
        if glob.glob(f"{claude_turn.CODEX_HOME}/sessions/*/*/*/rollout-*{thread}*"):
            raise  # Codex keeps this chat, but in another database, so it is not a temporary one
        prompt, cwd = unsaved_chat(items, metadata)
        command = [*claude_turn.claude_command(), "--no-session-persistence", *options, "--model", body["model"]]
        command += ["--effort", effort] if effort else []
        return claude_turn.Turn(command, prompt, cwd, "", *[lambda **_: None] * 3)
    claude_turn.stay_in_codex(thread)  # this chat may have stopped at a GPT limit before
    # A message sent while Claude works makes Codex drop that request and send a new one.
    return claude_turn.prepare(thread, "", body["model"], effort, options, wait=20, sent=latest_input(items))


def unsaved_chat(items, metadata):
    """The prompt and folder for a chat that Codex keeps no file of, such as a temporary side chat."""
    rows, cwd, parts = [], None, []
    if any("compaction" in (item.get("type") or "") for item in items):  # else the request has the whole chat
        try:  # the records of the chat it was split from
            chain = claude_turn.lineage(claude_turn.current_rollout(metadata["forked_from_thread_id"]))
            chain[-1] = chain[-1][0], metadata.get("forked_from_ordinal_exclusive")
            rows, cwd = claude_turn.read_chat(chain)
        except (KeyError, SystemExit, OSError):
            pass
    if rows:
        kept = claude_turn.newest(rows)
        if len(kept) < len(rows):
            parts.append(
                f"{len(rows) - len(kept)} earlier messages are not shown below. Search these records when you "
                "need them:\n" + "\n".join(f"- {path}" for path, _ in chain)
            )
        parts.append(claude_turn.render(kept))
    recorded, fresh = claude_turn.as_lines(rows), latest_input(items)
    for item in items:
        if item.get("role") not in ("user", "assistant"):
            continue
        for text in texts_of(item):
            if item["role"] == "user" and (folder := re.match(r"<environment_context>\s*<cwd>(.*?)</cwd>", text)):
                cwd = html.unescape(folder[1])
            if text in fresh or f"\n{text}\n" not in recorded:  # a new question can repeat an old line
                parts.append(f"### {item['role']}\n{text}")
    prompt = "Reply to the last user message of this Codex chat.\n\n" + "\n\n".join(parts)
    return prompt, claude_turn.existing(cwd)


def prepare_compact(thread, body, metadata, own_command):
    """Compact with the selected Claude model and effort, as Codex does with GPT models.

    The same model can reuse the cache of the session it summarizes.
    """
    effort = (body.get("reasoning") or {}).get("effort")
    options = ["--output-format", "stream-json", "--verbose", *permission_options(metadata, body["input"])]
    options += ["--permission-mode", "plan"]  # the last one counts
    return claude_turn.prepare(
        thread, claude_turn.SUMMARY_REQUEST, body["model"], effort if effort in EFFORTS else None,
        options, wait=20, compact=own_command, sent=latest_input(body["input"][:-1]),
    )


class Stream:
    """Writes one Responses API event stream back to Codex."""

    def __init__(self, writer):
        self.writer, self.response, self.kind, self.item, self.text = writer, f"resp_{uuid.uuid4().hex}", None, None, ""

    async def send(self, kind, **fields):
        data = json.dumps({"type": kind, **fields})
        self.writer.write(f"event: {kind}\ndata: {data}\n\n".encode())
        await self.writer.drain()

    async def start(self):
        self.writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n"
            # else Codex adds its own estimate for GPT's earlier reasoning to chat_tokens()
            b"x-reasoning-included: true\r\nConnection: close\r\n\r\n"
        )
        await self.send("response.created", response={"id": self.response})

    async def status(self, text):
        """Show live progress. The item is never completed, so it stays out of the chat history."""
        text = re.sub(r"[\s*]+", " ", text)[:100].strip()
        if self.kind != "reasoning":
            self.kind, self.item, self.part = "reasoning", f"rs_{uuid.uuid4().hex}", -1
            await self.send("response.output_item.added", item={"type": "reasoning", "id": self.item, "summary": []})
        self.part += 1
        await self.send("response.reasoning_summary_part.added", item_id=self.item, summary_index=self.part)
        # Codex reads either the delta or the done event, depending on a feature flag.
        fields = {"item_id": self.item, "summary_index": self.part}
        await self.send("response.reasoning_summary_text.delta", delta=f"**{text}**\n\n", **fields)
        await self.send("response.reasoning_summary_text.done", text=f"**{text}**\n\n", **fields)

    async def write(self, delta):
        if self.kind != "message":
            self.kind, self.item, self.text = "message", f"msg_{uuid.uuid4().hex}", ""
            await self.send("response.output_item.added", item={"type": "message", "id": self.item, "role": "assistant", "content": []})
        self.text += delta
        await self.send("response.output_text.delta", item_id=self.item, delta=delta)

    async def end_message(self, phase):
        if self.kind == "message" and self.text.strip():
            await self.send("response.output_item.done", item={
                "type": "message", "id": self.item, "role": "assistant", "phase": phase,
                "content": [{"type": "output_text", "text": self.text}],
            })
        self.kind, self.text = None if self.kind == "message" else self.kind, ""

    async def fail(self, message):
        await self.end_message("commentary")
        # Codex shows this code's message and does not retry; a retry would run Claude twice.
        await self.send("response.failed", response={"id": self.response, "error": {"code": "invalid_prompt", "message": message}})


def describe(tool):
    data = tool.get("input") or {}
    detail = next((str(data[k]) for k in ("description", "command", "file_path", "pattern", "query", "url", "prompt") if data.get(k)), "")
    return f"Claude {tool['name']}: {detail}" if detail else f"Claude {tool['name']}"


def retry_status(event):
    if reset := (event.get("usage_limit") or {}).get("resets_at"):
        return f"Claude usage limit, continues at {time.strftime('%H:%M', time.localtime(reset))}"
    if not event.get("error_status"):
        return "Connection to the Claude API failed, trying again"
    return f"Claude API error {event['error_status']}, trying again"


def error_text(result):
    text = "; ".join(result.get("errors") or []) or result.get("result") or ""
    return text.replace("Please run /login", "Run `claude auth login` in a terminal")  # Codex has no /login


def usage(tokens, output):
    return {"input_tokens": tokens, "output_tokens": output, "total_tokens": tokens + output}


async def compact(stream, thread, body, metadata):
    for own_command in (True, False):  # /compact does nothing in a session that is too short
        turn = await asyncio.to_thread(prepare_compact, thread, body, metadata, own_command)
        summary = await run_claude(stream, turn, 0, quiet=True, wait=False)
        if summary is None:
            return  # the error has been sent
        if summary:
            break
    else:
        return await stream.fail("Claude returned no summary.")
    if turn.prompt.startswith("/compact"):  # without Claude Code's wording for resuming its own session
        summary = summary.partition("\nSummary:\n")[2] or summary
        summary = summary.partition("\nIf you need specific details from before compaction")[0].strip()
    # Claude Code keeps the latest reply next to its summary, so the summary can lack it.
    if turn.reply:
        summary += "\n\nClaude's latest reply, word for word:\n\n" + turn.reply
    # The bridge's plain-text format: it turns this into a normal message for GPT models.
    packed = "ocx1:" + base64.b64encode(summary.encode()).decode()
    item = {"type": "compaction", "id": f"cmp_{uuid.uuid4().hex}", "encrypted_content": packed}
    await stream.send("response.output_item.done", item=item)
    await stream.send("response.completed", response={
        "id": stream.response, "usage": usage(chat_tokens(body["input"]), len(summary) // 4),
    })


async def run_claude(stream, turn, tokens, quiet=False, wait=True):
    """Run one Claude turn. With `quiet`, return its summary text instead of streaming it."""
    process = await asyncio.create_subprocess_exec(
        *OWN_GROUP, *turn.command, cwd=turn.cwd, limit=2**27, start_new_session=True,
        preexec_fn=claude_turn.stop_with_parent, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        # No wait where Codex shows no status: while it compacts, and in the subagents of a GPT chat.
        env=None if wait else {**os.environ, "CLAUDE_CODE_RETRY_WATCHDOG": "0"},
    )
    errors = asyncio.ensure_future(process.stderr.read())
    result, written, summary, waiting, background = {}, 0, "", False, False

    def phase(reason):
        # After a final answer Codex's window looks finished, and at the end of the turn it folds everything but
        # final answers away. So none is final once Claude has started background work: when that ends, Claude goes on.
        return "final_answer" if reason == "end_turn" and not background else "commentary"

    try:
        process.stdin.write(turn.prompt.encode())
        process.stdin.close()
        while line := await process.stdout.readline():
            event = json.loads(line)
            if waiting and event["type"] in ("assistant", "stream_event"):  # an answer for Claude or a subagent
                waiting = False
                await stream.status("Claude is working again")
            if event.get("parent_tool_use_id"):
                continue  # a Claude subagent's own messages
            if event.get("subtype") == "background_tasks_changed":
                background = True
            elif event.get("subtype") == "model_refusal_fallback":
                await stream.end_message("commentary")
                await stream.status(f"Claude's safety check stopped this reply, {event['fallback_model']} continues")
            elif event.get("subtype") == "api_retry":
                if stream.kind != "message":  # a subagent can be the one that waits, while Claude writes
                    waiting = True
                    await stream.status(retry_status(event))
            elif event["type"] == "result":
                # A background command can keep Claude running for hours after this.
                result = event
                if event.get("is_error"):
                    turn.failed()
                    await stream.end_message("commentary")
                    await stream.status(f"Claude: {error_text(event)}")
            elif quiet:
                if event.get("isSynthetic") and not summary and isinstance(event["message"]["content"], str):
                    summary = event["message"]["content"]  # what /compact replaced the conversation with
            elif event["type"] == "stream_event":
                inner = event["event"]
                delta = inner.get("delta") or {}
                if inner["type"] in ("message_start", "message_stop"):
                    await stream.end_message("commentary")  # the connection dropped while Claude wrote this
                elif inner["type"] == "content_block_start" and inner["content_block"]["type"] == "tool_use":
                    await stream.end_message("commentary")  # Codex shows no status line while a message is open
                    await stream.status(describe(inner["content_block"]))
                elif delta.get("type") == "text_delta":
                    written += len(delta["text"])
                    await stream.write(delta["text"])
                elif inner["type"] == "message_delta" and delta.get("stop_reason"):
                    await stream.end_message(phase(delta["stop_reason"]))
                    if delta["stop_reason"] == "end_turn":
                        turn.commit(ended=False)  # background work can keep Claude running for hours
            elif event["type"] == "assistant":
                for block in event["message"]["content"]:
                    if block["type"] == "tool_use":
                        await stream.end_message("commentary")
                        await stream.status(describe(block))
                    elif "thinking" in block["type"] and stream.kind == "message":
                        await stream.write("\n\n")  # Claude thought between two parts of this reply
                    elif block["type"] == "text" and not event.get("error") and block["text"] not in stream.text:
                        # After a failed stream Claude Code can fetch the reply in one piece. No message_delta follows.
                        written += len(block["text"])
                        await stream.end_message("commentary")
                        await stream.write(block["text"])
                        await stream.end_message(phase(event["message"].get("stop_reason")))
        code = await process.wait()
        if code or not result or result.get("is_error"):
            detail = result.get("is_error") and error_text(result) or (await errors).decode(errors="replace").strip()[-600:]
            return await stream.fail(f"Claude: {detail or f'stopped with exit code {code}'}")
        # What /compact itself answers is never the summary, only an error such as "No messages to compact".
        answer = summary if turn.prompt.startswith("/compact") else result.get("result") or ""
        if quiet and answer and not summary and result.get("num_turns") == 0:  # a hook of the user's own blocked it
            return await stream.fail(answer.partition("\n\nOriginal prompt:")[0])
        if answer or not quiet:
            turn.commit()  # not at a result event: after a stop, one about old background work comes first
        if quiet:
            return answer
        if not written and answer:  # such as why a hook of the user's own blocked the message
            await stream.write(answer.partition("\n\nOriginal prompt:")[0])
        await stream.end_message("final_answer")
        await stream.send("response.completed", response={"id": stream.response, "usage": usage(tokens, written // 4)})
    finally:
        errors.cancel()
        if process.returncode is None:
            # Claude stops its own commands on both. SIGINT also keeps the reply it is writing in its session.
            process.send_signal(signal.SIGINT if stream.text else signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), 10)
            except asyncio.TimeoutError:
                process.kill()
        turn.release()


async def claude(reader, writer, thread, body, metadata, compacting):
    stream = Stream(writer)
    await stream.start()

    async def heartbeat():
        while True:
            await asyncio.sleep(HEARTBEAT)
            await stream.send("response.in_progress", response={"id": stream.response})

    async def work():
        try:
            if compacting:
                return await compact(stream, thread, body, metadata)
            turn = await asyncio.to_thread(prepare, thread, body, metadata)
            wait = metadata.get("subagent_kind") != "thread_spawn"
            await run_claude(stream, turn, chat_tokens(body["input"]), wait=wait)
        except SystemExit as error:
            await stream.fail(str(error))
        except ConnectionError:
            raise
        except Exception as error:
            problem = f"{type(error).__name__}: {error}"  # repr() leaves out a file's name
            print(f"Claude turn failed: {problem}", file=sys.stderr, flush=True)
            await stream.fail(f"{SERVICE}: {problem}")

    # reader.read() returns when Codex hangs up (Esc), which cancels the work.
    await first_done(work(), heartbeat(), reader.read())


def login_token():
    """The token of the Codex login on disk, or "" when signed out."""
    try:
        with open(claude_turn.CODEX_HOME / "auth.json") as handle:
            return (json.load(handle).get("tokens") or {}).get("access_token") or ""
    except FileNotFoundError:
        return ""


async def reload_login():
    """Make Codex's shared background server read auth.json again.

    The server never notices a `codex login`, so after a logout it goes on sending requests
    without a login. Listing the apps is the one call that makes it read the file. The new
    login cancels whatever it is sending at that moment, so answer Codex first.
    """
    # The link's target, because a socket path has to be shorter than 108 bytes.
    socket = os.path.realpath(claude_turn.CODEX_HOME / "app-server-control/app-server-control.sock")
    calls = (
        # Codex takes this client name for its own and changes nothing else because of it.
        {"id": "login-1", "method": "initialize", "params": {"clientInfo": {"name": "codex_app_server_daemon", "version": "0"}}},
        {"id": "login-2", "method": "app/list", "params": {"forceRefetch": True}},
    )
    try:
        reader, writer = await asyncio.open_unix_connection(socket, limit=2**24)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            writer.write(
                "GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n".encode()
            )
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 60)
            for call in calls:
                # One WebSocket text frame. Padding to 126 bytes keeps the length field at one size.
                data = json.dumps(call).encode().ljust(126)
                writer.write(b"\x81\xfe" + len(data).to_bytes(2, "big") + bytes(4) + data)
                await asyncio.wait_for(reader.readuntil(call["id"].encode()), 60)
        finally:
            writer.close()
        print("Codex had no login in memory; it has read auth.json again", file=sys.stderr, flush=True)
    except Exception as error:
        print(f"could not reload Codex's login: {error!r}", file=sys.stderr, flush=True)


async def handle(reader, writer):
    login_lost = False
    try:
        first, headers, fields, body = await read_request(reader)
        method, target, _ = first.split(" ", 2)
        path = target.partition("?")[0]
        if path == "/claude-gateway/health":
            upstream()
            return await respond(writer, "200 OK", b"ok", "text/plain")
        if method == "GET" and path == "/v1/models":
            return await models(writer, first, headers)
        data = request_bytes(first, headers, body)
        if method == "POST" and path == "/v1/responses":
            plain = body
            if fields.get("content-encoding") == "zstd":
                plain = zstandard.ZstdDecompressor().decompressobj().decompress(body)
            parsed = json.loads(plain)
            token, sent = login_token(), fields.get("authorization", "")
            login_lost = bool(token and not sent)
            if parsed.get("model") in MODELS:
                if not sent:
                    stream = Stream(writer)
                    await stream.start()
                    return await stream.fail(
                        "Codex had lost its sign-in and is reading it again. Send your message again in a few "
                        "seconds. If you keep seeing this, reopen this Codex window." if token else
                        "Codex is signed out. Open a new codex window, sign in there, then send your message again."
                    )
                # Claude can edit files, so accept only Codex itself, proven by its own login token.
                if not token or not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                    return await respond(writer, "401 Unauthorized", b'{"error":{"message":"Not signed in to Codex"}}')
                items = parsed.get("input") or [{}]
                metadata = json.loads({**fields, **(parsed.get("client_metadata") or {})}.get("x-codex-turn-metadata", "{}"))
                thread = str(uuid.UUID(fields["thread-id"]))
                compacting = items[-1].get("type") == "compaction_trigger"
                turn = metadata.get("request_kind", "turn") == "turn" and metadata.get("thread_source") != "system"
                if compacting or turn:
                    return await claude(reader, writer, thread, parsed, metadata, compacting)
                # Codex's own background requests, such as recaps, must not start a full Claude run.
                parsed["model"] = BACKGROUND_GPT
                headers = [[n, f" model={parsed['model']}" if n.lower() == "x-codex-routing-hint" else v] for n, v in headers]
                data = request_bytes(first, headers, json.dumps(parsed).encode(), drop=("content-encoding",))
        await forward(reader, writer, data)
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    except (Exception, SystemExit) as error:
        print(f"{error!r}", file=sys.stderr, flush=True)
        if not writer.is_closing():
            await respond(writer, "502 Bad Gateway", json.dumps({"error": {"message": f"{SERVICE}: {error}"}}).encode())
    finally:
        writer.close()
        if login_lost:
            await asyncio.sleep(1)  # let Codex show the answer first
            await reload_login()


async def main():
    upstream()  # refuse to start on the port the bridge still uses
    server = await asyncio.start_server(handle, "127.0.0.1", own_port(), limit=2**20)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
