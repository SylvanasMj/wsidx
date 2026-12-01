"""Check where a scoped impact query stopped and how to continue across a panel."""

from pathlib import Path
import unittest

from addons.mcp.wsidx_mcp import _brief_cross
from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.workflow import supplement


class HopEvidenceTests(unittest.TestCase):
    def setUp(self):
        workspace = make_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()

    def write(self, path, content):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def call(self, *args, root=None):
        code, records, error = run_cli(root or self.root, *args)
        self.assertEqual(code, 0, (records, error))
        return records

    def panel(self, *args):
        return 0, self.call("panel", *args)

    def test_unconfirmed_and_confirmed_empty_branch_and_missing_via(self):
        self.write("model.py", "value = 1\n")
        self.write("independent.py", "value = 2\n")
        self.write("reader.py", "# model interface\nfrom model import value\n")
        self.write("plugin.py", "from importlib import import_module\nloader = import_module('model')\n")
        self.write("uses_plugin.py", "import plugin\n")
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                self.call("project", "enable", "--storage", storage)
                self.write("new.py", "pass\n")
                for via, expected in (("independent.py", "via-located-no-verified-import"),
                                      ("typo.py", "via-not-located"), ("new.py", "via-located-unindexed")):
                    result = supplement(self.root, ".:model.py", "impact", 1, self.panel, via=via)
                    self.assertEqual(result["state"], "ready")
                    self.assertEqual(result["first_hop"]["state"], expected)
                    self.assertEqual(result["affected"], [])
                    self.assertNotIn("local_second_hops", result["first_hop"])
                    self.assertNotIn("cross_from_first_hops", result)
                result = supplement(self.root, ".:model.py", "impact", 1, self.panel, via="reader.py")
                self.assertEqual(result["first_hop"]["state"], "verified-import")
                self.assertEqual((result["first_hop"]["line"], result["first_hop"]["local_second_hops"]), (2, 0))
                self.assertEqual(result["affected"][0]["path"], "reader.py")
                dynamic = supplement(self.root, ".:model.py", "impact", 1, self.panel, via="plugin.py")
                self.assertEqual(dynamic["first_hop"]["state"], "indexed-reference-only")
                self.assertEqual(dynamic["first_hop"]["form"], "python-dynamic-import")
                self.assertEqual(dynamic["first_hop"]["line"], 2)
                self.assertNotIn("local_second_hops", dynamic["first_hop"])
                (self.root / "new.py").unlink()

    def test_discover_cross_panel_test_from_unscoped_impact(self):
        self.write("engine/seed.py", "value = 1\n")
        self.write("engine/reader.py", "from seed import value\n")
        self.write("quality/test_reader.py", "# public behavior\n\nfrom reader import value\n")
        self.call("panel", "register", "lib", "engine")
        self.call("panel", "register", "checks", "quality", "--depends-on", "lib")
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                for path in ("engine", "quality", "."):
                    self.call("project", "enable", "--storage", storage, root=self.root / path)
                for via in (None, "reader.py"):
                    result = supplement(self.root, "lib:seed.py", "impact", 1, self.panel, via=via)
                    next_step = result["cross_from_first_hops"]
                    self.assertEqual(next_step["tool"], "expand_evidence")
                    [target] = next_step["targets"]
                    self.assertEqual(target, "lib:reader.py")
                    args = next_step["arguments"]
                    self.assertEqual((args["view"], args["format"]), ("cross", "brief"))
                    rows = self.call("panel", "expand", args["view"], target, "--generation", args["generation"])
                    result = _brief_cross(target, args["generation"], rows, 1)
                    [hit] = result["locations"]
                    self.assertEqual((hit["path"], hit["line"], hit["verification_state"]),
                                     ("quality/test_reader.py", 3, "candidate"))
                    self.assertFalse(result["partial"] or result["truncated"])
                    self.assertTrue(result["sources"][0]["generation_id"])
                    self.assertNotIn("snippet", hit)
