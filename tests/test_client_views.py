"""Opt-in client preferences, explicit case expansion and path handoffs."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.presentation import choose


class TestClientViews(unittest.TestCase):
    def setUp(self):
        tmp = make_workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        profiles = {"example": {"low": "guided", "high": "evidence"}}
        env = patch.dict(os.environ, WSIDX_ADAPT="auto", WSIDX_MODEL="example",
                         WSIDX_REASONING_EFFORT="low", WSIDX_PROFILES=json.dumps(profiles))
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *argv, root=None):
        code, rows, stderr = run_cli(root or self.root, *argv)
        self.assertEqual(0, code, (argv, rows, stderr))
        return rows[0]

    def workspace(self, store):
        lib, qa = self.root/"pkg", self.root/"tests"
        lib.mkdir(exist_ok=True)
        qa.mkdir(exist_ok=True)
        (lib/"price.py").write_text("def tax(x): return x+1\n")
        (qa/"test_price.py").write_text(
            "from pkg.price import tax\nimport pytest\n"
            "@pytest.mark.parametrize('arg,expected', [(1,2),(3,4)])\n"
            "def test_tax(arg, expected):\n    assert tax(arg) == expected\n")
        self.cli("panel", "register", "lib", "pkg")
        self.cli("panel", "register", "qa", "tests", "--depends-on", "lib")
        for directory in (lib, qa, self.root):
            self.cli("project", "enable", "--storage", store, root=directory)

    def test_no_implicit_identity_or_reuse(self):
        self.assertEqual("guided", choose())
        self.assertEqual("evidence", choose({"model":"example", "effort":"high"}))
        for client in ({}, "unknown", {"model":"example"}, {"model":[], "effort":"low"},
                       {"model":"other", "effort":"high"}, {"model":"example", "effort":"xhigh"}):
            self.assertIsNone(choose(client))
        self.assertEqual("guided", choose())
        with patch.dict(os.environ, WSIDX_ADAPT="off"):
            self.assertIsNone(choose({"model":"example","effort":"high"}))
        for raw in ("[]", "{", '{"example": 42}', '{"example":{"low":"other"}}', "["*17000):
            with patch.dict(os.environ, WSIDX_PROFILES=raw):
                self.assertIsNone(choose())

    def test_direct_commands_explain_mount_without_running_child(self):
        self.workspace("sqlite")
        result = self.cli("check", "pkg/price.py", "--task", "tax", "--brief", "--cases")
        self.assertEqual("unindexed", result["targets"][0]["index_state"])
        self.assertEqual(0, result["scan"]["files_read"])
        route = result["targets"][0]["panel_hint"]
        self.assertEqual("lib:price.py", route["target"])
        self.assertIn("--cases", route["command"])
        rerun = self.cli(*route["command"])
        self.assertEqual("test_tax", rerun["related_panels"][0]["task_tests"][0]["function"])
        self.assertEqual({"price.py": "pkg/price.py"}, rerun["routes"][0]["workspace_paths"])
        self.assertEqual("tests/test_price.py", rerun["related_panels"][0]["workspace_paths"]["test_price.py"])
        refs = self.cli("refs", "pkg/price.py", "--nearest")
        self.assertEqual(route["target"], refs["panel_hint"]["target"])
        hint = refs["panel_hint"]["command"]
        self.assertIn("--nearest", hint)
        self.assertEqual(["--root", str(self.root / "pkg"), "refs"], hint[:3])
        self.assertEqual("price.py", self.cli(*hint)["resolved"])
        plain = self.cli("refs", "pkg/price.py")["panel_hint"]["command"]
        self.assertEqual("lib", self.cli(*plain)["routes"][0]["panel"])
        (self.root/"misc").mkdir()
        (self.root/"misc"/"price.py").write_text("pass\n")
        other = self.cli("check", "misc/price.py", "--brief")
        self.assertNotIn("panel_hint", other["targets"][0])

    def test_same_hits_bounded_expansion_and_unmodified_scan(self):
        self.workspace("jsonl")
        search = ("panel", "ask", "search", "tax", "--all", "--content", "--brief")
        guided = self.cli(*search)
        with patch.dict(os.environ, WSIDX_REASONING_EFFORT="high"):
            evidence = self.cli(*search)
        with patch.dict(os.environ, WSIDX_ADAPT="off"):
            normal = self.cli(*search)
        self.assertIn("next_step", guided)
        self.assertNotIn("next_step", normal)
        self.assertEqual(normal["next_check"], guided["next_check"])
        self.assertIn("--cases", evidence["next_check"])
        self.assertEqual(normal["routes"], evidence["routes"])
        small = self.cli(*normal["next_check"])["related_panels"][0]
        more = self.cli(*evidence["next_check"])["related_panels"][0]
        appended = self.cli(*guided["next_check"], "--cases")["related_panels"][0]
        self.assertEqual(more["task_tests"], appended["task_tests"])
        self.assertEqual(small["scan"], more["scan"])
        self.assertIn("case_hint", small)
        self.assertNotIn("cases", small["task_tests"][0]["parameterization"][0])
        block = more["task_tests"][0]["parameterization"][0]
        self.assertEqual(["(1,2)", "(3,4)"], [c["snippet"] for c in block["cases"]])
        self.assertEqual("not-requested", more["test_execution"])

    def test_cases_require_explicit_task(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_cli(self.root, "check", "pkg/price.py", "--cases")
        self.assertEqual(2, run_cli(self.root, "panel", "ask", "check", "pkg/price.py", "--cases")[0])
