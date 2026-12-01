"""Positive and negative binding evidence, and one parse per tracked Python source."""
import ast
from collections import Counter
from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import python_imports
from wsidx_core.generation_store import current_index_dir, index_read_scope, read_manifest


class PythonEvidenceTests(unittest.TestCase):
    def test_literal_calls_keep_the_binding_at_the_point_of_execution(self):
        binding = "from importlib import import_module as load\n"
        replace = "from hooks import preview as load\n"
        samples = {
            "ordered.py": binding + "real = load('dep')\n" + replace + "sample = load('dep')\n",
            "same_line.py": binding + "load('dep'); load = print; load('dep')\n",
            "rhs.py": binding + "load = load('dep')\nload('dep')\n",
            "function.py": ("def read():\n    " + binding + "    real = load('dep')\n    " + replace
                            + "    sample = load('dep')\n"),
            "unbound.py": binding + "def read():\n    load('dep')\n    load = print\n",
            "conditional.py": binding + "if flag:\n    load = print\nload('dep')\n",
            "guarded.py": ("if __name__ == '__main__':\n    " + binding + "    load('dep')\n"
                           "else:\n    load('dep')\nload('dep')\n"),
            "nested.py": ("def read(flag):\n    if flag:\n        " + binding + "        load('dep')\n"
                          "    else:\n        load('dep')\n    load('dep')\n"),
            "branches.py": ("if flag:\n    " + binding + "else:\n    " + binding + "load('dep')\n"),
            "try_body.py": ("try:\n    " + binding + "    load('dep')\nexcept Exception:\n    load('dep')\n"
                            "else:\n    load('dep')\nload('dep')\n"),
            "with_body.py": ("with manager():\n    " + binding + "    load('dep')\nload('dep')\n"),
            "loop.py": ("for item in items:\n    " + binding + "    load('dep')\n"
                        "else:\n    load('dep')\nload('dep')\n"),
            "carried.py": (binding + "for item in items:\n    load('dep')\n    if item:\n        load = print\n"
                           "load('dep')\n"),
            "while.py": ("while active:\n    " + binding + "    load('dep')\nload('dep')\n"),
            "case.py": ("match value:\n    case 0:\n        " + binding + "        load('dep')\n"
                        "    case _:\n        load('dep')\nload('dep')\n"),
            "guard_capture.py": (binding + "match value:\n    case load if False:\n        pass\n"
                                 "    case _:\n        load('dep')\nload('dep')\n"),
            "deferred.py": binding + "def later(): return load('dep')\n" + replace + "later()\n",
            "generator.py": binding + "later = (load('dep') for _ in [1])\n" + replace + "list(later)\n",
            "restored.py": binding + "from hooks import *\nload('dep')\n" + binding + "load('dep')\n",
            "patched.py": ("import importlib as first, importlib as second\nfrom unittest.mock import patch as p\n"
                           "with p.object(first, 'import_module', return_value=None):\n    second.import_module('dep')\n"
                           "with p.object(first, 'reload', return_value=None):\n    second.import_module('dep')\n"
                           "with p.object(unrelated, 'import_module', return_value=None):\n    second.import_module('dep')\n"
                           "first.import_module('dep')\n"),
            "transparent.py": ("import importlib as lib\nfrom hooks import transparent as p\n"
                               "with p.object(lib, 'import_module'):\n    lib.import_module('dep')\n"),
        }
        expected = {("ordered.py", 2), ("same_line.py", 2), ("rhs.py", 2), ("function.py", 3),
                    ("restored.py", 5), ("patched.py", 6), ("patched.py", 8), ("patched.py", 9),
                    ("transparent.py", 4), ("guarded.py", 3), ("nested.py", 4), ("branches.py", 5),
                    ("try_body.py", 3), ("try_body.py", 7), ("with_body.py", 3),
                    ("loop.py", 3), ("while.py", 3), ("case.py", 4)}
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as tmp:
                root = Path(tmp)
                (root / "dep.py").touch()
                (root / "hooks.py").write_text("preview = print\n")
                for path, source in samples.items():
                    (root / path).write_text(source)
                self.assertEqual(0, run_cli(root, "project", "enable", "--storage", storage)[0])
                code, rows, _ = run_cli(root, "refs", "dep.py", "--occurrences")
                self.assertEqual(0, code)
                actual = [(row["path"], occ["line"]) for row in rows
                          if row.get("form") == "python-dynamic-import" and row["verification_state"] == "verified"
                          for occ in (row, *row.get("additional_occurrences", ()))]
                self.assertCountEqual(expected, actual)

    def test_mock_patch_targets_scopes_and_decorators(self):
        imports = "import importlib as lib\nfrom unittest.mock import patch as replace\n"
        call = "lib.import_module('dep')"
        samples = {
            "string-context": (imports + "from importlib import import_module as saved\n"
                               "with replace(target='importlib.import_module'):\n"
                               "    saved('dep')\n    " + call + "\n"
                               "    from importlib import import_module as stub\n    stub('dep')\n" + call, [5, 9]),
            "unrelated-target": (imports + "with replace('importlib.reload'):\n    " + call, [4]),
            "transparent-alias": (imports + "from contextlib import nullcontext as replace\n"
                                  "with replace('importlib.import_module'):\n    " + call, [5]),
            "string-decorator": (imports + "@replace('importlib.import_module')\n"
                                 "def test_quote(stub, real=" + call + "):\n    " + call + "\n" + call, [4, 6]),
            "mock-module": ("import importlib as lib\nfrom unittest import mock as m\n"
                            "@m.patch.object(target=lib, attribute='import_module')\n"
                            "async def test_quote(stub):\n    " + call, []),
            "qualified": ("import importlib as lib\nimport unittest.mock\n"
                          "@unittest.mock.patch('importlib.import_module')\ndef test_quote(stub):\n    " + call, []),
            "decorated-generator": (imports + "@replace('importlib.import_module')\n"
                                    "def generate(stub):\n    yield " + call, [5]),
            "generator-with-patch": (imports + "def generate():\n"
                                     "    with replace('importlib.import_module'):\n        yield " + call, []),
        }
        for label, (text, expected) in samples.items():
            with self.subTest(label=label):
                rows, error = python_imports.read_imports(text, "use.py", {"dep.py"}, lambda _: False)
                self.assertIsNone(error)
                self.assertEqual(expected, sorted(line for line, items in rows.items()
                                                  if any(item[0] == "python-dynamic-import" for item in items)))

    def test_rebindings_do_not_claim_a_dynamic_import(self):
        binding = "from importlib import import_module as load\n"
        samples = {
            "valid.py": (binding + "load('dep')\n", 2),
            "wild.py": (binding + "from hooks import *\nload('dep')\n", None),
            "match.py": (binding + "def read(value):\n    match value:\n"
                         "        case {**load}:\n            return load('dep') if callable(load) else None\n", None),
            "global_write.py": (binding + "def reset():\n    global load\n    load = print\n"
                                "reset()\nload('dep')\n", None),
            "outer_write.py": ("def outer():\n    " + binding + "    def reset():\n"
                               "        nonlocal load\n        load = print\n    reset()\n    load('dep')\n", None),
            "local.py": ("from hooks import *\ndef reader():\n    " + binding + "    load('dep')\n", 4),
        }
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as tmp:
                root = Path(tmp)
                (root / "dep.py").touch()
                (root / "hooks.py").write_text("load = print\n")
                for name, (source, _) in samples.items():
                    (root / name).write_text(source)
                self.assertEqual(0, run_cli(root, "project", "enable", "--storage", storage)[0])
                code, rows, _ = run_cli(root, "refs", "dep.py")
                self.assertEqual(0, code)
                actual = {(r["path"], r["line"], r["verification_state"])
                          for r in rows if r.get("form") == "python-dynamic-import"}
                self.assertEqual({(p, line, "verified") for p, (_, line) in samples.items() if line}, actual)

    def test_ast_is_shared_without_changing_import_fast_path_or_parse_errors(self):
        with make_workspace() as tmp:
            root = Path(tmp)
            files = {"dep.py": "def val(x): return x\n", "use.py": "from dep import val\nval(1)\n",
                     "bad.py": "import (\n", "bad_plain.py": "def (: pass\n"}
            for name, text in files.items():
                (root / name).write_text(text)
            original = ast.parse
            counts = Counter()

            def counted(source, filename="<unknown>", *args, **kwargs):
                if filename in files:
                    counts[filename] += 1
                return original(source, filename, *args, **kwargs)

            with patch.object(ast, "parse", counted):
                self.assertEqual(0, run_cli(root, "build")[0])
                self.assertEqual({"bad.py": 1, "use.py": 1}, counts)
                counts.clear()
                self.assertEqual(0, run_cli(root, "project", "enable", "--storage", "sqlite")[0])
                self.assertEqual(dict.fromkeys(files, 1), counts)
                counts.clear()
                (root / "use.py").write_text("from dep import val\nval(1, 2)\n")
                self.assertEqual(0, run_cli(root, "project", "update", "use.py")[0])
                self.assertEqual({"use.py": 1}, counts)

            with index_read_scope():
                records = {r["path"]: r for r in read_manifest(current_index_dir(root))}
            self.assertEqual({"line": 1, "kind": "SyntaxError"}, records["bad.py"]["python_import_error"])
            self.assertNotIn("python_import_error", records["bad_plain.py"])
            with patch.object(ast, "parse", side_effect=AssertionError("unexpected parse")):
                self.assertEqual(({}, None), python_imports.read_imports("value = 1", "v.py", {}, lambda _: False))
