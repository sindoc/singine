"""Tests for `singine commit`: two throwaway repositories with their own "GitHub"
(bare repositories), and a stand-in for the gh command."""

import argparse
import json
import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
import xml.etree.ElementTree as ET
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from singine import commit_plan as c

N = "{urn:singine:commit:1}"
FAKE_KEY = "AKIA" + "Q7" * 8          # not written out, so this file does not trip the scan itself

FAKE_GH = textwrap.dedent("""\
    #!/bin/sh
    # records every call; pr list answers from $STATE, pr create fills it
    echo "$*" >> "$STATE.calls"
    case "$1 $2" in
      "pr list") cat "$STATE" 2>/dev/null || echo "[]" ;;
      "pr create") echo '[{"number": 7, "url": "https://github.com/me/site/pull/7", "state": "OPEN", "body": ""}]' > "$STATE"
                   echo "https://github.com/me/site/pull/7" ;;
      "pr edit") cat > "$STATE.body" ;;
      "pr view") cat "$STATE.view" 2>/dev/null || echo '{"mergeable": "MERGEABLE", "isDraft": false, "statusCheckRollup": []}' ;;
      "pr merge") sed 's/"OPEN"/"MERGED"/' "$STATE" > "$STATE.new" && mv "$STATE.new" "$STATE" ;;
    esac
    """)


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class CommitPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.engine = self.repo("engine", {"cli.py": 'sub.add_parser("status")\n'})
        self.site = self.repo("site", {"README.md": "site\n", ".gitignore": "*.local.py\n"})
        # engine: a new subcommand, not committed yet
        (self.engine / "deploy.py").write_text('p = sub.add_parser("deploy", help="Deploy")\n')
        # site: a branch whose commit calls it, plus uncommitted work with problems
        sh(self.site, "git", "switch", "-q", "-c", "feat/run")
        (self.site / "run.sh").write_text("engine status\nengine deploy now\n")
        sh(self.site, "git", "add", "run.sh")
        sh(self.site, "git", "commit", "-q", "-m", "Add run.sh")
        (self.site / "settings.py").write_text(f'aws = "{FAKE_KEY}"\nnote = "confidential plan"\n')
        (self.site / "private.md").write_text("mine\n")
        (self.site / "notes.local.py").write_text("x = 1\n")
        self.manifest = self.tmp / "workspace.rdf"
        self.manifest.write_text(textwrap.dedent(f"""\
            <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                     xmlns:doap="http://usefulinc.com/ns/doap#" xmlns:sc="urn:singine:commit#">
              <doap:Project rdf:about="https://example.test/engine">
                <doap:name>engine</doap:name><sc:path>{self.engine}</sc:path><sc:command>engine</sc:command>
              </doap:Project>
              <doap:Project rdf:about="https://example.test/site">
                <doap:name>site</doap:name><sc:path>{self.site}</sc:path>
                <sc:sensitive>\\bconfidential\\b</sc:sensitive><sc:keepOut>private.md</sc:keepOut>
              </doap:Project>
            </rdf:RDF>"""))
        self.out = self.tmp / "out"

    def repo(self, name, files):
        bare = self.tmp / f"{name}.git"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(bare))
        work = self.tmp / name
        sh(self.tmp, "git", "init", "-q", "-b", "main", str(work))
        for k, v in (("user.name", "Test"), ("user.email", "test@example.test"), ("commit.gpgsign", "false")):
            sh(work, "git", "config", k, v)
        for f, text in files.items():
            (work / f).write_text(text)
        sh(work, "git", "add", ".")
        sh(work, "git", "commit", "-q", "-m", "Start")
        sh(work, "git", "remote", "add", "origin", str(bare))
        sh(work, "git", "push", "-q", "-u", "origin", "main")
        sh(work, "git", "remote", "set-head", "origin", "main")
        return work

    def plan(self):
        args = argparse.Namespace(manifest=str(self.manifest), workspace=str(self.tmp), repo=None, all=False,
                                  no_fetch=True, offline=True, test=False, out=str(self.out), json=False)
        with patch("sys.stdout", StringIO()):
            repos, path = c.build(args)
        return {r["id"]: r for r in repos}, ET.parse(path).getroot()

    def pr(self, repo, *extra):
        args = argparse.Namespace(repo=repo, plan=str(self.out / "plan.xml"), title=None, body_file=None,
                                  yes="--yes" in extra, force=False, ignore_order="--ignore-order" in extra)
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = c.cmd_pr(args)
        return code, out.getvalue() + err.getvalue()

    def test_detects_that_site_calls_a_command_only_engine_adds(self):
        repos, _ = self.plan()
        (dep,) = repos["site"]["requires"]
        self.assertEqual((dep["repo"], dep["source"]), ("engine", "detected"))
        self.assertEqual([e[:2] for e in dep["evidence"]], [("run.sh", 2)])   # not `engine status`: it exists
        self.assertEqual(c.order(list(repos.values())), ["engine", "site"])

    def test_findings_verdicts_and_what_is_kept_out(self):
        repos, plan = self.plan()
        site = repos["site"]
        kinds = {f["concept"] for f in site["findings"]}
        self.assertTrue({"secret", "sensitive-term", "ignored-work"} <= kinds, kinds)
        self.assertEqual(site["verdict"], "blocked")
        self.assertEqual(repos["engine"]["verdict"], "ready")
        self.assertNotIn(FAKE_KEY, (self.out / "plan.xml").read_text())      # masked everywhere
        self.assertEqual([p for _, p in site["kept_out"]], ["private.md"])
        self.assertNotIn("private.md", [f["path"] for f in site["files"]])
        self.assertEqual({f["path"]: f["committed"] for f in site["files"]},
                         {"run.sh": True, "settings.py": False})
        self.assertEqual(repos["engine"]["steps"][0]["kind"], "branch")      # on main: start a branch
        e = plan.find(f"{N}repo[@id='site']")
        self.assertEqual(e.find(f"{N}requires").get("repo"), "engine")
        self.assertTrue((self.out / "findings.skos.rdf").is_file() and (self.out / "workspace.rdf").is_file())

    def test_pr_refuses_until_the_repository_is_ready_and_unchanged(self):
        self.plan()
        code, text = self.pr("engine")
        self.assertEqual(code, 1)
        self.assertIn("start a branch", text)
        code, text = self.pr("site")
        self.assertEqual(code, 1)
        for words in ("uncommitted files", "block it", "engine comes first"):
            self.assertIn(words, text)
        (self.site / "run.sh").write_text("changed\n")
        self.assertIn("changed since the plan", self.pr("site")[1])

    def test_pr_pushes_opens_and_links_with_gh(self):
        (self.site / "settings.py").write_text('note = "plain"\n')
        sh(self.site, "git", "add", "settings.py")
        sh(self.site, "git", "commit", "-q", "-m", "Settings")
        (self.site / "notes.local.py").unlink()
        # a GitHub address whose pushes land in the bare repository
        sh(self.site, "git", "remote", "set-url", "origin", "git@github.com:me/site.git")
        sh(self.site, "git", "config", f"url.{self.tmp / 'site.git'}.pushInsteadOf", "git@github.com:me/site.git")
        self.plan()
        bin_dir, state = self.tmp / "bin", self.tmp / "gh-state"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STATE": str(state)}
        with patch.dict(os.environ, env), patch.object(c, "LEDGER", self.tmp / "ledger.tsv"):
            code, text = self.pr("site", "--ignore-order")                  # without --yes: only says what
            self.assertEqual(code, 0, text)
            self.assertIn("would run", text)
            self.assertIn("Merge after engine (no pull request yet)", text)
            self.assertFalse((state.parent / "gh-state.calls").exists() and "create" in (state.parent / "gh-state.calls").read_text())
            code, text = self.pr("site", "--yes", "--ignore-order")
            self.assertEqual(code, 0, text)
        calls = (self.tmp / "gh-state.calls").read_text()
        self.assertIn("pr create --repo me/site", calls)
        self.assertIn("--base main --head feat/run", calls)
        self.assertTrue(subprocess.run(["git", "-C", str(self.tmp / "site.git"), "rev-parse", "--verify", "feat/run"],
                                       capture_output=True).returncode == 0)
        ledger = (self.tmp / "ledger.tsv").read_text().splitlines()
        self.assertEqual(len(ledger), 2)
        self.assertTrue(ledger[1].endswith("https://github.com/me/site/pull/7"))

        # merge: not before engine, not with failing checks, then for real
        with patch.dict(os.environ, env), patch.object(c, "LEDGER", self.tmp / "ledger.tsv"):
            code, text = self.merge("site")
            self.assertEqual(code, 1)
            self.assertIn("engine's pull request must be merged first", text)
            Path(f"{state}.view").write_text('{"mergeable": "MERGEABLE", "isDraft": false, '
                                             '"statusCheckRollup": [{"conclusion": "FAILURE"}]}')
            self.assertIn("1 failing check", self.merge("site", "--ignore-order")[1])
            Path(f"{state}.view").unlink()
            code, text = self.merge("site", "--ignore-order")
            self.assertEqual(code, 0, text)
            self.assertIn("gh pr merge 7 --repo me/site --merge", text)
            code, text = self.merge("site", "--ignore-order", "--yes")
            self.assertEqual(code, 0, text)
        self.assertIn("pr merge 7 --repo me/site --merge", (self.tmp / "gh-state.calls").read_text())
        self.assertIn('"MERGED"', state.read_text())
        self.assertTrue((self.tmp / "ledger.tsv").read_text().splitlines()[-1].endswith("pull/7 merged"))

    def merge(self, repo, *extra):
        args = argparse.Namespace(repo=repo, plan=str(self.out / "plan.xml"), method="merge", delete_branch=False,
                                  yes="--yes" in extra, force=False, ignore_order="--ignore-order" in extra)
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = c.cmd_merge(args)
        return code, out.getvalue() + err.getvalue()

    def test_verdict_open_once_everything_is_pushed(self):
        r = {"findings": [], "files": [{"committed": True}], "ahead_base": 1, "ahead": 0, "upstream": "origin/feat/x",
             "pr": {"state": "OPEN"}, "test": None}
        self.assertEqual(c.verdict(r), "open")
        r["files"].append({"committed": False})
        self.assertEqual(c.verdict(r), "ready")
        r["files"].pop()
        r["ahead"] = 1                     # a commit not pushed yet
        self.assertEqual(c.verdict(r), "ready")

    def test_evidence_reads_well_in_markdown(self):
        self.assertEqual(c.evidence_text("#    `singine commit plan`, e.g. --test"), "'singine commit plan', e.g. --test")
        d = ET.fromstring('<r xmlns="urn:singine:commit:1"><evidence line="1"># a comment</evidence>'
                          '<evidence line="9">run it</evidence></r>')
        self.assertEqual([x.get("line") for x in c.best_evidence(d)], ["9", "1"])

    def test_links_block_is_replaced_not_repeated(self):
        body = c.with_links("Intro\n\n" + c.LINKS_START + "\nold\n" + c.LINKS_END + "\n", c.LINKS_START + "\nnew\n" + c.LINKS_END)
        self.assertEqual(body.count(c.LINKS_START), 1)
        self.assertIn("new", body)
        self.assertNotIn("old", body)

    def test_command_paths(self):
        self.assertTrue(c.calls_new(["deploy", "now"], {"deploy"}, {"status"}))
        self.assertTrue(c.calls_new(["logseq", "export-docbook"], {"export-docbook"}, {"logseq"}))
        self.assertFalse(c.calls_new(["what", "to", "commit"], {"commit"}, {"logseq"}))


if __name__ == "__main__":
    unittest.main()
