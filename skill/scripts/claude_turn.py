#!/usr/bin/env python3
"""Run one Claude Code turn on the current Codex chat.

The Claude session ID equals the Codex thread ID. Codex files are only ever read, never written.

From the Codex composer, `!ask-claude [--model M] [--effort E] "message"` runs this
without a GPT turn, so it also works when the Codex usage limit is reached.
claude_gateway.py uses the same code when a Claude model is picked in Codex's /model.
"""
import argparse
import ctypes
import fcntl
import glob
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import namedtuple
from itertools import dropwhile
from pathlib import Path

HOME = Path.home()
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
STATE_ROOT = HOME / ".local/state/codex-claude"  # not renamed with the project: it holds the state of existing chats
CLAUDE = HOME / ".local/bin/claude"
INLINE_CHARS = 120_000  # about 30k tokens; the rest stays in transcript.md
KINDS = {  # chat records that hold a message, and who wrote it (None: the model of that turn)
    "UserMessage": "User", "user_message": "User",
    "verified_answer": "User's answer",  # what the user picked when GPT asked
    "FunctionCallOutput": "Delivered",  # from another chat or an automation
    "AgentMessage": None, "agent_message": None, "Plan": None,
    "ExitedReviewMode": "Review", "exited_review_mode": "Review",  # the review follows as this chat's next reply
    "turn_aborted": "Turn stopped",  # with Esc
}
OTHERS = "turn_context", "session_meta", "thread_settings_applied", "thread_rolled_back"
MARKERS = re.compile(f'"({"|".join([*KINDS, *OTHERS])})"'.encode())
ASKING = ("User", "Delivered")
Turn = namedtuple("Turn", "command prompt cwd reply commit failed release")  # reply: Claude's latest one so far
# Without a window, Claude Code otherwise stops its own background agents 10 minutes after its
# last message, and lets Claude keep a background command for 2 hours at most. This is a day.
os.environ.setdefault("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "0")
os.environ.setdefault("BASH_MAX_TIMEOUT_MS", "86400000")
os.environ.pop("ANTHROPIC_API_KEY", None)  # it would be billed instead of the plan


def rollout_for(segment):
    found = [
        path for folder in ("sessions/*/*/*", "archived_sessions")
        for path in glob.glob(str(CODEX_HOME / folder / f"rollout-*{segment}.jsonl"))
    ]
    if len(found) != 1:
        sys.exit(f"Expected one Codex rollout for {segment}, found {len(found)}.")
    return found[0]


def current_rollout(thread):
    db = sqlite3.connect(f"file:{CODEX_HOME}/state_5.sqlite?mode=ro", uri=True, timeout=10)
    try:
        row = db.execute("SELECT rollout_path FROM threads WHERE id = ?", (thread,)).fetchone()
    finally:
        db.close()
    if not row:
        sys.exit(f"Codex thread {thread} is not in state_5.sqlite.")
    return row[0]


def lineage(path):
    """Return [(rollout path, end ordinal or None)], oldest first.

    Forking or rewinding a chat starts a new rollout that names its parent and the
    cut-off point, so messages the user rewound past are correctly left out.
    """
    chain, end = [], None
    while True:
        chain.append((path, end))
        with open(path, "rb") as handle:
            base = json.loads(handle.readline())["payload"].get("history_base")
        if not base:
            return chain[::-1]
        path, end = rollout_for(base["thread_id"]), base["end_ordinal_exclusive"]


def read_chat(chain):
    """Return ([(ordinal, role, text)] for every visible message, the folder the chat works in now).

    Replies are labelled Claude when a Claude model was picked for that turn, except reviews:
    Codex runs those in a chat of their own, so the Claude of this chat has not seen them.
    """
    rows, cwd, author = [], None, "Codex"
    for path, end in chain:
        with open(path, "rb") as handle:
            for number, line in enumerate(handle):
                if not MARKERS.search(line, 0, 600):
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue  # last line still being written
                ordinal = record.get("ordinal", number)  # legacy rollouts have none
                if end is not None and ordinal >= end:
                    break
                payload = record["payload"]
                if record["type"] in ("session_meta", "turn_context") or "thread_settings" in payload:
                    cwd = payload.get("thread_settings", payload).get("cwd") or cwd
                    if record["type"] == "turn_context":
                        is_claude = str(payload.get("model")).startswith("claude-")
                        author = "Claude" if is_claude else "Codex"
                    continue
                item = payload.get("item") or {}
                kind = item.get("type") or payload.get("type")
                if kind == "thread_rolled_back" and payload["num_turns"]:  # a rewind in a legacy rollout
                    asked = [at for at, row in enumerate(rows) if row[1] == "User"][-payload["num_turns"]:]
                    del rows[asked[0] if asked else len(rows):]
                    continue
                if record["type"] not in ("event_msg", "retained_context") or kind not in KINDS:
                    continue
                if KINDS[kind] == "Review":
                    author = "Review"
                    continue
                text = item.get("content") or item.get("output") or item.get("text") or payload.get("message") or "\n".join(
                    f"{asked['question']}\nAnswer: {asked['answer']}" for asked in payload.get("questions", ())
                )
                if not isinstance(text, str):
                    text = "\n".join(
                        part.get("text") or f"[{part.get('type')}: {part.get('path', 'attached')}]"
                        for part in text
                    )
                images = [f"[local_image: {path}]" for path in payload.get("local_images") or ()]  # legacy
                rows.append((ordinal, KINDS[kind] or author, "\n".join([*images, text])))
    return rows, cwd


def as_lines(rows):
    """All message texts in one string. A text is among them if "\\n" + text + "\\n" is in it."""
    return "\n".join(["", *(text for _, _, text in rows), ""])


def common_end(old, new):
    """Last ordinal bound shared by two lineages (None means no bound)."""
    shared = 0
    for (old_path, old_end), (new_path, new_end) in zip(old, new):
        if os.path.basename(old_path) != os.path.basename(new_path):  # archiving moves the file
            break
        bounds = [end for end in (old_end, new_end) if end is not None]
        shared = min(bounds) if bounds else None
        if old_end != new_end:
            break
    return shared


def render(rows):
    return "\n\n".join(f"### {role} [{ordinal}]\n{text}" for ordinal, role, text in rows)


def stop_with_parent():
    """In the child: receive SIGTERM when this wrapper dies, however it dies.

    Esc in Codex kills the wrapper outright. SIGTERM lets Claude stop the shell
    commands it started; killing Claude directly would leave them running.
    """
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def stay_in_codex(thread):
    """Keep unsnooze, if installed, from reopening this chat when a usage limit resets.

    After a Claude limit it opens Claude's session in a second window, and after a GPT limit
    a second Codex window that interrupts the Claude turn running by then.
    """
    if shutil.which("unsnooze"):
        # Its watcher needs up to 30 s to note the stop, and only a noted stop can be cancelled.
        subprocess.Popen(
            ["sh", "-c", 'sleep 45; exec unsnooze cancel "$0"', thread], start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


def claude_command():
    """`claude -p` with leave to read what the prompt refers to, because nobody can approve a read here."""
    places = STATE_ROOT, CODEX_HOME / "sessions", CODEX_HOME / "archived_sessions", CODEX_HOME / "AGENTS.md"
    paths = {path for place in places for path in (place, place.resolve())}  # Claude checks a link and its target
    names = "/**/AGENTS*.md", "/**/CLAUDE.md", "/**/skills/**", "/**/codex-clipboard-*"  # the last: pasted images
    return [str(CLAUDE), "-p", "--allowedTools", *(f"Read(/{path})" for path in (*paths, *names))]


def existing(cwd):
    """The chat's folder. Started anywhere else, Claude could change the wrong files."""
    if cwd and not os.path.isdir(cwd):
        sys.exit(f"This chat's folder {cwd} is gone. Create it again, or resume the chat in another folder.")
    return cwd or os.path.expanduser("~")


WORKING = "Claude is already working on this chat. If it hangs, end it with `kill -9 {}`, then send your message again."


def in_use(thread):
    """Why Claude cannot take a turn now, or None. Two programs on one session split its work."""
    for path in (CLAUDE_HOME / "sessions").glob("*.json"):  # Claude Code keeps one per running program
        try:
            entry = json.loads(path.read_text())
            stat = Path(f"/proc/{entry['pid']}/stat").read_text()
        except (OSError, ValueError, KeyError):
            continue
        if entry.get("sessionId") != thread or entry.get("procStart") != stat.rpartition(")")[2].split()[19]:
            continue
        if entry.get("kind") == "bg":  # Claude Code starts it again after a kill
            return (
                "This chat's Claude session also runs in the background. "
                f"End it with `claude stop {thread}`, then send your message again."
            )
        if entry.get("entrypoint") == "cli":
            return (
                "This chat's Claude session is also open in another window. End that window with "
                f"`kill -9 {entry['pid']}`, then send your message again. Closing it the normal way can "
                "take this chat back to an earlier point."
            )
        return WORKING.format(entry["pid"])
    for path in glob.glob("/proc/[0-9]*/cmdline"):  # one that is ending has left that list, but can still write
        try:
            words = Path(path).read_bytes().split(b"\0")
        except OSError:
            continue
        if words[:2] == [str(CLAUDE).encode(), b"-p"] and thread.encode() in words and b"--fork-session" not in words:
            return WORKING.format(path.split("/")[2])
    return None


SUMMARY_REQUEST = (
    "Codex is compacting this chat. Do not continue the work and do not change anything. "
    "Reply only with a handoff summary that lets another model continue: the user's requests "
    "and constraints, decisions, files changed, what was verified, open problems, next step."
)


def newest(rows):
    """The latest messages that fit in INLINE_CHARS, oldest first."""
    kept, size = [], 0
    for row in reversed(rows):
        size += len(row[2])
        if kept and size > INLINE_CHARS:
            break
        kept.append(row)
    return kept[::-1]


def build_compact(rows, seen, rewound, transcript, unrecorded):
    """Claude Code's own /compact, told about chat messages this session has not seen."""
    new = [row for row in rows if row[0] > seen]
    kept = newest(new)
    notes = []
    if rewound:
        notes.append(
            f"The user rewound the chat: leave out chat messages numbered above [{max(seen, 0)}] that are not "
            "repeated here."
        )
    if len(kept) < len(new):
        notes.append(
            f"{len(new) - len(kept)} chat messages, numbered [{new[0][0]}] to below [{kept[0][0]}], do not fit "
            f"here. Say in the summary that they are missing from it and can be read in {transcript}."
        )
    if new:
        notes.append(
            "This chat went on after your last finished turn; Codex is a GPT model. Include these messages in "
            f"the summary as part of the chat (full chat: {transcript}):\n\n" + render(kept)
        )
    if unrecorded:
        notes.append("Include this too, which Codex sent with the request:\n\n" + "\n\n".join(unrecorded))
    return "/compact " + "\n\n".join(notes), new[-1][0] if new else max(seen, 0)


def build_prompt(chain, rows, seen, rewound, transcript, message, unrecorded):
    new = [row for row in rows if row[0] > seen]
    asking = [role for _, role, _ in new if role in ASKING]
    if not (message or asking or unrecorded):
        sys.exit(
            "Claude has already answered the last message of this chat. "
            "If its turn was cut off, send a message such as `continue`."
        )
    kept = newest(new)

    parts = []
    if seen < 0:
        parts.append(
            "You are taking a turn in an ongoing Codex CLI chat. In it, replies of a GPT model are "
            "shown as Codex, and yours as Claude. Your reply is shown in that same chat, "
            "and later messages will arrive here as the chat continues.\n"
            "- The files and Git state on disk are the truth. Check them before relying on "
            "a claim in the chat.\n"
            "- Codex files (sessions, databases, config) are read-only for you."
        )
    if rewound:
        parts.append(
            f"The user rewound the Codex chat. Disregard chat messages numbered above "
            f"[{max(seen, 0)}] that you saw earlier, also in a summary, unless they are repeated below. The full "
            "chat shows what is left. Files on disk may still contain changes from the discarded turns."
        )
    parts.append(  # each time, because a compaction can lose it
        f"The standing instructions are in {CODEX_HOME}/AGENTS.md and in any AGENTS.md or CLAUDE.md of the "
        "project; an AGENTS.override.md replaces the AGENTS.md beside it. Read them first, with the memory "
        "files they route to, unless you still have them in view.\n"
        f"Full chat so far: {transcript}\n"
        "Raw records with every command and output (large; search, do not read whole):\n"
        + "\n".join(f"- {path}" for path, _ in chain)
    )
    if len(kept) < len(new):
        parts.append(
            f"{len(new) - len(kept)} earlier messages are not shown below. "
            "Read them in the full chat file when you need them."
        )
    if kept:
        parts.append("New chat messages:\n\n" + render(kept))
    if unrecorded:
        parts.append("Codex sent this with the request:\n\n" + "\n\n".join(unrecorded))
    if message:
        parts.append("The user now says to you directly:\n\n" + message)
    elif asking:
        parts.append(f"Respond to the latest {asking[-1]} message above, doing the work it asks for.")
    else:
        parts.append("Respond to what Codex sent, doing the work it asks for.")
    return "\n\n---\n\n".join(parts), new[-1][0] if new else max(seen, 0)


def default_model():
    """What Claude Code starts new chats with, if the user has saved a choice."""
    try:
        return json.loads((CLAUDE_HOME / "settings.json").read_text()).get("model") or ""
    except (OSError, ValueError):
        return ""


def prepare(thread, message="", model=None, effort=None, options=(), wait=0, compact=False, sent=()):
    """Return the Claude command for this chat's next turn.

    Call commit(ended=False) when Claude has answered, commit() when it has also ended, failed()
    on an error, and release() in any case.
    `wait` is how many seconds an earlier turn that is being stopped gets to finish. `compact`
    shrinks Claude's session instead, which needs one that exists; without one the message is
    sent. `sent` holds the texts of Codex's request; from the first one that the chat's records
    lack, they are passed on.
    """
    state_dir = STATE_ROOT / thread
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(state_dir / "lock", "w")
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy = in_use(thread)
        except BlockingIOError:
            busy = "Claude is already working on this chat."
        if not busy:
            break
        if time.monotonic() >= deadline:
            sys.exit(busy)
        time.sleep(0.2)

    chain = lineage(current_rollout(thread))
    rows, cwd = read_chat(chain)
    transcript = state_dir / "transcript.md"
    transcript.write_text(render(rows) + "\n", encoding="utf-8")
    latest = next((row for row in reversed(rows) if row[1] == "Claude"), (0, "Claude", ""))
    recorded = as_lines(rows)
    # In Codex's order, so also what the records have by then: a side chat's question follows its rules.
    unrecorded = list(dropwhile(lambda text: f"\n{text}\n" in recorded, sent))

    session = glob.glob(str(CLAUDE_HOME / "projects" / "*" / f"{thread}.jsonl"))
    state_file = state_dir / "state.json"
    with open(chain[-1][0]) as handle:
        numbered = "ordinal" in json.loads(handle.readline())
    state = {"seen": -1, "chain": chain}
    if session:
        if state_file.exists():
            state = json.loads(state_file.read_text())
        # Claude has its own replies in its session, except perhaps the last one of a turn that was stopped.
        rows = [row for row in rows if row[1] != "Claude" or row is latest and "tried" in state]
    effort = effort or state.get("effort")
    seen, rewound = state["seen"], state.get("rewound", False)
    shared = common_end(state["chain"], chain)
    if shared is not None and shared <= max(seen, state.get("tried", -1)):
        seen, rewound = min(seen, shared - 1), True
    if state.get("numbered", numbered) != numbered:  # `codex migrate-rollouts` numbers a legacy chat anew
        seen = -1

    if compact and session:
        prompt, last = build_compact(rows, seen, rewound, transcript, unrecorded)
    else:
        prompt, last = build_prompt(chain, rows, seen, rewound, transcript, message, unrecorded)

    cwd = existing(cwd)
    # Claude keeps a session's model on resume but not its effort, so effort is kept here.
    command = [*claude_command(), "--resume" if session else "--session-id", thread, *options]
    if not model and not session and default_model().startswith("gpt-"):  # possible with this project's mod
        model = "default"
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]

    def save(state):
        pending = state_file.with_suffix(".tmp")
        pending.write_text(json.dumps(state))
        pending.replace(state_file)

    # A turn that is stopped halfway has shown Claude these messages too. They are sent again, but
    # rewinding past them must still be reported, and that until Claude has answered.
    save({**state, "seen": seen, "chain": chain, "rewound": rewound, "tried": last})

    def commit(ended=True):
        state = {"seen": last, "chain": chain, "effort": effort, "numbered": numbered}
        save(state if ended else {**state, "tried": last})

    return Turn(command, prompt, cwd, latest[2], commit, lambda: stay_in_codex(thread), lock.close)


def main():
    parser = argparse.ArgumentParser(prog="ask-claude")
    parser.add_argument("--model", help="kept for this chat until changed")
    parser.add_argument("--effort", help="kept for this chat until changed")
    parser.add_argument("message", nargs="*", help="default: answer the latest chat message")
    args = parser.parse_args()

    thread = os.environ.get("CODEX_THREAD_ID", "")
    try:
        uuid.UUID(thread)
    except ValueError:
        sys.exit("CODEX_THREAD_ID is missing. Run this from inside a Codex chat.")

    turn = prepare(thread, " ".join(args.message), args.model, args.effort)
    effort = turn.command[turn.command.index("--effort") + 1] if "--effort" in turn.command else None
    print(
        f"[claude: model {args.model or 'unchanged'}, effort {effort or 'default'}, "
        f"session {thread}, in {turn.cwd}]",
        file=sys.stderr, flush=True,
    )
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    result = subprocess.run(
        turn.command, input=turn.prompt, text=True, cwd=turn.cwd,
        start_new_session=True, preexec_fn=stop_with_parent,
    )
    if result.returncode:
        turn.failed()
        sys.exit(result.returncode if result.returncode > 0 else 128 - result.returncode)
    turn.commit()


if __name__ == "__main__":
    main()
