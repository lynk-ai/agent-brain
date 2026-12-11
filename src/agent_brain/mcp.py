import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import settings
from .output import Finding, WARN

# An agent.md names MCP servers by id only. How to start each one lives on this machine, never in a brain.
ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
# No env or header values: a key stays in the keychain, an env var or a file a launcher reads, named in needs.
FIELDS = {"url": str, "command": str, "args": list, "enabled_tools": list, "startup_timeout_sec": int, "needs": list}


def path() -> Path:
    # Next to the settings file, so BRAIN_CONFIG moves both for a test.
    return settings.path().parent / "mcp.toml"


@dataclass(frozen=True)
class Server:
    id: str
    url: str = ""
    command: str = ""
    args: tuple[str, ...] = ()
    enabled_tools: tuple[str, ...] = ()
    startup_timeout_sec: int = 0
    needs: tuple[str, ...] = ()

    def codex(self) -> str:
        # A -c value is parsed as TOML: a JSON string or list of strings is valid TOML too.
        parts = [f"url = {json.dumps(self.url)}"] if self.url else [f"command = {json.dumps(self.command)}", f"args = {json.dumps(list(self.args))}"]
        if self.enabled_tools:
            parts.append(f"enabled_tools = {json.dumps(list(self.enabled_tools))}")
        if self.startup_timeout_sec:
            parts.append(f"startup_timeout_sec = {self.startup_timeout_sec}")
        return "{" + ", ".join(parts) + "}"

    def claude(self) -> dict:
        # Claude Code has no list of the tools a server shows, so enabled_tools is for Codex only.
        return {"type": "http", "url": self.url} if self.url else {"type": "stdio", "command": self.command, "args": list(self.args)}


def definitions() -> tuple[dict[str, Server] | None, list[Finding]]:
    # None when this machine has no file: brain check then checks only that each id is well formed.
    where = path()
    if not where.is_file():
        return None, []
    try:
        raw = tomllib.loads(where.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {}, [Finding("mcp.unreadable", str(where), f"The MCP server definitions cannot be read: {exc}.", "Fix the file: one [<server id>] table per server.", WARN)]
    found, problems = {}, []
    fix = "Give it url = <https URL>, or command = <path> with args = [...]; optional enabled_tools, startup_timeout_sec and needs. No keys or tokens in this file."
    for sid, spec in raw.items():
        ok = ID.fullmatch(sid) is not None and isinstance(spec, dict) and set(spec) <= set(FIELDS)
        ok = ok and all(isinstance(spec[k], FIELDS[k]) for k in spec) and bool(spec.get("url")) != bool(spec.get("command"))
        ok = ok and all(isinstance(v, str) for k in ("args", "enabled_tools", "needs") for v in spec.get(k, []))
        if not ok:
            problems.append(Finding("mcp.bad_definition", str(where), f"The MCP server {sid!r} is not a valid definition, so no session gets it.", fix, WARN))
            continue
        found[sid] = Server(sid, spec.get("url", ""), spec.get("command", ""), tuple(spec.get("args", [])), tuple(spec.get("enabled_tools", [])), spec.get("startup_timeout_sec", 0), tuple(spec.get("needs", [])))
    return found, problems


def check_ids(ids: list, known: dict[str, Server] | None, agent: str, where: str) -> list[Finding]:
    findings = []
    for sid in ids:
        if not isinstance(sid, str) or ID.fullmatch(sid) is None:
            findings.append(Finding("load.bad_mcp", where, f"The MCP server {sid!r} is not a server id.", "Write a short id in lowercase letters, digits, - and _, such as elevenlabs. Never a command, a path or a key."))
        elif known is not None and sid not in known:
            findings.append(Finding("load.mcp_unknown", where, f"{agent} turns on the MCP server {sid}, which {path()} does not define.", f"Fix the id in agent.md, or define [{sid}] in {path()}."))
    return findings


def missing(need: str) -> bool:
    if need.startswith("$"):
        return not os.environ.get(need[1:])
    return not Path(need).expanduser().exists()


def resolve(ids: list[str], known: dict[str, Server] | None, where: str) -> tuple[list[Server], list[Finding]]:
    # A server that cannot start warns and the session starts without it. Unknown ids are check_ids' finding.
    servers, findings = [], []
    for sid in ids:
        if known is None:
            findings.append(Finding("load.mcp_missing", where, f"No MCP server definitions on this machine, so the session starts without {sid}.", f"Define [{sid}] in {path()}.", WARN))
        elif sid in known:
            absent = [n for n in known[sid].needs if missing(n)]
            if absent:
                findings.append(Finding("load.mcp_needs", where, f"The MCP server {sid} needs {', '.join(absent)}, which is not set on this machine, so the session starts without it.", "Set it, or fix needs in its definition.", WARN))
            else:
                servers.append(known[sid])
    return servers, findings


def global_servers(harness: str) -> set[str]:
    # Read only: the servers every session of the harness gets from its own global config.
    try:
        if harness == "codex":
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            return set(tomllib.loads((home / "config.toml").read_text()).get("mcp_servers") or {})
        if harness == "claude":
            return set(json.loads((Path.home() / ".claude.json").read_text()).get("mcpServers") or {})
    except (OSError, ValueError, AttributeError):
        pass
    return set()


def global_urls(harness: str) -> set[str]:
    # Read only: the URL of each server every session of the harness gets from its own global config.
    try:
        if harness == "codex":
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            servers = tomllib.loads((home / "config.toml").read_text()).get("mcp_servers") or {}
        elif harness == "claude":
            servers = json.loads((Path.home() / ".claude.json").read_text()).get("mcpServers") or {}
        else:
            return set()
        return {same_url(s["url"]) for s in servers.values() if isinstance(s, dict) and isinstance(s.get("url"), str)}
    except (OSError, ValueError, AttributeError):
        return set()


def same_url(url: str) -> str:
    return url.strip().rstrip("/")


def library_reach(harness: str, served: list, servers: list[Server], where: str) -> list[Finding]:
    # A served skill reaches the session only through a server at its library's URL: the harness's own, or one brain turns on.
    if harness not in ("claude", "codex"):
        return []
    reached = global_urls(harness) | {same_url(s.url) for s in servers if s.url}
    config = "~/.codex/config.toml" if harness == "codex" else "~/.claude.json"
    findings = []
    for library in dict.fromkeys(s.library for s in served):
        if same_url(library) not in reached:
            names = ", ".join(f"{s.source}:{s.id}" for s in served if s.library == library)
            findings.append(Finding("load.library_not_connected", where, f"No MCP server at {library} is connected in {config} or in the agent's mcp:, so this session cannot read {names}.", f"Connect that library's MCP server on this machine, signed in (a library's own setup command does it), or define it in {path()} and list it in the agent's mcp:.", WARN))
    return findings


def leaks(harness: str, ids: list[str], known: dict[str, Server] | None, where: str) -> list[Finding]:
    # A server brain turns on per agent that the global config also gives every session.
    shared = sorted((set(known or {}) & global_servers(harness)) - set(ids))
    config = "~/.codex/config.toml" if harness == "codex" else "~/.claude.json"
    return [Finding("load.mcp_global", where, f"{sid} is in {config} too, so this session gets it although the agent does not list it.", f"Remove {sid} from {config} once every agent that needs it lists it in mcp:.", WARN) for sid in shared]
