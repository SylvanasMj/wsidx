"""Check the optional, same-generation lookup after a file reference stops a branch."""

from pathlib import Path
import unittest

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core.workflow import supplement


class ReferenceHandoffTests(unittest.TestCase):
    def test_branch_receipt_uses_the_owning_panel_and_ignores_a_sibling_branch(self):
        for storage in ("jsonl", "sqlite"):
            with self.subTest(storage=storage), make_workspace() as temp:
                root = Path(temp)
                package = root / "package"
                package.mkdir()
                files = {
                    "rules.js": "module.exports = 1;\n",
                    "pack.cjs": "// selected branch\nrequire('./rules.js');\n",
                    "build.cjs": "// builds release\nrequire('./pack.cjs');\n",
                    "other.js": "require('./rules.js');\n",
                    "sibling.js": "require('./other.js');\n",
                }
                for name, body in files.items():
                    (package / name).write_text(body, encoding="utf8")
                self.assertEqual(run_cli(root, "panel", "register", "client", "package")[0], 0)
                self.assertEqual(run_cli(package, "project", "enable", "--storage", storage)[0], 0)
                result = supplement(root, "client:rules.js", "impact", 3, self.fail, via="pack.cjs")
                self.assertEqual(result["graph_access"]["targets_read"], 1)
                self.assertEqual([r["path"] for r in result["affected"]], ["pack.cjs"])
                hop = result["first_hop"]
                self.assertEqual((hop["state"], hop["form"], hop["line"]),
                                 ("indexed-reference-only", "relative-path", 2))
                action = hop["follow_up"]
                args = action["arguments"]
                self.assertEqual(action["tool"], "expand_evidence")
                self.assertEqual(args, {"target": "client:pack.cjs", "generation": result["reference_page"]["generation_id"],
                                        "view": "refs", "format": "brief", "limit": 3})
                lookup = ["panel", "expand", "--generation", args["generation"], "--limit", str(args["limit"]),
                          "--", args["view"], args["target"]]
                code, rows, _ = run_cli(root, *lookup)
                self.assertEqual(code, 0)
                self.assertEqual([(r["record"]["path"], r["record"]["line"], r["record"]["form"])
                                  for r in rows[1:]], [("build.cjs", 2, "relative-path")])

                (package / "new.cjs").write_text("require('./pack.cjs');\n", encoding="utf8")
                self.assertEqual(run_cli(package, "project", "update", "new.cjs")[0], 0)
                code, previous, _ = run_cli(root, *lookup)
                if code == 0:  # Retained snapshot: the original page is still readable.
                    self.assertEqual([r["record"]["path"] for r in previous[1:]], ["build.cjs"])
                else:
                    self.assertEqual((code, previous[0]["routes"][0]["state"]), (2, "generation-unavailable"))
