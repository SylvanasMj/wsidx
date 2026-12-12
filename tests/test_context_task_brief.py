"""Task follow-ups stay available and scoped in context briefs."""

import os
from pathlib import Path
import unittest

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.cli import main
from wsidx_core.report import collect_records


class ContextTaskBriefTests(unittest.TestCase):
    def call(self, root, *args, expected_code=0):
        code, rows, stderr = run_cli(root, *args)
        self.assertEqual(expected_code, code, (args, rows, stderr))
        return rows

    def test_brief_and_full_return_the_same_task_queries(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as scratch:
                root = Path(scratch)
                (root / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
                self.call(root, "project", "enable", "--storage", storage)
                baseline, = self.call(root, "context", "--brief")
                self.assertNotIn("next_queries", baseline)

                task = "getlist type"
                full = self.call(root, "context", "--task", task)[0]["next_queries"]
                brief, = self.call(root, "context", "--brief", "--task", task)
                task_queries = brief.pop("next_queries")
                self.assertEqual(
                    {"task_files": ["--root", str(root), "focus", task],
                     "task_text": ["--root", str(root), "search", task, "--content"]},
                    task_queries,
                )
                self.assertEqual(baseline, brief)
                self.assertEqual({key: full[key] for key in task_queries}, task_queries)

                dashed, = self.call(root, "context", "--brief", "--task=--help")
                for command, argv in (("focus", dashed["next_queries"]["task_files"]),
                                      ("search", dashed["next_queries"]["task_text"])):
                    self.assertEqual(command, self.call(root, *argv)[0]["cmd"])

    def test_panel_followups_target_the_selected_owner(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            child = root / "services"
            child.mkdir()
            (root / "cookie_root.py").write_text("cookie = 'secure'\n")
            (child / "cookie_child.py").write_text("cookie = 'secure'\n")
            self.call(root, "panel", "register", "backend", "services", "--topic", "cookie")
            self.call(child, "panel", "maintain")
            self.call(root, "panel", "maintain")

            no_task, = self.call(root, "panel", "ask", "context", "--brief")
            self.assertNotIn("next_queries", no_task["routes"][0])

            brief, = self.call(root, "panel", "ask", "context", "cookie secure", "--brief")
            route, = brief["routes"]
            self.assertEqual("backend", route["panel"])
            self.assertEqual("brief", brief["format"])
            queries = route["next_queries"]
            files = self.call(root, *queries["task_files"])
            self.assertEqual(["cookie_child.py"], [r["path"] for r in files if r.get("zone") == "core"])
            text, = self.call(root, *queries["task_text"])
            text_route, = text["routes"]
            self.assertEqual("backend", text_route["panel"])
            self.assertEqual(["cookie_child.py"], [r["path"] for r in text_route["matches"]])

            no_match, = self.call(root, "panel", "ask", "--brief", "--", "context", "--secure", expected_code=2)
            self.assertEqual([], no_match["routes"])
            retry, = self.call(root, *no_match["hint"])
            retry_route, = retry["routes"]
            self.assertEqual(".", retry_route["panel"])
            retry_queries = retry_route["next_queries"]
            self.assertEqual(["focus", "--", "--secure"], retry_queries["task_files"][-3:])
            self.assertEqual(".", self.call(root, *retry_queries["task_text"])[0]["routes"][0]["panel"])

    def test_full_context_templates_replay_from_the_original_directory(self):
        scratch = make_workspace()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        child = root / "unit source"
        child.mkdir()
        for folder, name in ((root, "top"), (child, "child")):
            (folder / "main.py").write_text(f"def {name}(): pass\n")
            (folder / f"test_{name}.py").write_text(f"from main import {name}\n")
        self.call(root, "panel", "register", "unit", child.name)
        self.call(child, "panel", "maintain")
        self.call(root, "panel", "maintain")
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(root)

        def query(*argv, cli_actions=True):
            with collect_records() as rows:
                code = main(argv, client={}, cli_actions=cli_actions)
            self.assertEqual(0, code, (argv, rows))
            return rows

        ask = ("panel", "ask", "--to=unit", "--full", "context")
        actions = query(*ask)[1]["record"]["next_queries"]
        for key in ("reference_lookup", "before_or_after_edit"):
            with self.subTest(key=key):
                *argv, placeholder = actions[key]
                self.assertEqual("<workspace-relative path>", placeholder)
                rows = query(*argv, "main.py")
                self.assertEqual(["test_child.py"], [r["path"] for r in rows[1:] if r["path"] != "main.py"])

        top = query("panel", "ask", "--to=.", "--full", "context")[1]["record"]["next_queries"]
        self.assertEqual(["refs", "<workspace-relative path>"], top["reference_lookup"])
        self.assertEqual(["check", "<workspace-relative path>"], top["before_or_after_edit"])
        bound = query("--root", str(root), *ask, cli_actions=False)[1]["record"]["next_queries"]
        self.assertEqual(top, bound)
        disabled = "--disable-module=office"
        tasked = query(disabled, *ask, "child")[1]["record"]["next_queries"]
        for argv in tasked.values():
            self.assertEqual(["--root", str(child), disabled], argv[:3])
