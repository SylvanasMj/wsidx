"""Exercise package bindings, published evidence and both incremental stores."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import python_imports
from wsidx_core.contracts import PYTHON_IMPORT_REVISION, SUBMODULE_CANDIDATE
from wsidx_core.freshness import relation_rule_status


class SubmoduleTests(unittest.TestCase):
    def call(self, root, *args, code=0):
        result, rows, errors = run_cli(root, *args)
        self.assertEqual(code, result, (args, rows, errors))
        return rows

    def fixture(self, root):
        package = root / "shipping"
        package.mkdir()
        init = package / "__init__.py"
        init.write_text('__version__ = "1"\n')
        (package / "http.py").write_text("VALUE = 1\n")
        (package / "rates.py").write_text("def submit(): pass\n")
        (root / "use.py").write_text("# consumer\nfrom shipping import http as api\n")
        (root / "other.py").write_text("from shipping import rates\n")
        (root / "downstream.py").write_text("import use\n")
        return init

    def test_candidate_keeps_package_and_does_not_certify_or_propagate(self):
        for store in ("jsonl", "sqlite"):
            with self.subTest(store=store), make_workspace() as tmp:
                root = Path(tmp)
                self.fixture(root).write_text("http: object\n")
                (root / "shipping/relative.py").write_text("from . import http\n")
                self.call(root, "project", "enable", "--storage", store)
                target = "shipping/http.py"
                refs = self.call(root, "refs", target)[1:]
                self.assertEqual({"shipping/relative.py", "use.py"}, {r["path"] for r in refs})
                for row in refs:
                    self.assertEqual((SUBMODULE_CANDIDATE, "candidate", "binding-unknown", "http"),
                                     (row["form"], row["verification_state"], row["resolution"], row["token_literal"]))
                for flags in (("--state", "verified"), ("--nearest", "--resolved", "--heuristic")):
                    self.assertEqual([], self.call(root, "refs", target, *flags)[1:])
                package = self.call(root, "refs", "shipping/__init__.py", "--state", "verified")
                self.assertIn("use.py", [row["path"] for row in package[1:]])
                related = self.call(root, "check", target, "--graph-only")
                self.assertEqual({"shipping/relative.py", "use.py"},
                                 {r["path"] for r in related if r.get("section") == "related"})
                brief, = self.call(root, "panel", "ask", "refs", ".:" + target, "--brief")
                route, = brief["routes"]
                hit, = [r for r in route["references"] if r["path"] == "use.py"]
                self.assertEqual(("candidate", 2), (hit["verification_state"], hit["line"]))
                _, proof = self.call(root, "panel", "expand", "refs", route["target"], "--generation",
                                     route["generation_id"], "--item", str(hit["item"]), "--occurrence", "1")
                self.assertIn("from shipping import http as api", proof["occurrences"][0]["snippet"])

    def test_member_changes_only_recheck_consumers_of_that_binding(self):
        for store in ("jsonl", "sqlite"):
            with self.subTest(store=store), make_workspace() as tmp:
                root = Path(tmp)
                init = self.fixture(root)
                self.call(root, "project", "enable", "--storage", store)
                path = "shipping/__init__.py"

                def change(source, *consumers):
                    init.write_text(source)
                    update, = self.call(root, "project", "update", path)
                    audit = update["audit"]
                    self.assertCountEqual([path, *consumers], [entry["path"] for entry in audit["source_reads"]])
                    return [(r["path"], r["verification_state"]) for r in self.call(root, "refs", "shipping/http.py")[1:]]

                self.assertEqual([("use.py", "candidate")], change('__version__ = "2"\n'))
                self.assertEqual([], change('__version__ = "2"\nhttp = "not a module"\n', "use.py"))
                self.assertEqual([("use.py", "candidate")], change('__version__ = "2"\n', "use.py"))
                self.assertEqual([("use.py", "verified")], change('"""package"""\n', "use.py", "other.py"))
                self.assertEqual([], change('http = object()\n', "use.py", "other.py"))
                self.assertEqual([], change("def __getattr__(name): return name\n", "use.py", "other.py"))
                self.assertEqual([("use.py", "candidate")],
                                 change("from .rates import submit\n", "use.py", "other.py"))
                self.assertEqual([("use.py", "candidate")], change("http: object\n"))
                self.assertEqual([("use.py", "candidate")], change("rates: object\nhttp: object\n"))
                self.assertEqual([], change("http: object = 'preview'\n", "use.py"))
                self.assertEqual([], change("http = 'preview'\nhttp: object\n"))
                self.assertEqual([("use.py", "candidate")], change("http: object\n", "use.py"))
                local = self.call(root, "refs", "shipping/http.py")[1:]
                self.call(root, "project", "update", "--reconcile")
                self.assertEqual(local, self.call(root, "refs", "shipping/http.py")[1:])

    def test_bare_annotation_preserves_other_top_level_bindings(self):
        for binding in ("import os as http", "from .rates import submit as http",
                        "def http(): pass", "class http: pass", "http = None"):
            with self.subTest(binding=binding):
                self.assertEqual(["http"], python_imports.initializer_bindings(f"{binding}\nhttp: object\n"))
                self.assertEqual(["http"], python_imports.initializer_bindings(f"http: object\n{binding}\n"))

    def test_older_python_rules_warn_before_refresh(self):
        with make_workspace() as tmp:
            root = Path(tmp)
            self.fixture(root).write_text("http: object\n")
            with (patch.object(python_imports, "REVISION", PYTHON_IMPORT_REVISION - 1),
                  patch.object(python_imports, "initializer_bindings", return_value=["http"])):
                self.call(root, "project", "enable", "--storage", "sqlite")
            args = ("panel", "ask", "refs", ".:shipping/http.py", "--brief")
            old = self.call(root, *args)[0]["routes"][0]
            self.assertEqual("python-imports", old["relation_rules"]["module"])
            self.assertEqual([], self.call(root, "refs", "shipping/http.py")[1:])
            blocked, = self.call(root, "project", "update", "use.py", code=2)
            self.assertEqual("reconcile-required", blocked["state"])
            self.assertEqual(old["generation_id"], self.call(root, *args)[0]["routes"][0]["generation_id"])
            self.call(root, "project", "update", "--reconcile")
            self.assertNotIn("relation_rules", self.call(root, *args)[0]["routes"][0])
            _, candidate = self.call(root, "refs", "shipping/http.py")
            self.assertEqual(("use.py", "candidate"), (candidate["path"], candidate["verification_state"]))
        disabled = {"analysis_profile": {"modules": {"python-imports": {"state": "disabled"}}}}
        self.assertEqual({}, relation_rule_status(disabled))
