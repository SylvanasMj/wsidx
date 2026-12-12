"""Check the public handoff surface, including mistakes from independent sessions."""
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
import asyncio
import io
import json
import os
from pathlib import Path
from unittest import TestCase, mock

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import presentation
from wsidx_core.cli import main


class GuidanceTests(TestCase):
    def setUp(self):
        temp = make_workspace()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def cli(self, *argv, root=None, status=0):
        code, rows, err = run_cli(root or self.root, *argv)
        self.assertEqual(status, code, (argv, rows, err))
        return rows[0]

    def hint(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            main(["--root", str(self.root), *argv])
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        for line in err.getvalue().splitlines():
            if line.startswith('{"suggestion"'):
                message = json.loads(line)
                self.assertFalse(message["executed"])
                self.assertEqual(message["suggestion"][:2], ["--root", str(self.root)])
                return message["suggestion"][2:]

    def seed(self, store="sqlite"):
        lib, qa = self.root / "src/pkg", self.root / "tests"
        lib.mkdir(parents=True)
        qa.mkdir()
        (lib / "utils.py").write_text("def version(x): return x.rstrip('0.')\n")
        table = [("v" + str(i), str(i)) for i in range(13)]
        table[10] = ("100!0.0", "100!0")
        (qa / "test_utils.py").write_text(
            "import pytest\nfrom pkg.utils import version\n"
            "@pytest.mark.parametrize('value, expected', [\n"
            + "".join(f"    {pair!r},\n" for pair in table)
            + "])\ndef test_version(value, expected):\n    assert version(value) == expected\n")
        self.cli("panel", "register", "lib", "src/pkg")
        self.cli("panel", "register", "qa", "tests", "--depends-on", "lib")
        for folder in (lib, qa, self.root):
            self.cli("project", "enable", "--storage", store, root=folder)

    def test_only_suggest_on_parse_errors_and_preserve_opaque_values(self):
        with mock.patch("wsidx_core.commands.assist.cmd_check", side_effect=AssertionError("dispatched")):
            self.assertEqual(self.hint("line", "test path.py", "4", "7"),
                             ["line", "test path.py", "4", "--end-line", "7"])
            self.assertEqual(self.hint("line", "qa:test_utils.py:9"), ["line", "qa:test_utils.py", "9"])
            self.assertEqual(self.hint("panel", "ask", "--brief", "line", "tests/t.py", "4"),
                             ["line", "tests/t.py", "4", "--brief"])
            self.assertEqual(self.hint("panel", "line", "tests/t.py", "4", "--brief"),
                             ["line", "tests/t.py", "4", "--brief"])
            self.assertEqual(self.hint("panel", "ask", "read", "t.py", "4", "8", "--brief"),
                             ["line", "t.py", "4", "--end-line", "8", "--brief"])
            token = "a b | x & $z"
            fixed = self.hint("panel", "ask", "check", "lib:utils.py", "--task", "version", "--cases", token)
            self.assertEqual(fixed[-1], "--case-value=" + token)
            for words in (("line", "t.py", "5", "1"), ("ask", "maintain"),
                          ("ask", "check", "x", "--run", "test"), ("ask", "register", "x", "y"),
                          ("ask", "check", "x", "--cases", "value"), ("buildd",), ("ask", "--bad")):
                with self.subTest(argv=words):
                    self.assertIsNone(self.hint(*words))
        self.assertEqual([], list(self.root.iterdir()))

    def test_corrected_case_is_a_real_input_not_an_expected_value(self):
        self.seed()
        base = ("panel", "ask", "--brief", "--task=version", "check", "lib:utils.py")
        self.assertEqual(list(base), self.hint(*base[1:]))
        exact = self.hint(*base, "--cases", "100!0.0")
        hit = self.cli(*exact)["related_panels"][0]["task_tests"][0]
        self.assertEqual(["tests/test_utils.py::test_version"], hit["pytest"]["workspace_nodes"])
        item, = hit["case_lookup"]["matches"]
        self.assertEqual((14, 19, "100!0"), (item["line"], item["assertion_line"], item["expected"]["value"]))
        self.assertNotIn("cases", hit["parameterization"][0])
        miss = self.cli(*base, "--case-value", "100!0")["related_panels"][0]
        self.assertEqual("not-found", miss["scan"]["task"]["case_lookup"]["state"])
        sample = self.cli(*base, "--cases")["related_panels"][0]["task_tests"][0]
        excerpt = self.cli(*sample["parameterization"][0]["next_line"])
        self.assertIn("100!0.0", str(excerpt["excerpt"]))
        self.assertEqual("tests/test_utils.py", excerpt["path"])

    def test_filename_search_can_switch_to_a_brief_line_without_an_implicit_read(self):
        self.seed()
        with mock.patch.dict(os.environ, WSIDX_ADAPT="coach"):
            result = self.cli("panel", "ask", "search", "tests/test_utils.py", "--all", "--content", "--brief")
        self.assertIn("顶层 line", result["next_step"])
        full = self.cli("line", "qa:test_utils.py", "19")
        brief = self.cli("line", "qa:test_utils.py", "19", "--brief")
        self.assertEqual(full["bindings"], brief["bindings"])
        self.assertEqual(full["pytest"], brief["pytest"])
        self.assertEqual({"name": "test_version", "line": 18}, brief["owner"]["function"])

    def test_targeted_brief_omits_only_known_misses(self):
        self.seed()
        with (self.root / "tests/test_utils.py").open("a") as stream:
            stream.write("\n@pytest.mark.parametrize('src', ['abc'])\ndef test_other(src):\n"
                         "    assert version(src)\n"
                         "\n@pytest.mark.parametrize('src', values())\ndef test_unknown(src):\n"
                         "    assert version(src)\n")
        cmd = ("panel", "ask", "check", "lib:utils.py", "--brief", "--task=version", "--case-value=100!0.0")
        view = self.cli(*cmd)["related_panels"][0]
        self.assertEqual(1, view["omitted_nonmatches"])
        self.assertEqual(["matched", "unresolved"], [t["case_lookup"]["state"] for t in view["task_tests"]])
        self.assertEqual(3, len(self.cli(*cmd, "--cases")["related_panels"][0]["task_tests"]))

    def test_route_hints_are_verified_and_do_not_change_the_requested_scope(self):
        self.seed("jsonl")
        failed = self.cli("line", "qa:tests/test_utils.py", "19", "--brief", status=2)
        self.assertFalse(failed["executed"])
        self.assertNotIn("text", failed)
        self.assertEqual("qa:test_utils.py", self.cli(*failed["suggestion"])["target"])
        wrong = self.cli("line", "lib:tests/test_utils.py", "19", status=2)
        self.assertNotIn("suggestion", wrong)
        opts = ("--task=version", "--brief", "--case-value=100!0.0")
        local = self.cli("check", "lib:utils.py", *opts, status=5)
        self.assertEqual(0, local["scan"]["files_read"])
        doubled = self.cli("panel", "ask", "check", "lib:src/pkg/utils.py", *opts, status=5)["routes"][0]
        for failed in (local, doubled):
            cmd = failed["targets"][0]["panel_hint"]["command"]
            self.assertNotIn("--", cmd)
            self.assertEqual("lib:utils.py", cmd[-1])
            self.assertEqual("matched", self.cli(*cmd, "--cases")["related_panels"][0]["scan"]["task"]["case_lookup"]["state"])
        unknown = self.cli("panel", "ask", "check", "lib:src/pkg/absent.py", *opts, status=5)
        self.assertNotIn("panel_hint", unknown["routes"][0]["targets"][0])

    def test_styles_are_scoped_and_detach_cleanly(self):
        self.seed()
        identity = {"model": "example", "reasoning_effort": "low"}
        with mock.patch.dict(os.environ, WSIDX_ADAPT="auto", WSIDX_MODEL="example",
                             WSIDX_REASONING_EFFORT="low", WSIDX_PROFILES='{"example":{"low":"coach","high":"verify"}}'):
            self.assertEqual("coach", presentation.choose(identity))
            self.assertIsNone(presentation.choose({}))
            self.assertEqual("verify", presentation.choose({"preference": "verify"}))
            search = self.cli("panel", "ask", "search", "version", "--all", "--brief", "--content")
            self.assertIn("panel ask", search["next_step"])
            cmd = search["next_check"]
            original = self.cli(*cmd)
            os.environ["WSIDX_REASONING_EFFORT"] = "high"
            detailed = self.cli(*cmd)
            hit = detailed["related_panels"][0]["task_tests"][0]
            review = self.cli(*hit.pop("review_line"))
            self.assertEqual(19, review["line"])
            self.assertEqual(original, detailed)
            with mock.patch.object(presentation, "_profiles", return_value=None):
                self.assertEqual("guided", presentation.choose(identity))
                self.assertEqual(original, self.cli(*cmd))

    @mock.patch.dict(os.environ, WSIDX_ADAPT="guided")
    def test_bad_case_requests_never_run_tests(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_cli(self.root, "check", "test.py", "--case-value", "x", "--run", "test")
        self.seed()
        self.cli("panel", "ask", "check", "lib:utils.py", "--case-value", "v", status=2)

    @mock.patch.dict(os.environ, WSIDX_ADAPT="guided")
    def test_mcp_actions_round_trip(self):
        if not find_spec("mcp"):
            self.skipTest("optional MCP dependency unavailable")
        from mcp.client import Client
        from addons.mcp.wsidx_mcp import build_server

        self.seed()
        async def exercise():
            async with Client(build_server(self.root)) as client:
                async def call(**params):
                    reply = await client.call_tool("workspace_workflow", params)
                    self.assertFalse(reply.is_error, reply)
                    return json.loads(reply.content[0].text)
                query = dict(search="tests", path="lib:utils.py", task="version")
                results = await call(**query, cases=True)
                block = results["records"][0]["related_panels"][0]["task_tests"][0]["parameterization"][0]
                rows = await call(**block["next_line"])
                self.assertIn("100!0.0", str(rows["excerpt"]))
                exact = await call(**query, case_value="100!0.0")
                hit = exact["records"][0]["related_panels"][0]["task_tests"][0]
                self.assertEqual(14, hit["case_lookup"]["matches"][0]["line"])
        asyncio.run(exercise())
