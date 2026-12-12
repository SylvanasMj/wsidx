"""Keep content search results within the selected panel and show how to continue."""

import unittest
from pathlib import Path

from test_correctness_milestone import make_workspace, run_cli


class ContentSearchScopeTests(unittest.TestCase):
    def cli(self, root, *args, code=0):
        actual, records, stderr = run_cli(root, *args)
        self.assertEqual(code, actual, (records, stderr))
        return records

    def fixture(self, root):
        (root / "CHANGELOG.md").write_text("# Changes\n\nDocument `set_key`.\n", encoding="utf-8")
        for name, directory, content in (
            ("source", "src", "def set_key():\n    pass\n"),
            ("tests", "spec", "from dotenv import set_key\n"),
        ):
            child = root / directory
            child.mkdir()
            (child / "file.py").write_text(content, encoding="utf-8")
            self.cli(root, "panel", "register", name, directory)
            self.cli(child, "project", "enable")
        self.cli(root, "project", "enable")

    def test_panel_brief_reports_scope_and_runnable_followup_before_hits(self):
        with make_workspace() as temp:
            root = Path(temp)
            self.fixture(root)
            brief, = self.cli(root, "panel", "ask", "search", "set_key", "--content", "--brief")
            scope = brief["search_scope"]
            self.assertEqual(["."], scope["panels_searched"])
            self.assertEqual(["source", "tests"], scope["unsearched_children"])
            self.assertEqual(["CHANGELOG.md"], [match["path"] for match in brief["routes"][0]["matches"]])
            order = list(brief)
            self.assertLess(order.index("search_scope"), order.index("routes"))
            self.assertLess(order.index("hint"), order.index("routes"))
            self.assertIn("--all", brief["hint"])
            expanded, = self.cli(root, *brief["hint"])
            self.assertEqual([".", "source", "tests"], expanded["search_scope"]["panels_searched"])
            self.assertNotIn("hint", expanded)

    def test_local_search_brief_and_find_preserve_their_own_scope_and_filters(self):
        with make_workspace() as temp:
            root = Path(temp)
            self.fixture(root)
            brief, = self.cli(root, "search", "set_key", "--content", "--brief")
            self.assertEqual("brief", brief["format"])
            self.assertEqual([{"path": "CHANGELOG.md", "line": 3, "term": "set_key"}], brief["matches"])
            scope = brief["search_scope"]
            self.assertEqual(["."], scope["panels_searched"])
            self.assertEqual(["source", "tests"], scope["unsearched_children"])
            expanded, = self.cli(root, *scope["hint"])
            self.assertEqual([".", "source", "tests"], expanded["search_scope"]["panels_searched"])

            for command in ("find", "search"):
                header, = self.cli(root, command, "set_key", "--content", "--kind", "code", "--limit", "1")
                self.assertEqual(0, header["hits"])
                query = header["search_scope"]["child_queries"]["source"]
                child_header, hit = self.cli(root, *query)
                self.assertEqual(command, child_header["cmd"])
                self.assertEqual("file.py", hit["path"])
                self.assertIn("--kind=code", query)
                self.assertIn("--limit=1", query)

    def test_flat_workspaces_offer_no_cross_panel_followup(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "test.py").write_text("def set_key():\n    pass\n", encoding="utf-8")
            self.cli(root, "project", "enable")
            panel, = self.cli(root, "panel", "ask", "search", "set_key", "--content", "--brief")
            self.assertEqual({"panels_searched": ["."]}, panel["search_scope"])
            self.assertNotIn("hint", panel)
            local, = self.cli(root, "search", "set_key", "--content", "--brief")
            self.assertEqual(panel["search_scope"], local["search_scope"])

    def test_older_index_does_not_claim_that_newly_registered_panels_were_skipped(self):
        with make_workspace() as temp:
            root = Path(temp)
            child = root / "src"
            child.mkdir()
            (child / "file.py").write_text("def set_key():\n    pass\n", encoding="utf-8")
            self.cli(root, "project", "enable")
            self.cli(root, "panel", "register", "source", "src")
            brief, = self.cli(root, "search", "set_key", "--content", "--brief")
            self.assertEqual(["src/file.py"], [match["path"] for match in brief["matches"]])
            self.assertNotIn("unsearched_children", brief["search_scope"])
            self.assertEqual(["panel", "list"], brief["search_scope"]["hint"][-2:])


if __name__ == "__main__":
    unittest.main()
