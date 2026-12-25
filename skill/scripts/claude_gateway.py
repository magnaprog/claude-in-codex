#!/usr/bin/env python3
"""Adds Claude models to Codex's /model menu.

Codex -> this gateway -> the ChatGPT web bridge -> OpenAI. The gateway listens on the port
in Codex's config.toml and the bridge on the port in its own config.json; route.py keeps
the two apart. Everything passes through unchanged except two things:
- GET /v1/models gains the Claude entries below, and its version tag is marked.
- A turn on one of those models runs the official `claude` program, which signs in and
  uses the plan by itself. This gateway never reads or sends a Claude credential.
"""
import asyncio
import base64
import hmac
import json
import os
import re
import signal
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import claude_turn
import zstandard

BRIDGE_HOME = Path(os.environ.get("CODEX_CHATGPT_WEB_HOME", Path.home() / ".codex-chatgpt-web"))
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
FALLBACK_GPT = "gpt-6.2-sol"


def codex_port():
    """The port Codex calls. The bridge records there what it wrote into config.toml."""
    journal = json.loads((BRIDGE_HOME / "codex/integration-journal.json").read_text())
    return urlsplit(journal["installed"]["openai_base_url"]).port


def bridge_port():
    return json.loads((BRIDGE_HOME / "config.json").read_text())["port"]


def upstream():
    port = bridge_port()
    if port == codex_port():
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
            input_modalities=["text"],  # only text reaches Claude, so Codex should refuse images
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
    mention it. Otherwise Codex keeps renewing a cached list that has no Claude in it."""
    return re.sub(rb'(?im)^((?:x-models-)?etag:[^\r\n]*?)("?)(?=\r$)', rb"\1+claude\2", head)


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
    constant stands for those and for GPT's instructions.
    """
    return 12_000 + sum(estimate_tokens(i) for i in items if i.get("type") != "additional_tools")


def estimate_tokens(value):
    if isinstance(value, dict):
        return sum(estimate_tokens(v) for v in value.values())
    if isinstance(value, list):
        return sum(estimate_tokens(v) for v in value)
    if isinstance(value, str):
        return 2000 if value.startswith("data:") else len(value) // 4
    return 0


def text_of(item):
    content = item.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text") or "" for part in content or [] if isinstance(part, dict)).strip()


def latest_input(items):
    """What this request adds since the last reply, without Codex's own context blocks."""
    fresh = []
    for item in reversed(items):
        if item.get("role") == "assistant" or str(item.get("type", "")).endswith("_output"):
            break
        text = text_of(item) if item.get("role") == "user" else ""
        if text and not text.startswith(("<environment_context>", "<skill>", "# AGENTS.md", "<user_shell_command>")):
            fresh.append(text)
    return "\n\n".join(reversed(fresh))


def permission_options(metadata, items):
    """Never let Claude do more than this Codex chat allows."""
    modes = [text_of(i) for i in items if "<collaboration_mode>" in text_of(i)]
    if modes and re.match(r"\s*#* *plan", modes[-1].rpartition("<collaboration_mode>")[2], re.I):
        return ["--permission-mode", "plan"]
    sandbox = metadata.get("sandbox_mode")
    if sandbox == "danger-full-access":
        return []  # the user's own Claude settings apply
    return ["--permission-mode", "acceptEdits" if sandbox == "workspace-write" else "dontAsk"]


def prepare(thread, body, metadata):
    items = body["input"]
    options = ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    options += permission_options(metadata, items)
    effort = (body.get("reasoning") or {}).get("effort")
    effort = effort if effort in EFFORTS else None
    message = latest_input(items)
    try:
        chain = claude_turn.lineage(claude_turn.current_rollout(thread))
    except (SystemExit, OSError):
        # Side chats and other unsaved threads have no rollout: send what Codex sent.
        rows = [
            f"### {item['role']}\n{text_of(item)}" for item in items
            if item.get("role") in ("user", "assistant") and text_of(item)
        ]
        prompt = "Reply to the last user message of this Codex chat.\n\n" + "\n\n".join(rows)
        command = [str(claude_turn.CLAUDE), "-p", "--no-session-persistence", *options, "--model", body["model"]]
        cwd = re.search(r"<cwd>(.*?)</cwd>", prompt)
        cwd = cwd[1] if cwd and os.path.isdir(cwd[1]) else os.path.expanduser("~")
        command += ["--effort", effort] if effort else []
        return claude_turn.Turn(command, prompt, cwd, *[lambda: None] * 3)
    users = [text for _, role, text in claude_turn.messages(chain[-1:]) if role == "User"]
    if any(message and (message in text or text in message) for text in users[-3:]):
        message = ""  # already recorded in the chat, so it is sent from there
    # A message sent while Claude works makes Codex drop that request and send a new one.
    return claude_turn.prepare(thread, message, body["model"], effort, options, wait=20)


def prepare_compact(thread, body, own_command):
    """Compact with the selected Claude model and effort, as Codex does with GPT models.

    The same model can reuse the cache of the session it summarizes.
    """
    effort = (body.get("reasoning") or {}).get("effort")
    options = ["--output-format", "stream-json", "--verbose", "--permission-mode", "plan"]
    return claude_turn.prepare(
        thread, claude_turn.SUMMARY_REQUEST, body["model"], effort if effort in EFFORTS else None,
        options, wait=20, compact=own_command,
    )


def last_gpt_model(thread):
    model = FALLBACK_GPT
    for path, _ in claude_turn.lineage(claude_turn.current_rollout(thread)):
        with open(path, "rb") as handle:
            for line in handle:
                if b'"turn_context"' in line[:200]:
                    slug = json.loads(line)["payload"].get("model") or ""
                    model = slug if slug.startswith("gpt-") else model
    return model


class Stream:
    """Writes one Responses API event stream back to Codex."""

    def __init__(self, writer):
        self.writer, self.response, self.kind, self.item, self.text = writer, f"resp_{uuid.uuid4().hex}", None, None, ""
        self.part = 0

    async def send(self, kind, **fields):
        data = json.dumps({"type": kind, **fields})
        self.writer.write(f"event: {kind}\ndata: {data}\n\n".encode())
        await self.writer.drain()

    async def start(self):
        self.writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n")
        await self.send("response.created", response={"id": self.response})

    async def status(self, text):
        """Show live progress. The item is never completed, so it stays out of the chat history."""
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
        self.kind = None if self.kind == "message" else self.kind

    async def fail(self, message):
        # Codex shows this code's message and does not retry; a retry would run Claude twice.
        await self.send("response.failed", response={"id": self.response, "error": {"code": "invalid_prompt", "message": message}})


def describe(tool):
    data = tool.get("input") or {}
    detail = next((str(data[k]) for k in ("description", "command", "file_path", "pattern", "query", "url", "prompt") if data.get(k)), "")
    return re.sub(r"[\s*]+", " ", f"Claude {tool['name']}: {detail}" if detail else f"Claude {tool['name']}")[:100].strip()


def usage(tokens, output):
    return {
        "input_tokens": tokens, "input_tokens_details": None,
        "output_tokens": output, "output_tokens_details": None, "total_tokens": tokens + output,
    }


async def compact(stream, thread, body):
    summary = ""
    for own_command in (True, False):  # /compact does nothing in a session that is too short
        turn = await asyncio.to_thread(prepare_compact, thread, body, own_command)
        summary = await run_claude(stream, turn, 0, quiet=True)
        if summary is None:
            return  # the error has been sent
        if summary:
            break
    else:
        return await stream.fail("Claude returned no summary.")
    # Keep the summary itself, without Claude Code's wording for resuming its own session.
    summary = summary.partition("\nSummary:\n")[2] or summary
    summary = summary.partition("\nIf you need specific details from before compaction")[0].strip()
    # The bridge's plain-text format: it turns this into a normal message for GPT models.
    packed = "ocx1:" + base64.b64encode(summary.encode()).decode()
    item = {"type": "compaction", "id": f"cmp_{uuid.uuid4().hex}", "encrypted_content": packed}
    await stream.send("response.output_item.done", item=item)
    await stream.send("response.completed", response={
        "id": stream.response, "usage": usage(chat_tokens(body["input"]), len(summary) // 4),
    })


async def run_claude(stream, turn, tokens, quiet=False):
    """Run one Claude turn. With `quiet`, return its summary text instead of streaming it."""
    process = await asyncio.create_subprocess_exec(
        *turn.command, cwd=turn.cwd, limit=2**27, start_new_session=True,
        preexec_fn=claude_turn.stop_with_parent, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    errors = asyncio.ensure_future(process.stderr.read())
    result, written, summary = None, 0, ""
    try:
        process.stdin.write(turn.prompt.encode())
        process.stdin.close()
        while line := await process.stdout.readline():
            event = json.loads(line)
            if event.get("parent_tool_use_id"):
                continue  # a Claude subagent's own messages
            if quiet and event["type"] != "result":
                content = (event.get("message") or {}).get("content")
                if event.get("isSynthetic") and isinstance(content, str) and not summary:
                    summary = content  # what /compact replaced the conversation with
            elif event["type"] == "stream_event":
                inner = event["event"]
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta":
                    written += len(delta["text"])
                    await stream.write(delta["text"])
                elif inner["type"] == "message_delta" and delta.get("stop_reason"):
                    await stream.end_message("commentary" if delta["stop_reason"] == "tool_use" else "final_answer")
            elif event["type"] == "assistant":
                for block in event["message"]["content"]:
                    if block["type"] == "tool_use":
                        await stream.end_message("commentary")
                        await stream.status(describe(block))
            elif event["type"] == "result":
                result = event
        code = await process.wait()
        if code or not result or result.get("is_error"):
            turn.failed()
            detail = (result or {}).get("result") or (await errors).decode(errors="replace").strip()[-600:]
            return await stream.fail(f"Claude: {detail or f'stopped with exit code {code}'}")
        turn.commit()
        if quiet:
            asked = claude_turn.SUMMARY_REQUEST in turn.prompt
            return summary or (result.get("result") or "" if asked else "")
        await stream.end_message("final_answer")
        await stream.send("response.completed", response={"id": stream.response, "usage": usage(tokens, written // 4)})
    finally:
        errors.cancel()
        if process.returncode is None:
            process.send_signal(signal.SIGTERM)  # Claude stops its own commands on SIGTERM
            try:
                await asyncio.wait_for(process.wait(), 10)
            except asyncio.TimeoutError:
                process.kill()
        turn.release()


async def claude(reader, writer, fields, body, compacting):
    stream = Stream(writer)
    await stream.start()

    async def heartbeat():
        while True:
            await asyncio.sleep(HEARTBEAT)
            await stream.send("response.in_progress", response={"id": stream.response})

    async def work():
        try:
            metadata = json.loads(fields.get("x-codex-turn-metadata", "{}"))
            thread = str(uuid.UUID(fields["thread-id"]))
            if compacting:
                return await compact(stream, thread, body)
            turn = await asyncio.to_thread(prepare, thread, body, metadata)
            await run_claude(stream, turn, chat_tokens(body["input"]))
        except SystemExit as error:
            await stream.fail(str(error))
        except (ConnectionError, asyncio.CancelledError):
            raise
        except Exception as error:
            print(f"Claude turn failed: {error!r}", file=sys.stderr, flush=True)
            await stream.fail(f"Claude gateway error: {error!r}")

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
    """Make Codex's shared background service read auth.json again.

    The service never notices a `codex login`, so after a logout it goes on sending requests
    without a login. Listing the apps is the one call that makes it read the file. The new
    login cancels whatever it is sending at that moment, so answer Codex first.
    """
    socket = str(claude_turn.CODEX_HOME / "app-server-control/app-server-control.sock")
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
        if method == "POST" and path in ("/v1/responses", "/v1/responses/compact"):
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
                        "Codex had lost its sign-in. It is back now: send your message again. "
                        "If you keep seeing this, reopen this Codex window." if token else
                        "Codex is signed out. Open a new codex window, sign in there, then send your message again."
                    )
                # Claude can edit files, so accept only Codex itself, proven by its own login token.
                if not token or not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                    return await respond(writer, "401 Unauthorized", b'{"error":{"message":"Not signed in to Codex"}}')
                items = parsed.get("input") or [{}]
                kind = json.loads(fields.get("x-codex-turn-metadata", "{}")).get("request_kind", "turn")
                compacting = items[-1].get("type") == "compaction_trigger"
                if path == "/v1/responses" and (compacting or kind == "turn"):
                    return await claude(reader, writer, fields, parsed, compacting)
                # Codex's other background requests must not start a full Claude run.
                parsed["model"] = await asyncio.to_thread(last_gpt_model, fields["thread-id"])
                headers = [[n, f" model={parsed['model']}" if n.lower() == "x-codex-routing-hint" else v] for n, v in headers]
                data = request_bytes(first, headers, json.dumps(parsed).encode(), drop=("content-encoding",))
        await forward(reader, writer, data)
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    except Exception as error:
        print(f"{error!r}", file=sys.stderr, flush=True)
        if not writer.is_closing():
            await respond(writer, "502 Bad Gateway", json.dumps({"error": {"message": f"Claude gateway: {error}"}}).encode())
    finally:
        writer.close()
        if login_lost:
            await asyncio.sleep(1)  # let Codex show the answer first
            await reload_login()


async def main():
    os.umask(0o077)
    upstream()  # refuse to start on the port the bridge still uses
    server = await asyncio.start_server(handle, "127.0.0.1", codex_port(), limit=2**20)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
