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

# Skills from another repository, pinned to one commit in brain.yaml's skill_sources. brain load fetches a pinned commit
# once into a read-only cache; a commit never changes, so the cache is never fetched again.
# A source with library: instead is a skill library's MCP server, such as Bambooks': brain load fetches nothing from it.
# The session reads each skill from that server, and the library gives the version it is set to give.
MARKER = ".brain-skills.yaml"
WARN = "warn"


@dataclass(frozen=True)
class Source:
    name: str
    repo: str = ""
    commit: str = ""
    path: str = "."
    list: str | None = None
    library: str | None = None


@dataclass(frozen=True)
class Served:
    # A skill a library's MCP server serves; version is the one its list file records, if any.
    source: str
    id: str
    library: str
    version: str | None = None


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
    # owner/name is a GitHub repository; anything else (a URL or a local path) is given to git as it is.
    if re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and not Path(repo).expanduser().exists():
        return f"https://github.com/{repo}"
    return str(Path(repo).expanduser()) if repo.startswith(("/", "~", "./", "../")) else repo


def description_of(skill_file: Path) -> str:
    from .records import split_front_matter

    try:
        meta, _ = split_front_matter(skill_file.read_text())
    except (OSError, ValueError, yaml.YAMLError):
        return ""
    value = (meta or {}).get("description")
    return " ".join(value.split()) if isinstance(value, str) else ""


def resolve(wanted: list[tuple[str, str]], sources: dict[str, Source], where: str, versions: dict[str, dict[str, str]] | None = None) -> tuple[list[Outside], list[Served], list[Finding]]:
    found: list[Outside] = []
    served: list[Served] = []
    findings: list[Finding] = []
    folders: dict[str, Path | None] = {}
    for name, sid in wanted:
        source = sources.get(name)
        if source is None:
            continue
        if source.library:
            served.append(Served(name, sid, source.library, (versions or {}).get(name, {}).get(sid)))
            continue
        if name not in folders:
            folder, error = checkout(source)
            folders[name] = folder
            if folder is None:
                findings.append(Finding("load.skill_fetch_failed", where, f"Could not fetch {source.repo} at {source.commit[:12]}, so its skills are not loaded: {error}", "Check the network and the commit in skill_sources, then load again.", WARN))
        top = folders[name]
        if top is None:
            continue
        skill = (top / source.path / sid).resolve()
        if not (skill / "SKILL.md").is_file():
            findings.append(Finding("load.skill_missing", where, f"{name}:{sid} is not a skill folder in {source.repo} at {source.commit[:12]}, so it is not loaded.", f"Fix the id in agent.md, or move the pin in skill_sources to a commit that has {source.path}/{sid}/SKILL.md.", WARN))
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
