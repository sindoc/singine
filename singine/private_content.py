"""singine private: your content in its own private repository, never in the public ones.

    singine private status            what would be saved, and where to
    singine private save [--push]     copy your content into the private repository, and commit
    singine private restore           copy it back from there (a new machine)

What you tell singine and the Decision Hub (topics and their dates, birthdays, people and
their pictures, the feeds you follow) is content. The code that renders it is public, on GitHub;
the content goes to a private repository, by default the clone of sindoc/private-content
at ~/ws/private-content ($SINGINE_PRIVATE_CONTENT). Each public repository's
content-policy refuses it there.

Secrets are neither content nor code, and are never copied: certificates and keys (tls/),
tokens, OAuth clients, the calendar's secret address (google.json). See docs/private-data.md.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple

from . import message
from .message import Refused

# (party, path in its state folder): files and folders that are content
CONTENT: Tuple[Tuple[str, str], ...] = (
    ("singine", "time/birthdays.xml"),
    ("singine", "time/hijri.xml"),
    ("singine", "time/holidays"),
    ("singine", "time/calendar.xml"),
    ("singine", "time/changes.json"),
    ("singine", "people/people.db"),
    ("singine", "people/pictures"),
    ("silkpage", "feeds/feeds.json"),
    ("life-engine", "topics"),
    ("life-engine", "topics.csv"),
    ("life-engine", "signals.rktd"),
    ("life-engine", "calendar-events.csv"),
)
SECRET = ("tls", "token", "google.json", "calendar-token.json", "calendar-oauth-client.json",
          "calendar-account.json", ".lock", ".new")


def home(party: str) -> Path:
    """Where a party keeps its content; the life engine's is the topic space ($SINGINE_LIFE_DATA)."""
    if party == "life-engine":
        from . import governance
        return governance.DATA_DIR
    return message.home(party)


def repository() -> Path:
    return Path(os.environ.get("SINGINE_PRIVATE_CONTENT", Path.home() / "ws" / "private-content")).expanduser()


def git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=check, capture_output=True, text=True).stdout.strip()


def checked() -> Path:
    """The private repository, if it is one: a git clone, and not a public code repository."""
    repo = repository()
    if not (repo / ".git").exists():
        raise Refused(f"There is no private content repository at {repo}. Clone it there, for example: "
                      f"git clone git@ssh.bitbucket.org:sindoc/private-content.git {repo}")
    top = Path(git(repo, "rev-parse", "--show-toplevel"))
    if (top / "content-policy").exists():
        raise Refused(f"{top} has a content-policy: it is a public code repository, not the private one.")
    origin = git(repo, "remote", "get-url", "origin", check=False)
    if "github.com/sindoc/" in origin.replace(":", "/"):
        raise Refused(f"{repo} pushes to {origin}, where the public repositories are.")
    return repo


def secret(path: Path) -> bool:
    return any(part in SECRET or part.endswith(".lock") or part.endswith(".new") for part in path.parts)


def files(base: Path) -> List[Path]:
    """The files under a file or folder, without secrets or locks, relative to base's parent."""
    if base.is_file():
        return [base]
    return sorted(p for p in base.rglob("*") if p.is_file() and not secret(p.relative_to(base)))


def place(party: str, rel: str, repo: Path) -> Path:
    return repo / party / rel


def copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix == ".db":                          # a consistent copy, even while singine writes to it
        with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as a, sqlite3.connect(target) as b:
            a.backup(b)
    else:
        shutil.copy2(source, target)


def mirror(source: Path, target: Path) -> List[str]:
    """Make target hold what source holds: copy what is new or changed, remove what is gone."""
    done = []
    if source.is_file():
        if not target.exists() or target.read_bytes() != source.read_bytes() or source.suffix == ".db":
            copy(source, target)
            done.append(str(target))
        return done
    have = {p.relative_to(source) for p in files(source)}
    for rel in sorted(have):
        s, t = source / rel, target / rel
        if not t.exists() or s.stat().st_size != t.stat().st_size or s.read_bytes() != t.read_bytes():
            copy(s, t)
            done.append(str(t))
    if target.is_dir():
        for p in sorted(target.rglob("*")):
            if p.is_file() and p.relative_to(target) not in have:
                p.unlink()
                done.append(f"removed {p}")
    return done


def status() -> List[Tuple[str, Path, Path, bool]]:
    repo = repository()
    return [(party, home(party) / rel, place(party, rel, repo), (home(party) / rel).exists())
            for party, rel in CONTENT]


def save(push: bool = False) -> str:
    repo = checked()
    changed = []
    for party, rel in CONTENT:
        source = home(party) / rel
        if source.exists():
            changed += mirror(source, place(party, rel, repo))
    there = sorted(party for party in {party for party, _ in CONTENT} if (repo / party).exists())
    if there:
        git(repo, "add", "-A", "--", *there)
    if not git(repo, "status", "--porcelain"):
        said = "Nothing changed since the last save."
    else:
        git(repo, "commit", "-q", "-m", f"singine private save: {message.stamp()}")
        said = f"Saved {len(changed)} change(s) to {repo} and committed."
    if push:
        git(repo, "push", "-q", "origin", "HEAD")
        said += " Pushed."
    return said


def restore() -> str:
    repo = checked()
    n = 0
    for party, rel in CONTENT:
        source = place(party, rel, repo)
        if source.exists():
            target = home(party) / rel
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            n += len(mirror(source, target))
            for p in [target, *(target.rglob("*") if target.is_dir() else [])]:
                os.chmod(p, 0o700 if p.is_dir() else 0o600)
    return f"Restored {n} file(s) from {repo}."


def cmd_private(args: argparse.Namespace) -> int:
    try:
        if args.private_command == "save":
            print(save(args.push))
        elif args.private_command == "restore":
            print(restore())
        else:
            print(f"Private content repository: {repository()}")
            for party, source, target, there in status():
                print(f"  {'here' if there else 'none':<4}  {source}  →  {target.relative_to(repository())}")
            print("Never copied: certificates and keys, tokens, OAuth clients, the calendar's secret address.")
        return 0
    except (Refused, subprocess.CalledProcessError) as e:
        print(getattr(e, "stderr", None) or e, file=sys.stderr)
        return 1


def add_private_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("private", help="Save your content (topics, birthdays, people, pictures, feeds) to the private repository",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="private_command")
    s.add_parser("status", help="what would be saved, and where to")
    save_p = s.add_parser("save", help="copy your content into the private repository, and commit")
    save_p.add_argument("--push", action="store_true", help="and push it")
    s.add_parser("restore", help="copy it back from the private repository")
    p.set_defaults(func=cmd_private, private_command="status")
