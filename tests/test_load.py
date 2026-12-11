import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agent_brain import adapters, checks, index, scaffold, team
from agent_brain.brain import find
from agent_brain.cli import main
from agent_brain.records import load, write_record

from test_team import agent_without_routines, finish_team

PEOPLE = {
    "triage": ("Tara", "Sorts support tickets by urgency"),
    "writer": ("Wes", "Drafts replies to support tickets"),
    "reviewer": ("Rey", "Reviews drafted replies before they go out"),
}


def set_agent(repo: Path, name: str, **meta) -> None:
    agent = find(repo / "brains" / name)
    record = load(agent).agent
    record.meta.update(meta)
    write_record(record)
    index.write(agent, load(agent), repo)


def set_team_config(crew, text: str) -> None:
    path = crew.root / "brain.yaml"
    path.write_text(path.read_text() + text)


@pytest.fixture
def crew(repo: Path, monkeypatch, tmp_path_factory):
    # Every test reads and writes its own settings file, never the person's.
    monkeypatch.setenv("BRAIN_CONFIG", str(tmp_path_factory.mktemp("settings") / "config.toml"))
    made = scaffold.init_team(repo / "brains" / "acme-support", "acme-support")
    finish_team(made)
    for name, (display, job) in PEOPLE.items():
        agent = agent_without_routines(repo, name)
        text = agent.agent_file.read_text().replace("help-center article drafts", f"{name} work for support tickets")
        agent.agent_file.write_text(text)
        team.add(find(made.root), agent.root)
        set_agent(repo, name, display_name=display, job=job, skills=["acme-support"], books=[])
    crew = find(made.root)
    index.write(crew, load(crew), repo)
    return crew


def run(capsys, *argv):
    code = main(list(argv))
    return code, capsys.readouterr().out


def dry(capsys, crew, *argv):
    # The working folder as it is: these tests check what a load resolves, not where the snapshot comes from.
    return run(capsys, "load", *argv, "--dry-run", "--no-fetch", "--checkout", "--project", str(crew.root))


def test_the_team_brain_with_loads_passes_its_checks(crew, repo):
    for brain in [crew, *(find(repo / "brains" / n) for n in PEOPLE)]:
        assert [f.code for f in checks.blocking(checks.run(find(brain.root)))] == [], brain.name


def test_claude_adapter_builds_the_exact_command():
    built = adapters.command("claude", [Path("/r/brains/sivan"), Path("/r/brains/team")], "You are Sivan.", ["--model", "opus"])
    assert built == ["claude", "--plugin-dir", "/r/brains/sivan", "--plugin-dir", "/r/brains/team", "--append-system-prompt", "You are Sivan.", "--model", "opus"]


def test_claude_adapter_gives_a_plain_skill_folder_outside_the_repo_as_add_dir():
    built = adapters.command("claude", [Path("/r/brains/sivan")], "You are Sivan.", [], [Path("/home/me/skills/style")])
    assert built == ["claude", "--plugin-dir", "/r/brains/sivan", "--add-dir", "/home/me/skills/style", "--append-system-prompt", "You are Sivan."]


def test_codex_adapter_builds_the_exact_command():
    built = adapters.command("codex", [Path("/r/brains/sivan")], 'You are Sivan.\nRead "/r/SKILL.md".', [])
    assert built == ["codex", "-c", 'developer_instructions="You are Sivan.\\nRead \\"/r/SKILL.md\\"."']


def test_cursor_has_no_adapter_yet():
    with pytest.raises(Exception) as caught:
        adapters.command("cursor", [], "x", [])
    assert caught.value.finding.code == "load.no_adapter"


def test_load_matches_the_display_name_and_builds_the_claude_command(crew, repo, capsys):
    code, out = dry(capsys, crew, "tara", "--json")
    data = json.loads(out)
    assert code == 0 and data["value"]["agent"]["name"] == "triage"
    triage, acme = repo / "brains" / "triage", repo / "brains" / "acme-support"
    instruction = (
        "You are Tara. Before your first answer, read these skills in this order and follow them:\n"
        f"{triage.resolve()}/triage/SKILL.md\n{acme.resolve()}/acme-support/SKILL.md"
    )
    assert data["value"]["command"] == ["claude", "--plugin-dir", str(triage.resolve()), "--plugin-dir", str(acme.resolve()), "--append-system-prompt", instruction]
    assert data["findings"] == []


def test_load_matches_the_brain_name_then_a_word_of_the_job(crew, capsys):
    code, out = dry(capsys, crew, "Writer", "--json")
    assert code == 0 and json.loads(out)["value"]["agent"]["display_name"] == "Wes"
    code, out = dry(capsys, crew, "urgency", "--json")
    assert code == 0 and json.loads(out)["value"]["agent"]["name"] == "triage"


def test_an_ambiguous_match_lists_the_agents_and_exits_2(crew, capsys):
    code, out = dry(capsys, crew, "replies")
    assert code == 2 and "[load.ambiguous]" in out
    assert "Wes" in out and "Rey" in out and "Tara" not in out


def test_no_match_says_not_on_the_team_and_lists_the_roster(crew, capsys):
    code, out = dry(capsys, crew, "sivan")
    assert code == 2 and "not on the team" in out and "[load.not_on_team]" in out
    assert all(display in out for display, _ in PEOPLE.values())


def test_a_missing_skill_warns_in_load_and_blocks_in_check(crew, repo, capsys):
    set_agent(repo, "writer", skills=["acme-support", "style-guide"])
    code, out = dry(capsys, crew, "wes")
    assert code == 0 and "warn brains/writer/writer/agent.md: writer loads style-guide" in out and "[load.not_provided]" in out
    assert "style-guide" not in out.split("command:")[1].split("\n")[1]
    blocks = checks.blocking(checks.run(find(crew.root)))
    assert [f.code for f in blocks] == ["load.not_provided"]


def test_a_known_gap_only_warns(crew, repo, capsys):
    set_agent(repo, "writer", skills=["acme-support", "style-guide"])
    set_team_config(crew, "known_gaps: [style-guide]\n")
    crew = find(crew.root)
    findings = checks.run(crew)
    assert checks.blocking(findings) == []
    assert [f.code for f in findings if f.code.startswith("load.")] == ["load.known_gap"]
    code, out = dry(capsys, crew, "wes")
    assert code == 0 and "[load.known_gap]" in out


def test_a_book_not_in_the_list_warns_and_an_unlisted_source_is_skipped(crew, repo, capsys):
    (repo / "tools").mkdir()
    (repo / "tools" / "books.txt").write_text("# book ids\nwrite-a-reply\n")
    set_team_config(crew, "books: {bambooks: tools/books.txt}\n")
    set_agent(repo, "writer", skills=["acme-support"], books=["bambooks:write-a-reply", "bambooks:gone-book", "other:a-book"])
    crew = find(crew.root)
    findings = checks.run(crew)
    assert checks.blocking(findings) == []
    unlisted = [f for f in findings if f.code == "load.book_unlisted"]
    assert len(unlisted) == 1 and "bambooks:gone-book" in unlisted[0].message
    assert [f.file for f in findings if f.code == "load.no_book_list"] == ["brain.yaml"]
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert [f["code"] for f in data["findings"]] == ["load.book_unlisted"]
    assert data["value"]["instruction"].endswith("Your books from bambooks: write-a-reply, gone-book.\nYour books from other: a-book.")


def test_a_bad_book_entry_and_a_bad_team_setting_block_check(crew, repo):
    set_agent(repo, "writer", skills=["acme-support"], books=["no-source"])
    set_team_config(crew, "known_gaps: style-guide\n")
    assert sorted(f.code for f in checks.blocking(checks.run(find(crew.root)))) == ["brain.config", "load.bad_book"]


def make_skill(folder: Path, name: str | None = None) -> Path:
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name or folder.name}\ndescription: A plain skill.\n---\nBody.\n")
    return folder


def test_a_path_load_is_read_from_the_repository_top_and_gets_no_plugin_dir(crew, repo, capsys, monkeypatch):
    style = make_skill(repo / "skills" / "style-guide")
    set_agent(repo, "writer", skills=["./skills/style-guide", "acme-support"])
    assert checks.blocking(checks.run(find(crew.root))) == []
    monkeypatch.chdir(repo / "brains")
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["findings"] == []
    built = data["value"]["command"]
    assert str(style.resolve()) not in built and "--add-dir" not in built
    files = data["value"]["instruction"].splitlines()[1:4]
    assert files == [f"{(repo / 'brains' / 'writer').resolve()}/writer/SKILL.md", f"{style.resolve()}/SKILL.md", f"{(repo / 'brains' / 'acme-support').resolve()}/acme-support/SKILL.md"]


def test_a_path_load_outside_the_working_repo_gets_add_dir(crew, repo, capsys, monkeypatch, tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    style = make_skill(home / ".agents" / "skills" / "style-guide")
    set_agent(repo, "writer", skills=["~/.agents/skills/style-guide"])
    monkeypatch.chdir(repo)
    code, out = dry(capsys, crew, "wes", "--json")
    built = json.loads(out)["value"]["command"]
    assert built[built.index("--add-dir") + 1] == str(style.resolve())
    assert built.count("--plugin-dir") == 1


def test_a_path_load_with_no_skill_md_blocks_in_check_and_warns_in_load(crew, repo, capsys):
    (repo / "skills" / "empty").mkdir(parents=True)
    set_agent(repo, "writer", skills=["./skills/empty", "../nowhere"])
    assert [f.code for f in checks.blocking(checks.run(find(crew.root)))] == ["load.bad_path", "load.bad_path"]
    code, out = dry(capsys, crew, "wes")
    assert code == 0 and out.count("warn") == 2 and "[load.bad_path]" in out


def test_a_path_load_whose_skill_md_names_another_skill_warns(crew, repo, capsys):
    make_skill(repo / "skills" / "style-guide", name="house-style")
    set_agent(repo, "writer", skills=["./skills/style-guide"])
    findings = checks.run(find(crew.root))
    assert checks.blocking(findings) == [] and [f.code for f in findings if f.code.startswith("load.")] == ["load.skill_name"]
    code, out = dry(capsys, crew, "wes")
    assert "[load.skill_name]" in out


def test_the_agent_md_harness_is_checked_and_picks_the_adapter(crew, repo, capsys):
    set_agent(repo, "writer", harness="codex")
    code, out = dry(capsys, crew, "wes", "--json")
    assert code == 0 and json.loads(out)["value"]["command"][:2] == ["codex", "-c"]
    code, out = dry(capsys, crew, "wes", "--harness", "claude", "--json")
    assert json.loads(out)["value"]["command"][0] == "claude"
    set_agent(repo, "writer", harness="vim")
    writer = find(repo / "brains" / "writer")
    assert "record.bad_value" in [f.code for f in checks.blocking(checks.run(writer))]


def test_arguments_after_the_separator_go_to_the_harness(crew, capsys):
    code, out = run(capsys, "load", "rey", "--dry-run", "--no-fetch", "--json", "--project", str(crew.root), "--", "--model", "opus", "--dry-run")
    assert code == 0 and json.loads(out)["value"]["command"][-3:] == ["--model", "opus", "--dry-run"]


def test_use_saves_the_path_and_team_lists_from_any_folder(crew, repo, capsys, monkeypatch, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    monkeypatch.chdir(elsewhere)
    code, out = run(capsys, "team")
    assert code == 2 and "[team.not_saved]" in out
    code, out = run(capsys, "use", str(repo))
    assert code == 0 and "team acme-support" in out
    code, out = run(capsys, "use")
    assert code == 0 and str(repo.resolve()) in out
    code, out = run(capsys, "team")
    assert code == 0 and "Tara   triage     Sorts support tickets by urgency" in out
    code, out = run(capsys, "team", "--json")
    data = json.loads(out)
    assert [a["display_name"] for a in data["value"]["agents"]] == ["Rey", "Tara", "Wes"]
    assert data["value"]["from"].startswith("the saved path")


def test_the_current_folder_wins_over_the_saved_path(crew, repo, capsys, monkeypatch, tmp_path_factory):
    other = tmp_path_factory.mktemp("other")
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    scaffold.init_team(other / "brains" / "other-team", "other-team")
    run(capsys, "use", str(other))
    monkeypatch.chdir(repo / "brains" / "writer")
    code, out = run(capsys, "team", "--json")
    assert json.loads(out)["value"]["team"] == "acme-support"
    code, out = run(capsys, "team", "--project", str(other), "--json")
    assert json.loads(out)["value"]["team"] == "other-team"


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


@pytest.fixture
def behind(crew, repo, tmp_path_factory):
    # A clone that is 1 commit behind its upstream.
    for args in (("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "team")):
        git(repo, *args)
    remote = tmp_path_factory.mktemp("remote") / "acme.git"
    git(repo, "clone", "-q", "--bare", str(repo), str(remote))
    clone = tmp_path_factory.mktemp("clone") / "acme"
    git(repo, "clone", "-q", str(remote), str(clone))
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "later")
    git(repo, "push", "-q", str(remote), "HEAD:" + subprocess.run(["git", "-C", str(clone), "branch", "--show-current"], capture_output=True, text=True).stdout.strip())
    return clone


def test_a_checkout_behind_its_upstream_asks_before_it_starts(behind, capsys, monkeypatch):
    project = str(behind / "brains" / "acme-support")
    code, out = run(capsys, "load", "tara", "--checkout", "--dry-run", "--project", project)
    assert code == 0 and "1 commit behind" in out and "[load.behind]" in out
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    code, out = run(capsys, "load", "tara", "--checkout", "--project", project)
    assert code == 3 and "nothing started" in out
    started = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda question: "y")
    monkeypatch.setattr("agent_brain.cli.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("agent_brain.cli.os.execvp", lambda file, argv: started.append(argv))
    run(capsys, "load", "tara", "--checkout", "--project", project)
    assert started and started[0][0] == "claude"
    assert started[0][2] == str((behind / "brains" / "triage").resolve())


def test_grokbot_is_a_valid_agent_md_harness_with_no_load_adapter(crew, repo, capsys):
    set_agent(repo, "writer", harness="grokbot")
    writer = find(repo / "brains" / "writer")
    assert checks.blocking(checks.run(writer)) == []
    code, out = dry(capsys, crew, "wes")
    assert code == 2 and "[load.no_adapter]" in out and "Fix: Pass --harness claude or --harness codex." in out
    code, out = dry(capsys, crew, "wes", "--harness", "codex", "--json")
    assert code == 0 and json.loads(out)["value"]["command"][0] == "codex"


@pytest.fixture
def library(tmp_path_factory, monkeypatch):
    # A skill source in its own repository, pinned by commit; the cache is the test's own.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))
    source = tmp_path_factory.mktemp("library")
    git(source, "init", "-q")
    for sid, words in (("alpha", "Plans alpha work. Use when alpha comes up."), ("beta", "Reviews beta work.")):
        folder = source / "library-skills" / sid
        (folder / "references").mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {sid}\ndescription: {words}\n---\nRead references/one.md.\n")
        (folder / "references" / "one.md").write_text(f"{sid} reference\n")
    git(source, "add", ".")
    git(source, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "skills")
    return source, subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def git_source(source, commit, path="library-skills"):
    return {"lib": {"git": str(source), "commit": commit, "path": path}}


def test_a_git_skill_loads_in_claude_code_as_a_plugin_with_only_the_named_skills(crew, repo, capsys, library):
    source, commit = library
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha"], skill_sources=git_source(source, commit))
    assert checks.blocking(checks.run(find(crew.root))) == []
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["findings"] == []
    built = data["value"]["command"]
    dirs = [Path(built[i + 1]) for i, arg in enumerate(built) if arg == "--plugin-dir"]
    plug = next(d for d in dirs if (d / ".claude-plugin" / "plugin.json").is_file() and json.loads((d / ".claude-plugin" / "plugin.json").read_text())["name"] == "lib")
    assert sorted(p.name for p in (plug / "skills").iterdir()) == ["alpha"]
    assert (plug / "skills" / "alpha" / "references" / "one.md").read_text() == "alpha reference\n"
    assert "Your skills from lib: alpha." in data["value"]["instruction"]
    [skill] = data["value"]["skills"]
    assert skill["commit"] == commit and Path(skill["folder"]).name == "alpha"
    # The cache is read-only: an agent cannot change the pinned skill it reads.
    with pytest.raises(PermissionError):
        (Path(skill["folder"]) / "SKILL.md").write_text("changed")


def test_a_git_skill_loads_in_codex_through_the_instruction_with_its_path(crew, repo, capsys, library):
    source, commit = library
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha", "lib:beta"], skill_sources=git_source(source, commit), harness="codex")
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["findings"] == []
    lines = data["value"]["instruction"].splitlines()
    start = lines.index("Your skills from lib. When a task fits one, read its SKILL.md first and follow it:")
    alpha, beta = lines[start + 1:start + 3]
    assert alpha.startswith("- alpha: Plans alpha work. Use when alpha comes up. (") and alpha.endswith("/alpha/SKILL.md)")
    assert Path(alpha.rsplit("(", 1)[1][:-1]).is_file()
    assert beta.startswith("- beta: Reviews beta work. (")
    assert "--plugin-dir" not in data["value"]["command"]


def test_the_commit_holds_when_the_source_moves_on(crew, repo, capsys, library):
    source, commit = library
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha"], skill_sources=git_source(source, commit))
    (source / "library-skills" / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: Newer.\n---\nNewer.\n")
    git(source, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "newer")
    _, out = dry(capsys, crew, "wes", "--json", "--harness", "codex")
    assert "- alpha: Plans alpha work." in json.loads(out)["value"]["instruction"]


def test_each_agent_declares_its_own_sources(crew, repo, capsys, library):
    source, commit = library
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha"], skill_sources=git_source(source, commit))
    set_agent(repo, "triage", skills=["acme-support", "lib:alpha"])
    blocking = checks.blocking(checks.run(find(crew.root)))
    assert [(f.code, f.file.split("/")[1]) for f in blocking] == [("load.skill_source_unknown", "triage")]


def test_a_git_skill_missing_at_its_commit_warns_and_the_rest_load(crew, repo, capsys, library):
    source, commit = library
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha", "lib:gone"], skill_sources=git_source(source, commit))
    assert checks.blocking(checks.run(find(crew.root))) == []
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["outcome"] == "ok"
    [finding] = data["findings"]
    assert finding["code"] == "load.skill_missing" and finding["level"] == "warn" and "lib:gone" in finding["message"] and "starts without it" in finding["message"]
    assert [s["id"] for s in data["value"]["skills"]] == ["alpha"]


def test_a_git_source_that_cannot_be_fetched_warns_and_the_session_starts(crew, repo, capsys, library, tmp_path):
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha", "lib:beta"], skill_sources=git_source(tmp_path / "no-such-repo", "ab" * 20))
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and [f["code"] for f in data["findings"]] == ["load.skill_fetch_failed"]
    assert "starts without lib:alpha, lib:beta" in data["findings"][0]["message"]
    assert data["value"]["skills"] == [] and "acme-support" in data["value"]["instruction"]


def test_an_unknown_label_and_a_bad_source_block_check_and_stop_the_load(crew, repo, capsys, library):
    source, _ = library
    set_agent(repo, "writer", skills=["acme-support", "nowhere:alpha"])
    assert [f.code for f in checks.blocking(checks.run(find(crew.root)))] == ["load.skill_source_unknown"]
    code, out = dry(capsys, crew, "wes", "--json")
    assert code == 2 and [f["code"] for f in json.loads(out)["findings"]] == ["load.skill_source_unknown"]
    for bad in ({"lib": {"git": str(source), "commit": "main"}}, {"lib": {"mcp": "shelf", "git": str(source)}}, {"lib": {"url": "https://x"}}, ["lib"]):
        set_agent(repo, "writer", skills=["acme-support", "lib:alpha"], skill_sources=bad)
        assert [f.code for f in checks.blocking(checks.run(find(crew.root)))] == ["load.bad_skill_source"], bad


def test_a_skill_sources_list_in_brain_yaml_is_not_read_and_warns(crew, repo, library):
    source, commit = library
    set_team_config(crew, f"skill_sources:\n  lib:\n    repo: {source}\n    commit: '{commit}'\n")
    set_agent(repo, "writer", skills=["acme-support", "lib:alpha"])
    findings = checks.run(find(crew.root))
    assert "brain.skill_sources_moved" in [f.code for f in findings if f.level == "warn"]
    assert [f.code for f in checks.blocking(findings)] == ["load.skill_source_unknown"]


ELEVENLABS = 'url = "https://api.elevenlabs.io/v1/mcp-creative"'


@pytest.fixture
def machine(monkeypatch, tmp_path_factory):
    # The MCP definitions sit next to the test's settings file; the global harness configs are the test's own.
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    from agent_brain import mcp

    def define(text: str) -> Path:
        mcp.path().parent.mkdir(parents=True, exist_ok=True)
        mcp.path().write_text(text)
        return mcp.path()

    return define


def test_codex_gets_only_the_listed_servers_for_one_session(crew, repo, capsys, machine):
    machine(f"[elevenlabs]\n{ELEVENLABS}\nenabled_tools = [\"text_to_speech\"]\nstartup_timeout_sec = 60\n\n[search]\ncommand = \"/opt/search-mcp\"\nargs = [\"--quiet\"]\n")
    set_agent(repo, "writer", harness="codex", mcp=["elevenlabs"])
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["findings"] == [] and data["value"]["mcp"] == ["elevenlabs"]
    assert data["value"]["command"][1:3] == ["-c", 'mcp_servers.elevenlabs={url = "https://api.elevenlabs.io/v1/mcp-creative", enabled_tools = ["text_to_speech"], startup_timeout_sec = 60}']
    code, out = dry(capsys, crew, "rey", "--harness", "codex", "--json")
    data = json.loads(out)
    assert data["value"]["mcp"] == [] and not any("mcp_servers" in arg for arg in data["value"]["command"])


def test_claude_code_gets_the_listed_servers_as_mcp_config(crew, repo, capsys, machine):
    machine(f"[elevenlabs]\n{ELEVENLABS}\n\n[search]\ncommand = \"/opt/search-mcp\"\nargs = [\"--quiet\"]\n")
    set_agent(repo, "writer", mcp=["elevenlabs", "search"])
    code, out = dry(capsys, crew, "wes", "--json")
    built = json.loads(out)["value"]["command"]
    config = json.loads(built[built.index("--mcp-config") + 1])
    assert config == {"mcpServers": {"elevenlabs": {"type": "http", "url": "https://api.elevenlabs.io/v1/mcp-creative"}, "search": {"type": "stdio", "command": "/opt/search-mcp", "args": ["--quiet"]}}}
    assert "--strict-mcp-config" not in built
    code, out = dry(capsys, crew, "rey", "--json")
    assert "--mcp-config" not in json.loads(out)["value"]["command"]


def test_a_server_with_no_definition_or_key_warns_and_the_session_still_starts(crew, repo, capsys, machine, monkeypatch):
    set_agent(repo, "writer", harness="codex", mcp=["elevenlabs"])
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and [f["code"] for f in data["findings"]] == ["load.mcp_missing"] and data["value"]["mcp"] == []
    monkeypatch.delenv("BRAIN_TEST_KEY", raising=False)
    machine(f'[elevenlabs]\ncommand = "/opt/el.sh"\nneeds = ["$BRAIN_TEST_KEY", "~/no-such-key"]\n')
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and [f["code"] for f in data["findings"]] == ["load.mcp_needs"] and data["value"]["mcp"] == []
    assert "$BRAIN_TEST_KEY, ~/no-such-key" in data["findings"][0]["message"]


def test_check_blocks_a_bad_id_and_an_unknown_one_only_where_definitions_exist(crew, repo, machine):
    set_agent(repo, "writer", mcp=["elevenlabs", "uvx elevenlabs-mcp"])
    codes = [f.code for f in checks.blocking(checks.run(find(crew.root)))]
    assert codes == ["load.bad_mcp"]
    set_agent(repo, "writer", mcp=["elevenlabs"])
    assert checks.blocking(checks.run(find(crew.root))) == []
    machine('[search]\ncommand = "/opt/search-mcp"\n')
    assert [f.code for f in checks.blocking(checks.run(find(crew.root)))] == ["load.mcp_unknown"]


def test_a_bad_definition_warns_and_no_session_gets_it(crew, repo, capsys, machine):
    machine(f'[elevenlabs]\n{ELEVENLABS}\nenv = {{ELEVENLABS_API_KEY = "x"}}\n')
    set_agent(repo, "writer", harness="codex", mcp=["elevenlabs"])
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["value"]["mcp"] == [] and "mcp.bad_definition" in [f["code"] for f in data["findings"]]
    assert '"x"' not in out


def test_a_server_in_the_global_codex_config_warns_for_an_agent_that_does_not_list_it(crew, repo, capsys, machine, tmp_path_factory):
    machine(f"[elevenlabs]\n{ELEVENLABS}\n")
    import os
    codex_home = Path(os.environ["CODEX_HOME"])
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(f"[mcp_servers.elevenlabs]\n{ELEVENLABS}\n")
    set_agent(repo, "writer", harness="codex", mcp=["elevenlabs"])
    code, out = dry(capsys, crew, "rey", "--harness", "codex", "--json")
    assert [f["code"] for f in json.loads(out)["findings"]] == ["load.mcp_global"]
    code, out = dry(capsys, crew, "wes", "--json")
    assert json.loads(out)["findings"] == []
    assert (codex_home / "config.toml").read_text() == f"[mcp_servers.elevenlabs]\n{ELEVENLABS}\n"


SHELF = {"shelf": {"mcp": "shelf"}}


def test_an_mcp_skill_loads_from_its_connected_server_and_nothing_is_fetched(crew, repo, capsys, machine, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(repo / "no-cache"))
    import os
    codex_home = Path(os.environ["CODEX_HOME"])
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text('[mcp_servers.shelf]\nurl = "https://shelf.example/mcp"\n')
    set_agent(repo, "writer", harness="codex", skills=["acme-support", "shelf:alpha", "shelf:beta"], skill_sources=SHELF)
    assert checks.blocking(checks.run(find(crew.root))) == []
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and data["findings"] == []
    assert "Your skills from the MCP server shelf: alpha, beta. When a task fits one, read its SKILL.md from that server first and follow it." in data["value"]["instruction"]
    assert data["value"]["skills"] == [{"source": "shelf", "id": "alpha", "mcp": "shelf"}, {"source": "shelf", "id": "beta", "mcp": "shelf"}]
    assert not (repo / "no-cache").exists()


def test_an_mcp_skill_warns_when_its_server_is_not_connected(crew, repo, capsys, machine):
    set_agent(repo, "writer", skills=["acme-support", "shelf:alpha"], skill_sources=SHELF)
    code, out = dry(capsys, crew, "wes", "--json")
    data = json.loads(out)
    assert code == 0 and [f["code"] for f in data["findings"]] == ["load.skill_server_not_connected"]
    assert "shelf:alpha" in data["findings"][0]["message"]


def test_an_mcp_server_the_agent_turns_on_serves_its_skills(crew, repo, capsys, machine):
    machine('[shelf]\nurl = "https://shelf.example/mcp"\n')
    set_agent(repo, "writer", skills=["acme-support", "shelf:alpha"], skill_sources=SHELF, mcp=["shelf"])
    code, out = dry(capsys, crew, "wes", "--json")
    assert code == 0 and json.loads(out)["findings"] == []


def test_a_label_may_hold_a_slash(crew, repo, capsys, library):
    source, commit = library
    set_agent(repo, "writer", skills=["acme-support", "vendor/lib:alpha"], skill_sources={"vendor/lib": {"git": str(source), "commit": commit, "path": "library-skills"}})
    assert checks.blocking(checks.run(find(crew.root))) == []
    code, out = dry(capsys, crew, "wes", "--json")
    assert code == 0 and [s["id"] for s in json.loads(out)["value"]["skills"]] == ["alpha"]
