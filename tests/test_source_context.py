"""A source line exposes reproducible static clues without loading test modules."""

import ast
import unittest
from unittest.mock import patch

from wsidx_core.behavior_tests import _task_evidence
from wsidx_core.source_context import describe


_TEST_PATH = "tests/test_escape.py"
_SOURCE = b"""from helpers import select_autoescape

class TestHelpers:
    def test_with_local(self):
        def select_autoescape(name):
            return name.endswith('.html')
        settings = dict(
            autoescape=select_autoescape,
        )
        assert settings

    def test_with_import(self):
        func = select_autoescape(default=True)
        assert not func('foo.txt')
"""


class SourceContextTests(unittest.TestCase):
    def test_line_gives_owner_node_and_factory_origin(self):
        result = describe(_SOURCE, _TEST_PATH, 14)
        self.assertEqual("ok", result["state"])
        self.assertEqual("        assert not func('foo.txt')", result["text"])
        self.assertEqual({
            "class": {"name": "TestHelpers", "line": 3, "start_line": 3, "end_line": 14},
            "function": {"name": "test_with_import", "line": 12, "start_line": 12, "end_line": 14},
        }, result["owner"])
        self.assertEqual("unverified", result["verification_state"])
        self.assertEqual("unverified", result["pytest"]["verification_state"])
        self.assertEqual("tests/test_escape.py::TestHelpers::test_with_import", result["pytest"]["nodes"][0]["nodeid"])
        binding, = result["bindings"]
        self.assertEqual(("import", 1, 13, "helpers.select_autoescape"),
                         (binding["kind"], binding["line"], binding["use_line"], binding["origin"]))
        self.assertEqual([{"name": "func", "use_line": 14, "kind": "call-result", "line": 13,
                           "snippet": "func = select_autoescape(default=True)"}], binding["via"])

    def test_line_and_task_distinguish_local_function_from_import(self):
        local = describe(_SOURCE, _TEST_PATH, 8)["bindings"][0]
        self.assertEqual(("local-definition", 5, 8), (local["kind"], local["line"], local["use_line"]))
        self.assertNotIn("origin", local)
        with patch("wsidx_core.behavior_tests.ast.parse", wraps=ast.parse) as parse:
            local_hit, imported_hit = _task_evidence(_SOURCE, {"select_autoescape"}, path=_TEST_PATH)
        parse.assert_called_once()
        self.assertEqual(["TestHelpers.test_with_local", "TestHelpers.test_with_import"],
                         [row["function"] for row in (local_hit, imported_hit)])
        self.assertEqual([local], local_hit["bindings"])
        self.assertEqual("import", imported_hit["bindings"][0]["kind"])
        self.assertEqual(3, imported_hit["owner"]["class"]["line"])

    def test_literal_hit_does_not_suggest_the_surrounding_call_as_its_origin(self):
        data = b"from app import render\ndef test_html():\n    render('escape')\n"
        hit, = _task_evidence(data, {"escape"}, path=_TEST_PATH)
        self.assertNotIn("bindings", hit)
        self.assertEqual("app.render", describe(data, _TEST_PATH, 3)["bindings"][0]["origin"])

    def test_name_shadowing_stays_with_lexical_scope(self):
        source = b"""from helpers import f
class TestOwner:
    f = other
    def test_parameter(self, f):
        assert f()
    def test_outer(self):
        def f():
            return True
        def inner():
            return f()
        assert inner()
    def test_global(self):
        assert f()
    def test_comprehension(self):
        assert [f() for f in items]
"""
        parameter, = describe(source, _TEST_PATH, 5)["bindings"]
        self.assertEqual(("parameter", 4), (parameter["kind"], parameter["line"]))
        nested = describe(source, _TEST_PATH, 10)
        self.assertEqual("inner", nested["owner"]["function"]["name"])
        self.assertEqual("test_outer", nested["pytest"]["nodes"][0]["nodeid"].split("::")[-1])
        self.assertEqual("local-definition", nested["bindings"][0]["kind"])
        self.assertEqual("helpers.f", describe(source, _TEST_PATH, 13)["bindings"][0]["origin"])
        self.assertEqual([], describe(source, _TEST_PATH, 15)["bindings"])

    def test_conditional_rebinding_star_import_and_later_local_are_ambiguous(self):
        cases = [
            (b"from helpers import f\nif flag:\n    f = other\ndef test_name():\n    assert f()\n", 5, 2),
            (b"from helpers import f\nfrom other import *\ndef test_name():\n    assert f()\n", 4, 2),
            (b"from helpers import f\ndef test_name():\n    assert f()\n    f = other\n", 3, 1),
            (b"from helpers import f\ndef test_name():\n    global f\n    assert f()\n", 4, 1),
        ]
        for data, line, count in cases:
            with self.subTest(data=data):
                entry, = describe(data, _TEST_PATH, line)["bindings"]
                self.assertEqual(("ambiguous", count), (entry["kind"], entry["known"]))
                self.assertNotIn("origin", entry)

    def test_encoding_boundaries_and_syntax_failure(self):
        data = "# coding: latin-1\r\nimport pytest\r\n@pytest.mark.skip\r\ndef test_accent():\r\n    assert 'café'\r\n".encode("latin-1")
        result = describe(data, _TEST_PATH, 3, 8)
        self.assertEqual({"name": "test_accent", "line": 4, "start_line": 3, "end_line": 5},
                         result["owner"]["function"])
        self.assertEqual({"line": 5, "text": "    assert 'café'"}, result["excerpt"][-1])
        self.assertTrue(result["eof"])
        self.assertFalse(result["truncated"])
        self.assertEqual("line-out-of-range", describe(data, _TEST_PATH, 6)["state"])
        self.assertEqual("line-out-of-range", describe(b"", _TEST_PATH, 1)["state"])
        self.assertEqual("invalid-range", describe(data, _TEST_PATH, 2, 1)["state"])
        self.assertEqual("decode-error", describe(b"# coding: missing-encoding\n", _TEST_PATH, 1)["state"])
        broken = describe(b"def test_broken(\n", _TEST_PATH, 1, 1)
        self.assertEqual("syntax-error", broken["state"])
        self.assertEqual("def test_broken(", broken["excerpt"][0]["text"])

    def test_excerpt_limits_lines_and_characters(self):
        data = b"# short\n" * 30
        page = describe(data, _TEST_PATH, 1, 30)
        self.assertEqual((24, 24, 25, True),
                         (len(page["excerpt"]), page["excerpt_end_line"], page["next_line"], page["truncated"]))
        page = describe(data, _TEST_PATH, 25, 30)
        self.assertEqual(6, len(page["excerpt"]))
        self.assertFalse(page["truncated"])
        self.assertNotIn("next_line", page)
        data = b"# short\n#" + b"x" * 5000 + b"\n# last\n"
        page = describe(data, _TEST_PATH, 1, 3)
        self.assertEqual(2, page["next_line"])
        page = describe(data, _TEST_PATH, 2, 3)
        self.assertEqual(4096, len(page["excerpt"][0]["text"]))
        self.assertTrue(page["excerpt"][0]["truncated"])
        self.assertTrue(page["text_truncated"])
        self.assertEqual(3, page["next_line"])
