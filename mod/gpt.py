#!/usr/bin/env python3
"""The part of the Claude Code mod that talks to OpenAI, on the person's own ChatGPT plan.

gpt.py serve    answer one Claude Code session's GPT requests on a private socket, whose path it prints first
gpt.py login    sign in with ChatGPT in the browser, and put the GPT models into Claude Code's /model menu
gpt.py login other    the same with another ChatGPT account
gpt.py logout   end that sign-in and take the models out of the menu

Claude Code asks every model in Anthropic's Messages format and runs the tools itself. This passes a request for a
GPT model on as an OpenAI Responses request, and the answer back, by OpenAI's rules for locally hosted apps:
https://developers.openai.com/siwc/token-sharing-open-source
"""
import base64
import fcntl
import gzip
import hashlib
import http.client
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager, suppress
from pathlib import Path

try:
    import zstandard
except ImportError:
    zstandard = None

API = "https://api.openai.com/v1"  # not from the environment, which a project's settings can change
AUTH = "https://auth.openai.com"
PLAN = "chatgpt.tokens.use.direct"
SCOPE = f"openid profile email offline_access resource.invoke {PLAN}"
ACCOUNT = Path.home() / ".config/ask-either/chatgpt.json"
SETTINGS = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
USAGE = "https://chatgpt.com/settings/usage"
NOTICE = "https://github.com/magnaprog/ask-either/tree/main/mod#your-data"
ROW = "Using ChatGPT plan: chatgpt.com/settings/usage"  # marks this program's entries in the /model menu
WINDOW = 272_000  # every GPT model of a plan takes this much; above it, OpenAI counts most of them double
PORT = 11455  # for the sign-in; always the same, so that a person who works over SSH can forward it
PAUSE = 900  # seconds between two questions whether a usage limit has ended
TEMPORARY = ("", "server_error", "server_is_overloaded", "slow_down", "rate_limit_exceeded")


class Refused(Exception):
    """Something the person has to know about. Claude Code shows the text, and does not ask again unless the answer had
    already begun."""


class Failed(Exception):
    """OpenAI's report that a request failed: status, code, text."""


def explain(report, status=None):
    """Read such a report. Its form differs from place to place, and inside an answer it has no status."""
    try:
        report = json.loads(report) if isinstance(report, bytes) else report
        error = report.get("error") or report
        if isinstance(error, str):  # from the sign-in
            error = {"code": error, "message": report.get("error_description") or error}
        code, text = error.get("code") or "", error.get("message") or error.get("detail") or json.dumps(error)
    except (ValueError, AttributeError):  # the web page of a server in between, for example
        code, text = "", f"HTTP {status}"
    return Failed(status or (500 if code in TEMPORARY else 400), code, str(text)[:500])


# --- sign-in -------------------------------------------------------------------------------------------------------

def load(path=ACCOUNT):
    try:
        return json.loads(path.read_text("utf-8").strip() or "{}")
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise Refused(f"{path} is not valid JSON: {error}") from None


def write(path, value):
    """Replace a JSON file in one step. A new one is readable only by its owner."""
    path = path.resolve()  # keep a link to a file elsewhere
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent)
    with open(handle, "w", encoding="utf-8") as file:
        json.dump(value, file, indent=2, ensure_ascii=False)
        file.write("\n")
    if path.exists():
        shutil.copymode(path, name)
    os.replace(name, path)


@contextmanager
def locked():
    """One program at a time: a refresh token works only once."""
    ACCOUNT.parent.mkdir(0o700, parents=True, exist_ok=True)
    with open(ACCOUNT.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def fetch(url, fields=None, **headers):
    data = fields and urllib.parse.urlencode(fields).encode()
    try:
        request = urllib.request.Request(url, data, {"User-Agent": "ask-either", **headers})
        with urllib.request.urlopen(request, timeout=30) as answer:
            return json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as error:
        raise explain(error.read(), error.code) from None


def keep(account, tokens):
    account.update(access_token=tokens["access_token"], expires_at=time.time() + tokens.get("expires_in", 3600))
    if tokens.get("refresh_token"):
        account["refresh_token"] = tokens["refresh_token"]
    write(ACCOUNT, account)


def access_token(stale=None):
    """A token that is good for another five minutes and is not `stale`, the one that OpenAI just refused."""
    with locked():
        account = load()
        if not account.get("refresh_token"):
            raise Refused("Not signed in to ChatGPT. Run /gpt login, then send your message again.")
        if account["access_token"] == stale or account["expires_at"] < time.time() + 300:
            try:
                keep(account, fetch(AUTH + "/api/accounts/oauth/token", {
                    "grant_type": "refresh_token", "client_id": account["client_id"],
                    "refresh_token": account["refresh_token"], "resource": API,
                }))
            except Failed as error:
                status, code, text = error.args
                if status >= 500 or status == 429 or not code:
                    raise OSError(text) from None
                raise Refused("The ChatGPT sign-in has ended. Run /gpt login, then send your message again.") from None
        return account["access_token"]


def decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verified(token, client, nonce):
    """The content of an ID token, once its signature, issuer, audience, end and nonce are right."""
    head, content, signature = token.split(".")
    keys = {key["kid"]: key for key in fetch(AUTH + "/.well-known/jwks.json")["keys"]}
    key = keys[json.loads(decode(head))["kid"]]
    modulus, exponent = (int.from_bytes(decode(key[name]), "big") for name in "ne")
    size = (modulus.bit_length() + 7) // 8
    digest = hashlib.sha256(f"{head}.{content}".encode()).digest()
    block = bytes.fromhex("003031300d060960864801650304020105000420") + digest  # RS256, RFC 8017 section 9.2
    signed = pow(int.from_bytes(decode(signature), "big"), exponent, modulus).to_bytes(size, "big")
    claims = json.loads(decode(content))
    audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
    if (signed != b"\0\1" + b"\xff" * (size - len(block) - 2) + block or claims["iss"] != AUTH
            or client not in audience or claims["exp"] < time.time() or claims["nonce"] != nonce):
        raise Refused("OpenAI's answer to the sign-in could not be verified. Nothing was changed.")
    return claims


class Callback(http.server.BaseHTTPRequestHandler):
    """The two pages here that the browser asks for: the first one leads to OpenAI, and OpenAI leads to the last one."""

    timeout = 10

    def do_GET(self):
        if self.path == self.server.path:
            self.send_response(302)
            self.send_header("Location", self.server.url)
            return self.end_headers()
        url = urllib.parse.urlsplit(self.path)
        answer = dict(urllib.parse.parse_qsl(url.query))
        if url.path != "/auth/callback" or not secrets.compare_digest(answer.get("state", ""), self.server.state):
            return self.send_error(404)
        self.server.answer = answer
        page = b"<title>Ask Either</title><p>You can close this page and go back to Claude Code."
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        with suppress(OSError):
            self.end_headers()
            self.wfile.write(page)

    def log_message(self, *_):
        pass


def login(other=False):
    """`other` changes to another ChatGPT account. OpenAI wants a registration of its own for each."""
    with locked():
        account = {"host": f"urn:uuid:{uuid.uuid4()}", **load()}
        write(ACCOUNT, account)
    client = None if other else account.get("client_id")
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Callback)
    except OSError:
        raise Refused(f"Port {PORT} is in use, perhaps by a sign-in in another window. Try again later.") from None
    server.state, server.answer, server.timeout = state, None, 1
    server.path = "/" + os.environ.get("ASK_EITHER_KEY", secrets.token_hex(4))  # not to be guessed by other users
    redirect = f"http://127.0.0.1:{PORT}/auth/callback"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = dict(
        client_id=client or "dynamic_agent_client", ext_agent_host_id=account["host"], response_type="code",
        redirect_uri=redirect, scope=SCOPE, resource=API, state=state, nonce=nonce, code_challenge_method="S256",
        code_challenge=challenge,
    )
    if not client:
        query["agent_name_hint"] = "Ask Either"
    elif PLAN not in account.get("scopes", [PLAN]):
        query["prompt"] = "consent"  # the person did not allow it the last time, and now wants to
    server.url = f"{AUTH}/api/accounts/authorize?{urllib.parse.urlencode(query)}"
    if "SSH_CONNECTION" not in os.environ:  # else a browser would open where nobody sits
        start = f"http://127.0.0.1:{PORT}{server.path}"
        threading.Thread(target=webbrowser.open, args=[start], daemon=True).start()  # some return only when closed
    end = time.time() + 580
    while not server.answer and time.time() < end:
        server.handle_request()
    server.server_close()
    answer = server.answer or {"error": "nothing came back from the browser within 10 minutes."}
    if "error" in answer:
        raise Refused(f"Not signed in: {answer.get('error_description') or answer['error']}")
    if client and answer.get("client_id", client) != client or not (client := client or answer.get("client_id")):
        raise Refused("OpenAI's answer to the sign-in does not fit. Nothing was changed.")
    with locked():
        if not other and not load().get("refresh_token"):
            write(ACCOUNT, {**load(), "client_id": client})  # the registration stays valid if the rest fails
    tokens = fetch(AUTH + "/api/accounts/oauth/token", {
        "grant_type": "authorization_code", "client_id": client, "code": answer["code"], "code_verifier": verifier,
        "redirect_uri": redirect, "resource": API,
    })
    claims = verified(tokens["id_token"], client, nonce)
    if not other and account.get("subject", claims["sub"]) != claims["sub"]:
        raise Refused("That is another ChatGPT account. To change accounts, run /gpt login other.")
    with locked():
        before = load()
        account = {**before, "client_id": client, "subject": claims["sub"], "scopes": tokens.get("scope", "").split()}
        if PLAN not in account["scopes"]:
            if not other:
                write(ACCOUNT, {name: value for name, value in account.items() if "token" not in name})
            raise Refused("You did not allow Ask Either to use your ChatGPT plan. To allow it, run the command again.")
        keep(account, tokens)
    if before.get("client_id") != client:
        with suppress(OSError, Failed):
            revoke(before)
    names = menu(listed())
    print(f"Signed in as {claims.get('email', 'you')}. You're using your ChatGPT plan: what GPT does here counts "
          f"toward it. Manage usage: {USAGE}\nWhat goes to OpenAI: {NOTICE}\nNow in /model: {', '.join(names)}")


def revoke(account):
    """End a sign-in at OpenAI, once its tokens are no longer in use here."""
    if account.get("refresh_token"):
        fetch(AUTH + "/api/accounts/oauth/revoke", {
            "token": account["refresh_token"], "token_type_hint": "refresh_token", "client_id": account["client_id"]})


def logout():
    with locked():
        account = load()
        write(ACCOUNT, {name: value for name, value in account.items() if "token" not in name})
    try:
        revoke(account)
        print("Signed out of ChatGPT.")
    except (OSError, Failed) as error:
        print(f"Signed out here, but OpenAI did not confirm it: {error.args[-1]}\nAlso disconnect Ask Either in "
              "ChatGPT: Settings > Security and login > Sign in with ChatGPT.")
    menu([])


def listed():
    """The GPT models of this account, as entries for the menu."""
    models = fetch(API + "/models", Authorization=f"Bearer {access_token()}")["models"]
    return [
        {"model": model["slug"], "label": model["display_name"], "description": ROW}
        for model in models if model.get("visibility") == "list" and model["slug"].startswith("gpt-")
    ]


def menu(rows):
    """Put these entries into Claude Code's /model menu in place of the earlier ones."""
    settings = load(SETTINGS)
    picker, env = settings.setdefault("modelPicker", {}), settings.setdefault("env", {})
    old = [row for row in picker.get("options", []) if row.get("description") == ROW]
    picker["options"] = [row for row in picker.get("options", []) if row not in old] + rows
    if settings.get("model") in {row["model"] for row in old} - {row["model"] for row in rows}:
        del settings["model"]  # it was the default for new chats
    if rows:  # Claude Code would assume 1 million for a model that it does not know. It uses its own sizes for Claude
        env.setdefault("CLAUDE_CODE_MAX_CONTEXT_TOKENS", str(WINDOW))
    elif env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS") == str(WINDOW):
        del env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"]
    for holder, name in (picker, "options"), (settings, "modelPicker"), (settings, "env"):
        if not holder.get(name):
            holder.pop(name, None)
    write(SETTINGS, settings)
    return [row["label"] for row in rows]


# --- one request ---------------------------------------------------------------------------------------------------

IDENTITY = "You are a GPT model, made by OpenAI. You work in Claude Code, Anthropic's coding tool, in place of Claude."


def short(name):
    """OpenAI takes tool names of up to 64 characters."""
    return name if len(name) <= 64 else f"{name[:55]}_{hashlib.sha256(name.encode()).hexdigest()[:8]}"


def said(role, parts, **more):
    return {"type": "message", "role": role, **more, "content": parts}


def parts(blocks):
    """Text, pictures and documents in OpenAI's form."""
    result = []
    for block in [{"type": "text", "text": blocks}] if isinstance(blocks, str) else blocks:
        source = block.get("source") or {}
        if block["type"] == "text" or source.get("type") == "text":
            result.append({"type": "input_text", "text": block.get("text") or source.get("data", "")})
        elif source.get("type") == "content":
            result += parts(source["content"])
        elif block["type"] in ("image", "document"):
            data = source.get("url") or f"data:{source['media_type']};base64,{source['data']}"
            if block["type"] == "image":
                result.append({"type": "input_image", "image_url": data})
            elif source.get("url"):
                result.append({"type": "input_file", "file_url": data})
            else:
                name = (block.get("title") or "document").removesuffix(".pdf") + ".pdf"
                result.append({"type": "input_file", "filename": name, "file_data": data})
        else:  # a form that this program does not know is better than a gap
            block.pop("cache_control", None)  # moves on with each request
            result.append({"type": "input_text", "text": json.dumps(block, ensure_ascii=False)})
    return result


def fit(schema):
    """A tool's schema in the form that OpenAI wants. One wrong schema, and it refuses the whole request."""
    if isinstance(schema, list):
        return [fit(part) for part in schema]
    if not isinstance(schema, dict):
        return schema
    schema = {name: fit(part) for name, part in schema.items()}
    if isinstance(schema.get("pattern"), str):
        try:
            re.compile(schema["pattern"])
        except (re.error, OverflowError):  # OpenAI reads patterns as Python does, these are written for JavaScript
            del schema["pattern"]
    kinds = schema["type"] if isinstance(schema.get("type"), list) else [schema.get("type")]
    if "array" in kinds:
        schema.setdefault("items", {})
    if "object" in kinds:
        fields = schema.get("properties") or {}
        schema["properties"] = {name: {} if part is True else part for name, part in fields.items()}
    return schema


def offered(tools):
    """These tools, available from this point of the chat on."""
    return {"type": "additional_tools", "role": "developer", "tools": [
        {"type": "function", "name": short(tool["name"]), "description": tool.get("description", ""),
         "parameters": fit(tool["input_schema"]), "strict": False} for tool in tools
    ]}


def known(body):
    """The tools of a request by name, with those that Claude Code adds in the middle of a chat."""
    late = [{**block["tool"]["definition"], "defer_loading": True}
            for message in body["messages"] if isinstance(message["content"], list)
            for block in message["content"] if block["type"] == "tool_addition" and "definition" in block["tool"]]
    return {tool["name"]: tool for tool in [*late, *(body.get("tools") or ())]}


def translate(body, kept, summary=False):
    """An Anthropic Messages request as an OpenAI Responses request, and the key of the last answer in it.

    OpenAI wants its own earlier output back unchanged, encrypted reasoning included. `kept` has it. The key is the ID
    of a tool call, or a hash of a text and the key before it, because the same words may come again. Where an output is
    missing, as after a resume, the visible part is enough. What comes first has to stay the same from request to
    request, because OpenAI charges less for a beginning that it has seen before.
    """
    system = body.get("system") or ""
    texts = [system] if isinstance(system, str) else [block["text"] for block in system]
    texts = [IDENTITY if t.startswith("You are") and len(t) < 200 and "Anthropic's" in t else t for t in texts]
    texts = [t for t in texts if t and not t.startswith("x-anthropic-billing-header:")]  # differs in each request
    tools = {name: tool for name, tool in known(body).items() if "input_schema" in tool}
    now = [tools.pop(name) for name, tool in list(tools.items()) if not tool.get("defer_loading")]  # offered only once
    items = [offered(now)] if now else []
    if texts:
        items.append(said("developer", parts("\n\n".join(texts))))
    last = None
    for message in body["messages"]:
        blocks = message["content"]
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if message["role"] == "assistant":
            phase = "commentary" if any(block["type"] == "tool_use" for block in blocks) else "final_answer"
            for block in blocks:  # Claude's thinking stays out
                if block["type"] == "text":
                    last, text = hash((last, block["text"])), [{"type": "output_text", "text": block["text"]}]
                    items += kept.get(last) or [said("assistant", text, phase=phase)]
                elif block["type"] == "tool_use":
                    last, given = block["id"], json.dumps(block["input"], ensure_ascii=False)
                    items += kept.get(last) or [
                        {"type": "function_call", "call_id": last, "name": short(block["name"]), "arguments": given}]
            continue
        role = "developer" if message["role"] == "system" else "user"
        for block in blocks:
            if block["type"] == "tool_addition":
                tool = tools.pop((block["tool"].get("definition") or block["tool"])["name"], None)
                items += [offered([tool])] if tool else []
                continue
            if block["type"] != "tool_result":
                if items and items[-1].get("role") == role and items[-1]["type"] == "message":
                    items[-1]["content"] += parts([block])
                else:
                    items.append(said(role, parts([block])))
                continue
            result = block.get("content") or ""
            found = [] if isinstance(result, str) else [part for part in result if part["type"] == "tool_reference"]
            found = [tools.pop(part["tool_name"]) for part in found if part["tool_name"] in tools]
            output = parts(result if isinstance(result, str) else [p for p in result if p["type"] != "tool_reference"])
            if block.get("is_error"):  # OpenAI has no such field
                output = parts("The tool reported an error:") + output
            if found:
                names = ", ".join(short(tool["name"]) for tool in found)
                output += parts(f"Available from now on, besides the earlier tools: {names}")
            if all(part["type"] == "input_text" for part in output):
                output = "\n".join(part["text"] for part in output)
            items.append({"type": "function_call_output", "call_id": block["tool_use_id"], "output": output})
            if found:
                items.append(offered(found))
    request = {
        "model": body["model"], "input": items, "store": False, "stream": True,
        "reasoning": {"effort": (body.get("output_config") or {}).get("effort", "medium")},
    }
    choice = "none" if summary else (body.get("tool_choice") or {}).get("type", "auto")
    if choice != "auto":
        request["tool_choice"] = "none" if choice == "none" else "required"
    for tool in body.get("tools") or ():
        if tool.get("type", "").startswith("web_search"):
            domains = {name: tool[name] for name in ("allowed_domains", "blocked_domains") if tool.get(name)}
            request["tools"] = [{"type": "web_search", **({"filters": domains} if domains else {})}]
    shape = (body.get("output_config") or {}).get("format") or {}
    if shape.get("schema"):
        shape = {"type": "json_schema", "name": "answer", "schema": shape["schema"], "strict": False}
        request["text"] = {"format": shape}
    return request, last


def estimate(value):
    """About how many tokens this is: one for four characters, and 1600 for a picture or a document."""
    if isinstance(value, dict):
        return 1600 if value.get("type") == "base64" else sum(map(estimate, value)) + sum(map(estimate, value.values()))
    if isinstance(value, list):
        return sum(map(estimate, value))
    return len(str(value)) // 4 + 1


def packed(data):
    """OpenAI takes no more than 1 MiB that is not compressed. It documents zstd, and takes gzip as well."""
    if len(data) < 1_000_000:
        return data, {}
    if zstandard:
        return zstandard.compress(data), {"Content-Encoding": "zstd"}
    return gzip.compress(data, 1), {"Content-Encoding": "gzip"}


def read(upstream, events):
    """Hand on OpenAI's events, then None."""
    try:
        for line in upstream:
            if line.startswith(b"data: {"):
                events.put(json.loads(line[6:]))
    except (OSError, ValueError, http.client.HTTPException):
        pass
    events.put(None)


class Session(http.server.BaseHTTPRequestHandler):
    """Answers Claude Code's requests for a GPT model."""

    kept = {}

    def do_POST(self):
        self.body = body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "/count_tokens" in self.path:
            return self.reply(200, {"input_tokens": estimate(body)})
        if (body.get("thread") or {}).get("type") == "continue":  # only what is new: Claude Code then sends all of it
            text = "thread continuation is not supported on this route; resend the full conversation"
            return self.fail(400, "invalid_request_error", text, details={"error_code": "thread_unsupported_request"})
        # `claude -p` and the Agent SDK do not wait. A background session counts as unattended, but its entry is "cli".
        env = os.environ.get
        waits = env("CLAUDE_CODE_SESSION_ATTENDED") == "1" or env("CLAUDE_CODE_ENTRYPOINT") == "cli"
        # Without streaming, nothing can show that this waits.
        self.patience = time.time() + 86400 if waits and body.get("stream") else 0
        try:
            self.answer()
        except Refused as error:
            self.fail(400, "invalid_request_error", str(error))
        except BrokenPipeError:
            pass  # stopped with Esc
        except (OSError, http.client.HTTPException) as error:  # Claude Code tries again by itself
            self.fail(529, "overloaded_error", f"No usable answer from OpenAI: {error}")
        except Exception as error:
            text = f"Ask Either could not pass this on, it may need an update: {error!r}"
            self.fail(400, "invalid_request_error", text)
            raise

    # What has been sent of the answer. The connection, and with it this object, ends after each one (HTTP/1.0).
    message, blocks, opened = None, 0, False

    def answer(self):
        try:
            session = json.loads(self.body["metadata"]["user_id"])["session_id"]
        except (KeyError, TypeError, ValueError):
            session = ""
        session = str(uuid.uuid5(uuid.NAMESPACE_OID, session))  # OpenAI finds the cached beginning of a chat by this
        stale = None
        while True:
            request, last = translate(self.body, self.kept, summary="x-claude-code-compaction" in self.headers)
            data, encoding = packed(json.dumps({**request, "prompt_cache_key": session}, ensure_ascii=False).encode())
            token = access_token(stale)
            call = urllib.request.Request(API + "/responses", data, {
                "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "ask-either",
                "session-id": session, **encoding,
            })
            try:
                with urllib.request.urlopen(call, timeout=300) as upstream:
                    return self.relay(upstream, last)
            except urllib.error.HTTPError as error:
                status, code, text = explain(error.read(), error.code).args
                print(f"OpenAI answered {status} {code}, request {error.headers.get('x-request-id')}", file=sys.stderr)
            except Failed as error:
                status, code, text = error.args
            if (status == 401 and code != "subscription_sharing_invalid_user" or code == "token_expired") and not stale:
                stale = token
            elif code == "invalid_encrypted_content" and self.kept:  # as after a change of accounts
                self.kept.clear()
            elif code.endswith("usage_limit_exceeded") and not self.blocks and not self.opened:
                self.wait()
            elif code == "context_length_exceeded":  # in these words Claude Code compacts the chat and goes on
                size = max(estimate(self.body), WINDOW * 11 // 10)  # with a gap of 1 it would drop one step at a time
                raise Refused(f"prompt is too long: {size} tokens > {WINDOW} maximum")
            elif status >= 500 or status == 429:
                raise OSError(f"{text} {code}".strip())
            else:
                raise Refused(f"OpenAI refused the request: {text} {code}".strip())

    def wait(self):
        """OpenAI does not say when a limit ends, so ask again every quarter of an hour."""
        if time.time() > self.patience:
            raise Refused(f"ChatGPT usage limit reached: {USAGE}. Pick Claude in /model, or try again later.")
        again = time.time() + PAUSE
        try:
            while time.time() < again:
                # each time, because the end of another wait takes it away
                print(f"ChatGPT limit reached, waiting. For Claude: /model, then Esc. {USAGE}", flush=True)
                self.beat()
                time.sleep(5)
        finally:
            print(flush=True)

    def relay(self, upstream, last):
        events, pending, text, searches, links, calls = queue.SimpleQueue(), [], "", [], [], 0
        connection = socket.socket(fileno=os.dup(upstream.fileno()))
        reader = threading.Thread(target=read, args=(upstream, events), daemon=True)
        reader.start()
        self.sent = time.time()
        try:
            while True:
                if time.time() >= self.sent + 5:  # GPT is silent, or writes the arguments of a long call
                    self.beat()
                try:
                    event = events.get(timeout=5)
                except queue.Empty:
                    continue
                if event is None:
                    raise OSError("the answer broke off")
                kind, item = event["type"], event.get("item") or {}
                if kind in ("response.output_text.delta", "response.refusal.delta") and event["delta"]:
                    if not text:
                        self.open({"type": "text", "text": ""})
                    text += event["delta"]
                    self.delta({"type": "text_delta", "text": event["delta"]})
                elif kind in ("response.failed", "error"):
                    raise explain(event.get("response") or event)
                elif kind in ("response.completed", "response.incomplete"):
                    if searches:
                        self.found(searches, links)
                    return self.complete(event["response"], calls)
                elif kind == "response.output_item.done":
                    pending.append(item)
                    if item["type"] == "message" and text:
                        last = hash((last, text))
                        self.kept[last], pending, text = pending, [], ""
                        links += [link for part in item["content"] for link in part.get("annotations") or ()]
                    elif item["type"] == "function_call":  # Claude Code puts the calls after the texts
                        self.kept[item["call_id"]], pending, calls = pending, [], calls + 1
                        self.call(item)
                    elif item["type"] == "web_search_call":
                        searches.append(item)
        finally:
            with connection, suppress(OSError):  # after Esc, this ends the request at OpenAI, and `reader`
                connection.shutdown(socket.SHUT_RDWR)
            reader.join(5)

    def call(self, item):
        """A tool call, complete, because Claude Code refuses the null or [] that GPT puts into fields it leaves out."""
        tool = {short(name): tool for name, tool in known(self.body).items()}.get(item["name"], item)
        given = item["arguments"] or "{}"
        with suppress(ValueError, AttributeError):  # Claude Code tells GPT itself if this is not valid
            needed = (tool.get("input_schema") or {}).get("required", ())
            fields = {name: value for name, value in json.loads(given).items()
                      if name in needed or value is not None and value != []
                      or tool["name"].startswith("mcp__")}  # there, null or [] can mean: empty this field
            given = json.dumps(fields, ensure_ascii=False)
        self.open({"type": "tool_use", "id": item["call_id"], "name": tool["name"], "input": {}})
        self.delta({"type": "input_json_delta", "partial_json": given})
        self.close()

    def found(self, searches, links):
        """The result of a web search, in the form that Claude Code's WebSearch tool reads."""
        call = f"srvtoolu_{uuid.uuid4().hex}"
        query = (searches[0].get("action") or {}).get("query") or ""
        pages = {link["url"]: link.get("title") or link["url"] for link in links if link.get("url")}
        results = [{"type": "web_search_result", "title": title, "url": url, "encrypted_content": "", "page_age": None}
                   for url, title in pages.items()]
        self.open({"type": "server_tool_use", "id": call, "name": "web_search", "input": {"query": query}})
        self.open({"type": "web_search_tool_result", "tool_use_id": call, "content": results})

    def complete(self, response, calls):
        usage = response.get("usage") or {}
        cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
        why = (response.get("incomplete_details") or {}).get("reason")
        if why == "content_filter":
            raise Refused("OpenAI's content filter stopped the answer.")
        self.close()
        stop = "max_tokens" if why else "tool_use" if calls else "end_turn"
        self.send("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage={
            "input_tokens": usage.get("input_tokens", 0) - cached, "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": 0, "output_tokens": usage.get("output_tokens", 0),
        })
        self.send("message_stop")

    def open(self, block):
        """Start a part of the answer. It ends the one before only now: if OpenAI breaks off in the middle of a text,
        Claude Code asks again, but after a complete one it stops."""
        self.close()
        self.send("content_block_start", index=self.blocks, content_block=block)
        self.opened = True

    def delta(self, more):
        self.send("content_block_delta", index=self.blocks, delta=more)

    def close(self):
        if self.opened:
            self.send("content_block_stop", index=self.blocks)
            self.blocks, self.opened = self.blocks + 1, False

    def beat(self):
        """Show Claude Code that the answer goes on. With nothing but pings it would give up after ten minutes."""
        self.send("message_delta", delta={"stop_reason": None, "stop_sequence": None}, usage={"output_tokens": 0})

    def send(self, kind, **fields):
        self.sent = time.time()
        if not self.message:
            self.message = {  # with an ID that begins with msg_, Claude Code may later send only what is new
                "id": f"gpt_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "model": self.body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
            if self.body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.send("message_start", message=self.message)
        if self.body.get("stream"):
            data = json.dumps({"type": kind, **fields}, ensure_ascii=False)
            self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())
            self.wfile.flush()
        else:
            self.collect(kind, **fields)

    def collect(self, kind, content_block=None, delta=None, usage=None, **_):
        """The same answer in one piece."""
        content = self.message["content"]
        if content_block:
            content.append(content_block)
        elif kind == "content_block_delta" and "text" in delta:
            content[-1]["text"] += delta["text"]
        elif kind == "content_block_delta":
            content[-1]["input"] = json.loads(delta["partial_json"])
        elif usage and delta["stop_reason"]:
            self.message.update(delta, usage=usage)
            self.reply(200, self.message)

    def fail(self, status, kind, text, **more):
        report = {"type": kind, "message": text, **more}
        with suppress(BrokenPipeError):
            if self.message and self.body.get("stream"):
                self.send("error", error=report)
            else:
                self.reply(status, {"type": "error", "error": report})

    def reply(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128  # many subagents may start at once


def serve():
    folder = tempfile.mkdtemp(prefix="ask-either-")  # only for its owner
    parent = os.getppid()
    for ending in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(ending, lambda *_: sys.exit())
    try:
        server = Server(f"{folder}/socket", Session)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"{folder}/socket", flush=True)
        while os.getppid() == parent:
            time.sleep(2)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    # A browser that the sign-in starts would keep the output open, and Claude Code waits for the end of that.
    sys.stdout, sys.stderr = (open(os.dup(number), "w", buffering=1) for number in (1, 2))
    for number in 1, 2:
        os.dup2(os.open(os.devnull, os.O_WRONLY), number)
    try:
        if sys.argv[1:] == ["serve"]:
            serve()
        elif sys.argv[1:] in (["login"], ["login", "other"]):
            login(other=len(sys.argv) > 2)
        elif sys.argv[1:] == ["logout"]:
            logout()
        else:
            sys.exit(__doc__)
    except KeyboardInterrupt:
        sys.exit(130)
    except (Refused, Failed) as error:
        sys.exit(str(error.args[-1]))
    except (OSError, ValueError, LookupError) as error:
        sys.exit(f"{type(error).__name__}: {error}")
