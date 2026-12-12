"""Case lookup ranks exact inputs within the same bounded task search."""

import ast
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wsidx_core.behavior_tests import _task_evidence, find_behavior_tests


def _source(rows, *, names='"raw, expected"', options="", body="assert normalize(raw) == expected"):
    return (f"import pytest as pt\n@pt.mark.parametrize({names}, {rows}{options})\n"
            f"def test_normalize(raw, expected):\n    {body}\n")


def _lookup(source, value="needle"):
    row, = _task_evidence(source.encode(), {"normalize"}, path="test_spec.py", case_value=value)
    return row["case_lookup"]


class CaseLookupTests(unittest.TestCase):
    def test_exact_match_independent_of_samples_and_details(self):
        rows = [f'("v{i}", "out")' for i in range(13)]
        rows[10] = '("100!0.0", "100!0")'
        source = _source("[\n" + ",\n".join(rows) + "\n]").encode()
        opts = {"path": "test_spec.py", "case_details": True}
        original, = _task_evidence(source, {"normalize"}, **opts)
        row, = _task_evidence(source, {"normalize"}, **opts, case_value="100!0.0")
        lookup = row.pop("case_lookup")
        self.assertEqual(original, row)
        self.assertNotIn(13, [c["line"] for c in original["parameterization"][0]["cases"]])
        self.assertEqual("matched", lookup["state"])
        self.assertEqual([{"line": 13, "end_line": 13, "snippet": rows[10], "assertion_line": 18,
                           "input": {"name": "raw", "value": "100!0.0"},
                           "expected": {"name": "expected", "value": "100!0"}}], lookup["matches"])

    def test_exact_string_only_and_role_from_call_instead_of_column_order(self):
        source = _source(r'[("needle", "prefix needle"), ("n", 42), ("", "雪\n")]',
                         names='("expected", "raw")', body="actual = normalize(text=raw)\n    assert expected == actual")
        for query in ("needle", "42", "雪", ""):
            with self.subTest(query=query):
                self.assertEqual("not-found", _lookup(source, query)["state"])
        case, = _lookup(source, "雪\n")["matches"]
        self.assertEqual({"name": "raw", "value": "雪\n"}, case["input"])
        self.assertEqual({"name": "expected", "value": ""}, case["expected"])
        self.assertEqual(5, case["assertion_line"])
        self.assertEqual("matched", _lookup(_source('[("", "x")]'), "")["state"])

    def test_param_wrapper_preserves_original_snippet_and_partial_table(self):
        snippet = 'pt.param("needle",\n "ok", id="雪")'
        source = _source(f'[("雪", "n"), {snippet}, *more(), (build("needle"), "x")]')
        result = _lookup(source)
        self.assertEqual(("matched", 1, 1), (result["state"], result["known"], result["unresolved"]))
        case, = result["matches"]
        self.assertEqual((2, 3, snippet), (case["line"], case["end_line"], case["snippet"]))

    def test_unresolved_inputs_do_not_turn_into_matches_or_definite_misses(self):
        table = '[("needle", "ok")]'
        for source in (_source("factory()"), _source('[("needle".strip(), "ok")]'), _source("[*rows]"),
                       _source(table, names="args"), _source(table, options=", indirect=True"),
                       _source(table, body='raw = "other"\n    assert normalize(raw) == expected'),
                       _source(table, body="assert normalize(raw.strip()) == expected"),
                       _source(table, body="assert normalize(raw)\n    assert normalize(expected)"),
                       _source(table).replace("test_normalize", "test_dup") + "def test_dup(): pass\n",
                       _source(table).replace("@pt.", '@pt.mark.parametrize("raw", ["needle"])\n@pt.'),
                       _source(table).replace("@pt.", "pt = mock()\n@pt.")):
            with self.subTest(source=source):
                result = _lookup(source)
                self.assertEqual(("unresolved", []), (result["state"], result["matches"]))

    def test_no_expected_field_guessed_from_other_columns(self):
        for rows, body in (('[("needle", factory())]', "assert normalize(raw) == expected"),
                           ('[("needle", "label")]', "assert normalize(raw)")):
            with self.subTest(rows=rows):
                case, = _lookup(_source(rows, body=body))["matches"]
                self.assertEqual({"name": "raw", "value": "needle"}, case["input"])
                self.assertNotIn("expected", case)

    def test_lookup_reports_both_scan_and_display_caps(self):
        row = '("needle", "out")'
        skipped = _lookup(_source("[" + '("x", "n"),' * 1024 + row + "]"))
        self.assertEqual(("truncated", True), (skipped["state"], skipped["truncated"]))
        repeated = _lookup(_source("[" + ",".join([row] * 6) + "]"))
        self.assertEqual(("matched", True, 6, 4), (repeated["state"], repeated["truncated"],
                                                  repeated["known"], len(repeated["matches"])))

    def test_exact_hits_outweigh_earlier_body_candidates_across_files_and_in_one_file(self):
        earlier = _source('[("other", "needle")]').replace("test_normalize", "test_earlier")
        later = _source('[("needle", "correct")]').replace("import pytest as pt\n", "")
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            (root / "test_a.py").write_text(earlier, encoding="utf-8")
            for body, match in (("normalize", "behavior-task"), ("other", "behavior-task-name")):
                (root / "test_b.py").write_text(earlier + later.replace(" normalize(", f" {body}("), encoding="utf-8")
                with self.subTest(match=match), patch.object(ast, "parse", wraps=ast.parse) as parse:
                    rows, scope = find_behavior_tests(root, ["test_a.py", "test_b.py"], set(), 1, entries={},
                                                      named_entry=False, task="normalize", case_value="needle")
                    self.assertEqual((2, 2), (scope["files_read"], parse.call_count))
                    row, = rows
                    self.assertEqual(("test_b.py", "test_normalize", match),
                                     (row["path"], row["function"], row["section"]))
                    self.assertEqual("test_b.py::test_normalize", row["pytest"]["nodes"][0]["nodeid"])
                    self.assertEqual(3, scope["task"]["known"])
                    self.assertEqual({"value": "needle", "known": 1, "returned": 1, "unresolved": 0,
                                      "state": "matched", "truncated": False}, scope["task"]["case_lookup"])

    def test_scope_does_not_claim_complete_search_when_hits_or_files_are_omitted(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            paths = ["test_a.py", "test_b.py"]
            for name in paths:
                (root / name).write_text(_source('[("needle", "expected")]'), encoding="utf-8")
            for value, state, known, returned in (("needle", "matched", 2, 1), ("no", "truncated", 0, 0)):
                with self.subTest(value=value):
                    _, scope = find_behavior_tests(root, paths + ["test_missing.py"], set(), 1, entries={},
                                                    named_entry=False, task="normalize", case_value=value)
                    lookup = scope["task"]["case_lookup"]
                    self.assertEqual((state, known, returned, True),
                                     (lookup["state"], lookup["known"], lookup["returned"], lookup["truncated"]))
