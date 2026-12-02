"""Black-box checks for bounded content search and a generation-pinned CLI handoff."""

import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from test_project_assist import word_package
from wsidx_core.content_readers import AnalysisModules


class ContentRouteTests(unittest.TestCase):
    def cli(self, root, *argv, code=0):
        actual, rows, diagnostics = run_cli(root, *argv)
        self.assertEqual(code, actual, (argv, rows, diagnostics))
        return rows

    def test_content_scope_and_unrouted_topic(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as temp:
                root = Path(temp)
                child = root / "lib"
                child.mkdir()
                token = "sprite_state_731"
                (root / "game.js").write_bytes(b"// entry\r\n// setup\r" + token.encode() + b"\n")
                (child / "game.js").write_text(token + "\n")
                self.cli(root, "panel", "register", "lib", "lib", "--topic", token)
                unavailable, = self.cli(root, "panel", "ask", "search", token, "--content", "--brief", code=2)
                self.assertIn("未执行正文搜索", unavailable["message"])
                for directory in (root, child):
                    self.cli(directory, "project", "enable", "--storage", storage)

                search = ("panel", "ask", "search", token, "--content")
                before = AnalysisModules.read
                reads = []

                def observed(modules, path, *args, **kwargs):
                    reads.append(Path(path).resolve())
                    return before(modules, path, *args, **kwargs)

                with patch.object(AnalysisModules, "read", observed):
                    first, = self.cli(root, *search, "--brief")
                self.assertEqual([root / "game.js"], reads)
                route, = first["routes"]
                self.assertEqual(("root", ".", 1), (first["route_by"], route["panel"], route["content_scanned"]))
                self.assertEqual([{"path": "game.js", "line": 3, "term": token}], route["matches"])
                full = self.cli(root, *search)
                self.assertEqual(route["matches"][0], full[0]["routes"][0]["first_match"])
                self.assertEqual(3, full[-1]["record"]["matched_by"][0]["content_line"])
                expanded, = self.cli(root, *first["hint"])
                self.assertEqual({".": 3, "lib": 1}, {r["panel"]: r["matches"][0]["line"] for r in expanded["routes"]})
                scoped, = self.cli(root, *search, "--topic", token, "--brief")
                self.assertEqual(["lib"], [r["panel"] for r in scoped["routes"]])
                unrouted, = self.cli(root, *search, "--topic", "unregistered", code=2)
                self.assertFalse(unrouted["matched"])
                self.assertEqual([], unrouted["routes"])
                self.assertIn("未执行正文搜索", unrouted["message"])
                retried, = self.cli(root, *unrouted["hint"])
                self.assertEqual(["."], [r["panel"] for r in retried["routes"]])

    def test_only_literal_source_evidence_has_a_line(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "unique_filename.js").write_text("EMPTY\n")
            word_package(root / "guide.docx", "unique_filename")
            (root / "texture.png").write_bytes(b"\x00")
            self.cli(root, "project", "enable", "--storage", "sqlite")
            args = ("panel", "ask", "search", "unique_filename", "--content", "--brief")
            full, = self.cli(root, *args)
            route, = full["routes"]
            self.assertEqual({"guide.docx", "unique_filename.js"}, {m["path"] for m in route["matches"]})
            self.assertTrue(all("line" not in m for m in route["matches"]))
            self.assertEqual(1, route["content_unavailable"]["opaque"])
            limited, = self.cli(root, *args, "--limit", "1")
            self.assertTrue(limited["routes"][0]["truncated"])
            self.assertEqual(2, limited["routes"][0]["total_before_limit"])
            with patch("wsidx_core.search.DEFAULT_CONTENT_CAP_MB", 4 / (1024 * 1024)):
                capped, = self.cli(root, *args)
            self.assertEqual(1, capped["routes"][0]["content_prefix_only"])

    def test_single_route_offers_a_working_refs_pipe(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "seed.py").write_text("value = 0\n")
            (root / "main.py").write_text("import seed\n")
            self.cli(root, "project", "enable", "--storage", "sqlite")
            found, = self.cli(root, "panel", "ask", "refs", ".:seed.py", "--brief")
            with patch("sys.stdin", io.StringIO(json.dumps(found))):
                rows = self.cli(root, *found["expand_from_stdin"])
            row, = [record for record in rows if record.get("occurrences")]
            self.assertEqual(("main.py", 1), (row["path"], row["occurrences"][0]["line"]))
            empty, = self.cli(root, "panel", "ask", "refs", ".:main.py", "--brief")
            self.assertNotIn("expand_from_stdin", empty)
