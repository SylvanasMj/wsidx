"""Run the fixed Django comparison in a disposable clone. See benchmarks.md."""
import argparse
import ast
import asyncio
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from time import perf_counter

from mcp import StdioServerParameters
from mcp.client import Client

APP = Path(__file__).resolve().parents[1]
REV = "141e791f48592011b0f38fb30d44291e3ce74ee0"
SEED = "django/utils/text.py"
VIA = "django/core/files/storage/base.py"
RG = ["rg", "--no-config", "--no-ignore", "--hidden", "--path-separator", "/",
      "-g", "!**/.git/**", "-g", "!**/.wsidx/**"]
ENV = {k: v for k, v in os.environ.items() if not k.startswith("WSIDX_")}
ENV.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")


def run(cwd, *args):
    return subprocess.check_output(args, cwd=cwd, env=ENV, text=True, encoding="utf8")


def imports(root, path):
    """Only resolve ImportFrom nodes with an explicit module on this fixed fixture."""
    raw = (root / path).read_bytes()
    tree = ast.parse(raw, filename=path)
    lines = raw.decode("utf-8-sig", "replace").splitlines()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            parts = path.split("/")[:-node.level] if node.level else []
            target = "/".join(parts + node.module.split(".")) + ".py"
            yield target, path, node.lineno, lines[node.lineno - 1].strip()


def build_sql(root, db):
    files = run(root, "git", "-c", "core.quotePath=false", "ls-files", "-z").split("\0")[:-1]
    skipped = []
    with db:
        db.executescript("""
            CREATE TABLE files(path TEXT PRIMARY KEY, name TEXT) WITHOUT ROWID;
            CREATE INDEX by_name ON files(name);
            CREATE TABLE links(dst TEXT, src TEXT, line INTEGER, proof TEXT);
        """)
        db.executemany("INSERT INTO files VALUES (?,?)", ((p, p.split("/")[-1].lower()) for p in files))
        for path in files:
            if path.endswith(".py"):
                try:
                    db.executemany("INSERT INTO links VALUES (?,?,?,?)", imports(root, path))
                except (SyntaxError, UnicodeError):
                    skipped.append(path)
        db.execute("CREATE INDEX by_dst ON links(dst,src)")
    return {"tracked": len(files), "skipped_python": skipped}


def traditional(root, task, *, prefilter=False):
    if task == "path":
        return SEED if (root / SEED).is_file() else None
    if task == "names":
        files = run(root, *RG, "--files", "--iglob", "text.py", ".")
        return sorted(p.removeprefix("./") for p in files.splitlines())
    if task == "line":
        return [VIA, 8, (root / VIA).read_text("utf8").splitlines()[7].strip()]
    # The first hop is specified for every method. Prefilter possible importers
    # of that file before AST verification. This regex is specific to Django.
    pattern = r"from\s+(\.+|django\.core\.files\.storage\.)base\b"
    if prefilter:
        # Extra baseline: reject unrelated relative imports by their directory
        # before parsing. The snapshot also checks this shortcut against SQL.
        paths = {VIA}
        matches = run(root, *RG, "--no-heading", "--no-line-number", "--with-filename", "--color=never",
                      "-g", "*.py", pattern, ".")
        for match in matches.splitlines():
            path, _, line = match.removeprefix("./").partition(":")
            for prefix in re.findall(pattern, line):
                if prefix.startswith("django") or path.split("/")[:-len(prefix)] == VIA.split("/")[:-1]:
                    paths.add(path)
    else:
        matches = run(root, *RG, "-l", "-g", "*.py", pattern, ".")
        paths = {p.removeprefix("./") for p in matches.splitlines()} | {VIA}
    return sorted([1 if dst == SEED else 2, dst, src, line] for p in paths
                  for dst, src, line, _ in imports(root, p) if (dst == SEED and src == VIA) or dst == VIA)


def narrow(db, task):
    if task == "path":
        return db.execute("SELECT path FROM files WHERE path=?", (SEED,)).fetchone()[0]
    if task == "names":
        return sorted(row[0] for row in db.execute("SELECT path FROM files WHERE name='text.py'"))
    if task == "line":
        return list(db.execute("SELECT src,line,proof FROM links WHERE dst=? AND src=? AND line=8",
                               (SEED, VIA)).fetchone())
    rows = db.execute("SELECT dst,src,line FROM links WHERE (dst=? AND src=?) OR dst=?", (SEED, VIA, VIA))
    return sorted([1 if dst == SEED else 2, dst, src, line] for dst, src, line in rows)


def inspect_coverage(database):
    """Count affected files separately from failed phases on this SQLite schema."""
    types, phases = Counter(), Counter()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as con:
        for path, payload in con.execute("SELECT path,payload FROM files"):
            errors = json.loads(payload).get("content_errors")
            if errors:
                types[Path(path).suffix or "(no suffix)"] += 1
                phases.update(errors.keys())
    return {"files": sum(types.values()), "extensions": dict(types), "phases": dict(phases)}


async def measure(root, db, report):
    params = StdioServerParameters(command=sys.executable, cwd=root, env={"PYTHONUTF8": "1"},
                                   args=["-B", str(APP / "addons/mcp/wsidx_mcp.py"), "--root", str(root),
                                         "--query-cache", "off"])
    async with Client(params, read_timeout_seconds=90) as client:
        async def call(tool, **kwargs):
            reply = await client.call_tool(tool, kwargs)
            data = json.loads(reply.content[0].text)
            if reply.is_error or data["exit_code"]:
                raise RuntimeError(data)
            return data

        async def indexed(task):
            if task == "line":
                data = await call("expand_evidence", **receipt, occurrence=1)
                row = data["records"][1]
                piece = row["occurrences"][0]
                return [row["path"], piece["line"], piece["snippet"].strip()]
            if task == "impact":
                data = await call("workspace_workflow", path=SEED, include="impact", via=VIA, limit=10)
                result = data["supplement"]
                if result["state"] != "ready" or result["truncated"]:
                    raise RuntimeError(result)
                edges = []
                for row in result["affected"]:
                    if row["form"] != "python-import" or row.get("verification_state", "verified") != "verified":
                        raise RuntimeError(row)
                    edges.append([row["distance"], row.get("via", SEED), row["path"], row["line"]])
                return sorted(edges)
            data = await call("workspace_workflow", path=SEED if task == "path" else "text.py")
            if data["primary"]["truncated"]:
                raise RuntimeError(data)
            paths = sorted(row["path"] for row in data["primary"]["locations"])
            return paths if task == "names" else paths[0]

        args = await call("find_references", target=".:" + SEED, format="brief", limit=256)
        route = args["records"][0]["routes"][0]
        hit = next(r for r in route["references"] if r["path"] == VIA and r["line"] == 8)
        receipt = dict(target=route["target"], generation=route["generation_id"], item=hit["item"])
        for task in ("path", "names", "impact", "line"):
            expected = narrow(db, task)
            if not expected or (task == "impact" and len(expected) != 4) or (task == "names" and len(expected) != 2):
                raise RuntimeError((task, expected))
            times = {k: [] for k in ("traditional", "sqlite", "wsidx")}
            if task == "impact":
                times["prefilter"] = []
            order = list(times)
            for i in range(10):
                for method in order:
                    start = perf_counter()
                    if method == "wsidx":
                        value = await indexed(task)
                    elif method == "sqlite":
                        value = narrow(db, task)
                    else:
                        value = traditional(root, task, prefilter=method == "prefilter")
                    ms = (perf_counter() - start) * 1000
                    if value != expected:
                        raise RuntimeError((task, method, expected, value))
                    if i:
                        times[method].append(round(ms, 4))
                order = order[1:] + order[:1]
            report[task] = {"facts": expected, "ms": times, "median_ms": {
                k: statistics.median(v) for k, v in times.items()}}
            print(task, report[task]["median_ms"], file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("django", type=Path, help="trusted local Git clone containing Django 6.0.4")
    parser.add_argument("--scratch", type=Path, help="parent directory for temporary files")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=args.scratch) as temp:
        base = Path(temp).resolve()
        root = base / "repo"
        run(base, "git", "clone", "--quiet", "--shared", "--no-checkout", str(args.django.resolve()), str(root))
        run(root, "git", "-c", "core.autocrlf=false", "checkout", "--quiet", "--detach", REV)
        if run(root, "git", "rev-parse", "HEAD").strip() != REV:
            raise RuntimeError("Wrong fixture revision")
        report = {"django": REV, "python": platform.python_version(), "rg": run(root, "rg", "--version").splitlines()[0]}
        start = perf_counter()
        with closing(sqlite3.connect(base / "narrow.db")) as db:
            sql = build_sql(root, db)
            sql["build_s"] = round(perf_counter() - start, 3)
            sql["bytes"] = (base / "narrow.db").stat().st_size
            report["sqlite"] = sql
            print("SQLite", sql["build_s"], file=sys.stderr, flush=True)
            start = perf_counter()
            raw = run(root, sys.executable, "-B", str(APP / "wsidx.py"), "--root", str(root), "project",
                      "enable", "--storage", "sqlite", "--io-workers", "1", "--io-batch-files", "64")
            elapsed = perf_counter() - start
            state = json.loads(raw.splitlines()[0])
            database, = (root / ".wsidx").glob("index-*.sqlite3")
            coverage = state["coverage"]
            report["wsidx"] = {"build_s": round(elapsed, 3), "bytes": database.stat().st_size,
                               "files": state["files"], "cache": "off", "baseline": state["baseline_integrity"],
                               "read_errors": coverage["content_scan_errors"]["count"],
                               "sample_paths": sorted({r["path"] for r in coverage["content_scan_errors"]["samples"]})}
            print("wsidx", report["wsidx"], file=sys.stderr, flush=True)
            asyncio.run(measure(root, db, report))
            marker = root / "tests/file_storage/test_wsidx_probe.py"
            with marker.open("x", encoding="utf8") as f:
                f.write("from django.utils.text import get_valid_filename\n")
            path = marker.relative_to(root).as_posix()
            start = perf_counter()
            raw = run(root, sys.executable, "-B", str(APP / "wsidx.py"), "--root", str(root),
                      "project", "update", path)
            elapsed = perf_counter() - start
            update = json.loads(raw.splitlines()[0])
            if update["state"] != "updated":
                raise RuntimeError(update["state"])
            audit = update["audit"]
            report["one_addition"] = {"update_s": round(elapsed, 3), "added": path,
                                      "source_reads": [r["path"] for r in audit["source_reads"]]}
            raw = run(root, sys.executable, "-B", str(APP / "wsidx.py"), "--root", str(root),
                      "panel", "ask", "refs", SEED, "--brief", "--limit", "512")
            refs = json.loads(raw.splitlines()[0])["routes"][0]["references"]
            if not any(r["path"] == path and r["line"] == 1 for r in refs):
                raise RuntimeError("Missing new reference")
            report["coverage_after_addition"] = inspect_coverage(database)
            if sum(report["coverage_after_addition"]["phases"].values()) != report["wsidx"]["read_errors"]:
                raise RuntimeError("Read error counts changed")
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
