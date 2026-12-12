"""Prepare a local update and record its source observations and index changes."""

from bisect import bisect_left
from collections import deque
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import stat

from wsidx_core.build_pipeline import BuildInputs, analysis_profile, build_index
from wsidx_core.content_profile import BINARY_EXT
from wsidx_core.contracts import CURRENT_GENERATION_FILE, GENERATED_ARTIFACTS, INDEX_DIRNAME, IndexBusyError
from wsidx_core.freshness import project_baseline_usable
from wsidx_core.generation_store import (
    current_index_dir, generation_id_at, index_read_scope, is_sqlite_index, load_prev_relations, read_dependencies, read_manifest,
    read_metadata,
)
from wsidx_core.graph import name_maps_of
from wsidx_core.panels import relative_path, within
from wsidx_core.project_sources import ProjectSources, ReconcileRequired, SourceChanging
from wsidx_core.python_impact import assessments, observe
from wsidx_core.sqlite_facts import EncodedFacts, FactRows, ROWS_DIGEST
from wsidx_core.text_reader import decode_text
from wsidx_core.workspace_scan import SKIP_DIRS, ignored, is_directory_link, walk


SIDECAR = "project-dependencies.json"
SCHEMA = "wsidx.project-dependencies.v1"


class Lookup:
    def __init__(self, mapping, family, observed):
        self.mapping = mapping
        self.family = family
        self.observed = observed

    def get(self, key, default=None):
        self.observed.add((self.family, key))
        return self.mapping.get(key, default)

    def __contains__(self, key):
        self.observed.add((self.family, key))
        return key in self.mapping


def _changes(before, after):
    return {"added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "changed": sorted(key for key in before.keys() & after.keys() if before[key] != after[key])}


def _row_changes(old, new, identity):
    before = {tuple(row[key] for key in identity): row for row in old}
    after = {tuple(row[key] for key in identity): row for row in new}
    return _changes(before, after)


class ProjectTracking:
    def __init__(self, root, cap, previous=None, *, facts_cache=None, maintenance=None):
        self.previous = previous
        self.prepared = None
        self.snapshot = previous.get("snapshot") if previous else None
        self.relation_patch = None
        self.sources = ProjectSources(root, cap)
        self.observations = {}
        self.analyzed = set()
        self.audit = {}
        self.content_changed = set()
        self.facts_cache = facts_cache
        self.maintenance = maintenance
        facts = previous["facts"] if previous else {}
        self.looked_up = facts.get("lookups", {}).copy()
        self.initializers = facts.get("initializers", {}).copy()
        self.python = facts.get("python", {}).copy()

    def forget(self, relative):
        for rows in (self.looked_up, self.python):
            if relative in rows:
                del rows[relative]

    def lookups(self, relative, names, numbers, paths, check_initializer):
        observed = self.looked_up.setdefault(relative, set())

        def initializer(path):
            observed.add(("initializer", path))
            bindings = check_initializer(path)
            # Track the requested name as well as changes between passive/active/opaque.
            return Lookup(bindings, f"initializer:{path}", observed) if isinstance(bindings, list) else bindings

        return (Lookup(names, "filename", observed), Lookup(numbers, "knumber", observed),
                Lookup(paths, "path", observed), initializer)

    def observe_python(self, relative, text, imports, *, parsed):
        self.python[relative] = observe(text, relative, imports, parsed=parsed)

    def observation(self, relative, record, purpose):
        if relative not in self.observations:
            self.observations[relative] = self.sources.verify(relative, record, purpose)
        return self.observations[relative]

    def initializer(self, relative, analyzer, record):
        if relative not in self.initializers:
            if self.previous is None:
                from wsidx_core.text_reader import read_text

                text = read_text(self.sources.root / relative, self.sources.cap, size=record["size"])
            else:
                raw = self.observation(relative, record, "package-initializer").raw
                text = decode_text(raw)
            self.initializers[relative] = analyzer.initializer_bindings(text)
        return self.initializers[relative]

    def read(self, relative, absolute, record, modules):
        self.analyzed.add(relative)
        self.looked_up.setdefault(relative, set())
        if self.previous is None:
            return modules.read(absolute, self.sources.cap, size=record["size"])
        observed = self.observation(relative, record, "reference-recheck")
        return modules.from_bytes(record["ext"], observed.raw, self.sources.cap)

    def plan_sqlite_relations(self, edges, anchors, files, unchanged):
        from wsidx_core.project_graph import plan_relations

        self.relation_patch = plan_relations(
            self.snapshot, edges, anchors, (files.keys() - unchanged) | self.content_changed,
            self.content_changed, self.previous["manifest"], files)
        return self.relation_patch

    def sqlite_delta(self):
        if self.previous is None:
            return None
        if self.snapshot is None:
            raise ReconcileRequired("准备批次期间索引已切换为 SQLite，请重新核验")
        return self.snapshot.write_delta(
            self.previous["encoded_facts"] or self.previous["facts"],
            files=self.audit["manifest"], edges=self.audit["edges"], anchors=self.audit["anchors"])

    def complete(self, root, scan, files, edges, anchors, meta, *, canonical=False):
        coverage = meta["coverage"]
        if self.previous is not None:
            with index_read_scope():
                current = generation_id_at(current_index_dir(root))
            if current != self.previous["id"]:
                raise ReconcileRequired("构建期间索引基线已切换，请重新核验")
            if not project_baseline_usable(meta):
                raise ReconcileRequired("本批无法完整核验，已保留已发布代际")
            coverage.update(observation="reported-paths", exclusions_at_baseline=True)
            previous = self.previous
            if self.relation_patch is not None:
                patch = self.relation_patch
                old_edges, old_anchors = patch.old_edges, patch.old_anchors
                impact_edges = patch.impact_edges
                self.audit["relation_work"] = patch.work
            else:
                old_edges = list(chain.from_iterable(previous["edges"].values()))
                old_anchors = chain.from_iterable(previous["anchors"].values())
                impact_edges = old_edges, edges
            self.audit.update(
                source_reads=self.sources.opened,
                checked_paths=sorted(self.sources.checked),
                analyzed_sources=sorted(self.analyzed),
                source_bytes_read=sum(entry["bytes"] for entry in self.sources.opened),
                manifest=_changes(previous["manifest"], files),
                edges=_row_changes(old_edges, edges, ("from", "to", "form")),
                anchors=_row_changes(old_anchors, anchors, ("from", "form", "token")),
                impact=assessments(self.content_changed, previous["facts"]["python"], self.python, *impact_edges),
            )
        facts = {"schema": SCHEMA, "generation": meta["generation"],
                 "scan": {key: value for key, value in scan.items() if key != "files"},
                 "lookups": self.looked_up,
                 "initializers": self.initializers, "python": self.python}
        if canonical and self.facts_cache is None and (self.previous is None or self.previous.get("encoded_facts")):
            encoded = EncodedFacts.from_facts(facts)
            meta["project_dependencies_sha256"], meta[ROWS_DIGEST] = encoded.digests()
            return SIDECAR, encoded
        facts["lookups"] = {key: [list(pair) for pair in sorted(values)] if isinstance(values, set) else values
                            for key, values in self.looked_up.items()}
        data = (json.dumps(facts, ensure_ascii=False, separators=(",", ":"), sort_keys=canonical) + "\n").encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        meta["project_dependencies_sha256"] = digest
        if self.facts_cache is not None:
            self.facts_cache.remember(digest, facts, len(data))
        return SIDECAR, facts if canonical else data

    def published(self, directory, mirror_errors):
        directory = Path(directory)
        self.audit["generation_id"] = directory.name
        if self.previous is None:
            return
        base = directory.parent.parent
        errors = {row["artifact"] for row in mirror_errors}
        written = [directory / name for name in (*GENERATED_ARTIFACTS, SIDECAR)]
        written.extend(base / name for name in (CURRENT_GENERATION_FILE, *GENERATED_ARTIFACTS)
                       if name not in errors)
        self.audit["written"] = [{"path": (Path(INDEX_DIRNAME) / path.relative_to(base)).as_posix(),
                                  "bytes": path.stat().st_size} for path in written]
        self.audit["mirror_errors"] = mirror_errors

    def published_sqlite(self, database, revision, changes):
        self.audit.update(storage="sqlite", generation_id=revision,
                          database={"path": f"{INDEX_DIRNAME}/{database.name}", "bytes": database.stat().st_size},
                          storage_writes=changes)


def _saved_project(root, profile, patterns, facts_cache=None, *, maintenance=None):
    try:
        index = current_index_dir(root)
        revision = generation_id_at(index)
        meta = read_metadata(index, required=True)
        snapshot = index if is_sqlite_index(index) else None
        encoded = None
        reuse = (maintenance.verified(revision, snapshot.data_version)
                 if maintenance is not None and snapshot is not None else None)
        if reuse is not None:
            encoded, manifest = reuse
            facts = encoded.views()
        elif snapshot is not None and facts_cache is None and ROWS_DIGEST in meta:
            encoded = snapshot.encoded_dependency_facts()
            digest, framed = encoded.digests()
            if framed != meta[ROWS_DIGEST]:
                raise ReconcileRequired("SQLite 维护记录的行边界或内容与当前代际不一致")
            facts = encoded.views()
        elif snapshot is not None and facts_cache is None:
            facts = snapshot.dependency_facts()
            data = snapshot.pack_dependencies(facts)
            digest = hashlib.sha256(data).hexdigest()
        else:
            data = read_dependencies(index, SIDECAR)
            facts = None
            digest = hashlib.sha256(data).hexdigest()
        if reuse is None and digest != meta["project_dependencies_sha256"]:
            raise ReconcileRequired("维护关系记录与当前代际不一致")
        if facts is None:
            facts = json.loads(data) if facts_cache is None else facts_cache.decode(digest, data)
        if (revision is None or facts["schema"] != SCHEMA or facts["generation"] != meta["generation"]
                or meta["analysis_profile"] != profile or facts["scan"]["ignore_patterns"] != patterns):
            raise ReconcileRequired("索引代际、分析配置或项目范围有变化，需要重新建立维护基线")
        if not project_baseline_usable(meta):
            raise ReconcileRequired("当前基线的覆盖证据不足，需要重新核验范围")
        relations = {}, {}
        if reuse is None:
            manifest = {row["path"]: row for row in read_manifest(index)}
            if snapshot is not None:
                edge_count, anchor_count = snapshot.relation_totals()
            else:
                relations = load_prev_relations(index)
                edge_count, anchor_count = (sum(map(len, family.values())) for family in relations or ({}, {}))
            if (relations is None or len(manifest) != meta["files"]
                    or edge_count != meta["edges"] or anchor_count != meta["external_anchors"]):
                raise ReconcileRequired("上一代索引产物不完整")
            if maintenance is not None and snapshot is not None and encoded is not None:
                maintenance.remember(revision, snapshot.data_version, encoded, manifest)
        return {"id": revision, "meta": meta, "facts": facts,
                "manifest": manifest, "edges": relations[0], "anchors": relations[1],
                "snapshot": snapshot, "encoded_facts": encoded, "reused": reuse is not None}
    except IndexBusyError:
        raise
    except (OSError, TypeError, ValueError, KeyError, RecursionError) as exc:
        if isinstance(exc, ReconcileRequired):
            raise
        raise ReconcileRequired("当前代际缺少可用的项目维护基线") from exc


def in_scope(relative, patterns, boundaries):
    if any(within(relative, boundary) for boundary in boundaries):
        return False
    parents = relative.split("/")[:-1]
    return not (any(part in SKIP_DIRS for part in parents)
                or any(ignored("/".join(parents[:index]) + "/", patterns)
                       for index in range(1, len(parents) + 1))
                or ignored(relative, patterns))


def _path_key(path):
    return os.path.normcase(path).replace("\\", "/")


def _path_order(path):
    key = _path_key(path)
    return tuple(key.split("/")[:-1]), key


def _directory_paths(root, relative, target, patterns, boundaries):
    diagnostics = {}
    files, _, _, _, _ = walk(root, patterns, diagnostics=diagnostics, panel_boundaries=boundaries, start=target)
    if not target.is_dir() or is_directory_link(target):
        raise SourceChanging(f"枚举时目录已移走或替换：{relative}")
    if any(diagnostics[name] for name in ("enumeration_errors", "excluded_count_errors", "link_exclusions")):
        raise ReconcileRequired(f"目录无法完整核验：{relative}")
    return [path for path, _ in files]


def _observe_reported(tracking, paths, rows, patterns, boundaries):
    known = {_path_key(path): path for path in rows}
    if len(known) != len(rows):
        raise ReconcileRequired("文件名大小写无法按当前卷规则唯一匹配")
    checked = set()
    structural = set()
    directory_scans = []
    pending = deque(paths)
    ordered_paths = None

    def previous_children(comparison):
        nonlocal ordered_paths
        if ordered_paths is None:
            ordered_paths = sorted(known)
        prefix = comparison + "/"
        for position in range(bisect_left(ordered_paths, prefix), len(ordered_paths)):
            key = ordered_paths[position]
            if not key.startswith(prefix):
                break
            yield known[key]

    while pending:
        path = pending.popleft()
        if _path_key(path) in checked or not in_scope(path, patterns, boundaries):
            continue
        canonical, target, info = tracking.sources.locate(path, allow_directory=True)
        comparison = _path_key(canonical)
        if comparison in checked:
            continue
        checked.add(comparison)
        old_path = known.get(comparison)
        before = rows.get(old_path)
        directory = target is not None and stat.S_ISDIR(info.st_mode)
        if before is None or directory:
            pending.extend(previous_children(comparison))
        if target is None or directory:
            if before is not None:
                rows.pop(old_path)
                structural.add(old_path)
                tracking.content_changed.add(old_path)
            if directory and in_scope(canonical + "/", patterns, boundaries):
                pending.extend(_directory_paths(tracking.sources.root, canonical, target, patterns, boundaries))
                directory_scans.append(canonical)
            continue
        observation = tracking.sources.observe(canonical, target, info, "reported-change")
        tracking.observations[canonical] = observation
        after = observation.record
        identical = (before is not None and old_path == canonical
                     and before.get("fingerprint") == after.get("fingerprint")
                     and before["size"] == after["size"] and before.get("sha1") == after.get("sha1"))
        if identical:
            rows[canonical] = before | {"mtime": after["mtime"], "mtime_ns": after["mtime_ns"]}
            continue
        if old_path != canonical:
            if old_path is not None:
                rows.pop(old_path)
                structural.add(old_path)
                tracking.content_changed.add(old_path)
            structural.add(canonical)
        rows[canonical] = after
        tracking.content_changed.add(canonical)
    return structural, directory_scans


def _affected_sources(tracking, rows, structural, modules):
    keys = {("path", path) for path in structural}
    if structural:
        old = tracking.previous["manifest"]
        moved = ({"path": path} for path in structural if (path in old) != (path in rows))
        for family, changed in zip(("filename", "knumber"), name_maps_of(moved)):
            keys.update((family, key) for key in changed)
    python = modules.enabled.get("python-imports")
    for path in tracking.content_changed:
        if python and path.rsplit("/", 1)[-1] == "__init__.py":
            before = tracking.initializers.pop(path, False)
            item = tracking.observations.get(path)
            after = False
            if item and item.raw is not None and item.record["size"] <= tracking.sources.cap:
                after = python.initializer_bindings(decode_text(item.raw))
            if path in rows:
                tracking.initializers[path] = after
            if isinstance(before, list) and isinstance(after, list):
                keys.update((f"initializer:{path}", name) for name in set(before) ^ set(after))
            elif before != after:
                keys.add(("initializer", path))
    affected = {}
    if keys:
        lookups = tracking.looked_up
        candidates = lookups.relevant_lookups(keys) if isinstance(lookups, FactRows) else lookups.items()
        for source, probes in candidates:
            hits = keys.intersection(map(tuple, probes))
            if hits and source in rows and source not in tracking.content_changed:
                affected[source] = sorted(hits)
    return affected


def rebuild_project(root, cap_mb, modules, boundaries, execution, *, facts_cache=None, storage=None, maintenance=None):
    tracking = ProjectTracking(root, int(cap_mb * 1024 * 1024), facts_cache=facts_cache, maintenance=maintenance)
    result = build_index(root, content_cap_mb=cap_mb, modules=modules, boundaries=boundaries,
                         panel_anchors=True, execution=execution, tracking=tracking,
                         storage=storage, recover_storage=storage == "sqlite")
    return result.meta, tracking.audit


def update_project(root, paths, cap_mb, modules, boundaries, patterns, execution, *, facts_cache=None, maintenance=None):
    paths = sorted({relative_path(path) for path in paths})
    with index_read_scope(maintenance=maintenance):
        saved_args = (root, analysis_profile(cap_mb, modules, boundaries, True, root=root), patterns)
        previous = _saved_project(*saved_args, facts_cache, maintenance=maintenance)
        cap = int(cap_mb * 1024 * 1024)
        tracking = ProjectTracking(root, cap, previous, facts_cache=facts_cache, maintenance=maintenance)
        rows = dict(previous["manifest"])
        structural, directory_scans = _observe_reported(tracking, paths, rows, patterns, boundaries)
        tracking.audit = {"reported_paths": paths, "coverage": "reported-paths",
                          "generation_before": previous["id"]}
        if tracking.snapshot is not None:
            tracking.audit["baseline_verification"] = "continued-commit" if previous["reused"] else "full"
            if maintenance is not None:
                tracking.audit["baseline_retained_bytes"] = maintenance.retained_bytes
        if directory_scans:
            tracking.audit["directory_scans"] = sorted(directory_scans)
        if rows == previous["manifest"]:
            tracking.audit.update(source_reads=tracking.sources.opened, checked_paths=sorted(tracking.sources.checked),
                                  source_bytes_read=sum(item["bytes"] for item in tracking.sources.opened),
                                  analyzed_sources=[], written=[], impact=[], generation_id=previous["id"])
            return None, tracking.audit

        name_map, k_map = name_maps_of(rows.values())
        affected = _affected_sources(tracking, rows, structural, modules)
        for path in tracking.content_changed | affected.keys():
            tracking.forget(path)
        for path in affected:
            rows[path] = rows[path].copy()
        analyze = tracking.content_changed | affected.keys()
        tracking.audit["resolve_again"] = affected
        ordered = sorted(rows, key=_path_order)
        manifest = [rows[path] for path in ordered]
        built = {"manifest": manifest, "unchanged": rows.keys() - analyze,
                 "content_cap_hit": [row["path"] for row in manifest if row["size"] > cap and row["ext"] not in BINARY_EXT],
                 "file_stat_errors": [], "fingerprint_errors": []}
        tracking.prepared = BuildInputs(built=built, name_map=name_map, k_map=k_map,
                                        previous_relations=(previous["edges"], previous["anchors"]),
                                        previous_meta=previous["meta"], reason="project reported paths")
        sources = ordered if tracking.snapshot is None else (path for path in ordered if path in analyze)
        scan = {**previous["facts"]["scan"], "files": [(path, str(root / path)) for path in sources]}
        result = build_index(root, content_cap_mb=cap_mb, modules=modules, boundaries=boundaries,
                             incremental=True, workspace_scan=scan, panel_anchors=True,
                             execution=execution, tracking=tracking)
        return result.meta, tracking.audit
