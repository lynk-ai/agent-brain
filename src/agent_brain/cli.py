import argparse
import datetime as dt
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__, adapters, checks, harness, hooks, index, mcp, plugin, scaffold, settings, snapshot, team
from . import load as loading
from . import skills as outside_skills
from .brain import find, find_all, require_writable
from .output import BLOCK, WARN, BrainError, Finding, Result, render_json, render_text
from .records import KINDS, LANES_REF, load

DESCRIPTION = "Keep an agent's brain, or a team's brain, a skill in git, whole: feedback, rules, procedures, policies and topics, linked and checked."


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    # argparse would read the harness's own flags after -- as brain's, so they are split off first.
    if "--" in argv and "load" in argv[: argv.index("--")]:
        argv, extra = argv[: argv.index("--")], argv[argv.index("--") + 1 :]
    args = parser.parse_args(argv)
    args.harness_args = extra
    if not getattr(args, "handler", None):
        parser.print_help()
        return 0
    args.json = bool(getattr(args, "json", False) or args.top_json)
    try:
        args.project = merge_project(getattr(args, "project", None), args.top_project)
        result = args.handler(args)
    except BrainError as exc:
        result = Result(args.command, exc.outcome, exc.finding.message, [exc.finding], next=exc.next)
    except KeyboardInterrupt:
        return 130
    if result is None:
        return 0
    print(render_json(result) if args.json else render_text(result))
    return result.exit_code


def merge_project(after: Path | None, before: Path | None) -> Path | None:
    # A subparser rebuilds its namespace, so the options given before the command arrive under their own names.
    if after and before and after.resolve() != before.resolve():
        raise BrainError(Finding("cli.two_projects", "--project", f"--project is given twice: {before} and {after}.", "Pass --project once."), outcome="error")
    return after or before


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", type=Path, default=argparse.SUPPRESS, help="the brain's folder, its installed skill folder, or a folder inside it")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print one JSON object")

    parser = argparse.ArgumentParser(prog="brain", description=DESCRIPTION)
    parser.add_argument("--project", dest="top_project", type=Path, help="the brain's folder, its installed skill folder, or a folder inside it")
    parser.add_argument("--json", dest="top_json", action="store_true", help="print one JSON object")
    sub = parser.add_subparsers(title="commands", metavar="<command>")

    def command(name, handler, help_text, **kwargs):
        p = sub.add_parser(name, help=help_text, description=help_text, parents=[common], **kwargs)
        p.set_defaults(handler=handler, command=name)
        return p

    p = command("init", cmd_init, "Create a brain: brain.yaml, the skill folder, agent.md and the seeded procedures. With --team, create a team brain.")
    p.add_argument("name", help="the agent's or the team's name: lowercase words joined by hyphens")
    p.add_argument("--path", type=Path, help="the folder to create; default ./<name>")
    p.add_argument("--no-git", action="store_true", help="do not run git init or install the pre-commit hook")
    p.add_argument("--no-seed", action="store_true", help="seed no procedures, topic or routine; the brain then needs its own take-feedback")
    p.add_argument("--display-name", default="", help="what the agent is called, such as Mila; default the brain's name")
    p.add_argument("--team", action="store_true", help="create a team brain: the roster, lanes, policies and routines of a team of agent brains")

    p = command("feedback", None, "Add, decide and list feedback.")
    fsub = p.add_subparsers(title="feedback commands", metavar="<action>")
    fp = fsub.add_parser("add", help="Write a feedback record, undecided, in the same turn.", parents=[common])
    fp.set_defaults(handler=cmd_feedback_add, command="feedback add")
    fp.add_argument("--name", default="", help="the feedback in one sentence; in a team brain, default the agent's record's")
    fp.add_argument("--from", dest="source_role", default="", help="the person who gave it, by name or role; in a team brain, default the agent's record's")
    fp.add_argument("--kind", default="", choices=("", *KINDS["feedback"].fields["kind"].choices), help="in a team brain, default the agent's record's")
    fp.add_argument("--source", default="", help="where it was said; in a team brain, default the agent's record's")
    fp.add_argument("--intake-of", default="", metavar="brain:<agent>/<feedback-id>", help="in a team brain, required: the agent's feedback record that points to the team")
    fp.add_argument("--did", default="", help="what the agent had done; required for a correction or an incident")
    fp.add_argument("--text", help="the words as said; read from stdin when omitted")
    fp.add_argument("--context", default="", help="the draft, the ticket, or other context")
    fp.add_argument("--date", type=dt.date.fromisoformat, help="YYYY-MM-DD; default today")
    fp.add_argument("--id", default="", help="the file name without .md; default <date>-<words of the name>")
    fp = fsub.add_parser("set", help="Set a disposition other than kept, with its reason.", parents=[common])
    fp.set_defaults(handler=cmd_feedback_set, command="feedback set")
    fp.add_argument("id")
    fp.add_argument("disposition", choices=("pending", "one-off", "elsewhere", "declined"))
    fp.add_argument("--reason", default="")
    fp.add_argument("--to", action="append", default=[], metavar="KIND:NAME", help="for elsewhere: where the lesson lives, as brain:, plugin:, book: or doc:<path>; repeat for more")
    fp = fsub.add_parser("list", help="List feedback.", parents=[common])
    fp.set_defaults(handler=cmd_feedback_list, command="feedback list")
    fp.add_argument("--pending", action="store_true", help="only feedback that is new or pending")

    p = command("new", cmd_new, "Write a record skeleton: a rule, procedure or policy starts proposed, a routine active, and a topic has no status. In a team brain: a policy, routine or topic.")
    p.add_argument("kind", choices=("rule", "procedure", "topic", "routine", "policy"))
    p.add_argument("id", help="the file name without .md: lowercase words joined by hyphens")
    for flag in ("name", "description", "scope", "trigger", "outputs", "procedure", "receiver", "owner"):
        p.add_argument(f"--{flag}")
    p.add_argument("--topic", action="append", default=[], help="a topic id; repeat for more")
    p.add_argument("--rule", action="append", default=[], help="a rule id a procedure follows; repeat for more")
    p.add_argument("--feedback", action="append", default=[], help="a feedback id to link both ways; repeat for more")
    p.add_argument("--body-file", type=Path, help="the record's body (its ## sections), or - for stdin")

    p = command("set-status", cmd_set_status, "Set a record's status, write the reason, and rewrite the index.")
    p.add_argument("ref", help="rules/<id>, procedures/<id> or routines/<id>; in a team brain policies/<id> or routines/<id>")
    p.add_argument("status", choices=("proposed", "active", "paused", "retired"), help="a rule, procedure or policy is proposed, active or retired; an agent brain's routine is active or paused; a team routine is active, paused or retired")
    p.add_argument("--reason", default="", help="required for retired; added to a rule's or policy's Why, or a record's Context")

    p = command("link", cmd_link, "Link a feedback to the record it became, both ways, and mark it kept.")
    p.add_argument("feedback")
    p.add_argument("target", help="rules/<id>, procedures/<id> or agent; in a team brain policies/<id>, routines/<id> or lanes")
    p = command("unlink", cmd_unlink, "Remove a link both ways. Feedback with no link left goes back to new.")
    p.add_argument("feedback")
    p.add_argument("target")

    p = command("index", cmd_index, "Rewrite SKILL.md from agent.md and the active rules and procedures. Only its front matter is written by hand.")
    p.add_argument("--replace", action="store_true", help="also replace hand-written text outside the front matter; move it into agent.md, a rule, a procedure or the lanes first")
    p = command("check", cmd_check, "Run every check. Exit 3 on any block finding.")
    p.add_argument("--all", action="store_true", help="check every brain under --project, or under this folder")
    p.add_argument("--staged", action="store_true", help="check what git has staged in the repository, not the working tree")
    p = command("trace", cmd_trace, "Show a record, the feedback behind it, and what links to it.")
    p.add_argument("ref", help="rules/<id>, procedures/<id>, feedback/<id>, or a bare id")
    command("status", cmd_status, "Counts, pending feedback and proposed records: what the dream starts from.")
    p = command("install", cmd_install, "Install the skill in a harness: a link to this checkout, or a copy.")
    p.add_argument("--harness", choices=tuple(harness.NAMES), help="the harness to install in; default the one running this command")
    p.add_argument("--user", action="store_true", help="install in the harness's skills folder for the user, not for this project")
    p.add_argument("--to", type=Path, help="install in this skills folder")
    p.add_argument("--copy", action="store_true", help="copy the skill, for a harness that cannot follow a link; feedback then goes to a clone")
    command("plugin", cmd_plugin, "Write the brain's plugin.json and its line in the repository's marketplace.")

    p = command("hooks", None, "Install the checks into git and the harness.")
    hsub = p.add_subparsers(title="hooks commands", metavar="<action>")
    hp = hsub.add_parser("install", help="Install the pre-commit hook, and the Stop hook (and SessionStart for Claude Code and Codex) of the harness running this command or each --harness.", parents=[common])
    hp.set_defaults(handler=cmd_hooks_install, command="hooks install")
    hp.add_argument("--repo", type=Path, help="the git repository's top folder; default the brain's repository")
    hp.add_argument("--harness", action="append", choices=tuple(harness.NAMES), default=[], help="a harness to install hooks for; repeat for more; default the one running this command")
    hp.add_argument("--dir", type=Path, help="the project folder where the agent's sessions start; default this repository")
    hp.add_argument("--claude", type=Path, help="the project folder where the agent's Claude Code sessions start")
    hp.add_argument("--codex", type=Path, help="the project folder where the agent's Codex sessions start")
    hp.add_argument("--cursor", type=Path, help="the project folder where the agent's Cursor sessions start")
    hp.add_argument("--no-git", action="store_true", help="skip the pre-commit hook")

    p = command("hook", None, "Run by an installed hook. Not for direct use.")
    hsub = p.add_subparsers(title="hook events", metavar="<event>")
    for event, handler in (("stop", cmd_hook_stop), ("start", cmd_hook_start)):
        hp = hsub.add_parser(event, parents=[common])
        hp.set_defaults(handler=handler, command=f"hook {event}")
        hp.add_argument("--host", choices=tuple(hooks.HOSTS), default="claude")

    p = command("team", cmd_team_list, "List the team: each agent's display name, brain name and job, read live from the team brain. Its actions join an agent brain to the team, take it out, or save the team's path.")
    tsub = p.add_subparsers(title="team commands", metavar="<action>")
    tp = tsub.add_parser("add", help="Add an agent brain to the roster, and move its lane and routines into the team brain.", parents=[common])
    tp.set_defaults(handler=cmd_team_add, command="team add")
    tp.add_argument("path", type=Path, help="the agent brain's folder, in the team brain's repository")
    tp = tsub.add_parser("remove", help="Take an agent off the roster: its lane rows go back to its agent.md, and each routine it owns goes where --routine says.", parents=[common])
    tp.set_defaults(handler=cmd_team_remove, command="team remove")
    tp.add_argument("agent", help="the agent's name on the roster")
    tp.add_argument("--routine", action="append", default=[], metavar="ID=CHOICE", help="for each routine the agent owns: <id>=back, <id>=retire or <id>=<another agent>; repeat for more")

    p = command("use", cmd_use, "Save the folder brain load and brain team read from: a team brain, the repository that holds it, or one agent brain with no team. With no path, print the saved one.")
    p.add_argument("path", type=Path, nargs="?", help="a team brain's folder, the repository that holds it, or an agent brain's folder")

    p = command("load", cmd_load, "Start a coding agent session as one agent on the team, for that session only. Arguments after -- go to the harness.")
    p.add_argument("who", nargs="?", help="the agent's display name, brain name, or a word of its job; leave it out for one agent brain with no team")
    p.add_argument("--harness", choices=adapters.ADAPTERS, help="default the agent.md harness, or claude")
    p.add_argument("--dry-run", action="store_true", help="print the command and start nothing")
    p.add_argument("--no-fetch", action="store_true", help="do not fetch the team's repository; load the default branch as last fetched")
    p.add_argument("--checkout", action="store_true", help="load the team's working folder as it is, to test a branch, not a snapshot of the default branch")

    command("version", cmd_version, "Print the version.")
    return parser


def cmd_init(args) -> Result:
    folder = (args.path or Path.cwd() / args.name).resolve()
    if args.team:
        if args.no_seed or args.display_name:
            raise BrainError(Finding("init.team_options", "--team", "A team brain seeds no procedures and has no display name.", "Leave out --no-seed and --display-name."), outcome="error")
        brain = scaffold.init_team(folder, args.name, git=not args.no_git)
    else:
        brain = scaffold.init(folder, args.name, git=not args.no_git, seed=not args.no_seed, display_name=args.display_name)
    lines = [f"  created {folder}", f"  the skill: {brain.skill_dir}"]
    repo = scaffold.git_root(folder)
    domains = {str(b.config.get("domain")) for b in team.brains_in(repo) if b.is_team and b.config.get("domain")} if repo else set()
    lines += [f"  note: this repository's team uses the domain {d}; an agent brain on it is named {d}-<role>-brain." for d in sorted(domains) if not args.team and not args.name.startswith(f"{d}-")]
    if not args.no_git:
        repo = scaffold.git_root(folder)
        if repo:
            try:
                lines.append(f"  pre-commit hook: {hooks.install_git(repo)}")
            except BrainError as exc:
                lines.append(f"  pre-commit hook not installed: {exc.finding.message} {exc.finding.fix}")
    findings = checks.run(brain)
    lines.append(f"  {len(checks.blocking(findings))} TODO: placeholders and other block findings to fill in; run brain check.")
    return Result(
        "init", "ok", f"Team brain {args.name} created." if args.team else f"Brain {args.name} created.", lines=lines, value={"root": str(brain.root), "skill": str(brain.skill_dir)},
        next=(f"brain check --project {folder}", "fill the SKILL.md description until it passes, then run brain team add <agent folder>" if args.team else "fill agent.md and the SKILL.md description until it passes"),
    )


def cmd_feedback_add(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    words = args.text if args.text is not None else ("" if brain.is_team and sys.stdin.isatty() else sys.stdin.read())
    if not brain.is_team:
        if args.intake_of:
            raise BrainError(Finding("feedback.intake_in_agent", "--intake-of", "--intake-of is only for a team brain.", "Leave out --intake-of."), outcome="error")
        missing = [flag for flag, value in (("--name", args.name), ("--from", args.source_role), ("--kind", args.kind), ("--source", args.source)) if not value]
        if missing:
            raise BrainError(Finding("feedback.missing", " ".join(missing), f"{', '.join(missing)} is required.", "Pass it."), outcome="error")
    record_kind, folder = ("policy", "policies") if brain.is_team else ("rule", "rules")
    why = "decide it, and link it to the policy, routine or lanes it changes" if brain.is_team else "decide it, as Take a piece of feedback says"
    record = scaffold.add_feedback(
        brain, name=args.name, words=words, source_role=args.source_role, kind=args.kind, source=args.source, did=args.did, context=args.context, date=args.date, rid=args.id, intake_of=args.intake_of,
    )
    return Result(
        "feedback add", "ok", f"Feedback {record.id} written. Decide it in this turn.", value={"id": record.id, "path": brain.rel(record.path)},
        next=(f"brain link {record.id} {folder}/<id>  or  brain new {record_kind} <id> --feedback {record.id}  or  brain feedback set {record.id} <disposition> --reason", why),
    )


def cmd_feedback_set(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    record = scaffold.set_disposition(brain, args.id, args.disposition, args.reason, args.to)
    return Result("feedback set", "ok", f"Feedback {record.id} is {args.disposition}.", value={"id": record.id}, next=("brain check", "confirm the brain is whole"))


def cmd_feedback_list(args) -> Result:
    brain = find(args.project)
    rows = []
    for fb in sorted(load(brain).by_folder["feedback"].values(), key=lambda r: r.id):
        disposition = fb.meta.get("disposition")
        if args.pending and disposition not in ("new", "pending"):
            continue
        rows.append({"id": fb.id, "disposition": disposition, "kind": fb.meta.get("kind"), "from": fb.meta.get("from"), "name": fb.meta.get("name"), "kept_in": fb.meta.get("kept_in") or []})
    lines = [f"  {r['id']}  {r['disposition']}  {r['kind']}  {r['from']}: {r['name']}" for r in rows]
    return Result("feedback list", "ok", f"{len(rows)} feedback.", lines=lines, value=rows)


def cmd_new(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    folder = {"rule": "rules", "procedure": "procedures", "topic": "topics", "routine": "routines", "policy": "policies"}[args.kind]
    values = {k: getattr(args, k) for k in ("name", "description", "scope", "trigger", "outputs", "procedure", "receiver", "owner")}
    body = None
    if args.body_file:
        body = sys.stdin.read() if str(args.body_file) == "-" else args.body_file.read_text()
    record = scaffold.new_record(brain, folder, args.id, values, feedback_ids=args.feedback, topics=args.topic, rules=args.rule, body=body)
    linked = f", linked to {', '.join(args.feedback)}" if args.feedback else ""
    return Result(
        "new", "ok", f"{record.ref} written{linked}.", value={"ref": record.ref, "path": brain.rel(record.path)},
        next=("brain check", f"replace each TODO: placeholder in {brain.rel(record.path)}"),
    )


def cmd_link(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    fb, target = scaffold.link(brain, args.feedback, args.target)
    active = target is not None and target.meta.get("status") == "active"
    return Result(
        "link", "ok", f"{fb.id} is kept in {args.target}.",
        next=("brain index" if active else "brain check", "the active record's index row may need its new words" if active else "confirm the brain is whole"),
    )


def cmd_set_status(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    record = scaffold.set_status(brain, args.ref, args.status, args.reason)
    return Result("set-status", "ok", f"{record.ref} is {args.status}; the index is rewritten.", next=("brain check", "confirm the brain is whole"))


def cmd_unlink(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    fb = scaffold.unlink(brain, args.feedback, args.target)
    return Result("unlink", "ok", f"{fb.id} no longer links {args.target}. It is {fb.meta['disposition']}.", next=("brain check", "confirm the brain is whole"))


def cmd_index(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    records = load(brain)
    if not brain.skill_file.is_file() or not index.write(brain, records, replace=args.replace):
        raise BrainError(Finding("skill.markers_missing", brain.rel(brain.skill_file), "SKILL.md has no index markers.", f"Add the lines {index.START} and {index.END}."))
    if brain.is_team:
        if records.lanes is None:
            team.write_lanes(brain, records, [])
        repo = team.repo_root(brain)
        index.write(brain, load(brain), repo, replace=args.replace)
        # Each member's SKILL.md copies its lanes from lanes.md, so a team index rewrites theirs too.
        names = team.reindex_members(brain, repo) if repo else []
        policies = sum(1 for r in records.by_folder["policies"].values() if r.meta.get("status") == "active")
        lines = [f"  agent SKILL.md rewritten: {', '.join(names)}"] if names else []
        return Result("index", "ok", f"SKILL.md index: {len(team.roster(brain, repo))} agents, {policies} policies.", lines=lines, next=("brain check --all", "confirm the team and its agents are whole"))
    lines = []
    if brain.team:
        # The team's roster copies this agent's job, so the team index changes with agent.md.
        repo = team.repo_root(brain)
        crew = team.find_team(repo, brain.team)
        if crew is not None and crew.skill_file.is_file():
            index.write(crew, load(crew), repo)
            lines.append(f"  team SKILL.md rewritten: {crew.name}")
    rules = sum(1 for r in records.by_folder["rules"].values() if r.meta.get("status") == "active")
    procedures = sum(1 for r in records.by_folder["procedures"].values() if r.meta.get("status") == "active")
    return Result("index", "ok", f"SKILL.md index: {rules} rules, {procedures} procedures.", lines=lines, next=("brain check", "confirm the brain is whole"))


def cmd_check(args) -> Result:
    if args.staged:
        start = (args.project or Path.cwd()).resolve()
        repo = scaffold.git_root(start)
        if repo is None:
            raise BrainError(Finding("check.no_git", str(start), "--staged needs a git repository.", "Run it inside the repository, or leave out --staged."), outcome="error")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "-C", str(repo), "checkout-index", "-a", f"--prefix={tmp}/"], check=True)
            return check_brains(find_all(Path(tmp)), Path(tmp).resolve(), many=True, repo=Path(tmp).resolve())
    if args.all:
        root = (args.project or Path.cwd()).resolve()
        return check_brains(find_all(root), root, many=True)
    return check_brains([find(args.project)], None, many=False)


def check_brains(brains, root: Path | None, many: bool, repo: Path | None = None) -> Result:
    if not brains:
        return Result("check", "ok", f"No brains under {root}.", value=[])
    findings: list[Finding] = []
    for brain in brains:
        prefix = f"{brain.root.relative_to(root)}/" if many and brain.root != root else ""
        findings += [Finding(f.code, prefix + f.file, f.message, f.fix, f.level) for f in checks.run(brain, repo=repo)]
    blocks = sum(1 for f in findings if f.level == BLOCK)
    warns = len(findings) - blocks
    names = ", ".join(b.name for b in brains)
    if blocks:
        return Result("check", "failed", f"{blocks} block and {warns} warn findings in {names}.", findings, next=("brain check", "after you apply each Fix"))
    return Result("check", "ok", f"{names}: every check passed, {warns} warnings.", findings)


def cmd_trace(args) -> Result:
    brain = find(args.project)
    records = load(brain)
    ref = args.ref.removesuffix(".md")
    record = records.get(ref) if "/" in ref or ref == LANES_REF else next((r for r in records.all() if r.id == ref), None)
    if record is None:
        names = "policies/<id>, routines/<id>, feedback/<id> or lanes" if brain.is_team else "rules/<id>, procedures/<id> or feedback/<id>"
        raise BrainError(Finding("record.not_found", args.ref, "No record has that id.", f"Name it as {names}."), outcome="error")
    shown = checks.ref_of(record)
    lines = [f"  {shown}: {record.meta.get('name', 'the team lanes')} ({record.meta.get('status') or record.meta.get('disposition', '')})"]
    if record.kind.folder == "feedback":
        lines.append(f"    {record.meta.get('date')}, {record.meta.get('from')}, {record.meta.get('kind')}: {first_line(record.sections.get('Feedback', ''))}")
        for target in checks.as_list(record.meta.get("kept_in")):
            other = records.get(target)
            lines.append(f"    kept in {target}: {other.meta.get('name') if other else '(missing)'}")
    else:
        for fid in checks.as_list(record.meta.get("feedback")):
            fb = records.get(f"feedback/{fid}")
            if fb is None:
                lines.append(f"    feedback {fid}: (missing)")
                continue
            lines.append(f"    from feedback {fid}: {fb.meta.get('date')}, {fb.meta.get('from')}: \"{first_line(fb.sections.get('Feedback', ''))}\"")
        users = [p for p in (records.by_folder.get("procedures") or {}).values() if record.id in checks.as_list(p.meta.get("rules"))]
        for p in users:
            lines.append(f"    used by {p.ref}: {p.meta.get('name')}")
        for t in checks.as_list(record.meta.get("topics")):
            topic = records.get(f"topics/{t}")
            lines.append(f"    topic {t}: {topic.meta.get('name') if topic else '(missing)'}")
    return Result("trace", "ok", f"{shown}.", lines=lines, value={"ref": shown, "meta": record.meta})


def first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= 160 else line[:157] + "..."


def cmd_status(args) -> Result:
    brain = find(args.project)
    records = load(brain)
    counts = {}
    for folder, by_id in records.by_folder.items():
        key = "disposition" if folder == "feedback" else "status"
        tally: dict[str, int] = {}
        for r in by_id.values():
            label = str(r.meta.get(key) or "total")
            tally[label] = tally.get(label, 0) + 1
        counts[folder] = tally
    pending = sorted(f.id for f in records.by_folder["feedback"].values() if f.meta.get("disposition") in ("new", "pending"))
    proposed = sorted(r.ref for r in records.all() if r.kind.folder in ("rules", "procedures", "policies") and r.meta.get("status") == "proposed")
    lines = [f"  folder: {brain.root}"]
    lines += [f"  {folder}: " + (", ".join(f"{n} {k}" for k, n in sorted(t.items())) or "none") for folder, t in counts.items()]
    lines += [f"  new or pending: feedback/{p}" for p in pending] + [f"  proposed: {p}" for p in proposed]
    value = {"root": str(brain.root), "counts": counts, "pending": pending, "proposed": proposed}
    return Result("status", "ok", f"Brain {brain.name}.", lines=lines, value=value)


def cmd_install(args) -> Result:
    brain = find(args.project)
    chosen = args.harness or (None if args.to else harness.detect())
    target, lines = plugin.install(brain, chosen, args.to, args.copy, user=args.user)
    kind = "a copy of" if args.copy else "a link to"
    if chosen:
        lines.insert(0, f"  harness: {harness.NAMES[chosen]}" + ("" if args.harness else " (the one running this command)"))
        rest = harness.others([chosen])
        lines.append("  other harnesses it supports: " + ", ".join(f"{harness.NAMES[h]} (brain install --harness {h})" for h in rest))
        lines.append("  Ask the person whether the brain should also run in any of them. Install there only on a yes.")
    return Result(
        "install", "ok", f"{target} is {kind} {brain.skill_dir}.", lines=lines,
        next=("start a fresh session and ask one question only the brain answers", "the answer must cite a rule or procedure by its title"),
    )


def cmd_plugin(args) -> Result:
    brain = find(args.project)
    require_writable(brain)
    lines = plugin.write(brain)
    return Result("plugin", "ok", f"Plugin {brain.name} written.", lines=lines, next=("brain check", "confirm the plugin matches the brain"))


def cmd_team_add(args) -> Result:
    crew = find(args.project)
    require_writable(crew)
    if not crew.is_team:
        raise BrainError(Finding("team.not_team", crew.rel(crew.root), f"{crew.name} is an agent brain.", "Run brain team add with --project set to the team brain."), outcome="error")
    lines = team.add(crew, args.path)
    return Result(
        "team add", "ok", f"{args.path} joined team {crew.name}.", lines=lines,
        next=("git add both brains and commit them in one commit", "the agent brain and the team brain change together"),
    )


def cmd_team_remove(args) -> Result:
    crew = find(args.project)
    require_writable(crew)
    if not crew.is_team:
        raise BrainError(Finding("team.not_team", crew.rel(crew.root), f"{crew.name} is an agent brain.", "Run brain team remove with --project set to the team brain."), outcome="error")
    choices = {}
    for pair in args.routine:
        rid, sep, choice = pair.partition("=")
        if not sep or not rid or not choice:
            raise BrainError(Finding("team.routine_choice", pair, "A routine choice is <id>=back, <id>=retire or <id>=<agent>.", "Pass --routine nightly-dream=back."), outcome="error")
        choices[rid] = choice
    lines = team.remove(crew, args.agent, choices)
    return Result(
        "team remove", "ok", f"{args.agent} left team {crew.name}.", lines=lines,
        next=("git add both brains and commit them in one commit", "the agent brain and the team brain change together"),
    )


def cmd_use(args) -> Result:
    if args.path is None:
        saved = settings.saved_team()
        if saved is None:
            return Result("use", "ok", "No path is saved.", value={"path": None, "file": str(settings.path())}, next=("brain use <path>", "save a team brain's or an agent brain's folder"))
        return Result("use", "ok", f"The saved path is {saved}.", value={"path": str(saved), "file": str(settings.path())})
    folder = args.path.expanduser().resolve()
    found, _ = loading.resolve_brain(folder)
    where = settings.save_team(folder)
    kind = f"team {found.name}" if found.is_team else f"agent brain {found.name}"
    return Result("use", "ok", f"Saved {folder}: {kind}.", lines=[f"  settings: {where}"], value={"path": str(folder), "brain": found.name, "team": found.is_team, "file": str(where)}, next=("brain team" if found.is_team else "brain load", "list who is on the team" if found.is_team else "start a session as this agent"))


def cmd_team_list(args) -> Result:
    crew, where = loading.resolve_team(args.project)
    members = loading.members_of(crew)
    value = {"team": crew.name, "root": str(crew.root), "from": where, "agents": [m.row() for m in members]}
    return Result("team", "ok", f"Team {crew.name}: {len(members)} agents, from {where}.", lines=loading.roster_lines(members), value=value, next=("brain load <who>", "start a session as one of them"))


def cmd_load(args) -> Result:
    crew, where = loading.resolve_brain(args.project)
    repo = team.repo_root(crew) or crew.root
    lines = [f"  {'team' if crew.is_team else 'agent brain, with no team'}: {crew.name} at {crew.root}, from {where}"]
    warnings: list[Finding] = []
    taken = None
    if args.checkout:
        lines.append("  brain: the working folder as it is (--checkout)")
        if not args.no_fetch:
            fresh = loading.freshness(repo)
            behind = fresh.behind
            commits = f"{behind} commit" + ("" if behind == 1 else "s")
            if fresh.fetch_error:
                warnings.append(Finding("load.not_fetched", str(repo), f"Could not fetch, so the team brain may be old: {fresh.fetch_error}", "Check the network, or pass --no-fetch.", WARN))
            if not fresh.upstream:
                lines.append("  the checkout has no upstream, so it is not compared")
            if behind and not args.dry_run:
                question = f"The team brain's checkout is {commits} behind its upstream. Go on anyway? [y/N] "
                if not sys.stdin.isatty() or input(question).strip().lower() not in ("y", "yes"):
                    finding = Finding("load.behind", str(repo), f"The checkout is {commits} behind its upstream.", f"Run git -C {repo} pull, then brain load {args.who or ''} --checkout again.")
                    return Result("load", "refused", f"The team brain is {commits} behind; nothing started.", [finding], lines=lines)
            elif behind:
                warnings.append(Finding("load.behind", str(repo), f"The checkout is {commits} behind its upstream.", f"Run git -C {repo} pull.", WARN))
    else:
        made = snapshot.prepare(repo, crew.name, fetch_first=not args.no_fetch)
        if made.fetch_error:
            warnings.append(Finding("load.not_fetched", str(repo), f"Could not fetch, so the brain is the default branch as last fetched: {made.fetch_error}", "Check the network, or pass --no-fetch.", WARN))
        if made.folder is None:
            warnings.append(Finding("load.no_snapshot", str(repo), "The team's repository has no remote default branch, so its working folder loads as it is.", "Add a remote and fetch it, or pass --checkout.", WARN))
            lines.append("  brain: the working folder as it is (no remote default branch)")
        else:
            rel = crew.root.resolve().relative_to(repo.resolve())
            found = snapshot.brain_in(made.folder, rel)
            if found is None:
                raise BrainError(Finding("load.not_in_snapshot", str(rel), f"The brain {rel} is not on {made.ref} at {made.commit[:12]}.", "Merge it to the default branch, or pass --checkout."), outcome="error")
            crew, repo = found, made.folder
            taken = {"ref": made.ref, "commit": made.commit, "folder": str(made.folder)}
            lines.append(f"  brain: {made.ref} at {made.commit[:12]}, from {made.folder}")
    if crew.is_team:
        members = loading.members_of(crew, repo)
        if not args.who:
            finding = Finding("load.no_agent", crew.name, "Name the agent to load.", "Pass its display name, its brain name or a word of its job.")
            return Result("load", "error", f"Name an agent on the team {crew.name}.", [finding], lines=loading.roster_lines(members))
    else:
        alone = loading.member_of(crew)
        members = [alone] if alone is not None else []
    hits = loading.match(members, args.who) if args.who else members
    if not hits:
        finding = Finding("load.not_on_team", args.who, f"{args.who} is not on the team.", "Name an agent by its display name, its brain name or a word of its job.")
        return Result("load", "error", f"{args.who} is not on the team {crew.name}." if crew.is_team else f"{args.who} is not {crew.name}.", [finding], lines=loading.roster_lines(members))
    if len(hits) > 1:
        finding = Finding("load.ambiguous", args.who, f"{len(hits)} agents match {args.who}.", "Name one by its display name or its brain name.")
        return Result("load", "error", f"{args.who} matches {len(hits)} agents.", [finding], lines=loading.roster_lines(hits))
    member = hits[0]
    if member.brain is None:
        raise BrainError(Finding("team.source_missing", member.name, f"{member.name}'s source is not an agent brain with an agent.md.", "Fix its folder in agents: in the team's brain.yaml."), outcome="error")
    lines.append(f"  agent: {member.display_name} ({member.name})")
    _, _, problems = team.team_settings(crew)
    checked = team.check_loads(crew, member.brain, member.meta, repo)
    warnings += [Finding(f.code, f.file, f.message, f.fix, WARN) for f in [*problems, *checked.findings]]
    lines += [f"  books from {source} are not checked: {crew.name}'s brain.yaml names no list for them" for source in checked.unchecked]
    chosen = args.harness or member.meta.get("harness") or loading.DEFAULT_HARNESS
    loads = team.loads_of(member.brain, member.meta)
    skills = checked.resolved
    where_md = str(member.brain.agent_file.resolve().relative_to(repo.resolve()))
    pinned, _ = outside_skills.sources_of(member.meta, where_md)
    found, served, missing = outside_skills.resolve(checked.outside or [], pinned, where_md)
    # A skill that did not arrive warns and the session starts; a file error in agent.md starts nothing.
    warnings += missing
    stops = [f for f in checked.findings if f.code in ("load.bad_skill", "load.bad_skill_source", "load.skill_source_unknown")]
    if stops:
        return Result("load", "error", f"{member.display_name}'s agent.md names skills it declares no valid source for, so nothing started.", [*(w for w in warnings if w.code not in {f.code for f in stops}), *stops], lines=lines)
    lines += [f"  skill: {s.source}:{s.id} at {pinned[s.source].commit[:12]}, from {s.folder}" for s in found]
    lines += [f"  skill: {s.source}:{s.id}, from the MCP server {s.server}" for s in served]
    as_plugins = chosen in adapters.PLUGIN_DIRS
    text = loading.instruction(member.display_name, [s.skill_file for s in skills], loads.books, found, listed=not as_plugins, served=served)
    plain = [s.folder for s in skills if s.plugin is None]
    plugin_dirs = [s.plugin for s in skills if s.plugin] + (outside_skills.plugins(found) if as_plugins else [])
    ids = [sid for sid in loads.mcp if isinstance(sid, str) and mcp.ID.fullmatch(sid)]
    known, problems = mcp.definitions()
    servers, absent = mcp.resolve(ids, known, where_md)
    warnings += [*problems, *absent, *mcp.leaks(chosen, ids, known, where_md), *mcp.skill_servers(chosen, served, servers, where_md)]
    lines += [f"  mcp server: {s.id}, for this session only" for s in servers]
    built = adapters.command(chosen, plugin_dirs, text, args.harness_args, loading.outside(plain, Path.cwd()), servers)
    lines += [f"  harness: {harness.KNOWN.get(chosen, chosen)}", "  command:", f"  {shlex.join(built)}"]
    value = {"agent": member.row(), "team": crew.name if crew.is_team else None, "snapshot": taken, "harness": chosen, "instruction": text, "command": built,
             "skills": [{"source": s.source, "id": s.id, "commit": pinned[s.source].commit, "folder": str(s.folder)} for s in found]
             + [{"source": s.source, "id": s.id, "mcp": s.server} for s in served],
             "mcp": [s.id for s in servers]}
    if args.dry_run:
        return Result("load", "ok", f"Dry run: {member.display_name} would start in {harness.KNOWN.get(chosen, chosen)}; nothing started.", warnings, lines=lines, value=value)
    if shutil.which(built[0]) is None:
        raise BrainError(Finding("load.no_harness", built[0], f"{built[0]} is not on the PATH.", f"Install {harness.KNOWN.get(chosen, chosen)}, or pass another --harness."), outcome="error")
    started = Result("load", "ok", f"Starting {member.display_name} in {harness.KNOWN.get(chosen, chosen)}.", warnings, lines=lines[:-2], value=value)
    print(render_json(started) if args.json else render_text(started), file=sys.stderr)
    os.execvp(built[0], built)


def cmd_hooks_install(args) -> Result:
    brain = find(args.project)
    lines = []
    if not args.no_git:
        repo = (args.repo or scaffold.git_root(brain.root) or brain.root).resolve()
        lines.append(f"  pre-commit: {hooks.install_git(repo)}")
    targets = {host: getattr(args, host) for host in hooks.HOSTS if getattr(args, host)}
    folder = (args.dir or plugin.git_root_or_cwd()).resolve()
    detected = None
    if not targets and not args.harness:
        detected = harness.detect()
        if detected:
            targets[detected] = folder
    for host in args.harness:
        targets.setdefault(host, folder)
    for host, where in targets.items():
        lines.append(f"  {harness.NAMES[host]} hooks: {hooks.install_host(host, where.resolve(), brain.root)}")
    if not lines:
        raise BrainError(Finding("hooks.nothing", "hooks install", "Nothing to install: this harness is not one brain knows.", f"Pass --harness {'|'.join(harness.NAMES)}, or leave out --no-git."), outcome="error")
    rest = harness.others(list(targets))
    if detected:
        lines.insert(0, f"  harness: {harness.NAMES[detected]} (the one running this command)")
    if rest:
        lines.append("  other harnesses it supports: " + ", ".join(f"{harness.NAMES[h]} (brain hooks install --harness {h})" for h in rest))
        lines.append("  Ask the person whether the brain should also run in any of them. Install there only on a yes.")
    return Result("hooks install", "ok", "Hooks installed.", lines=lines)


def cmd_hook_stop(args) -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        out = hooks.stop(payload, find_all(resolve_project(args)), host=args.host)
    except Exception as exc:  # A broken hook must not trap the agent in its turn.
        print(f"brain hook stop: {exc}", file=sys.stderr)
        return None
    if out:
        print(json.dumps(out))
    return None


def cmd_hook_start(args) -> None:
    try:
        text = hooks.start(find_all(resolve_project(args)))
    except Exception as exc:  # A broken hook must not block the session start.
        print(f"brain hook start: {exc}", file=sys.stderr)
        return None
    if text:
        print(text)
    return None


def resolve_project(args) -> Path:
    return (args.project or Path.cwd()).resolve()


def cmd_version(args) -> Result:
    return Result("version", "ok", f"brain {__version__}, Python {sys.version.split()[0]}.")
