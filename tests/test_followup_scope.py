"""Replay the exact CLI arguments from a different, equally plausible workspace."""

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import TestCase, mock
from zipfile import ZipFile

from test_correctness_milestone import make_workspace
from wsidx_core.cli import main


class FollowupScopeTests(TestCase):
    def call(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = main(args)
        self.assertEqual(code, actual, (args, out.getvalue(), err.getvalue()))
        return json.loads(out.getvalue().splitlines()[0])

    def setUp(self):
        tmp = make_workspace()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        self.root = Path(tmp.name).resolve() / "乙 target"
        other = self.root.with_name("甲 current")
        for directory, name in ((self.root, "south"), (other, "north")):
            src, qa = directory / "lib source", directory / "quality"
            src.mkdir(parents=True)
            qa.mkdir()
            (src / "paint.py").write_text(f"def paint(x): return '{name}' + x\n")
            (src / "test_paint.py").write_text(
                "import pytest\nfrom paint import paint\n"
                "def test_empty():\n"
                f"    assert paint('') == '{name}'\n"
                "@pytest.mark.parametrize('value', [\n"
                + "".join(f"    '{name}{i}',\n" for i in range(14))
                + "])\ndef test_daily(value):\n"
                + f"    assert paint(value) == '{name}' + value\n")
            (qa / "test_client.py").write_text("from paint import paint\ndef test_client(): assert paint('x')\n")
            os.chdir(directory)
            self.call("panel", "register", "box", "lib source")
            self.call("panel", "register", "validation", "quality", "--depends-on", "box")
            for folder in (src, qa, directory):
                self.call("--root", str(folder), "project", "enable", "--storage", "sqlite")
        self.prefix = ("--root=../乙 target",)

    @mock.patch.dict(os.environ, WSIDX_ADAPT="verify")
    def test_search_check_and_each_review_stay_on_the_selected_project(self):
        result = self.call(*self.prefix, "panel", "ask", "--all", "--local", "--brief", "--content", "search", "paint")
        check = self.call(*result["next_check"], "--cases")
        self.assertFalse(check["related_panels"])
        first, second = check["routes"][0]["task_tests"]
        for test in (first, second):
            excerpt = self.call(*test["review_line"])
            self.assertEqual(test["line"], excerpt["line"])
            self.assertIn("south", excerpt["text"])
        page = self.call(*second["parameterization"][0]["next_line"])
        self.assertIn("south10", str(page["excerpt"]))

    def test_corrected_target_retains_local_and_explicit_root(self):
        wrong = self.call(*self.prefix, "panel", "ask", "--brief", "--local", "check",
                          "box:lib source/paint.py", "--task=paint", code=5)
        cmd = wrong["routes"][0]["targets"][0]["panel_hint"]["command"]
        check = self.call(*cmd)
        self.assertEqual([], check["related_panels"])
        self.assertIn("south", str(check["routes"][0]["task_tests"]))

    def test_line_error_and_refs_filter(self):
        bad = self.call(*self.prefix, "line", "box:lib source/paint.py", "1", "--brief", code=2)
        self.assertFalse(bad["executed"])
        self.assertIn("south", self.call(*bad["suggestion"])["text"])
        for state, count in (("candidate", 0), ("verified", 1)):
            header = self.call(*self.prefix, "refs", "lib source/paint.py", "--state", state, "--nearest")
            replay = self.call(*header["panel_hint"]["command"])
            self.assertEqual(count, replay["hits"])
            expected = self.call("--root", str(self.root / "lib source"), "refs",
                                 "./paint.py", "--state", state, "--nearest")
            for row in (expected, replay):
                row.pop("index_age_seconds", None)
            self.assertEqual(expected, replay)

    def test_context_uses_child_for_focus_and_top_for_routed_text(self):
        ctx = self.call(*self.prefix, "panel", "ask", "--to=box", "--brief", "context", "paint")
        actions = ctx["routes"][0]["next_queries"]
        self.assertEqual(["--root", str(self.root / "lib source")], actions["task_files"][:2])
        self.assertEqual(["--root", str(self.root)], actions["task_text"][:2])
        route = self.call(*actions["task_text"])["routes"][0]
        self.assertEqual(ctx["routes"][0]["generation_id"], route["generation_id"])
        self.assertEqual("box", route["panel"])

    def test_direct_scope_and_default_short_form(self):
        os.chdir(self.root / "lib source")
        short = self.call("search", "--content", "--brief", "paint")["next_check"]
        self.assertEqual("check", short[0])
        long = self.call("--root", ".", "search", "--content", "--brief", "paint")["next_check"]
        self.assertEqual(["--root", str(Path.cwd()), *short], long)
        os.chdir(self.root.parent)
        self.assertIn("south", str(self.call(*long)["task_tests"]))

    def test_option_like_panel_name_and_disabled_reader(self):
        folder = self.root / "manual"
        folder.mkdir()
        (folder / "day.py").write_text("def south(): pass\n")
        with ZipFile(folder / "note.docx", "w") as doc:
            doc.writestr("word/document.xml",
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         '<w:body><w:p><w:r><w:t>moonlight</w:t></w:r></w:p></w:body></w:document>')
        self.call(*self.prefix, "panel", "register", "--", "-box", "manual")
        self.call("--root", str(folder), "project", "enable")
        bad = self.call(*self.prefix, "line", "--brief", "--", "-box:manual/day.py", "1", code=2)
        self.assertEqual("-box:day.py", self.call(*bad["suggestion"])["target"])
        query = ["panel", "ask", "--to=-box", "--brief", "--literal", "search", "moonlight"]
        enabled = self.call(*self.prefix, *query)["routes"][0]
        self.assertEqual(["note.docx"], [match["path"] for match in enabled["matches"]])
        disabled = (*self.prefix, "--disable-module=office")
        view = self.call(*disabled, *query)["routes"][0]
        self.assertEqual([], view["matches"])
        context = self.call(*disabled, "panel", "ask", "--to=-box", "--brief", "context", "moonlight")
        actions = context["routes"][0]["next_queries"]
        self.assertIn("--disable-module=office", actions["task_files"])
        # The indexed head stays searchable even with the live reader disabled.
        result = self.call(*actions["task_text"])["routes"][0]
        self.assertEqual(1, result["content_unavailable"]["disabled"])
        self.assertEqual(0, result["content_by_extension"][".docx"]["scanned"])
        self.assertEqual(["head"], result["matches"][0]["matched_fields"])

    def test_nondefault_depth_and_zero_limit_use_the_child_directly(self):
        for flags in (["--depth=1"], ["--limit=0"]):
            wrong = self.call(*self.prefix, "check", "lib source/paint.py", "--brief", "--graph-only", *flags)
            cmd = wrong["targets"][0]["panel_hint"]["command"]
            self.assertEqual(["--root", str(self.root / "lib source"), "check"], cmd[:3])
            self.assertIn(flags[0], cmd)
            self.assertIn("--graph-only", cmd)
            self.assertEqual("paint.py", self.call(*cmd)["targets"][0]["path"])
