"""Tests for `singine logseq export-docbook`.

The shapes blocks turn into are checked page by page in SilkPage's
tests/graph-site; here are the rules about what leaves the graph, and where to.
"""

import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from singine.command import main
from singine.logseq_docbook import ExportError, export, parse_page

PUBLIC = "{:publishing/all-pages-public? true}"


class LogseqDocbookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"

    def graph(self, pages, config=PUBLIC):
        graph = self.root / "graph"
        for path in (graph / "pages").glob("*.md"):
            path.unlink()
        (graph / "pages").mkdir(parents=True, exist_ok=True)
        (graph / "logseq").mkdir(exist_ok=True)
        (graph / "logseq" / "config.edn").write_text(config)
        for name, text in pages.items():
            (graph / "pages" / f"{name}.md").write_text(text)
        return graph

    def names(self):
        return sorted(p.stem for p in (self.out / "pages").glob("*.xml"))

    def test_a_page_needs_to_be_marked_public_unless_the_graph_is(self):
        pages = {"Open": "public:: true\n\n- a", "Plain": "- b", "Closed": "public:: false\n\n- c"}
        self.assertEqual(sorted(export(self.graph(pages, "{}"), self.out)["private"]), ["Closed", "Plain"])
        self.assertEqual(self.names(), ["open"])
        self.assertEqual(export(self.graph(pages), self.out)["private"], ["Closed"])
        self.assertEqual(self.names(), ["open", "plain"])

    def test_a_commented_out_setting_does_not_publish_the_graph(self):
        with self.assertRaisesRegex(ExportError, "no public pages"):
            export(self.graph({"A": "- a"}, "{\n ;; :publishing/all-pages-public? true\n}"), self.out)

    def test_a_page_made_private_disappears_from_the_next_export(self):
        export(self.graph({"A": "- a", "B": "- b"}), self.out)
        export(self.graph({"A": "- a", "B": "public:: false\n\n- b"}), self.out)
        self.assertEqual(self.names(), ["a"])

    def test_a_link_to_a_private_page_is_text_and_is_reported(self):
        result = export(self.graph({"A": "- see [[B]]", "B": "public:: false\n\n- b"}), self.out)
        self.assertEqual(result["missing"], {"B": ["A"]})
        self.assertNotIn("olink", (self.out / "pages/a.xml").read_text())

    def test_two_pages_with_one_address_are_refused(self):
        with self.assertRaisesRegex(ExportError, '"C" and "C\\+\\+"|"C\\+\\+" and "C"'):
            export(self.graph({"C": "- a", "C++": "- b"}), self.out)
        with self.assertRaisesRegex(ExportError, "the list of all pages"):
            export(self.graph({"All pages": "- a"}), self.out)

    def test_files_that_are_not_an_export_are_left_alone(self):
        (self.out / "pages").mkdir(parents=True)
        (self.out / "pages" / "thesis.txt").write_text("x")
        with self.assertRaises(ExportError):
            export(self.graph({"A": "- a"}), self.out)
        self.assertTrue((self.out / "pages" / "thesis.txt").exists())

    def test_layout_nests_pages_under_their_favourite(self):
        config = '{:default-home {:page "H"} :publishing/all-pages-public? true :favorites ["N" "gone"]}'
        export(self.graph({"H": "- h", "N": "- n", "N___x___y": "- y", "N___x___y___z": "- z", "Other": "- o"},
                          config), self.out)
        layout = ET.parse(self.out / "layout.xml").getroot()
        toc = layout.find("toc")
        self.assertEqual(toc.get("page"), "pages/h.xml")
        self.assertEqual([e.get("dir") for e in toc.iter("tocentry")], ["n", "x/y", "z", "all-pages"])
        self.assertEqual([e.get("dir") for e in layout.findall("notoc")], ["other"])

    def test_without_a_home_page_the_list_of_pages_is_the_home(self):
        export(self.graph({"A": "- a"}), self.out)
        self.assertEqual(ET.parse(self.out / "layout.xml").getroot().find("toc").get("page"), "graph.xml")

    def test_titles_in_any_script_get_an_address(self):
        export(self.graph({"بهار": "- a", "100%25": "- b", "★": "- c"}), self.out)
        self.assertEqual(self.names(), sorted(["بهار", "_100", "_2605"]))

    def test_tabs_and_spaces_give_the_same_outline(self):
        shape = lambda blocks: [(b.lines, shape(b.children)) for b in blocks]
        self.assertEqual(shape(parse_page("- a\n\t- b\n\t\t- c\n- d", "x").blocks),
                         shape(parse_page("- a\n  - b\n    - c\n- d", "x").blocks))

    def test_text_without_bullets_and_logbooks(self):
        page = parse_page("# Title\nSome text\n- item\n  :LOGBOOK:\n  CLOCK: [2026-01-01]\n  :END:", "x")
        self.assertEqual([b.lines for b in page.blocks], [["# Title"], ["Some text"], ["item"]])

    def test_the_command(self):
        graph, out, err = self.graph({"A": "- a"}), StringIO(), StringIO()
        with redirect_stdout(out):
            code = main(["logseq", "export-docbook", "--graph", str(graph), "--output", str(self.out), "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["pages"]), (0, 1))
        with redirect_stderr(err):
            code = main(["logseq", "export-docbook", "--graph", str(self.root / "none"), "--output", str(self.out)])
        self.assertEqual(code, 1)
        self.assertIn("singine: no Logseq graph", err.getvalue())


if __name__ == "__main__":
    unittest.main()
