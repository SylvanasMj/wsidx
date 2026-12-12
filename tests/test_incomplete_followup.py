"""Keep a confirmed first hop visible when the related test panel has a coverage gap."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import behavior_tests
from wsidx_core.commands import panel


class IncompleteFollowupTests(unittest.TestCase):
    def setUp(self):
        workspace = make_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.write("README.md", "Project overview\n")
        self.write("engine/seed.py", "TOKEN = 1\n")
        self.write("engine/reader.py", "from seed import TOKEN\n")
        self.write("engine/wrapper.py", "from reader import TOKEN\n")
        self.write("quality/test_reader.py", "import reader\n\ndef test_diagnostic():\n"
                   "    assert reader.TOKEN == 1, 'Expected matching RIGHT_PARENTHESIS'\n")
        self.write("quality/broken.md", b"\x00\x01")
        self.call("panel", "register", "lib", "engine")
        self.call("panel", "register", "qa", "quality", "--depends-on", "lib")

    def write(self, path, content):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            file.write_bytes(content)
        else:
            file.write_text(content, encoding="utf-8")

    def call(self, *args, directory=".", code=0):
        actual, rows, error = run_cli(self.root / directory, *args)
        self.assertEqual(actual, code, (args, rows, error))
        return rows

    def build(self, storage, *directories):
        for directory in directories:
            self.call("project", "enable", "--storage", storage, directory=directory)

    def test_incomplete_test_panel_keeps_traversal_and_task_check_explicit(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                self.build(storage, ".", "engine", "quality")
                with patch.object(panel, "anchor_candidates", wraps=panel.anchor_candidates) as lookup, \
                     patch.object(behavior_tests, "find_behavior_tests",
                                  wraps=behavior_tests.find_behavior_tests) as scan:
                    rows = self.call("panel", "ask", "check", "lib:seed.py", "--task=RIGHT_PARENTHESIS", "--limit=5")
                searched = {target for call in lookup.call_args_list for targets in call.args[2].values()
                            for target in targets}
                self.assertEqual(searched, {("lib", "seed.py")})
                self.assertEqual([call.args[0] for call in scan.call_args_list], [self.root / "engine"])
                head = rows[0]
                [quality] = head["related_panels"]
                self.assertFalse(head["partial"] or quality["truncated"])
                self.assertEqual((quality["panel"], quality["baseline_integrity"], quality["candidates_shown"]),
                                 ("qa", "incomplete", 0))
                self.assertNotIn("check_exit_code", quality)
                [route] = head["routes"]
                plan = route["cross_from_first_hops"]
                self.assertEqual((plan["targets"], plan["incomplete_panels"], plan["unscanned_test_panels"]),
                                 (["lib:reader.py"], ["qa"], ["qa"]))
                self.assertIn("可能遗漏候选", plan["message"])
                expanded = self.call(*plan["command"])
                self.assertEqual(expanded[0]["routes"][0]["generation_id"], plan["generation"])
                [candidate] = [row["record"] for row in expanded if row.get("section") == "cross-candidate"]
                self.assertEqual((candidate["from"], candidate["verification_state"]), ("test_reader.py", "candidate"))

                [check_command] = plan["check_commands"]
                self.assertEqual(check_command, ["--root", str(self.root), "panel", "ask", "--brief",
                                                 "--task=RIGHT_PARENTHESIS", "--limit=5",
                                                 "check", "lib:reader.py"])
                self.assertTrue(self.call(*check_command, "--cases")[0]["related_panels"])
                [followup] = self.call(*check_command)
                [check_panel] = followup["related_panels"]
                [test] = check_panel["task_tests"]
                self.assertEqual((test["path"], test["function"], test["verification_state"]),
                                 ("test_reader.py", "test_diagnostic", "candidate"))
                self.assertNotIn("cross_from_first_hops", followup["routes"][0])

    def test_missing_related_index_and_incomplete_source_still_block_followup(self):
        self.build("sqlite", ".", "engine")
        head, *_ = self.call("panel", "ask", "check", "lib:seed.py", "--graph-only", code=2)
        self.assertTrue(head["partial"])
        self.assertEqual(head["related_panels"][0]["state"], "unbuilt")
        self.assertNotIn("cross_from_first_hops", head["routes"][0])

        self.write("engine/broken.md", b"\x00\x01")
        self.call("panel", "maintain", "--force", directory="engine")
        self.build("sqlite", "quality")
        head, *_ = self.call("panel", "ask", "check", "lib:seed.py", "--graph-only")
        [route] = head["routes"]
        self.assertEqual(route["baseline_integrity"], "incomplete")
        self.assertNotIn("cross_from_first_hops", route)
