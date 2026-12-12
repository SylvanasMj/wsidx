"""Check briefs preserve test evidence and warnings at the original scan budget."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import behavior_tests


class CheckBriefTests(unittest.TestCase):
    def setUp(self):
        work = make_workspace()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.source = self.root / "pricing.py"
        self.source.write_text("def fee(value): return value\n")
        (self.root / "test_pricing.py").write_text(
            "from pricing import fee\n"
            "def test_round_trip():\n"
            "    value = fee('PROMO')\n"
            "    assert value == 'PROMO'\n"
            "def test_other():\n"
            "    assert fee('PROMO')\n"
        )

    def cli(self, *args, code=0, root=None):
        actual, rows, stderr = run_cli(root or self.root, *args)
        self.assertEqual(code, actual, (args, rows, stderr))
        return rows

    def test_direct_and_panel_briefs_keep_candidates_and_scan_counts(self):
        for store in ("sqlite", "jsonl"):
            with self.subTest(storage=store):
                self.cli("project", "enable", "--storage", store)
                args = ("check", "pricing.py", "--task", "PROMO", "--limit", "1")
                full = self.cli(*args)
                brief, = self.cli(*args, "--brief")
                panel, = self.cli("panel", "ask", *args, "--brief")
                task, = [r for r in full if r.get("section") == "behavior-task"]
                for view in (brief, panel["routes"][0]):
                    self.assertTrue(view["truncated"])
                    self.assertEqual("not-requested", view["test_execution"])
                    self.assertEqual("not-checked", view["new_paths"])
                    for key in ("task", "files_read", "bytes_read"):
                        self.assertEqual(full[0]["behavior_test_search"][key], view["scan"][key])
                    hit, = view["task_tests"]
                    for key in ("function", "function_line", "line", "path", "snippet", "context", "verification_state"):
                        self.assertEqual(task[key], hit[key])
                    self.assertEqual("call-or-string", hit["match"])
                    self.assertEqual("unverified", hit["pytest"]["verification_state"])
                    self.assertEqual(["test_pricing.py::test_round_trip"], hit["pytest"]["nodes"])
                    self.assertNotIn("coverage", view)
                weak, = self.cli("check", "pricing.py", "--brief", "--task", "round_trip")
                self.assertEqual("name-only", weak["task_tests"][0]["match"])
                self.assertEqual("candidate", weak["task_tests"][0]["verification_state"])

    def test_invalid_changed_and_unrun_states_do_not_disappear(self):
        self.cli("project", "enable")
        missing, = self.cli("check", "missing.py", "--brief", code=5)
        self.assertEqual("missing", missing["targets"][0]["state"])
        self.assertEqual(1, missing["issue_count"])
        self.source.write_text("def broken(\n")
        bad, = self.cli("panel", "ask", "check", ".:pricing.py", "--brief", "--task", "PROMO", code=5)
        route, = bad["routes"]
        self.assertEqual("syntax-error", route["targets"][0]["state"])
        self.assertEqual("changed", route["targets"][0]["index_state"])
        self.assertEqual("stale", route["freshness"])
        self.assertEqual(1, route["issue_count"])

    def test_graph_only_and_explicit_failed_validation(self):
        self.cli("project", "enable")
        with patch.object(behavior_tests, "find_behavior_tests", side_effect=AssertionError("unexpected scan")):
            graph, = self.cli("check", "pricing.py", "--graph-only", "--brief")
        self.assertEqual("not-requested", graph["scan"]["state"])
        self.assertEqual("test_pricing.py", graph["related"][0]["path"])
        result, = self.cli("check", "pricing.py", "--brief", "--run", sys.executable, "-c",
                           "raise SystemExit(7)", code=5)
        self.assertEqual(7, result["validation"]["exit_code"])
        self.assertEqual(1, result["issue_count"])

    def test_search_suggestions_use_visible_paths_without_running_checks(self):
        self.cli("project", "enable")
        for args in (("find", "fee"), ("search", "fee"), ("panel", "ask", "search", "fee", "--brief"),
                     ("panel", "ask", "search", "PROMO", "--brief")):
            with self.subTest(args=args):
                with patch.object(behavior_tests, "find_behavior_tests", side_effect=AssertionError("eager check")):
                    search = self.cli(*args, "--content")[0]
                cmd = search["next_check"]
                self.assertTrue(cmd[-1].endswith("test_pricing.py" if "PROMO" in args else "pricing.py"))
                response, = self.cli(*cmd)
                view = response["routes"][0] if "routes" in response else response
                self.assertEqual("test_round_trip", view["task_tests"][0]["function"])
        self.assertNotIn("next_check", self.cli("search", "absent123", "--content")[0])

    def test_cross_panel_suggestion_and_evidence_reach_the_same_test(self):
        lib = self.root / "lib"
        qa = self.root / "tests"
        lib.mkdir()
        qa.mkdir()
        self.source.rename(lib / "pricing.py")
        (self.root / "test_pricing.py").rename(qa / "test_pricing.py")
        self.cli("panel", "register", "lib", "lib")
        self.cli("panel", "register", "qa", "tests", "--depends-on", "lib")
        for directory in (self.root, lib, qa):
            self.cli("project", "enable", root=directory)
        search, = self.cli("panel", "ask", "search", "fee", "--literal", "--all", "--brief")
        self.assertEqual("lib:pricing.py", search["next_check"][-1])
        response, = self.cli(*search["next_check"])
        child, = [r for r in response["related_panels"] if r["panel"] == "qa"]
        self.assertEqual(1, child["scan"]["files_read"])
        self.assertEqual(["test_round_trip", "test_other"], [hit["function"] for hit in child["task_tests"]])
        self.assertEqual("candidate", child["task_tests"][0]["verification_state"])
