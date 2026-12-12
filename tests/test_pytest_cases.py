"""Parametrized test evidence stays compact and keeps input literals intact."""

import unittest

from wsidx_core.behavior_tests import _task_evidence


class PytestCasesTests(unittest.TestCase):
    def task(self, source, *, details=False):
        row, = _task_evidence(source.encode("utf-8"), {"normalize"}, path="tests/test_normalize.py", case_details=details)
        return row

    def test_inline_cases_pair_inputs_that_differ_only_in_final_newline(self):
        source = r'''import pytest

@pytest.mark.parametrize(
    "before, expected",
    [
        ("", "\n"),
        ("a", "a\n"),
        ("a\n", "a\n"),
        ("unrelated", "example"),
        ("c\n", "c\nd\n"),
        ("c", "c\nd\n"),
    ],
)
def test_normalize(before, expected):
    result = normalize(before)
    assert result == expected
'''
        row = self.task(source)
        block, = row["parameterization"]
        self.assertEqual(15, row["line"])
        self.assertEqual({"start_line": 4, "end_line": 12, "case_count": 6, "state": "static"}, block)
        expanded, = self.task(source, details=True)["parameterization"]
        self.assertEqual(["before", "expected"], expanded["parameters"])
        self.assertEqual([7, 8, 10, 11], [case["line"] for case in expanded["cases"]])
        self.assertEqual([r'("c\n", "c\nd\n")', r'("c", "c\nd\n")'],
                         [case["snippet"] for case in expanded["cases"][-2:]])
        self.assertTrue(expanded["truncated"])

    def test_stacked_aliases_keep_original_utf8_and_multiline_rows(self):
        source = r'''import pytest as pt
from pytest import mark as tests

class TestCases:
    @tests.parametrize(argvalues=[pt.param("é", id="utf8"), "雪"], argnames="text")
    @pt.mark.parametrize(("expected",), [
        pt.param(
            "été",
            id="multiline",
        ),
    ])
    def test_normalize(self, text, expected):
        assert normalize(text) == expected
'''
        row = self.task(source, details=True)
        first, second = row["parameterization"]
        self.assertEqual(["text"], first["parameters"])
        self.assertEqual(['pt.param("é", id="utf8")', '"雪"'], [case["snippet"] for case in first["cases"]])
        self.assertFalse(first["truncated"])
        self.assertEqual(["expected"], second["parameters"])
        self.assertEqual({"line": 7, "end_line": 10,
                          "snippet": 'pt.param(\n            "été",\n            id="multiline",\n        )'},
                         second["cases"][0])
        self.assertFalse(second["truncated"])

    def test_dynamic_arguments_and_unpacking_do_not_claim_a_count(self):
        for argvalues, state, reason, snippets in (
                ("factory()", "unresolved", "argvalues-expression", []),
                ('["known", *factory()]', "partial", "unpacking", ['"known"'])):
            with self.subTest(argvalues=argvalues):
                block, = self.task(f'''import pytest
@pytest.mark.parametrize("before", {argvalues})
def test_normalize(before):
    assert normalize(before)
''', details=True)["parameterization"]
                self.assertEqual((state, reason), (block["state"], block["reason"]))
                self.assertIsNone(block["case_count"])
                self.assertEqual(snippets, [case["snippet"] for case in block["cases"]])
                self.assertTrue(block["truncated"])

    def test_sample_and_snippet_limits_are_reported(self):
        values = [repr("x" * 400), *map(str, range(150))]
        block, = self.task(f'''import pytest
@pytest.mark.parametrize("before", [{", ".join(values)}])
def test_normalize(before):
    assert normalize(before)
''', details=True)["parameterization"]
        self.assertEqual(151, block["case_count"])
        self.assertEqual(4, len(block["cases"]))
        self.assertEqual(240, len(block["cases"][0]["snippet"]))
        self.assertTrue(block["cases"][0]["truncated"])
        self.assertTrue(block["truncated"])

    def test_shadowed_marks_do_not_supply_a_parameter_block(self):
        for scope in ("", "class TestCases:\n"):
            with self.subTest(scope=scope):
                indent = "    " if scope else ""
                source = f'''import pytest as pt
{scope}{indent}pt = other()
{indent}@pt.mark.parametrize("before", ["case"])
{indent}def test_normalize(before):
{indent}    assert normalize(before)
'''
                self.assertNotIn("parameterization", self.task(source))
