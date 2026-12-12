"""Content coverage describes the selected files, even if the hit list is short."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.content_readers import AnalysisModules


class CoverageDetailTests(unittest.TestCase):
    def cli(self, root, *args):
        code, records, errors = run_cli(root, *args)
        self.assertEqual(0, code, (args, records, errors))
        return records[0]

    def test_panel_distinguishes_unreadable_files_from_python_with_one_read_per_file(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as temp:
                root = Path(temp)
                qa = root / "tests"
                qa.mkdir()
                (root / "source.py").write_text("needle = True\n")
                for i in range(12):
                    (qa / f"test_{i}.py").write_text("needle = True\n")
                for family in ("manylinux", "musllinux"):
                    (qa / family).mkdir()
                    for i in range(7):
                        (qa / family / f"sample_{i}").write_bytes(b"\0")
                (qa / ".git").mkdir()
                (qa / ".git" / "excluded.py").write_bytes(b"\0")
                self.cli(root, "panel", "register", "qa", "tests")
                for folder in (root, qa):
                    self.cli(folder, "project", "enable", "--storage", storage)

                args = ("panel", "ask", "search", "needle", "--content", "--all", "--limit", "1")
                with patch.object(AnalysisModules, "read", autospec=True, side_effect=AnalysisModules.read) as read:
                    reply = self.cli(root, *args, "--brief")
                paths = [Path(call.args[1]).resolve() for call in read.call_args_list]
                self.assertEqual(27, len(set(paths)))
                self.assertEqual(27, len(paths))
                self.assertNotIn("excluded.py", str(reply))
                local, route = reply["routes"]
                self.assertNotIn("content_by_extension", local)
                self.assertTrue(route["truncated"])
                self.assertEqual("incomplete", route["baseline_integrity"])
                self.assertEqual({"unreadable": 14}, route["content_unavailable"])
                expected = {".py": {"scanned": 12, "unavailable": 0},
                            "no_extension": {"scanned": 0, "unavailable": 14}}
                self.assertEqual(expected, route["content_by_extension"])
                compact = self.cli(root, *args, "--compact")
                self.assertEqual(expected, compact["routes"][1]["content_by_extension"])
                missing = self.cli(qa, "search", "missing", "--literal", "--brief")
                self.assertEqual(expected, missing["content_by_extension"])

    def test_current_reads_and_index_integrity_are_independent(self):
        with make_workspace() as temp:
            root = Path(temp)
            source = root / "source.py"
            source.write_bytes(b"\0")
            self.cli(root, "project", "enable")
            source.write_bytes(b"target = 10")
            args = ("search", "target", "--literal", "--brief")
            reply = self.cli(root, *args)
            self.assertEqual("incomplete", reply["baseline_integrity"])
            self.assertNotIn("content_by_extension", reply)
            with patch("wsidx_core.search.DEFAULT_CONTENT_CAP_MB", 6 / (1024 * 1024)):
                capped = self.cli(root, *args)
            self.assertEqual({".py": {"scanned": 1, "unavailable": 0, "prefix_only": 1}},
                             capped["content_by_extension"])

    def test_mixed_failures_and_prefix_counts_respect_query_filters(self):
        with make_workspace() as temp:
            root = Path(temp)
            incoming = root / "src"
            incoming.mkdir()
            (root / "other.py").write_bytes(b"\0")
            (incoming / "broken.PY").write_bytes(b"\0")
            (incoming / "ok.py").write_bytes(b"needle")
            (incoming / "guide").write_bytes(b"ok")
            (incoming / "icon.png").write_bytes(b"\0")
            self.cli(root, "project", "enable")
            args = ("search", "needle", "--literal", "--scope", "src", "--brief")
            with patch("wsidx_core.search.DEFAULT_CONTENT_CAP_MB", 4 / (1024 * 1024)):
                reply = self.cli(root, *args)
            self.assertEqual({"opaque": 1, "unreadable": 1}, reply["content_unavailable"])
            self.assertEqual((2, 1, []), (reply["content_scanned"], reply["content_prefix_only"], reply["matches"]))
            self.assertEqual({".py": {"scanned": 1, "unavailable": 1, "unreadable": 1, "prefix_only": 1},
                              ".png": {"scanned": 0, "unavailable": 1},
                              "no_extension": {"scanned": 1, "unavailable": 0}}, reply["content_by_extension"])
            filtered = self.cli(root, *args, "--kind", "code")
            self.assertEqual({".py": {"scanned": 1, "unavailable": 1}}, filtered["content_by_extension"])
            self.assertNotIn("content_by_extension", self.cli(root, *args, "--kind", "binary"))
            self.assertNotIn("content_by_extension", self.cli(root, "search", "needle"))

    def test_extension_overflow_preserves_totals_and_the_matching_source_type(self):
        with make_workspace() as temp:
            root = Path(temp)
            for ext in ["sh", "js", "go", "rb", "unusually_long_suffix", *(f"x{i}" for i in range(40))]:
                (root / f"sample.{ext}").write_bytes(b"\0")
            (root / "match.py").write_text("target = True\n")
            self.cli(root, "project", "enable")
            reply = self.cli(root, "search", "target", "--literal", "--brief")
            groups = reply["content_by_extension"]
            self.assertLessEqual(len(groups), 5)
            self.assertNotIn("unusually_long_suffix", str(groups))
            self.assertEqual({"scanned": 1, "unavailable": 0}, groups[".py"])
            self.assertGreater(groups["other_code"]["unavailable"], 0)
            self.assertEqual(45, sum(group["unavailable"] for group in groups.values()))
            self.assertEqual(1, sum(group["scanned"] for group in groups.values()))
