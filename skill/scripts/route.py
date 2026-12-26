#!/usr/bin/env python3
"""Turn Claude in Codex's /model menu on or off.

Codex always calls the port in its config.toml, which this never edits. "on" moves the
ChatGPT web bridge to a neighbouring port and starts the gateway in its place; "off"
moves the bridge back. Run "off" before you update the bridge or change its settings, and
"on" afterwards. "idle" changes nothing and fails while a turn is running. This file needs
nothing but Python itself, so that "off" works when the gateway cannot start.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

SERVICE = "ask-either"
BRIDGE_HOME = Path(os.environ.get("CODEX_CHATGPT_WEB_HOME", Path.home() / ".codex-chatgpt-web"))
CONFIG = BRIDGE_HOME / "config.json"
JOURNAL = BRIDGE_HOME / "codex/integration-journal.json"


def journal():
    """The bridge's record of what it wrote into Codex's config.toml."""
    return json.loads(JOURNAL.read_text())


def codex_port():
    """The port Codex calls."""
    return urlsplit(journal()["installed"]["openai_base_url"]).port


def bridge_port():
    return json.loads(CONFIG.read_text())["port"]


def get(port, path):
    # Not through a proxy: Python does not understand 127.0.0.0/8, GNOME's exception for local addresses.
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with direct.open(f"http://127.0.0.1:{port}{path}", timeout=3) as reply:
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
    command = ["systemctl", "--user", "--quiet", *arguments, SERVICE]
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


def require_idle():
    report = bridge(bridge_port())
    if report and (report["active_http_turns"] or report["active_browser_turns"]):
        sys.exit("A GPT turn is running. Try again when it has finished.")
    gateway = service("show", "--property=MainPID", "--value")  # 0 when it is not running
    if gateway != "0" and not subprocess.run(["pgrep", "-P", gateway, "-x", "claude"], capture_output=True).returncode:
        sys.exit("Claude is working in a chat. Try again when it has finished, or press Esc there.")


def move_bridge(old, new):
    """Change the bridge's port and restart it. Its launcher starts it again by itself."""
    running = bridge(old)
    config = {**json.loads(CONFIG.read_text()), "port": new}
    pending = CONFIG.with_suffix(".claude-tmp")
    pending.touch(mode=0o600)
    pending.write_text(json.dumps(config, indent=2) + "\n")
    pending.replace(CONFIG)
    if running:
        os.kill(running["pid"], signal.SIGTERM)
        if not wait(lambda: free(old), 15):
            sys.exit(f"The bridge did not release port {old}. Restart Codex Web GPT, then run this command again.")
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
        service("enable")  # the copy that answers may be an old one that does not start at the next login
        return
    running = False
    if bridge_port() == front:
        require_idle()
        service("stop")
        # If the bridge was updated without "off", Codex now calls the other port of this pair.
        # Swapping them keeps GPT connected in chats that were open before; Claude comes back
        # to those and to the menu once Codex's background server restarts.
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
    if not wait(lambda: get(front, "/claude-gateway/health") == b"ok", 10):
        print(f"The gateway did not start. Undoing. For the reason, run: journalctl --user -u {SERVICE}", file=sys.stderr)
        off()
        sys.exit(1)


def off(expected=False):
    front, back = codex_port(), bridge_port()
    service("disable", "--now")
    if back != front:
        if get(front, "/claude-gateway/health") == b"ok":  # started by hand, or left by an update that failed
            sys.exit("Another copy of this gateway still holds Codex's port. Run install.sh again.")
        if (move_bridge(back, front) or expected) and not settled(back, front):
            sys.exit("The bridge did not come back. Restart Codex Web GPT.")


def status():
    if not journal().get("active", True):
        return print("codex-chatgpt-web is disconnected from Codex. Restart Codex Web GPT to connect it.")
    front, back = codex_port(), bridge_port()
    claude = get(front, "/claude-gateway/health") == b"ok"
    print(f"Claude in /model: {'on' if claude else 'off'}")
    print(f"Codex calls port {front}; the bridge is {'up' if bridge(back) else 'DOWN'} on port {back}")


if __name__ == "__main__":
    actions = {"on": on, "off": off, "status": status, "idle": require_idle}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit("Usage: ask-either on|off|status|idle\nTo choose who answers, type /model in Codex.")
    if not JOURNAL.exists():
        sys.exit("codex-chatgpt-web is not set up. If you removed it, run uninstall.sh of this tool too.")
    if sys.argv[1] == "off":
        require_idle()  # not in off() itself, which also undoes a failed "on"
    actions[sys.argv[1]]()
    if sys.argv[1] in ("on", "off"):
        status()
