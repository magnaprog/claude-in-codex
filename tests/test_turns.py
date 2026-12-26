#!/usr/bin/env python3
"""Checks what Claude receives from a chat and what Codex gets back.

Run: python3 tests/test_turns.py
"""
import argparse
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

FOLDER = tempfile.TemporaryDirectory()  # removed at the end
HOME = Path(FOLDER.name)
CODEX = HOME / ".codex"
os.environ.update(HOME=str(HOME), CODEX_HOME=str(CODEX), CLAUDE_CONFIG_DIR=str(HOME / ".claude"))
os.environ["PATH"] = f"{HOME}/.local/bin:/usr/bin:/bin"  # no unsnooze
os.environ["SSH_AUTH_SOCK"] = "/own"  # as set by the user for the service
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).parent.parent / "skill/scripts"))
import claude_gateway  # noqa: E402
import claude_turn  # noqa: E402
import route  # noqa: E402

for folder in (".local/bin", ".codex/sessions/2026/01/01", ".codex/archived_sessions", ".claude/sessions", ".claude/projects/p", "work", "moved"):
    (HOME / folder).mkdir(parents=True)
(CODEX / "auth.json").write_text(json.dumps({"tokens": {"access_token": "secret"}}))
database = sqlite3.connect(CODEX / "state_5.sqlite")
database.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT)")
# Stand-ins. This one for Claude Code notes how it was started, prints the lines of its script, and notes a SIGINT.
(HOME / ".local/bin/claude").write_text(f"""#!/usr/bin/python3
import json, os, signal, sys, time
signal.signal(signal.SIGINT, signal.default_int_handler)  # a script starts its background jobs with SIGINT ignored
open("{HOME}/waits", "w").write(os.environ["CLAUDE_CODE_RETRY_WATCHDOG"])
open("{HOME}/display", "w").write(os.environ["DISPLAY"] + os.environ["SSH_AUTH_SOCK"])
with open("{HOME}/runs", "a") as runs:
    runs.write(json.dumps([sys.argv[1:], sys.stdin.read(), os.getcwd()]) + "\\n")
for option in ("--session-id", "--resume"):
    if option in sys.argv:
        open("{HOME}/.claude/projects/p/" + sys.argv[sys.argv.index(option) + 1] + ".jsonl", "a").close()
try:
    for line in open("{HOME}/script"):
        if line == "exit 1\\n":
            sys.exit(1)
        time.sleep(3) if line == "wait\\n" else print(line, end="", flush=True)
except KeyboardInterrupt:
    open("{HOME}/interrupted", "w").close()
""")
(HOME / ".local/bin/systemctl").write_text(f"""#!/bin/sh
case "$*" in
*show-environment) echo DISPLAY=:7; echo SSH_AUTH_SOCK=/desktop;;
*Environment*) echo "Environment=WAYLAND_DISPLAY=x SSH_AUTH_SOCK=/own";;
*) echo {os.getpid()};;
esac
""")
for program in ("claude", "systemctl"):
    (HOME / ".local/bin" / program).chmod(0o755)
OPUS, GPT = "claude-opus-5-6", "gpt-6.2-sol"
FULL = {"sandbox_mode": "danger-full-access"}
OK = {"type": "result", "is_error": False, "result": "done"}
bridged = []


def text(value):
    return {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": value}}}


def reply(value, **fields):
    message = {"content": [{"type": "text", "text": value}], "stop_reason": "end_turn"}
    return {"type": "assistant", "message": message, **fields}


def stop(reason="end_turn"):
    return {"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": reason}}}


def system(subtype, **fields):
    return {"type": "system", "subtype": subtype, **fields}


begin, end = ({"type": "stream_event", "event": {"type": kind}} for kind in ("message_start", "message_stop"))


class Chat:
    """One Codex chat with its record file."""

    def __init__(self, parent=None, end=None):
        self.id, self.ordinal = str(uuid.uuid4()), end or 0
        self.path = CODEX / f"sessions/2026/01/01/rollout-{self.id}.jsonl"
        base = {"thread_id": parent.id, "end_ordinal_exclusive": end} if parent else None
        self.add("session_meta", cwd=str(HOME / "work"), history_base=base)
        database.execute("INSERT INTO threads VALUES (?, ?)", (self.id, str(self.path)))
        database.commit()

    def add(self, kind, **payload):
        with self.path.open("a") as file:
            file.write(json.dumps({"ordinal": self.ordinal, "type": kind, "payload": payload}) + "\n")
        self.ordinal += 1
        return self.ordinal - 1

    def item(self, kind, **fields):
        return self.add("event_msg", type="item_completed", item={"type": kind, **fields})

    def says(self, value):
        return self.item("UserMessage", content=[{"type": "text", "text": value}])

    def answers(self, value):
        return self.item("AgentMessage", content=[{"type": "Text", "text": value}])

    def model(self, name, folder="work"):
        return self.add("turn_context", model=name, cwd=str(HOME / folder))

    def rewound(self, end):
        """Rewind this chat to before the record `end`. Returns the new rest of it."""
        path = database.execute("SELECT rollout_path FROM threads WHERE id = ?", (self.id,)).fetchone()[0]
        child = Chat(argparse.Namespace(id=Path(path).stem.removeprefix("rollout-")), end)
        database.execute("DELETE FROM threads WHERE id = ?", (self.id,))
        database.execute("UPDATE threads SET id = ? WHERE id = ?", (self.id, child.id))
        database.commit()
        return child


async def ask(thread, items, script=(OK,), hang_up=None, model=OPUS, **metadata):
    """Send one request as Codex does. Returns (events, [Claude's options, prompt, folder] or None)."""
    (HOME / "runs").write_text("")
    (HOME / "script").write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in script))
    reader, writer = await asyncio.open_connection("127.0.0.1", ask.port)
    turn = {"x-codex-turn-metadata": json.dumps({**FULL, **metadata})}
    body = json.dumps({"model": model, "input": items, "client_metadata": turn}).encode()
    head = {
        "authorization": "Bearer secret", "thread-id": thread, "content-length": len(body),
        "x-codex-routing-hint": f"model={model}",
    }
    lines = [f"{name}: {value}" for name, value in head.items()]
    writer.write("\r\n".join(["POST /v1/responses HTTP/1.1", *lines, "", ""]).encode() + body)
    answer, chunk = b"", b"x"
    while chunk:
        try:
            chunk = await asyncio.wait_for(reader.read(65536), hang_up)
            answer += chunk
        except asyncio.TimeoutError:
            if (HOME / "runs").read_text():  # Esc, but not before Claude has started
                break
    writer.close()
    if hang_up:
        await asyncio.sleep(0.5)
    runs = [json.loads(line) for line in (HOME / "runs").read_text().splitlines()]
    return [json.loads(line[6:]) for line in answer.decode().splitlines() if line.startswith("data: ")], runs[-1] if runs else None


def user(*texts):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": t} for t in texts]}


def shown(events):
    """The finished messages, and the status lines."""
    done = [e["item"] for e in events if e["type"] == "response.output_item.done"]
    status = [e["delta"].strip("*\n") for e in events if e["type"] == "response.reasoning_summary_text.delta"]
    return [(i["phase"], i["content"][0]["text"]) for i in done if i["type"] == "message"], status


async def check_messages():
    chat = Chat()
    chat.model(GPT)
    chat.says("first question")
    chat.answers("GPT's answer")
    chat.item("Plan", text="GPT's plan")
    chat.item("FunctionCallOutput", name="send_message_to_thread", output="<codex_delegation>a task</codex_delegation>")
    chat.model(OPUS, "moved")
    chat.says("[image]\nand now you")
    fresh = [user("<subagent_notification>old"), {"type": "compaction"}, user("# AGENTS.md instructions", "[image]\nand now you", "<subagent_notification>agent done")]
    _, (command, prompt, folder) = await ask(chat.id, fresh)
    for part in ("first question", "GPT's answer", "GPT's plan", "a task", "agent done", "latest User message"):
        assert part in prompt, (part, prompt)
    assert prompt.count("and now you") == 1, prompt
    assert "# AGENTS.md instructions" not in prompt and "<subagent_notification>old" not in prompt, prompt
    assert f"{CODEX}/AGENTS.md" in prompt, prompt
    assert "--session-id" in command and "--permission-mode" not in command, command
    assert folder == f"{HOME}/moved", folder
    assert (HOME / "display").read_text() == ":7/own"

    # Only what is new, without Claude's own replies, but with a review: that ran in a chat of its own.
    chat.answers("Claude's answer")
    chat.item("ExitedReviewMode")
    chat.answers("the review")
    chat.model(OPUS)
    chat.item("FunctionCallOutput", name="send_message_to_thread", output="second task")
    shell = "<user_shell_command>\n<command>\n{}\n</command>\n<result>\nExit code: {}\nseen</result>"
    chat.add("event_msg", type="thread_settings_applied", thread_settings={"cwd": f"{HOME}/moved"})  # by `codex resume` there
    commands = [user(shell.format(*run)) for run in (("grep ask-claude .", 0), ("ask-claude hi", 0), ("ask-claude refused", 1))]
    _, (command, prompt, folder) = await ask(chat.id, [user("continue"), {"role": "assistant"}, *commands])
    assert folder == f"{HOME}/moved", folder
    assert "--resume" in command and "first question" not in prompt and "Claude's answer" not in prompt, prompt
    assert "### Review" in prompt and "latest Delivered message" in prompt and "ask-claude hi" not in prompt, prompt
    assert prompt.count("<user_shell_command>") == 2 and f"{CODEX}/AGENTS.md" in prompt, prompt

    # The rules of a side chat come before its question, and say that only what follows them counts.
    chat.says("side question")
    _, (_, prompt, _) = await ask(chat.id, [{"role": "assistant"}, user("the rules"), user("side question")])
    assert "side question" in prompt.partition("the rules")[2], prompt

    # The chat's folder was deleted: Claude must not work in another one.
    chat.says("clean up")
    chat.model(OPUS, "gone")
    events, run = await ask(chat.id, [])
    assert f"{HOME}/gone is gone" in events[-1]["response"]["error"]["message"] and not run, (events, run)
    chat.model(OPUS)

    # Stopped while Claude wrote a command after its last text: its session lacks that text, the chat has it.
    # The next turn does not count before it has ended or answered. First it reports work that the stop ended.
    await ask(chat.id, [], ["wait", OK], hang_up=1)
    assert not (HOME / "interrupted").exists()
    chat.answers("I look")
    chat.answers("my plan")
    chat.add("event_msg", type="turn_aborted", reason="interrupted")
    chat.says("the plan is wrong")
    for script, hang_up in (([{**OK, "result": ""}, "wait", OK], 1), ([OK], None)):
        _, (_, prompt, _) = await ask(chat.id, [], script, hang_up)
        assert re.search(r"clean up\n.*### Claude \S+\nmy plan\n.*### Turn stopped .*the plan is wrong", prompt, re.S), prompt
        assert "I look" not in prompt, prompt

    # Stopped halfway, then rewound: Claude has seen the withdrawn message.
    chat.answers("done")
    start = chat.says("delete the results")
    _, run = await ask(chat.id, [], [text("I delete"), "wait", OK], hang_up=1)
    assert (HOME / "interrupted").exists()  # makes Claude Code keep a half-written reply
    assert run and subprocess.run(["pgrep", "-P", str(os.getpid()), "-x", "claude"]).returncode == 1  # Claude has ended
    child = chat.rewound(start)
    await ask(chat.id, [{"type": "compaction_trigger"}], ["wait", OK], hang_up=1)  # does not hide the rewind
    child.says("keep the results")
    failed = {"type": "result", "is_error": True, "result": "limit", "errors": ["the reason"]}
    events, (_, prompt, _) = await ask(chat.id, [], [failed])
    assert "The user rewound" in prompt and "keep the results" in prompt and "delete" not in prompt.partition("New chat")[2], prompt
    assert events[-1]["response"]["error"]["message"] == "Claude: the reason", events
    _, (_, prompt, _) = await ask(chat.id, [])  # still told after the failed turn
    assert "The user rewound" in prompt, prompt
    chat.path.rename(CODEX / "archived_sessions" / chat.path.name)  # must not look like another rewind
    child.says("next")
    _, (_, prompt, _) = await ask(chat.id, [])
    assert "The user rewound" not in prompt and "keep the results" not in prompt, prompt

    # A rewind of messages that Claude never saw is not told, also not after a turn that failed.
    child.model(GPT)
    child = chat.rewound(child.says("for GPT"))
    turn = child.model(OPUS)
    child.says("for Claude")
    for script in ([failed], [OK]):
        _, (_, prompt, _) = await ask(chat.id, [], script)
        assert "for Claude" in prompt and "The user rewound" not in prompt, prompt
    chat.rewound(turn).says("instead")  # gets the number of a message that Claude has answered
    _, (_, prompt, _) = await ask(chat.id, [])
    assert "The user rewound" in prompt and "instead" in prompt, prompt


async def check_old_records():
    """A chat in Codex's older format, whose records have no numbers, and an answered question."""
    chat = Chat()
    chat.add("event_msg", type="thread_rolled_back", num_turns=1)  # nothing to take back yet
    for message in ("withdrawn", "withdrawn too"):
        chat.add("event_msg", type="user_message", message=message)
        chat.add("retained_context", type="verified_answer", questions=[{"question": "Really?", "answer": "yes"}])
    chat.add("event_msg", type="thread_rolled_back", num_turns=2)
    chat.add("event_msg", type="user_message", message="[Image #1] what is this?", local_images=["/tmp/a.png"])
    chat.add("event_msg", type="exited_review_mode")
    chat.add("event_msg", type="agent_message", message="a finding")
    chat.add("retained_context", type="verified_answer", questions=[{"question": "Which one?", "answer": "this"}])
    records = chat.path.read_text()
    chat.path.write_text(re.sub(r'"ordinal": \d+, ', "", records))
    _, (_, prompt, _) = await ask(chat.id, [])
    for part in ("[local_image: /tmp/a.png]\n[Image #1] what is this?", "### Review [9]\na finding", "Which one?\nAnswer: this"):
        assert part in prompt, (part, prompt)
    assert "withdrawn" not in prompt, prompt

    # `codex migrate-rollouts` numbers the records, and leaves some out.
    chat.path.write_text(records.splitlines(keepends=True)[0])
    chat.ordinal = 1
    start = chat.says("after the conversion")
    _, (_, prompt, _) = await ask(chat.id, [], ["exit 1"])
    assert "after the conversion" in prompt and "The user rewound" not in prompt, prompt
    chat.rewound(start).says("instead")
    _, (_, prompt, _) = await ask(chat.id, [])
    assert "The user rewound" in prompt and "instead" in prompt, prompt


async def check_replies():
    chat = Chat()
    chat.says("question")
    limit = system("api_retry", error_status=429, usage_limit={"resets_at": time.mktime((2026, 1, 2, 4, 50, 0, 0, 0, -1))})
    other, offline = system("api_retry", error_status=529), system("api_retry", error_status=None, error="unknown")
    waiting, again = "Claude usage limit, continues at 04:50", "Claude is working again"
    events, _ = await ask(chat.id, [], [
        begin, text("I start"), other, text(" here"), reply("I start here"), stop("tool_use"), end, limit, other,
        begin, text("The te"), begin, text("The te"), end, offline, reply("The tests pass. Done."), begin, reply("Done."), OK,
    ])
    messages, status = shown(events)
    assert messages == [
        ("commentary", "I start here"), ("commentary", "The te"), ("commentary", "The te"),
        ("final_answer", "The tests pass. Done."), ("final_answer", "Done."),
    ], messages
    assert status == [waiting, "Claude API error 529, trying again", again, "Connection to the Claude API failed, trying again", again], status
    assert events[-1]["type"] == "response.completed", events[-1]

    # Codex shows a status line only while no message is open, and none after a final answer. So a tool call
    # closes the message before it, and a reply is not final while something of Claude's runs in the background.
    # Nor is one after that, because Codex would fold the earlier reply away.
    chat.says("go on")
    tool = {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Bash"}}}
    thought = {"type": "assistant", "message": {"content": [{"type": "thinking"}]}}
    prompt, answer = ({"type": kind, "message": {"content": []}, "parent_tool_use_id": "agent"} for kind in ("user", "assistant"))
    fallback = system("model_refusal_fallback", fallback_model="claude-x")
    events, _ = await ask(chat.id, [], [
        begin, text("No"), stop("refusal"), end, begin, text("No"), fallback, stop("refusal"), end,
        begin, text("Cut"), stop("max_tokens"), end,
        begin, text("I look"), tool, system("background_tasks_changed", tasks=[{}]), begin, text("Started"), stop(), end,
        reply("In one piece"), limit, prompt, limit, answer, limit, system("background_tasks_changed", tasks=[]),
        begin, text("All"), thought, text("done"), stop(), end, OK,
    ])
    messages, status = shown(events)
    assert messages == [("commentary", part) for part in ("No", "No", "Cut", "I look", "Started", "In one piece", "All\n\ndone")], messages
    stopped = "Claude's safety check stopped this reply, claude-x continues"
    assert status == [stopped, "Claude Bash", waiting, waiting, again, waiting, again], status

    # A question is sent again until Claude has answered it. If background work keeps that turn open, it can still be
    # stopped, and then Claude's last text is sent again.
    chat.says("a question")
    await ask(chat.id, [], [begin, text("I look"), stop("tool_use"), end, "wait", OK], hang_up=1)
    _, (_, prompt, _) = await ask(chat.id, [], [begin, text("An answer"), stop(), end, "wait", OK], hang_up=1)
    assert "a question" in prompt, prompt
    chat.model(OPUS)
    chat.answers("a later plan")
    chat.says("another")
    _, (_, prompt, _) = await ask(chat.id, [])
    assert "a later plan" in prompt and "another" in prompt and "a question" not in prompt, prompt

    # What a hook of the user's own says about a message it blocked. It never becomes the summary of the chat.
    chat.says("blocked")
    blocked = [{**OK, "num_turns": 0, "result": "Not allowed\n\nOriginal prompt: blocked"}]
    assert shown((await ask(chat.id, [], blocked))[0])[0] == [("final_answer", "Not allowed")]
    events, _ = await ask(chat.id, [{"type": "compaction_trigger"}], blocked)
    assert events[-1]["response"]["error"]["message"] == "Not allowed", events[-1]

    # An answer followed by a failure.
    chat.says("crash")
    events, _ = await ask(chat.id, [], [begin, text("An answer"), stop(), {**OK, "result": "An answer"}, "exit 1"])
    assert events[-1]["response"]["error"]["message"] == "Claude: stopped with exit code 1", events[-1]

    # A limit is shown at once, although a background command keeps Claude open.
    chat.says("again")
    limited = {"type": "result", "is_error": True, "result": "You've hit your weekly limit"}
    script = [text("half"), reply("You've hit your weekly limit", error="rate_limit"), limited, "wait"]
    assert shown((await ask(chat.id, [], script, hang_up=2))[0])[1] == ["Claude: You've hit your weekly limit"]
    events, _ = await ask(chat.id, [], script)
    messages, status = shown(events)
    assert messages == [("commentary", "half")] and status == ["Claude: You've hit your weekly limit"], (messages, status)
    assert events[-1]["response"]["error"]["message"] == "Claude: You've hit your weekly limit", events[-1]
    events, _ = await ask(chat.id, [], [text("half")])  # Claude ended without a result
    assert shown(events)[0] == [("commentary", "half")] and events[-1]["type"] == "response.failed", events


async def check_compaction():
    chat = Chat()
    chat.says("start")
    await ask(chat.id, [])
    chat.model(OPUS)
    chat.answers("list: 1) this 2) that")
    chat.model(GPT)
    first = chat.says("old decision")
    for _ in range(3):
        chat.answers("x" * 50_000)
    summary = {"type": "user", "isSynthetic": True, "message": {"content": "Intro\nSummary:\nthe summary\nIf you need specific details from before compaction, read"}}
    denied = system("permission_denied", message="a text here, not an object")
    request = [user("start"), {"role": "assistant"}, user("output of a command"), {"type": "compaction_trigger"}]
    events, (command, prompt, _) = await ask(chat.id, request, [denied, summary, OK], sandbox_mode="read-only")
    packed = [e["item"] for e in events if e["type"] == "response.output_item.done"][0]["encrypted_content"]
    packed = claude_gateway.base64.b64decode(packed.removeprefix("ocx1:")).decode()
    assert packed == "the summary\n\nClaude's latest reply, word for word:\n\nlist: 1) this 2) that", packed
    assert prompt.startswith("/compact 2 chat messages, numbered") and f"[{first}]" in prompt and "old decision" not in prompt, prompt[:300]
    assert command[-3:-2] == ["plan"] and "user" in command and "\n\nInclude this too" in prompt and "output of a command" in prompt, (command, prompt[-300:])

    # It does not wait for a usage limit, because Codex shows no status then. A Claude subagent of a GPT chat neither.
    assert (HOME / "waits").read_text() == "0"
    for fields, waits in (({}, "1"), ({"subagent_kind": "thread_spawn"}, "0")):
        chat.says("go on")
        await ask(chat.id, [], **fields)
        assert (HOME / "waits").read_text() == waits, fields

    # Without a session of its own, Claude is asked for a summary, which stays as it is.
    chat = Chat()
    chat.says("start")
    events, (_, prompt, _) = await ask(chat.id, [{"type": "compaction_trigger"}], [{**OK, "result": "wishes\nSummary:\nrest"}])
    packed = [e["item"] for e in events if e["type"] == "response.output_item.done"][0]["encrypted_content"]
    assert claude_gateway.base64.b64decode(packed.removeprefix("ocx1:")) == b"wishes\nSummary:\nrest", packed
    assert claude_turn.SUMMARY_REQUEST in prompt, prompt
    chat.says("a late wish")
    _, (command, prompt, _) = await ask(chat.id, [{"type": "compaction_trigger"}])  # /compact brought no summary
    assert "--resume" in command and "a late wish" in prompt and claude_turn.SUMMARY_REQUEST in prompt, prompt


async def check_other_requests():
    chat = Chat()
    chat.answers("before the compaction")
    chat.says("question")
    events, run = await ask(chat.id, [], turn_trigger="goal")
    assert "goal" in events[-1]["response"]["error"]["message"] and not run, (events, run)
    assert (await ask(chat.id, [], turn_trigger="goal", thread_source="subagent"))[1]  # GPT's goal, Claude's subagent
    _, run = await ask(str(uuid.uuid4()), [user("recap")], thread_source="system")
    assert not run and bridged[-1] == (claude_gateway.BACKGROUND_GPT, f"model={claude_gateway.BACKGROUND_GPT}"), (run, bridged)

    # A temporary side chat: the folder Codex names and the request's messages. After a compaction these are not
    # the whole chat, so the records of the chat it was split from are used too.
    folder = f"<environment_context>\n  <cwd>{HOME}/moved</cwd>\n</environment_context>"
    quoted = {**user(folder.replace("/moved", "")), "role": "assistant"}
    side = [{"type": "compaction"}, user(f"# AGENTS.md\n<cwd>{HOME}</cwd>", folder), user("question"), quoted, user(f"side question <cwd>{HOME}</cwd>")]
    events, (command, prompt, where) = await ask(str(uuid.uuid4()), side, [text("yes"), stop(), OK], forked_from_thread_id=chat.id)
    assert events[-1]["type"] == "response.completed", events
    assert "--no-session-persistence" in command and where == f"{HOME}/moved", (command, where)
    assert "before the compaction" in prompt and prompt.count("\nquestion") == 1 and "side question" in prompt, prompt
    assert claude_gateway.unsaved_chat(side, {"forked_from_thread_id": "unknown"})[1] == f"{HOME}/moved"
    assert "### User" not in claude_gateway.unsaved_chat(side[1:], {"forked_from_thread_id": chat.id})[0]
    chat.answers("x" * claude_turn.INLINE_CHARS)
    prompt, _ = claude_gateway.unsaved_chat([*side, user("question")], {"forked_from_thread_id": chat.id})
    assert prompt.endswith("\nquestion") and "2 earlier messages" in prompt and str(chat.path) in prompt, prompt[-300:]

    # Codex keeps this chat's database elsewhere: no temporary chat, so say it instead of forgetting every turn.
    lost = Chat()
    database.execute("DELETE FROM threads WHERE id = ?", (lost.id,))
    database.commit()
    events, run = await ask(lost.id, [user("question")])
    assert "is not in state_5.sqlite" in events[-1]["response"]["error"]["message"] and not run, (events, run)

    # Another Claude window has this session open.
    began = Path("/proc/self/stat").read_text().rpartition(")")[2].split()[19]
    entry = {"pid": os.getpid(), "procStart": began, "sessionId": chat.id, "entrypoint": "cli"}
    record = HOME / ".claude/sessions/1.json"
    record.write_text(json.dumps(entry))
    assert f"kill -9 {os.getpid()}" in claude_turn.in_use(chat.id) and not claude_turn.in_use(str(uuid.uuid4()))
    record.write_text(json.dumps({**entry, "kind": "bg"}))
    assert f"claude stop {chat.id}" in claude_turn.in_use(chat.id)
    record.write_text(json.dumps({**entry, "procStart": "1"}))  # that process ID belongs to another program now
    assert not claude_turn.in_use(chat.id)
    # One that has left the list but still runs; a fork writes to another session.
    for option, busy in (("--resume", True), ("--fork-session", False)):
        words = [str(claude_turn.CLAUDE), "-p", "-c", "read", chat.id, option]
        with subprocess.Popen(words, executable="/bin/bash", stdin=subprocess.PIPE):
            assert bool(claude_turn.in_use(chat.id)) == busy, option


def check_options():
    def mode(sandbox, *items):
        options = claude_gateway.permission_options({"sandbox_mode": sandbox}, items)
        return options[options.index("--permission-mode") + 1] if options else None, "--setting-sources" in options, "--disallowedTools" in options

    # Codex's text for the default mode also names the tag and the other mode.
    default = "Collaboration Mode: Default\n\nOnly a different `<collaboration_mode>...` changes it. Known mode names are Default and Plan."
    plan, renamed, default = (
        {**user(f"<collaboration_mode># {title}\n"), "role": "developer"} for title in ("Plan Mode", "Collaboration Mode: Plan", default)
    )
    quoted = user("<collaboration_mode> is what?")
    assert mode("danger-full-access") == mode("danger-full-access", plan, default) == (None, False, False)
    assert mode("danger-full-access", plan, quoted) == mode("danger-full-access", renamed) == ("plan", False, False)
    assert mode("workspace-write", quoted) == ("acceptEdits", True, True)
    assert mode("workspace-write", plan) == ("plan", True, False)
    assert mode("read-only") == mode(None) == ("dontAsk", True, True)

    base = {"slug": "gpt-x", "visibility": "list", "supports_reasoning_effort_updates": True, "comp_hash": "1"}
    entries = json.loads(claude_gateway.catalog(json.dumps({"models": [base]}).encode()))["models"][1:]
    assert len(entries) == len(claude_gateway.MODELS) and not any(e["supports_reasoning_effort_updates"] or "comp_hash" in e for e in entries)
    lists = claude_gateway.mark_etag(b'HTTP/1.1 200 OK\r\netag: W/"a"\r\nx-models-etag: W/"a"\r\n\r\n').split(b"\r\n")
    assert lists[1].partition(b": ")[2] == lists[2].partition(b": ")[2] == b'W/"a+claude' + claude_gateway.VERSION + b'"', lists
    size = claude_gateway.chat_tokens([user("hello")])
    assert size == claude_gateway.chat_tokens([user("hello"), {"type": "reasoning", "encrypted_content": "x" * 9000}])


def check_default_model():
    """`!ask-claude` has to reach Claude, also when Claude Code starts new chats with GPT."""
    chat = Chat()
    chat.model("gpt-6.2-sol")
    chat.says("hello")
    for saved, options in ("gpt-6.2-sol", ["--model", "default"]), ("opus", ["--session-id", chat.id]):
        (HOME / ".claude/settings.json").write_text(json.dumps({"model": saved}))
        turn = claude_turn.prepare(chat.id)
        turn.release()
        assert turn.command[-2:] == options, turn.command
    (HOME / ".claude/settings.json").unlink()


def check_idle():
    route.bridge_port, route.bridge = lambda: 1, lambda port: None
    route.require_idle()
    (HOME / "claude").symlink_to("/bin/sleep")
    with subprocess.Popen([HOME / "claude", "9"]) as running:
        try:
            route.require_idle()
            raise AssertionError("a running Claude was not noticed")
        except SystemExit as refusal:
            assert "Claude is working" in str(refusal)
        running.kill()


async def bridge(reader, writer):
    head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
    body = json.loads(await reader.readexactly(int(head.partition("content-length:")[2].split()[0])))
    bridged.append((body["model"], head.partition("x-codex-routing-hint:")[2].split()[0]))
    writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
    writer.close()


async def main():
    upstream = await asyncio.start_server(bridge, "127.0.0.1", 0)
    claude_gateway.upstream = lambda: upstream.sockets[0].getsockname()
    gateway = await asyncio.start_server(claude_gateway.handle, "127.0.0.1", 0)
    ask.port = gateway.sockets[0].getsockname()[1]
    for check in (check_messages, check_old_records, check_replies, check_compaction, check_other_requests):
        await check()
    os.environ["http_proxy"] = "http://127.0.0.1:9"  # must not be used for this computer's own ports
    assert await asyncio.to_thread(route.get, ask.port, "/claude-gateway/health") == b"ok"
    check_options()
    check_default_model()
    check_idle()
    print("ok")


asyncio.run(main())
