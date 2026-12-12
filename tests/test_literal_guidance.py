"""A literal result can guide selection while keeping its page and scope clear."""

import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from addons.mcp.wsidx_mcp import build_server
from test_correctness_milestone import run_cli
from wsidx_core import workflow


class LiteralGuidanceTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()

    def write(self, path, source="urlencode\n"):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")

    def fake_rg(self, records):
        def run(argv, *, stdout, **kwargs):
            self.assertNotIn("--sort", argv)
            for record in records:
                stdout.write(json.dumps(record).encode() + b"\n")
            return SimpleNamespace(returncode=0)

        return mock.patch.object(workflow.subprocess, "run", side_effect=run)

    def match(self, path, line=1, text="urlencode private marker"):
        return {"type": "match", "data": {"path": {"text": path}, "line_number": line,
                                         "lines": {"text": text}}}

    def query(self, limit):
        with mock.patch.object(workflow.shutil, "which", return_value="rg"):
            return workflow.literal_locations(self.root, "urlencode", limit, check_hint=True)

    def test_jinja_match_orders_keep_page_and_find_same_candidate(self):
        by_file = {"CHANGES.rst": (125, 659, 699, 754), "docs/templates.rst": (1883,),
                   "src/jinja2/ext.py": (629,), "src/jinja2/filters.py": (147, 153, 1867),
                   "tests/test_filters.py": (691, 693)}
        for path in by_file:
            self.write(path)
        for panel, path in (("lib", "src/jinja2"), ("qa", "tests")):
            code, rows, diagnostics = run_cli(self.root, "panel", "register", panel, path)
            self.assertEqual(code, 0, (rows, diagnostics))
        paths = list(by_file)
        orders = [base[i:] + base[:i] for base in (paths, paths[::-1]) for i in range(len(paths))]
        for order in orders:
            with self.subTest(order=order):
                expected = [(path, line) for path in order for line in by_file[path]][:8]
                with self.fake_rg(self.match(path, line) for path in order for line in by_file[path]) as run:
                    result = self.query(8)
                run.assert_called_once()
                self.assertEqual(expected, [(loc["path"], loc["line"]) for loc in result["locations"]])
                self.assertTrue(result["truncated"])
                self.assertNotIn("total", result)
                self.assertNotIn("private marker", json.dumps(result))
                hint = result["check_hint"]
                self.assertEqual("candidate", hint["verification_state"])
                self.assertEqual("filename-pair", hint["method"])
                self.assertEqual("lib:filters.py", hint["source"]["target"])
                self.assertEqual("qa:test_filters.py", hint["test"]["target"])
                self.assertFalse(hint["sample_limited"])
                for role, path in (("source", "src/jinja2/filters.py"), ("test", "tests/test_filters.py")):
                    self.assertEqual(path in {p for p, _ in expected}, hint[role]["shown"])

    @unittest.skipUnless(shutil.which("rg"), "ripgrep unavailable")
    def test_exclusions_and_same_name_candidates(self):
        self.write(".wsidxignore", "ignored-wsidx/\n")
        self.write(".ignore", "ignored-rg/\n")
        for file in ("actual/filters.py", "tests/test_filters.py", "ignored-wsidx/filters.py",
                     "ignored-rg/filters.py", "node_modules/filters.py"):
            self.write(file)
        result = workflow.literal_locations(self.root, "urlencode", 1, check_hint=True)
        self.assertTrue(result["truncated"])
        self.assertEqual(".:actual/filters.py", result["check_hint"]["source"]["target"])
        self.assertNotIn("ignored-", json.dumps(result))
        self.assertNotIn("node_modules", json.dumps(result))
        self.write("other/filters.py")
        result = workflow.literal_locations(self.root, "urlencode", 1, check_hint=True)
        self.assertEqual("matched-test-file", result["check_hint"]["method"])
        self.assertEqual(".:tests/test_filters.py", result["check_hint"]["test"]["target"])
        self.assertNotIn("source", result["check_hint"])

    def test_lookahead_limits_candidate_records_files_and_bytes(self):
        self.write("test_filters.py", "urlencode\nurlencode\n")
        self.write("filters.py")
        first = [self.match("test_filters.py"), self.match("test_filters.py", 2)]
        fillers = {
            "records": [{"type": "end"}] * workflow._LITERAL_LOOKAHEAD_RECORDS,
            "files": [self.match(f"missing{i}.py") for i in range(workflow._LITERAL_LOOKAHEAD_FILES + 1)],
            "bytes": [self.match("filters.py", text="x" * workflow._LITERAL_LOOKAHEAD_BYTES)],
        }
        for kind, padding in fillers.items():
            with self.subTest(kind=kind):
                with self.fake_rg([*first, *padding, self.match("filters.py")]) as run:
                    result = self.query(1)
                run.assert_called_once()
                self.assertEqual("matched-test-file", result["check_hint"]["method"])
                self.assertTrue(result["check_hint"]["sample_limited"])
                self.assertTrue(result["truncated"])

    @unittest.skipUnless(find_spec("mcp") and shutil.which("rg"), "optional MCP add-on or ripgrep unavailable")
    def test_mcp_response_preserves_both_followups_without_a_limit_loop(self):
        from mcp.client import Client

        self.write("filters.py", "urlencode distinct secret\n" * 118)
        self.write("test_filters.py", "urlencode test secret\n")

        async def verify():
            async with Client(build_server(self.root)) as client:
                for limit in (8, 99, 100, 101, 120):
                    with self.subTest(limit=limit):
                        response = await client.call_tool("workspace_workflow", {
                            "search": "literal", "query": "urlencode", "limit": limit,
                        })
                        self.assertFalse(response.is_error, response)
                        result = json.loads(response.content[0].text)
                        primary = result["primary"]
                        self.assertEqual("workspace-tree", primary["search_scope"]["mode"])
                        self.assertNotIn("secret", json.dumps(result))
                        self.assertEqual(".:filters.py", result["next_check"]["query"])
                        self.assertEqual("candidate", result["next_check_basis"]["verification_state"])
                        if limit < 100:
                            self.assertEqual(min(limit * 3, 100), result["next_search"]["limit"])
                        else:
                            self.assertNotIn("next_search", result)
                        if limit < 119:
                            self.assertTrue(primary["truncated"])
                            self.assertNotIn("total", primary)
                            self.assertEqual(limit >= 100, "next_search_hint" in result)
                        else:
                            self.assertFalse(primary["truncated"])
                            self.assertEqual(119, primary["total"])
                            self.assertNotIn("next_search_hint", result)

        asyncio.run(verify())
