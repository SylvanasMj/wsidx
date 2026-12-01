"""Python evidence keeps its source position and package identity across panel boundaries."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import current_index_dir, make_workspace, run_cli
from wsidx_core import python_imports
from wsidx_core.generation_store import current_index_dir as active_index
from wsidx_core.generation_store import generation_id_at, index_read_scope
from wsidx_core.panel_access import panel_snapshot


class ImportContextTests(unittest.TestCase):
    def setUp(self):
        workspace = make_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.package = self.root / "src" / "outer" / "inner"
        self.package.mkdir(parents=True)
        for directory in (self.package.parent, self.package):
            (directory / "__init__.py").write_text("", encoding="utf-8")

    def call(self, root, *args):
        code, rows, diagnostic = run_cli(root, *args)
        self.assertEqual(0, code, (args, rows, diagnostic))
        return rows

    def test_owning_package_preserves_qualified_and_relative_imports(self):
        (self.package / "core.py").touch()
        (self.package / "child").mkdir()
        (self.package / "child/__init__.py").touch()
        (self.package / "child/a.py").write_text(
            "from outer.inner.core import value\nfrom ..core import other\n"
            "from outer.inner import core\nfrom .. import core\n", encoding="utf-8")
        (self.package / "client.py").write_text(
            "from . import core\nfrom \\\n    outer.inner.core import other\n", encoding="utf-8")
        (self.package / "unrelated.py").write_text(
            "import core\nimport inner.core\nimport elsewhere.inner.core\n", encoding="utf-8")
        expected = {("child/a.py", n) for n in (1, 2, 3, 4)} | {("client.py", 1), ("client.py", 3)}
        for root, prefix in ((self.root, "src/outer/inner/"), (self.package, "")):
            with self.subTest(root=root):
                self.call(root, "build")
                _, *rows = self.call(root, "refs", prefix + "core.py", "--occurrences")
                self.assertEqual(expected, {
                    (row["path"].removeprefix(prefix), occurrence["line"])
                    for row in rows if row["form"] == "python-import" and row["verification_state"] == "verified"
                    for occurrence in (row, *row.get("additional_occurrences", ()))})

    def test_dynamic_literals_require_an_importlib_binding_and_keep_the_source_span(self):
        files = {"__init__.py", "target.py"}
        source = (
            "from importlib import import_module as load\n"
            "import importlib as library\n"
            "值 = load('outer.inner.target')\n"
            "library.import_module(name='.target', package='outer.inner')\n"
            "def shadow(load): return load('outer.inner.target')\n"
            "def helper():\n"
            "    from importlib import import_module as private\n"
            "    return private('outer.inner.target')\n"
            "private('outer.inner.target')\n"
            "load('outer.inner.' + variable)\n"
            "custom.import_module('outer.inner.target')\n"
            "load('outer.inner.target', name='outer.inner.target')\n"
            "load('missing')\n")
        for anchors in (False, True):
            facts, error = python_imports.read_imports(
                source, "loader.py", files, lambda _: True, anchors, root_package="outer.inner")
            self.assertIsNone(error)
            dynamic = {line: value for line, values in facts.items() for value in values
                       if value[0] == "python-dynamic-import"}
            self.assertEqual({3, 4, 8}, set(dynamic))
            for line, (_, name, offset, literal, paths) in dynamic.items():
                self.assertEqual("outer.inner.target", name)
                self.assertEqual(("target.py",), paths)
                self.assertEqual(literal, source.splitlines()[line - 1][offset:offset + len(literal)])
            self.assertEqual(anchors, 13 in facts)

    def test_added_and_removed_target_reanalyzes_only_its_importers(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as temp:
                pkg = Path(temp) / "example"
                pkg.mkdir()
                for name in ("__init__.py", "unrelated.py"):
                    (pkg / name).touch()
                (pkg / "caller.py").write_text(
                    "from importlib import import_module\nimport_module('example.target')\n", encoding="utf-8")
                self.call(pkg, "project", "enable", "--storage", storage)
                target = pkg / "target.py"
                target.touch()
                for action in ("add", "remove"):
                    if action == "remove":
                        target.unlink()
                    audit = self.call(pkg, "project", "update", "target.py")[0]["audit"]
                    self.assertIn("caller.py", audit["analyzed_sources"])
                    self.assertNotIn("unrelated.py", audit["analyzed_sources"])
                    if action == "add":
                        _, row = self.call(pkg, "refs", "target.py")
                        self.assertEqual(("caller.py", 2, "python-dynamic-import", "verified"),
                                         (row["path"], row["line"], row["form"], row["verification_state"]))

    def test_legacy_package_requires_maintenance_but_pinned_evidence_remains_readable(self):
        (self.package / "client.py").write_text("from outer.inner.core import value\n", encoding="utf-8")
        (self.package / "core.py").touch()
        with patch.object(python_imports, "REVISION", 3), patch.object(python_imports, "root_package", return_value=""):
            self.call(self.package, "panel", "maintain")
        generation = generation_id_at(current_index_dir(self.package))
        self.assertEqual("scope-outdated", panel_snapshot(self.package, [])[2])
        self.assertEqual("ready", panel_snapshot(self.package, [], generation)[2])
        self.call(self.package, "panel", "maintain")
        self.assertEqual("ready", panel_snapshot(self.package, [])[2])
        _, row = self.call(self.package, "refs", "core.py")
        self.assertEqual("client.py", row["path"])
        self.call(self.package, "--disable-module", "python-imports", "panel", "maintain")
        self.assertEqual("ready", panel_snapshot(self.package, [])[2])

    def test_namespace_panel_mount_unmount_and_incremental_from_import(self):
        for backend in ("sqlite", "jsonl"):
            with self.subTest(storage=backend), make_workspace() as temp:
                root = Path(temp)
                package = root / "src/beacon"
                package.mkdir(parents=True)
                (package / "caller.py").write_text("from beacon import flag\n", encoding="utf-8")
                (package / "other.py").write_text("import unrelated.beacon.flag\n", encoding="utf-8")
                self.call(package, "project", "enable", "--storage", backend)
                with index_read_scope():
                    old = generation_id_at(active_index(package))
                self.call(root, "panel", "register", "library", "src/beacon")
                lookup, = self.call(root, "panel", "ask", "search", "caller.py",
                                    "--to", "library", "--exact", "--brief")
                self.assertEqual(["caller.py"], lookup["routes"][0]["paths"])
                overview, = self.call(root, "panel", "ask", "context", "--to", "library")
                self.assertEqual(2, overview["routes"][0]["files_indexed"])
                code, rows, _ = run_cli(root, "panel", "ask", "refs", "library:caller.py", "--brief")
                self.assertEqual((2, "scope-outdated"), (code, rows[0]["routes"][0]["state"]))
                with index_read_scope():
                    self.assertEqual("ready", panel_snapshot(package, [], old)[2])
                self.call(package, "project", "update", "--reconcile")
                (package / "flag.py").touch()
                audit = self.call(package, "project", "update", "flag.py")[0]["audit"]
                self.assertIn("caller.py", audit["analyzed_sources"])
                self.assertNotIn("other.py", audit["analyzed_sources"])
                _, row = self.call(package, "refs", "flag.py")
                self.assertEqual(("caller.py", 1, "verified"), (row["path"], row["line"], row["verification_state"]))
                self.call(root, "panel", "unregister", "library")
                with index_read_scope():
                    self.assertEqual("scope-outdated", panel_snapshot(package, [])[2])
                self.call(package, "project", "update", "--reconcile")
                self.assertEqual(1, len(self.call(package, "refs", "flag.py")))

    def test_namespace_prefix_requires_a_mount_and_preserves_ambiguity(self):
        package = self.root / "lantern"
        package.mkdir()
        (package / "caller.py").write_text("import lantern.flag\n", encoding="utf-8")
        (package / "flag.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.call(package, "build")
        self.assertEqual(1, len(self.call(package, "refs", "flag.py")))
        self.call(self.root, "panel", "register", "library", "lantern")
        (package / "lantern").mkdir()
        (package / "lantern/flag.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.call(package, "panel", "maintain")
        for filename in ("flag.py", "lantern/flag.py"):
            _, row = self.call(package, "refs", filename)
            self.assertEqual(("caller.py", "candidate", 2),
                             (row["path"], row["verification_state"], row["candidates"]))

    def test_package_cross_anchors_match_qualified_name_only(self):
        files = {
            "src/lamp/__init__.py": "",
            "src/lamp/tools/flags.py": "VALUE = 1\n",
            "qa/right.py": "from lamp.tools.flags import VALUE\n",
            "qa/foreign.py": "from other.tools.flags import VALUE\nfrom tools.flags import VALUE\n",
            "spare/ignored.py": "from lamp.tools.flags import VALUE\n",
        }
        for relative, data in files.items():
            path = self.root / relative
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(data, encoding="utf-8")
        for name, directory, deps in (("api", "src/lamp", ()), ("tests", "qa", ("--depends-on", "api")),
                                      ("spare", "spare", ())):
            self.call(self.root, "panel", "register", name, directory, *deps)
        for path in (self.root, self.root/"src/lamp", self.root/"qa", self.root/"spare"):
            self.call(path, "panel", "maintain")
        _, *rows = self.call(self.root, "panel", "ask", "refs", "api:tools/flags.py")
        found = [(r["record"]["from"], r["record"]["line"], r["record"]["verification_state"])
                 for r in rows if r.get("section") == "cross-candidate"]
        self.assertEqual([("right.py", 1, "candidate")], found)
