"""Regression cases from a maintainer's first encounter with the public release."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli


class MaintainerInteraction(unittest.TestCase):
    def test_brief_scopes_entries_lookup_and_pipe(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "runner.cmd").write_text("@python runner.py")
            (root / "runner.py").write_text("import lib.worker\nimport lib.worker\n")
            lib = root / "lib"
            lib.mkdir()
            (lib / "__init__.py").touch()
            (lib / "worker.py").write_text("value = 1\n")
            (root / "also.py").write_text("import lib.worker\n")
            self.assertEqual(0, run_cli(root, "project", "enable", "--storage", "sqlite")[0])
            code, rows, _ = run_cli(root, "panel", "ask", "context", "--to", ".", "--brief")
            self.assertEqual(0, code)
            self.assertIn("runner.py", rows[0]["routes"][0]["overview"]["entry-name"]["paths"])
            _, rows, _ = run_cli(root, "panel", "ask", "search", "worker.py", "--exact", "--brief")
            self.assertEqual(["lib/worker.py"], rows[0]["routes"][0]["paths"])
            (root / "new.py").write_text("import lib.worker\n")
            _, rows, _ = run_cli(root, "panel", "ask", "refs", "lib/worker.py", "--brief")
            brief = rows[0]
            route = brief["routes"][0]
            self.assertEqual("not-checked", route["new_paths"])
            item = next(r["item"] for r in route["references"] if r["path"] == "runner.py")
            def expand(brief):
                with patch("sys.stdin", io.StringIO(json.dumps(brief))):
                    return run_cli(root, "panel", "expand", "refs", "-", "--item", str(item), "--occurrence", "2")
            code, selected, stderr = expand(brief)
            self.assertEqual(0, code, selected)
            self.assertNotIn("--limit", stderr)
            self.assertEqual("indexed-snippet", selected[0]["text_form"])
            self.assertNotIn("truncated", selected[0]["routes"][0])
            self.assertEqual(2, selected[1]["occurrences"][0]["line"])
            self.assertEqual(2, expand(dict(brief, routes=[route, route]))[0])
            self.assertEqual(0, run_cli(root, "project", "update", "new.py")[0])
            self.assertNotEqual(0, expand(brief)[0])

    def test_behavior_candidate_without_import_edge(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "runner.py").write_text('print("reported-field")\n')
            (root / "test_cli.py").write_text('# assert unused == "reported-field"\n'
                                             'def test_cli():\n    assert run() == "reported-field"\n')
            self.assertEqual(0, run_cli(root, "build")[0])
            code, rows, _ = run_cli(root, "check", "runner.py")
            self.assertEqual(0, code)
            hint, = (r for r in rows if r.get("section") == "behavior-test")
            self.assertEqual(("test_cli.py", "candidate", [{"line": 3, "literal": "reported-field"}]),
                             (hint["path"], hint["verification_state"], hint["assertions"]))
            self.assertEqual("not-requested", rows[0]["test_execution"])
            _, rows, _ = run_cli(root, "check", "runner.py", "--graph-only")
            self.assertFalse(any(r.get("section") == "behavior-test" for r in rows))

    @unittest.skipUnless(os.name == "nt", "Windows process cwd")
    def test_deep_validation_reads_writes_and_counts_a_report_at_project_root(self):
        from wsidx_core.filesystem_paths import long_path
        from wsidx_core.validation import run_validation

        with tempfile.TemporaryDirectory() as scratch:
            base = Path(long_path(scratch))
            root = base.joinpath(*(["long-directory" * 4] * 6))
            root.mkdir(parents=True)
            marker, report = root / "marker", root / "suite.xml"
            marker.write_text("expected")
            try:
                program = ("from pathlib import Path\nassert Path('marker').read_text() == 'expected'\n"
                           "Path('suite.xml').write_text('<testsuite><testcase/></testsuite>')")
                result = run_validation(root, [sys.executable, "-c", program], 10, "suite.xml")
                self.assertEqual("passed", result["state"], result)
                self.assertEqual(1, result["test_evidence"]["executed"])
            finally:
                report.unlink(missing_ok=True)
                marker.unlink()
                while root != base:
                    root.rmdir()
                    root = root.parent
