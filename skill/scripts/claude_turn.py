#!/usr/bin/env python3
"""Run one Claude Code turn on the current Codex chat.

The Claude session ID equals the Codex thread ID, so `claude --resume <thread id>`
opens the same conversation. Codex files are only ever read, never written.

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
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import namedtuple
from pathlib import Path

HOME = Path.home()
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
STATE_ROOT = HOME / ".local/state/codex-claude"
CLAUDE = HOME / ".local/bin/claude"
INLINE_CHARS = 120_000  # about 30k tokens; the rest stays in transcript.md
MARKERS = (b'"UserMessage"', b'"AgentMessage"', b'"user_message"', b'"agent_message"')
Turn = namedtuple("Turn", "command prompt cwd commit failed release")
# Claude Code otherwise stops its own background agents 10 minutes after its last message.
os.environ.setdefault("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "0")


def rollout_for(segment):
    found = glob.glob(str(CODEX_HOME / f"sessions/*/*/*/rollout-*{segment}.jsonl"))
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

    Resuming or rewinding a chat starts a new rollout that names its parent and the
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


def messages(chain):
    """Yield (ordinal, role, text) for every visible message in the chat.

    Replies are labelled Claude when a Claude model was picked for that turn.
    """
    author = "Codex"
    for path, end in chain:
        with open(path, "rb") as handle:
            for number, line in enumerate(handle):
                settings = b'"turn_context"' in line[:200]
                if not settings and not any(marker in line[:600] for marker in MARKERS):
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue  # last line still being written
                if settings and record.get("type") == "turn_context":
                    is_claude = str(record["payload"].get("model")).startswith("claude-")
                    author = "Claude" if is_claude else "Codex"
                    continue
                if record.get("type") != "event_msg":
                    continue
                ordinal = record.get("ordinal", number)  # legacy rollouts have none
                if end is not None and ordinal >= end:
                    break
                payload = record["payload"]
                item = payload.get("item") or {}
                kind = item.get("type") or payload.get("type")
                if kind in ("UserMessage", "AgentMessage"):
                    text = "\n".join(
                        part.get("text") or f"[{part.get('type')}: {part.get('path', 'attached')}]"
                        for part in item["content"]
                    )
                elif kind in ("user_message", "agent_message"):
                    text = payload["message"]
                else:
                    continue
                yield ordinal, "User" if kind.lower().startswith("user") else author, text


def common_end(old, new):
    """Last ordinal bound shared by two lineages (None means no bound)."""
    shared = 0
    for (old_path, old_end), (new_path, new_end) in zip(old, new):
        if old_path != new_path:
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
    """Keep unsnooze, if installed, from reopening this session in a window of its own.

    It does that when a usage limit resets. Two programs on one session split the work, and
    closing the extra window later takes the chat back to where that window was.
    """
    if shutil.which("unsnooze"):
        # Its watcher needs up to 30 s to note the stop, and only a noted stop can be cancelled.
        subprocess.Popen(
            ["sh", "-c", 'sleep 45; exec unsnooze cancel "$0"', thread], start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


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


def build_compact(rows, seen, rewound, transcript):
    """Claude Code's own /compact, told about chat messages this session has not seen."""
    new = [row for row in rows if row[0] > seen]
    notes = []
    if rewound:
        notes.append(f"The user rewound the chat: leave out chat messages numbered above [{seen}].")
    if new:
        notes.append(
            "Another model continued this chat after your last turn. Include these messages in "
            f"the summary as part of the chat (full chat: {transcript}):\n\n" + render(newest(new))
        )
    return " ".join(["/compact", *notes]), new[-1][0] if new else max(seen, 0)


def build_prompt(chain, rows, seen, rewound, transcript, message=""):
    new = [row for row in rows if row[0] > seen]
    if not message and not any(role == "User" for _, role, _ in new):
        sys.exit("No new user message in this Codex chat since Claude's last turn.")
    kept = newest(new)

    parts = []
    if seen < 0:
        parts.append(
            "You are taking a turn in an ongoing Codex CLI chat. Until now the assistant "
            "was a GPT model, shown below as Codex. Your reply is shown in that same chat, "
            "and later messages will arrive here as the chat continues.\n"
            f"- Codex's standing instructions are in {CODEX_HOME}/AGENTS.md and any AGENTS.md "
            "in the project. Read them first, with the memory files they route to for this work.\n"
            "- The files and Git state on disk are the truth. Check them before relying on "
            "a claim in the chat.\n"
            "- Codex files (sessions, databases, config) are read-only for you."
        )
    if rewound:
        parts.append(
            f"The user rewound the Codex chat. Disregard chat messages numbered above [{seen}] "
            "that you saw earlier; the messages below replace them. Files on disk may still "
            "contain changes from the discarded turns."
        )
    parts.append(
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
    if message:
        parts.append("The user now says to you directly:\n\n" + message)
    else:
        parts.append("Respond to the latest User message above, doing the work it asks for.")
    return "\n\n---\n\n".join(parts), new[-1][0] if new else max(seen, 0)


def prepare(thread, message="", model=None, effort=None, options=(), wait=0, compact=False):
    """Return the Claude command for this chat's next turn.

    Call commit() or failed(), and release() in any case. `wait` is how many seconds
    an earlier turn that is being stopped gets to finish. `compact` shrinks Claude's
    session instead, which needs one that exists; without one the message is sent.
    """
    state_dir = STATE_ROOT / thread
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(state_dir / "lock", "w")
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                sys.exit("Claude is already working on this chat.")
            time.sleep(0.2)

    chain = lineage(current_rollout(thread))
    rows = list(messages(chain))
    transcript = state_dir / "transcript.md"
    transcript.write_text(render(rows) + "\n", encoding="utf-8")

    session = glob.glob(str(CLAUDE_HOME / "projects" / "*" / f"{thread}.jsonl"))
    state_file = state_dir / "state.json"
    seen, rewound = -1, False
    if session and state_file.exists():
        state = json.loads(state_file.read_text())
        seen, effort = state["seen"], effort or state.get("effort")
        shared = common_end([tuple(entry) for entry in state["chain"]], chain)
        if shared is not None and shared <= seen:
            seen, rewound = shared - 1, True
        # Claude already has its own replies in its session.
        rows = [row for row in rows if row[1] != "Claude"]

    if compact and session:
        prompt, last = build_compact(rows, seen, rewound, transcript)
    else:
        prompt, last = build_prompt(chain, rows, seen, rewound, transcript, message)

    with open(chain[-1][0], "rb") as handle:
        cwd = json.loads(handle.readline())["payload"]["cwd"]
    if not os.path.isdir(cwd):
        cwd = os.getcwd()
    # Claude keeps a session's model on resume but not its effort, so effort is kept here.
    command = [str(CLAUDE), "-p", "--resume" if session else "--session-id", thread, *options]
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]

    def commit():
        pending = state_file.with_suffix(".tmp")
        pending.write_text(json.dumps({"seen": last, "chain": chain, "effort": effort}))
        pending.replace(state_file)

    return Turn(command, prompt, cwd, commit, lambda: stay_in_codex(thread), lock.close)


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

    os.umask(0o077)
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
