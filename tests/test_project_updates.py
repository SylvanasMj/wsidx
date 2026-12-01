"""Verify project maintenance through the ordinary CLI and native notifications."""

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
from time import monotonic, sleep
import unittest

from test_correctness_milestone import TRIALBENCH, current_index_dir, make_workspace, read_jsonl, run_cli


PROVIDER = b"def value(x   ):\n    return x\n"
NEW_PROVIDER = b"def value(x, y):\n    return x\n"
CALLER = b"from a import value\ndef wrapper():\n    return value(1)\n"


class ProjectUpdateTests(unittest.TestCase):
    def setUp(self):
        fixture = make_workspace()
        self.addCleanup(fixture.cleanup)
        self.temp = Path(fixture.name)
        self.root = self.temp / "project"
        self.root.mkdir()

    def write(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def call(self, *argv, root=None, code=0):
        actual, rows, stderr = run_cli(root or self.root, *argv)
        self.assertEqual(code, actual, (argv, rows, stderr))
        return rows

    def project(self, *argv, code=0):
        return self.call("project", *argv, code=code)[0]

    def chain(self):
        self.write("a.py", PROVIDER)
        self.write("b.py", CALLER)
        self.write("c.py", b"from b import wrapper\nwrapper()\n")
        self.write("unrelated.md", b"ordinary documentation\n")

    def wait_for_background(self, condition):
        state_path = self.root / ".wsidx" / "project-watch.json"
        deadline = monotonic() + 25
        state = {}
        while monotonic() < deadline:
            try:
                state = json.loads(state_path.read_bytes())
            except (FileNotFoundError, PermissionError):
                sleep(0.04)
                continue
            self.assertNotIn(state["state"], ("error", "baseline-incomplete"), state)
            if condition(state):
                return state
            sleep(0.04)
        self.fail(state)

    def start_background(self, cache):
        started = self.project("start", "--cache", cache)
        self.assertEqual("started", started["state"])

        def stop():
            if self.project("status")["watching"]:
                self.project("mode", "manual")
                self.wait_for_background(lambda state: state["state"] == "stopped")

        self.addCleanup(stop)
        return self.wait_for_background(lambda state: state["pid"] == started["pid"]
                                        and state["state"] == "watching")

    def assert_full_evidence(self, *options):
        oracle = self.temp / "oracle"
        if oracle.exists():
            self.assertEqual(self.temp, oracle.resolve().parent)
            shutil.rmtree(oracle)
        shutil.copytree(self.root, oracle, ignore=shutil.ignore_patterns(".wsidx"))
        self.call("panel", "maintain", "--force", *options, root=oracle)
        actual, full = current_index_dir(self.root), current_index_dir(oracle)
        for name, keys in {"manifest.jsonl": ("path",), "edges.jsonl": ("from", "to", "form"),
                           "external.jsonl": ("from", "form", "token")}.items():
            def keyed(index):
                return {tuple(row[key] for key in keys): row for row in read_jsonl(index / name)}

            self.assertEqual(keyed(full), keyed(actual), name)
        self.assertEqual((full / "edges.idx.json").read_bytes(), (actual / "edges.idx.json").read_bytes())

    def test_manual_chain_checks_cached_calls_and_updates_only_reported_sources(self):
        self.chain()
        self.assertEqual("manual", self.project("enable")["mode"])
        before = (self.root / "a.py").stat()
        self.write("a.py", NEW_PROVIDER)
        self.assertEqual(before.st_size, (self.root / "a.py").stat().st_size)
        os.utime(self.root / "a.py", ns=(before.st_atime_ns, before.st_mtime_ns))

        audit = self.project("update", "a.py")["audit"]
        self.assertEqual(["a.py"], [entry["path"] for entry in audit["source_reads"]])
        self.assertEqual(["a.py"], audit["analyzed_sources"])
        self.assertEqual(["a.py"], audit["manifest"]["changed"])
        self.assertEqual([], audit["edges"]["changed"])
        self.assertEqual([("b.py", "needs-change")],
                         [(row["path"], row["state"]) for row in audit["impact"]])
        self.assertEqual(CALLER, (self.root / "b.py").read_bytes())
        self.assert_full_evidence()

        self.write("b.py", CALLER.replace(b"value(1)", b"value(1, 2)"))
        audit = self.project("update", "b.py")["audit"]
        self.assertEqual(["b.py"], [entry["path"] for entry in audit["source_reads"]])
        self.assertEqual([("c.py", "compatible")],
                         [(row["path"], row["state"]) for row in audit["impact"]])
        self.assertEqual("unchanged", self.project("update", "b.py")["state"])
        self.assert_full_evidence()

    def test_add_rename_and_remove_recheck_exact_lookup_dependents(self):
        self.write("waiting.py", b"from config import setting\nsetting()\n")
        self.write("notes.md", b"See `./config.py` and config.unknownext\n")
        self.write("other.py", b"import unrelated_package\n")
        self.project("enable")
        self.write("config.py", b"def setting():\n    return 1\n")
        audit = self.project("update", "config.py")["audit"]
        self.assertEqual({"config.py", "waiting.py", "notes.md"},
                         {row["path"] for row in audit["source_reads"]})
        self.assertIn("waiting.py", audit["resolve_again"])
        self.assertIn("notes.md", audit["resolve_again"])
        self.assert_full_evidence()

        self.write("config.unknownext", b"payload\n")
        audit = self.project("update", "config.unknownext")["audit"]
        self.assertEqual({"config.unknownext", "notes.md"}, {row["path"] for row in audit["source_reads"]})
        self.assert_full_evidence()

        (self.root / "config.py").rename(self.root / "renamed.py")
        audit = self.project("update", "config.py", "renamed.py")["audit"]
        self.assertEqual(["config.py"], audit["manifest"]["removed"])
        self.assertEqual(["renamed.py"], audit["manifest"]["added"])
        self.assertEqual({"renamed.py", "waiting.py", "notes.md"},
                         {row["path"] for row in audit["source_reads"]})
        self.assert_full_evidence()
        (self.root / "config.unknownext").unlink()
        self.project("update", "config.unknownext")
        self.assert_full_evidence()

    def test_change_in_package_lookup_rechecks_only_its_consumers(self):
        self.write("pkg/__init__.py", b'"""package"""\n')
        self.write("pkg/module.py", b"VALUE = 1\n")
        self.write("caller.py", b"from pkg import module\n")
        self.write("other.py", b"from elsewhere import something\n")
        self.project("enable")
        self.write("pkg/__init__.py", b"module = 1\n")
        audit = self.project("update", "pkg/__init__.py")["audit"]
        self.assertEqual({"pkg/__init__.py", "caller.py"},
                         {item["path"] for item in audit["source_reads"]})
        self.assertEqual([["initializer", "pkg/__init__.py"]], audit["resolve_again"]["caller.py"])
        self.assert_full_evidence()

    def test_package_initializer_reenters_the_analysis_size_limit(self):
        self.write("pkg/__init__.py", b"# package\n" * 100)
        self.write("pkg/module.py", b"VALUE = 1\n")
        self.write("caller.py", b"from pkg import module\n")
        self.project("enable", "--content-cap-mb", "0.0005")
        self.write("pkg/__init__.py", b'"""package"""\n')
        audit = self.project("update", "pkg/__init__.py")["audit"]
        self.assertEqual({"pkg/__init__.py", "caller.py"},
                         {item["path"] for item in audit["source_reads"]})
        self.assert_full_evidence("--content-cap-mb", "0.0005")

    def test_scope_and_corrupt_sidecar_require_reconciliation(self):
        self.write("ignored/file.py", b"X = 1\n")
        self.write(".wsidxignore", b"ignored/\n")
        self.write("a.py", PROVIDER)
        self.project("enable")
        self.write("ignored/file.py", b"X = 2\n")
        self.assertEqual([], self.project("update", "ignored/file.py")["audit"]["source_reads"])
        pointer = self.root / ".wsidx" / "CURRENT.json"
        original = pointer.read_bytes()
        sidecar = current_index_dir(self.root) / "project-dependencies.json"
        sidecar.write_bytes(sidecar.read_bytes() + b" ")
        self.write("a.py", NEW_PROVIDER)
        self.assertEqual("reconcile-required", self.project("update", "a.py", code=2)["state"])
        self.assertEqual(original, pointer.read_bytes())
        self.assertEqual("baseline-ready", self.project("update", "--reconcile")["state"])
        self.assert_full_evidence()

    def test_reported_directory_move_and_removal_keep_evidence_local(self):
        self.write("old/a.py", b"VALUE = 1\n")
        self.write("old/sub/b.py", b"VALUE = 2\n")
        self.write("notes.md", b"See `./old/a.py` and `./new/a.py`.\n")
        self.write("unrelated.py", b"VALUE = 3\n")
        self.project("enable")
        (self.root / "old").rename(self.root / "new")
        audit = self.project("update", "old", "new")["audit"]
        self.assertEqual(["new"], audit["directory_scans"])
        self.assertEqual(["old/a.py", "old/sub/b.py"], audit["manifest"]["removed"])
        self.assertEqual(["new/a.py", "new/sub/b.py"], audit["manifest"]["added"])
        self.assertEqual({"new/a.py", "new/sub/b.py", "notes.md"}, {row["path"] for row in audit["source_reads"]})
        self.assert_full_evidence()

        (self.root / "new").rename(self.temp / "outside")
        audit = self.project("update", "new")["audit"]
        self.assertEqual(["new/a.py", "new/sub/b.py"], audit["manifest"]["removed"])
        self.assertEqual(["notes.md"], [row["path"] for row in audit["source_reads"]])
        self.assert_full_evidence()

    @unittest.skipUnless(os.name == "nt", "native real-time notifications require Windows")
    def test_background_imports_500_files_in_one_directory_notification_then_stops(self):
        self.chain()
        staging = self.temp / "staging"
        staging.mkdir()
        for index in range(500):
            (staging / f"added_{index:03}.py").write_bytes(b"VALUE = 1\n")

        started = self.start_background("off")
        self.assertEqual(1, started["reconciles"])
        self.assertEqual("already-watching", self.project("start")["state"])
        staging.rename(self.root / "incoming")
        completed = self.wait_for_background(lambda state: state.get("last_update", {}).get("added") == 500)
        last = completed["last_update"]
        self.assertEqual(started["pid"], completed["pid"])
        self.assertEqual((1, 1), (completed["reconciles"], completed["updates"]))
        self.assertEqual(("reported-paths", 500, ["incoming"]),
                         (last["scope"], last["source_reads"], last["directory_scans"]))
        self.assertEqual({"mode": "off", "retained_bytes": 0}, completed["cache"])
        self.assert_full_evidence()

        self.project("mode", "manual")
        self.wait_for_background(lambda state: state["state"] == "stopped")
        status = self.project("status")
        self.assertFalse(status["watching"])
        self.write("after_stop.py", b"VALUE = 2\n")
        self.assertEqual(status["generation_id"], self.project("status")["generation_id"])
        self.assertEqual("updated", self.project("update", "after_stop.py")["state"])

    @unittest.skipUnless(os.name == "nt", "native real-time notifications require Windows")
    def test_light_background_cache_only_reuses_verified_maintenance_data(self):
        self.chain()
        before = self.start_background("light")
        self.assertEqual("light", before["cache"]["mode"])
        self.assertGreater(before["cache"]["retained_bytes"], 0)

        self.write("a.py", NEW_PROVIDER)
        updated = self.wait_for_background(lambda state: state["updates"] == 1)
        self.assertEqual(1, updated["cache"]["hits"])
        self.assertEqual(1, updated["last_update"]["source_reads"])
        self.assertLessEqual(updated["cache"]["retained_bytes"], updated["cache"]["limit_bytes"])

        sidecar = current_index_dir(self.root) / "project-dependencies.json"
        source = sidecar.read_bytes()
        stamp = sidecar.stat()
        sidecar.write_bytes(source[:-1] + b" ")
        os.utime(sidecar, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.write("b.py", CALLER.replace(b"value(1)", b"value(1, 2)"))
        recovered = self.wait_for_background(lambda state: state["reconciles"] == 2)
        self.assertIn("不一致", recovered["last_reconcile"]["reason"])
        self.assert_full_evidence()

    @unittest.skipUnless(os.name == "nt", "Windows readers can temporarily block pointer replacement")
    def test_background_finishes_publish_after_other_reader_releases_pointer(self):
        self.chain()
        self.start_background("off")
        index = self.root / ".wsidx"
        pointer = index / "CURRENT.json"
        previous = pointer.read_bytes()
        with pointer.open("rb") as reader:
            self.write("new.py", b"VALUE = 3\n")
            deadline = monotonic() + 10
            while not list((index / "generations").glob("g2-*")):
                if monotonic() >= deadline:
                    self.fail("background did not assemble the second generation")
                sleep(0.02)
            sleep(0.16)
            self.assertEqual(previous, reader.read())
            self.wait_for_background(lambda state: state["updates"] == 0)
        updated = self.wait_for_background(lambda state: state["updates"] == 1)
        self.assertEqual(1, updated["reconciles"])
        self.assertNotEqual(previous, pointer.read_bytes())
        self.assertEqual([{"path": "new.py"}],
                         [{"path": row["path"]} for row in self.call("search", "new.py", "--exact")[1:]])

    @unittest.skipUnless(os.name == "nt", "native real-time notifications require Windows")
    def test_realtime_watches_actual_save_and_switches_to_manual(self):
        self.chain()
        self.project("enable")
        process = subprocess.Popen(
            [sys.executable, "-B", str(TRIALBENCH / "wsidx.py"), "--root", str(self.root), "project", "watch"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        )

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=8)
            process.stdout.close()

        self.addCleanup(cleanup)
        received = queue.Queue()

        def collect():
            for line in process.stdout:
                received.put(json.loads(line))

        reader = threading.Thread(target=collect, daemon=True)
        reader.start()

        def wait_for(state):
            deadline = monotonic() + 15
            observed = []
            while monotonic() < deadline:
                try:
                    row = received.get(timeout=max(0.1, deadline - monotonic()))
                except queue.Empty:
                    break
                observed.append(row)
                if row["state"] == state:
                    return row
                self.assertNotEqual("error", row["state"], row)
            self.fail((state, observed, process.poll()))

        wait_for("watching")
        status = self.project("status")
        self.assertTrue(status["watching"])
        self.assertEqual("realtime", status["mode"])
        self.write("a.py", NEW_PROVIDER)
        audit = wait_for("updated")["audit"]
        self.assertEqual(["a.py"], [item["path"] for item in audit["source_reads"]])
        self.assertEqual([("b.py", "needs-change")],
                         [(row["path"], row["state"]) for row in audit["impact"]])
        self.project("mode", "manual")
        wait_for("stopped")
        self.assertEqual(0, process.wait(timeout=10))
        reader.join(timeout=2)
        generation = self.project("status")["generation_id"]
        self.write("a.py", PROVIDER)
        self.assertEqual(generation, self.project("status")["generation_id"])
        self.assertEqual("updated", self.project("update", "a.py")["state"])
        self.assert_full_evidence()
