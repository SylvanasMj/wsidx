"""Line and task evidence share conservative Python binding and pytest boundaries."""

import unittest

from wsidx_core.behavior_tests import _task_evidence
from wsidx_core.source_context import describe


_PATH = "tests/test_example.py"


class BindingBoundariesTests(unittest.TestCase):
    def test_nested_class_uses_its_own_outer_path_and_keeps_helper_ownership(self):
        source = b"""class TestLeft:
    class TestInner:
        def test_run(self):
            def helper():
                return True
            assert check_left(helper())
class TestRight:
    class TestInner:
        def test_run(self):
            assert check_right()
"""
        for line, outer, inner_line, term in ((6, "TestLeft", 2, "check_left"), (10, "TestRight", 8, "check_right")):
            with self.subTest(outer=outer):
                result = describe(source, _PATH, line)
                row, = _task_evidence(source, {term}, path=_PATH)
                self.assertEqual(row["pytest"], result["pytest"])
                self.assertEqual("unverified", result["pytest"]["verification_state"])
                node, = result["pytest"]["nodes"]
                self.assertEqual(f"{_PATH}::{outer}::TestInner::test_run", node["nodeid"])
                self.assertEqual(inner_line, node["class_line"])
        helper = describe(source, _PATH, 5)
        self.assertEqual("helper", helper["owner"]["function"]["name"])
        self.assertEqual(describe(source, _PATH, 6)["pytest"], helper["pytest"])

    def test_direct_unittest_class_requires_an_unshadowed_import(self):
        for statement, base in (("import unittest", "unittest.TestCase"), ("import unittest as ut", "ut.TestCase"),
                                ("from unittest import TestCase", "TestCase"),
                                ("from unittest import TestCase as Case", "Case")):
            with self.subTest(statement=statement):
                source = f"{statement}\nclass Arithmetic({base}):\n    def test_add(self): assert add()\n"
                result = describe(source.encode(), _PATH, 3)
                row, = _task_evidence(source.encode(), {"add"}, path=_PATH)
                self.assertEqual(result["pytest"], row["pytest"])
                node, = result["pytest"]["nodes"]
                self.assertEqual(f"{_PATH}::Arithmetic::test_add", node["nodeid"])

    def test_stubs_uncollected_outers_and_rebindings_produce_no_node(self):
        inner = "    class TestInner:\n        def test_name(self): pass\n"
        for source in (
            "class Helper:\n" + inner,
            "class TestOuter:\n    __test__ = False\n" + inner,
            "class TestOuter:\n    def __init__(self): pass\n" + inner,
            "class TestOuter:\n" + inner + "    TestInner = other\n",
            "class TestOuter:\n" + inner + "TestOuter.TestInner.__test__ = False\n",
            "from other import TestCase\nclass TestApp(TestCase):\n    def test_name(self): pass\n",
            "from unittest import TestCase\nTestCase = other\nclass TestApp(TestCase):\n    def test_name(self): pass\n",
            "class TestApp(ut.TestCase):\n    def test_name(self): pass\nimport unittest as ut\n",
            "import unittest\nclass TestTop:\n    unittest = other\n"
            "    class TestApp(unittest.TestCase):\n        def test_name(self): pass\n",
        ):
            with self.subTest(source=source):
                line = source[:source.index("def test_name")].count("\n") + 1
                result = describe(source.encode(), _PATH, line)
                self.assertEqual("test_name", result["owner"]["function"]["name"])
                self.assertEqual([], result["pytest"]["nodes"])
        stub = describe(b"def test_stub() -> None: ...", _PATH + "i", 1)
        self.assertEqual("test_stub", stub["owner"]["function"]["name"])
        self.assertEqual([], stub["pytest"]["nodes"])

    def test_assignment_keeps_callee_and_argument_imports_separate(self):
        source = b"""from jinja2 import Environment
from jinja2 import StrictUndefined
class TestEnv:
    def test_compile(self):
        env = Environment(undefined=StrictUndefined)
        assert env.from_string("test")
"""
        direct, argument = describe(source, _PATH, 5)["bindings"]
        self.assertEqual("callee", direct["role"])
        self.assertNotIn("role", argument)
        entry, = describe(source, _PATH, 6)["bindings"]
        row, = _task_evidence(source, {"from_string"}, path=_PATH)
        self.assertEqual([entry], row["bindings"])
        self.assertEqual(("callee", 1, "jinja2.Environment"), (entry["role"], entry["line"], entry["origin"]))
        hop, = entry["via"]
        self.assertEqual(("call-result", 5, "env.from_string"), (hop["kind"], hop["line"], hop["name"]))
        self.assertEqual([{"keyword": "undefined", "name": "StrictUndefined", "line": 2, "kind": "import",
                           "origin": "jinja2.StrictUndefined"}], hop["arguments"])

    def test_argument_hints_stop_at_simple_names_and_do_not_flatten_calls(self):
        source = b"""from lib import build, first, second
def test_example():
    if flag: first = second
    result = build(first, second(), *more, second, named=second, **extra)
    assert result.ok
"""
        entry, = describe(source, _PATH, 5)["bindings"]
        first, named = entry["via"][0]["arguments"]
        self.assertEqual({"position": 0, "name": "first", "kind": "ambiguous", "known": 1}, first)
        self.assertEqual(("named", "lib.second"), (named["keyword"], named["origin"]))
        source = b"from lib import build, item\nx = build(" + b"item," * 50 + b")\nassert x.ok"
        entry, = describe(source, _PATH, 3)["bindings"]
        self.assertEqual(4, len(entry["via"][0]["arguments"]))

    def test_dotted_import_binds_the_package_unless_explicitly_aliased(self):
        source = b"import urllib.parse\npackage = urllib\nassert package.__name__ == 'urllib'\n"
        entry, = describe(source, _PATH, 3)["bindings"]
        self.assertEqual(("urllib", "urllib.parse"), (entry["origin"], entry["imported"]))
        for statement in ("import urllib.parse as urllib", "from urllib import parse as urllib"):
            with self.subTest(statement=statement):
                direct, = describe(statement.encode() + b"\nassert urllib.__name__\n", _PATH, 2)["bindings"]
                self.assertEqual("urllib.parse", direct["origin"])
                self.assertNotIn("imported", direct)
