"""Task check evidence from test bodies and test names."""

from pathlib import Path
import unittest

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.behavior_tests import _task_evidence


class TaskEvidenceTests(unittest.TestCase):
    def test_name_words_need_underscore_boundaries_in_one_definition(self):
        source = b"""\
class TestCombinedMultiDict:
    def test_getlist_type(self):
        assert values.getlist(type=int)
    def test_compatible_operator(self):
        pass
    def test_incompatible_operator(self):
        pass
    def test_compatible_operatorish(self):
        pass
    def test_operator(self):
        pass
def test_other():
    assert compatible()
"""
        for terms in ({"compatible_operator"}, {"compatible", "operator"}, {"test_compatible_operator"}):
            with self.subTest(terms=terms):
                name, = _task_evidence(source, terms, path="test_specifiers.py")
                self.assertEqual("TestCombinedMultiDict.test_compatible_operator", name["function"])
                self.assertEqual((4, 4), (name["line"], name["function_line"]))
                self.assertEqual("task-terms-in-python-test-name", name["basis"])
                self.assertEqual("unverified", name["pytest"]["verification_state"])
                self.assertNotIn("context", name)
        self.assertEqual(["test_other", "TestCombinedMultiDict.test_compatible_operator",
                          "TestCombinedMultiDict.test_compatible_operatorish"],
                         [row["function"] for row in _task_evidence(source, {"compatible"})])
        for terms in ({"patible"}, {"operator", "CombinedMultiDict"}, {"getlist", "type", "CombinedMultiDict"},
                      {"compatible", "getlist"}, {"test"}):
            with self.subTest(terms=terms):
                self.assertEqual([], _task_evidence(source, terms))

    def test_multiline_error_context_distinguishes_identical_hit_lines(self):
        source = b"""\
def test_version():
    assert error() == (
        "Expected matching RIGHT_PARENTHESIS for LEFT_PARENTHESIS, "
        "after version specifier\\n"
        "additional text"
    )
def test_marker():
    assert error() == (
        "Expected matching RIGHT_PARENTHESIS for LEFT_PARENTHESIS, "
        "after marker expression\\n"
        "additional text"
    )
"""
        version, marker = _task_evidence(source, {"RIGHT_PARENTHESIS", "LEFT_PARENTHESIS"})
        self.assertEqual((3, 9), (version["line"], marker["line"]))
        self.assertEqual(version["snippet"], marker["snippet"])
        self.assertEqual([{"line": 4, "snippet": '"after version specifier\\n"'}], version["context"])
        self.assertEqual([{"line": 10, "snippet": '"after marker expression\\n"'}], marker["context"])

    def test_assignment_context_shows_only_its_adjacent_assertions(self):
        source = b"""\
def test_contains_with_compatible_operator():
    combination = SpecifierSet("~=1.18.0") & SpecifierSet("~=1.18")
    assert "1.19.5" not in combination
    assert "1.18.0" in combination
    assert combination
def test_unrelated():
    combination = SpecifierSet("~=1.18")
    assert something_else
    assert combination
"""
        selected, unrelated = _task_evidence(source, {"SpecifierSet"})
        name, = _task_evidence(source, {"compatible_operator"})
        self.assertEqual("behavior-task-name", name["section"])
        self.assertEqual((1, 2, 7), (name["line"], selected["line"], unrelated["line"]))
        self.assertEqual([3, 4], [ctx["line"] for ctx in selected["context"]])
        self.assertEqual(
            [{"line": selected["line"], "snippet": selected["snippet"]}, *selected["context"]],
            name["context"],
        )
        self.assertNotIn("context", unrelated)

    def test_body_evidence_precedes_name_candidates_across_files(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "logic.py").write_text("value = 1\n", encoding="utf-8")
            (root / "test_a.py").write_text("def test_compatible():\n    assert check()\n", encoding="utf-8")
            (root / "test_b.py").write_text(
                'def test_compatible():\n    assert check("compatible")\n'
                'def test_result():\n    assert check("compatible")\n', encoding="utf-8",
            )
            code, _, stderr = run_cli(root, "project", "enable", "--storage", "sqlite")
            self.assertEqual(0, code, stderr)
            for limit in (1, 2, 3):
                with self.subTest(limit=limit):
                    code, rows, stderr = run_cli(root, "check", "logic.py", "--task", "compatible",
                                                 "--limit", str(limit))
                    self.assertEqual(0, code, stderr)
                    candidates = [row for row in rows if row.get("section") in ("behavior-task", "behavior-task-name")]
                    self.assertEqual(
                        [("behavior-task", "test_b.py", "test_compatible"),
                         ("behavior-task", "test_b.py", "test_result"),
                         ("behavior-task-name", "test_a.py", "test_compatible")][:limit],
                        [(row["section"], row["path"], row["function"]) for row in candidates],
                    )
                    self.assertSetEqual({"candidate"}, {row["verification_state"] for row in candidates})
                    scope = rows[0]["behavior_test_search"]
                    self.assertEqual(2, scope["files_read"])
                    self.assertEqual((3, limit, 1, int(limit == 3)),
                                     tuple(scope["task"][k] for k in ("known", "returned", "name_known", "name_returned")))
