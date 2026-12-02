import json
from pathlib import Path

from .mcp import Server
from .output import BrainError, Finding

# Cursor's cursor-agent has --plugin-dir and no system prompt flag; its adapter comes later.
ADAPTERS = ("claude", "codex")
# The harnesses that take a plugin folder for one session; the others get skills from a pinned source in the instruction.
PLUGIN_DIRS = ("claude",)


def command(harness: str, plugin_dirs: list[Path], instruction: str, extra: list[str], add_dirs: list[Path] = (), servers: list[Server] = ()) -> list[str]:
    # The agent's MCP servers are added for this session only; the harness's global config is never written.
    if harness == "claude":
        plugins = [arg for folder in plugin_dirs for arg in ("--plugin-dir", str(folder))]
        # Claude Code reads files outside the working folder only in a folder it is given.
        reads = [arg for folder in add_dirs for arg in ("--add-dir", str(folder))]
        tools = ["--mcp-config", json.dumps({"mcpServers": {s.id: s.claude() for s in servers}})] if servers else []
        return ["claude", *plugins, *reads, *tools, "--append-system-prompt", instruction, *extra]
    if harness == "codex":
        # Codex has no plugin flag for one session, so the instruction's SKILL.md paths do the loading.
        # A -c value is parsed as TOML, and a JSON string is a valid TOML basic string.
        tools = [arg for s in servers for arg in ("-c", f"mcp_servers.{s.id}={s.codex()}")]
        return ["codex", *tools, "-c", f"developer_instructions={json.dumps(instruction, ensure_ascii=False)}", *extra]
    raise BrainError(Finding("load.no_adapter", harness, f"brain load has no adapter for {harness} yet.", f"Pass --harness {' or --harness '.join(ADAPTERS)}."), outcome="error")
