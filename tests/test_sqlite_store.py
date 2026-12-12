"""Normal CLI, panel and watcher acceptance for the optional SQLite store."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic, sleep
import unittest
from unittest import mock

from test_correctness_milestone import TRIALBENCH, make_workspace, run_cli

from wsidx_core import build_pipeline, generation_store
from wsidx_core.content_readers import AnalysisModules
from wsidx_core.contracts import IndexBusyError
from wsidx_core.execution import DEFAULT_EXECUTION
from wsidx_core.generation_store import current_index_dir, generation_id_at, index_read_scope, read_manifest
from wsidx_core.project_index import update_project
from wsidx_core.project_sources import ReconcileRequired
from wsidx_core.sqlite_facts import ROWS_DIGEST
from wsidx_core.sqlite_maintenance import MaintenanceSession
from wsidx_core.sqlite_store import Snapshot
from wsidx_core.workspace_scan import load_ignore


PROVIDER = "def value(x   ):\n    return x\n"
CHANGED = "def value(x, y):\n    return x\n"
CALLER = "from a import value\ndef wrapper():\n    return value(1)\n"


def comparable(record):
    dynamic = {"built_at", "index_age_seconds", "generation", "generation_before", "build_seconds",
               "edge_load_mode", "graph_access", "built_at_epoch"}
    clean = {key: value for key, value in record.items() if key not in dynamic}
    table = clean.pop("table", None)
    if table:
        clean["artifact"] = {"files": "manifest.jsonl", "edges": "edges.jsonl"}[table]
    if clean.get("searched_forms") == ["sqlite:edges.to"]:
        clean["searched_forms"] = ["edges.idx.json:to"]
        if isinstance(clean.get("notice"), str):
            clean["notice"] = clean["notice"].replace("sqlite:edges.to", "edges.idx.json:to")
    return clean


class SQLiteStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = make_workspace()
        self.addCleanup(temporary.cleanup)
        self.area = Path(temporary.name).resolve()
        self.root = self.area / "项目 空间"
        self.root.mkdir()

    def write(self, relative, body, *, root=None):
        path = (root or self.root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def call(self, *arguments, root=None, code=0):
        actual, records, stderr = run_cli(root or self.root, *arguments)
        self.assertEqual(code, actual, (arguments, records, stderr))
        return records

    def project(self, *arguments, root=None, code=0):
        return self.call("project", *arguments, root=root, code=code)[0]

    def enable(self, root=None):
        result = self.project("enable", "--storage", "sqlite", root=root)
        self.assertEqual(result["state"], "baseline-ready")
        self.assertEqual(result["audit"]["storage"], "sqlite")
        return result["audit"]

    def chain(self):
        self.write("a.py", PROVIDER)
        self.write("b.py", CALLER)
        self.write("c.py", "from b import wrapper\nwrapper()\n")
        self.write("中文/笔记.md", "See `a.py` and `b.py`.\n")
        self.write("另一处/笔记.md", "See `c.py`.\n")

    def index_state(self, root=None):
        with index_read_scope():
            index = current_index_dir(root or self.root)
            return index.database, index.revision, index.meta, read_manifest(index), list(index.edges())

    def wait_watch(self, test):
        deadline = monotonic() + 25
        path = self.root / ".wsidx" / "project-watch.json"
        status = {}
        while monotonic() < deadline:
            try:
                status = json.loads(path.read_bytes())
            except (FileNotFoundError, PermissionError):
                sleep(0.03)
                continue
            self.assertNotIn(status.get("state"), {"error", "baseline-incomplete"}, status)
            if test(status):
                return status
            sleep(0.03)
        self.fail(status)

    def test_encoded_maintenance_keeps_legacy_checksum_and_reuses_untouched_rows(self):
        self.chain()
        self.enable()
        with index_read_scope():
            index = current_index_dir(self.root)
            self.assertIn(ROWS_DIGEST, index.meta)
            self.assertEqual(sha256(index.dependencies()).hexdigest(), index.meta["project_dependencies_sha256"])
        self.write("a.py", CHANGED)
        with mock.patch.object(Snapshot, "dependency_facts", side_effect=AssertionError("decoded every fact")):
            update = self.project("update", "a.py")
        self.assertEqual("updated", update["state"])
        self.assertTrue(any(item["state"] == "needs-change" for item in update["audit"]["impact"]))
        with index_read_scope():
            index = current_index_dir(self.root)
            self.assertEqual(sha256(index.dependencies()).hexdigest(), index.meta["project_dependencies_sha256"])
            self.assertEqual(index.encoded_dependency_facts().digests()[1], index.meta[ROWS_DIGEST])

    def test_encoded_maintenance_detects_collapsed_row_boundaries(self):
        self.write("a.py", PROVIDER)
        self.write("b.py", CALLER)
        self.enable()
        database, revision, meta, _, _ = self.index_state()
        with closing(sqlite3.connect(database)) as db, db:
            [(first_path, first), (second_path, second)] = db.execute(
                "SELECT path,payload FROM facts WHERE kind='lookups' ORDER BY path"
            ).fetchall()
            joined = first + "," + json.dumps(second_path) + ":" + second
            db.execute("UPDATE facts SET payload=? WHERE kind='lookups' AND path=?", (joined, first_path))
            db.execute("DELETE FROM facts WHERE kind='lookups' AND path=?", (second_path,))
        with index_read_scope():
            index = current_index_dir(self.root)
            logical, framed = index.encoded_dependency_facts().digests()
            self.assertEqual(meta["project_dependencies_sha256"], logical)
            self.assertNotEqual(meta[ROWS_DIGEST], framed)
        self.write("a.py", CHANGED)
        reply = self.project("update", "a.py", code=2)
        self.assertEqual("reconcile-required", reply["state"])
        self.assertIn("行边界", reply["message"])
        self.assertEqual(revision, self.index_state()[1])
        self.assertEqual("baseline-ready", self.project("update", "--reconcile")["state"])

    def test_legacy_sqlite_maintenance_stays_editable(self):
        self.chain()
        self.enable()
        database, _, meta, _, _ = self.index_state()
        with closing(sqlite3.connect(database)) as db, db:
            del meta[ROWS_DIGEST]
            db.execute("UPDATE state SET meta=? WHERE slot=1", (json.dumps(meta),))
        self.write("a.py", CHANGED)
        update = self.project("update", "a.py")
        self.assertEqual("updated", update["state"])
        self.assertTrue(any(item["state"] == "needs-change" for item in update["audit"]["impact"]))
        self.assertNotIn(ROWS_DIGEST, self.index_state()[2])

    def _continue_sqlite(self, session):
        return update_project(self.root, ["a.py"], 4.0, AnalysisModules(), (),
                              load_ignore(self.root), DEFAULT_EXECUTION, maintenance=session)

    def test_verified_connection_reuses_baseline_but_rechecks_another_connections_write(self):
        self.chain()
        self.enable()
        database = self.index_state()[0]
        with closing(MaintenanceSession()) as session, \
                mock.patch("wsidx_core.sqlite_maintenance._limit", return_value=32 * 2**20), \
                mock.patch("wsidx_core.sqlite_maintenance._stamp", return_value=(1, 2, 3, 4, 5)):
            self.write("a.py", CHANGED)
            _, first = self._continue_sqlite(session)
            self.assertEqual("full", first["baseline_verification"])
            self.write("a.py", PROVIDER)
            with mock.patch.object(Snapshot, "encoded_dependency_facts", side_effect=AssertionError("full facts")), \
                    mock.patch.object(Snapshot, "manifest", side_effect=AssertionError("full manifest")), \
                    mock.patch.object(Snapshot, "relation_totals", side_effect=AssertionError("full relations")):
                _, second = self._continue_sqlite(session)
            self.assertEqual("continued-commit", second["baseline_verification"])
            self.assertGreater(second["baseline_retained_bytes"], 0)
            with closing(sqlite3.connect(database)) as outsider, outsider:
                outsider.execute("UPDATE facts SET payload='{}' WHERE kind='python' AND path='a.py'")
            self.write("a.py", CHANGED)
            with self.assertRaisesRegex(ReconcileRequired, "行边界或内容"):
                self._continue_sqlite(session)
            self.assertEqual(second["generation_id"], self.index_state()[1])

    def test_verified_connection_rejects_a_write_between_planning_and_publication(self):
        self.chain()
        self.enable()
        database = self.index_state()[0]
        with closing(MaintenanceSession()) as session, \
                mock.patch("wsidx_core.sqlite_maintenance._limit", return_value=32 * 2**20), \
                mock.patch("wsidx_core.sqlite_maintenance._stamp", return_value=(1, 2, 3, 4, 5)):
            self.write("a.py", CHANGED)
            _, first = self._continue_sqlite(session)
            publish = build_pipeline.publish_sqlite_generation

            def competing_write(*args, **kwargs):
                with closing(sqlite3.connect(database)) as outsider, outsider:
                    outsider.execute("UPDATE facts SET payload='{}' WHERE kind='python' AND path='b.py'")
                return publish(*args, **kwargs)

            self.write("a.py", PROVIDER)
            with mock.patch.object(build_pipeline, "publish_sqlite_generation", side_effect=competing_write):
                with self.assertRaisesRegex(IndexBusyError, "其他连接"):
                    self._continue_sqlite(session)
            self.assertEqual(first["generation_id"], self.index_state()[1])

    def test_normal_routes_keep_file_reference_and_coverage_evidence(self):
        self.chain()
        self.project("enable")
        queries = (
            ("search", ".\\中文\\笔记.md", "--exact", "--field", "path"),
            ("search", "笔记.md", "--exact", "--limit", "1"),
            ("search", "笔记.md", "--exact", "--scope", "中文"),
            ("search", "missing.md", "--exact"),
            ("search", "wrapper", "--content"), ("find", "笔记"), ("refs", "a.py", "b.py"),
            ("refs", "笔记.md"),
            ("why", "a.py"), ("context", "--task", "value"), ("check", "a.py", "--depth", "2"),
            ("chain", "a.py"), ("impact", "a.py"), ("focus", "a.py"),
            ("show", "a.py", "笔记.md"), ("node", "a.py"), ("stats",), ("stale",), ("ensure",),
        )
        expected = {arguments: self.call(*arguments) for arguments in queries}
        self.enable()
        for arguments in queries:
            with self.subTest(command=arguments):
                self.assertEqual(list(map(comparable, expected[arguments])), list(map(comparable, self.call(*arguments))))
        with mock.patch.object(Snapshot, "manifest", side_effect=AssertionError("expected indexed path lookup")):
            route = self.call("refs", "a.py")[0]
            self.assertEqual(route["resolved"], "a.py")
            self.assertEqual(route["searched_forms"], ["sqlite:edges.to"])
        status = self.project("status")
        self.assertTrue(status["tracked_baseline"])
        database, _, _, _, edges = self.index_state()
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("PRAGMA page_size").fetchone()[0], 4096)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            raw = json.loads(connection.execute("SELECT payload FROM edges LIMIT 1").fetchone()[0])
        self.assertFalse({"from", "to", "form"} & raw.keys())
        self.assertTrue(all({"from", "to", "form"} <= edge.keys() for edge in edges))
        self.write("a.py", CHANGED)
        stale = self.call("search", "a.py", "--exact")[0]["stale_probe"]
        self.assertEqual(stale["state"], "stale")
        self.call("ensure", "--rebuild")
        self.assertEqual(self.index_state()[0], database)
        self.call("build", "--incremental")
        self.assertEqual(self.index_state()[0], database)

    def test_delta_updates_only_changed_rows_and_matches_full_rebuild(self):
        self.chain()
        self.write("future.md", "See `./new/b.py`.\n")
        first = self.enable()
        base = self.root / ".wsidx"
        database, _, _, _, old_edges = self.index_state()
        pointer = (base / "CURRENT.json").read_bytes()
        self.write("a.py", CHANGED)
        audit = self.project("update", "a.py")["audit"]
        self.assertEqual([row["path"] for row in audit["source_reads"]], ["a.py"])
        self.assertEqual(audit["storage_writes"]["manifest"], {"inserted": 1, "deleted": 1})
        self.assertEqual(audit["storage_writes"]["edges"], {"inserted": 0, "deleted": 0})
        self.assertNotEqual(audit["generation_id"], first["generation_id"])
        self.assertTrue(any(item["state"] == "needs-change" for item in audit["impact"]))
        self.assertEqual(self.index_state()[-1], old_edges)
        unchanged = self.project("update", "a.py")
        self.assertEqual((unchanged["state"], unchanged["audit"]["generation_id"]), ("unchanged", audit["generation_id"]))
        new = self.root / "new"
        new.mkdir()
        (self.root / "b.py").rename(new / "b.py")
        updated = self.project("update", "b.py", "new")
        writes = updated["audit"]["storage_writes"]
        self.assertEqual(writes["manifest"], {"inserted": 1, "deleted": 1})
        self.assertGreater(writes["edges"]["inserted"], 0)
        (self.root / "c.py").unlink()
        self.project("update", "c.py")
        actual_db, _, _, actual_files, actual_edges = self.index_state()
        self.assertEqual(actual_db, database)
        self.assertEqual((base / "CURRENT.json").read_bytes(), pointer)
        self.assertFalse((base / "generations").exists())
        self.project("enable", "--storage", "jsonl")
        legacy = Path(current_index_dir(self.root))
        full_files = [json.loads(line) for line in (legacy / "manifest.jsonl").read_bytes().splitlines()]
        full_edges = [json.loads(line) for line in (legacy / "edges.jsonl").read_bytes().splitlines()]
        self.assertEqual(sorted(full_files, key=lambda row: row["path"]), sorted(actual_files, key=lambda row: row["path"]))
        self.assertEqual(full_edges, actual_edges)
        self.assertTrue(database.is_file())

    def test_delta_rescores_only_groups_affected_by_indegree_or_content(self):
        self.write("left/item.py", "VALUE = 1")
        self.write("right/item.py", "VALUE = 2")
        self.write("guide.md", "See `item.py` and `unrelated.md`.")
        self.write("unrelated.md", "Some notes.")
        database = self.root / self.enable()["database"]["path"]
        # Published v3 databases from the previous release lack the source index.
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("DROP INDEX edge_source")
        initial = self.index_state()[-1]
        self.assertFalse(any(row.get("tie_break") for row in initial))

        self.write("pointer.md", "See `./left/item.py`.")
        audit = self.project("update", "pointer.md")["audit"]
        self.assertEqual(["pointer.md"], audit["analyzed_sources"])
        self.assertEqual(audit["storage_writes"]["maintenance"]["lookups"], {"upserted": 1, "deleted": 0})
        self.assertEqual(0, audit["relation_work"]["additional_groups_rescored"])
        self.assertEqual(1, audit["relation_work"]["rows_scored"])
        self.assertEqual(1, audit["relation_work"]["hint_rows_changed"])
        guide = [row for row in self.index_state()[-1] if row["from"] == "guide.md"]
        self.assertEqual(["left/item.py"], [row["to"] for row in guide if row.get("tie_break")])

        self.write("right/item.py", "VALUE = 1")
        audit = self.project("update", "right/item.py")["audit"]
        self.assertEqual(["right/item.py"], [row["path"] for row in audit["source_reads"]])
        _, _, incremental, _, edges = self.index_state()
        guide = [row for row in edges if row["from"] == "guide.md" and row["token"] == "item.py"]
        self.assertEqual(["content-identical", "content-identical"], [row["resolution"] for row in guide])
        self.assertFalse(any(row.get("tie_break") for row in guide))
        self.enable()
        _, _, fresh, _, rebuilt = self.index_state()
        self.assertEqual(rebuilt, edges)
        for key in ("ambiguous_edges", "nearest_edges", "verification_states", "resolution_counts", "edge_type_counts"):
            self.assertEqual(fresh[key], incremental[key])

    def test_delta_keeps_legacy_guess_when_a_distant_candidates_degree_changes(self):
        self.write("left/item.py", "VALUE = 1")
        self.write("right/item.py", "VALUE = 2")
        self.write("deep/sub/item.py", "VALUE = 3")
        self.write("guide.md", "See `item.py`.")
        self.write("pointer.md", "See `./left/item.py` and `./deep/sub/item.py`.")
        self.enable()
        before = self.index_state()[-1]
        self.assertTrue(any(row["from"] == "guide.md" and row["to"] == "deep/sub/item.py"
                            and not row["nearest"] and row.get("tie_break") for row in before))

        self.write("extra.md", "See `./deep/sub/item.py`.")
        update = self.project("update", "extra.md")["audit"]
        self.assertEqual(["extra.md"], update["analyzed_sources"])
        after = self.index_state()[-1]
        self.assertEqual(["left/item.py"], [row["to"] for row in after if row["from"] == "guide.md"
                                          and row.get("tie_break")])
        self.enable()
        self.assertEqual(after, self.index_state()[-1])

    def test_degree_change_keeps_content_identical_groups_out_of_rescoring(self):
        self.write("left/item.py", "VALUE = 1")
        self.write("right/item.py", "VALUE = 1")
        self.write("guide.md", "See `item.py`.")
        self.enable()
        self.write("extra.md", "See `./left/item.py`.")
        with mock.patch.object(Snapshot, "_has_json", False):
            update = self.project("update", "extra.md")["audit"]
        work = update["relation_work"]
        self.assertEqual((1, 0, 0), (work["rows_scored"], work["degree_groups_checked"], work["hint_rows_changed"]))
        after = self.index_state()[-1]
        self.enable()
        self.assertEqual(after, self.index_state()[-1])

    def test_declared_import_root_and_multiple_locations_survive_local_update(self):
        source = "bundle/addons/mcp/entry.py"
        target = "bundle/wsidx_core/provider.py"
        setup = (
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[2]))\n"
        )
        self.write(source, setup + "from wsidx_core.provider import value\n\n"
                   "from wsidx_core.provider import other\n")
        self.write("bundle/addons/mcp/unknown.py", setup.replace("parents[2]", "parents[99]") +
                   "from wsidx_core.provider import value\n")
        self.write("bundle/addons/mcp/shadowed.py", "import sys\nfrom pathlib import Path\n"
                   "def f(sys):\n    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))\n"
                   "    from wsidx_core.provider import value\n")
        self.enable()
        self.assertEqual(self.call("refs", target)[0]["hits"], 0)
        self.write(target, "value = 1\nother = 2\n")
        updated = self.project("update", target)["audit"]
        self.assertEqual({row["path"] for row in updated["source_reads"]}, {source, target})
        _, primary = self.call("refs", target)
        self.assertEqual((primary["path"], primary["count"], primary["line"]), (source, 2, 4))
        self.assertNotIn("additional_occurrences", primary)
        _, detailed = self.call("refs", target, "--occurrences")
        self.assertTrue(detailed["occurrences_complete"])
        [other] = detailed["additional_occurrences"]
        self.assertEqual(other["line"], 6)
        self.assertEqual(other["snippet"], "from wsidx_core.provider import other")
        token = other["token_literal"]
        offset = other["token_offset"]
        self.assertEqual(other["snippet"][offset:offset + len(token)], token)

    def test_expanded_refs_distinguish_new_locations_from_legacy_count(self):
        self.write("a.py", PROVIDER)
        self.write("b.py", "from a import value\n\nfrom a import value as alias\n")
        database = self.root / self.enable()["database"]["path"]
        meta = self.call("panel", "ask", "refs", "a.py", "--compact")[0]
        handle = meta["routes"][0]["generation_id"]
        args = ("panel", "expand", "refs", ".:a.py", "--generation", handle)
        self.assertEqual(self.call(*args)[1]["record"]["additional_occurrences"][0]["line"], 3)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE edges SET payload=json_remove(payload, '$.additional_occurrences')")
        legacy = self.call(*args)[1]["record"]
        self.assertEqual(legacy["count"], 2)
        self.assertFalse(legacy["occurrences_complete"])
        self.assertNotIn("additional_occurrences", legacy)
        [brief] = self.call("panel", "ask", "refs", ".:a.py", "--brief")
        [reference] = brief["routes"][0]["references"]
        self.assertEqual((reference["item"], reference["line"], reference["count"]), (1, 1, 2))
        missing = self.call(*args, "--item", "1", "--occurrence", "2", code=2)
        self.assertIn("未保存位置", missing[0]["message"])

    def test_sqlite_ref_page_counts_all_edges_without_decoding_hidden_evidence(self):
        self.write("a.py", PROVIDER)
        self.write("b.md", "See `a.py`.\n")
        self.write("c.py", "from a import value\n\nfrom a import value as alias\n")
        self.enable()
        args = ("refs", "a.py", "--occurrences")
        full = self.call(*args, "--limit", "0")
        with mock.patch.object(Snapshot, "edges", autospec=True, side_effect=Snapshot.edges) as read:
            first = self.call(*args, "--limit", "1")
        read.assert_called_once()
        self.assertEqual(read.call_args.kwargs, {"limit": 1, "offset": 0})
        self.assertEqual(first[1:], full[1:2])
        self.assertEqual(first[0]["total_before_limit"], 2)
        self.assertTrue(first[0]["truncated"])

        filtered = self.call(*args, "--limit", "1", "--edge-type", "dependency")
        self.assertEqual(filtered[0]["total_before_limit"], 1)
        self.assertFalse(filtered[0]["truncated"])
        self.assertEqual(filtered[1:], full[2:])
        self.assertEqual(filtered[1]["additional_occurrences"][0]["line"], 3)
        self.assertEqual(self.call(*args, "--limit", str(2**63))[1:], full[1:])

    def test_brief_reference_items_select_one_relation_or_location_in_both_stores(self):
        self.write("a.py", PROVIDER)
        for index in range(1, 7):
            extra = "\nfrom a import value as duplicate\n" if index == 5 else ""
            self.write(f"b{index}.py", "from a import value\n" + extra)
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage):
                self.project("enable", "--storage", storage)
                ask = ("panel", "ask", "refs", ".:a.py", "--limit", "5")
                full = self.call(*ask, "--compact")
                [brief] = self.call(*ask, "--brief")
                self.assertEqual(brief["format"], "brief")
                self.assertEqual(brief["cross_panel"], "deferred")
                [route] = brief["routes"]
                self.assertEqual(route["total_before_limit"], 6)
                self.assertTrue(route["truncated"])
                self.assertNotIn("stale_probe", route)
                self.assertEqual([(r["path"], r["line"]) for r in route["references"]],
                                 [(r["record"]["path"], r["record"]["line"]) for r in full[1:]])
                self.assertEqual([row["item"] for row in route["references"]], list(range(1, 6)))
                args = ("panel", "expand", "refs", route["target"], "--generation", route["generation_id"])
                if storage == "sqlite":
                    with mock.patch.object(Snapshot, "edges", autospec=True, side_effect=Snapshot.edges) as read:
                        _, selected = self.call(*args, "--item", "5", "--occurrence", "2")
                    read.assert_called_once()
                    self.assertEqual(read.call_args.kwargs, {"limit": 1, "offset": 4})
                else:
                    _, selected = self.call(*args, "--item", "5", "--occurrence", "2")
                self.assertEqual((selected["item"], selected["path"], selected["count"]), (5, "b5.py", 2))
                [position] = selected["occurrences"]
                self.assertEqual((position["occurrence"], position["line"], position["snippet"]),
                                 (2, 3, "from a import value as duplicate"))
                _, all_positions = self.call(*args, "--item", "5")
                self.assertEqual([row["line"] for row in all_positions["occurrences"]], [1, 3])
                self.assertIn("超出", self.call(*args, "--item", str(2**64), code=2)[0]["message"])
                self.assertIn("超出", self.call(*args, "--item", "5", "--occurrence", "3", code=2)[0]["message"])
                self.assertIn("需要 --item", self.call(*args, "--occurrence", "2", code=2)[0]["message"])
                self.assertIn("正整数", self.call(*args, "--item", "0", code=2)[0]["message"])
                if storage == "sqlite":
                    self.write("0.py", "from a import value\n")
                    self.project("update", "0.py")
                    unavailable = self.call(*args, "--item", "5", code=2)[0]
                    self.assertEqual(unavailable["routes"][0]["state"], "generation-unavailable")
                    latest = self.call(*ask, "--brief")[0]["routes"][0]
                    self.assertEqual(latest["references"][-1]["path"], "b4.py")

    def test_brief_exact_file_keeps_limit_and_freshness_warning(self):
        self.write("first/a.py", PROVIDER)
        source = self.write("second/a.py", PROVIDER)
        self.enable()
        source.write_text(CHANGED, encoding="utf-8")
        a = ("panel", "ask", "search", "a.py", "--to", ".", "--exact", "--limit", "1")
        [page] = self.call(*a, "--brief")
        [route] = page["routes"]
        self.assertEqual(route["paths"], ["first/a.py"])
        self.assertEqual(route["total_before_limit"], 2)
        self.assertTrue(route["truncated"])
        self.assertTrue(route["ambiguous"])
        self.assertEqual(route["freshness"], "stale")
        self.assertEqual(self.call(*a, "--compact")[1]["record"]["path"], "first/a.py")
        self.assertIn("需要 --exact", self.call("panel", "ask", "search", "a.py", "--brief", code=2)[0]["message"])

    def test_cold_sqlite_tracks_content_gaps_through_local_updates(self):
        self.write("healthy.md", "working document\n")
        invalid = [self.root / f"bad-{number}.txt" for number in range(12)]
        for path in invalid:
            path.write_bytes(b"\x00\x01")
        enabled = self.project("enable", "--storage", "sqlite")
        self.assertEqual(enabled["state"], "baseline-ready")
        self.assertEqual(enabled["baseline_integrity"], "incomplete")
        self.assertTrue(enabled["coverage"]["inventory_complete"])
        self.assertEqual(enabled["coverage"]["content_scan_errors"]["count"], 24)
        pointer = (self.root / ".wsidx/CURRENT.json").read_bytes()

        self.write("healthy.md", "a changed document\n")
        updated = self.project("update", "healthy.md")
        self.assertEqual([row["path"] for row in updated["audit"]["source_reads"]], ["healthy.md"])
        self.assertEqual(updated["content_scan_errors"], 24)
        invalid[0].unlink()
        self.assertEqual(self.project("update", invalid[0].name)["content_scan_errors"], 22)
        for path in invalid[1:]:
            path.write_text("repaired document\n", encoding="utf-8")
        repaired = self.project("update", *(path.name for path in invalid[1:]))
        self.assertEqual(repaired["content_scan_errors"], 0)
        self.assertEqual(repaired["baseline_integrity"], "complete")
        self.assertEqual((self.root / ".wsidx/CURRENT.json").read_bytes(), pointer)

    def test_cold_sqlite_still_rejects_an_unobserved_inventory(self):
        self.write("a.py", PROVIDER)
        with mock.patch.object(build_pipeline, "raw_fingerprint", return_value=None):
            failed = self.project("enable", "--storage", "sqlite", code=2)
        self.assertIn("文件清单", failed["message"])
        self.assertFalse((self.root / ".wsidx/CURRENT.json").exists())
        self.assertEqual(list((self.root / ".wsidx").glob("index-*.sqlite3")), [])

    def test_mixed_panels_expand_and_cross_space_registry(self):
        target = self.root / "provider"
        consumer = self.root / "consumer"
        target.mkdir()
        consumer.mkdir()
        self.write("config.py", PROVIDER, root=target)
        self.write("in_panel.md", "See `config.py`.\n", root=target)
        self.write("client.py", "from config import value\n", root=consumer)
        self.write("client.md", "See `config.py`.\n", root=consumer)
        self.call("panel", "register", "配置", "provider")
        self.call("panel", "register", "调用", "consumer", "--depends-on", "配置")
        self.call("panel", "maintain", root=target)
        archived = generation_id_at(current_index_dir(target))
        self.call("panel", "maintain", root=consumer)
        self.call("panel", "maintain")
        revision = self.enable(target)["generation_id"]
        ask = self.call("panel", "ask", "refs", "配置:config.py", "--compact")
        self.assertEqual(ask[0]["routes"][0]["generation_id"], revision)
        expand = self.call("panel", "expand", "refs", "配置:config.py", "--generation", revision)
        self.assertEqual(expand[1]["record"]["path"], "in_panel.md")
        self.call("panel", "expand", "audit", "配置", "--generation", revision)
        self.call("panel", "expand", "refs", "配置:config.py", "--generation", archived)
        cross = self.call("panel", "expand", "cross", "配置:config.py", "--generation", revision)
        self.assertTrue(any(row.get("panel") == "调用" and row.get("section") == "cross-candidate" for row in cross))
        self.call("index", "build")
        registry = self.call("index", "list", "--deep")
        self.assertGreater(registry[0]["managed_index_bytes"], 0)
        self.assertTrue(any(row.get("space") == "provider" and row["deep_edges_checked"] == 1 for row in registry[1:]))
        rows = self.call("index", "refs", "provider/config.py")
        self.assertTrue(any(row.get("cross_space") for row in rows[1:]))
        self.write("in_panel.md", "New line\nSee `config.py`.\n", root=target)
        latest = self.project("update", "in_panel.md", root=target)["audit"]["generation_id"]
        unavailable = self.call("panel", "expand", "refs", "配置:config.py", "--generation", revision, code=2)
        self.assertEqual(len(unavailable), 1)
        self.assertEqual(unavailable[0]["routes"][0]["state"], "generation-unavailable")
        now = self.call("panel", "expand", "refs", "配置:config.py", "--generation", latest)
        self.assertEqual(now[1]["record"]["line"], 2)
        self.call("panel", "maintain", root=target)

    def test_activation_failure_and_missing_pointer_fail_closed(self):
        self.chain()
        self.project("enable")
        pointer = self.root / ".wsidx" / "CURRENT.json"
        original = pointer.read_bytes()
        with mock.patch.object(generation_store, "_switch_pointer", side_effect=OSError("test pointer lock")):
            self.assertEqual(self.project("enable", "--storage", "sqlite", code=2)["state"], "error")
        self.assertEqual(pointer.read_bytes(), original)
        self.assertEqual(list(pointer.parent.glob("index-*.sqlite3")), [])
        self.enable()
        database, _, _, _, _ = self.index_state()
        database.rename(database.with_suffix(".backup"))
        self.call("refs", "a.py", code=4)
        self.call("build", "--force")
        self.assertNotEqual(self.index_state()[0], database)
        pointer.rename(pointer.with_name("pointer-backup.json"))
        self.call("search", "a.py", "--exact", code=4)

    def test_interrupted_write_recovers_original_transaction(self):
        for number in range(180):
            self.write(f"docs/d{number:03}.md", "See `entry.md`.\n")
        self.write("entry.md", "Target.\n")
        self.enable()
        database, revision, _, files, edges = self.index_state()
        for number in range(180):
            self.write(f"docs/d{number:03}.md", "A longer heading.\nSee `entry.md`.\n")
        body = """
import os, sys
sys.path.insert(0, sys.argv[1])
from wsidx_core import cli, sqlite_store
original = sqlite_store._write_records
def spill(db, *args):
    db.execute('PRAGMA cache_size=3')
    return original(db, *args)
sqlite_store._write_records = spill
sqlite_store._write_facts = lambda *args: os._exit(77)
sys.exit(cli.main(['--root', sys.argv[2], 'project', 'update', 'docs']))
"""
        proc = subprocess.run([sys.executable, "-B", "-c", body, str(TRIALBENCH), str(self.root)],
                              capture_output=True, encoding="utf-8", timeout=30,
                              env=os.environ | {"PYTHONIOENCODING": "utf-8"})
        self.assertEqual(proc.returncode, 77, (proc.stdout, proc.stderr))
        journal = database.with_name(database.name + "-journal")
        self.assertGreater(journal.stat().st_size, 512)
        self.call("refs", "entry.md")
        restored = self.index_state()
        self.assertEqual((restored[1], restored[3], restored[4]), (revision, files, edges))
        self.assertFalse(journal.exists())
        self.project("update", "docs")
        self.assertNotEqual(self.index_state()[1], revision)

    @unittest.skipUnless(os.name == "nt", "Windows directory notifications")
    def test_background_retries_blocked_commit_and_adds_500_files(self):
        self.chain()
        self.write("pending.md", "See `./arrivals/item000.md`.\n")
        self.enable()

        def stop():
            if self.project("status")["watching"]:
                self.project("mode", "manual")
                self.wait_watch(lambda status: status["state"] == "stopped")

        self.addCleanup(stop)
        with index_read_scope():
            current_index_dir(self.root)
            started = self.project("start", "--cache", "light")
            retrying = self.wait_watch(lambda status: status.get("pending_commit_retries", 0) > 0)
            self.assertEqual(retrying["state"], "starting")
            self.assertEqual(retrying["reconciles"], 0)
        ready = self.wait_watch(lambda status: status.get("pid") == started["pid"] and status["state"] == "watching")
        self.assertEqual(ready["reconciles"], 1)
        staging = self.area / "staging"
        staging.mkdir()
        for number in range(500):
            self.write(f"item{number:03}.md", f"Entry {number}\n", root=staging)
        destination = self.root / "arrivals"
        self.assertEqual(staging.resolve().parent, self.area)
        self.assertTrue(destination.resolve().is_relative_to(self.root))
        with index_read_scope():
            snapshot = current_index_dir(self.root)
            database = snapshot.database
            staging.rename(destination)
            blocked = self.wait_watch(lambda status: status.get("pending_commit_retries", 0)
                                      > ready["pending_commit_retries"])
            self.assertEqual(blocked["updates"], 0)
            self.assertEqual(snapshot.exact("arrivals/item000.md", "path"), [])
        updated = self.wait_watch(lambda status: status["updates"] == 1)
        self.assertEqual(updated["reconciles"], 1)
        self.assertEqual(updated["last_update"]["source_reads"], 501)
        self.assertEqual(updated["last_update"]["storage_writes"]["manifest"], {"inserted": 500, "deleted": 0})
        self.assertGreater(updated["cache"]["hits"], 0)
        self.assertEqual(self.index_state()[0], database)
        refs = self.call("refs", "arrivals/item000.md")
        self.assertEqual(refs[1]["path"], "pending.md")
        self.assertFalse((self.root / ".wsidx" / "generations").exists())
