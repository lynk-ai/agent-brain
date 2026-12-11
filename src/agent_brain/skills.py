import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

from .output import Finding
from .snapshot import cache_root, extract, lock, remove

# Skills from outside the brains, each from a source the agent's own agent.md declares in skill_sources. Two kinds:
# git: a repository pinned to one commit. brain load fetches it once into a read-only cache; a commit never changes, so
#      the cache is never fetched again.
# mcp: an MCP server the session connects to serves the skills. brain load fetches nothing; it names them to the agent.
MARKER = ".brain-skills.yaml"
WARN = "warn"


@dataclass(frozen=True)
class Source:
    name: str
    repo: str = ""
    commit: str = ""
    path: str = "."
    # The MCP server, by its id, that serves this source's skills; then there is no repo to fetch.
    mcp: str | None = None


@dataclass(frozen=True)
class Served:
    source: str
    id: str
    server: str


@dataclass(frozen=True)
class Outside:
    source: str
    id: str
    folder: Path
    description: str

    @property
    def skill_file(self) -> Path:
        return self.folder / "SKILL.md"


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def git(folder: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)


def checkout(source: Source) -> tuple[Path | None, str]:
    # One bare mirror per source holds only the pinned commits; the folder for a commit is that commit's path, unpacked.
    base = cache_root() / "skills" / slug(source.name)
    folder = base / source.commit[:12]
    if (folder / MARKER).is_file():
        return folder, ""
    mirror = base / ".mirror.git"
    if not mirror.is_dir():
        mirror.mkdir(parents=True)
        git(mirror, "init", "--quiet", "--bare")
    if git(mirror, "cat-file", "-e", f"{source.commit}^{{commit}}").returncode != 0:
        fetched = git(mirror, "fetch", "--quiet", "--depth=1", repo_url(source.repo), source.commit)
        if fetched.returncode != 0:
            return None, (fetched.stderr.strip().splitlines() or ["no network"])[-1]
    building = base / f".building-{source.commit[:12]}-{os.getpid()}"
    if building.exists():
        remove(building)
    building.mkdir()
    try:
        extract(mirror, source.commit, [source.path], building)
        (building / MARKER).write_text(yaml.safe_dump({"source": source.name, "repo": source.repo, "commit": source.commit, "path": source.path}, sort_keys=False))
        try:
            building.rename(folder)
        except OSError:
            # Another session unpacked the same commit first; it is the same.
            remove(building)
            return folder, ""
        lock(folder)
    except BaseException:
        if building.exists():
            remove(building)
        raise
    return folder, ""


def repo_url(repo: str) -> str:
    # A URL is given to git as it is; a local path is expanded.
    return str(Path(repo).expanduser()) if repo.startswith(("/", "~", "./", "../")) else repo


def description_of(skill_file: Path) -> str:
    from .records import split_front_matter

    try:
        meta, _ = split_front_matter(skill_file.read_text())
    except (OSError, ValueError, yaml.YAMLError):
        return ""
    value = (meta or {}).get("description")
    return " ".join(value.split()) if isinstance(value, str) else ""


def sources_of(meta: dict, where: str) -> tuple[dict[str, Source], list[Finding]]:
    # agent.md's skill_sources: {<label>: {mcp: <server id>}} or {<label>: {git: <repo>, commit: <full commit>, path: <folder>}}.
    raw = meta.get("skill_sources") or {}
    fix = ("Write skill_sources: {<label>: {mcp: <MCP server id>}} for skills an MCP server serves, or"
           " {<label>: {git: <repository URL or path>, commit: '<the full 40-character commit, quoted>', path: <optional folder of the skills>}} to download them.")
    if not isinstance(raw, dict):
        return {}, [Finding("load.bad_skill_source", where, "skill_sources must map each label to an mcp server or a git repository.", fix)]
    found, problems = {}, []
    for name, spec in raw.items():
        ok = isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][\w./-]*", name) is not None and isinstance(spec, dict)
        if ok and set(spec) == {"mcp"}:
            if isinstance(spec["mcp"], str) and re.fullmatch(r"[A-Za-z0-9][\w-]*", spec["mcp"]):
                found[name] = Source(name, mcp=spec["mcp"])
                continue
        elif ok and "git" in spec and set(spec) <= {"git", "commit", "path"}:
            if isinstance(spec["git"], str) and spec["git"].strip() and isinstance(spec.get("commit"), str) and re.fullmatch(r"[0-9a-f]{40}", spec["commit"]) and isinstance(spec.get("path", "."), str):
                found[name] = Source(name, spec["git"], spec["commit"], spec.get("path") or ".")
                continue
        problems.append(Finding("load.bad_skill_source", where, f"The skill source {name!r} needs either mcp: <server id>, or git: <repository> with a full 40-character commit (and an optional path), and nothing else.", fix))
    return found, problems


def resolve(wanted: list[tuple[str, str]], sources: dict[str, Source], where: str) -> tuple[list[Outside], list[Served], list[Finding]]:
    # A git skill that does not arrive warns, and the session starts without it, as an MCP skill whose server is not connected does.
    found: list[Outside] = []
    served: list[Served] = []
    findings: list[Finding] = []
    folders: dict[str, Path | None] = {}
    for name, sid in wanted:
        source = sources.get(name)
        if source is None:
            continue
        if source.mcp:
            served.append(Served(name, sid, source.mcp))
            continue
        if name not in folders:
            folder, error = checkout(source)
            folders[name] = folder
            if folder is None:
                ids = ", ".join(f"{name}:{i}" for n, i in wanted if n == name)
                findings.append(Finding("load.skill_fetch_failed", where, f"Could not fetch {source.repo} at {source.commit[:12]}, so this session starts without {ids}: {error}", "Check the network and the commit in the agent's skill_sources, then load again.", WARN))
        top = folders[name]
        if top is None:
            continue
        skill = (top / source.path / sid).resolve()
        if not (skill / "SKILL.md").is_file():
            findings.append(Finding("load.skill_missing", where, f"{name}:{sid} is not at {source.path}/{sid}/SKILL.md in {source.repo} at {source.commit[:12]}, so this session starts without it.", f"Fix the id in agent.md, or move the commit in its skill_sources to one that has {source.path}/{sid}/SKILL.md.", WARN))
            continue
        found.append(Outside(name, sid, skill, description_of(skill / "SKILL.md")))
    return found, served, findings


def plugins(found: list[Outside]) -> list[Path]:
    # Claude Code loads a plugin folder for one session: one per source, holding only the skills this agent names.
    made = []
    for name in dict.fromkeys(s.source for s in found):
        mine = [s for s in found if s.source == name]
        key = hashlib.sha256("\n".join(str(s.folder) for s in mine).encode()).hexdigest()[:12]
        folder = cache_root() / "skills" / "plugins" / f"{slug(name)}-{key}"
        if not (folder / MARKER).is_file():
            building = folder.parent / f".building-{folder.name}-{os.getpid()}"
            if building.exists():
                remove(building)
            (building / ".claude-plugin").mkdir(parents=True)
            (building / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": slug(name), "description": f"Skills from {name}, as brain load pinned them."}, indent=2) + "\n")
            for skill in mine:
                shutil.copytree(skill.folder, building / "skills" / skill.id)
            (building / MARKER).write_text(yaml.safe_dump({"source": name, "skills": [s.id for s in mine]}, sort_keys=False))
            try:
                building.rename(folder)
            except OSError:
                remove(building)
            else:
                lock(folder)
        made.append(folder)
    return made
