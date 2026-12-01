"""Acceptance tests for routing, scoped maintenance, and cross-panel evidence."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_correctness_milestone import TRIALBENCH, current_index_dir, make_workspace, read_jsonl, run_cli
from wsidx_core import panel_access
from wsidx_core.commands import assist, panel, query
from wsidx_core.filesystem_paths import display_path
from wsidx_core.panels import panel_lock


class PanelTests(unittest.TestCase):
    def setUp(self):
        workspace = make_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.backend = self.root / "services"
        self.login = self.backend / "auth"
        self.frontend = self.root / "web"
        self.other = self.root / "other"
        self.write("root.md", "workspace overview")
        self.write("services/guide.md", "service overview")
        self.write("services/auth/login_config.py", "SETTING = 1\n")
        self.write("services/auth/local_config.py", "SETTING = 2\n")
        self.write("services/auth/handler.py", "from login_config import SETTING\n")
        self.write("services/auth/consumer.py", "from local_config import SETTING\n")
        self.write("services/auth/test_handler.py", "import handler\n")
        self.write("web/client.py", "from services.auth import login_config\n")
        self.write("web/file_link.md", "See `../services/auth/login_config.py`")
        self.write("web/mention.md", "See login_config.py")
        self.write("web/wrong_path.md", "See `../other/login_config.py`")
        self.write("web/test_client.py", "import client\n")
        self.write("other/ignored_mention.md", "See login_config.py")

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def cli(self, *argv, root=None, code=0):
        result, records, diagnostics = run_cli(root or self.root, *argv)
        self.assertEqual(result, code, (argv, records, diagnostics))
        return records[0], records[1:]

    def call(self, *argv, **kwargs):
        return self.cli("panel", *argv, **kwargs)

    def register_tree(self):
        self.call("register", "后端", "services", "--topic", "backend")
        self.call("register", "后端/登录", "auth", "--topic", "登录", "--topic", "login")
        self.call("register", "前端", "web", "--topic", "frontend", "--depends-on", "后端/登录")
        self.call("register", "其他", "other")

    def maintain_tree(self):
        self.register_tree()
        for directory in (self.root, self.backend, self.login, self.frontend, self.other):
            self.call("maintain", root=directory)

    def test_scope_and_named_routes(self):
        self.maintain_tree()
        for directory, expected in (
            (self.root, {"root.md"}), (self.backend, {"guide.md"}),
            (self.login, {"login_config.py", "local_config.py", "handler.py",
                          "consumer.py", "test_handler.py"}),
        ):
            records = read_jsonl(current_index_dir(directory) / "manifest.jsonl")
            self.assertEqual({row["path"] for row in records}, expected)
        with mock.patch.object(panel, "load_index", side_effect=AssertionError("list loads no manifests")):
            meta, rows = self.call("list")
        self.assertEqual(meta["panels"], 5)
        self.assertEqual({row["panel"]: row["parent"] for row in rows},
                         {".": None, "后端": ".", "后端/登录": "后端", "前端": ".", "其他": "."})

        for command, query, extra, route_by in (
            ("refs", "services/auth/login_config.py", ["--local"], "workspace-path"),
            ("search", "login_config", ["--topic", "登录"], "topic"),
            ("context", "修改登录配置", [], "topic"),
            ("context", "overview", ["--to", "后端/登录"], "explicit"),
        ):
            meta, rows = self.call("ask", command, query, *extra)
            self.assertEqual(meta["route_by"], route_by)
            self.assertEqual({row["panel"] for row in rows}, {"后端/登录"})
        _, rows = self.call("ask", "search", "SETTING = 1", "--content", "--to", "后端/登录")
        self.assertTrue(any(row["record"].get("path") == "login_config.py" for row in rows))

    def test_declared_cross_panel_paths_imports_and_tests(self):
        self.maintain_tree()
        with mock.patch.object(assist, "load_index", wraps=assist.load_index) as opened:
            meta, rows = self.call("ask", "check", "后端/登录:login_config.py")
        self.assertEqual({Path(call.args[0].root) for call in opened.call_args_list},
                         {self.login, self.frontend})
        related = meta["related_panels"]
        self.assertEqual([row["panel"] for row in related], ["前端"])
        candidates = [row["record"] for row in rows if row["section"] == "cross-candidate"]
        self.assertEqual({(row["from"], row["match"]) for row in candidates},
                         {("client.py", "external-python-import"), ("file_link.md", "relative-path"),
                          ("mention.md", "filename")})
        self.assertTrue(all(row["verification_state"] == "candidate" and row["line"] for row in candidates))
        tests = {(row["panel"], row["record"].get("path")) for row in rows if row["record"].get("test_path")}
        self.assertEqual(tests, {("后端/登录", "test_handler.py"), ("前端", "test_client.py")})
        checks = [row for row in rows if row["section"] == "candidate-check"]
        self.assertTrue(all(row["verification_state"] == "candidate" for row in checks))
        graph = next(row["record"]["graph_access"] for row in rows
                     if row["panel"] == "后端/登录" and row["record"]["rec"] == "meta")
        self.assertEqual(graph["mode"], "index")
        limited, _ = self.call("ask", "refs", "后端/登录:login_config.py", "--limit", "1")
        self.assertTrue(limited["related_panels"][0]["truncated"])

    def test_ancestor_queries_use_qualified_evidence_and_skip_other_panels(self):
        self.write("entry.py", "from services.auth.login_config import SETTING\n")
        self.write("services/service.py", "from auth.login_config import SETTING\n")
        self.write("services/auth/__init__.py", "pass\n")
        self.write("services/runner.py", "import auth\n")
        self.write("bare.md", "Read login_config.py\n")
        self.write("other/other.py", "from services.auth.login_config import SETTING\n")
        self.maintain_tree()
        with mock.patch.object(panel_access, "current_index_dir", wraps=panel_access.current_index_dir) as opened:
            _, rows = self.call("ask", "refs", "后端/登录:login_config.py")
        matches = {(row["panel"], row["record"]["from"]) for row in rows
                   if row["section"] == "cross-candidate"}
        self.assertIn((".", "entry.py"), matches)
        self.assertIn(("后端", "service.py"), matches)
        self.assertNotIn((".", "bare.md"), matches)
        self.assertEqual({Path(call.args[0]) for call in opened.call_args_list},
                         {self.root, self.backend, self.login, self.frontend})
        _, rows = self.call("ask", "refs", "后端/登录:__init__.py")
        self.assertTrue(any(row["section"] == "cross-candidate" and row["panel"] == "后端"
                            and row["record"]["from"] == "runner.py" for row in rows))
        with mock.patch.object(panel_access, "current_index_dir", wraps=panel_access.current_index_dir) as opened:
            meta, _ = self.call("ask", "refs", "后端/登录:login_config.py", "--local")
        self.assertEqual(meta["related_panels"], [])
        self.assertEqual([Path(call.args[0]) for call in opened.call_args_list], [self.login])

    def test_only_child_needs_a_published_index_for_local_result(self):
        self.register_tree()
        self.call("maintain", root=self.login)
        self.call("maintain", root=self.frontend)
        meta, rows = self.call("ask", "refs", "后端/登录:login_config.py")
        self.assertFalse(meta["partial"])
        self.assertTrue(any(row["record"].get("path") == "handler.py" for row in rows))

    def test_extensionless_imports_preserve_ambiguity_and_exact_paths(self):
        self.write("services/auth/login_config.ts", "export const value = 1;\n")
        self.write("services/auth/login_config.js", "export const value = 2;\n")
        self.write("services/auth/pages/index.ts", "export const value = 3;\n")
        self.write("web/file.ts", "import { value } from '../services/auth/login_config.ts';\n")
        self.write("web/module.ts", "import { value } from '../services/auth/login_config';\n")
        self.write("web/directory.ts", "export { value } from '../services/auth/pages';\n")
        self.write("web/comment.ts", "// import { value } from '../services/auth/login_config';\n")
        self.write("web/string.ts", "const path = '../services/auth/login_config';\n")
        self.write("web/docs.md", "See '../services/auth/login_config'\n")
        self.maintain_tree()

        def matches(path):
            _, rows = self.call("ask", "refs", f"后端/登录:{path}")
            candidates = [row["record"] for row in rows if row["section"] == "cross-candidate"]
            self.assertTrue(all(row["verification_state"] == "candidate" for row in candidates))
            return {(row["from"], row["match"]) for row in candidates}

        self.assertEqual(matches("login_config.ts"), {("file.ts", "relative-path"),
                                                     ("module.ts", "extensionless-import")})
        self.assertEqual(matches("login_config.js"), {("module.ts", "extensionless-import")})
        self.assertEqual(matches("pages/index.ts"), {("directory.ts", "extensionless-import")})
        self.assertNotIn(("module.ts", "extensionless-import"), matches("login_config.py"))

    def test_literal_dynamic_imports_have_evidence_and_respect_the_optional_analyzer(self):
        self.write("web/loader.py", "import importlib as lib\n设置 = lib.import_module('services.auth.login_config')\n")
        self.write("web/relative.py", "from importlib import import_module as load\n"
                                     "value = load(name='.login_config', package='services.auth')\n")
        self.write("web/computed.py", "import importlib\n"
                                     "value = importlib.import_module('services.auth.' + name())\n")
        self.write("web/unrelated.py", "value = other.import_module('services.auth.login_config')\n")
        self.maintain_tree()

        def dynamic_anchors():
            _, rows = self.call("ask", "refs", "后端/登录:login_config.py")
            return [row["record"] for row in rows if row["section"] == "cross-candidate"
                    and row["record"]["match"] == "external-python-dynamic-import"]

        candidates = dynamic_anchors()
        self.assertEqual({row["from"] for row in candidates}, {"loader.py", "relative.py"})
        for row in candidates:
            self.assertEqual(row["line"], 2)
            self.assertEqual(row["verification_state"], "candidate")
            offset, literal = row["token_offset"], row["token_literal"]
            self.assertEqual(row["snippet"][offset:offset + len(literal)], literal)
        self.cli("--disable-module", "python-imports", "panel", "maintain", root=self.frontend)
        self.assertEqual(dynamic_anchors(), [])

    def test_local_update_and_pinned_generation(self):
        self.maintain_tree()
        index_before = {path: current_index_dir(path) for path in
                        (self.root, self.backend, self.login, self.frontend, self.other)}
        existing_ready = panel.ready_panel
        consumer = self.login / "consumer.py"
        original_times = consumer.stat()

        def publish_after_selection(tree, selected, **options):
            result = existing_ready(tree, selected, **options)
            if selected.id == "后端/登录":
                consumer.write_text("from login_config import SETTING\n", encoding="utf-8")
                os.utime(consumer, ns=(original_times.st_atime_ns, original_times.st_mtime_ns))
                published, _ = self.call("maintain", root=self.login)
                self.assertTrue(published["incremental"]["applied"])
            return result

        with mock.patch.object(panel, "ready_panel", side_effect=publish_after_selection):
            before, rows = self.call("ask", "refs", "后端/登录:login_config.py", "--local")
        self.assertFalse(any(row["record"].get("path") == "consumer.py" for row in rows))
        after, rows = self.call("ask", "refs", "后端/登录:login_config.py", "--local")
        self.assertTrue(any(row["record"].get("path") == "consumer.py" for row in rows))
        self.assertEqual(after["routes"][0]["generation"], before["routes"][0]["generation"] + 1)
        for path, index in index_before.items():
            if path != self.login:
                self.assertEqual(index, current_index_dir(path))
        steady, _ = self.call("maintain", root=self.login)
        self.assertEqual(steady["state"], "consistent")
        self.assertFalse(steady["rebuilt"])
        self.assertEqual(steady["generation"], after["routes"][0]["generation"])

    def test_ignored_ancestor_never_counts_child_files(self):
        self.write(".wsidxignore", "services/\n")
        self.call("register", "登录", "services/auth")
        visited = []
        os_walk = os.walk

        def record_walk(*args, **kwargs):
            for item in os_walk(*args, **kwargs):
                visited.append(Path(display_path(item[0])))
                yield item

        with mock.patch("wsidx_core.workspace_scan.os.walk", side_effect=record_walk):
            self.call("maintain")
            meta, _ = self.cli("stale")
        self.assertEqual(meta["state"], "consistent")
        self.assertIn(self.backend, visited)
        self.assertFalse(any(path.is_relative_to(self.login) for path in visited))
        index_meta = json.loads((current_index_dir(self.root) / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(index_meta["coverage"]["panel_boundaries"], ["services/auth"])
        self.assertEqual(index_meta["coverage"]["excluded_files"], 1)

    def test_attach_and_detach_invalidate_only_owner_scope(self):
        self.cli("build")
        self.call("maintain", root=self.login)
        child_index = current_index_dir(self.login)
        self.call("register", "登录", "services/auth")
        meta, _ = self.call("ask", "context", "--to", ".", code=2)
        self.assertEqual(meta["routes"][0]["state"], "scope-outdated")
        stale, _ = self.cli("stale")
        self.assertTrue(stale["panel_scope_changed"])
        ensured, _ = self.cli("ensure", "--rebuild")
        self.assertTrue(ensured["panel_scope_changed"])
        meta, _ = self.call("ask", "check", "services/auth/login_config.py", "--to", ".", code=2)
        self.assertEqual(meta["routes"][0]["state"], "invalid-query")
        self.call("unregister", "登录")
        self.assertEqual(current_index_dir(self.login), child_index)
        self.assertTrue((self.login / "login_config.py").is_file())
        self.call("maintain")
        paths = {row["path"] for row in read_jsonl(current_index_dir(self.root) / "manifest.jsonl")}
        self.assertIn("services/auth/login_config.py", paths)

    def test_corruption_is_partial_and_does_not_affect_unrelated_route(self):
        self.maintain_tree()
        (current_index_dir(self.frontend) / "manifest.jsonl").write_text("invalid", encoding="utf-8")
        with mock.patch.object(panel_access, "read_mounts", wraps=panel_access.read_mounts) as reads:
            meta, _ = self.call("ask", "context", "--to", "后端/登录")
        self.assertFalse(meta["partial"])
        self.assertEqual({Path(call.args[0]) for call in reads.call_args_list},
                         {self.root, self.backend, self.login})
        meta, rows = self.call("ask", "search", "login", "--to", "后端/登录", "--to", "前端", code=4)
        self.assertTrue(meta["partial"])
        self.assertEqual({row["panel"] for row in rows}, {"后端/登录"})
        self.assertEqual(meta["routes"][1]["state"], "query-error")
        self.call("ask", "search", "没有对应主题", code=2)

    def test_registration_and_query_path_validation(self):
        self.register_tree()
        registry = self.root / ".wsidx/panels.json"
        previous = registry.read_bytes()
        self.call("register", "重复", "services/auth", code=2)
        self.call("register", "外部", "../", code=2)
        self.call("register", "循环", "other", "--depends-on", "循环", code=2)
        self.assertEqual(previous, registry.read_bytes())
        self.call("ask", "check", "后端/登录:../root.md", code=2)
        self.call("ask", "refs", "-", code=2)
        self.call("ask", "context", "--limit", "0", code=2)
        self.call("maintain", "--interval", "nan", code=2)

    def test_periodic_maintenance_and_local_lock(self):
        self.register_tree()
        with panel_lock(self.login):
            blocked, _ = self.call("maintain", root=self.login, code=2)
            self.assertEqual(blocked["state"], "busy")
            self.call("maintain", root=self.frontend)
        sleeps = 0

        def pause(_):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                self.write("services/auth/handler.py", 'import login_config\nVALUE = "new"\n')
            elif sleeps == 3:
                raise KeyboardInterrupt()

        with mock.patch.object(panel.time, "sleep", side_effect=pause):
            first, rest = self.call("maintain", "--force", "--interval", "1", root=self.login)
        cycles = [row for row in [first, *rest] if row["rec"] == "meta"]
        self.assertEqual([row["state"] for row in cycles], ["rebuilt", "consistent", "rebuilt"])
        self.assertEqual(cycles[0]["generation"], cycles[1]["generation"])
        self.assertTrue(cycles[2]["incremental"]["applied"])

    def test_schema_exposes_actual_subcommands(self):
        schema, _ = self.cli("schema")
        commands = schema["cli_contract"]["commands"]["panel"]["subcommands"]
        self.assertEqual(set(commands), {"ask", "expand", "list", "maintain", "register", "unregister"})
        self.assertEqual(commands["ask"]["positionals"][0]["choices"],
                         ["context", "search", "refs", "check"])
        self.assertIn("--depends-on", commands["register"]["options"])
        self.assertTrue({"--exact", "--compact"} <= set(commands["ask"]["options"]))
        self.assertIn("--generation", commands["expand"]["options"])
        self.assertEqual(schema["panel_workflow"]["discover"], ["panel", "list"])

    def test_exact_lookup_preserves_homonyms_and_routes_paths(self):
        self.write("services/auth/nested/LOGIN_CONFIG.py", "SETTING = 4\n")
        self.write("services/auth/old_login_config.py", "SETTING = 5\n")
        self.maintain_tree()
        with mock.patch.object(query, "_search_match", side_effect=AssertionError("no lexical or fuzzy scoring")):
            meta, rows = self.call("ask", "search", "login_config.py", "--to", "后端/登录", "--exact", "--compact")
            self.assertEqual({row["record"]["path"] for row in rows}, {"login_config.py", "nested/LOGIN_CONFIG.py"})
            self.assertTrue(meta["routes"][0]["ambiguous"])
            self.assertEqual(meta["routes"][0]["generation_id"], current_index_dir(self.login).name)
            limited, rows = self.call("ask", "search", "login_config.py", "--to", "后端/登录",
                                      "--exact", "--compact", "--limit", "1")
            self.assertTrue(limited["routes"][0]["truncated"])
            self.assertEqual(len(rows), 1)
            meta, rows = self.call("ask", "search", r"services\auth\login_config.py", "--exact")
            self.assertEqual(meta["route_by"], "workspace-path")
            self.assertEqual([row["record"]["path"] for row in rows if row["record"]["rec"] == "row"],
                             ["login_config.py"])
            _, rows = self.call("ask", "search", "后端/登录:login_config.py", "--exact")
            self.assertEqual([row["record"]["path"] for row in rows if row["record"]["rec"] == "row"],
                             ["login_config.py"])
            _, rows = self.cli("search", "login_config.py", "--exact", "--scope", "nested", root=self.login)
            self.assertEqual([row["path"] for row in rows], ["nested/LOGIN_CONFIG.py"])

    def test_brief_refs_report_only_a_confirmed_target_miss(self):
        self.call("register", "child", "services")
        self.write("services/guide-link.md", "# Guide\n\n[Guide](guide.md)\n")
        self.write("a/choice.md", "# A")
        self.write("b/choice.md", "# B")
        missing = "当前面板索引未定位到目标"
        unready, _ = self.call("ask", "refs", "child:guide.md", "--brief", code=2)
        self.assertTrue(unready["partial"])
        self.assertNotIn(missing, unready["routes"][0].get("message", ""))

        def route(target):
            header, _ = self.call("ask", "refs", target, "--brief")
            self.assertFalse(header["partial"])
            return header["routes"][0]

        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                for directory in (self.root, self.backend):
                    self.cli("project", "enable", "--storage", storage, root=directory)
                absent = route("guide.md")
                self.assertNotIn("target", absent)
                self.assertEqual([], absent["references"])
                self.assertIn(missing, absent.get("message", ""))
                empty = route(".:root.md")
                self.assertEqual((".:root.md", []), (empty["target"], empty["references"]))
                ambiguous = route("choice.md")
                self.assertEqual(["a/choice.md", "b/choice.md"], ambiguous["candidates"])
                located = route("child:guide.md")
                self.assertIn(("guide-link.md", 3), [(r["path"], r["line"]) for r in located["references"]])
                for resolved_or_ambiguous in (empty, ambiguous, located):
                    self.assertNotIn(missing, resolved_or_ambiguous.get("message", ""))

    def test_compact_defers_cross_panel_work_and_expands_evidence(self):
        self.maintain_tree()
        target = "后端/登录:login_config.py"
        with mock.patch.object(panel, "anchor_candidates", side_effect=AssertionError("cross-panel work deferred")):
            meta, rows = self.call("ask", "refs", target, "--compact")
        self.assertEqual(meta["cross_panel"], "deferred")
        self.assertEqual(meta["related_panels"], [])
        route = meta["routes"][0]
        self.assertNotIn("coverage", route)
        self.assertEqual(route["resolved"], "login_config.py")
        generation = route["generation_id"]
        self.assertEqual([(row["record"]["path"], row["record"]["line"]) for row in rows], [("handler.py", 1)])
        self.assertNotIn("snippet", rows[0]["record"])
        _, full = self.call("expand", "refs", target, "--generation", generation)
        proof = next(row["record"] for row in full if row["record"]["rec"] == "row")
        self.assertEqual(proof["snippet"], "from login_config import SETTING")
        self.assertEqual(proof["verification_state"], rows[0]["record"]["verification_state"])

        # Related panels may advance independently before the cross-panel view is requested.
        self.write("web/second_link.md", "Read login_config.py")
        self.call("maintain", root=self.frontend)
        with mock.patch.object(panel, "_read", side_effect=AssertionError("cross view reads anchors only")):
            meta, cross = self.call("expand", "cross", target, "--generation", generation)
        self.assertEqual(meta["routes"][0]["generation_id"], generation)
        self.assertEqual(meta["related_panels"][0]["generation_id"], current_index_dir(self.frontend).name)
        self.assertIn("second_link.md", {row["record"]["from"] for row in cross})
        self.assertTrue(all(row["record"]["verification_state"] == "candidate" for row in cross))
        audit, rows = self.call("expand", "audit", "后端/登录", "--generation", generation)
        self.assertEqual(audit["files_indexed"], 5)
        self.assertTrue(audit["coverage"]["scan_complete"])
        self.assertFalse(rows)

    def test_expansion_uses_retained_generation_and_reports_missing_generation(self):
        self.maintain_tree()
        path = "后端/登录:login_config.py"
        original = current_index_dir(self.login)
        self.write("services/auth/handler.py", "# new line\nfrom login_config import SETTING\n")
        stale, _ = self.call("ask", "refs", path, "--compact")
        self.assertTrue(stale["routes"][0]["stale"])
        self.assertEqual(stale["routes"][0]["stale_probe"]["state"], "stale")
        self.call("maintain", root=self.login)
        current = current_index_dir(self.login)
        self.assertNotEqual(current, original)

        def reference_line(snapshot):
            _, rows = self.call("expand", "refs", path, "--generation", snapshot.name)
            return next(row["record"]["line"] for row in rows if row["record"]["rec"] == "row")

        self.assertEqual(reference_line(original), 1)
        self.assertEqual(reference_line(current), 2)
        audit, _ = self.call("expand", "audit", "后端/登录", "--generation", original.name)
        self.assertTrue(audit["stale"])
        self.assertEqual(audit["routes"][0]["generation_id"], original.name)
        self.call("expand", "refs", "后端/登录:missing/login_config.py", "--generation", original.name, code=2)
        self.assertEqual(original.parent, self.login / ".wsidx" / "generations")
        original.rename(original.with_name(".removed-" + original.name))
        meta, rows = self.call("expand", "refs", path, "--generation", original.name, code=2)
        self.assertEqual(meta["routes"][0]["state"], "generation-unavailable")
        self.assertTrue(meta["partial"])
        self.assertFalse(rows)
        self.assertEqual(reference_line(current), 2)

    def test_expansion_rejects_invalid_ids_and_changed_boundaries(self):
        self.maintain_tree()
        original = current_index_dir(self.login)
        meta, rows = self.call("expand", "audit", "后端/登录", "--generation", "../../CURRENT.json", code=4)
        self.assertEqual(meta["routes"][0]["state"], "unreadable-index")
        self.assertFalse(rows)
        self.write("services/auth/new_scope/readme.md", "Nested panel")
        self.call("register", "后端/登录/新子板", "new_scope")
        meta, rows = self.call("expand", "refs", "后端/登录:login_config.py", "--generation", original.name, code=2)
        self.assertEqual(meta["routes"][0]["state"], "scope-outdated")
        self.assertFalse(rows)

    def test_compact_flat_index_reports_missing_expansion_handle(self):
        self.call("maintain", root=self.login)
        with make_workspace() as folder:
            flat = Path(folder)
            shutil.copy2(self.login / "login_config.py", flat / "login_config.py")
            (flat / ".wsidx").mkdir()
            for name in ("manifest.jsonl", "meta.json", "edges.jsonl"):
                shutil.copy2(current_index_dir(self.login) / name, flat / ".wsidx" / name)
            meta, rows = self.call("ask", "search", "login_config.py", "--exact", "--compact", root=flat)
            self.assertEqual(rows[0]["record"]["path"], "login_config.py")
            self.assertIsNone(meta["routes"][0]["generation_id"])
            self.assertEqual(meta["expand_views"], [])
            brief, _ = self.call("ask", "refs", "login_config.py", "--brief", root=flat)
            self.assertNotIn("target", brief["routes"][0])
            self.assertNotIn("未定位到目标", brief["routes"][0].get("message", ""))
            self.assertTrue(brief["routes"][0]["references"])
            overview, _ = self.call("ask", "context", "--brief", root=flat)
            self.assertEqual("ready", overview["routes"][0]["state"])
            self.assertNotIn("expand_view", overview)

    def test_regular_cli_without_panel_command_module(self):
        with make_workspace() as workspace:
            standalone = Path(workspace)
            entry = standalone / "wsidx.py"
            shutil.copyfile(TRIALBENCH / "wsidx.py", entry)
            shutil.copytree(TRIALBENCH / "wsidx_core", standalone / "wsidx_core",
                            ignore=shutil.ignore_patterns("__pycache__", "panel.py"))

            def invoke(root, *argv):
                completed = subprocess.run([sys.executable, "-B", str(entry), "--root", str(root), *argv],
                                           check=True, capture_output=True, encoding="utf-8")
                return [json.loads(line) for line in completed.stdout.split("\n") if line]

            self.call("register", "登录", "services/auth")
            invoke(self.root, "build")
            paths = {row["path"] for row in read_jsonl(current_index_dir(self.root) / "manifest.jsonl")}
            self.assertNotIn("services/auth/login_config.py", paths)
            invoke(self.login, "build")
            self.assertEqual(invoke(self.login, "check", "login_config.py")[0]["issue_count"], 0)
            schema = invoke(self.login, "schema")[0]
            self.assertNotIn("panel", schema["cli_contract"]["commands"])


if __name__ == "__main__":
    unittest.main()
