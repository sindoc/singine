"""singine commit - what to commit and push across repositories, and in which order.

    singine commit plan --out DIR       look at every repository, write DIR/plan.xml
    singine commit pr REPO --plan DIR/plan.xml [--yes]
                                        push the branch and open its pull request,
                                        if the repository is still as the plan shows it
    singine commit merge REPO --plan DIR/plan.xml [--yes]
                                        merge its pull request, once the ones it
                                        needs are merged and its checks pass
    singine commit link --plan DIR/plan.xml [--yes]
                                        write "Merge after" and "Needed by" into every
                                        open pull request of the plan, both ways
    singine commit feed --plan DIR/plan.xml
                                        the plan as an Atom feed: what to decide,
                                        each with what to do next (commit_feed.py)

The repositories, and what each one needs from the others, are listed in a
workspace file in RDF/XML (DOAP and DCTerms), by default
~/.singine/workspace.rdf; see schema/commit/workspace.example.rdf. A repository
needs another one when the workspace file says so (dcterms:requires), or when
its changes call a command that only the other one's unmerged changes add.

plan.xml holds, for each repository: branches, the base for its pull request,
the files and commits that are not on that base yet, their diffs, possible
conflicts, findings (secrets, personal data, large or generated files, ignored
files that look like work) and the steps left. SilkPage's `silkpage commit`
turns it into the Code to Commit site. Nothing here commits for you: commits
are written by hand, and `pr` refuses a working tree with uncommitted files.
Every pull request opened here is logged in ~/.singine/commit/ledger.tsv.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = REPO_ROOT / "schema" / "commit"
HOME = Path(os.environ.get("SINGINE_HOME", Path.home() / ".singine"))
MANIFEST = HOME / "workspace.rdf"
LEDGER = HOME / "commit" / "ledger.tsv"

NS = "urn:singine:commit:1"
FINDING = "urn:singine:commit:finding#"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
DOAP = "http://usefulinc.com/ns/doap#"
DCT = "http://purl.org/dc/terms/"
SC = "urn:singine:commit#"
ET.register_namespace("", NS)

MAX_DIFF_LINES = 300          # per file, in plan.xml
MAX_TEXT = 2_000_000          # files larger than this are not read
LARGE = 1_000_000             # a file this size is worth a look
LINKS_START, LINKS_END = "<!-- singine:links -->", "<!-- /singine:links -->"
BAD_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

# ── findings ─────────────────────────────────────────────────────────────────
# severity: block (the pull request is refused), review (look first), info

SECRETS = [
    ("AWS access key", re.compile(r"\b(AKIA[0-9A-Z]{16})\b")),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("Slack token", re.compile(r"\b(xox[abprs]-[A-Za-z0-9-]{10,})\b")),
    ("Anthropic or OpenAI key", re.compile(r"\b(sk-(?:ant-)?[A-Za-z0-9_-]{24,})\b")),
    ("Google API key", re.compile(r"\b(AIza[0-9A-Za-z_-]{35})\b")),
    ("private key", re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)")),
    ("password or token in the code", re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api[_-]?key|client[_-]?secret)\b[\"']?\s*[:=]\s*[\"']([^\"'\s$<>{}]{8,})[\"']")),
]
PLACEHOLDER = re.compile(r"(?i)example|changeme|placeholder|dummy|xxxx|\*\*\*|your[_-]|<|\$\{|test")
SECRET_FILES = re.compile(r"(?i)(^|/)(\.env(\..*)?|id_(rsa|ed25519|ecdsa)|.*\.(pem|p12|pfx|key|keystore|jks)|"
                          r"client_secret[^/]*\.json|credentials\.json|.*token[^/]*\.json)$")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
EMAIL_OK = re.compile(r"(?i)@(example\.(com|org|net)|[a-z.-]*\.(test|local|invalid|example)|localhost|"
                      r"users\.noreply\.github\.com|anthropic\.com)$|^(noreply|no-reply|git|admin)@")
HOME_PATH = re.compile(r"(/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)")
JUNK = re.compile(r"(^|/)(\.DS_Store|Thumbs\.db|__pycache__/.*|.*\.py[co]|.*\.class|node_modules/.*|"
                  r"dist/.*|target/.*|.*\.log|.*\.swp|.*~)$")
WORK_SUFFIXES = (".py", ".clj", ".cljs", ".edn", ".xsl", ".xml", ".rdf", ".sh", ".md", ".java",
                 ".js", ".ts", ".css", ".html", ".json", ".sng", ".rnc", ".sch", ".1")
NOT_WORK = re.compile(r"(^|/)(\.[^/]+|bak|backups?|venv|env|site-packages|node_modules|dist|target|build|tools|"
                      r"\.git|\.gradle|\.pytest_cache|__pycache__|\.cpcache|\.idea|out)(/|$)")

SEVERITY = {"secret": "block", "secret-file": "block", "conflict": "block",
            "personal-data": "review", "sensitive-term": "review", "large-file": "review",
            "generated-file": "review", "ignored-work": "review",
            "local-path": "info", "binary-file": "info"}


def mask(value: str) -> str:
    return value[:4] + "…" if len(value) > 6 else "…"


def masked(line: str) -> str:
    for _, rx in SECRETS:
        line = rx.sub(lambda m: m.group(0).replace(m.group(1), mask(m.group(1))), line)
    return line


# ── git ──────────────────────────────────────────────────────────────────────

class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, ok: Tuple[int, ...] = (0,)) -> str:
    p = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=off", *args],
                       capture_output=True)
    if p.returncode not in ok:
        raise GitError(f"git {' '.join(args)} in {repo}: {p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout.decode("utf-8", "replace")


def git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode == 0


def gh(*args: str) -> Optional[str]:
    if shutil.which("gh") is None:
        return None
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def github_slug(url: str) -> str:
    m = re.match(r"(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$", url or "")
    return m.group(1) if m else ""


# ── the workspace file ───────────────────────────────────────────────────────

def expand(path: str) -> Path:
    if path.startswith("file://"):
        path = path[7:]
    return Path(os.path.expanduser(path)).resolve()


def read_manifest(path: Path) -> Dict[str, dict]:
    """{repository path: {name, description, requires: [url], test, command, sensitive: [regex], url}}"""
    if not path.is_file():
        return {}
    root = ET.parse(path).getroot()
    out = {}
    for p in root.iter(f"{{{DOAP}}}Project"):
        def text(tag, ns=DOAP):
            e = p.find(f"{{{ns}}}{tag}")
            return (e.text or "").strip() if e is not None else ""
        where = p.find(f"{{{SC}}}path")
        if where is None:
            continue
        out[str(expand(where.text.strip()))] = {
            "url": p.get(f"{{{RDF}}}about", ""),
            "name": text("name"),
            "description": text("shortdesc"),
            "requires": [r.get(f"{{{RDF}}}resource", "") for r in p.findall(f"{{{DCT}}}requires")],
            "test": text("test", SC),
            "command": text("command", SC),
            "sensitive": [(s.text or "").strip() for s in p.findall(f"{{{SC}}}sensitive") if (s.text or "").strip()],
            "keep_out": [(s.text or "").strip() for s in p.findall(f"{{{SC}}}keepOut") if (s.text or "").strip()],
        }
    return out


def discover(workspace: Path, depth: int = 4) -> List[Path]:
    found = []
    for root, dirs, _ in os.walk(workspace):
        rel = Path(root).relative_to(workspace)
        if ".git" in dirs or (Path(root) / ".git").is_file():
            found.append(Path(root).resolve())
            dirs[:] = []
            continue
        if len(rel.parts) >= depth:
            dirs[:] = []
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "dist", "target")]
    return sorted(found)


# ── diffs ────────────────────────────────────────────────────────────────────

def parse_diff(text: str) -> Dict[str, List[Tuple[str, int, str]]]:
    """{path: [(kind, new line number or 0, text)]} with kind add, del, ctx or hunk."""
    files: Dict[str, List[Tuple[str, int, str]]] = {}
    current, number = None, 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = None
        elif line.startswith("+++ "):
            name = line[4:].strip().strip('"')
            current = name[2:] if name.startswith("b/") else None
            if current is not None:
                files.setdefault(current, [])
        elif line.startswith("--- ") and current is None:
            continue
        elif current is None:
            continue
        elif line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
            number = int(m.group(1)) if m else 0
            files[current].append(("hunk", 0, line))
        elif line.startswith("+"):
            files[current].append(("add", number, line[1:]))
            number += 1
        elif line.startswith("-"):
            files[current].append(("del", 0, line[1:]))
        elif line.startswith("\\"):
            continue
        else:
            files[current].append(("ctx", number, line[1:]))
            number += 1
    return files


def read_text(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > MAX_TEXT:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8000]:
        return None
    return data.decode("utf-8", "replace")


# ── one repository ───────────────────────────────────────────────────────────

def default_branch(repo: Path, github_default: str = "") -> str:
    if github_default:
        return github_default
    ref = git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", ok=(0, 1)).strip()
    if ref.startswith("refs/remotes/origin/"):
        return ref[len("refs/remotes/origin/"):]
    for name in ("main", "master"):
        if git_ok(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{name}"):
            return name
    return git(repo, "branch", "--show-current").strip() or "main"


def base_ref(repo: Path, default: str, open_heads: Optional[set] = None) -> str:
    """The remote branch this one builds on: the default branch, unless HEAD sits on
    top of another remote branch that is not merged into the default branch yet.
    With open_heads (from GitHub), only a branch with an open pull request counts:
    a merged branch that got more commits afterwards is not a base."""
    target = f"origin/{default}"
    if not git_ok(repo, "rev-parse", "--verify", "-q", target):
        return ""
    upstream = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", ok=(0, 128)).strip()
    best, best_count = target, -1
    for ref in git(repo, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin").split():
        if ref in (target, "origin/HEAD", "origin", upstream):
            continue
        if not git_ok(repo, "merge-base", "--is-ancestor", ref, "HEAD"):
            continue
        if git_ok(repo, "merge-base", "--is-ancestor", ref, target):
            continue
        if open_heads is not None:
            if ref[len("origin/"):] not in open_heads:
                continue
        elif git(repo, "rev-parse", ref).strip() == git(repo, "rev-parse", "HEAD").strip():
            continue
        count = int(git(repo, "rev-list", "--count", f"{target}..{ref}").strip() or 0)
        if count > best_count:
            best, best_count = ref, count
    return best


def kept_out(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, p) or path.startswith(p.rstrip("/") + "/") for p in patterns)


def status_entries(repo: Path) -> List[Tuple[str, str]]:
    """[(status, path)] from git status, renames as their new path."""
    raw = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    parts, out, i = raw.split("\0"), [], 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC":
            i += 1          # the old name follows
        kind = ("untracked" if code == "??" else "deleted" if "D" in code else "added" if "A" in code
                else "renamed" if "R" in code else "modified")
        out.append((kind, path))
    return out


def ignored_work(repo: Path, days: int = 21) -> List[str]:
    """Ignored files that look like source someone wrote lately."""
    spec = ["*" + s for s in WORK_SUFFIXES]
    names = git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", *spec).split("\0")
    cutoff, out = time.time() - days * 86400, []
    for name in names:
        if not name or NOT_WORK.search(name) or JUNK.search(name):
            continue
        try:
            if (repo / name).stat().st_mtime >= cutoff:
                out.append(name)
        except OSError:
            pass
    return sorted(out)[:50]


def group_of(path: str, crowded: set) -> str:
    parts = path.split("/")
    if len(parts) == 1:
        return "(top)"
    if parts[0] in crowded and len(parts) > 2:
        return "/".join(parts[:2])
    return parts[0]


def inspect_repo(path: Path, meta: dict, fetch: bool, offline: bool, run_tests: bool,
                 vis_cache: Dict[str, str]) -> dict:
    remote = git(path, "remote", "get-url", "origin", ok=(0, 2, 128)).strip()
    slug = github_slug(remote)
    if fetch and remote:
        subprocess.run(["git", "-C", str(path), "fetch", "--quiet", "--prune", "origin"], capture_output=True)
    name = meta.get("name") or path.name
    r = {"path": str(path), "name": name, "remote": remote, "github": slug, "meta": meta,
         "visibility": "", "findings": [], "files": [], "commits": [], "diffs": {}, "added": []}
    github_default = ""
    if slug and not offline:
        if slug not in vis_cache:
            out = gh("repo", "view", slug, "--json", "visibility,defaultBranchRef")
            info = json.loads(out) if out else {}
            vis_cache[slug] = (info.get("visibility", ""), (info.get("defaultBranchRef") or {}).get("name", ""))
        r["visibility"], github_default = vis_cache[slug]
    elif remote and not slug:
        r["visibility"] = "not on GitHub"

    r["default"] = default = default_branch(path, github_default)
    r["branch"] = branch = git(path, "branch", "--show-current").strip()
    r["head"] = git(path, "rev-parse", "HEAD", ok=(0, 128)).strip()
    r["upstream"] = git(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", ok=(0, 128)).strip()
    open_heads = None
    if slug and not offline:
        out = gh("pr", "list", "--repo", slug, "--state", "open", "--limit", "100", "--json", "headRefName")
        open_heads = {x["headRefName"] for x in json.loads(out)} if out else None
    base = base_ref(path, default, open_heads)
    r["base"] = base[len("origin/"):] if base.startswith("origin/") else base
    r["builds_on"] = r["base"] if r["base"] and r["base"] != default else ""
    if r["upstream"]:
        behind, ahead = git(path, "rev-list", "--left-right", "--count", f"{r['upstream']}...HEAD").split()
        r["ahead"], r["behind"] = int(ahead), int(behind)
    else:
        r["ahead"] = r["behind"] = 0
    if base:
        behind_b, ahead_b = git(path, "rev-list", "--left-right", "--count", f"{base}...HEAD").split()
        r["ahead_base"], r["behind_base"] = int(ahead_b), int(behind_b)
        merge_base = git(path, "merge-base", base, "HEAD", ok=(0, 1)).strip()
    else:
        r["ahead_base"] = r["behind_base"] = 0
        merge_base = ""

    # conflicts with the base, for what is committed
    r["conflicts"] = "unknown"
    if base and r["ahead_base"]:
        p = subprocess.run(["git", "-C", str(path), "merge-tree", "--write-tree", "--name-only", "--no-messages", base, "HEAD"],
                           capture_output=True, text=True)
        if p.returncode == 0:
            r["conflicts"] = "no"
        elif p.returncode == 1:
            r["conflicts"] = "yes"
            for f in p.stdout.splitlines()[1:]:
                if f.strip():
                    r["findings"].append(finding("conflict", f.strip(), 0, f"conflicts with {r['base']}"))
    elif base:
        r["conflicts"] = "no"

    # commits not on the base yet, and which of them are not pushed
    unpushed = set()
    if r["upstream"]:
        unpushed = set(git(path, "rev-list", f"{r['upstream']}..HEAD").split())
    elif r["head"]:
        unpushed = set(git(path, "rev-list", "HEAD", "--not", "--remotes").split())
    if base:
        log = git(path, "log", "--reverse", "--date=short", "--name-only",
                  "--format=%x1e%H%x1f%ad%x1f%an%x1f%s", f"{base}..HEAD")
        for block in log.split("\x1e")[1:]:
            head, _, names = block.partition("\n")
            sha, date, author, subject = head.split("\x1f")
            r["commits"].append({"sha": sha, "date": date, "author": author, "subject": subject,
                                 "pushed": sha not in unpushed, "files": [n for n in names.split("\n") if n]})

    # files: uncommitted, plus those changed by the commits above
    keep = meta.get("keep_out", [])
    all_entries = status_entries(path)
    r["kept_out"] = [(k, p) for k, p in all_entries if kept_out(p, keep)]
    entries = [(k, p) for k, p in all_entries if not kept_out(p, keep)]
    uncommitted = {p for _, p in entries}
    committed = {}
    for c in r["commits"]:
        for f in c["files"]:
            committed[f] = c["sha"]
    if merge_base:
        numstat = git(path, "diff", "--numstat", "-z", "--no-renames", merge_base)
    else:
        numstat = git(path, "diff", "--numstat", "-z", "--no-renames", "HEAD", ok=(0, 128))
    counts = {}
    for row in numstat.split("\0"):
        bits = row.split("\t")
        if len(bits) == 3:
            counts[bits[2]] = (bits[0], bits[1])
    kinds = dict((p, k) for k, p in entries)
    paths = sorted(set(kinds) | set(committed))
    crowded_count: Dict[str, set] = {}
    for p in paths:
        parts = p.split("/")
        if len(parts) > 2:
            crowded_count.setdefault(parts[0], set()).add(parts[1])
    crowded = {k for k, v in crowded_count.items() if len(v) > 1 and sum(x.startswith(k + "/") for x in paths) > 8}

    diff_text = git(path, "diff", "--no-color", "--no-renames", "-U2", merge_base or "HEAD", ok=(0, 128)) if r["head"] else ""
    diffs = parse_diff(diff_text)
    for p in paths:
        full = path / p
        kind = kinds.get(p, "committed")
        size = full.stat().st_size if full.is_file() else 0
        add, rem = counts.get(p, ("", ""))
        lines = diffs.get(p)
        binary = add == "-"
        if kind == "untracked":
            text = read_text(full)
            binary = text is None and size > 0 and size <= MAX_TEXT
            if text is not None:
                body = text.splitlines()
                lines = [("add", i + 1, l) for i, l in enumerate(body)]
                add, rem = str(len(body)), "0"
        r["files"].append({"path": p, "status": kind, "committed": p not in uncommitted, "commit": committed.get(p, ""),
                           "added": add if add != "-" else "", "removed": rem if rem != "-" else "", "size": size,
                           "binary": binary, "group": group_of(p, crowded)})
        r["diffs"][p] = lines or []
        for k, n, t in lines or []:
            if k == "add":
                r["added"].append((p, n, t))
        if SECRET_FILES.search(p):
            r["findings"].append(finding("secret-file", p, 0, "a file of a kind that usually holds keys or passwords"))
        if JUNK.search(p):
            r["findings"].append(finding("generated-file", p, 0, "generated or system file"))
        if size > LARGE and kind != "deleted":
            r["findings"].append(finding("large-file", p, 0, f"{size / 1_000_000:.1f} MB"))
        if binary and kind != "deleted":
            r["findings"].append(finding("binary-file", p, 0, f"{size:,} bytes"))

    sensitive = [re.compile(s, re.I) for s in meta.get("sensitive", [])]
    for p, n, t in r["added"]:
        r["findings"].extend(scan_line(p, n, t, sensitive))
    for p in [x for x in ignored_work(path) if not kept_out(x, keep)]:
        r["findings"].append(finding("ignored-work", p, 0, "ignored by .gitignore, but looks like work"))

    # the pull request, if there is one
    r["pr"] = {}
    if slug and branch and branch != default and not offline:
        out = gh("pr", "list", "--repo", slug, "--head", branch, "--state", "all", "--limit", "5",
                 "--json", "number,url,state,title,baseRefName,isDraft,statusCheckRollup")
        prs = json.loads(out) if out else []
        prs.sort(key=lambda x: (x["state"] != "OPEN", -x["number"]))
        if prs:
            pr = prs[0]
            checks = [c.get("conclusion") or c.get("state") or c.get("status") or "" for c in pr.get("statusCheckRollup") or []]
            failing = sum(1 for c in checks if c in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"))
            pending = sum(1 for c in checks if c in ("PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED"))
            r["pr"] = {"number": pr["number"], "url": pr["url"], "state": pr["state"], "title": pr["title"],
                       "base": pr["baseRefName"], "draft": pr["isDraft"], "checks": len(checks),
                       "failing": failing, "pending": pending}

    r["test"] = {}
    if run_tests and meta.get("test"):
        p = subprocess.run(meta["test"], shell=True, cwd=path, capture_output=True, text=True)
        tail = (p.stdout + p.stderr).strip().splitlines()[-25:]
        r["test"] = {"command": meta["test"], "exit": p.returncode, "tail": "\n".join(tail)}

    r["signature"] = signature(path, keep)
    return r


def signature(path: Path, keep: Iterable[str] = ()) -> str:
    """Changes when HEAD, the branch or any uncommitted file changes, except files kept out."""
    h = hashlib.sha256()
    h.update(git(path, "rev-parse", "HEAD", ok=(0, 128)).encode())
    h.update(git(path, "branch", "--show-current").encode())
    for kind, p in status_entries(path):
        if kept_out(p, keep):
            continue
        h.update(f"{kind}\0{p}\0".encode())
        try:
            st = (path / p).stat()
            h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
        except OSError:
            pass
    return h.hexdigest()[:16]


def finding(concept: str, path: str, line: int, text: str) -> dict:
    return {"concept": concept, "severity": SEVERITY[concept], "file": path, "line": line, "text": text}


def scan_line(path: str, number: int, text: str, sensitive: List[re.Pattern]) -> List[dict]:
    out = []
    for label, rx in SECRETS:
        for m in rx.finditer(text):
            value = m.group(1)
            if label.startswith("password") and PLACEHOLDER.search(value):
                continue
            out.append(finding("secret", path, number, f"{label}: {masked(text.strip())[:160]}"))
    for m in EMAIL.finditer(text):
        if not EMAIL_OK.search(m.group(0)):
            out.append(finding("personal-data", path, number, f"email address {m.group(0)}"))
    if HOME_PATH.search(text):
        out.append(finding("local-path", path, number, masked(text.strip())[:160]))
    for rx in sensitive:
        if rx.search(text):
            out.append(finding("sensitive-term", path, number, masked(text.strip())[:160]))
    return out


# ── across repositories ──────────────────────────────────────────────────────

NEW_COMMAND = re.compile(r"""add_parser\(\s*["']([\w-]+)["']""")


def new_commands(r: dict) -> set:
    """Subcommands this repository's pending changes add that its base does not have."""
    names = {m.group(1) for _, _, t in r["added"] for m in NEW_COMMAND.finditer(t)}
    base = r["base"] and f"origin/{r['base']}"
    if not base:
        return names
    known = set()
    for n in names:
        p = subprocess.run(["git", "-C", r["path"], "grep", "-q", "-E", f"add_parser\\(\\s*[\"']{re.escape(n)}[\"']", base, "--"],
                           capture_output=True)
        if p.returncode == 0:
            known.add(n)
    return names - known


def known_commands(r: dict) -> set:
    """Every subcommand name the repository's tracked files define, plus the new ones."""
    out = git(Path(r["path"]), "grep", "-h", "-o", "-E", "add_parser\\([[:space:]]*[\"'][A-Za-z0-9_-]+", ok=(0, 1))
    return {re.sub(r".*[\"']", "", x) for x in out.split()} | {m.group(1) for _, _, t in r["added"] for m in NEW_COMMAND.finditer(t)}


def calls_new(words: List[str], added: set, known: set) -> bool:
    """`cmd new …` or `cmd known new …`: a command path that reaches a new subcommand."""
    for i, w in enumerate(words[:2]):
        if w in added:
            return True
        if w not in known:
            return False
    return False


def dependencies(repos: List[dict], manifest_urls: Dict[str, str]) -> None:
    """Fill r['requires'] = [{repo, source, evidence: [(file, line, text)]}]."""
    by_url = {u: r for r in repos for u in (r["meta"].get("url"), f"https://github.com/{r['github']}") if u}
    for r in repos:
        r["requires"] = []
        for url in r["meta"].get("requires", []):
            other = by_url.get(url) or by_url.get(url.rstrip("/"))
            if other and other is not r:
                r["requires"].append({"repo": other["id"], "source": "declared", "evidence": []})
    for other in repos:
        command = other["meta"].get("command") or other["name"]
        added = new_commands(other)
        if not added:
            continue
        known = known_commands(other)
        call = re.compile(rf"\b{re.escape(command)}\s+((?:[a-z][\w-]*\s+){{0,2}}[a-z][\w-]*)")
        for r in repos:
            if r is other or any(d["repo"] == r["id"] and d["source"].startswith("declared") for d in other["requires"]):
                continue                   # the workspace file says it is the other way round
            evidence = []
            for p, n, t in r["added"]:
                for m in call.finditer(t):
                    if calls_new(m.group(1).split(), added, known):
                        evidence.append((p, n, t.strip()[:200]))
            if evidence:
                entry = next((d for d in r["requires"] if d["repo"] == other["id"]), None)
                if entry is None:
                    entry = {"repo": other["id"], "source": "detected", "evidence": []}
                    r["requires"].append(entry)
                else:
                    entry["source"] = "declared and detected"
                entry["evidence"] = evidence[:10]


def verdict(r: dict) -> str:
    severities = {f["severity"] for f in r["findings"]}
    if not (r["files"] or r["ahead_base"] or r["ahead"]):
        return "nothing"
    if "block" in severities:
        return "blocked"
    open_pr = r["pr"].get("state") == "OPEN"
    uncommitted = any(not f["committed"] for f in r["files"])
    if open_pr and not uncommitted and not r["ahead"] and r["upstream"]:
        return "open"
    if "review" in severities or r["pr"].get("failing") or (r["test"] and r["test"]["exit"]):
        return "review"
    return "ready"


def steps(r: dict, plan_path: str) -> List[dict]:
    out = []
    on_default = r["branch"] == r["default"]
    if on_default and (r["files"] or r["ahead"]):
        top = max(((f["group"], 1) for f in r["files"]), default=("work", 1))[0].split("/")[-1].strip("()") or "work"
        name = re.sub(r"[^a-z0-9-]+", "-", f"feat/{top}".lower()).replace("feat-", "feat/")
        out.append({"kind": "branch", "text": f"Start a branch: {r['default']} is the default branch",
                    "command": f"git -C {r['path']} switch -c {name}"})
    uncommitted = [f for f in r["files"] if not f["committed"]]
    if uncommitted:
        groups = sorted({f["group"] for f in uncommitted})
        out.append({"kind": "commit", "text": f"Commit {len(uncommitted)} file{'s' * (len(uncommitted) != 1)}, "
                    f"perhaps one commit for each of: {', '.join(groups)}", "command": ""})
    if not on_default and (r["ahead"] or not r["upstream"] or uncommitted):
        out.append({"kind": "push", "text": "Push the branch", "command": f"git -C {r['path']} push -u origin {r['branch'] or 'BRANCH'}"})
    if r["pr"].get("state") == "OPEN":
        out.append({"kind": "wait", "text": f"Pull request #{r['pr']['number']} is open; pushing updates it", "command": r["pr"]["url"]})
    elif r["files"] or r["ahead_base"]:
        then = " (after committing, make the plan again: it must show the commits)" if uncommitted else ""
        out.append({"kind": "pr", "text": f"Open a pull request into {r['base'] or r['default']}{then}",
                    "command": f"singine commit pr {r['id']} --plan {plan_path}"})
    return out


def order(repos: List[dict]) -> List[str]:
    """Repositories with work to do, each after those it requires. Cycles keep the listed order."""
    todo = [r for r in repos if r["verdict"] != "nothing"]
    ids = {r["id"] for r in todo}
    needs = {r["id"]: {d["repo"] for d in r["requires"] if d["repo"] in ids} for r in todo}
    done: List[str] = []
    while needs:
        free = [i for i in needs if not needs[i] - set(done)]
        if not free:
            free = [next(iter(needs))]
        for i in free:
            done.append(i)
            del needs[i]
    return done


# ── plan.xml ─────────────────────────────────────────────────────────────────

def sub(parent, tag, text=None, **attrs):
    e = ET.SubElement(parent, f"{{{NS}}}{tag}", {k.replace("_", "-"): str(v) for k, v in attrs.items() if v not in (None, "")})
    if text not in (None, ""):
        e.text = BAD_XML.sub("\ufffd", str(text))
    return e


def write_plan(repos: List[dict], out: Path, manifest: Path, workspace: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    plan_path = out / "plan.xml"
    sequence = order(repos)
    root = ET.Element(f"{{{NS}}}plan", {"created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                         "workspace": str(workspace)})
    if manifest.is_file():
        shutil.copyfile(manifest, out / "workspace.rdf")
        root.set("manifest", "workspace.rdf")
    shutil.copyfile(SCHEMA / "findings.skos.rdf", out / "findings.skos.rdf")
    root.set("concepts", "findings.skos.rdf")
    seq = sub(root, "order")
    for i in sequence:
        sub(seq, "step", repo=i)
    for r in repos:
        e = sub(root, "repo", id=r["id"], name=r["name"], path=r["path"], github=r["github"],
                url=f"https://github.com/{r['github']}" if r["github"] else "", visibility=r["visibility"],
                verdict=r["verdict"], signature=r["signature"], about=r["meta"].get("url"))
        if r["meta"].get("description"):
            sub(e, "description", r["meta"]["description"])
        sub(e, "branch", current=r["branch"], default=r["default"], upstream=r["upstream"], base=r["base"],
            builds_on=r["builds_on"], head=r["head"], ahead=r["ahead"], behind=r["behind"],
            ahead_base=r["ahead_base"], behind_base=r["behind_base"], conflicts=r["conflicts"])
        if r["pr"]:
            sub(e, "pr", **{k: str(v).lower() if isinstance(v, bool) else v for k, v in r["pr"].items()})
        for d in r["requires"]:
            req = sub(e, "requires", repo=d["repo"], source=d["source"])
            for f, n, t in d["evidence"]:
                sub(req, "evidence", t, file=f, line=n)
        st = sub(e, "steps")
        for s in r["steps"]:
            sub(st, "step", s["text"], kind=s["kind"], command=s["command"])
        if r["test"]:
            sub(e, "test", r["test"]["tail"], command=r["test"]["command"], exit=r["test"]["exit"])
        fs = sub(e, "findings")
        for f in r["findings"]:
            sub(fs, "finding", f["text"], concept=FINDING + f["concept"], severity=f["severity"], file=f["file"], line=f["line"] or "")
        cs = sub(e, "commits")
        for c in r["commits"]:
            ce = sub(cs, "commit", c["subject"], sha=c["sha"], date=c["date"], author=c["author"], pushed=str(c["pushed"]).lower())
            for f in c["files"]:
                sub(ce, "file", path=f)
        ko = sub(e, "kept-out")
        for pattern in r["meta"].get("keep_out", []):
            sub(ko, "pattern", pattern)
        for kind, p in r["kept_out"]:
            sub(ko, "file", path=p, status=kind)
        files = sub(e, "files")
        for f in r["files"]:
            fe = sub(files, "file", path=f["path"], status=f["status"], committed=str(f["committed"]).lower(),
                     commit=f["commit"], added=f["added"], removed=f["removed"], size=f["size"],
                     binary=str(f["binary"]).lower(), group=f["group"])
            lines = r["diffs"].get(f["path"], [])
            if lines:
                d = sub(fe, "diff", total=len(lines))
                for kind, n, t in lines[:MAX_DIFF_LINES]:
                    sub(d, "line", masked(t), kind=kind, n=n or "")
    ET.indent(root, space=" ")
    ET.ElementTree(root).write(plan_path, encoding="utf-8", xml_declaration=True)
    return plan_path


def build(args) -> Tuple[List[dict], Path]:
    manifest = Path(args.manifest).expanduser()
    workspace = Path(args.workspace).expanduser().resolve()
    meta = read_manifest(manifest)
    if args.repo:
        paths = [Path(p).expanduser().resolve() for p in args.repo]
    else:
        paths = [Path(p) for p in meta] or discover(workspace)
        if args.all:
            paths += [p for p in discover(workspace) if str(p) not in meta]
    repos, cache, seen = [], {}, set()
    for p in paths:
        if not (p / ".git").exists():
            print(f"[commit] not a git repository, skipped: {p}", file=sys.stderr)
            continue
        r = inspect_repo(p, meta.get(str(p), {}), not args.no_fetch, args.offline, args.test, cache)
        rid = re.sub(r"[^A-Za-z0-9_.-]+", "-", r["name"]) or "repo"
        while rid in seen:
            rid += "-2"
        seen.add(rid)
        r["id"] = rid
        repos.append(r)
    dependencies(repos, {})
    out = Path(args.out).expanduser().resolve()
    plan_path = out / "plan.xml"
    for r in repos:
        r["verdict"] = verdict(r)
        r["steps"] = steps(r, str(plan_path))
    write_plan(repos, out, manifest, workspace)
    return repos, plan_path


def refresh_feed(plan_path: str, offline: bool = False) -> None:
    from . import commit_feed              # it imports this module
    commit_feed.refresh(plan_path, offline)


def cmd_feed(args) -> int:
    from . import commit_feed
    return commit_feed.cmd_feed(args)


def cmd_plan(args) -> int:
    repos, plan_path = build(args)
    if not args.offline:                   # offline, the plan does not know the pull requests
        refresh_feed(str(plan_path), offline=True)
    if args.json:
        print(json.dumps([{k: r[k] for k in ("id", "path", "github", "verdict", "branch", "base")} |
                          {"files": len(r["files"]), "findings": len(r["findings"]),
                           "requires": [d["repo"] for d in r["requires"]]} for r in repos], indent=2))
        return 0
    width = max((len(r["id"]) for r in repos), default=4)
    for r in repos:
        needs = ", ".join(d["repo"] for d in r["requires"])
        print(f"{r['id']:<{width}}  {r['verdict']:<8} {r['branch'] or '-'} → {r['base'] or '-'}  "
              f"{len(r['files'])} files, {len(r['commits'])} commits, {len(r['findings'])} findings"
              + (f"  needs {needs}" if needs else ""))
    seq = order(repos)
    if seq:
        print("order: " + " → ".join(seq))
    print(f"plan: {plan_path}")
    return 0


# ── pull requests ────────────────────────────────────────────────────────────

def load_plan(path: str) -> ET.Element:
    return ET.parse(Path(path).expanduser()).getroot()


def q(tag: str) -> str:
    return f"{{{NS}}}{tag}"


def plan_repo(plan: ET.Element, rid: str) -> ET.Element:
    for e in plan.iter(q("repo")):
        if e.get("id") == rid or e.get("name") == rid:
            return e
    raise SystemExit(f"[commit] the plan has no repository {rid!r}")


def live_pr(slug: str, branch: str) -> dict:
    out = gh("pr", "list", "--repo", slug, "--head", branch, "--state", "all", "--limit", "5",
             "--json", "number,url,state,body")
    prs = sorted(json.loads(out) if out else [], key=lambda x: (x["state"] != "OPEN", -x["number"]))
    return prs[0] if prs else {}


def links_block(plan: ET.Element, e: ET.Element, prs: Dict[str, dict]) -> str:
    rid = e.get("id")
    lines = []
    for d in e.findall(q("requires")):
        other = plan_repo(plan, d.get("repo"))
        pr = prs.get(other.get("id"))
        where = f"{other.get('github')}#{pr['number']}" if pr else f"{other.get('github') or other.get('id')} (no pull request yet)"
        state = " (merged)" if pr and pr["state"] == "MERGED" else ""
        why = "listed in the workspace file" if d.get("source") == "declared" else "; ".join(
            f"`{x.get('file')}` line {x.get('line')}: `{evidence_text(x.text)}`" for x in best_evidence(d)) or d.get("source")
        lines.append(f"- Merge after {where}{state}: {why}")
    for other in plan.iter(q("repo")):
        if any(d.get("repo") == rid for d in other.findall(q("requires"))):
            pr = prs.get(other.get("id"))
            if pr:
                lines.append(f"- Needed by {other.get('github')}#{pr['number']}")
    if not lines:
        return ""
    return "\n".join([LINKS_START, "**Across repositories** (kept up to date by `singine commit link`)", "", *lines, LINKS_END])


def evidence_text(text: Optional[str]) -> str:
    """One line of code for Markdown: no comment marker, no backticks, short."""
    t = re.sub(r"^\s*(#+|//+|;+|<!--|\*)\s*", "", text or "").replace("`", "'").strip()
    return t[:80] + ("…" if len(t) > 80 else "")


def best_evidence(d: ET.Element) -> List[ET.Element]:
    """Two lines at most, lines of code before comments."""
    comment = re.compile(r"^\s*(#|//|;|<!--|\*)")
    return sorted(d.findall(q("evidence")), key=lambda x: bool(comment.match(x.text or "")))[:2]


def with_links(body: str, block: str) -> str:
    rx = re.compile(re.escape(LINKS_START) + r".*?" + re.escape(LINKS_END), re.S)
    body = rx.sub("", body or "").rstrip()
    return (body + "\n\n" + block).strip() + "\n" if block else body + "\n"


def all_prs(plan: ET.Element) -> Dict[str, dict]:
    prs = {}
    for e in plan.iter(q("repo")):
        b = e.find(q("branch"))
        if e.get("github") and b is not None and b.get("current") and b.get("current") != b.get("default"):
            pr = live_pr(e.get("github"), b.get("current"))
            if pr and pr["state"] in ("OPEN", "MERGED"):
                prs[e.get("id")] = pr
    return prs


def cmd_pr(args) -> int:
    plan = load_plan(args.plan)
    e = plan_repo(plan, args.repo)
    path, slug = Path(e.get("path")), e.get("github")
    b = e.find(q("branch"))
    branch, base = b.get("current"), b.get("base") or b.get("default")
    problems = []
    keep = [x.text or "" for x in e.iter(q("pattern"))]
    if signature(path, keep) != e.get("signature"):
        problems.append("the repository changed since the plan was made: run `singine commit plan` again and look at it")
    if not slug:
        problems.append("the repository is not on GitHub")
    if not branch or branch == b.get("default"):
        problems.append(f"HEAD is on {branch or 'no branch'}: start a branch first")
    if [p for _, p in status_entries(path) if not kept_out(p, keep)]:
        problems.append("there are uncommitted files: commit them, or leave them out on purpose with git stash")
    blocks = [f for f in e.iter(q("finding")) if f.get("severity") == "block"]
    if blocks and not args.force:
        problems.append(f"{len(blocks)} finding(s) block it, for example {blocks[0].get('file')}: {blocks[0].text}")
    prs = all_prs(plan) if slug else {}
    for d in e.findall(q("requires")):
        other = plan_repo(plan, d.get("repo"))
        if other.get("verdict") not in ("nothing",) and d.get("repo") not in prs and not args.ignore_order:
            problems.append(f"{d.get('repo')} comes first: it has work without a pull request, and this repository needs it")
    if problems:
        for p in problems:
            print(f"[commit] {e.get('id')}: {p}", file=sys.stderr)
        return 1

    existing = prs.get(e.get("id"))
    commits = [c for c in e.iter(q("commit"))]
    title = args.title or (commits[0].text if len(commits) == 1 else branch.split("/", 1)[-1].replace("-", " ").capitalize())
    body = Path(args.body_file).read_text("utf-8") if args.body_file else \
        "\n".join(["## Commits", "", *[f"- {c.text}" for c in commits]])
    actions = [["git", "-C", str(path), "push", "-u", "origin", branch]]
    if existing and existing["state"] == "OPEN":
        print(f"[commit] {e.get('id')}: pull request #{existing['number']} is open; pushing updates it")
    else:
        actions.append(["gh", "pr", "create", "--repo", slug, "--base", base, "--head", branch, "--title", title, "--body-file", "BODY"])
    if not args.yes:
        print("[commit] would run (add --yes to do it):")
        for a in actions:
            print("  " + " ".join(a))
        print("\n" + with_links(body, links_block(plan, e, prs)))
        return 0
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(with_links(body, links_block(plan, e, prs)))
        body_path = fh.name
    try:
        for a in actions:
            a = [body_path if x == "BODY" else x for x in a]
            p = subprocess.run(a, capture_output=True, text=True)
            if p.returncode != 0:
                print(f"[commit] {' '.join(a[:3])} failed:\n{p.stderr.strip()}", file=sys.stderr)
                return 1
            if a[0] == "gh":
                print(p.stdout.strip())
    finally:
        os.unlink(body_path)
    pr = live_pr(slug, branch)
    log_ledger(slug, branch, base, git(path, "rev-parse", "HEAD").strip(), pr.get("url", ""))
    args.yes = True
    code = cmd_link(args, plan)
    refresh_feed(args.plan)
    return code


def cmd_link(args, plan: Optional[ET.Element] = None) -> int:
    plan = plan if plan is not None else load_plan(args.plan)
    prs = all_prs(plan)
    changed = 0
    for e in plan.iter(q("repo")):
        pr = prs.get(e.get("id"))
        if not pr or pr["state"] != "OPEN":
            continue
        block = links_block(plan, e, prs)
        body = with_links(pr.get("body", ""), block)
        if body.strip() == (pr.get("body") or "").strip():
            continue
        changed += 1
        if not args.yes:
            print(f"[commit] would update {e.get('github')}#{pr['number']}:\n{block or '(remove the links)'}\n")
            continue
        p = subprocess.run(["gh", "pr", "edit", str(pr["number"]), "--repo", e.get("github"), "--body-file", "-"],
                           input=body, capture_output=True, text=True)
        status = "updated" if p.returncode == 0 else f"not updated: {p.stderr.strip()}"
        print(f"[commit] {e.get('github')}#{pr['number']}: links {status}")
    if not changed:
        print("[commit] every pull request already links the ones it depends on and the ones that need it")
    return 0


FAILED = ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")
RUNNING = ("PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED", "WAITING", "REQUESTED")


def log_ledger(slug: str, branch: str, base: str, head: str, what: str) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    new = not LEDGER.exists()
    with LEDGER.open("a", encoding="utf-8") as fh:
        if new:
            fh.write("time\trepo\tbranch\tbase\thead\tpull_request\n")
        fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\t{slug}\t{branch}\t{base}\t{head}\t{what}\n")


def cmd_merge(args) -> int:
    plan = load_plan(args.plan)
    e = plan_repo(plan, args.repo)
    path, slug, rid = Path(e.get("path")), e.get("github"), e.get("id")
    keep = [x.text or "" for x in e.iter(q("pattern"))]
    problems = []
    if signature(path, keep) != e.get("signature"):
        problems.append("the repository changed since the plan was made: run `singine commit plan` again and look at it")
    prs = all_prs(plan) if slug else {}
    pr = prs.get(rid)
    if not pr or pr["state"] != "OPEN":
        problems.append("it has no open pull request: run `singine commit pr` first")
    else:
        upstream = git(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", ok=(0, 128)).strip()
        if not upstream or git(path, "rev-list", f"{upstream}..HEAD").strip():
            problems.append("there are commits here that are not pushed: `singine commit pr` pushes them")
        out = gh("pr", "view", str(pr["number"]), "--repo", slug, "--json", "mergeable,isDraft,statusCheckRollup")
        view = json.loads(out) if out else {}
        checks = [c.get("conclusion") or c.get("state") or c.get("status") or "" for c in view.get("statusCheckRollup") or []]
        if view.get("isDraft"):
            problems.append(f"#{pr['number']} is a draft")
        if view.get("mergeable") == "CONFLICTING":
            problems.append(f"#{pr['number']} conflicts with its base: merge or rebase the base into it first")
        if any(c in RUNNING for c in checks):
            problems.append(f"#{pr['number']} has checks still running: wait for them")
        failing = sum(c in FAILED for c in checks)
        if failing and not args.force:
            problems.append(f"#{pr['number']} has {failing} failing check(s)")
    for d in e.findall(q("requires")):
        other = plan_repo(plan, d.get("repo"))
        done = prs.get(other.get("id"), {}).get("state") == "MERGED"
        if not done and other.get("verdict") != "nothing" and not args.ignore_order:
            problems.append(f"{d.get('repo')}'s pull request must be merged first: this repository needs it")
    if problems:
        for p in problems:
            print(f"[commit] {rid}: {p}", file=sys.stderr)
        return 1
    action = ["gh", "pr", "merge", str(pr["number"]), "--repo", slug, f"--{args.method}"]
    if args.delete_branch:
        action.append("--delete-branch")
    if not args.yes:
        print("[commit] would run (add --yes to do it):\n  " + " ".join(action))
        return 0
    p = subprocess.run(action, capture_output=True, text=True)
    if p.returncode != 0:
        print(f"[commit] gh pr merge failed:\n{p.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"[commit] {slug}#{pr['number']} merged")
    b = e.find(q("branch"))
    log_ledger(slug, b.get("current"), b.get("base"), git(path, "rev-parse", "HEAD").strip(), f"{pr['url']} merged")
    args.yes = True
    code = cmd_link(args, plan)
    refresh_feed(args.plan)
    return code


def add_commit_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("commit", help="What to commit and push across repositories, and in which order")
    p.set_defaults(func=lambda a: (p.print_help(), 1)[1])
    s = p.add_subparsers(dest="commit_command")

    plan = s.add_parser("plan", help="Look at every repository and write plan.xml for the Code to Commit page")
    plan.add_argument("--out", required=True, help="Directory for plan.xml and the files it refers to")
    plan.add_argument("--manifest", default=str(MANIFEST), help=f"Workspace file in RDF/XML (default: {MANIFEST})")
    plan.add_argument("--workspace", default=str(Path.home() / "ws"), help="Where to look for repositories without a workspace file")
    plan.add_argument("--repo", action="append", help="Only this repository (repeatable)")
    plan.add_argument("--all", action="store_true", help="Also repositories that the workspace file does not list")
    plan.add_argument("--no-fetch", action="store_true", help="Do not fetch from the remotes first")
    plan.add_argument("--offline", action="store_true", help="Do not ask GitHub (visibility, pull requests)")
    plan.add_argument("--test", action="store_true", help="Run each repository's test command from the workspace file")
    plan.add_argument("--json", action="store_true", help="Print a JSON summary")
    plan.set_defaults(func=cmd_plan)

    pr = s.add_parser("pr", help="Push a repository's branch and open its pull request, as the plan shows it")
    pr.add_argument("repo", help="Repository id from the plan")
    pr.add_argument("--plan", required=True, help="plan.xml")
    pr.add_argument("--title", help="Pull request title (default: the commit, or the branch name)")
    pr.add_argument("--body-file", help="Pull request description in Markdown")
    pr.add_argument("--yes", action="store_true", help="Do it; without this, print what would be done")
    pr.add_argument("--force", action="store_true", help="Even with findings that block it")
    pr.add_argument("--ignore-order", action="store_true", help="Even before the repositories it needs")
    pr.set_defaults(func=cmd_pr)

    merge = s.add_parser("merge", help="Merge a repository's pull request, after those it needs")
    merge.add_argument("repo", help="Repository id from the plan")
    merge.add_argument("--plan", required=True, help="plan.xml")
    merge.add_argument("--method", choices=("merge", "squash", "rebase"), default="merge",
                       help="How GitHub merges it (default: merge)")
    merge.add_argument("--delete-branch", action="store_true", help="Delete the branch afterwards")
    merge.add_argument("--yes", action="store_true", help="Do it; without this, print what would be done")
    merge.add_argument("--force", action="store_true", help="Even with failing checks")
    merge.add_argument("--ignore-order", action="store_true", help="Even before the pull requests it needs are merged")
    merge.set_defaults(func=cmd_merge)

    link = s.add_parser("link", help="Write 'Merge after' and 'Needed by' into the plan's open pull requests")
    link.add_argument("--plan", required=True, help="plan.xml")
    link.add_argument("--yes", action="store_true", help="Do it; without this, print what would change")
    link.set_defaults(func=cmd_link)

    feed = s.add_parser("feed", help="Write the plan as an Atom feed: what to decide, and what to do next")
    feed.add_argument("--plan", required=True, help="plan.xml")
    feed.add_argument("--out", help="File to write (default: where singine serves it, /sources/commits.atom)")
    feed.add_argument("--site", default="http://localhost:4244/", help="Where the Code to Commit page is served (default: %(default)s)")
    feed.add_argument("--offline", action="store_true", help="Do not ask GitHub; use the pull requests in the plan")
    feed.set_defaults(func=cmd_feed)
