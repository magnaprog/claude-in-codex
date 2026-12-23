#!/usr/bin/env python3
"""Turn Claude in Codex's /model menu on or off.

Codex always calls the port in its config.toml, which this never edits. "on" moves the
ChatGPT web bridge to a neighbouring port and starts the gateway in its place; "off"
moves the bridge back. Run "on" again if a bridge update removed Claude from the menu.
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request

from claude_gateway import BRIDGE_HOME, bridge_port, codex_port

SERVICE = os.environ.get("CLAUDE_GATEWAY_SERVICE", "codex-claude-gateway")
CONFIG = BRIDGE_HOME / "config.json"


def get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as reply:
            return reply.read()
    except OSError:
        return None


def bridge(port):
    """The bridge's health report if it is the one answering on this port."""
    try:
        report = json.loads(get(port, "/healthz") or b"{}")
    except ValueError:
        return None
    return report if report.get("service") == "codex-chatgpt-web" and report.get("port") == port else None


def wait(check, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return False


def free(port):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def service(*arguments):
    subprocess.run(["systemctl", "--user", *arguments, SERVICE], check=True, capture_output=True)


def require_idle(port):
    report = bridge(port)
    if report and (report["active_http_turns"] or report["active_browser_turns"]):
        sys.exit("A GPT turn is running. Try again when it has finished.")


def move_bridge(old, new):
    """Change the bridge's port and restart it. Its launcher starts it again by itself."""
    running = bridge(old)
    text = CONFIG.read_text()
    changed, count = re.subn(rf'("port":\s*){old}\b', rf"\g<1>{new}", text)
    if count != 1:
        sys.exit(f"Unexpected format in {CONFIG}; nothing was changed.")
    pending = CONFIG.with_suffix(".claude-tmp")
    pending.touch(mode=0o600)
    pending.write_text(changed)
    pending.replace(CONFIG)
    if running:
        os.kill(running["pid"], signal.SIGTERM)
        if not wait(lambda: free(old), 15):
            sys.exit(f"The bridge did not release port {old}.")
    return bool(running)


def settled(old, new):
    """Wait for the bridge on its new port, stopping one that was still starting on the old."""
    def check():
        if late := bridge(old):
            os.kill(late["pid"], signal.SIGTERM)
        return bridge(new)
    return wait(check)


def on():
    front = codex_port()
    if get(front, "/claude-gateway/health") == b"ok":
        return
    if bridge_port() == front:
        require_idle(front)
        service("stop")
        # After a bridge update Codex calls the other port of this pair. Swapping them
        # keeps chats that were open before the update connected.
        back = next((p for p in (front ^ 1, front + 2, front + 3) if free(p)), None)
        if not back:
            sys.exit("No free port next to the bridge.")
        running = move_bridge(front, back)
        service("enable")
        service("restart")
        if running and not settled(front, back):
            print("The bridge did not come back on its new port. Undoing.", file=sys.stderr)
            off(expected=True)
            sys.exit(1)
    else:
        service("enable")
        service("restart")
    if not wait(lambda: get(front, "/claude-gateway/health") == b"ok", 10):
        print("The gateway did not start. Undoing.", file=sys.stderr)
        off()
        sys.exit(1)


def off(expected=False):
    front, back = codex_port(), bridge_port()
    require_idle(back)
    service("disable", "--now")
    if back != front:
        if (move_bridge(back, front) or expected) and not settled(back, front):
            sys.exit("The bridge did not come back. Restart Codex Web GPT.")


def status():
    front, back = codex_port(), bridge_port()
    claude = get(front, "/claude-gateway/health") == b"ok"
    print(f"Claude in /model: {'on' if claude else 'off'}")
    print(f"Codex calls port {front}; the bridge is {'up' if bridge(back) else 'DOWN'} on port {back}")


if __name__ == "__main__":
    actions = {"on": on, "off": off, "status": status}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit("Usage: claude-in-codex on|off|status")
    actions[sys.argv[1]]()
    if sys.argv[1] != "status":
        status()
