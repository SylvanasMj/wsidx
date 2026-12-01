"""Explicit Markdown destinations, candidate fingerprints and scoped invalidation."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import build_pipeline
from wsidx_core.graph import score_relations
from wsidx_core.sqlite_store import Snapshot


class LinkEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = make_workspace()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, path, content):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode() if isinstance(content, str) else content)

    def cli(self, *args, code=0):
        result, rows, stderr = run_cli(self.root, *args)
        self.assertEqual(code, result, (args, rows, stderr))
        return rows

    def refs(self, path, *args):
        return self.cli("refs", path, "--occurrences", *args)[1:]

    def test_explicit_link_owns_destination_even_with_conflicting_label_and_title(self):
        self.write("a/config.md", "local")
        self.write("b/config.md", "remote")
        self.write("b/new file(2).md", "spaces")
        self.write("a/guide.md", (
            'See [config.md](../b/config.md#about "config.md").\n'
            '[also](../b/config.md?view=1#about) [missing](./absent/config.md)\n'
            '[web config.md](https://example.test/config.md) and [header](#config.md)\n'
            '[spaces](<../b/new file(2).md#about>) and [encoded](../b/new%20file(2).md)\n'
        ))
        self.write("guide.md", "[B](b/config.md#intro)")
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.cli("project", "enable", "--storage", backend)
                for flags in ((), ("--nearest", "--resolved")):
                    self.assertEqual([], self.refs("a/config.md", *flags))
                    rows = self.refs("b/config.md", *flags)
                    self.assertEqual(["a/guide.md", "guide.md"], [r["path"] for r in rows])
                    first = rows[0]
                    self.assertEqual(("relative-path", "unique", "verified", 1, 2), (
                        first["form"], first["resolution"], first["verification_state"], first["line"], first["count"]))
                    for occurrence, literal in zip((first, *first["additional_occurrences"]),
                            ("../b/config.md#about", "../b/config.md?view=1#about")):
                        offset = occurrence["token_offset"]
                        self.assertEqual(literal, occurrence["token_literal"])
                        self.assertEqual(literal, occurrence["snippet"][offset:offset + len(literal)])
                spaces = self.refs("b/new file(2).md")[0]
                self.assertEqual(("a/guide.md", 2), (spaces["path"], spaces["count"]))

    def test_missing_local_link_becomes_verified_on_reported_addition(self):
        self.write("a/config.md", "local")
        self.write("a/guide.md", "[config.md](../b/config.md#about)")
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual([], self.refs("a/config.md"))
                self.write("b/config.md", "new")
                change = self.cli("project", "update", "b/config.md")[0]["audit"]
                self.assertIn("a/guide.md", change["analyzed_sources"])
                after = self.refs("b/config.md", "--nearest", "--resolved")
                self.assertEqual(["a/guide.md"], [r["path"] for r in after])
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual(after, self.refs("b/config.md", "--nearest", "--resolved"))
                (self.root / "b/config.md").unlink()

    def test_distant_candidate_byte_change_rescores_untouched_source(self):
        self.write("a/config.md", b"A\n")
        self.write("a/bare.md", "See `config.md`")
        for json_queries in (True, False):
            with self.subTest(sqlite_json=json_queries), patch.object(Snapshot, "_has_json", json_queries):
                self.write("b/config.md", b"A\n")
                self.cli("project", "enable", "--storage", "sqlite")
                self.assertEqual("content-identical", self.refs("a/config.md")[0]["resolution"])
                for data, expected in ((b"A\r\n", "ambiguous"), (b"A\n", "content-identical")):
                    self.write("b/config.md", data)
                    change = self.cli("project", "update", "b/config.md")[0]["audit"]
                    self.assertEqual(["b/config.md"], [r["path"] for r in change["source_reads"]])
                    self.assertEqual(1, change["relation_work"]["additional_groups_rescored"])
                    self.assertEqual(2, change["relation_work"]["rows_scored"])
                    after = [self.refs(f"{folder}/config.md")[0] for folder in ("a", "b")]
                    self.assertEqual([expected, expected], [r["resolution"] for r in after])
                    self.assertTrue(all(r["verification_state"] == "candidate" for r in after))
                    self.cli("project", "enable", "--storage", "sqlite")
                    self.assertEqual(after, [self.refs(f"{folder}/config.md")[0] for folder in ("a", "b")])

    def test_missing_or_incomplete_fingerprints_cannot_prove_identical_contents(self):
        for ids, candidates in (({}, 2), ({"a": "known"}, 2), ({"a": "same", "b": "same"}, 3)):
            with self.subTest(ids=ids, count=candidates):
                edges = [{"from": "source", "to": target, "form": "filename", "token": "item",
                          "scope_distance": distance, "candidates": candidates}
                         for distance, target in enumerate(("a", "b"))]
                score_relations(edges, ids, lambda target: 0)
                self.assertTrue(all(r["resolution"] == "ambiguous" for r in edges))

    def test_previous_profile_triggers_reconcile_and_rebuild(self):
        self.write("a/guide.md", "[B](../b/config.md#about)")
        self.write("b/config.md", "target")
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                with patch.object(build_pipeline, "REFERENCE_REVISION", 3):
                    self.cli("project", "enable", "--storage", backend)
                old = self.cli("panel", "ask", "refs", "b/config.md", "--brief")[0]
                self.assertEqual("rebuild-for-current-rules", old["routes"][0]["relation_rules"]["state"])
                self.write("a/new.md", "note")
                denied = self.cli("project", "update", "a/new.md", code=2)[0]
                self.assertEqual("reconcile-required", denied["state"])
                self.cli(*denied["hint"])
                self.assertEqual("verified", self.refs("b/config.md")[0]["verification_state"])


if __name__ == "__main__":
    unittest.main()
