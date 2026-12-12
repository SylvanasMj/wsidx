"""Public CLI paths for live source, scoped searches and handoffs."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli


class TestLineHandoff(unittest.TestCase):
    def setUp(self):
        tmp = make_workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.qa = self.root / "tests"
        self.qa.mkdir()
        self.file = self.qa / "test_example.py"
        self.file.write_text("from pkg import tax\nclass TestDemo:\n"
                             "    def test_tax(self):\n        assert tax() == 1\n")
        self.cli("panel", "register", "qa", "tests")

    def cli(self, *args, root=None):
        code, rows, err = run_cli(root or self.root, *args)
        self.assertEqual(code, 0, (args, rows, err))
        return rows[0]

    def test_live_line_matches_both_paths_and_observes_unsynced_changes(self):
        before = self.cli("line", "qa:test_example.py", "4")
        self.assertEqual(before, self.cli("line", "tests/test_example.py", "4"))
        self.assertEqual("tests/test_example.py::TestDemo::test_tax", before["pytest"]["nodes"][0]["nodeid"])
        self.assertEqual("pkg.tax", before["bindings"][0]["origin"])
        self.cli("project", "enable", "--storage", "sqlite", root=self.qa)
        self.file.write_text(self.file.read_text().replace("== 1", "== 2"))
        after = self.cli("line", "qa:test_example.py", "4")
        self.assertIn("== 2", after["text"])
        self.assertEqual("current-file", after["basis"])
        self.assertEqual("unverified", after["verification_state"])

    def test_line_rejects_unowned_ignored_and_unsupported_files(self):
        (self.qa / ".wsidxignore").write_text("test_example.py\n")
        (self.root / "other.txt").write_text("pass")
        (self.root / "large.py").write_bytes(b"a" * (1024**2 + 1))
        (self.root / ".wsidx").mkdir(exist_ok=True)
        (self.root / ".wsidx/private.py").write_text("pass")
        for path in ("qa:test_example.py", ".:tests/test_example.py", ".wsidx/private.py",
                     "../hidden.py", "other.txt", "large.py", "missing.py"):
            with self.subTest(path=path):
                code, rows, _ = run_cli(self.root, "line", path, "1")
                self.assertEqual(code, 2)
                self.assertNotIn("text", rows[0])
        if os.name == "nt":
            self.assertEqual(2, run_cli(self.root, "line", ".WSIDX/private.py", "1")[0])

    def test_line_pages_and_reports_bad_range(self):
        (self.root / "sample.py").write_text("v = 0\n" * 30)
        self.assertEqual(25, self.cli("line", "sample.py", "1", "--end-line", "30")["next_line"])
        for args in (("0",), ("31",), ("4", "--end-line", "2")):
            self.assertEqual(2, run_cli(self.root, "line", "sample.py", *args)[0])

    def test_pairing_deduplicates_lines_but_not_separate_panels(self):
        from wsidx_core.check_views import suggest_check

        rows = [("lib", "tax.py"), ("qa", "test_tax.py")] * 2
        self.assertEqual("lib:tax.py", suggest_check("tax", rows)["next_check"][-1])
        rows.append(("other", "tax.py"))
        self.assertEqual("qa:test_tax.py", suggest_check("tax", rows)["next_check"][-1])
        self.assertEqual(["--", "-tax.py"], suggest_check("tax", [(None, "-tax.py"),
                         (None, "test_-tax.py")])["next_check"][-2:])

    def test_find_scope_and_explicit_guide_switch(self):
        for folder in (self.qa, self.root):
            self.cli("project", "enable", "--storage", "jsonl", root=folder)
        local = self.cli("find", "test_example.py", "--brief")
        self.assertEqual([], local["matches"])
        argv = local["search_scope"]["child_queries"]["qa"]
        self.assertNotIn("--content", argv)
        self.assertEqual("test_example.py", self.cli(*argv[2:], root=Path(argv[1]))["matches"][0]["path"])
        args = ("panel", "ask", "--all", "--brief", "search", "--literal", "tax")
        with patch.dict(os.environ):
            os.environ.pop("WSIDX_ADAPT", None)
            guided = self.cli(*args)
            self.assertEqual(guided, self.cli("panel", "ask", "search", "tax", "--literal", "--all", "--brief"))
            os.environ["WSIDX_ADAPT"] = "off"
            plain = self.cli(*args)
        self.assertEqual(guided["routes"], plain["routes"])
        self.assertEqual("tests", next(r["path"] for r in plain["routes"] if r["panel"] == "qa"))
        self.assertIn("line <", guided["next_step"])
        self.assertNotIn("next_step", plain)
