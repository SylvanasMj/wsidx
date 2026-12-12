"""Regression cases from a maintainer's first encounter with the public release."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli


class MaintainerInteraction(unittest.TestCase):
    def test_brief_scopes_entries_lookup_and_pipe(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "runner.cmd").write_text("@python runner.py")
            (root / "runner.py").write_text("import lib.worker\nimport lib.worker\n")
            lib = root / "lib"
            lib.mkdir()
            (lib / "__init__.py").touch()
            (lib / "worker.py").write_text("value = 1\n")
            (root / "also.py").write_text("import lib.worker\n")
            self.assertEqual(0, run_cli(root, "project", "enable", "--storage", "sqlite")[0])
            code, rows, _ = run_cli(root, "panel", "ask", "context", "--to", ".", "--brief")
            self.assertEqual(0, code)
            self.assertIn("runner.py", rows[0]["routes"][0]["overview"]["entry-name"]["paths"])
            _, rows, _ = run_cli(root, "panel", "ask", "search", "worker.py", "--exact", "--brief")
            self.assertEqual(["lib/worker.py"], rows[0]["routes"][0]["paths"])
            (root / "new.py").write_text("import lib.worker\n")
            _, rows, _ = run_cli(root, "panel", "ask", "refs", "lib/worker.py", "--brief")
            brief = rows[0]
            route = brief["routes"][0]
            self.assertEqual("not-checked", route["new_paths"])
            item = next(r["item"] for r in route["references"] if r["path"] == "runner.py")
            def expand(brief):
                with patch("sys.stdin", io.StringIO(json.dumps(brief))):
                    return run_cli(root, "panel", "expand", "refs", "-", "--item", str(item), "--occurrence", "2")
            code, selected, stderr = expand(brief)
            self.assertEqual(0, code, selected)
            self.assertNotIn("--limit", stderr)
            self.assertEqual("indexed-snippet", selected[0]["text_form"])
            self.assertNotIn("truncated", selected[0]["routes"][0])
            self.assertEqual(2, selected[1]["occurrences"][0]["line"])
            self.assertEqual(2, expand(dict(brief, routes=[route, route]))[0])
            self.assertEqual(0, run_cli(root, "project", "update", "new.py")[0])
            self.assertNotEqual(0, expand(brief)[0])

    def test_behavior_candidate_without_import_edge(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "runner.py").write_text('print("reported-field")\n')
            (root / "test_cli.py").write_text('# assert unused == "reported-field"\n'
                                             'def test_cli():\n    assert run() == "reported-field"\n')
            self.assertEqual(0, run_cli(root, "build")[0])
            code, rows, _ = run_cli(root, "check", "runner.py")
            self.assertEqual(0, code)
            hint, = (r for r in rows if r.get("section") == "behavior-test")
            self.assertEqual(("test_cli.py", "candidate", [{"line": 3, "literal": "reported-field"}]),
                             (hint["path"], hint["verification_state"], hint["assertions"]))
            self.assertEqual("not-requested", rows[0]["test_execution"])
            _, rows, _ = run_cli(root, "check", "runner.py", "--graph-only")
            self.assertFalse(any(r.get("section") == "behavior-test" for r in rows))

    def test_wrapped_cli_assertions_rank_above_a_shared_literal(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "logic.py").write_text('state = "parcel-ready"\n')
            (root / "runner.py").write_text('from logic import state\nprint(state)\n')
            helper = ('from subprocess import check_output as run\nfrom sys import executable as python\n'
                      'def invoke():\n    return run([python, "-m", "runner"]).strip()\n')
            (root / "test_a.py").write_text('def test_other():\n    assert today() == "parcel-ready"\n')
            (root / "test_b.py").write_text(helper + 'def test_cli():\n    assert invoke() == "parcel-ready"\n')
            (root / "test_c.py").write_text(helper + 'def test_cli():\n    assert (\n'
                                             '        invoke() ==\n        "parcel-ready"\n    )\n')
            for backend in ("jsonl", "sqlite"):
                with self.subTest(backend=backend):
                    self.assertEqual(0, run_cli(root, "project", "enable", "--storage", backend)[0])
                    _, rows, _ = run_cli(root, "check", "logic.py")
                    hits = [r for r in rows if r.get("section") == "behavior-test"]
                    self.assertEqual(["test_b.py", "test_c.py"], [r["path"] for r in hits])
                    wrapped, = hits[1]["assertions"]
                    self.assertEqual((6, 8), (wrapped["line"], wrapped["literal_line"]))
                    self.assertEqual({"path": "runner.py", "line": 4,
                                      "indexed_import": {"to": "logic.py", "line": 1, "distance": 1}},
                                     wrapped["launch"])
                    weak, = [r for r in rows if r.get("section") == "behavior-literal"]
                    self.assertEqual(("test_a.py", "shared-literal-only"), (weak["path"], weak["basis"]))
                    _, limited, _ = run_cli(root, "check", "logic.py", "--limit", "1")
                    self.assertEqual(["test_b.py"], [r["path"] for r in limited
                                                    if r.get("section") == "behavior-test"])
                    self.assertTrue(limited[0]["truncated"])

    def test_no_cli_promotion_for_shadowed_names_or_another_entry(self):
        from wsidx_core.behavior_tests import _evidence

        for args, helper, tail in (
            ('sys.executable, "-m", "others.runner"', "", ""),
            ('sys.executable, "others/runner.py"', "", ""),
            ('sys.executable, "-m", "runner"', "", ', env={}'),
            ('sys.executable, "-m", "runner"', "    run_cli = lambda: True\n", ""),
            ('sys.executable, "-m", "runner"', "    subprocess = other\n", ""),
        ):
            with self.subTest(args=args, helper=helper, tail=tail):
                source = ('import subprocess, sys\ndef run_cli():\n'
                          f'    return subprocess.run([{args}]{tail})\ndef test_result():\n'
                          f'{helper}    assert run_cli() == "parcel-ready"\n')
                evidence, launches = _evidence(source.encode(), {b"parcel-ready"}, {"runner.py": None},
                                               {"runner.py": {}, "others/runner.py": {}})
                self.assertFalse(launches, evidence)
                self.assertEqual("parcel-ready", evidence[0]["literal"])

    def test_assertion_traces_a_local_subprocess_result_instead_of_a_shared_word(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "billing.py").write_text('def status(): return "invoice-paid"\n')
            (root / "runner.py").write_text('from billing import status\nprint(status())\n')
            (root / "test_a_dictionary.py").write_text(
                'def test_word():\n    word = "invoice-paid"\n    assert word == "invoice-paid"\n')
            (root / "test_runner.py").write_text(
                'import subprocess, sys\ndef test_cli():\n'
                '    actual = subprocess.run([sys.executable, "-m", "runner"], capture_output=True, text=True)\n'
                '    value: str = actual.stdout.strip()\n'
                '    assert value == "invoice-paid"\n')
            for storage in ("jsonl", "sqlite"):
                with self.subTest(storage=storage):
                    self.assertEqual(0, run_cli(root, "project", "enable", "--storage", storage)[0])
                    code, rows, _ = run_cli(root, "check", "billing.py", "--limit", "1")
                    self.assertEqual(0, code)
                    hint, = [r for r in rows if r.get("section") == "behavior-test"]
                    self.assertEqual(("test_runner.py", "assertion-and-cli-launch"), (hint["path"], hint["basis"]))
                    assertion, = hint["assertions"]
                    self.assertEqual((5, {"name": "value", "line": 4}, 3),
                                     (assertion["line"], assertion["assignment"], assertion["launch"]["line"]))
                    self.assertEqual(1, rows[0]["behavior_test_search"]["literal_only"])

    def test_local_result_evidence_stops_at_rebinding_control_flow_and_scope(self):
        import textwrap
        from wsidx_core.behavior_tests import _evidence

        launch = 'subprocess.check_output([sys.executable, "-m", "runner"], text=True).strip()'
        check = 'assert actual == "invoice-paid"'
        def classify(body, preamble=""):
            source = ('import subprocess, sys\n' + preamble + 'def test_first():\n'
                      + textwrap.indent(body, '    ') + '\n')
            return _evidence(source.encode(), {b"invoice-paid"}, {"runner.py": None},
                             {"runner.py": {}, "other.py": {}})

        for body, preamble in [(f'actual = {launch}\nself.assertEqual(actual, "invoice-paid")', ""),
                               (f'actual = invoke()\n{check}', f'def invoke():\n    return {launch}\n'),
                               (f'actual = {launch}\n{check}', 'def unrelated():\n    global actual\n')]:
            evidence, launches = classify(body, preamble)
            self.assertTrue(launches, evidence)
            self.assertEqual("actual", evidence[0]["assignment"]["name"])
        cases = [
            f'actual = {launch}\nactual = "wrong"\n{check}',
            f'actual = {launch}\nactual = subprocess.check_output([sys.executable, "-m", "other"])\n{check}',
            f'actual = {launch}\nif flag:\n    actual = fake()\n{check}',
            f'if flag:\n    actual = {launch}\n{check}',
            f'actual = (lambda: {launch})\n{check}',
            f'global actual\nactual = {launch}\n{check}',
            f'actual = {launch}\nassert [actual for actual in values] == "invoice-paid"',
            f'actual = {launch}\ndef nested(actual):\n    {check}',
        ]
        for body in cases:
            with self.subTest(body=body):
                evidence, launches = classify(body)
                self.assertFalse(launches, evidence)
                self.assertEqual("invoice-paid", evidence[0]["literal"])
        conditional = f'def invoke():\n    if flag:\n        return "invoice-paid"\n    return {launch}\n'
        self.assertFalse(classify(f'actual = invoke()\n{check}', conditional)[1])

    def test_no_test_reads_for_plain_module_without_a_contract_or_known_entry(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "models.py").write_text("value = 1\n")
            (root / "test_nothing.py").write_text("assert True\n")
            self.assertEqual(0, run_cli(root, "build")[0])
            _, rows, _ = run_cli(root, "check", "models.py")
            self.assertEqual(0, rows[0]["behavior_test_search"]["files_read"])

    def test_task_checks_find_source_lines_inside_tests_without_promoting_lexical_matches(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "logic.py").write_text("value = 1\n")
            source = (
                'def test_comment():\n'
                '    """groupby case_sensitive"""\n'
                '    assert True  # groupby case_sensitive\n'
                'def test_lookup():\n'
                '    assert render("regroupby case_sensitive_other")\n'
                'def test_signature(case_sensitive): assert render("groupby")\n'
                'class TestTemplates:\n'
                '    def test_options(self):\n'
                '        template = compile_text("|groupby(\'city\', case_sensitive=True)")\n'
                '        assert template.render()\n'
                'async def test_async_options():\n'
                '    assert await result.groupby(case_sensitive=True)\n'
                'def test_two_calls():\n'
                '    render("groupby"); render("case_sensitive")\n'
                'def test_nested():\n'
                '    def helper():\n'
                '        """groupby case_sensitive"""\n'
                '    assert helper() is None\n'
            )
            (root / "test_templates.py").write_text(source)
            self.assertEqual(0, run_cli(root, "project", "enable", "--storage", "sqlite")[0])
            code, rows, _ = run_cli(root, "check", "logic.py", "--task", "groupby case_sensitive")
            self.assertEqual(0, code)
            results = [r for r in rows if r.get("section") == "behavior-task"]
            self.assertEqual([("TestTemplates.test_options", 8, 9), ("test_async_options", 11, 12)],
                             [(r["function"], r["function_line"], r["line"]) for r in results])
            for result in results:
                self.assertEqual("candidate", result["verification_state"])
                self.assertEqual("test_templates.py", result["path"])
                self.assertEqual(source.splitlines()[result["line"] - 1].strip(), result["snippet"])
                self.assertEqual("unverified", result["pytest"]["verification_state"])
            self.assertEqual(
                [{"nodeid": "test_templates.py::TestTemplates::test_options", "class_line": 7,
                  "basis": "direct-definition"}],
                results[0]["pytest"]["nodes"],
            )
            self.assertEqual(
                [{"nodeid": "test_templates.py::test_async_options", "basis": "direct-definition"}],
                results[1]["pytest"]["nodes"],
            )
            self.assertEqual("not-requested", rows[0]["test_execution"])
            self.assertEqual(
                {"terms": ["case_sensitive", "groupby"], "known": 2, "returned": 2, "parse_skipped": 0},
                rows[0]["behavior_test_search"]["task"],
            )

            code, rows, stderr = run_cli(root, "panel", "ask", "check", ".:logic.py", "--limit", "1",
                                         "--task", "groupby case_sensitive")
            self.assertEqual(0, code, stderr)
            records = [r["record"] for r in rows[1:] if r.get("section") == "reply"]
            self.assertEqual([results[0]], [r for r in records if r.get("section") == "behavior-task"])
            self.assertTrue(records[0]["truncated"])
            self.assertEqual(1, records[0]["behavior_test_search"]["task"]["returned"])
            self.assertIn("--limit", records[0]["behavior_test_search"]["task"]["hint"])
            _, absent, _ = run_cli(root, "check", "logic.py", "--task", "missing_term")
            self.assertIn("搜索正文", absent[0]["behavior_test_search"]["task"]["hint"])

            _, graph, _ = run_cli(root, "check", "logic.py", "--graph-only")
            self.assertEqual({"state": "not-requested"}, graph[0]["behavior_test_search"])
            for flags in (("--task", "groupby", "--graph-only"), ("--task", "")):
                with self.assertRaises(SystemExit) as error:
                    run_cli(root, "check", "logic.py", *flags)
                self.assertEqual(2, error.exception.code)
            _, punctuation, _ = run_cli(root, "check", "logic.py", "--task", "!?")
            self.assertEqual([], punctuation[0]["behavior_test_search"]["task"]["terms"])
            self.assertEqual(0, punctuation[0]["behavior_test_search"]["files_read"])

    def test_task_check_distinguishes_mixin_definition_and_inherited_pytest_nodes(self):
        from wsidx_core.behavior_tests import _task_evidence

        source = (
            "import pytest as pt\n"
            "class _Mixin:\n"
            "    def test_basic_interface(self):\n"
            "        assert values.getlist(type=int)\n"
            "class TestMultiDict(_Mixin): pass\n"
            "class _Middle(TestMultiDict): pass\n"
            "@pt.mark.filterwarnings('ignore')\n"
            "class TestOrderedMultiDict(_Middle): pass\n"
            "class TestDisabled(_Mixin): __test__ = False\n"
            "class TestStillDisabled(TestDisabled): pass\n"
            "class TestEnabled(TestDisabled): __test__ = True\n"
            "class TestOverride(_Mixin):\n"
            "    def test_basic_interface(self): pass\n"
            "class TestAfterOverride(TestOverride): pass\n"
            "class TestAssignment(_Mixin): test_basic_interface = None\n"
            "class TestPossibleOverride(_Mixin):\n"
            "    if unknown: test_basic_interface = None\n"
            "class TestUnknown(_Mixin, Outside): pass\n"
            "class TestConstructed(_Mixin):\n"
            "    def __init__(self): pass\n"
            "class TestConstructedChild(TestConstructed): pass\n"
            "class TestReused(_Mixin): pass\n"
            "class TestReused: pass\n"
            "class TestChanged(_Mixin): pass\n"
            "TestChanged.test_basic_interface = None\n"
            + "".join(f"class TestExtra{i}(_Mixin): pass\n" for i in range(4))
        )
        path = "tests/test_datastructures.py"
        rows = _task_evidence(source.encode(), {"getlist", "type"}, path=path)
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual(("_Mixin.test_basic_interface", 3, 4), (row["function"], row["function_line"], row["line"]))
        self.assertEqual({
            "verification_state": "unverified",
            "known": 7,
            "truncated": True,
            "nodes": [
                {"nodeid": f"{path}::{name}::test_basic_interface", "class_line": line,
                 "basis": "same-file-inheritance"}
                for name, line in (("TestMultiDict", 5), ("TestOrderedMultiDict", 8), ("TestEnabled", 11),
                                   ("TestExtra0", 26), ("TestExtra1", 27))
            ],
        }, row["pytest"])

    def test_task_check_skips_unrelated_bodies_and_ignores_their_local_names(self):
        from wsidx_core import behavior_tests

        source = (
            b"import pytest\n"
            b"def test_earlier():\n    TestFees = None\n    pytest = None\n"
            b"class TestFees:\n"
            b"    @pytest.mark.slow\n"
            b"    def test_price(self):\n        check('fee rules')\n"
            b"def test_later(): pass\n"
        )
        with patch.object(behavior_tests, "_task_nodes", wraps=behavior_tests._task_nodes) as visit:
            row, = behavior_tests._task_evidence(source, {"fee", "rules"}, path="test_fees.py")
        self.assertEqual(["test_price"], [call.args[0].name for call in visit.call_args_list])
        self.assertEqual("test_fees.py::TestFees::test_price", row["pytest"]["nodes"][0]["nodeid"])

    def test_task_check_does_not_suggest_ambiguous_pytest_nodes(self):
        from wsidx_core.behavior_tests import _task_evidence

        cases = (
            ("test_values.py", "def test_getlist(): check('getlist type')\ndef test_getlist(): pass"),
            ("test_values.py", "class TestA:\n    def test_getlist(self): check('getlist type')\n"
                               "    def test_getlist(self): pass"),
            ("test_values.py", "class TestA:\n    global test_getlist\n"
                               "    def test_getlist(self): check('getlist type')"),
            ("test_values.py", "class _Mixin:\n    def test_getlist(self): check('getlist type')\n"
                               "class TestA(_Mixin): pass\nclass _Mixin: pass"),
            ("test_values.py", "def test_getlist(): check('getlist type')\ntest_getlist.__test__ = False"),
            ("test_values.py", "@external_decorator\ndef test_getlist(): check('getlist type')"),
            ("test_values.py", "import pytest\n@pytest.fixture\ndef test_getlist(): check('getlist type')"),
            ("tests/helpers.py", "def test_getlist(): check('getlist type')"),
        )
        for path, source in cases:
            with self.subTest(path=path, source=source):
                rows = _task_evidence(source.encode(), {"getlist", "type"}, path=path)
                self.assertEqual(1, len(rows))
                self.assertEqual({"verification_state": "unverified", "nodes": [], "known": 0, "truncated": False},
                                 rows[0]["pytest"])

    def test_task_and_assertion_selection_read_the_test_once(self):
        from wsidx_core.behavior_tests import find_behavior_tests

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            source = b'def test_result():\n    assert called("invoice-paid") == "groupby"\n'
            (root / "test_result.py").write_bytes(source)
            records = {"test_result.py": {}, "billing.py": {}}
            with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
                rows, scope = find_behavior_tests(root, records, {b"invoice-paid"}, 5,
                                                 entries={"billing.py": None}, named_entry=False, task="groupby")
            self.assertEqual(1, opened.call_count)
            self.assertEqual((1, len(source)), (scope["files_read"], scope["bytes_read"]))
            self.assertEqual(["behavior-test", "behavior-task"], [r["section"] for r in rows])

    def test_task_search_uses_compact_windows_on_long_lines(self):
        from wsidx_core.behavior_tests import _task_evidence

        cases = [
            ('def test_many():\n    ' + '; '.join(['f("groupby")'] * 4000 + ['f("case_sensitive")']), []),
            ('def test_repeated():\n    compile_text("|groupby ' + 'X' * 245
             + ' |groupby(case_sensitive=True)")', ["test_repeated"]),
            ('def test_unicode():\n    ' + '\u00e9' * 50
             + ' = None; compile_text("groupby(case_sensitive=True)")', ["test_unicode"]),
        ]
        for source, expected in cases:
            with self.subTest(test=source.splitlines()[0]):
                rows = _task_evidence(source.encode("utf-8"), {"groupby", "case_sensitive"})
                self.assertEqual(expected, [row["function"] for row in rows])
                for row in rows:
                    self.assertEqual(2, row["line"])
                    self.assertIn("groupby(case_sensitive=True)", row["snippet"])
                    self.assertLessEqual(len(row["snippet"]), 240)


    @unittest.skipUnless(os.name == "nt", "Windows process cwd")
    def test_deep_validation_reads_writes_and_counts_a_report_at_project_root(self):
        from wsidx_core.filesystem_paths import long_path
        from wsidx_core.validation import run_validation

        with tempfile.TemporaryDirectory() as scratch:
            base = Path(long_path(scratch))
            root = base.joinpath(*(["long-directory" * 4] * 6))
            root.mkdir(parents=True)
            marker, report = root / "marker", root / "suite.xml"
            marker.write_text("expected")
            try:
                program = ("from pathlib import Path\nassert Path('marker').read_text() == 'expected'\n"
                           "Path('suite.xml').write_text('<testsuite><testcase/></testsuite>')")
                result = run_validation(root, [sys.executable, "-c", program], 10, "suite.xml")
                self.assertEqual("passed", result["state"], result)
                self.assertEqual(1, result["test_evidence"]["executed"])
            finally:
                report.unlink(missing_ok=True)
                marker.unlink()
                while root != base:
                    root.rmdir()
                    root = root.parent
