"""singine commit feed - the plan as an Atom feed, to decide from.

    singine commit feed --plan DIR/plan.xml [--out FILE] [--site URL]

One entry per pull request candidate (a repository with work, whether its pull
request is open yet or not) and one per commit that is not on its base yet. Each
entry opens with the decision to make, followed by what to do next: the command
to run or the page to open for every choice. The facts behind it come after.

Written to the folder singine serves at /sources/, so SilkPage can follow it as
singine:/sources/commits.atom and make topics of its entries. Once it is there,
`plan`, `pr` and `merge` write it again. The feed names paths on this computer
and stays on it: the file is readable by you only.

An entry keeps its id for as long as the branch (or the commit) exists, and its
date changes only when what it says changes.
"""

from __future__ import annotations

import html
import os
import re
import shlex
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import commit_plan as c
from . import message

ATOM = "http://www.w3.org/2005/Atom"
FEED = message.home("singine") / "sources" / "commits.atom"
SITE = "http://localhost:4244/"            # where the Code to Commit page is served
REPO, KIND, VERDICT = (f"urn:singine:commit:feed#{x}" for x in ("repository", "kind", "verdict"))
SHOWN = 12                                 # files listed per entry
TRAILER = re.compile(r"(?im)^(co-authored-by|signed-off-by):.*$")


class Action(NamedTuple):
    label: str
    why: str = ""
    command: str = ""
    link: str = ""


class Decision(NamedTuple):
    title: str
    question: str
    actions: List[Action]


def many(n: int, thing: str, plural: str = "") -> str:
    return f"{n} {thing if n == 1 else plural or thing + 's'}"


# ── what to decide ───────────────────────────────────────────────────────────

class Candidate:
    """A repository of the plan, with what is true of it right now."""

    def __init__(self, e: ET.Element, pr: Optional[dict]):
        b = e.find(c.q("branch"))
        self.e, self.id, self.path, self.slug = e, e.get("id"), Path(e.get("path")), e.get("github") or ""
        self.branch, self.default = b.get("current") or "", b.get("default") or ""
        self.base, self.conflicts = b.get("base") or self.default, b.get("conflicts") == "yes"
        self.pr = pr or {}
        planned = e.find(c.q("pr"))
        self.checks = planned.attrib if planned is not None else {}
        self.commits = e.findall(f"{c.q('commits')}/{c.q('commit')}")
        self.files = e.findall(f"{c.q('files')}/{c.q('file')}")
        self.uncommitted = [f for f in self.files if f.get("committed") != "true"]
        self.findings = e.findall(f"{c.q('findings')}/{c.q('finding')}")
        self.blocking = [f for f in self.findings if f.get("severity") == "block"]
        self.requires = [d.get("repo") for d in e.findall(c.q("requires"))]
        keep = [x.text or "" for x in e.iter(c.q("pattern"))]
        self.kept = [f.get("path") for f in e.findall(f"{c.q('kept-out')}/{c.q('file')}")]
        self.changed = c.signature(self.path, keep) != e.get("signature")
        staged = c.git(self.path, "diff", "--cached", "--name-only", "-z", ok=(0, 128, 129)).split("\0")
        self.staged_by_mistake = [f for f in staged if f and c.kept_out(f, keep)]

    @property
    def open(self) -> bool:
        return self.pr.get("state") == "OPEN"

    @property
    def finished(self) -> bool:
        """Nothing left to decide: no work, or merged since the plan was made."""
        return self.e.get("verdict") == "nothing" or (
            self.pr.get("state") == "MERGED" and self.e.get("verdict") == "open" and not self.changed)

    @property
    def name(self) -> str:
        return f"{self.id} #{self.pr['number']}" if self.pr.get("number") and self.open else self.id

    def unpushed(self) -> int:
        upstream = c.git(self.path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", ok=(0, 128)).strip()
        if not upstream:
            return len(self.commits)
        return len(c.git(self.path, "rev-list", f"{upstream}..HEAD", ok=(0, 128)).split())


def git_command(r: Candidate, *args: str) -> str:
    return " ".join(["git", "-C", shlex.quote(str(r.path)), *args])


def decide(r: Candidate, all_: Dict[str, Candidate], plan_path: str, site: str) -> Decision:
    plan = shlex.quote(plan_path)
    page = Action("See the diffs and findings", link=f"{site}repo/{r.id}.html")
    on_github = Action("Read it on GitHub", link=f"{r.pr['url']}/files") if r.open and r.pr.get("url") else None
    looks = [a for a in (on_github, page) if a]
    again = "silkpage commit"
    first: List[Action] = []
    if r.staged_by_mistake:
        names = ", ".join(r.staged_by_mistake)
        first.append(Action(f"Unstage {names}", "You keep it off GitHub on purpose, but it is staged: the next commit would take it along.",
                            git_command(r, "restore", "--staged", "--", *map(shlex.quote, r.staged_by_mistake))))

    if r.changed:
        return Decision(f"{r.name}: look again", "It changed since the plan was made. Look again before deciding.",
                        first + [Action("Make the plan again", "The commands refuse until then.", again)] + looks)

    if r.blocking:
        where = ", ".join(OrderedDict.fromkeys(f.get("file") for f in r.blocking if f.get("file"))) or "the branch"
        return Decision(f"{r.name}: fix before pushing", f"Not ready: {many(len(r.blocking), 'finding')} would be refused, in {where}.",
                        first + [page, Action("Fix it, commit, then make the plan again",
                                              "A secret that was ever pushed must be revoked as well.", again)])

    if r.conflicts:
        return Decision(f"{r.name}: resolve conflicts", f"It conflicts with {r.base}. Bring {r.base} into the branch first.",
                        first + [Action(f"Merge {r.base} into {r.branch}", "Resolve the conflicts and commit, then make the plan again.",
                                        git_command(r, "merge", shlex.quote(f"origin/{r.base}")))] + looks)

    if r.uncommitted:
        n = many(len(r.uncommitted), "uncommitted file")
        add = git_command(r, "add", "-A", "--", ".", *(shlex.quote(f":!{p}") for p in r.kept))
        lines = [add, git_command(r, "commit"), again]
        if r.branch == r.default:
            step = next((s.get("command") for s in r.e.iter(c.q("step")) if s.get("kind") == "branch"), "")
            lines.insert(0, step or git_command(r, "switch", "-c", "feat/my-change"))
        commit = Action("Commit them all", "Git asks what the change is. The plan is then made again.", "\n".join(lines))
        aside = Action("Set them aside", "They come back with git stash pop.",
                       git_command(r, "stash", "push", "-u", "--", ".", *(shlex.quote(f":!{p}") for p in r.kept)))
        doubts = any(f.get("severity") == "review" for f in r.findings)
        look_first, looks_after = ([page], [a for a in looks if a is not page]) if doubts else ([], looks)
        if r.open and r.unpushed():            # merge would refuse: GitHub does not have every commit
            return Decision(f"{r.name}: commit {n}, then push?",
                            f"Pull request #{r.pr['number']} is open, but {many(r.unpushed(), 'commit')} on its branch "
                            f"{'is' if r.unpushed() == 1 else 'are'} not pushed. Pushing waits for {n}: commit them or set them aside.",
                            first + look_first + [commit, aside] + looks_after)
        if r.open:
            return Decision(f"{r.name}: add {n}, or merge without?",
                            f"Pull request #{r.pr['number']} is open, and its branch has {n}. Do they belong to it?",
                            first + look_first + [commit] + merge_actions(r, all_, plan, "Merge without them", site) + [aside] + looks_after)
        return Decision(f"{r.name}: commit {n}?", f"The branch {r.branch} has {n}. Finished?", first + look_first + [commit, aside] + looks_after)

    if r.branch == r.default:
        return Decision(f"{r.name}: start a branch", f"{many(len(r.commits), 'commit')} sit on {r.default}, the default branch. A pull request needs its own.",
                        first + [Action("Start a branch", "The commits come along. The plan is then made again.",
                                        next((s.get("command") for s in r.e.iter(c.q("step")) if s.get("kind") == "branch"), "")
                                        + "\n" + again), page])

    unpushed = r.unpushed()
    if r.open and not unpushed:
        failing, pending = int(r.checks.get("failing") or 0), int(r.checks.get("pending") or 0)
        waits = [x for x in r.requires if x in all_ and not all_[x].finished]
        if failing:
            return Decision(f"{r.name}: fix {many(failing, 'failing check')}", f"{many(failing, 'check')} fail on GitHub.",
                            first + [Action("See why", link=f"{r.pr['url']}/checks")] + looks)
        if waits:
            actions = merge_actions(r, all_, plan, "", site)
            return Decision(f"{r.name}: merge {' and '.join(all_[x].name for x in waits)} first",
                            f"It needs {' and '.join(waits)}, which is not merged yet.", first + actions + looks)
        state = ("Its checks were still running." if pending else "Its checks passed." if int(r.checks.get("checks") or 0)
                 else "It has no checks.")
        close = Action("Turn it down", "Closes the pull request; the branch stays.",
                       f"gh pr close {r.pr['number']} --repo {r.slug}")
        return Decision(f"{r.name}: merge into {r.base}?", f"It is pushed, and GitHub has its pull request. {state}",
                        first + merge_actions(r, all_, plan, f"Merge it into {r.base}", site) + looks + [close])

    if not r.slug:
        return Decision(f"{r.name}: no GitHub remote", "It is not on GitHub, so it can have no pull request.", first + [page])
    push = f"singine commit pr {shlex.quote(r.id)} --plan {plan} --yes"
    if r.open:
        return Decision(f"{r.name}: push {many(unpushed, 'new commit')}?", "They join the open pull request.",
                        first + [Action("Push them", command=push)] + looks)
    earlier = [x for x in r.requires if x in all_ and not all_[x].finished and not all_[x].open]
    if earlier:
        return Decision(f"{r.name}: open {' and '.join(earlier)} first", f"It needs {' and '.join(earlier)}, which has no pull request yet.",
                        first + [Action(f"Decide on {x} first", "It has its own entry in this feed.", link=f"{site}repo/{x}.html") for x in earlier] + [page])
    review = [f for f in r.findings if f.get("severity") == "review"]
    question = f"{many(len(r.commits), 'commit')} ready to go into {r.base}. " + (
        f"{many(len(review), 'finding')} to look at first." if review else "Nothing found to worry about.")
    opening = Action("Open the pull request", "Pushes the branch. Nothing is merged.", push)
    return Decision(f"{r.name}: open a pull request?", question, first + ([page, opening] if review else [opening, page]))


def merge_actions(r: Candidate, all_: Dict[str, Candidate], plan: str, label: str, site: str) -> List[Action]:
    """Merge it, or, when it needs one that is not merged, that one first."""
    waits = [x for x in r.requires if x in all_ and not all_[x].finished]
    if waits:
        return [Action(f"Merge {all_[x].name} first" if all_[x].open else f"Decide on {x} first",
                       "It has its own entry in this feed.", link=(all_[x].open and all_[x].pr.get("url")) or f"{site}repo/{x}.html") for x in waits]
    return [Action(label, "Refused if a check fails or anything changed since the plan.",
                   f"singine commit merge {shlex.quote(r.id)} --plan {plan} --yes")]


# ── entries ──────────────────────────────────────────────────────────────────

def actions_html(actions: List[Action]) -> str:
    out = ["<h3>Do next:</h3><ol>"]
    for a in actions:
        label = html.escape(a.label)
        out.append(f'<li><strong>{f"""<a href="{html.escape(a.link)}">{label}</a>""" if a.link else label}</strong>'
                   + (f". {html.escape(a.why)}" if a.why else "")
                   + (f" <pre>{html.escape(a.command)}</pre>" if a.command else "") + "</li>")
    return "".join(out) + "</ol>"


def files_html(paths: List[str]) -> str:
    more = f"<li>and {len(paths) - SHOWN} more</li>" if len(paths) > SHOWN else ""
    return "<ul>" + "".join(f"<li><code>{html.escape(p)}</code></li>" for p in paths[:SHOWN]) + more + "</ul>"


def labels() -> Dict[str, str]:
    """The names of the kinds of finding, from the SKOS vocabulary."""
    skos = "{http://www.w3.org/2004/02/skos/core#}"
    return {x.get(f"{{{c.RDF}}}about"): x.findtext(f"{skos}prefLabel") or ""
            for x in ET.parse(c.SCHEMA / "findings.skos.rdf").getroot().iter(f"{skos}Concept")}


def facts_html(r: Candidate, all_: Dict[str, Candidate], names: Dict[str, str]) -> str:
    out = [f"<h3>Why</h3><p><code>{html.escape(r.branch)}</code> goes into <code>{html.escape(r.base)}</code> of "
           f"{html.escape(r.slug or r.id)}{' (' + r.e.get('visibility').lower() + ')' if r.e.get('visibility') else ''}: "
           f"{many(len(r.commits), 'commit')}, {many(len({f.get('path') for f in r.files}), 'file')}, "
           f"+{sum(int(f.get('added') or 0) for f in r.files)} −{sum(int(f.get('removed') or 0) for f in r.files)} lines.</p>"]
    needed_by = [x.id for x in all_.values() if r.id in x.requires and not x.finished]
    needs = [x for x in r.requires if x in all_ and not all_[x].finished]
    if needs or needed_by:
        out.append("<p>" + " ".join(([f"Needs {html.escape(', '.join(needs))}: that goes first."] if needs else [])
                                    + ([f"{html.escape(', '.join(needed_by))} needs it, so this goes first."] if needed_by else [])) + "</p>")
    groups: "OrderedDict[Tuple[str, str], list]" = OrderedDict()
    for f in sorted(r.findings, key=lambda f: ("block", "review", "info").index(f.get("severity"))):
        groups.setdefault((f.get("severity"), f.get("concept")), []).append(f)
    if groups:
        words = {"block": "blocks it", "review": "look first", "info": "for information"}
        out.append("<h3>Findings</h3><ul>")
        for (severity, concept), found in groups.items():
            where = ", ".join(OrderedDict.fromkeys(f"{f.get('file')}{':' + f.get('line') if f.get('line') else ''}" for f in found[:3]))
            out.append(f"<li>{html.escape(names.get(concept) or concept.rpartition('#')[2])} ({words[severity]}), {len(found)}: "
                       f"<code>{html.escape(where)}</code>{' and more' if len(found) > 3 else ''}</li>")
        out.append("</ul>")
    if r.commits:
        out.append("<h3>Commits</h3><ul>" + "".join(
            f"<li><code>{x.get('sha')[:7]}</code> {html.escape((x.text or '').strip())}</li>" for x in r.commits) + "</ul>")
    if r.uncommitted:
        out.append("<h3>Uncommitted files</h3>" + files_html([f.get("path") for f in r.uncommitted]))
    return "".join(out)


def commit_info(r: Candidate) -> Dict[str, Tuple[str, str]]:
    """{sha: (date, message below the subject)} of the candidate's commits."""
    if not r.commits:
        return {}
    raw = c.git(r.path, "show", "-s", "--format=%H%x1f%cI%x1f%b%x1e", *(x.get("sha") for x in r.commits), ok=(0, 128))
    rows = [x.strip("\n").split("\x1f") for x in raw.split("\x1e") if x.strip()]
    return {sha: (date, TRAILER.sub("", body).strip()) for sha, date, body in rows}


def commit_html(r: Candidate, x: ET.Element, body: str, decision: Decision, site: str) -> str:
    sha, pushed = x.get("sha"), x.get("pushed") == "true" and r.slug
    look = Action("Read the change", link=f"https://github.com/{r.slug}/commit/{sha}") if pushed else \
        Action("Read the change", "It is only on this computer.", git_command(r, "show", sha[:12]))
    branch = next((a for a in decision.actions if a.command.startswith("singine commit ")), None) if not r.uncommitted else None
    actions = [look,
               Action("Keep it", f"It goes with its branch. Decide there: {decision.title}", branch.command if branch else "",
                      "" if branch else f"{site}repo/{r.id}.html"),
               Action("Leave it out", "Adds a commit that undoes it. The plan is then made again.",
                      git_command(r, "revert", "--no-edit", sha[:12]) + "\nsilkpage commit")]
    paragraphs = "".join(f"<p>{html.escape(re.sub(chr(10), ' ', p))}</p>" if not re.search(r"(?m)^\s*[-*] ", p) else f"<pre>{html.escape(p)}</pre>"
                         for p in re.split(r"\n\s*\n", body) if p.strip())
    where = "pushed" if pushed else "not pushed yet"
    return (f"<p>Keep this commit in {html.escape(r.name)}? It is on <code>{html.escape(r.branch)}</code>, {where}.</p>"
            + actions_html(actions) + (f"<h3>What it says</h3>{paragraphs}" if paragraphs else "")
            + "<h3>Files</h3>" + files_html([f.get("path") for f in x.iter(c.q("file"))]))


def previous(path: Path) -> Dict[str, ET.Element]:
    try:
        return {e.findtext(f"{{{ATOM}}}id"): e for e in ET.parse(path).getroot().iter(f"{{{ATOM}}}entry")}
    except (OSError, ET.ParseError):
        return {}


def build(plan: ET.Element, prs: Dict[str, dict], plan_path: str, site: str = SITE,
          before: Optional[Dict[str, ET.Element]] = None) -> ET.Element:
    """The feed. Entries of repositories that this plan does not cover are kept from `before`."""
    before, now = before or {}, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    site = site.rstrip("/") + "/"
    everything = {e.get("id"): Candidate(e, prs.get(e.get("id"))) for e in plan.iter(c.q("repo"))}
    sequence = [s.get("repo") for s in plan.iter(c.q("step")) if s.get("repo")]
    names, entries = labels(), []

    def entry(key: str, r: Candidate, kind: str, title: str, content: str, link: str, first: str) -> None:
        e = ET.Element(f"{{{ATOM}}}entry")
        add(e, "id", key)
        add(e, "title", title)
        old = before.get(key)
        same = old is not None and (old.findtext(f"{{{ATOM}}}title"), old.findtext(f"{{{ATOM}}}content")) == (clean(title), clean(content))
        add(e, "updated", old.findtext(f"{{{ATOM}}}updated") if same else now if old is not None else first)
        ET.SubElement(e, f"{{{ATOM}}}link", rel="alternate", href=link)
        for scheme, term in ((KIND, kind), (REPO, r.id), (VERDICT, r.e.get("verdict"))):
            ET.SubElement(e, f"{{{ATOM}}}category", scheme=scheme, term=term)
        add(e, "content", content, type="html")
        entries.append(e)

    for rid in sorted(everything, key=lambda x: sequence.index(x) if x in sequence else len(sequence)):
        r = everything[rid]
        if r.finished:
            continue
        decision = decide(r, everything, plan_path, site)
        where = r.slug or r.id
        page = f"{site}repo/{r.id}.html"
        entry(f"urn:singine:commit:candidate:{where}:{r.branch}", r, "candidate", decision.title,
              f"<p>{html.escape(decision.question)}</p>" + actions_html(decision.actions) + facts_html(r, everything, names),
              r.pr["url"] if r.open and r.pr.get("url") else page, now)
        info = commit_info(r)
        for x in r.commits:
            date, body = info.get(x.get("sha"), (now, ""))
            pushed = x.get("pushed") == "true" and r.slug
            entry(f"urn:singine:commit:sha:{x.get('sha')}", r, "commit", f"{r.id} commit: {(x.text or '').strip()}",
                  commit_html(r, x, body, decision, site), f"https://github.com/{r.slug}/commit/{x.get('sha')}" if pushed else page, date)
    for old in before.values():
        repo = next((x.get("term") for x in old.iter(f"{{{ATOM}}}category") if x.get("scheme") == REPO), None)
        if repo not in everything:
            entries.append(old)

    ET.register_namespace("", ATOM)
    feed = ET.Element(f"{{{ATOM}}}feed")
    add(feed, "id", "urn:singine:commit:feed")
    add(feed, "title", "Commits and pull requests")
    add(feed, "subtitle", "What waits for your decision across repositories, each with what to do next.")
    add(feed, "updated", max((e.findtext(f"{{{ATOM}}}updated") for e in entries), key=c_time, default=now))
    add(ET.SubElement(feed, f"{{{ATOM}}}author"), "name", "singine commit")
    ET.SubElement(feed, f"{{{ATOM}}}link", rel="alternate", href=site)
    feed.extend(entries)
    return feed


def c_time(stamp: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def clean(text: str) -> str:
    return c.BAD_XML.sub("\ufffd", text)


def add(parent: ET.Element, tag: str, text: str, **attributes: str) -> ET.Element:
    e = ET.SubElement(parent, f"{{{ATOM}}}{tag}", attributes)
    e.text = clean(text)
    return e


# ── writing ──────────────────────────────────────────────────────────────────

def planned_prs(plan: ET.Element) -> Dict[str, dict]:
    return {e.get("id"): dict(e.find(c.q("pr")).attrib) for e in plan.iter(c.q("repo")) if e.find(c.q("pr")) is not None}


def write(plan_path: str, out: Optional[Path] = None, site: str = SITE, offline: bool = False) -> Tuple[Path, ET.Element]:
    out = out or FEED
    plan_path = str(Path(plan_path).expanduser().resolve())
    plan = c.load_plan(plan_path)
    prs = planned_prs(plan)
    if not offline:
        prs.update(c.all_prs(plan))            # what GitHub says now: merged since the plan, or just opened
    feed = build(plan, prs, plan_path, site, previous(out))
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temporary = tempfile.mkstemp(dir=out.parent, prefix=".commits-")      # mkstemp: readable by you only
    with os.fdopen(handle, "wb") as fh:
        ET.ElementTree(feed).write(fh, encoding="utf-8", xml_declaration=True)
    os.replace(temporary, out)
    return out, feed


def refresh(plan_path: str, offline: bool = False) -> None:
    """After plan, pr and merge: write the feed again if there is one. Never fails them."""
    if not FEED.is_file():
        return
    try:
        write(plan_path, offline=offline)
        print(f"[commit] feed updated: {FEED}", file=sys.stderr)
    except Exception as exc:                   # the pull request is opened or merged all the same
        print(f"[commit] feed not updated: {exc}", file=sys.stderr)


def cmd_feed(args) -> int:
    out, feed = write(args.plan, Path(args.out).expanduser() if args.out else None, args.site, args.offline)
    for e in feed.iter(f"{{{ATOM}}}entry"):
        if any(x.get("scheme") == KIND and x.get("term") == "candidate" for x in e.iter(f"{{{ATOM}}}category")):
            print(e.findtext(f"{{{ATOM}}}title"))
    print(f"feed: {out} ({many(len(feed.findall(f'{{{ATOM}}}entry')), 'entry', 'entries')})")
    if out == FEED:
        print("follow it once with: silkpage feed add singine:/sources/commits.atom")
    return 0
