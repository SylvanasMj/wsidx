"""Regression checks for local scheduling and calibration safety."""

import os
import unittest
from pathlib import Path
from unittest import mock

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import build_pipeline
from wsidx_core.commands import panel, task, tune
from wsidx_core.execution import (
    DEFAULT_EXECUTION, ExecutionOptions, environment_id, load_profile, save_profile,
)
from wsidx_core.freshness import workspace_changes


class ExecutionTuningTests(unittest.TestCase):
    def setUp(self):
        work = make_workspace()
        self.addCleanup(work.cleanup)
        scratch = Path(work.name)
        self.root = scratch / "workspace"
        self.root.mkdir()
        local = str(scratch / "user-state")
        settings = mock.patch.dict(os.environ, {"LOCALAPPDATA": local, "XDG_STATE_HOME": local})
        settings.start()
        self.addCleanup(settings.stop)

    def cli(self, *args, code=0):
        actual, rows, stderr = run_cli(self.root, *args)
        self.assertEqual(code, actual, (args, rows, stderr))
        return rows[0], rows[1:]

    def test_profile_scope_override_and_environment_fallback(self):
        execution = ExecutionOptions(4, 8)
        source = self.root / "hello.py"
        source.write_text("VALUE = 1\n", encoding="utf-8")
        path = save_profile(self.root, "maintain", execution, {"workload": "edit"}, environment_id(self.root))
        self.assertEqual(DEFAULT_EXECUTION, load_profile(self.root, "build")[0])
        self.assertEqual(execution, load_profile(self.root, "maintain")[0])
        with mock.patch.object(panel, "build_index", wraps=panel.build_index) as build:
            self.cli("panel", "maintain")
            self.assertEqual(execution, build.call_args.kwargs["execution"])
            self.cli("panel", "maintain", "--force", "--io-workers", "2")
            self.assertEqual(ExecutionOptions(2, 8), build.call_args.kwargs["execution"])
        with mock.patch("wsidx_core.execution.environment_id", return_value="different-runtime"):
            self.assertEqual((DEFAULT_EXECUTION, {"state": "environment-changed"}),
                             load_profile(self.root, "maintain"))
        path.write_text("{invalid JSON", encoding="utf-8")
        self.assertEqual((DEFAULT_EXECUTION, {"state": "invalid"}), load_profile(self.root, "maintain"))
        self.cli("tune", "reset", "--scope", "maintain")
        self.assertEqual((DEFAULT_EXECUTION, {"state": "default"}), load_profile(self.root, "maintain"))
        save_profile(self.root, "build", execution, {"workload": "build"}, environment_id(self.root))
        with mock.patch.object(build_pipeline, "build_index", wraps=build_pipeline.build_index) as build:
            self.cli("build")
            self.assertEqual(execution, build.call_args.kwargs["execution"])
        source.write_text("VALUE = 10\n", encoding="utf-8")
        with mock.patch.object(task, "build_index", wraps=task.build_index) as build:
            self.cli("ensure", "--rebuild")
            self.assertEqual(execution, build.call_args.kwargs["execution"])

    def test_parallel_fingerprinting_preserves_records_and_change_order(self):
        sources = []
        for index in range(12):
            path = self.root / f"source{index:02}.py"
            path.write_bytes(b"VALUE = 1\n")
            sources.append((path.name, str(path)))
        cap = 1024 * 1024
        before = build_pipeline.build_manifest(sources, cap, None)
        parallel = ExecutionOptions(4, 2)
        self.assertEqual(before, build_pipeline.build_manifest(sources, cap, None, parallel))
        for index in (2, 5, 8):
            path = Path(sources[index][1])
            info = path.stat()
            path.write_bytes(b"VALUE = 2\n")
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        changes = workspace_changes(str(self.root), before["manifest"], sources, parallel)
        self.assertEqual(changes, workspace_changes(str(self.root), before["manifest"], sources))
        self.assertEqual(["source02.py", "source05.py", "source08.py"], changes["changed"])
        previous = {row["path"]: row for row in before["manifest"]}
        self.assertEqual(build_pipeline.build_manifest(sources, cap, previous),
                         build_pipeline.build_manifest(sources, cap, previous, parallel))

    def test_add_calibration_applies_separate_profile_and_preserves_index(self):
        source = self.root / "example.py"
        source.write_bytes(b"VALUE = 1\n")
        self.cli("panel", "maintain")
        pointer = self.root / ".wsidx" / "CURRENT.json"
        baseline = pointer.read_bytes()
        header, rows = self.cli("tune", "run", "--workload", "add", "--fixture", str(self.root),
                                "--repeats", "2", "--values", "1", "2", "--base-io-batch-files", "1", "--apply")
        self.assertEqual("applied", header["state"])
        self.assertEqual([1, 2, 2, 1], header["run_order"])
        self.assertEqual(3, header["counts"]["files"])
        self.assertEqual(5, len(header["serial_reference_evidence"]))
        self.assertTrue(all(row["evidence_equal"] for row in rows), rows)
        self.assertEqual(baseline, pointer.read_bytes())
        self.assertEqual(b"VALUE = 1\n", source.read_bytes())
        self.assertEqual([], list(pointer.parent.glob(".tune-*")))
        profiles = self.cli("tune", "status")[0]["profiles"]
        self.assertEqual(header["recommended"], profiles["maintain"]["options"])
        self.assertEqual("active", profiles["maintain"]["state"])
        self.assertEqual("default", profiles["build"]["state"])

    def test_budget_rejection_leaves_prior_profile(self):
        original = ExecutionOptions(2, 4)
        save_profile(self.root, "build", original, {"workload": "build"}, environment_id(self.root))
        header, rows = self.cli("tune", "run", "--workload", "build", "--files", "8",
                                "--repeats", "2", "--values", "1", "2", "--max-peak-mib", "0.5", "--apply",
                                code=2)
        self.assertEqual("no-eligible-profile", header["state"])
        self.assertIsNone(header["applied_profile"])
        self.assertTrue(all(row["evidence_equal"] and not row["eligible"] for row in rows))
        self.assertEqual(original, load_profile(self.root, "build")[0])

    def test_auto_confirms_project_baseline_options_without_touching_live_generation(self):
        (self.root / "example.py").write_bytes(b"VALUE = 1\n")
        self.cli("panel", "maintain")
        pointer = self.root / ".wsidx" / "CURRENT.json"
        original = pointer.read_bytes()
        header, rows = self.cli("tune", "auto", "--workload", "reconcile", "--files", "18",
                                "--workers", "1", "2", "--batches", "8", "64", "--repeats", "2", "--apply")
        self.assertEqual("applied", header["state"])
        self.assertEqual({"workers", "batches", "confirmation"}, set(header["stages"]))
        self.assertIn("project-dependencies.json", header["serial_reference_evidence"])
        self.assertTrue(all(row["evidence_equal"] for row in rows), rows)
        self.assertEqual(original, pointer.read_bytes())
        self.assertEqual([], list(pointer.parent.glob(".tune-*")))
        self.assertEqual(ExecutionOptions(**header["recommended"]), load_profile(self.root, "maintain")[0])

    def test_evidence_difference_disqualifies_faster_candidate(self):
        reference = {"edges.jsonl": "expected"}
        sample = {"evidence": {"edges.jsonl": "different"}, "cpu_ms": 7, "wall_ms": 10, "peak_rss_mib": 2}
        row = tune._summarize(ExecutionOptions(4, 16), [sample], reference, max_peak_mib=None)
        self.assertFalse(row["eligible"])
        self.assertEqual(["edges.jsonl"], row["samples"][0]["evidence_diff"])

    def test_tuning_contract_matches_parser(self):
        schema, _ = self.cli("schema")
        commands = schema["cli_contract"]["commands"]
        self.assertIn("--io-workers", commands["build"]["options"])
        self.assertIn("--io-batch-files", commands["panel"]["subcommands"]["maintain"]["options"])
        self.assertIn("--max-peak-mib", commands["tune"]["subcommands"]["run"]["options"])
        self.assertIn("--workers", commands["tune"]["subcommands"]["auto"]["options"])
        self.assertIn("tune", {command["name"] for command in schema["commands"]})
        self.assertEqual([1, 64], schema["tuning_workflow"]["variables"]["io_workers"]["range"])
