"""Regression tests for candidate output, unavailable summaries, and stdin queries."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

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
