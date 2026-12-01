"""Regression probes for WSIDX correctness hardening (stdlib unittest only)."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


TRIALBENCH = Path(__file__).resolve().parents[1]
if not (TRIALBENCH / "wsidx.py").is_file():
    workspace = Path(__file__).resolve().parents[3]
    TRIALBENCH = workspace / "试验台"
    if not (TRIALBENCH / "wsidx.py").is_file():
        TRIALBENCH = workspace / "结构体索引"
TEMP_ROOT = Path(__file__).resolve().parent / "_temporary_workspaces"
SPEC = importlib.util.spec_from_file_location("wsidx_trialbench", TRIALBENCH / "wsidx.py")
WSIDX = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WSIDX)
from wsidx_core.filesystem_paths import display_path


def run_cli(root, *argv):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = WSIDX.main(["--root", str(root), *argv])
    records = []
    for line in stdout.getvalue().splitlines():
        if line.strip():
            records.append(json.loads(line))
    return code, records, stderr.getvalue()


def make_workspace():
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix="case-", dir=TEMP_ROOT)


def read_jsonl(path):
    with io.open(path, encoding="utf-8-sig") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def current_index_dir(root):
    return Path(WSIDX.index_dir(types.SimpleNamespace(root=str(root))))


class CorrectnessMilestoneTests(unittest.TestCase):
    def assert_query_fails_closed_and_force_recovers(self, root, pointer, *query_args):
        pointer_before = pointer.read_bytes()
        code, records, _ = run_cli(root, *query_args)
        self.assertEqual(4, code)
        self.assertTrue(records)
        self.assertEqual("error", records[0].get("rec"))
        self.assertFalse(any(record.get("rec") == "row" for record in records))
        self.assertEqual(pointer_before, pointer.read_bytes())

        rebuild_code, _, _ = run_cli(root, "build", "--force")
        self.assertEqual(0, rebuild_code)
        self.assertEqual(0, run_cli(root, *query_args)[0])

    def test_restored_mtime_and_size_change_is_detected_when_fingerprint_exists(self):
        with make_workspace() as temp:
            root = Path(temp)
            doc = root / "source.md"
            doc.write_text("old_name.md\n", encoding="utf-8")
            (root / "old_name.md").write_text("old\n", encoding="utf-8")
            (root / "new_name.md").write_text("new\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])

            before = doc.stat()
            doc.write_text("new_name.md\n", encoding="utf-8")
            self.assertEqual(before.st_size, doc.stat().st_size)
            os.utime(doc, ns=(before.st_atime_ns, before.st_mtime_ns))

            code, records, _ = run_cli(root, "stale")
            meta = next(r for r in records if r.get("cmd") == "stale")
            self.assertEqual(0, code)
            self.assertTrue(meta["stale"])
            self.assertEqual("stale", meta.get("state"))

    def test_fingerprint_size_hint_still_consumes_growing_file(self):
        from wsidx_core import file_fingerprint

        data = b"abc\0" * 600_000

        class RecordingReader(io.BytesIO):
            def read(self, size=-1):
                requests.append(size)
                return super().read(size)

        for size, payload in ((0, data), (0, b""), (3, b"abc")):
            with self.subTest(size=size, bytes=len(payload)):
                requests = []
                with mock.patch.object(file_fingerprint.os, "stat", return_value=types.SimpleNamespace(st_size=size)), \
                     mock.patch.object(file_fingerprint.io, "open", return_value=RecordingReader(payload)):
                    self.assertEqual(hashlib.sha1(payload).hexdigest()[:16], file_fingerprint.raw_fingerprint("source.py"))
                self.assertEqual(size + 1, requests[0])
                if len(payload) > size:
                    self.assertGreater(max(requests), size + 1)

    def test_fingerprint_enforces_cap_after_the_file_grows(self):
        from wsidx_core import file_fingerprint

        class RecordingReader(io.BytesIO):
            def read(self, size=-1):
                chunk = super().read(size)
                positions.append(self.tell())
                return chunk

        cap = 8
        for payload, expected in (
            (b"12345678", hashlib.sha1(b"12345678").hexdigest()[:16]),
            (b"123456789" * 240_000, None),
        ):
            with self.subTest(bytes=len(payload)):
                positions = []
                with (
                    mock.patch.object(file_fingerprint.os, "stat", side_effect=AssertionError("already observed")),
                    mock.patch.object(file_fingerprint.io, "open", return_value=RecordingReader(payload)),
                ):
                    self.assertEqual(expected, file_fingerprint.raw_fingerprint("source.py", cap, size_hint=1))
                self.assertEqual(min(len(payload), cap + 1), max(positions))

    def test_missing_fingerprint_yields_unknown_instead_of_consistent(self):
        with make_workspace() as temp:
            root = Path(temp)
            blob = root / "opaque.bin"
            blob.write_bytes(b"AAAA")
            self.assertEqual(0, run_cli(root, "build")[0])

            manifest_path = current_index_dir(root) / "manifest.jsonl"
            rows = read_jsonl(manifest_path)
            row = next(r for r in rows if r["path"] == "opaque.bin")
            self.assertTrue(row.get("fingerprint"), "new binary indexes should store a bounded byte fingerprint")
            row.pop("fingerprint", None)  # Model an older artifact without a content baseline.
            with io.open(manifest_path, "w", encoding="utf-8", newline="\n") as stream:
                for item in rows:
                    stream.write(json.dumps(item, ensure_ascii=False) + "\n")

            before = blob.stat()
            blob.write_bytes(b"BBBB")
            os.utime(blob, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(before.st_size, blob.stat().st_size)

            code, records, _ = run_cli(root, "stale")
            meta = next(r for r in records if r.get("cmd") == "stale")
            self.assertEqual(0, code)
            self.assertIsNone(meta["stale"])
            self.assertEqual("unknown", meta.get("state"))
            self.assertNotIn("确定一致", meta.get("verdict", ""))

    def test_legacy_second_precision_timestamp_yields_unknown(self):
        with make_workspace() as temp:
            root = Path(temp)
            doc = root / "legacy.md"
            doc.write_text("same content\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            manifest_path = current_index_dir(root) / "manifest.jsonl"
            rows = read_jsonl(manifest_path)
            row = next(r for r in rows if r["path"] == "legacy.md")
            self.assertTrue(row.get("fingerprint"))
            row.pop("mtime_ns", None)
            with io.open(manifest_path, "w", encoding="utf-8", newline="\n") as stream:
                for item in rows:
                    stream.write(json.dumps(item, ensure_ascii=False) + "\n")

            code, records, _ = run_cli(root, "stale")
            meta = next(r for r in records if r.get("cmd") == "stale")
            self.assertEqual(0, code)
            self.assertEqual("unknown", meta.get("state"))
            self.assertIsNone(meta["stale"])
            self.assertNotIn("确定一致", meta.get("verdict", ""))

    def test_scan_permission_error_is_reported_separately_from_exclusions(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "visible").mkdir()
            (root / "visible" / "readme.md").write_text("hello\n", encoding="utf-8")
            (root / "intentional").mkdir()
            (root / "intentional" / "private.md").write_text("excluded\n", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / ".wsidxignore").write_text("intentional/\n", encoding="utf-8")

            scan_module = sys.modules["wsidx_core.workspace_scan"]
            original_walk = scan_module.os.walk
            injected = {"done": False}

            def walk_with_permission_failure(top, *args, **kwargs):
                if not injected["done"] and display_path(os.path.abspath(top)) == os.path.abspath(root):
                    injected["done"] = True
                    onerror = kwargs.get("onerror")
                    if onerror:
                        error = PermissionError(13, "permission denied", str(root / "locked"))
                        onerror(error)
                yield from original_walk(top, *args, **kwargs)

            with mock.patch.object(WSIDX.os, "walk", side_effect=walk_with_permission_failure):
                code, records, _ = run_cli(root, "build")

            meta = next(r for r in records if r.get("cmd") == "build")
            coverage = meta["coverage"]
            self.assertEqual(0, code)
            self.assertFalse(coverage.get("scan_complete", True))
            self.assertGreater(coverage.get("enumeration_errors", {}).get("count", 0), 0)
            self.assertGreater(coverage.get("exclusion_counts", {}).get("ignore:intentional/", 0), 0)
            query_code, query_records, _ = run_cli(root, "find", "readme")
            query_meta = next(r for r in query_records if r.get("cmd") == "find")
            self.assertEqual(0, query_code)
            self.assertFalse(query_meta["coverage"]["scan_complete"])
            self.assertEqual("unknown", query_meta["coverage"]["coverage_ratio_state"])

    def test_interrupted_build_keeps_previous_generation_active(self):
        with make_workspace() as temp:
            root = Path(temp)
            source = root / "source.md"
            source.write_text("target_old.md\n", encoding="utf-8")
            (root / "target_old.md").write_text("old\n", encoding="utf-8")
            (root / "target_new.md").write_text("new\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            active_before = current_index_dir(root)
            old_meta = json.loads((active_before / "meta.json").read_text(encoding="utf-8"))
            old_edges = read_jsonl(active_before / "edges.jsonl")
            old_targets = {e["to"] for e in old_edges}

            source.write_text("target_new.md\n", encoding="utf-8")
            real_open = WSIDX.io.open
            injected = {"done": False}

            def fail_meta_publish(file, mode="r", *args, **kwargs):
                path = Path(os.fspath(file))
                if path.name == "meta.json" and any(flag in mode for flag in "wax+"):
                    injected["done"] = True
                    raise OSError("simulated interruption while writing generation metadata")
                return real_open(file, mode, *args, **kwargs)

            with mock.patch.object(WSIDX.io, "open", side_effect=fail_meta_publish):
                code, _, _ = run_cli(root, "build")

            active_after = current_index_dir(root)
            new_meta = json.loads((active_after / "meta.json").read_text(encoding="utf-8"))
            new_edges = read_jsonl(active_after / "edges.jsonl")
            new_targets = {e["to"] for e in new_edges}
            self.assertTrue(injected["done"], "the fault injection did not reach artifact publication")
            self.assertEqual(4, code)
            self.assertEqual(old_meta["generation"], new_meta["generation"])
            self.assertEqual(old_targets, new_targets)

    def test_failed_atomic_pointer_replace_keeps_previous_generation_active(self):
        with make_workspace() as temp:
            root = Path(temp)
            source = root / "source.md"
            source.write_text("target_old.md\n", encoding="utf-8")
            (root / "target_old.md").write_text("old\n", encoding="utf-8")
            (root / "target_new.md").write_text("new\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            current_file = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            old_pointer = current_file.read_bytes()
            old_edges = read_jsonl(current_index_dir(root) / "edges.jsonl")
            old_targets = {e["to"] for e in old_edges}

            source.write_text("target_new.md\n", encoding="utf-8")
            real_replace = WSIDX.os.replace
            injected = {"done": False}

            def fail_pointer_switch(src, dst):
                if os.path.abspath(os.fspath(dst)) == os.path.abspath(current_file):
                    injected["done"] = True
                    raise OSError("simulated interruption at generation pointer switch")
                return real_replace(src, dst)

            with mock.patch.object(WSIDX.os, "replace", side_effect=fail_pointer_switch):
                code, _, _ = run_cli(root, "build")

            new_edges = read_jsonl(current_index_dir(root) / "edges.jsonl")
            self.assertTrue(injected["done"], "the fault injection did not reach the atomic commit point")
            self.assertEqual(4, code)
            self.assertEqual(old_pointer, current_file.read_bytes())
            self.assertEqual(old_targets, {e["to"] for e in new_edges})

    def test_build_and_ensure_share_the_panel_writer_lock(self):
        from wsidx_core.panels import panel_lock

        with make_workspace() as temp:
            root = Path(temp)
            file = root / "guide.md"
            file.write_bytes(b"# Before\n")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / "CURRENT.json"
            before = pointer.read_bytes()
            generation_names = sorted(path.name for path in (pointer.parent / "generations").iterdir())
            file.write_bytes(b"# After changes\n")

            with panel_lock(root):
                for args in (("build", "--force"), ("ensure", "--rebuild")):
                    with self.subTest(command=args[0]):
                        completed = subprocess.run(
                            [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"), "--root", str(root), *args],
                            capture_output=True, encoding="utf-8", timeout=15,
                        )
                        self.assertEqual(4, completed.returncode, completed.stdout + completed.stderr)
                        error = json.loads(completed.stdout.splitlines()[-1])
                        self.assertEqual("PanelBusyError", error["kind"])
                        self.assertEqual(before, pointer.read_bytes())
                        self.assertEqual(generation_names,
                                         sorted(path.name for path in (pointer.parent / "generations").iterdir()))
                self.assertEqual(0, run_cli(root, "find", "guide.md")[0])

            code, records, _ = run_cli(root, "ensure", "--rebuild")
            self.assertEqual(0, code)
            self.assertTrue(any(row.get("action") == "rebuilt" for row in records))
            self.assertNotEqual(before, pointer.read_bytes())

    def test_corrupt_current_pointer_fails_closed_and_build_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "source.md").write_text("target.md\n", encoding="utf-8")
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            pointer.write_text("{not-json", encoding="utf-8")

            from wsidx_core.store import load_edges_for_target
            with self.assertRaisesRegex(ValueError, "build --force"):
                load_edges_for_target(root, "target.md")

            code, records, _ = run_cli(root, "refs", "target.md")
            self.assertEqual(4, code)
            self.assertEqual("error", records[0].get("rec"))
            self.assertIn("build --force", records[0].get("message", ""))
            self.assertFalse(any(r.get("rec") == "row" for r in records))

            rebuild_code, _, _ = run_cli(root, "build", "--force")
            self.assertEqual(0, rebuild_code)
            recovered_pointer = json.loads(pointer.read_text(encoding="utf-8"))
            self.assertGreater(recovered_pointer["generation"], 1)
            recovered = current_index_dir(root)
            meta = json.loads((recovered / "meta.json").read_text(encoding="utf-8"))
            repaired_pointer = json.loads(pointer.read_text(encoding="utf-8"))
            self.assertEqual(meta["generation"], repaired_pointer["generation"])
            self.assertEqual(0, run_cli(root, "refs", "target.md")[0])

    def test_current_pointer_to_missing_generation_fails_closed_and_build_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "source.md").write_text("target.md\n", encoding="utf-8")
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            pointer.write_text(json.dumps({
                "schema": "wsidx.current.v1", "generation": 900,
                "generation_id": "g900-000000000000"}), encoding="utf-8")

            code, records, _ = run_cli(root, "find", "target")
            self.assertEqual(4, code)
            self.assertEqual("error", records[0].get("rec"))
            self.assertIn("build --force", records[0].get("message", ""))
            self.assertFalse(any(r.get("rec") == "row" for r in records))

            rebuild_code, _, _ = run_cli(root, "build", "--force")
            self.assertEqual(0, rebuild_code)
            self.assertGreater(json.loads(pointer.read_text(encoding="utf-8"))["generation"], 900)
            self.assertEqual(0, run_cli(root, "find", "target")[0])

    def test_current_pointer_with_incomplete_published_generation_fails_closed_and_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            pointer_before = pointer.read_bytes()
            active = current_index_dir(root)
            missing_artifact = active / "manifest.jsonl"
            self.assertTrue(missing_artifact.is_file())
            missing_artifact.unlink()
            self.assertEqual(pointer_before, pointer.read_bytes())

            self.assert_query_fails_closed_and_force_recovers(root, pointer, "find", "target")

    def test_current_pointer_rejects_unsupported_schema_and_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            data = json.loads(pointer.read_text(encoding="utf-8"))
            data["schema"] = "wsidx.current.v999"
            pointer.write_text(json.dumps(data), encoding="utf-8")

            self.assert_query_fails_closed_and_force_recovers(root, pointer, "find", "target")

    def test_current_pointer_generation_must_match_generation_id_and_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            data = json.loads(pointer.read_text(encoding="utf-8"))
            self.assertEqual(1, data["generation"])
            self.assertTrue(data["generation_id"].startswith("g1-"))
            data["generation"] = 901
            pointer.write_text(json.dumps(data), encoding="utf-8")

            self.assert_query_fails_closed_and_force_recovers(root, pointer, "find", "target")

    def test_current_pointer_generation_must_match_generation_meta_and_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            data = json.loads(pointer.read_text(encoding="utf-8"))
            active = current_index_dir(root)
            meta_path = active / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(data["generation"], meta["generation"])
            meta["generation"] = 901
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            self.assert_query_fails_closed_and_force_recovers(root, pointer, "find", "target")

    def test_missing_current_pointer_with_published_generation_fails_closed_and_recovers(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            pointer = root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE
            pointer.unlink()

            code, records, _ = run_cli(root, "find", "target")
            self.assertEqual(4, code)
            self.assertEqual("error", records[0].get("rec"))
            self.assertIn("build --force", records[0].get("message", ""))

            rebuild_code, _, _ = run_cli(root, "build", "--force")
            self.assertEqual(0, rebuild_code)
            self.assertGreater(json.loads(pointer.read_text(encoding="utf-8"))["generation"], 1)
            self.assertTrue(pointer.is_file())
            self.assertEqual(0, run_cli(root, "find", "target")[0])

            active = current_index_dir(root)
            (active / "external.jsonl").unlink()
            pointer.unlink()
            code, records, _ = run_cli(root, "find", "target")
            self.assertEqual(4, code)
            self.assertEqual("error", records[0].get("rec"))
            self.assertIn("build --force", records[0].get("message", ""))
            rebuild_code, _, _ = run_cli(root, "build", "--force")
            self.assertEqual(0, rebuild_code)
            self.assertGreater(json.loads(pointer.read_text(encoding="utf-8"))["generation"],
                               json.loads((active / "meta.json").read_text(encoding="utf-8"))["generation"])

    def test_refs_keeps_one_generation_during_concurrent_pointer_switch(self):
        with make_workspace() as temp:
            root = Path(temp)
            source = root / "source.md"
            source.write_text("target_old.md\n", encoding="utf-8")
            (root / "target_old.md").write_text("old\n", encoding="utf-8")
            (root / "target_new.md").write_text("new\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            old_generation = json.loads(
                (current_index_dir(root) / "meta.json").read_text(encoding="utf-8"))["generation"]
            source.write_text("target_new.md\n", encoding="utf-8")

            graph_commands = sys.modules["wsidx_core.commands.graph"]
            original_load_index = graph_commands.load_index
            switched = {"done": False}

            def switch_pointer_after_manifest_load(*args, **kwargs):
                result = original_load_index(*args, **kwargs)
                if not switched["done"]:
                    proc = subprocess.run(
                        [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"), "--root", str(root), "build"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
                    self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
                    switched["done"] = True
                return result

            with mock.patch.object(graph_commands, "load_index", side_effect=switch_pointer_after_manifest_load):
                code, records, _ = run_cli(root, "refs", "target_old.md")

            meta = next(r for r in records if r.get("cmd") == "refs")
            rows = [r for r in records if r.get("rec") == "row"]
            self.assertTrue(switched["done"])
            self.assertEqual(0, code)
            self.assertEqual(old_generation, meta.get("generation"))
            self.assertTrue(any(r.get("path") == "source.md" and r.get("to") == "target_old.md"
                                for r in rows))

    def test_batched_refs_reuse_offsets_and_recover_missing_range(self):
        from wsidx_core import store

        with make_workspace() as temp:
            root = Path(temp)
            targets = ("alpha.md", "beta.md")
            for target in targets:
                (root / target).write_text("target\n", encoding="utf-8")
            (root / "source.md").write_text("Use alpha.md and beta.md.\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])

            with mock.patch.object(store, "IncomingEdgeIndex", wraps=store.IncomingEdgeIndex) as reader:
                code, records, _ = run_cli(root, "refs", *targets)
                self.assertEqual(0, code)
                self.assertEqual(1, reader.call_count)
            self.assertEqual(list(targets), [r["to"] for r in records if r["rec"] == "row"])

            with mock.patch.object(store, "scan_edges", side_effect=AssertionError("expected indexed lookup")):
                code, records, _ = run_cli(root, "why", *targets)
                self.assertEqual(0, code)
                self.assertEqual([1, 1], [r["被引用次数"] for r in records if r["rec"] == "row"])
                code, records, _ = run_cli(root, "index", "refs", targets[0])
                self.assertEqual(0, code)
                self.assertEqual([targets[0]], [r["to"] for r in records if r["rec"] == "row"])

            sidecar = current_index_dir(root) / "edges.idx.json"
            offsets = json.loads(sidecar.read_text(encoding="utf-8"))
            del offsets["ranges"][targets[0]]
            sidecar.write_text(json.dumps(offsets), encoding="utf-8")
            code, records, _ = run_cli(root, "refs", *targets)
            self.assertEqual(0, code)
            self.assertEqual(list(targets), [r["to"] for r in records if r["rec"] == "row"])
            self.assertEqual(["index-corrupt", "index-corrupt"],
                             [r["edge_load_mode"] for r in records if r["rec"] == "meta"])

    def test_incremental_defers_old_graph_and_recovers_a_corrupt_graph(self):
        from wsidx_core import build_pipeline

        with make_workspace() as temp:
            root = Path(temp)
            (root / "source.md").write_text("Refer to 目标.md.\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            (root / "目标.md").write_text("New target\n", encoding="utf-8")
            with mock.patch.object(build_pipeline, "load_prev_relations",
                                   side_effect=AssertionError("name change invalidates previous graph")):
                code, _, diagnostics = run_cli(root, "build", "--incremental")
            self.assertEqual(0, code, diagnostics)
            generation = current_index_dir(root)
            meta = json.loads((generation / "meta.json").read_text(encoding="utf-8"))
            self.assertFalse(meta["incremental"]["applied"])
            self.assertIn("名字表变了", meta["incremental"]["reason"])
            self.assertEqual(["目标.md"], [row["to"] for row in read_jsonl(generation / "edges.jsonl")])

            (generation / "edges.jsonl").write_text("{broken", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build", "--incremental")[0])
            repaired = current_index_dir(root)
            meta = json.loads((repaired / "meta.json").read_text(encoding="utf-8"))
            self.assertFalse(meta["incremental"]["applied"])
            self.assertEqual(0, meta["incremental"]["unchanged_files"])
            self.assertEqual(["目标.md"], [row["to"] for row in read_jsonl(repaired / "edges.jsonl")])

    def test_cross_space_build_keeps_each_space_snapshot_during_concurrent_switch(self):
        with make_workspace() as temp:
            root = Path(temp)
            space_a, space_b = root / "A", root / "B"
            space_a.mkdir()
            space_b.mkdir()
            source = space_a / "source.md"
            source.write_text("target_old.md\n", encoding="utf-8")
            (space_b / "target_old.md").write_text("old\n", encoding="utf-8")
            (space_b / "target_new.md").write_text("new\n", encoding="utf-8")
            self.assertEqual(0, run_cli(space_a, "build")[0])
            self.assertEqual(0, run_cli(space_b, "build")[0])
            source.write_text("target_new.md\n", encoding="utf-8")

            control_commands = sys.modules["wsidx_core.commands.control"]
            original_load_name_maps = control_commands.load_name_maps
            switched = {"done": False}

            def switch_space_after_name_map(space_path, *args, **kwargs):
                result = original_load_name_maps(space_path, *args, **kwargs)
                if (not switched["done"]
                        and os.path.abspath(os.fspath(space_path)) == os.path.abspath(space_a)):
                    proc = subprocess.run(
                        [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"), "--root", str(space_a), "build"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
                    self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
                    switched["done"] = True
                return result

            with mock.patch.object(control_commands, "load_name_maps", side_effect=switch_space_after_name_map):
                code, _, _ = run_cli(root, "index", "build")

            cross_path = root / ".wsidx" / "cross_space.jsonl"
            cross = read_jsonl(cross_path)
            self.assertTrue(switched["done"])
            self.assertEqual(0, code)
            self.assertEqual(1, len(cross))
            self.assertEqual("B/target_old.md", cross[0]["to"])

    def test_staleness_probe_does_not_cache_old_result_within_process(self):
        with make_workspace() as temp:
            root = Path(temp)
            doc = root / "source.md"
            doc.write_text("old_name.md\n", encoding="utf-8")
            (root / "old_name.md").write_text("old\n", encoding="utf-8")
            (root / "new_name.md").write_text("new\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            man, _, meta = WSIDX.load_index(types.SimpleNamespace(root=str(root)), need_edges=False)

            before = WSIDX.staleness_probe(str(root), meta, man, limit=len(man))
            self.assertEqual("not-detected", before["state"])
            stat = doc.stat()
            doc.write_text("new_name.md\n", encoding="utf-8")
            os.utime(doc, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            after = WSIDX.staleness_probe(str(root), meta, man, limit=len(man))
            self.assertEqual("stale", after["state"])
            self.assertGreater(after["changed"], 0)

    def test_staleness_sample_keeps_manifest_order_when_mtimes_tie(self):
        from wsidx_core import freshness

        manifest = [{"path": path, "mtime": mtime} for path, mtime in (
            ("old.md", 2), ("first.md", 8), ("newest.md", 9), ("second.md", 8),
            ("third.md", 8), ("other.md", 4),
        )]
        with mock.patch.object(freshness, "file_record_state", return_value="changed"):
            probe = freshness.staleness_probe(".", {}, manifest, limit=3)
        self.assertEqual(3, probe["checked"])
        self.assertEqual(["newest.md", "first.md", "second.md"], [item["path"] for item in probe["samples"]])

    def test_incomplete_baseline_propagates_through_ensure_and_control_plane(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "doc.md").write_text("hello\n", encoding="utf-8")
            scan_module = sys.modules["wsidx_core.workspace_scan"]
            original_walk = scan_module.os.walk
            injected = {"done": False}

            def walk_with_error(top, *args, **kwargs):
                if not injected["done"] and display_path(os.path.abspath(top)) == os.path.abspath(root):
                    injected["done"] = True
                    callback = kwargs.get("onerror")
                    if callback:
                        callback(PermissionError(13, "permission denied", str(root / "locked")))
                yield from original_walk(top, *args, **kwargs)

            with mock.patch.object(scan_module.os, "walk", side_effect=walk_with_error):
                build_code, build_records, _ = run_cli(root, "build")
            build_meta = next(r for r in build_records if r.get("cmd") == "build")
            self.assertEqual(0, build_code)
            self.assertFalse(build_meta["coverage"]["scan_complete"])

            ensure_code, ensure_records, _ = run_cli(root, "ensure")
            ensure_meta = next(r for r in ensure_records if r.get("cmd") == "ensure")
            ensure_row = next(r for r in ensure_records if r.get("action"))
            self.assertEqual(0, ensure_code)
            self.assertEqual("incomplete", ensure_meta.get("baseline_integrity"))
            self.assertEqual("not-detected", ensure_meta.get("freshness"))
            self.assertEqual("baseline-incomplete", ensure_row.get("action"))

            index_build_code, index_build_records, _ = run_cli(root, "index", "build")
            control_rows = [r for r in index_build_records if r.get("rec") == "row"]
            self.assertEqual(0, index_build_code)
            self.assertEqual("incomplete", control_rows[0].get("baseline_integrity"))
            self.assertEqual("baseline-incomplete", control_rows[0].get("status"))
            list_code, list_records, _ = run_cli(root, "index", "list")
            list_rows = [r for r in list_records if r.get("rec") == "row"]
            root_row = next(r for r in list_rows if r.get("space") == ".")
            self.assertEqual(0, list_code)
            self.assertEqual("incomplete", root_row.get("baseline_integrity"))
            self.assertEqual("attention", root_row.get("health"))
            self.assertIn("BASELINE_INCOMPLETE", " ".join(root_row["health_flags"]))

            rebuild_code, rebuild_records, _ = run_cli(root, "ensure", "--rebuild")
            rebuilt_row = next(r for r in rebuild_records if r.get("action") == "rebuilt")
            self.assertEqual(0, rebuild_code)
            self.assertEqual("complete", rebuilt_row.get("baseline_integrity_after"))
            active_meta = json.loads((current_index_dir(root) / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(active_meta["coverage"]["scan_complete"])

    def test_directory_link_is_reported_and_makes_coverage_ratio_unknown(self):
        with make_workspace() as temp:
            root = Path(temp)
            target = TEMP_ROOT / (root.name + "-external-target")
            self.assertTrue(target.resolve().is_relative_to(TEMP_ROOT.resolve()))
            self.addCleanup(shutil.rmtree, target, ignore_errors=True)
            target.mkdir()
            (target / "hidden.md").write_text("not traversed\n", encoding="utf-8")
            links = []
            symlink = root / "linked_symlink"
            try:
                os.symlink(target, symlink, target_is_directory=True)
                links.append(symlink)
            except OSError:
                if os.name != "nt":
                    raise
            if os.name == "nt":
                junction = root / "linked_junction"
                proc = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(target)],
                                      capture_output=True, text=True, encoding="utf-8", errors="replace")
                self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
                links.append(junction)
            if not links:
                self.skipTest("directory-link creation is unavailable")

            code, records, _ = run_cli(root, "build")
            meta = next(r for r in records if r.get("cmd") == "build")
            coverage = meta["coverage"]
            samples = coverage.get("exclusion_samples", [])
            self.assertEqual(0, code)
            self.assertEqual(len(links), coverage["directory_links_not_followed"]["count"])
            for link in links:
                link_row = next((r for r in samples if r.get("path") == link.name), None)
                self.assertIsNotNone(link_row)
                self.assertEqual("directory-link-not-followed", link_row["reason"])
            self.assertFalse(coverage.get("scan_complete"))
            self.assertEqual("unknown", coverage.get("coverage_ratio_state"))
            self.assertEqual(0, coverage.get("excluded_files"))
            self.assertFalse(any(r["path"] == "hidden.md"
                                 for r in read_jsonl(current_index_dir(root) / "manifest.jsonl")))

    def test_published_generation_and_query_keep_existing_jsonl_shape(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "source.md").write_text("target.md\n", encoding="utf-8")
            (root / "target.md").write_text("target\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])

            pointer = json.loads((root / ".wsidx" / WSIDX.CURRENT_GENERATION_FILE).read_text(encoding="utf-8"))
            active = current_index_dir(root)
            meta = json.loads((active / "meta.json").read_text(encoding="utf-8"))
            edge_index = json.loads((active / "edges.idx.json").read_text(encoding="utf-8"))
            self.assertEqual(pointer["generation"], meta["generation"])
            self.assertEqual((active / "edges.jsonl").stat().st_size, edge_index["bytes"])
            self.assertEqual(len(read_jsonl(active / "edges.jsonl")), edge_index["lines"])
            self.assertTrue(all((active / name).is_file() for name in WSIDX.GENERATED_ARTIFACTS))

            code, records, _ = run_cli(root, "refs", "target.md")
            self.assertEqual(0, code)
            self.assertEqual("meta", records[0]["rec"])
            self.assertTrue(any(r.get("rec") == "row" and r.get("path") == "source.md"
                                for r in records))

    def test_incremental_build_reads_and_publishes_active_generation(self):
        with make_workspace() as temp:
            root = Path(temp)
            source = root / "source.md"
            source.write_text("target_a.md\n", encoding="utf-8")
            (root / "target_a.md").write_text("a\n", encoding="utf-8")
            (root / "target_b.md").write_text("b\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])

            code, _, _ = run_cli(root, "build", "--incremental")
            active_meta = json.loads((current_index_dir(root) / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(0, code)
            self.assertTrue(active_meta["incremental"]["applied"])

            before = source.stat()
            source.write_text("target_b.md\n", encoding="utf-8")
            self.assertEqual(before.st_size, source.stat().st_size)
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
            code, _, _ = run_cli(root, "build", "--incremental")
            self.assertEqual(0, code)
            edges = read_jsonl(current_index_dir(root) / "edges.jsonl")
            self.assertIn("target_b.md", {e["to"] for e in edges})
            self.assertNotIn("target_a.md", {e["to"] for e in edges})

    def test_schema_exposes_parser_contract_for_agent_callers(self):
        code, records, _ = run_cli(Path(tempfile.gettempdir()), "schema")
        schema = next(r for r in records if r.get("rec") == "schema")
        self.assertEqual(0, code)
        self.assertIn("cli_contract", schema)
        commands = schema["cli_contract"]["commands"]
        self.assertEqual(set(commands), {row["name"] for row in schema["commands"]})
        self.assertIn("build", commands)
        self.assertIn("--incremental", commands["build"]["options"])
        self.assertIn("--exhaustive", commands["chain"]["options"])
        self.assertIn("--commits", commands["impact"]["options"])
        self.assertIn("--kind", commands["focus"]["options"])
        self.assertEqual(["doc", "code", "binary", "other"],
                         commands["find"]["options"]["--kind"]["choices"])
        self.assertIn("choices", commands["refs"]["options"]["--state"])
        self.assertIn("argparse", schema["cli_contract"]["failure_output"])
        self.assertEqual("empty", schema["output_convention"]["preflight_errors"]
                         ["missing_index"]["stdout"])
        self.assertIn("build --force", schema["artifact_publication"]["recovery"])

    def test_preflight_output_modes_match_schema(self):
        with make_workspace() as temp:
            root = Path(temp)
            code, records, stderr = run_cli(root, "find", "needle")
            self.assertEqual(2, code)
            self.assertEqual([], records)
            self.assertIn("先跑", stderr)

            proc = subprocess.run(
                [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"), "--root", str(root),
                 "find", "needle", "--not-a-real-option"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(2, proc.returncode)
            self.assertEqual("", proc.stdout)
            self.assertIn("usage:", proc.stderr)

    def test_existing_command_routes_work_through_published_generation(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "source.md").write_text("target.md\n", encoding="utf-8")
            (root / "target.md").write_text("target body\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])

            commands = [
                ("find", "target"),
                ("search", "target"),
                ("show", "target.md"),
                ("refs", "target.md"),
                ("chain", "target.md"),
                ("impact", "target.md"),
                ("node", "target.md"),
                ("why", "target.md"),
                ("stats",),
                ("stale",),
                ("ensure",),
                ("focus", "target"),
                ("index", "build"),
                ("index", "list"),
                ("index", "refs", "target.md"),
            ]
            for args in commands:
                with self.subTest(command=args):
                    code, records, _ = run_cli(root, *args)
                    self.assertEqual(0, code)
                    self.assertTrue(records, "command produced no JSONL records")
                    self.assertTrue(all(isinstance(r.get("rec"), str) for r in records))
                    self.assertNotIn("_index_dir", json.dumps(records, ensure_ascii=False))

            # The fixture has no Git history even when the suite runs from a clone.
            with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(root.parent.resolve())}):
                code, records, _ = run_cli(root, "cochange")
            self.assertEqual(3, code)
            self.assertEqual("meta", records[0]["rec"])

    def test_intentional_exclusions_do_not_make_scan_incomplete(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "keep").mkdir()
            (root / "keep" / "ok.md").write_text("hello\n", encoding="utf-8")
            (root / "intentional").mkdir()
            (root / "intentional" / "skip.md").write_text("skip\n", encoding="utf-8")
            (root / "one-off.txt").write_text("excluded file\n", encoding="utf-8")
            (root / ".wsidxignore").write_text("intentional/\none-off.txt\n", encoding="utf-8")

            code, records, _ = run_cli(root, "build")
            meta = next(r for r in records if r.get("cmd") == "build")
            coverage = meta["coverage"]
            self.assertEqual(0, code)
            self.assertTrue(coverage.get("scan_complete"))
            self.assertGreater(coverage.get("exclusion_counts", {}).get("ignore:intentional/", 0), 0)
            self.assertEqual(1, coverage.get("excluded_path_counts", {}).get("individual_files"))
            self.assertTrue(any(r["path"] == "intentional" and r["kind"] == "directory"
                                for r in coverage["exclusion_samples"]))
            self.assertTrue(any(r["path"] == "one-off.txt" and r["kind"] == "file"
                                for r in coverage["exclusion_samples"]))


    def test_moved_index_uses_current_root_for_staleness(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "source.md").write_text("old body\n", encoding="utf-8")
            (root / "other.md").write_text("other\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            meta_path = current_index_dir(root) / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertIn("root_hint", meta)
            self.assertNotIn("root", meta)

            with tempfile.TemporaryDirectory() as dest:
                moved = Path(dest) / "moved"
                shutil.copytree(root, moved, copy_function=shutil.copy2)
                (moved / "source.md").write_text("changed body\n", encoding="utf-8")
                code, records, _ = run_cli(moved, "stats")
                self.assertEqual(0, code)
                meta_out = records[0]
                self.assertEqual(str(root), meta_out.get("root_hint"))
                self.assertTrue(meta_out.get("notice_root_relocated"))
                self.assertTrue(meta_out.get("stale_probe"), "moved index must still run a staleness probe")
                self.assertGreaterEqual(meta_out["stale_probe"]["changed"], 1)
                self.assertTrue(meta_out.get("stale"))

    def test_ambiguous_basename_is_not_silently_picked(self):
        with make_workspace() as temp:
            root = Path(temp)
            for name in ("a", "b", "c"):
                (root / name).mkdir()
                (root / name / "same.md").write_text(name + "\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])

            code, records, _ = run_cli(root, "show", "same.md")
            self.assertEqual(0, code)
            meta = records[0]
            self.assertTrue(meta.get("ambiguous"))
            self.assertEqual(3, len(meta.get("candidates", [])))
            self.assertFalse(any(r.get("rec") == "row" for r in records))

            code, records, _ = run_cli(root, "show", "same.md", "--pick", "2")
            self.assertEqual(0, code)
            row = next(r for r in records if r.get("rec") == "row")
            self.assertEqual(meta["candidates"][1], row["path"])

    def test_invalid_kind_is_rejected_before_query(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "note.md").write_text("needle\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            proc = subprocess.run(
                [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"),
                 "--root", str(root), "find", "needle", "--kind", "data"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(2, proc.returncode)
            self.assertIn("invalid choice", proc.stderr)

    def test_refs_ambiguity_requires_pick_and_dropped_counter_accumulates(self):
        with make_workspace() as temp:
            root = Path(temp)
            for name in ("a", "b"):
                (root / name).mkdir()
                (root / name / "same.md").write_text("body\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            code, records, _ = run_cli(root, "refs", "same.md")
            self.assertEqual(0, code)
            self.assertTrue(records[0].get("ambiguous"))
            self.assertFalse(any(r.get("rec") == "row" for r in records))


    def test_refs_dropped_counter_accumulates_across_filters(self):
        with make_workspace() as temp:
            root = Path(temp)
            (root / "target.md").write_text("target\n", encoding="utf-8")
            (root / "b_backtick.md").write_text("see `target.md`\n", encoding="utf-8")
            (root / "c_bare.md").write_text("see target.md\n", encoding="utf-8")
            self.assertEqual(0, run_cli(root, "build")[0])
            code, records, _ = run_cli(
                root, "refs", "target.md", "--evidence-class", "B", "--nearest")
            self.assertEqual(0, code)
            meta = records[0]
            self.assertGreaterEqual(meta.get("edges_dropped_by_max_ambig", 0), 1)


if __name__ == "__main__":
    unittest.main()
