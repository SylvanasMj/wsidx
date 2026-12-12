"""A proposed spelling must pass the CLI's static checks without dispatch."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from unittest import TestCase, mock

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.cli import main


class RepairGrammarTests(TestCase):
    def diagnostic(self, *argv):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            main(list(argv))
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        messages = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        if messages:
            self.assertEqual(len(messages), 1)
            self.assertIs(messages[0]["executed"], False)
            return messages[0]
        return {}

    def test_partial_panel_repairs_explain_the_remaining_error_without_an_argv(self):
        for words, missing in [
            (["check", "test.py", "--content", "--brief"], "--content"),
            (["search", "landing", "--brief"], "--exact"),
            (["check", "lib:test.py", "--to", "lib"], "路由"),
            (["refs", "--", "-box:-"], "文件路径"),
            (["refs", "../private.py"], "相对路径"),
            (["refs", "x.py", "--to", "private name"], "面板名"),
            (["search", "x", "--content", "--exact"], "--exact"),
            (["refs", "x.py", "--graph-only"], "--graph-only"),
            (["search", "x", "--full"], "--full"),
            (["check", "x.py", "--compact"], "--compact"),
            (["search", " ", "--literal"], "--literal"),
        ]:
            with self.subTest(words=words):
                detail = self.diagnostic("ask", *words)
                self.assertNotIn("suggestion", detail)
                self.assertIn("panel ask", detail["reason"])
                self.assertIn(missing, detail["reason"])
                self.assertNotIn("private", detail["reason"])

    def test_missing_panel_reports_conflicting_flags_without_their_values(self):
        for words, pair in [
            (["check", "private.py", "--task", "private", "--graph-only"], ("--task", "--graph-only")),
            (["refs", "private.py", "--all", "--to=private"], ("--all", "--to")),
            (["search", "private", "--literal", "--exact", "--brief"], ("--literal", "--exact")),
            (["--full", "context", "private", "--bri"], ("--full", "--brief")),
        ]:
            with self.subTest(words=words):
                detail = self.diagnostic("ask", *words)
                self.assertEqual(set(detail), {"reason", "executed"})
                self.assertNotIn("private", detail["reason"])
                for flag in ("panel ask", *pair):
                    self.assertIn(flag, detail["reason"])

        for words in (["refs", "x.py", "--", "--to", "--all"], ["refs", "x.py", "--all", "--to"],
                      ["maintain", "--all", "--to", "lib"]):
            self.assertEqual({}, self.diagnostic("ask", *words))
        for words in (["ask", "refs", "x.py", "--to", "lib", "--to", "qa"],
                      ["ask", "refs", "x.py", "--topic=--all"]):
            self.assertEqual(["panel", *words], self.diagnostic(*words)["suggestion"])

    def test_top_level_cases_may_be_followed_by_another_path(self):
        for value in ("private.py", "private", "private name"):
            with self.subTest(value=value):
                words = ["check", "a.py", "--task", "paint", "--cases", value]
                detail = self.diagnostic(*words)
                self.assertEqual(set(detail), {"reason", "executed"})
                self.assertNotIn(value, detail["reason"])
                for term in ("--cases", "--case-value", "多个文件"):
                    self.assertIn(term, detail["reason"])
                # Panel check accepts a single path. Its exact-input repair remains unambiguous.
                self.assertEqual(["panel", "ask", *words[:-2], "--case-value=" + value],
                                 self.diagnostic("panel", "ask", *words)["suggestion"])

    def test_ambiguous_unsafe_or_still_invalid_requests_have_no_suggestion(self):
        check = ["check", "x.py", "--task", "paint", "--cases", "blue"]
        with mock.patch("wsidx_core.commands.assist.cmd_check", side_effect=AssertionError("dispatched")):
            for words in [
                [*check, "--depth=0"], [*check, "--limit=-1"], [*check, "--test-timeout=nan"],
                [*check, "--j", "result.xml"], [*check, "--r", "tool"], [*check, "--run", "tool"],
                [*check, "--case-value=red"], [*check, "--case-v=red"], [*check, "--cases"],
                [*check, "--task", " "],
                ["check", "--cases", "first.py", "--task", "paint", "second.py"],
                ["panel", "ask", "check", "--cases", "first.py", "--task", "paint", "second.py"],
                ["ask", "maintain"], ["ask", "check", "lib:x.py", "--all"],
                ["ask", "refs", "../outside.py"], ["ask", "refs", "x.py", "--to", "bad name"],
                ["panel", "line", "x.md", "1"], ["panel", "line", "../x.py", "1"],
                ["panel", "ask", "--brief", "line", "x.py", "9", "2"],
                ["--disable-module=unknown", "line", "x.py:5"],
            ]:
                with self.subTest(words=words):
                    self.assertNotIn("suggestion", self.diagnostic(*words))

    def test_replay_keeps_brief_and_explicit_root_and_disable_module(self):
        with make_workspace() as tmp:
            root = Path(tmp).resolve() / "乙 项目"
            root.mkdir()
            (root / "tap.pyi").write_text("def tap(\n    x: int,\n) -> int: ...\n", encoding="utf-8")
            relative = os.path.relpath(root)
            for prefix in (["--root", relative], ["--root=" + relative]):
                for bounds, flags in [(["2"], []), (["1", "3"], ["--end-line", "3"])]:
                    with self.subTest(prefix=prefix, bounds=bounds):
                        detail = self.diagnostic("--disable-module", "office", *prefix,
                                                 "panel", "ask", "--brief", "line", "tap.pyi", *bounds)
                        argv = detail["suggestion"]
                        self.assertEqual(argv, ["--disable-module", "office", "--root", str(root),
                                                "line", "tap.pyi", bounds[0], *flags, "--brief"])
                        with redirect_stdout(StringIO()) as stream:
                            self.assertEqual(0, main(argv))
                        self.assertEqual(int(bounds[0]), json.loads(stream.getvalue())["line"])

    def test_default_root_local_scope_and_opaque_tokens(self):
        words = ["ask", "--brief", "--local", "check", "lib:x.py", "--task=paint",
                 "--case-value= A | B ", "--limit", "1"]
        self.assertEqual(["panel", *words], self.diagnostic(*words)["suggestion"])
        self.assertEqual(["line", "x.py", "3", "--brief"],
                         self.diagnostic("panel", "--brief", "line", "x.py", "3")["suggestion"])
        self.assertEqual(["line", "--brief", "--", "-x.py", "3"],
                         self.diagnostic("panel", "ask", "--brief", "line", "--", "-x.py", "3")["suggestion"])
        self.assertEqual(["panel", "ask", "search", "x", "--literal", "--brief"],
                         self.diagnostic("ask", "search", "x", "--literal", "--brief")["suggestion"])

    def test_valid_positionals_and_case_flags_are_never_rewritten(self):
        with make_workspace() as tmp, mock.patch("wsidx_core.command_hints.explain_error") as repair:
            root = Path(tmp)
            (root / "x.py").write_text("def test_paint(): pass\n", encoding="utf-8")
            (root / "y.py").write_text("def paint(): pass\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            for words in [
                ["check", "--task", "paint", "--cases", "x.py"],
                ["check", "x.py", "y.py", "--task", "paint", "--cases"],
                ["check", "x.py", "--task", "paint", "--case-value=y.py"],
                ["panel", "ask", "check", "--task", "paint", "--cases", "x.py"],
                ["line", "x.py", "1", "--brief"],
            ]:
                with self.subTest(words=words):
                    self.assertEqual(0, run_cli(root, *words)[0])
            repair.assert_not_called()
