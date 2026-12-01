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

    def test_reference_uses_expand_to_the_first_definition_and_preserve_both_coordinates(self):
        self.write("docs/start/policy.md", "local")
        self.write("docs/archive/policy.md", "archive")
        destination = "../archive/policy.md#fees"
        self.write("docs/start/by-id.md", (
            "[旧政策][archive]\n\n[Archive]: " + destination + ' "policy.md"\n'
            "[archive]: policy.md\n![archive][] [aRchIVE]\n"
            "`[code][archive]` and \\[escaped][archive]\n"
            "[unused]: policy.md\n"
        ))
        self.write("docs/start/examples.md", (
            "~~~md\n[other]: policy.md\n[ignored][other]\n~~~\n"
            "    [indent]: policy.md\n[unbound][other] [policy.md][indent]\n"
        ))
        self.write("docs/start/undefined.md", "[policy.md][archive] [foo][policy.md]\n")
        self.write("docs/start/inline-code.md", "```markdown\n[ignored](policy.md)\n```\n")
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual([], self.refs("docs/start/policy.md"))
                for selectors in ((), ("--nearest", "--resolved")):
                    row, = self.refs("docs/archive/policy.md", *selectors)
                    self.assertEqual(("docs/start/by-id.md", 1, 3, "unique", "verified"), (
                        row["path"], row["line"], row["count"], row["resolution"], row["verification_state"]))
                    hits = [row, *row["additional_occurrences"]]
                    self.assertEqual([1, 5, 5], [hit["line"] for hit in hits])
                    self.assertEqual(["[旧政策][archive]", "![archive][]", "[aRchIVE]"],
                                     [hit["token_literal"] for hit in hits])
                    for hit in hits:
                        self.assertEqual({"line": 3, "column": 12, "destination": destination}, hit["definition"])
                        start = hit["token_offset"]
                        self.assertEqual(hit["token_literal"], hit["snippet"][start:start + len(hit["token_literal"])])
                brief = self.cli("panel", "ask", "refs", "docs/archive/policy.md", "--brief")[0]["routes"][0]
                _, proof = self.cli("panel", "expand", "refs", brief["target"], "--generation", brief["generation_id"],
                                    "--item", "1", "--occurrence", "2")
                self.assertEqual(row["definition"], proof["occurrences"][0]["definition"])

    def test_comment_definition_is_hidden_until_the_document_changes(self):
        self.write("draft/fees.md", "draft")
        self.write("stable/fees.md", "stable")
        guide = "support/guide.md"
        document = (
            "# Checkout\n\n<!-- obsolete example\n[fee-guide]: ../draft/fees.md#rates\n-->\n\n"
            "See [the fee schedule][fee-guide].\n\n[fee-guide]: ../stable/fees.md#rates\n"
        )
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.write(guide, document)
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual([], self.refs("draft/fees.md"))
                row, = self.refs("stable/fees.md", "--nearest", "--resolved")
                self.assertEqual((guide, 7, 1, "unique", "verified"), (
                    row["path"], row["line"], row["count"], row["resolution"], row["verification_state"]))
                self.assertEqual({"line": 9, "column": 14, "destination": "../stable/fees.md#rates"},
                                 row["definition"])
                self.write(guide, document.replace("<!-- obsolete example\n", "").replace("-->\n", ""))
                audit = self.cli("project", "update", guide)[0]["audit"]
                self.assertEqual([guide], [entry["path"] for entry in audit["source_reads"]])
                self.assertEqual([], self.refs("stable/fees.md"))
                after = self.refs("draft/fees.md", "--nearest", "--resolved")
                self.assertEqual((5, 3), (after[0]["line"], after[0]["definition"]["line"]))
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual(after, self.refs("draft/fees.md", "--nearest", "--resolved"))

    def test_comment_boundaries_shield_filename_fallbacks_and_preserve_visible_siblings(self):
        self.write("draft.md", "hidden")
        self.write("live.md", "visible")
        live = "[visible](live.md)"
        self.write("guide.md", "\n".join((
            "<!-- hidden block [dead](draft.md)",
            'path "draft.md"',
            "--> [also raw HTML](draft.md)",
            "before <!-- [dead](draft.md) --> 中文 " + live + " <!-- draft.md -->",
            "next <!-- hidden across lines",
            "draft.md --> " + live,
            "```md",
            "<!--",
            "```",
            live,
            "a `<!--` example " + live,
            r"an escaped \<!-- " + live,
            "",
            "    <!--",
            "",
            live,
            "starts <!-- inline across an indented continuation",
            "    [hidden](draft.md)",
            "[hidden](draft.md) --> " + live,
            "an unclosed inline opener <!--",
            "# new heading " + live + " -->",
        )))
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual([], self.refs("draft.md"))
                row, = self.refs("live.md", "--resolved", "--nearest")
                hits = [row, *row["additional_occurrences"]]
                self.assertEqual([4, 6, 10, 11, 12, 16, 19, 21], [hit["line"] for hit in hits])
                for hit in hits:
                    offset = hit["token_offset"]
                    self.assertEqual("live.md", hit["snippet"][offset:offset + 7])

    def test_quoted_blocks_and_multiline_code_stop_at_their_rendered_boundaries(self):
        self.write("draft.md", "hidden")
        self.write("stable.md", "visible")
        self.write("quoted.md", (
            "> <!-- docs example\n> [hide](draft.md)\n> --> [also hidden](draft.md)\n> [open](stable.md)\n"
            "\n> ```md\n> <!--\n> ```\n> [open](stable.md)\n\n> > <!-- unclosed nested block\n"
            "> > [hide](draft.md)\n> [open](stable.md)\n"
        ))
        self.write("code.md", (
            "Open ``literal example\n[a](draft.md) <!-- hidden marker [b](draft.md) -->\n"
            "[old]: draft.md\nend`` then [open](stable.md)\n\nUse [current][old].\n\n[old]: stable.md\n"
        ))
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual([], self.refs("draft.md"))
                rows = self.refs("stable.md", "--resolved", "--nearest")
                paths = {row["path"]: [row, *row.get("additional_occurrences", [])] for row in rows}
                self.assertEqual([4, 9, 13], [hit["line"] for hit in paths["quoted.md"]])
                self.assertEqual([4, 6], [hit["line"] for hit in paths["code.md"]])
                self.assertEqual(8, paths["code.md"][1]["definition"]["line"])

    def test_reference_definition_changes_or_late_target_only_recheck_their_sources(self):
        self.write("a/policy.md", "A")
        self.write("b/policy.md", "B")
        self.write("c/unrelated.md", "unrelated")
        guide = "a/start.md"
        for backend in ("jsonl", "sqlite"):
            with self.subTest(backend=backend):
                self.write(guide, "[details][old]\n[old]: <../b/policy.md?q#fees>\n")
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual(1, len(self.refs("b/policy.md", "--nearest", "--resolved")))
                self.write(guide, "[details][old]\n[old]: ../d/policy.md#fees\n")
                changed = self.cli("project", "update", guide)[0]["audit"]
                self.assertEqual([guide], [r["path"] for r in changed["source_reads"]])
                self.assertEqual([], self.refs("b/policy.md"))
                self.assertEqual([], self.refs("a/policy.md"))
                self.write("d/policy.md", "D")
                added = self.cli("project", "update", "d/policy.md")[0]["audit"]
                self.assertEqual({guide, "d/policy.md"}, set(added["analyzed_sources"]))
                after = self.refs("d/policy.md", "--nearest", "--resolved")
                self.assertEqual((guide, 1, 2), (after[0]["path"], after[0]["line"], after[0]["definition"]["line"]))
                self.cli("project", "enable", "--storage", backend)
                self.assertEqual(after, self.refs("d/policy.md", "--nearest", "--resolved"))
                (self.root / "d/policy.md").unlink()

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
                with patch.object(build_pipeline, "REFERENCE_REVISION", build_pipeline.REFERENCE_REVISION - 1):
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
