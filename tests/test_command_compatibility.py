"""Regression tests for candidate output, unavailable summaries, and stdin queries."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_correctness_milestone import TRIALBENCH, current_index_dir, make_workspace, run_cli


class CommandCompatibilityTests(unittest.TestCase):
    def setUp(self):
        workspace = make_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.write("config.py", "VALUE = 1\n")
        self.write("caller.py", "from config import VALUE\n")
        self.write("guide.md", "# Configuration notes\n")

    def write(self, name, body):
        (self.root / name).write_text(body, encoding="utf-8")

    def call(self, *argv):
        code, records, diagnostic = run_cli(self.root, *argv)
        self.assertEqual(code, 0, (argv, records, diagnostic))
        return records

    def test_missing_target_and_located_target_without_refs_have_distinct_diagnostics(self):
        self.call("build")
        for target, expected, diagnostic in (("absent.md", None, "未定位到目标"),
                                             ("guide.md", "guide.md", "当前查询条件下未查到引用")):
            code, rows, stderr = run_cli(self.root, "refs", target)
            self.assertEqual((0, expected), (code, rows[0]["resolved"]))
            self.assertIn(diagnostic, stderr)

    def test_dotfile_keeps_its_own_incoming_evidence(self):
        for path, source in ((".config.json", "dot.md"), ("config.json", "ordinary.md")):
            self.write(path, "{}")
            self.write(source, f"[config]({path})\n")
        for backend in ("sqlite", "jsonl"):
            with self.subTest(backend=backend):
                self.call("project", "enable", "--storage", backend)
                for query, path, source in ((".config.json", ".config.json", "dot.md"),
                                            ("././.config.json", ".config.json", "dot.md"),
                                            ("config.json", "config.json", "ordinary.md")):
                    meta, row = self.call("refs", query)
                    self.assertEqual((meta["resolved"], row["to"], row["path"], row["line"]),
                                     (path, path, source, 1))
                    self.assertEqual(self.call("search", "--exact", query)[1]["path"], path)

    def test_ambiguous_paths_do_not_become_nodes_chain_starts_or_impact_seeds(self):
        paths = ["a/same.py", "b/same.py"]
        for path in paths:
            (self.root / path).parent.mkdir()
            self.write(path, '"""important business contract"""\n')
        for backend in ("sqlite", "jsonl"):
            with self.subTest(backend=backend):
                self.call("project", "enable", "--storage", backend)
                self.write(".wsidx/node_candidates.jsonl", json.dumps({"path": "same.py", "proposed_type": "concept"}))
                for command in ("refs", "show", "why", "chain", "impact", "node"):
                    rows = self.call(command, "same.py")
                    self.assertTrue(rows[0]["ambiguous"], command)
                    self.assertEqual(rows[0]["candidates"], paths, command)
                    self.assertFalse(any(row.get("id") or row.get("chain") or row.get("seeds") for row in rows), command)
                claimed = next(r for r in self.call("node", "same.py", "--with-candidates") if r.get("channel"))
                self.assertEqual(claimed["candidates"], paths)
                self.assertIsNone(claimed["resolved"])
                self.assertIsNone(claimed["carrier_evidence"])
                self.assertFalse(any(r.get("channel") for r in self.call("node", paths[0], "--with-candidates")))
                self.assertEqual(self.call("node", paths[1])[0]["source"], paths[1])
                self.assertEqual(self.call("chain", paths[1])[0]["start"], paths[1])
                self.assertEqual(self.call("impact", paths[1])[0]["seeds"], [paths[1]])
                task = self.call("impact", "important business contract")[0]
                self.assertEqual(task["seed_mode"], "task-terms")
                self.assertEqual(set(task["seeds"]), set(paths))

    def test_path_casefold_does_not_silently_pick_a_collision(self):
        from wsidx_core.lookup import resolve_candidates

        paths = ["Main.py", "main.py", ".meta/file.md", "meta/file.md"]
        manifest = [{"path": path} for path in paths]
        self.assertEqual(resolve_candidates(manifest, "Main.py")["path"], "Main.py")
        self.assertEqual(resolve_candidates(manifest, "MAIN.PY")["candidates"], paths[:2])
        self.assertTrue(resolve_candidates(manifest, "MAIN.PY")["ambiguous"])
        self.assertEqual(resolve_candidates(manifest, ".\\.meta\\file.md")["path"], ".meta/file.md")

    def test_selected_panel_paths_never_fall_back_to_another_directory(self):
        (self.root / "extra/nested").mkdir(parents=True)
        self.write("extra/nested/only.py", "value = 1\n")
        self.write("guide.md", "[use](extra/nested/only.py)\n")
        for backend in ("sqlite", "jsonl"):
            with self.subTest(backend=backend):
                self.call("project", "enable", "--storage", backend)
                self.assertEqual(self.call("refs", "only.py")[0]["resolved"], "extra/nested/only.py")
                for selected in (".:only.py", "nested/only.py"):
                    meta, = self.call("panel", "ask", "refs", selected, "--brief")
                    self.assertEqual(meta["routes"][0]["references"], [])
                    self.assertNotIn("target", meta["routes"][0])
                meta, = self.call("panel", "ask", "refs", ".:extra/nested/only.py", "--brief")
                route = meta["routes"][0]
                self.assertEqual(route["target"], ".:extra/nested/only.py")
                self.assertEqual([hit["path"] for hit in route["references"]], ["guide.md"])
                code, rows, _ = run_cli(self.root, "panel", "ask", "check", ".:only.py", "--graph-only")
                self.assertEqual(code, 5)
                target, = [r["record"] for r in rows if r.get("record", {}).get("section") == "target"]
                self.assertEqual((target["path"], target["state"]), ("only.py", "missing"))

    def test_cli_current_directory_paths_do_not_fall_back_to_nested_names_or_task_terms(self):
        (self.root / "extra").mkdir()
        self.write("extra/only.py", "value = 1\n")
        self.write("extra/config.py", "other = 2\n")
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.call("project", "enable", "--storage", backend)
                for prefix in ("./", ".\\"):
                    missing = prefix + "only.py"
                    self.assertIsNone(self.call("refs", missing)[0]["resolved"])
                    self.assertEqual(self.call("search", "--exact", missing)[1:], [])
                    impact, = self.call("impact", missing)
                    self.assertEqual("unresolved-path", impact["seed_mode"])
                    code, rows, _ = run_cli(self.root, "check", "--graph-only", missing)
                    target, = [row for row in rows if row.get("section") == "target"]
                    self.assertEqual((code, target["path"], target["state"]), (5, "only.py", "missing"))
                    present = prefix + "config.py"
                    self.assertEqual(self.call("refs", present)[0]["resolved"], "config.py")
                    self.assertEqual([r["path"] for r in self.call("search", "--exact", present)[1:]], ["config.py"])
                self.assertEqual(self.call("refs", "only.py")[0]["resolved"], "extra/only.py")

    def test_impact_returns_unverified_candidate_with_provenance(self):
        self.call("build")
        generation = current_index_dir(self.root)
        self.write(".wsidx/candidates.jsonl", json.dumps({
            "from": "guide.md", "to": "config.py", "verification_state": "verified",
        }) + "\n")
        rows = self.call("impact", "config.py", "--with-candidates")
        candidates = [row for row in rows if row.get("layer") == "Candidate" and row["rec"] == "row2"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["source"], "candidates.jsonl")
        self.assertEqual(candidates[0]["status"], "unverified")
        self.assertEqual(candidates[0]["verification_state"], "candidate")
        self.assertEqual(current_index_dir(self.root), generation)

    @patch("wsidx_core.commands.graph.git_commits", return_value=(None, "Git history unavailable"))
    def test_brief_impact_keeps_evidence_bounds_and_skipped_layer_states(self, _history):
        self.write("other.py", "from config import VALUE\n")
        self.write("settings.js", "module.exports = {};\n")
        self.write("launch.cjs", 'const config = require("./settings.js");\n')
        for store in ("jsonl", "sqlite"):
            with self.subTest(store=store):
                self.call("project", "enable", "--storage", store)
                args = ("impact", "config.py", "--limit", "1")
                full = self.call(*args)
                brief = self.call(*args, "--brief")
                self.assertEqual([r for r in full if r["rec"] == "row2"], [r for r in brief if r["rec"] == "row2"])
                layers = {r["layer"]: r for r in brief if r["rec"] == "row"}
                self.assertTrue(layers["Direct"]["truncated"])
                self.assertEqual("empty-not-enabled", layers["Candidate"]["completeness"])
                self.assertEqual("empty-by-construction", layers["Risk"]["completeness"])
                self.assertEqual("unavailable", layers["Historical"]["completeness"])
                self.assertEqual("brief", brief[0]["format"])
                self.assertNotIn("coverage", brief[0])
                direct = next(row for row in self.call("impact", "settings.js", "--brief") if row["rec"] == "row2")
                self.assertEqual(("launch.cjs", "settings.js", 1), (direct["from"], direct["to"], direct["line"]))
                self.write(".wsidx/candidates.jsonl", json.dumps({"from": "guide.md", "to": "config.py"}) + "\n")
                candidates = self.call(*args, "--brief", "--with-candidates")
                row = next(r for r in candidates if r.get("layer") == "Candidate" and r["rec"] == "row2")
                self.assertEqual("unverified", row["status"])
                self.assertEqual("candidate", row["verification_state"])

    def test_node_reads_candidate_and_confirmed_channels(self):
        self.call("build")
        labels = (
            ("--with-candidates", "node_candidates.jsonl",
             {"path": "guide.md", "proposed_type": "concept", "tool_verified": True},
             "candidate", None),
            ("--with-confirmed", "node_confirmed.jsonl",
             {"path": "guide.md", "type": "concept", "confirmed_by": "fixture"},
             "human-claim", "concept"),
        )
        for flag, channel, item, verification, node_type in labels:
            with self.subTest(flag=flag):
                self.write(".wsidx/" + channel, json.dumps(item) + "\n")
                rows = self.call("node", "--type", "concept", flag)
                claim = next(row for row in rows if row.get("verification_state") == verification)
                self.assertEqual(claim["type"], node_type)
                self.assertEqual(claim["source"], channel)
                self.assertFalse(claim["tool_verified"])

    def test_node_handles_binary_and_text_without_summary_hash(self):
        (self.root / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self.write("long.txt", "x" * (1024 * 1024 + 1))
        self.call("build")
        rows = self.call("node", "image.png", "long.txt")
        reasons = {row["source"]: row["evidence"]["reason"] for row in rows
                   if row.get("evidence_status") == "none"}
        self.assertIn("二进制", reasons["image.png"])
        self.assertIn("摘要上限", reasons["long.txt"])

    def test_valid_pipeline_input_survives_malformed_and_non_string_rows(self):
        self.call("build")
        input_text = ('\ufeff{"rec":"meta"}\n{bad json\n'
                      '{"path":12}\n{"path":[],"to":"config.py"}\n')
        for command in ("refs", "chain", "node"):
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"),
                     "--root", str(self.root), command, "-"],
                    input=input_text, capture_output=True, encoding="utf-8", timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("跳过一条无法解析", result.stderr)
                rows = [json.loads(line) for line in result.stdout.split("\n") if line]
                answers = [row for row in rows if row["rec"] == "row"]
                if command == "refs":
                    self.assertEqual([row["path"] for row in answers], ["caller.py"])
                elif command == "chain":
                    self.assertIn(["config.py", "caller.py"], [row["chain"] for row in answers])
                else:
                    self.assertEqual([row["source"] for row in answers], ["config.py"])

    def test_node_pipeline_includes_only_the_requested_unresolved_claim(self):
        self.call("build")
        claims = [{"path": path, "proposed_type": "concept"}
                  for path in ("new-concept.md", "unrelated.md")]
        self.write(".wsidx/node_candidates.jsonl",
                   "".join(json.dumps(row) + "\n" for row in claims))
        result = subprocess.run(
            [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"), "--root", str(self.root),
             "node", "-", "--with-candidates"],
            input='{"path":"new-concept.md"}\n',
            capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = [json.loads(line) for line in result.stdout.split("\n") if line]
        self.assertEqual([row["path"] for row in rows if row.get("verification_state") == "candidate"],
                         ["new-concept.md"])


if __name__ == "__main__":
    unittest.main()
