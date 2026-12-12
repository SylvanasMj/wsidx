"""Regression coverage for optional analyzers and the edit verification workflow."""

from importlib.util import find_spec
from pathlib import Path
import json
import sys
import unittest
from unittest import mock
from zipfile import ZIP_DEFLATED, ZipFile
import zlib

from test_correctness_milestone import current_index_dir, make_workspace, run_cli


def write_package(path, parts):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as package:
        for name, body in parts.items():
            package.writestr(name, body)


def write_pdf(path, text):
    content = zlib.compress(b"BT /F1 12 Tf 20 30 Td (" + text.encode("ascii") + b") Tj ET")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 250 100] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        ("<< /Length %s /Filter /FlateDecode >>\nstream\n" % len(content)).encode()
        + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(("%s 0 obj\n" % number).encode() + body + b"\nendobj\n")
    table = len(output)
    output.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        output.extend(("%010d 00000 n \n" % offset).encode())
    output.extend(("trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n%s\n%%%%EOF\n" % table).encode())
    path.write_bytes(output)


def word_package(path, text):
    word_namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    write_package(path, {"word/document.xml": (
        f'<w:document xmlns:w="{word_namespace}"><w:body><w:p><w:r><w:t>{text}'
        f'</w:t></w:r></w:p></w:body></w:document>'
    )})


class ProjectAssistTests(unittest.TestCase):
    def call(self, root, *argv, code=0):
        actual, records, stderr = run_cli(root, *argv)
        self.assertEqual(code, actual, (argv, records, stderr))
        return records[0], records[1:]

    def test_office_content_and_extension_independent_target_matching(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "ui.tsx").write_text("export default 7\n", encoding="utf-8")
            (root / "custom.filefmt").write_text("payload\n", encoding="utf-8")
            (root / "tool.py").write_text("pass\n", encoding="utf-8")
            (root / "notes.md").write_text("See custom.filefmt, ui.tsx, tool.py.fake.\n", encoding="utf-8")
            word_package(root / "guide.docx", "Overview</w:t><w:tab/><w:t>ui.tsx\nWORD_BODY")
            # Leave a shared-string entry unused to confirm that extraction uses actual cells.
            write_package(root / "table.xlsx", {
                "xl/workbook.xml": "<workbook/>",
                "xl/sharedStrings.xml": ("<sst><si><r><t>EXCEL_</t></r><r><t>BODY</t></r></si>"
                                         "<si><t>UNUSED_STRING</t></si></sst>"),
                "xl/worksheets/sheet1.xml": ("<worksheet><sheetData><row><c t='s'><v>0</v></c>"
                                             "<c t='inlineStr'><is><t>INLINE_CELL</t></is></c>"
                                             "</row></sheetData></worksheet>"),
            })
            write_package(root / "slides.pptx", {
                "ppt/presentation.xml": "<presentation/>",
                "ppt/slides/slide1.xml": "<sld><p><r><t>SLIDE_</t></r><r><t>BODY</t></r></p></sld>",
            })
            self.call(root, "build")
            for term, path in (("WORD_BODY", "guide.docx"), ("EXCEL_BODY", "table.xlsx"),
                               ("INLINE_CELL", "table.xlsx"), ("SLIDE_BODY", "slides.pptx")):
                _, rows = self.call(root, "search", term, "--field", "content")
                self.assertEqual([path], [item["path"] for item in rows])
            self.assertEqual([], self.call(root, "search", "UNUSED_STRING", "--field", "content")[1])
            doc_edge = next(row for row in self.call(root, "refs", "ui.tsx")[1]
                            if row["path"] == "guide.docx")
            self.assertEqual("office", doc_edge["source_reader"])
            self.assertEqual("ui.tsx", doc_edge["token_literal"])
            self.assertEqual(["notes.md"], [row["path"] for row in self.call(root, "refs", "custom.filefmt")[1]])
            self.assertEqual([], self.call(root, "refs", "tool.py")[1])

    def test_quoted_relative_references_resolve_exact_path(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            for folder in ("web/ui", "web/mock"):
                (root / folder).mkdir(parents=True)
                (root / folder / "settings.js").write_text("export const theme = 'blue';\n", encoding="utf-8")
            (root / "web/app.js").write_text('import { theme } from "./ui/settings.js";\n', encoding="utf-8")
            (root / "web/missing.js").write_text('import { theme } from "./absent/settings.js";\n', encoding="utf-8")
            (root / "notes.md").write_text('See "../materials/settings.js" and settings.js\n', encoding="utf-8")
            self.call(root, "build")

            _, real = self.call(root, "refs", "web/ui/settings.js", "--state", "verified")
            self.assertEqual(["web/app.js"], [row["path"] for row in real])
            edge = real[0]
            self.assertEqual("relative-path", edge["form"])
            self.assertEqual(1, edge["candidates"])
            offset = edge["token_offset"]
            self.assertEqual("./ui/settings.js", edge["token_literal"])
            self.assertEqual("./ui/settings.js", edge["snippet"][offset:offset + len(edge["token_literal"])])
            _, mock_refs = self.call(root, "refs", "web/mock/settings.js")
            self.assertEqual([("notes.md", "candidate")],
                             [(row["path"], row["verification_state"]) for row in mock_refs])
            _, all_real = self.call(root, "refs", "web/ui/settings.js")
            self.assertEqual({"notes.md", "web/app.js"}, {row["path"] for row in all_real})
            external = (current_index_dir(root) / "external.jsonl").read_text(encoding="utf-8")
            self.assertIn(("notes.md", "settings.js"), {
                (row["from"], row["token"]) for row in map(json.loads, external.splitlines())
            })

    def test_from_package_imports_submodule_without_overriding_package_exports(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            package = root / "src/handoff"
            package.mkdir(parents=True)
            initializer = package / "__init__.py"
            initializer.write_text('"""Local package."""\n', encoding="utf-8")
            (package / "core.py").write_text("def current():\n    return 3\n", encoding="utf-8")
            (root / "tests").mkdir()
            test_path = "tests/test_package_api.py"
            (root / test_path).write_text("from handoff import core as policy\n", encoding="utf-8")
            target = "src/handoff/core.py"
            self.call(root, "build")

            _, rows = self.call(root, "refs", target, "--state", "verified")
            self.assertEqual([(test_path, "python-import", "core")],
                             [(row["path"], row["form"], row["token_literal"]) for row in rows])
            _, related = self.call(root, "check", target)
            self.assertEqual([test_path], [row["path"] for row in related if row.get("test_path")])
            self.call(root, "build", "--incremental")
            meta = json.loads((current_index_dir(root) / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["incremental"]["applied"])
            self.assertEqual(0, meta["content_scanned"])

            initializer.write_text("core = object()\n", encoding="utf-8")
            self.call(root, "build", "--incremental")
            active = current_index_dir(root)
            meta = json.loads((active / "meta.json").read_text(encoding="utf-8"))
            self.assertFalse(meta["incremental"]["applied"])
            self.assertIn("包初始化文件", meta["incremental"]["reason"])
            self.assertEqual([], self.call(root, "refs", target)[1])
            self.assertEqual([test_path], [row["path"] for row in self.call(root, "refs", "src/handoff/__init__.py")[1]])
            incremental_edges = (active / "edges.jsonl").read_bytes()
            self.call(root, "build", "--force")
            self.assertEqual(incremental_edges, (current_index_dir(root) / "edges.jsonl").read_bytes())

    def test_optional_pdf_reports_coverage_and_extracts_text_when_available(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            write_pdf(root / "guide.pdf", "PDF_BODY_TOKEN")
            (root / "notes.md").write_text("See guide.pdf\n", encoding="utf-8")
            meta, _ = self.call(root, "build")
            self.assertEqual(["notes.md"], [row["path"] for row in self.call(root, "refs", "guide.pdf")[1]])
            _, rows = self.call(root, "search", "PDF_BODY_TOKEN", "--field", "content")
            if find_spec("pypdf"):
                self.assertEqual({"read": 1}, meta["coverage"]["document_content"]["counts"])
                self.assertEqual(["guide.pdf"], [row["path"] for row in rows])
            else:
                self.assertEqual({"dependency-missing": 1}, meta["coverage"]["document_content"]["counts"])
                self.assertEqual([], rows)

    def test_removing_a_module_invalidates_the_previous_generation_profile(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "thing.md").write_text("Target\n", encoding="utf-8")
            word_package(root / "guide.docx", "Read thing.md")
            self.call(root, "build")
            self.call(root, "build", "--incremental")
            state = json.loads((current_index_dir(root) / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(state["incremental"]["applied"])
            self.assertEqual(0, state["content_scanned"])
            meta, _ = self.call(root, "--disable-module", "office", "ensure", "--rebuild")
            self.assertTrue(meta["analysis_profile_changed"])
            self.assertEqual([], self.call(root, "refs", "thing.md")[1])
            self.assertEqual(["guide.docx"], [row["path"] for row in self.call(root, "find", "guide.docx")[1]])
            state = json.loads((current_index_dir(root) / "meta.json").read_text(encoding="utf-8"))
            self.assertFalse(state["incremental"]["applied"])
            self.assertEqual({"disabled": 1}, state["coverage"]["document_content"]["counts"])
            self.call(root, "build", "--incremental")
            self.assertEqual(["guide.docx"], [row["path"] for row in self.call(root, "refs", "thing.md")[1]])

    def test_malformed_and_expansion_limited_documents_are_reported(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "broken.docx").write_bytes(b"bad file")
            word_package(root / "over.docx", "a" * 10_000)
            meta, _ = self.call(root, "build", "--content-cap-mb", "0.002")
            self.assertEqual({"over-limit": 1, "unreadable": 1},
                             meta["coverage"]["document_content"]["counts"])
            self.assertEqual(2, len(self.call(root, "find", ".docx")[1]))

    def test_context_reads_selected_manifest_declarations(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "src/demo").mkdir(parents=True)
            (root / "src/demo/cli.py").write_text("def start():\n    pass\n", encoding="utf-8")
            (root / "pyproject.toml").write_text(
                '[project.scripts]\nstart-demo = "demo.cli:start"\n', encoding="utf-8")
            (root / "web").mkdir()
            (root / "web/app.js").write_text("export const launch = 1;\n", encoding="utf-8")
            (root / "web/package.json").write_text(json.dumps({
                "main": "./app.js", "scripts": {"test": "node --test", "start": "node app.js", "lint": "lint"},
            }), encoding="utf-8")
            (root / "bad").mkdir()
            (root / "bad/package.json").write_text("{bad", encoding="utf-8")
            self.call(root, "build")

            meta, rows = self.call(root, "context", "--limit", "3")
            self.assertIn("live-project-manifest-declarations", meta["searched_forms"])
            shown = {row["path"]: row["declared"] for row in rows if "declared" in row}
            if sys.version_info >= (3, 11):
                scripts = shown["pyproject.toml"]["records"]
                self.assertEqual([{
                    "field": "project.scripts", "name": "start-demo", "role": "entry",
                    "value": "demo.cli:start", "indexed_targets": ["src/demo/cli.py"],
                }], scripts)
            else:
                self.assertEqual("toml-parser-unavailable", shown["pyproject.toml"]["state"])
            web = shown["web/package.json"]
            self.assertEqual(4, web["known"])
            self.assertTrue(web["truncated"])
            self.assertEqual(["web/app.js"], web["records"][0]["indexed_targets"])
            self.assertEqual(("test", "node --test"),
                             (web["records"][1]["role"], web["records"][1]["value"]))
            self.assertEqual("invalid", shown["bad/package.json"]["state"])

    def test_check_uses_offsets_and_recovers_from_missing_range(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            for name, text in {
                "settings.py": "value = 1\n",
                "service.py": "from settings import value\n",
                "test_service.py": "import service\n",
                "unrelated.md": "Read sentinel.md\n",
                "sentinel.md": "Unrelated\n",
            }.items():
                (root / name).write_text(text, encoding="utf-8")
            self.call(root, "build")
            exact, rows = self.call(root, "check", "settings.py")
            self.assertEqual("index", exact["graph_access"]["mode"])
            self.assertEqual(2, exact["graph_access"]["edges_read"])
            self.assertEqual(["service.py", "test_service.py"],
                             [row["path"] for row in rows if row["section"] == "related"])

            sidecar = current_index_dir(root) / "edges.idx.json"
            offsets = json.loads(sidecar.read_text(encoding="utf-8"))
            del offsets["ranges"]["settings.py"]
            sidecar.write_text(json.dumps(offsets), encoding="utf-8")
            recovered, fallback_rows = self.call(root, "check", "settings.py")
            self.assertEqual("scan-fallback", recovered["graph_access"]["mode"])
            self.assertEqual(3, recovered["graph_access"]["edges_read"])
            self.assertEqual(rows, fallback_rows)

    def test_check_distinguishes_exec_status_from_test_report_evidence(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "main.py").write_text("pass\n", encoding="utf-8")
            self.call(root, "build")
            command = ("--run", sys.executable, "-B", "-c")
            write_report = "import pathlib, sys; pathlib.Path('result.xml').write_text(sys.argv[1])"
            args = ("check", "main.py", "--junit-report", "result.xml", *command)

            plain, _ = self.call(root, "check", "main.py", *command, "pass")
            self.assertEqual("passed", plain["validation_state"])
            self.assertEqual("unverified", plain["test_execution"])
            verified, rows = self.call(root, *args, write_report,
                                       "<testsuite tests='2'><testcase/><testcase><skipped/></testcase></testsuite>")
            evidence = rows[-1]["test_evidence"]
            self.assertEqual(("passed", "observed"), (verified["validation_state"], verified["test_execution"]))
            self.assertEqual((2, 1, 1), (evidence["tests"], evidence["executed"], evidence["skipped"]))
            stale, _ = self.call(root, *args, "pass", code=5)
            self.assertEqual(("test-report-unverified", "unchanged"),
                             (stale["validation_state"], stale["test_execution"]))
            empty, rows = self.call(root, *args, write_report, "<testsuite tests='0'/>", code=5)
            self.assertEqual("no-tests", empty["validation_state"])
            self.assertEqual(0, rows[-1]["test_evidence"]["executed"])
            failed, rows = self.call(root, *args, write_report,
                                     "<testsuite><testcase><failure/></testcase></testsuite>", code=5)
            self.assertEqual("failed", failed["validation_state"])
            self.assertEqual(1, rows[-1]["test_evidence"]["failures"])

    def test_context_and_checks_reach_the_callers_test_and_report_a_runtime_regression(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").touch()
            settings = root / "pkg/settings.py"
            settings.write_text("def current():\n    return 1\n", encoding="utf-8")
            (root / "pkg/service.py").write_text(
                "from .settings import current\n\ndef get():\n    return current()\n", encoding="utf-8")
            (root / "tests/test_service.py").write_text(
                "import unittest\nfrom pkg.service import get\n"
                "class TestService(unittest.TestCase):\n"
                "    def test_get(self):\n        self.assertEqual(1, get())\n", encoding="utf-8")
            (root / "main.py").write_text("import pkg.service\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            (root / "noise.md").write_text("from settings import current\n", encoding="utf-8")
            self.call(root, "build")

            meta, rows = self.call(root, "context", "--task", "service")
            self.assertEqual(["--root", str(root), "focus", "service"], meta["next_queries"]["task_files"])
            self.assertIn(("entry-name", "main.py"), {(row["section"], row["path"]) for row in rows})
            self.assertIn(("test-path", "tests/test_service.py"),
                          {(row["section"], row["path"]) for row in rows})
            _, rows = self.call(root, "refs", "pkg/settings.py")
            self.assertEqual(["pkg/service.py"], [row["path"] for row in rows])
            self.assertEqual("python-import", rows[0]["form"])
            snippet = rows[0]["snippet"]
            offset = rows[0]["token_offset"]
            self.assertEqual(".settings", snippet[offset:offset + len(".settings")])

            tests = ("--run", sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests")
            meta, rows = self.call(root, "check", "pkg/settings.py", *tests)
            self.assertEqual("passed", meta["validation_state"])
            self.assertEqual(2, next(row["distance"] for row in rows if row.get("test_path")))
            settings.write_text("def current():\n    return 2\n", encoding="utf-8")
            meta, rows = self.call(root, "check", "pkg/settings.py", *tests, code=5)
            self.assertEqual("syntax-ok", rows[0]["state"])
            self.assertEqual("changed", rows[0]["index_state"])
            self.assertEqual("failed", meta["validation_state"])
            self.assertIn("AssertionError", rows[-1]["stderr_tail"])
            settings.write_text("def current(:\n", encoding="utf-8")
            _, rows = self.call(root, "check", "pkg/settings.py", code=5)
            self.assertEqual("syntax-error", rows[0]["state"])
            self.assertEqual(1, rows[0]["line"])

    def test_impact_reports_number_of_history_rows_before_limiting(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            for name in ("seed.md", "a.md", "b.md"):
                (root / name).touch()
            self.call(root, "build")
            history = ([{"seed.md", "a.md"}] * 60 + [{"seed.md", "b.md"}] * 60, None)
            with mock.patch("wsidx_core.commands.graph.git_commits", return_value=history):
                _, rows = self.call(root, "impact", "seed.md", "--top", "1", "--min-lift", "0")
            metadata = next(row for row in rows if row.get("layer") == "Historical" and row["rec"] == "row")
            self.assertEqual(2, metadata["total_known"])
            self.assertEqual(1, metadata["returned"])
            self.assertTrue(metadata["truncated"])


    def test_content_search_reads_past_a_stale_size_hint(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            source = root / "example.md"
            source.write_text("old\n", encoding="utf-8")
            self.call(root, "build")
            source.write_text("old\n" + " filler" * 64 + " sentinel789\n", encoding="utf-8")
            _, rows = self.call(root, "search", "sentinel789", "--content", "--field", "content", "--no-fuzzy")
            self.assertEqual(["example.md"], [row["path"] for row in rows])

    def test_cochange_ranks_and_counts_pairs_from_the_requested_source(self):
        with make_workspace() as scratch:
            root = Path(scratch)
            for name in ("seed.md", "a.md", "z.md", "other.md"):
                (root / name).touch()
            self.call(root, "build")
            history = ([{"a.md", "seed.md"}] * 4 + [{"seed.md", "z.md"}]
                       + [{"a.md", "other.md"}] * 26, None)
            with mock.patch("wsidx_core.commands.graph.git_commits", return_value=history):
                _, rows = self.call(root, "impact", "seed.md", "--top", "1", "--min-lift", "0")
                best = next(row for row in rows if row.get("layer") == "Historical" and row["rec"] == "row2")
                self.assertEqual(("a.md", 0.8, 4), (best["path"], best["confidence"], best["co_commits"]))
                _, rows = self.call(root, "impact", "a.md", "--top", "2", "--min-lift", "0")
                reverse = next(row for row in rows if row.get("layer") == "Historical" and row.get("path") == "seed.md")
                self.assertEqual((0.133, 4), (reverse["confidence"], reverse["co_commits"]))
            with mock.patch("wsidx_core.commands.control.git_commits", return_value=history):
                _, rows = self.call(root, "cochange", "seed.md", "--top", "1")
                best = next(row for row in rows if row["rec"] == "row")
                self.assertEqual(("a.md", 0.8, 4), (best["also_change"], best["confidence"], best["co_commits"]))


if __name__ == "__main__":
    unittest.main()
