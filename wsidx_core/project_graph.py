"""Close a SQLite relation update over the source groups whose evidence can change."""

from collections import Counter, defaultdict
from dataclasses import dataclass

from wsidx_core.graph import relation_counts, score_relations, winning_degree


def edge_order(row):
    return row["to"], row["from"], row["form"]


@dataclass
class RelationPatch:
    old_edges: list
    old_anchors: list
    edges: list
    anchors: list
    impact_edges: tuple
    counts: dict
    work: dict


def _update_counts(meta, old, new):
    before = relation_counts(old)
    after = relation_counts(new)
    result = {}
    for key, counts in after.items():
        if isinstance(counts, int):
            result[key] = meta[key] - before[key] + counts
            continue
        totals = Counter(meta[key])
        totals.subtract(before[key])
        totals.update(counts)
        if key in ("evidence_class_counts", "edge_type_counts"):
            totals = +totals
        result[key] = dict(totals)
    return result


def _degree_changes(index, groups, preload, indegree):
    near_changed = {key for key, rows in groups.items() if any(row.nearest for row in rows)}
    winners = {row.group: row for row in index.group_decisions(groups.keys() - near_changed, winners_only=True)}
    preload([row.target for row in winners.values()]
            + [row.target for key in winners for row in groups[key]])
    changed = [(row, want) for key, winner in winners.items() for row in groups[key]
               if (want := indegree(row.target) == indegree(winner.target)) != row.hinted]

    signatures = defaultdict(list)
    for row in index.group_decisions(near_changed):
        signatures[row.group].append(row)
    preload(row.target for rows in signatures.values() for row in rows if row.nearest)
    best = {key: winning_degree([indegree(row.target) for row in rows if row.nearest])
            for key, rows in signatures.items()}
    preload(row.target for key, rows in signatures.items() if best[key] is not None for row in rows)
    for key, rows in signatures.items():
        degree = best[key]
        changed.extend((row, want) for row in rows
                       if (want := degree is not None and indegree(row.target) == degree) != row.hinted)
    return changed, len(winners) + sum(map(len, signatures.values()))


def plan_relations(index, edges, anchors, analyze, changed, previous_files, current_files):
    old_edges = list(index.outgoing(analyze))
    old_anchors = list(index.anchors(analyze))
    deltas = Counter(edge["to"] for edge in edges)
    deltas.subtract(edge["to"] for edge in old_edges)
    degree_changed = {target for target, difference in deltas.items() if difference}
    fingerprint_changed = {path for path in changed if previous_files.get(path, {}).get("fingerprint")
                           != current_files.get(path, {}).get("fingerprint")}
    dependencies = list(index.incoming_rank_dependencies(degree_changed, fingerprint_changed))
    full_groups = {row.group for row in dependencies if row.source not in analyze
                   and row.target in fingerprint_changed}
    degree_groups = defaultdict(list)
    for row in dependencies:
        if row.source not in analyze and row.group not in full_groups and row.target in degree_changed:
            degree_groups[row.group].append(row)
    counts_before = {}

    def preload(destinations):
        missing = set(destinations) - counts_before.keys()
        loaded = index.edge_counts(missing)
        counts_before.update((path, loaded.get(path, 0)) for path in missing)

    def indegree(target):
        if target not in counts_before:
            counts_before[target] = index.edge_count(target)
        return counts_before[target] + deltas[target]

    # A changed fingerprint at any distance can alter the resolution of the group.
    # A degree-only change can alter just some of the guess flags.
    complete = list(index.edge_groups(full_groups))
    old_edges.extend(complete)
    edges.extend(edge.copy() for edge in complete)
    fingerprints = {edge["to"]: current_files.get(edge["to"], {}).get("fingerprint") for edge in edges}
    score_relations(edges, fingerprints, indegree)
    scored = len(edges)
    hints, decision_rows = _degree_changes(index, degree_groups, preload, indegree)
    for row, want in hints:
        before = next(index.edges(row.target, source=row.source, form=row.form), None)
        if before is None:
            raise ValueError("索引缺少待调整提示的引用")
        old_edges.append(before)
        after = before.copy()
        if want:
            after.update(tie_break="indegree-prior", tie_break_is_guess=True)
        else:
            after.pop("tie_break", None)
            after.pop("tie_break_is_guess", None)
        edges.append(after)
    edges.sort(key=edge_order)
    anchors.sort(key=lambda row: (row["from"], row["form"], row["token"]))
    impact_before = [edge for target in sorted(changed) for edge in index.edges(target)]
    impact_after = [edge for edge in impact_before if edge["from"] not in analyze]
    impact_after.extend(edge for edge in edges if edge["from"] in analyze and edge["to"] in changed)
    impact_after.sort(key=edge_order)
    counts = _update_counts(index.meta, old_edges, edges)
    counts.update(edges=index.meta["edges"] - len(old_edges) + len(edges),
                  external_anchors=index.meta["external_anchors"] - len(old_anchors) + len(anchors))
    work = {"mode": "sqlite-scoped", "outgoing_rows_read": len(old_edges),
            "incoming_rows_read": len(impact_before), "rows_scored": scored,
            "additional_groups_rescored": len(full_groups), "degree_groups_checked": len(degree_groups),
            "decision_rows_read": len(dependencies) + decision_rows, "hint_rows_changed": len(hints)}
    return RelationPatch(old_edges, old_anchors, edges, anchors, (impact_before, impact_after), counts, work)
