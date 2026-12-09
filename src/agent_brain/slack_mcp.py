"""brain-slack-mcp: a stdio MCP server that lets a brain-loaded agent post in one Slack channel.

The machine's mcp.toml fixes the channel (--channel); the tools take none, so a session cannot
post anywhere else. Each post is signed with the agent brain load started (BRAIN_AGENT) and shown
under its name. The bot token is read from the macOS keychain at each call and never printed."""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable

from . import __version__
from .mcp import AGENT_ENV

SERVICE = "brain-slack"
CHANNEL = re.compile(r"[CG][A-Z0-9]{6,}")
TS = re.compile(r"\d{9,}\.\d{1,6}")
LIMIT = 3500
PROTOCOL = "2025-06-18"
TOOLS = [
    {"name": "post", "description": "Post a new top-level message in the team channel, signed with your name. Returns its thread_ts, to reply in its thread later.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "description": "The message, in Slack mrkdwn. Tag a teammate by name as plain text."}}, "required": ["text"], "additionalProperties": False}},
    {"name": "reply", "description": "Reply in a thread of the team channel, signed with your name.",
     "inputSchema": {"type": "object", "properties": {"thread_ts": {"type": "string", "description": "The thread's ts, such as 1765300000.123456: the ts of its first message."},
                                                       "text": {"type": "string", "description": "The reply, in Slack mrkdwn."}}, "required": ["thread_ts", "text"], "additionalProperties": False}},
]
for tool in TOOLS:
    tool["annotations"] = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}


class PostError(Exception):
    """What went wrong and what fixes it, for the agent. Never holds the token."""


def keychain_token(service: str) -> str:
    try:
        found = subprocess.run(["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PostError(f"The keychain could not be read ({type(exc).__name__}).") from None
    token = found.stdout.strip()
    if found.returncode != 0 or not token.startswith("xoxb-"):
        raise PostError(f"No Slack bot token in the keychain under the service {service}. Ask the person who runs this machine to add it; the session cannot post until then.")
    return token


def slack_post(token: str, body: dict) -> dict:
    request = urllib.request.Request("https://slack.com/api/chat.postMessage", data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return json.loads(answer.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise PostError(f"Slack did not answer ({getattr(exc, 'reason', None) or type(exc).__name__}). Try again in a minute.") from None


class Poster:
    def __init__(self, channel: str, agent: str, token: Callable[[], str], send: Callable[[str, dict], dict] = slack_post) -> None:
        self.channel, self.agent, self.token, self.send = channel, agent, token, send

    def post(self, text: str, thread_ts: str = "") -> dict:
        if not self.agent:
            raise PostError(f"{AGENT_ENV} is not set, so the post would not say who wrote it. Start the session with brain load <agent>.")
        text = (text or "").strip()
        if not text:
            raise PostError("The text is empty.")
        if len(text) > LIMIT:
            raise PostError(f"The text has {len(text)} characters; the most is {LIMIT}. Shorten it, or post a link to the full text.")
        if thread_ts and not TS.fullmatch(thread_ts):
            raise PostError(f"{thread_ts!r} is not a Slack ts. Pass the ts of the thread's first message, such as 1765300000.123456.")
        body = {"channel": self.channel, "text": f"{text}\n— {self.agent}", "username": self.agent, "unfurl_links": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        answer = self.send(self.token(), body)
        if not answer.get("ok"):
            error = str(answer.get("error", "unknown"))
            fixes = {"not_in_channel": "Invite the app to the channel.", "channel_not_found": "Invite the app to the channel, or fix --channel in mcp.toml.",
                     "thread_not_found": "Check the thread_ts.", "missing_scope": "Give the app chat:write and chat:write.customize, and reinstall it.",
                     "invalid_auth": "Replace the token in the keychain.", "token_revoked": "Replace the token in the keychain."}
            raise PostError(f"Slack refused the post ({error}). {fixes.get(error, '')}".strip())
        ts = str(answer.get("ts", ""))
        return {"posted": True, "channel": self.channel, "ts": ts, "thread_ts": thread_ts or ts}


def handle(message: dict, poster: Poster) -> dict | None:
    # One JSON-RPC message in, its answer out; a notification gets none.
    method, mid = message.get("method"), message.get("id")
    if mid is None:
        return None
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": {"name": "brain-slack", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        name, arguments = params.get("name"), params.get("arguments") or {}
        if name not in ("post", "reply"):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"No tool {name!r}."}}
        try:
            done = poster.post(str(arguments.get("text", "")), str(arguments.get("thread_ts", "")) if name == "reply" else "")
            result = {"content": [{"type": "text", "text": json.dumps(done)}], "isError": False}
        except PostError as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"No method {method!r}."}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(poster: Poster, stdin=sys.stdin, stdout=sys.stdout) -> None:
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Not JSON."}}
        else:
            answer = handle(message, poster) if isinstance(message, dict) else None
        if answer is not None:
            stdout.write(json.dumps(answer) + "\n")
            stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="brain-slack-mcp", description="An MCP server that posts in one Slack channel, signed with the agent brain load started.")
    parser.add_argument("--channel", required=True, help="The one channel id the session may post in, such as C0CKQCGKEAD.")
    parser.add_argument("--keychain-service", default=SERVICE, help=f"The keychain service that holds the xoxb- bot token (default {SERVICE}).")
    args = parser.parse_args(argv)
    if not CHANNEL.fullmatch(args.channel):
        parser.error(f"{args.channel!r} is not a channel id.")
    serve(Poster(args.channel, os.environ.get(AGENT_ENV, "").strip(), lambda: keychain_token(args.keychain_service)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
