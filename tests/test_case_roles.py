"""Distinguish direct inputs, expectations and unevaluated argument expressions."""

import unittest

from wsidx_core.behavior_tests import _task_evidence


def _lookup(body, value, *, names="group, choice, want", rows='[("q:", " FOX ", "q:fox")]'):
    source = (f"import pytest\n@pytest.mark.parametrize({names!r}, {rows})\n"
              f"def test_label({names}):\n    {body}\n")
    row, = _task_evidence(source.encode(), {"label"}, path="test_river.py", case_value=value)
    return row["case_lookup"]


class CaseRoleTests(unittest.TestCase):
    def test_two_direct_assertions_keep_input_evidence_local_to_its_call(self):
        body = ('assert label(group, choice) == want\n'
                '    assert "again:q:fox" == label("again:", choice=want)')
        first, = _lookup(body, " FOX ")["matches"]
        self.assertEqual((4, "choice", "q:fox"),
                         (first["assertion_line"], first["input"]["name"], first["expected"]["value"]))
        second, = _lookup(body, "q:fox")["matches"]
        self.assertEqual((5, "want"), (second["assertion_line"], second["input"]["name"]))
        self.assertNotIn("expected", second)
        self.assertEqual("not-found", _lookup(body, "absent")["state"])

    def test_two_assertions_do_not_borrow_arguments_or_ignore_rebinding(self):
        for second in ('other("again:", want)', 'label("again:", want.strip())',
                       'label("again:", (want := "new"))'):
            with self.subTest(second=second):
                body = f'assert label(group, choice) == want\n    assert {second} == "again:q:fox"'
                self.assertEqual("unresolved", _lookup(body, "q:fox")["state"])
        body = 'assert label(group, choice) == (want := "new")\n    assert label(group, want) == "new"'
        self.assertEqual("unresolved", _lookup(body, "q:fox")["state"])
        source = (b"import pytest\n@pytest.mark.parametrize('raw, want', [('input','output')])\n"
                  b"def test_text(raw, want):\n    assert label(raw) == want\n    assert label(want) == 'done'\n")
        for terms in ({"raw"}, {"label", "raw"}, {"text"}):
            with self.subTest(terms=terms):
                hit, = _task_evidence(source, terms, path="test_text.py", case_value="output")
                self.assertEqual("unresolved", hit["case_lookup"]["state"])

    def test_direct_argument_can_also_be_the_expected_value(self):
        for body in ("assert label(group, want) == want", "assert want == label(group, choice=want)",
                     "actual = label(group, want)\n    assert actual == want",
                     'assert label("", want) == want'):
            with self.subTest(body=body):
                result = _lookup(body, "snow", names="group, want", rows='[("", "snow")]')
                self.assertEqual(("matched", 1, 0), (result["state"], result["known"], result["unresolved"]))
                case, = result["matches"]
                self.assertEqual({"name": "want", "value": "snow"}, case["input"])
                self.assertEqual(case["input"], case["expected"])

    def test_transformed_or_unpacked_inputs_are_not_static_values(self):
        for expression in ("choice.strip().lower()", "alias=choice.strip().lower()",
                           "*(choice,)", "*[choice]", '**{"alias": choice}'):
            body = f"assert label(group, {expression}) == want"
            for value in (" FOX ", "fox"):
                with self.subTest(expression=expression, value=value):
                    result = _lookup(body, value)
                    self.assertEqual(("unresolved", 1, 0, []),
                                     (result["state"], result["unresolved"], result["known"], result["matches"]))
            with self.subTest(expression=expression, value="q:"):
                result = _lookup(body, "q:")
                self.assertEqual(("matched", 1, 1), (result["state"], result["known"], result["unresolved"]))
                case, = result["matches"]
                self.assertEqual({"name": "group", "value": "q:"}, case["input"])
                self.assertEqual({"name": "want", "value": "q:fox"}, case["expected"])

    def test_unpacking_a_named_mapping_does_not_make_it_a_direct_argument(self):
        result = _lookup("assert label(group, **choice) == want", "fox",
                         rows='[("q:", {"alias": "fox"}, "q:fox")]')
        self.assertEqual(("unresolved", []), (result["state"], result["matches"]))

    def test_direct_and_transformed_uses_of_one_column(self):
        result = _lookup("assert label(group, choice, alias=choice.strip()) == want", " FOX ")
        self.assertEqual(("matched", 1, 1), (result["state"], result["known"], result["unresolved"]))
        case, = result["matches"]
        self.assertEqual("choice", case["input"]["name"])

    def test_constants_and_pure_output_do_not_create_uncertainty(self):
        body = "assert label(group, choice, ignored=1) == want"
        for value, state in (("q:", "matched"), (" FOX ", "matched"), ("q:fox", "not-found"),
                             ("fox", "not-found"), ("lynx", "not-found")):
            with self.subTest(value=value):
                result = _lookup(body, value)
                self.assertEqual((state, 0), (result["state"], result["unresolved"]))

    def test_expected_column_used_only_in_an_expression_is_not_a_direct_input(self):
        result = _lookup("assert label(group, want.strip()) == want", "snow",
                         names="group, want", rows='[("", "snow")]')
        self.assertEqual(("unresolved", []), (result["state"], result["matches"]))

    def test_receiver_is_not_a_pure_expectation(self):
        source = ("import pytest\n@pytest.mark.parametrize('want', ['OLD'])\n"
                  "def test_strip(want): assert want.strip() == want\n")
        hit, = _task_evidence(source.encode(), {"strip"}, path="test_trim.py", case_value="OLD")
        self.assertEqual("unresolved", hit["case_lookup"]["state"])

    def test_rebinding_one_column_keeps_unrelated_inputs(self):
        body = 'assert label(group, (want := "new"), want) == want'
        def query(value):
            return _lookup(body, value, names="group, want", rows='[("g", "old")]')

        for value in ("old", "new"):
            self.assertEqual("unresolved", query(value)["state"])
        group = query("g")
        self.assertEqual(("matched", 1), (group["state"], group["unresolved"]))
        self.assertNotIn("expected", group["matches"][0])

    def test_left_operand_can_rebind_an_input_before_the_right_hand_call(self):
        for body in ("assert (want := want.strip()) == label(group, want)",
                     "assert ((want := want.strip()),)[0] == label(group, choice=want)"):
            with self.subTest(body=body):
                for value in (" eel ", "eel"):
                    result = _lookup(body, value, names="group, want", rows='[("g", " eel ")]')
                    self.assertEqual(("unresolved", 0, 1, []),
                                     (result["state"], result["known"], result["unresolved"], result["matches"]))
                group = _lookup(body, "g", names="group, want", rows='[("g", " eel ")]')
                self.assertEqual(("matched", 1, 1), (group["state"], group["known"], group["unresolved"]))
                case, = group["matches"]
                self.assertEqual({"name": "group", "value": "g"}, case["input"])
                self.assertNotIn("expected", case)

    def test_later_or_unrelated_rebinding_preserves_direct_inputs(self):
        for body in ("assert label(group, choice) == (choice := choice.strip())",
                     "actual = label(group, choice)\n    assert (choice := choice.strip()) == actual",
                     "assert (want := want.strip()) == label(group, choice)"):
            with self.subTest(body=body):
                result = _lookup(body, " FOX ")
                self.assertEqual(("matched", 1, 0), (result["state"], result["known"], result["unresolved"]))
                self.assertEqual("not-found", _lookup(body, "FOX")["state"])
