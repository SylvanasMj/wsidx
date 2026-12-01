"""Regression tests for the Windows workspace I/O paths."""

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.workflow import literal_locations


@unittest.skipUnless(os.name == "nt", "Windows filesystem behavior")
class WindowsPathTests(unittest.TestCase):
    def call(self, root, *args):
        code, records, stderr = run_cli(root, *args)
        self.assertEqual(0, code, (args, records, stderr))
        self.assertTrue(records)
        return records

    def test_deep_workspace_build_query_expand_and_update(self):
        prefix = "\\\\?\\"
        with tempfile.TemporaryDirectory(prefix="wsidx-deep-", dir=prefix + tempfile.gettempdir()) as temp:
            for depth in (210, 340):
                for storage in ("jsonl", "sqlite"):
                    with self.subTest(depth=depth, storage=storage):
                        root = Path(temp) / f"{depth}-{storage}"
                        while len(str(root)) - len(prefix) < depth:
                            root /= "工作区 # 50% " + "depth" * 7
                        root.mkdir(parents=True)
                        normal = Path(str(root)[len(prefix):])
                        (root / "pricing.py").write_bytes(b"def total():\n    return 1\n")
                        line = b"from pricing import total\n"
                        (root / "checkout.py").write_bytes(line)

                        report, = self.call(normal, "project", "enable", "--storage", storage)
                        self.assertEqual("baseline-ready", report["state"])
                        self.assertEqual(str(normal), report["root"])
                        self.assertEqual("complete", report["baseline_integrity"])
                        pointer = root / ".wsidx" / "CURRENT.json"
                        before = json.loads(pointer.read_bytes())
                        page, = self.call(normal, "panel", "ask", "refs", "pricing.py", "--brief")
                        route, = page["routes"]
                        reference, = route["references"]
                        self.assertEqual(("checkout.py", 1), (reference["path"], reference["line"]))
                        _, evidence = self.call(
                            normal, "panel", "expand", "refs", route["target"],
                            "--generation", route["generation_id"], "--item", str(reference["item"]),
                            "--occurrence", "1")
                        self.assertEqual(line.decode().strip(), evidence["occurrences"][0]["snippet"])

                        (root / "rebate.py").write_bytes(line)
                        updated, = self.call(normal, "project", "update", "rebate.py")
                        self.assertEqual("updated", updated["state"])
                        self.assertEqual(["rebate.py"], updated["audit"]["analyzed_sources"])
                        self.assertEqual(len(line), updated["audit"]["source_bytes_read"])
                        self.assertNotEqual(route["generation_id"], updated["audit"]["generation_id"])
                        if storage == "sqlite":
                            self.assertEqual(before, json.loads(pointer.read_bytes()))
                        renewed, = self.call(normal, "panel", "ask", "refs", "pricing.py", "--brief")
                        self.assertEqual({("checkout.py", 1), ("rebate.py", 1)}, {
                            (row["path"], row["line"]) for row in renewed["routes"][0]["references"]})

    def test_shallow_workspace_observes_and_updates_a_long_source_path(self):
        prefix = "\\\\?\\"
        with tempfile.TemporaryDirectory(prefix="wsidx-nested-", dir=prefix + tempfile.gettempdir()) as temp:
            root = Path(temp[len(prefix):])
            (root / "pricing.py").write_bytes(b"def total():\n    return 1\n")
            folder = Path("docs")
            while len(str(root / folder)) < 320:
                folder /= "nested" * 8
            path = (folder / "usage.md").as_posix()
            extended = Path(temp) / path
            extended.parent.mkdir(parents=True)
            extended.write_bytes(b"See pricing.py\n")

            report, = self.call(root, "project", "enable", "--storage", "sqlite")
            self.assertEqual("complete", report["baseline_integrity"])
            page, = self.call(root, "panel", "ask", "refs", "pricing.py", "--brief")
            route, = page["routes"]
            self.assertNotIn("freshness", route)
            reference, = route["references"]
            self.assertEqual(path, reference["path"])

            extended.write_bytes(b"See the pricing.py module\n")
            stale, = self.call(root, "panel", "ask", "refs", "pricing.py", "--brief")
            self.assertEqual("stale", stale["routes"][0]["freshness"])
            updated, = self.call(root, "project", "update", path)
            self.assertEqual([path], updated["audit"]["analyzed_sources"])
            fresh, = self.call(root, "panel", "ask", "refs", "pricing.py", "--brief")
            self.assertNotIn("freshness", fresh["routes"][0])

    @unittest.skipUnless(shutil.which("rg"), "ripgrep is unavailable")
    def test_ripgrep_can_search_a_deep_workspace(self):
        prefix = "\\\\?\\"
        with tempfile.TemporaryDirectory(prefix="wsidx-deep-", dir=prefix + tempfile.gettempdir()) as temp:
            root = Path(temp)
            while len(str(root)) < 340:
                root /= "工作区 # 50% " + "depth" * 7
            root.mkdir(parents=True)
            (root / "location.txt").write_bytes(b"first\nneedle\n")
            (root / "ignored.txt").write_bytes(b"needle\n")
            (root / ".wsidxignore").write_bytes(b"ignored.txt\n")
            result = literal_locations(Path(str(root)[len(prefix):]), "needle", 10)
            self.assertEqual(1, result["total"])
            self.assertEqual([{"path": "location.txt", "line": 2, "target": ".:location.txt"}],
                             result["locations"])

    def test_cmd_file_can_be_read_in_a_reported_directory(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as temp:
                root = Path(temp)
                (root / "scripts").mkdir()
                script = root / "scripts" / "build.cmd"
                script.write_bytes(b"@echo before\r\n")
                self.call(root, "project", "enable", "--storage", storage)
                data = b"@echo after the change\r\n"
                script.write_bytes(data)
                report, = self.call(root, "project", "update", "scripts")
                self.assertEqual("updated", report["state"])
                self.assertEqual(["scripts"], report["audit"]["directory_scans"])
                self.assertEqual(["scripts/build.cmd"], report["audit"]["analyzed_sources"])
                self.assertEqual(len(data), report["audit"]["source_bytes_read"])
                unchanged, = self.call(root, "project", "update", "scripts/build.cmd")
                self.assertEqual("unchanged", unchanged["state"])
