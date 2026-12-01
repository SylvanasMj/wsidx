"""Keep MCP's reusable panel parser equivalent to independent CLI requests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import cli
from wsidx_core.report import collect_records


class PanelParserTests(unittest.TestCase):
    def test_reused_parser_isolates_requests_limits_errors_and_targets(self):
        parser = cli.build_parser(include_tune=False, include_project=False)
        with make_workspace() as temp:
            root = Path(temp)
            (root / "seed.py").write_text("X = 1\n")
            (root / "a.py").write_text("import seed\n")
            (root / "b.py").write_text("import seed\n")
            self.assertEqual(0, run_cli(root, "project", "enable", "--storage", "sqlite")[0])

            def call(args, built=None):
                with collect_records() as records:
                    code = cli.main(["--root", str(root), "panel", *args], parser=built)
                return code, records

            first = ("ask", "--brief", "--to=.", "--limit=1", "--", "refs", "seed.py")
            all_refs = ("ask", "--brief", "--", "refs", ".:seed.py")
            other = ("ask", "--brief", "--all", "--exact", "--", "search", "b.py")
            calls = [first, other, all_refs]
            expected = [call(args) for args in calls]
            routes = [records[0]["routes"][0] for code, records in expected if code == 0]
            self.assertEqual(3, len(routes), expected)
            self.assertEqual([1, 2], [len(routes[i]["references"]) for i in (0, 2)])
            self.assertEqual(["b.py"], routes[1]["paths"])

            mistakes = []
            for built in (None, parser):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stderr(err), redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                    call(("ask", "--limit=bad", "--", "refs", ".:seed.py"), built)
                mistakes.append((caught.exception.code, out.getvalue(), err.getvalue()))
            self.assertEqual(mistakes[0], mistakes[1])
            self.assertEqual((2, ""), mistakes[1][:2])
            self.assertIn("--limit", mistakes[1][2])

            with patch.object(cli, "build_parser", side_effect=AssertionError("unexpected rebuild")):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda args: call(args, parser), calls * 4))
            self.assertEqual(expected * 4, results)
