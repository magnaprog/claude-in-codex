#!/usr/bin/env python3
"""Checks what happens to a request that reaches the gateway without a Codex login.

Run: python3 tests/test_login.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

FOLDER = tempfile.TemporaryDirectory()  # removed at the end
SHORT = Path(FOLDER.name)
HOME = SHORT / ("long" * 30)  # longer than a socket path may be; Codex links to a short one
os.environ["CODEX_HOME"] = str(HOME)
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).parent.parent / "skill/scripts"))
import claude_gateway  # noqa: E402

received = []


async def service(reader, writer):
    """Stands in for Codex's shared service. The gateway's frames use an all-zero mask, so they read as text."""
    await reader.readuntil(b"\r\n\r\n")
    try:  # Codex hangs up on a client that does not wait for its answer
        await asyncio.wait_for(reader.read(1), 0.1)
        return writer.close()
    except asyncio.TimeoutError:
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
    while (head := await reader.read(8)):
        call = json.loads(await reader.readexactly(int.from_bytes(head[2:4], "big")))
        received.append((call["method"], call["params"].get("forceRefetch")))
        writer.write(b"\x81\x10" + json.dumps({"id": call["id"]}).encode())
    writer.close()


async def bridge(reader, writer):
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 6\r\n\r\nbridge")
    writer.close()


async def ask(port, model, authorization=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    body = json.dumps({"model": model, "input": []}).encode()
    login = f"Authorization: {authorization}\r\n" if authorization else ""
    writer.write(f"POST /v1/responses HTTP/1.1\r\n{login}Content-Length: {len(body)}\r\n\r\n".encode() + body)
    answer = (await reader.read()).decode()
    writer.close()
    received.clear()
    await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()})  # the reload starts a second after the answer
    return answer, list(received)


async def main():
    (HOME / "app-server-control").mkdir(parents=True)
    await asyncio.start_unix_server(service, SHORT / "socket")
    (HOME / "app-server-control/app-server-control.sock").symlink_to(SHORT / "socket")
    upstream = await asyncio.start_server(bridge, "127.0.0.1", 0)
    claude_gateway.upstream = lambda: upstream.sockets[0].getsockname()
    gateway = await asyncio.start_server(claude_gateway.handle, "127.0.0.1", 0)
    port = gateway.sockets[0].getsockname()[1]
    reloaded = [("initialize", None), ("app/list", True)]
    claude, gpt = "claude-opus-5-6", "gpt-6.2-sol"

    answer, calls = await ask(port, claude)
    assert "Codex is signed out" in answer and calls == [], (answer, calls)

    (HOME / "auth.json").write_text(json.dumps({"tokens": {"access_token": "secret"}}))
    answer, calls = await ask(port, claude)
    assert "reading it again" in answer and calls == reloaded, (answer, calls)
    answer, calls = await ask(port, gpt)
    assert answer.endswith("bridge") and calls == reloaded, (answer, calls)

    for wrong in ("Bearer other", "Bearer", "Bearer "):
        answer, calls = await ask(port, claude, wrong)
        assert answer.startswith("HTTP/1.1 401") and calls == [], (wrong, answer, calls)
    (HOME / "auth.json").write_text(json.dumps({"tokens": None}))
    answer, calls = await ask(port, claude, "Bearer ")
    assert answer.startswith("HTTP/1.1 401") and calls == [], (answer, calls)
    print("ok")


asyncio.run(main())
