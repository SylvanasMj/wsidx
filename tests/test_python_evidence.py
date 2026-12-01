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
