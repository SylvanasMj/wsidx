"""Regression tests for the optional MCP workspace query routes."""

from pathlib import Path
import shutil
import unittest
from unittest import mock

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.cli import main
from wsidx_core.report import collect_records
from wsidx_core import workflow
from wsidx_core.workflow import literal_locations, locate, supplement


class WorkspaceWorkflowTests(unittest.TestCase):
    def setUp(self):
        workspace = make_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.write("core.py", "def price():\n    return 100\n")
        self.write("callers.py", "from core import price\n")
        self.write("test_price.py", "import callers\n")

    def write(self, path, source):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")

    def cli(self, *arguments, root=None):
        exit_code, records, diagnostics = run_cli(root or self.root, *arguments)
        self.assertEqual(0, exit_code, (records, diagnostics))
        return records

    def panel(self, *arguments):
        with collect_records() as records:
            code = main([f"--root={self.root}", "panel", *arguments])
        return code, records

    def test_explicit_path_uses_live_filesystem_and_respects_panel_ownership(self):
        self.write("sales/rule.py", "price = 12\n")
        self.write("sales/.wsidxignore", "local.py\n")
        self.write("sales/local.py", "price = 0\n")
        self.cli("panel", "register", "order", "sales")

        def unexpected_index(*args):
            self.fail(args)

        for query in ("sales/rule.py", "order:rule.py"):
            first = locate(self.root, query, 3, unexpected_index)
            self.assertEqual("filesystem", first["engine"])
            self.assertEqual([{"path": "sales/rule.py", "target": "order:rule.py"}], first["locations"])
        self.assertFalse(locate(self.root, "order:local.py", 3, unexpected_index)["locations"])
        with self.assertRaises(ValueError):
            locate(self.root, ".:sales/rule.py", 3, unexpected_index)

    def test_basename_reports_ambiguity_with_and_without_index(self):
        self.write("legacy/core.py", "price = 0\n")
        result = locate(self.root, "core.py", 1, self.panel)
        self.assertEqual("filesystem", result["engine"])
        self.assertTrue(result["truncated"])
        self.assertEqual(2, result["total"])
        for storage, engine in (("jsonl", "wsidx"), ("sqlite", "sqlite")):
            with self.subTest(storage=storage):
                self.cli("project", "enable", "--storage", storage)
                result = locate(self.root, "core.py", 1, self.panel)
                self.assertEqual((engine, storage), (result["engine"], result["index_storage"]))
                self.assertEqual("not-checked", result["new_paths"])
                self.assertTrue(result["truncated"])
                self.assertEqual(2, result["total"])

    def test_current_directory_paths_keep_exact_ownership(self):
        self.write("nested/settings.json", "{}")
        self.write("nested/deeper/settings.json", "{}")
        self.write("other/settings.json", "{}")
        self.write("other/only.json", "{}")
        self.write("settings.json", "{}")
        self.write("root-guide.md", "[root](./settings.json)")
        self.cli("panel", "register", "child", "nested")
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                for root in (self.root, self.root / "nested"):
                    self.cli("project", "enable", "--storage", storage, root=root)
                for query in ("./settings.json", ".\\settings.json", ".:settings.json"):
                    location, = locate(self.root, query, 4, self.fail)["locations"]
                    self.assertEqual({"path": "settings.json", "target": ".:settings.json"}, location)
                    files, = self.cli("panel", "ask", "--brief", "--exact", "search", query)
                    self.assertEqual([r["paths"] for r in files["routes"]], [["settings.json"]])
                    refs, = self.cli("panel", "ask", "--brief", "refs", query)
                    self.assertEqual([(r["path"], r["line"]) for r in refs["routes"][0]["references"]],
                                     [("root-guide.md", 1)])
                self.assertEqual(locate(self.root, "./only.json", 4, self.fail)["locations"], [])
                files, = self.cli("panel", "ask", "--brief", "--exact", "search", "./only.json")
                self.assertEqual([r["paths"] for r in files["routes"]], [[]])
                refs, = self.cli("panel", "ask", "--brief", "refs", "./only.json")
                self.assertNotIn("target", refs["routes"][0])
                child, = locate(self.root, "./nested/settings.json", 4, self.fail)["locations"]
                self.assertEqual("child:settings.json", child["target"])
                paths, = self.cli("panel", "ask", "--to=child", "--brief", "--exact", "search", "./settings.json")
                self.assertEqual(["settings.json"], paths["routes"][0]["paths"])
                self.assertEqual(4, locate(self.root, "settings.json", 4, self.panel)["total"])

        for query in ("./../settings.json", ".//settings.json", "/settings.json",
                      r"C:\settings.json", r"\\server\share\settings.json", ".:./nested/settings.json"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                locate(self.root, query, 4, self.fail)

    @unittest.skipUnless(shutil.which("rg"), "ripgrep unavailable")
    def test_literal_locations_return_only_positions_with_scope_and_limit(self):
        self.write(".wsidxignore", "private/\n")
        self.write("good.txt", "needle secret\nneedle two\n")
        self.write("private/cache.txt", "needle hidden\n")
        result = literal_locations(self.root, "needle", 1)
        self.assertEqual([{"path": "good.txt", "line": 1, "target": ".:good.txt"}], result["locations"])
        self.assertTrue(result["truncated"])
        self.assertNotIn("total", result)

    def test_unindexed_file_cannot_bind_to_a_same_name_reference(self):
        self.cli("project", "enable", "--storage", "sqlite")
        self.write("new/core.py", "price = 8\n")
        proof = supplement(self.root, ".:new/core.py", "impact", 8, self.panel)
        self.assertEqual("target-not-indexed", proof["state"])
        self.assertNotIn("affected", proof)

    def test_old_rules_leave_files_visible_but_require_fresh_relations(self):
        from wsidx_core import build_pipeline
        from wsidx_core.contracts import REFERENCE_REVISION

        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                with mock.patch.object(build_pipeline, "REFERENCE_REVISION", REFERENCE_REVISION - 1):
                    self.cli("project", "enable", "--storage", storage)
                path = locate(self.root, ".:core.py", 5, self.panel)["locations"][0]["target"]
                for mode, via in (("references", None), ("impact", None), ("impact", "callers.py")):
                    proof = supplement(self.root, path, mode, 5, self.panel, via=via)
                    self.assertEqual("rebuild-for-current-rules", proof["state"])
                    self.assertEqual(REFERENCE_REVISION - 1, proof["relation_rules"]["indexed"])
                    self.assertNotIn("affected", proof)
                    self.assertNotIn("reference_page", proof)
                self.cli("project", "update", "--reconcile")
                self.assertEqual("ready", supplement(self.root, path, "references", 5, self.panel)["state"])

    def test_compact_impact_points_to_individual_original_evidence(self):
        self.cli("project", "enable", "--storage", "sqlite")
        proof = supplement(self.root, ".:core.py", "impact", 8, self.panel)
        self.assertEqual("ready", proof["state"])
        self.assertEqual("sqlite", proof["index_storage"])
        direct, indirect = proof["affected"]
        self.assertEqual(("callers.py", 1, 1), (direct["path"], direct["distance"], direct["line"]))
        self.assertEqual(("test_price.py", 2, "callers.py"), (indirect["path"], indirect["distance"], indirect["via"]))
        self.assertNotIn("references", proof["reference_page"])
        self.assertNotIn("snippet", direct)
        route = proof["reference_page"]
        expanded = self.cli("panel", "expand", f"--generation={route['generation_id']}", f"--item={direct['item']}",
                            "--occurrence=1", "refs", route["target"])
        self.assertIn("from core import price", str(expanded))

    def test_scoped_impact_follows_only_the_requested_import_branch(self):
        self.write("another.py", "from core import price\n")
        self.write("test_other.py", "import another\n")
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                self.cli("project", "enable", "--storage", storage)
                with mock.patch.object(workflow, "live_check", wraps=workflow.live_check) as checked:
                    proof = supplement(self.root, ".:core.py", "impact", 5,
                                       lambda *args: self.fail(args), via="callers.py")
                self.assertEqual("ready", proof["state"])
                self.assertEqual(["core.py", "callers.py", "test_price.py"], [call.args[1] for call in checked.call_args_list])
                self.assertEqual(["callers.py", "test_price.py"], [row["path"] for row in proof["affected"]])
                self.assertEqual(2, proof["graph_access"]["targets_read"])
                if storage == "sqlite":
                    self.assertEqual(2, proof["graph_access"]["edges_read"])
                route = proof["reference_page"]
                item = proof["affected"][0]["item"]
                expanded = self.cli("panel", "expand", f"--generation={route['generation_id']}", f"--item={item}",
                                    "--occurrence=1", "refs", route["target"])
                self.assertEqual("callers.py", expanded[1]["path"])

    def test_change_during_impact_remains_visible(self):
        self.cli("project", "enable", "--storage", "sqlite")

        def change_after_refs(*arguments):
            result = self.panel(*arguments)
            if "refs" in arguments:
                self.write("core.py", "def price(:\n")
            return result

        proof = supplement(self.root, ".:core.py", "impact", 8, change_after_refs)
        self.assertEqual("stale", proof["state"])
        self.assertTrue(proof["check_has_issues"])
        self.assertEqual({"syntax_state": "syntax-error", "index_state": "changed", "syntax_line": 1},
                         proof["target_check"])

    def test_publishing_during_the_combined_query_discards_mixed_evidence(self):
        self.cli("project", "enable", "--storage", "sqlite")

        def publish_after_check(*arguments):
            result = self.panel(*arguments)
            if "check" in arguments:
                self.write("another.py", "from core import price\n")
                self.cli("project", "update", "another.py")
            return result

        proof = supplement(self.root, ".:core.py", "impact", 8, publish_after_check)
        self.assertEqual("snapshot-changed", proof["state"])
        self.assertNotIn("affected", proof)
