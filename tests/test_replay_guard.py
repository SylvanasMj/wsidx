"""Saved direct queries must respect the same ownership as panel queries."""

from pathlib import Path
from unittest import TestCase, mock

from test_correctness_milestone import make_workspace
from wsidx_core.cli import main
from wsidx_core.report import collect_records


class ReplayGuardTests(TestCase):
    def query(self, *argv, code=0):
        with collect_records() as rows:
            actual = main(argv, client={"model": "test"})
        self.assertEqual(code, actual, (argv, rows))
        return rows

    def test_current_and_saved_commands_after_split(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as scratch:
                root = Path(scratch).resolve()
                lib = root / "lib"
                qa = lib / "qa"
                qa.mkdir(parents=True)
                (lib / "paint.py").write_text("color = 'blue'\n")
                (qa / "test_paint.py").write_text("from paint import color\ndef test_color(): assert color\n")
                (root / "archive/lib").mkdir(parents=True)
                (root / "archive/lib/paint.py").write_text("color = 'red'\n")
                top = ("--root", str(root))
                child = ("--root", str(lib))
                self.query(*top, "panel", "register", "box", "lib")
                for prefix in (top, child):
                    self.query(*prefix, "project", "enable", "--storage", storage)
                ask = (*top, "panel", "ask", "refs", "box:paint.py", "--brief")
                old = self.query(*ask)[0]["routes"][0]["generation_id"]
                expand = (*top, "panel", "expand", "refs", "box:paint.py", "--generation")
                for path in ("lib/paint.py", "box:paint.py", "./lib/paint.py"):
                    header, = self.query(*top, "refs", path, "--nearest")
                    self.assertIsNone(header["resolved"])
                    refs = header["panel_hint"]["command"]
                    self.assertEqual(1, self.query(*refs)[0]["hits"])
                filtered, = self.query(*refs, "--state", "candidate")
                self.assertEqual(0, filtered["hits"])
                self.assertEqual("archive/lib/paint.py", self.query(*top, "refs", "paint.py")[0]["resolved"])
                check = self.query(*top, "check", "lib/paint.py", "--brief", "--depth=1",
                                   "--task=color")[0]["targets"][0]["panel_hint"]["command"]
                self.assertEqual(1, len(self.query(*check, "--cases")[0]["targets"]))
                self.query(*child, "panel", "register", "qa", "qa")
                stale = self.query(*expand, old, code=2)[0]["routes"][0]
                self.assertEqual([*child, "panel", "maintain"], stale["hint"])
                with mock.patch("wsidx_core.validation.run_validation") as execute:
                    for command in (refs, check, [*check, "--run", "ignored"]):
                        error, = self.query(*command, code=2)
                        self.assertEqual("scope-outdated", error["state"])
                        self.assertEqual([*child, "panel", "maintain"], error["hint"])
                    execute.assert_not_called()
                self.query(*error["hint"])
                refused, = self.query(*expand, old, code=2)
                route = refused["routes"][0]
                self.assertEqual(old, route["generation_id"])
                self.assertEqual("scope-outdated" if storage == "jsonl" else "generation-unavailable", route["state"])
                self.assertNotIn("hint", route)
                self.assertIn("panel ask", route["message"])
                current = self.query(*ask)[0]["routes"][0]["generation_id"]
                self.assertNotEqual(current, old)
                self.assertFalse(self.query(*expand, current)[0]["partial"])
                self.assertEqual(0, self.query(*refs)[0]["hits"])
                self.assertEqual(0, self.query(*check)[0]["scan"]["files_read"])

    def test_mount_changes_package_name_without_changing_child_directories(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as scratch:
                root = Path(scratch).resolve()
                src = root / "src/beacon"
                src.mkdir(parents=True)
                (src / "flag.py").write_text("unit = 1\n")
                (src / "caller.py").write_text("from beacon import flag\n")
                self.query("--root", str(src), "project", "enable", "--storage", storage)
                self.query("--root", str(root), "panel", "register", "library", "src/beacon")
                refs = ("--root", str(src), "refs", "./flag.py", "--state=verified")
                error, = self.query(*refs, code=2)
                self.assertEqual("scope-outdated", error["state"])
                self.query(*error["hint"])
                self.assertEqual("caller.py", self.query(*refs)[1]["path"])
