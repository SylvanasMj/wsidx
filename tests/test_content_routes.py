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

    def test_multiple_words_choose_joint_evidence_before_partial_matches(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as temp:
                root = Path(temp)
                sources = {"a.py": b"def alone(): pass\n",
                           "b.py": b"def other(): pass\nreturn tally()\n",
                           "c.py": b"def other(): pass\r\ndef    tally(): pass\n",
                           "z.py": b"Undefined\r\ntally()\rdef tally(): pass\n"}
                for name, data in sources.items():
                    (root / name).write_bytes(data)
                self.cli(root, "project", "enable", "--storage", storage)
                search = ("panel", "ask", "search", "def tally", "--content")
                read = AnalysisModules.read
                with patch.object(AnalysisModules, "read", autospec=True, side_effect=read) as observed:
                    brief, = self.cli(root, *search, "--brief")
                self.assertCountEqual(sources, [Path(call.args[1]).name for call in observed.call_args_list])
                route, = brief["routes"]
                self.assertEqual([("z.py", 3, "def tally"), ("c.py", 2, "tally"), ("b.py", 2, "tally"),
                                  ("a.py", 1, "def")],
                                 [(m["path"], m["line"], m["term"]) for m in route["matches"]])
                self.assertEqual(["def"], route["matches"][1]["same_line"])
                self.assertNotIn("same_line", route["matches"][2])
                full = self.cli(root, *search, "--limit", "1")
                self.assertEqual(route["matches"][0], full[0]["routes"][0]["first_match"])
                self.assertEqual([1, 2], [m["content_line"] for m in full[2]["record"]["matched_by"]])
                reverse, = self.cli(root, "panel", "ask", "search", "tally def", "--content", "--brief")
                self.assertEqual({"c.py", "z.py"}, {m["path"] for m in reverse["routes"][0]["matches"][:2]})

    def test_phrase_boundary_breaks_ties_without_hiding_prefixes(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "a.py").write_text("def compute_tax(): pass\n")
            (root / "z.py").write_text("def compute2(): pass\ndef compute(): pass\n")
            self.cli(root, "project", "enable", "--storage", "sqlite")
            args = ("panel", "ask", "search", "def compute", "--brief")
            found, = self.cli(root, *args, "--content")
            first, second = found["routes"][0]["matches"]
            self.assertEqual({"path": "z.py", "line": 2, "term": "def compute"}, first)
            self.assertEqual(("a.py", 1, True), (second["path"], second["line"], second["partial_word"]))
            verbatim, = self.cli(root, *args, "--literal")
            self.assertEqual([1, 1], [match["line"] for match in verbatim["routes"][0]["matches"]])

    def test_literal_and_all_terms_are_independent_of_panel_scope(self):
        with make_workspace() as temp:
            root = Path(temp)
            child = root / "pkg"
            child.mkdir()
            (root / "x.js").write_text("function compute() {}\n")
            (root / "y.js").write_text("function Compute() {}\n")
            (root / "z.js").write_text("function noop() {}\n")
            (child / "entry.js").write_text("function\ncompute() {}\n")
            self.cli(root, "panel", "register", "pkg", "pkg")
            for path in (root, child):
                self.cli(path, "project", "enable", "--storage", "sqlite")
            phrase = "function compute"
            args = ("panel", "ask", "search", phrase, "--brief")
            for flags, expected in ((("--literal",), [1, 0]), (("--content", "--all-terms"), [2, 1]),
                                    (("--content",), [3, 1])):
                result, = self.cli(root, *args, *flags)
                via_hint, = self.cli(root, *result["hint"])
                self.assertEqual(expected, [len(route["matches"]) for route in via_hint["routes"]])
                self.assertEqual(via_hint, self.cli(root, *args, *flags, "--all")[0])
            header, hit = self.cli(root, "search", phrase, "--literal")
            self.assertEqual(("LITERAL", False, ["content"], "x.js"),
                             (header["mode"], header["fuzzy"], header["fields"], hit["path"]))
            self.assertEqual(0, self.cli(root, "search", "FUNCTION compute", "--literal")[0]["hits"])
            for flag in ("--all", "--all-terms"):
                self.assertEqual(2, self.cli(root, "search", phrase, flag, "--content")[0]["hits"])
            for argv in (("search", phrase, "--literal", "--exact"), ("search", " ", "--literal"),
                         ("search", phrase, "--literal", "--field", "path"),
                         (*args, "--literal", "--all-terms"), ("check", "x.js", "--graph-only", "--task", "x")):
                with self.assertRaises(SystemExit):
                    run_cli(root, *argv)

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
