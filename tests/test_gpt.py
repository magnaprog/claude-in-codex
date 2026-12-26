#!/usr/bin/env python3
"""Checks the sign-in with ChatGPT, and what GPT gets and Claude Code gets back, with a stand-in for OpenAI.

Run: python3 tests/test_gpt.py
"""
import base64
import contextlib
import gzip
import hashlib
import http.client
import http.server
import io
import itertools
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FOLDER = tempfile.TemporaryDirectory()  # removed at the end
HOME = Path(FOLDER.name)
os.environ.update(HOME=str(HOME), CLAUDE_CONFIG_DIR=str(HOME / ".claude"), CLAUDE_CODE_SESSION_ATTENDED="1")
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).parent.parent / "mod"))
import gpt  # noqa: E402

P, Q, E = 2**521 - 1, 2**607 - 1, 65537  # an RSA key; both are prime
SIZE = ((P * Q).bit_length() + 7) // 8
asked, forms, script = [], [], []  # requests to the model, to the sign-in, and the answers to give
refresh = set()  # each of these tokens works once


def encode(value):
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def signed(claims):
    content = f"{encode({'alg': 'RS256', 'kid': 'k'})}.{encode(claims)}"
    block = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(content.encode()).digest()
    block = int.from_bytes(b"\0\1".ljust(SIZE - len(block) - 1, b"\xff") + b"\0" + block, "big")
    return f"{content}.{encode(pow(block, pow(E, -1, (P - 1) * (Q - 1)), P * Q).to_bytes(SIZE, 'big'))}"


class OpenAI(http.server.BaseHTTPRequestHandler):
    nonce, scope, subject = "", gpt.SCOPE, "me"

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/api/accounts/authorize":
            query = dict(urllib.parse.parse_qsl(url.query))
            OpenAI.nonce = query["nonce"]
            with contextlib.suppress(urllib.error.HTTPError):  # another page tries to hand over an account of its own
                urllib.request.urlopen(f"{query['redirect_uri']}?state=x&code=evil&client_id=evil")
            client = f"app of {self.subject}" if query["client_id"] == "dynamic_agent_client" else query["client_id"]
            back = urllib.parse.urlencode({"state": query["state"], "code": "c", "client_id": client})
            self.send_response(302)
            self.send_header("Location", f"{query['redirect_uri']}?{back}")
            return self.end_headers()
        models = [{"slug": "gpt-9", "display_name": "GPT-9", "visibility": "list"},
                  {"slug": "gpt-8", "display_name": "GPT-8", "visibility": "hide"}]
        key = {"kid": "k", "n": encode((P * Q).to_bytes(SIZE, "big")), "e": encode(E.to_bytes(3, "big"))}
        self.answer(200, {"keys": [key], "models": models})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path != "/responses":
            forms.append(form := dict(urllib.parse.parse_qsl(body.decode())))
            if form.get("grant_type") == "refresh_token":
                if form["refresh_token"] not in refresh:
                    return self.answer(400, {"error": "invalid_grant", "error_description": "used"})
                refresh.remove(form["refresh_token"])
            refresh.add(f"refresh-{len(forms)}")
            claims = {"iss": gpt.AUTH, "aud": form["client_id"], "exp": time.time() + 60, "nonce": self.nonce}
            return self.answer(200, {
                "access_token": f"access-{len(forms)}", "refresh_token": f"refresh-{len(forms)}", "scope": self.scope,
                "id_token": signed({**claims, "sub": self.subject, "email": "me@example.com"})})
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        asked.append(({name.lower(): value for name, value in self.headers.items()}, json.loads(body)))
        events = script.pop(0)
        if isinstance(events, tuple):
            return self.answer(*events)
        self.send_response(200)
        self.end_headers()
        for event in events:
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())

    def answer(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def run(what, *args):
    """Returns what the person would see."""
    with contextlib.redirect_stdout(io.StringIO()) as shown:
        try:
            what(*args)
        except gpt.Refused as error:
            return str(error)
    return shown.getvalue()


def ask(messages, **more):
    """One request of Claude Code. Returns (status, its events, or the answer if that is not a stream)."""
    connection = http.client.HTTPConnection("localhost")
    connection.sock = socket.socket(socket.AF_UNIX)
    connection.sock.connect(str(HOME / "socket"))
    headers = {"x-claude-code-compaction": "1"} if more.pop("compact", False) else {}
    system = [{"type": "text", "text": f"x-anthropic-billing-header: {len(asked)}"}, {"type": "text", "text": "Be exact."}]
    body = {"model": "gpt-9", "stream": True, "messages": messages, "tools": TOOLS, "system": system,
            "output_config": {"effort": "max"}, "metadata": {"user_id": json.dumps({"session_id": "s"})}, **more}
    connection.request("POST", "/v1/messages", json.dumps(body), headers)
    answer = connection.getresponse()
    text = answer.read().decode()
    if not text.startswith("event: "):
        return answer.status, json.loads(text)
    return answer.status, [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def done(*items, kind="response.completed", **response):
    events = []
    for item in items:
        if item["type"] == "message":
            events += [{"type": "response.output_text.delta", "delta": part} for part in item["content"][0]["text"]]
        events.append({"type": "response.output_item.done", "item": item})
    usage = {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 4}, "output_tokens": 2}
    return [*events, {"type": kind, "response": {"usage": usage, **response}}]


def refused(status, code, message="why"):
    return status, {"error": {"code": code, "message": message}}


def text(value):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": value}]}


def user(*blocks):
    return {"role": "user", "content": list(blocks)}


TOOLS = [
    {"name": "Look", "description": "Looks.", "input_schema": {
        "type": "object", "properties": {"at": {"type": "string", "pattern": "^(?<name>a)$"}, "all": {"type": "array"}},
        "required": ["at"]}},
    {"name": "Later", "description": "Comes later.", "input_schema": {"type": "object"}, "defer_loading": True},
]
HI = user({"type": "text", "text": "hi"})
THOUGHT = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "secret"}
CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "Look", "arguments": '{"at": "x","all":[] }'}


def check_sign_in():
    settings = HOME / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text('{"model": "opus", "modelPicker": {"options": [{"model": "own"}]}}')
    before = json.loads(settings.read_text())

    OpenAI.scope = "openid"
    assert "did not allow" in run(gpt.login) and "refresh_token" not in gpt.load()
    OpenAI.scope = gpt.SCOPE
    shown = run(gpt.login)
    assert "me@example.com" in shown and "GPT-9" in shown and "GPT-8" not in shown, shown
    assert gpt.ACCOUNT.stat().st_mode & 0o777 == 0o600
    changed = json.loads(settings.read_text())
    assert [row["model"] for row in changed["modelPicker"]["options"]] == ["own", "gpt-9"], changed
    assert changed["env"] == {"CLAUDE_CODE_MAX_CONTEXT_TOKENS": "272000"}

    account = gpt.load()
    OpenAI.subject, OpenAI.scope = "someone else", "openid"
    assert "another ChatGPT account" in run(gpt.login) and "did not allow" in run(gpt.login, True)
    assert gpt.load() == account, "a failed change of accounts has to leave the old one"
    OpenAI.scope = gpt.SCOPE
    run(gpt.login, True)
    assert gpt.load()["subject"] == "someone else" and forms[-1].get("token") == account["refresh_token"], forms[-1]
    OpenAI.subject = "me"
    run(gpt.login, True)
    run(gpt.login)
    assert gpt.load()["client_id"] == "app of me" and "token" not in forms[-1], "the same account keeps its registration"

    right = {"iss": gpt.AUTH, "aud": "app", "exp": time.time() + 60, "nonce": "n"}
    head, _, signature = signed(right).split(".")
    assert gpt.verified(signed(right), "app", "n") == right
    wrong = [signed({**right, **claim}) for claim in ({"iss": "x"}, {"aud": "x"}, {"exp": 1}, {"nonce": "x"})]
    for token in [*wrong, f"{head}.{encode({**right, 'sub': 'x'})}.{signature}"]:
        assert "not be verified" in run(gpt.verified, token, "app", "n"), token

    os.environ.update(SSH_CONNECTION="x", ASK_EITHER_KEY="key")  # the person opens the address in a browser elsewhere
    address = f"http://127.0.0.1:{gpt.PORT}/key"
    threading.Timer(0.3, urllib.request.urlopen, [address]).start()
    visit, gpt.webbrowser.open = gpt.webbrowser.open, None
    assert "Signed in as" in run(gpt.login)
    del os.environ["SSH_CONNECTION"]
    gpt.webbrowser.open = visit

    settings.write_text(json.dumps({**changed, "model": "gpt-9"}))  # saved as the default for new chats
    run(gpt.logout)
    assert forms[-1]["token"].startswith("refresh-") and "access_token" not in gpt.load()
    assert json.loads(settings.read_text()) == {"modelPicker": before["modelPicker"]}
    assert "Not signed in" in ask([HI])[1]["error"]["message"]
    run(gpt.login)


def check_turn():
    script.append(done(THOUGHT, text("Looking."), CALL))
    status, events = ask([HI])
    blocks = [event["content_block"] for event in events if event["type"] == "content_block_start"]
    assert [block["type"] for block in blocks] == ["text", "tool_use"], events
    given = [event["delta"].get("partial_json") for event in events if event["type"] == "content_block_delta"]
    assert given[-1] == '{"at": "x"}', "Claude Code refuses an empty value of a field that may be left out"
    assert events[-2]["delta"]["stop_reason"] == "tool_use" and events[-2]["usage"]["cache_read_input_tokens"] == 4
    assert not events[0]["message"]["id"].startswith("msg_")

    # The next request begins with exactly the last one, and has GPT's own items, not Claude Code's copy of them.
    turn = [{"type": "text", "text": "Looking."}, {**blocks[1], "input": {"at": "x"}}]
    names = [{"type": "tool_reference", "tool_name": name} for name in ("Look", "Later")]
    result = {"type": "tool_result", "tool_use_id": "call_1", "is_error": True, "content": names}
    script.append(done(text("Done.")))
    ask([HI, {"role": "assistant", "content": turn}, user(result)])
    (headers, first), (_, second) = asked[-2:]
    assert second["input"][:len(first["input"])] == first["input"]
    rest = second["input"][len(first["input"]):]
    assert rest[:3] == [THOUGHT, text("Looking."), CALL] and rest[3]["type"] == "function_call_output", rest
    assert rest[4]["type"] == "additional_tools" and [tool["name"] for tool in rest[4]["tools"]] == ["Later"], rest
    assert "reported an error" in rest[3]["output"], rest
    tools = first["input"][0]["tools"]
    assert [tool["name"] for tool in tools] == ["Look"]
    assert tools[0]["parameters"]["properties"] == {"at": {"type": "string"}, "all": {"type": "array", "items": {}}}
    assert headers["session-id"] == first["prompt_cache_key"] and "access-" in headers["authorization"]
    assert first["reasoning"]["effort"] == "max" and "billing" not in json.dumps(first)

    assign = {"name": "mcp__x__assign", "input_schema": {"type": "object", "properties": {"to": {}}}}
    script.append(done({**CALL, "name": "mcp__x__assign", "arguments": '{"to": null}'}))
    events = ask([HI], tools=[assign])[1]
    assert events[2]["delta"]["partial_json"] == '{"to": null}', "an MCP server can take null as: nobody"

    gpt.Session.kept.clear()  # as after a restart
    script.append(done(text("Done.")))
    ask([HI, {"role": "assistant", "content": turn}, user(result)], compact=True)
    kinds = [item["type"] for item in asked[-1][1]["input"]]
    assert kinds[2:] == ["message", "message", "function_call", "function_call_output", "additional_tools"], kinds
    assert asked[-1][1]["tool_choice"] == "none"

    script.append(done(text("Whole.")))
    assert ask([HI], stream=False)[1]["content"] == [{"type": "text", "text": "Whole."}]
    picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 2_000_000}}
    gpt.zstandard = None  # is not part of Python
    script.append(done(text("Seen.")))
    ask([user(picture)])
    headers, request = asked[-1]
    assert headers["content-encoding"] == "gzip" and int(headers["content-length"]) < 1_000_000, headers
    assert request["input"][-1]["content"][0]["image_url"].startswith("data:image/png;base64,AAA")
    assert gpt.estimate(picture) < 2000


def check_search():
    answer = text("News.")
    answer["content"][0]["annotations"] = [{"type": "url_citation", "url": "https://a.example", "title": "A"}]
    script.append(done({"type": "web_search_call", "action": {"type": "search", "query": "q"}}, answer))
    events = ask([HI], tools=[{"type": "web_search_20250305", "name": "web_search", "blocked_domains": ["b.example"]}])[1]
    assert asked[-1][1]["tools"] == [{"type": "web_search", "filters": {"blocked_domains": ["b.example"]}}]
    found = [event["content_block"]["content"] for event in events if "tool_use_id" in event.get("content_block", ())]
    assert [(page["url"], page["title"]) for page in found[0]] == [("https://a.example", "A")], events


def check_order():
    """A chat in which GPT says the same words again, and in which an MCP server adds a tool."""
    messages, late = [HI], {"name": "late_" + "x" * 70, "input_schema": {"type": "object"}}
    for number in range(3):
        thought = {**THOUGHT, "id": f"rs_{number}"}
        script.append(done(thought, {**text("Yes."), "id": f"msg_{number}"}))
        ask(messages)
        messages += [{"role": "assistant", "content": [{"type": "text", "text": "Yes."}]}, HI]
    definition = {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": late}}
    messages.append({"role": "system", "content": [{"type": "text", "text": "There is a new tool."}, definition]})
    script.append(done({**CALL, "name": gpt.short(late["name"])}))
    events = ask([*messages, messages[-1]])[1]
    assert [event["content_block"]["name"] for event in events if "content_block" in event] == [late["name"]], events
    requests = [request["input"] for _, request in asked[-4:]]
    assert all(new[:len(old)] == old for old, new in zip(requests, requests[1:])), "the beginning has changed"
    ids = [item["id"] for item in requests[-1] if "id" in item]
    assert ids == ["rs_0", "msg_0", "rs_1", "msg_1", "rs_2", "msg_2"], ids
    offers = [tool["name"] for item in requests[-1] if item["type"] == "additional_tools" for tool in item["tools"]]
    assert offers == ["Look", gpt.short(late["name"])], offers


def check_silence():
    """However long GPT takes, Claude Code has to see progress. On pings alone it gives up after ten minutes."""
    clock = itertools.count(time.time(), 2)  # each look at it is two seconds later
    gpt.time = types.SimpleNamespace(time=lambda: next(clock), sleep=lambda _: None)
    gpt.PAUSE = 60
    limit = refused(429, "subscription_sharing_usage_limit_exceeded")
    long = [{"type": "response.function_call_arguments.delta", "delta": "x"}] * 60 + done(CALL)
    os.environ.update(CLAUDE_CODE_SESSION_ATTENDED="0", CLAUDE_CODE_ENTRYPOINT="cli")  # in the background
    for answers, stop in ([limit, done(text("After it."))], "end_turn"), ([long], "tool_use"):
        script.extend(answers)
        events = ask([HI])[1]
        stops = [event["delta"]["stop_reason"] for event in events if event["type"] == "message_delta"]
        assert len(stops) > 5 and stops[-1] == stop and set(stops[:-1]) == {None}, stops
    script.append(long)
    assert ask([HI], stream=False)[1]["content"][0]["input"] == {"at": "x"}
    os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"  # claude -p does not
    script.append(limit)
    assert "limit reached" in ask([HI])[1]["error"]["message"]
    os.environ["CLAUDE_CODE_SESSION_ATTENDED"] = "1"
    gpt.time = time


def check_trouble():
    for _ in range(2):
        script.extend([refused(401, "token_expired"), done(text("Again."))])
        before = gpt.load()["access_token"]
        assert ask([HI])[1][-1]["type"] == "message_stop" and gpt.load()["access_token"] != before

    gpt.PAUSE = 0
    script.extend([refused(429, "subscription_sharing_usage_limit_exceeded"), done(text("After the limit."))])
    assert ask([HI])[1][-1]["type"] == "message_stop"
    script.append(refused(429, "subscription_sharing_usage_limit_exceeded"))
    assert "limit reached" in ask([HI], stream=False)[1]["error"]["message"]

    gpt.Session.kept["x"] = []
    script.extend([refused(400, "invalid_encrypted_content"), done(text("Without it."))])
    assert ask([HI])[1][-1]["type"] == "message_stop" and "x" not in gpt.Session.kept
    script.append(done(text("Too lo"), kind="response.incomplete", incomplete_details={"reason": "max_output_tokens"}))
    assert ask([HI])[1][-2]["delta"]["stop_reason"] == "max_tokens"
    script.append(done(kind="response.incomplete", incomplete_details={"reason": "content_filter"}))
    assert "content filter" in ask([HI])[1]["error"]["message"]

    script.append(refused(400, "context_length_exceeded"))
    assert ask([HI])[1]["error"]["message"].startswith("prompt is too long: 299200 tokens > 272000")
    script.append(refused(503, "server_is_overloaded"))
    assert ask([HI])[0] == 529
    script.append(done(text("Half"))[:-2])
    events = ask([HI])[1]
    assert events[-1]["type"] == "error" and "content_block_stop" not in [event["type"] for event in events], events
    status, answer = ask([HI], thread={"type": "continue", "previous_message_id": "x"})
    assert status == 400 and answer["error"]["details"]["error_code"] == "thread_unsupported_request"

    before = gpt.load()
    script.append(refused(401, "subscription_sharing_invalid_user"))  # a new token would not help
    assert "subscription_sharing_invalid_user" in ask([HI])[1]["error"]["message"] and gpt.load() == before

    refresh.clear()  # OpenAI has ended the sign-in
    script.append(refused(401, "token_expired"))
    assert "sign-in has ended" in ask([HI])[1]["error"]["message"]
    gpt.SETTINGS.write_text("{broken")
    assert "not valid JSON" in run(gpt.logout) and "token" in forms[-1], "a broken file must not keep the sign-in alive"


def main():
    openai = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OpenAI)
    threading.Thread(target=openai.serve_forever, daemon=True).start()
    gpt.API = gpt.AUTH = f"http://127.0.0.1:{openai.server_port}"
    with socket.create_server(("127.0.0.1", 0)) as free:
        gpt.PORT = free.getsockname()[1]
    os.environ.pop("SSH_CONNECTION", None)
    gpt.webbrowser.open = lambda url: urllib.request.urlopen(url).read()
    threading.Thread(target=gpt.Server(str(HOME / "socket"), gpt.Session).serve_forever, daemon=True).start()
    check_sign_in()
    check_turn()
    check_search()
    check_order()
    check_silence()
    check_trouble()
    print("ok")


main()
