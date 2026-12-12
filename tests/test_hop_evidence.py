"""Check where a scoped impact query stopped and how to continue across a panel."""

from pathlib import Path
import unittest
from unittest.mock import patch

from addons.mcp.wsidx_mcp import _brief_cross
from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.commands import panel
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

    def test_second_hop_hint_identifies_a_later_import_without_changing_the_reference_item(self):
        self.write("seed.py", "OTHER = 1\nFILTERS = {}\n")
        self.write("defaults.py", "from seed import OTHER\nfrom seed import FILTERS as DEFAULT_FILTERS\n")
        self.write("docs.md", "[defaults](defaults.py)\n")
        self.write("environment.py", "from defaults import BLOCK_END_STRING\n"
                   "from defaults import FILTERS\nfrom defaults import OTHER_DEFAULT\nimport defaults\n"
                   "from defaults import DEFAULT_FILTERS as configured  # the relevant name\n")
        self.write("unmatched.py", "from defaults import FILTERS\nfrom defaults import OTHER_DEFAULT\n")
        self.write("single.py", "from defaults import UNKNOWN\n")
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                self.call("project", "enable", "--storage", storage)
                [brief] = self.call("panel", "ask", "refs", ".:defaults.py", "--brief")
                [route] = brief["routes"]
                refs = {row["path"]: row for row in route["references"]}
                env = refs["environment.py"]
                self.assertEqual((env["line"], env["item"], env["count"]), (1, 2, 5))
                self.assertNotIn("count", refs["single.py"])
                for via in (None, "defaults.py"):
                    result = supplement(self.root, ".:seed.py", "impact", 10, self.panel, via=via)
                    self.assertEqual(result["state"], "ready")
                    self.assertEqual(result["reference_page"]["generation_id"], route["generation_id"])
                    affected = {row["path"]: row for row in result["affected"]}
                    self.assertEqual((affected["defaults.py"]["item"], affected["defaults.py"]["count"]), (1, 2))
                    second = affected["environment.py"]
                    self.assertEqual((second["line"], second["count"], second["via"]), (1, 5, "defaults.py"))
                    hint = second["import_hint"]
                    self.assertEqual(hint, {"state": "candidate", "name": "DEFAULT_FILTERS", "line": 5,
                                            "occurrence": 5})
                    self.assertNotIn("import_hint", affected["unmatched.py"])
                    self.assertEqual(affected["unmatched.py"]["count"], 2)
                    self.assertNotIn("count", affected["single.py"])
                _, selected = self.call("panel", "expand", "refs", route["target"],
                                        "--generation", route["generation_id"], "--item", str(env["item"]),
                                        "--occurrence", str(hint["occurrence"]))
                [position] = selected["occurrences"]
                self.assertEqual((selected["path"], selected["count"]), ("environment.py", 5))
                self.assertEqual((position["occurrence"], position["line"]), (5, 5))
                self.assertTrue(position["snippet"].startswith("from defaults import DEFAULT_FILTERS"))

    def test_discover_cross_panel_test_from_unscoped_impact(self):
        self.write("engine/seed.py", "value = 1\n")
        self.write("engine/reader.py", "from seed import value\n")
        self.write("engine/nested.py", "from reader import value\n")
        self.write("engine/notes.md", "[source](seed.py)\n")
        self.write("engine/dynamic.py", "from importlib import import_module\nmodule = import_module('seed')\n")
        self.write("quality/test_reader.py", "# public behavior\n\nfrom reader import value\n")
        self.call("panel", "register", "lib", "engine")
        self.call("panel", "register", "checks", "quality", "--depends-on", "lib")
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                for path in ("engine", "quality", "."):
                    self.call("project", "enable", "--storage", storage, root=self.root / path)
                for flags in ((), ("--graph-only",)):
                    with patch.object(panel, "anchor_candidates", wraps=panel.anchor_candidates) as lookup:
                        rows = self.call("panel", "ask", "check", "lib:seed.py", "--limit", "1", *flags)
                    looked_up = {target for call in lookup.call_args_list for entries in call.args[2].values()
                                 for target in entries}
                    self.assertEqual(looked_up, {("lib", "seed.py")})
                    plan = rows[0]["routes"][0]["cross_from_first_hops"]
                    self.assertEqual(plan["targets"], ["lib:reader.py"])
                    expanded = self.call(*plan["command"])
                    [hit] = [row["record"] for row in expanded if row.get("section") == "cross-candidate"]
                    self.assertEqual((hit["from"], hit["line"], hit["verification_state"]),
                                     ("test_reader.py", 3, "candidate"))
                    self.assertEqual(expanded[0]["routes"][0]["generation_id"], plan["generation"])
                for args in (("lib:seed.py", "--local"), ("lib:reader.py",), ("lib:typo.py",)):
                    _, rows, _ = run_cli(self.root, "panel", "ask", "check", *args)
                    self.assertNotIn("cross_from_first_hops", rows[0]["routes"][0])
                rows = self.call("panel", "ask", "check", "lib:seed.py")
                self.assertEqual(rows[0]["routes"][0]["cross_from_first_hops"]["targets"], ["lib:reader.py"])
                neighbors = {row["record"]["path"] for row in rows[1:] if row["record"].get("section") == "related"}
                self.assertEqual(neighbors, {"reader.py", "nested.py", "notes.md", "dynamic.py"})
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
                self.write("engine/reader.py", "value = 3\n")
                rows = self.call("panel", "ask", "check", "lib:seed.py")
                self.assertNotIn("cross_from_first_hops", rows[0]["routes"][0])
                self.write("engine/reader.py", "from seed import value\n")

    def test_direct_candidate_counts_and_first_hops_belong_to_each_owner(self):
        for name in ("first", "second"):
            self.write(f"{name}/__init__.py", "")
            self.write(f"{name}/seed.py", "value = 1\n")
            self.write(f"{name}/reader.py", f"from {name}.seed import value\n")
            self.call("panel", "register", name, name)
        self.write("quality/test_first.py", "from first.seed import value\n")
        self.call("panel", "register", "tests", "quality", "--depends-on", "first", "--depends-on", "second")
        for name in ("first", "second", "quality", "."):
            self.call("project", "enable", "--storage", "sqlite", root=self.root / name)
        args = ("panel", "ask", "check", "seed.py", "--to", "first", "--to", "second", "--graph-only", "--limit", "1")
        rows = self.call(*args)
        routes = {route["panel"]: route for route in rows[0]["routes"]}
        self.assertNotIn("cross_from_first_hops", routes["first"])
        impact = supplement(self.root, "first:seed.py", "impact", 1, self.panel)
        self.assertEqual(impact["cross_from_first_hops"]["targets"], ["first:reader.py"])
        plan = routes["second"]["cross_from_first_hops"]
        self.assertEqual(plan["targets"], ["second:reader.py"])
        source = self.call(*plan["command"])[0]["routes"][0]
        self.assertEqual((source["state"], source["panel"], source["generation_id"]), ("ready", "second", plan["generation"]))
        self.write("quality/test_second.py", "from second.seed import value\n")
        self.call("panel", "maintain", root=self.root / "quality")
        rows = self.call(*args)
        self.assertTrue(any(panel.get("truncated") for panel in rows[0]["related_panels"]))
        self.assertFalse(any("cross_from_first_hops" in route for route in rows[0]["routes"]))
