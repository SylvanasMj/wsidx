"""Index view and loading: IndexView, load_index, and byte-offset edge lookup."""

import os
from contextlib import ExitStack, contextmanager

from wsidx_core.edge_access import EDGE_FILE, IncomingEdgeIndex, scan_edges
from wsidx_core.generation_store import current_index_dir, has_manifest, is_sqlite_index, read_manifest, read_metadata
from wsidx_core.report import note


class IndexView(dict):
    """A meta dict with explicit root/index_dir attributes (no hidden keys)."""

    def __init__(self, meta, manifest, edges, root, index_dir):
        super().__init__(meta)
        self.manifest = manifest
        self.edges = edges
        self.root = root
        self.index_dir = index_dir


def index_dir(args):
    return getattr(args, "_pinned_index", None) or current_index_dir(args.root)


def load_index(args, need_edges=True, index_path=None):
    # Resolve the active pointer once. All files loaded by this call belong to
    # this immutable directory, even if a concurrent build switches CURRENT.json.
    d = index_path or index_dir(args)
    if not has_manifest(d):
        note("★ 还没有索引。先跑：python wsidx.py build --root \"%s\"" % os.path.abspath(args.root))
        return None
    man = read_manifest(d)
    edges = list(scan_edges(d)) if need_edges else []
    meta = read_metadata(d)
    return man, edges, IndexView(meta, man, edges, os.path.abspath(args.root), d)


@contextmanager
def incoming_edge_reader(index_path, *, expected_rows=None):
    """Open the offset table once per pinned generation and report any fallback."""
    if is_sqlite_index(index_path):
        yield lambda target: (list(index_path.edges(target)), "sqlite")
        return
    lookup = None
    fallback = None
    with ExitStack() as stack:
        def read_target(target):
            nonlocal lookup, fallback
            if fallback is None:
                try:
                    if lookup is None:
                        edge_path = os.path.join(index_path, EDGE_FILE)
                        if not os.path.isfile(edge_path):
                            fallback = "no-edges"
                            return [], fallback
                        stream = stack.enter_context(open(edge_path, "rb"))
                        lookup = IncomingEdgeIndex(index_path, stream, expected_rows=expected_rows,
                                                   validate_ranges=True)
                    return lookup.for_target(target), "index"
                except FileNotFoundError:
                    fallback = "index-missing"
                except (OSError, ValueError, TypeError) as exc:
                    note("★ 边索引不可用（%s: %s）⇒ 回退全量加载" % (type(exc).__name__, exc))
                    fallback = "index-corrupt"
            if fallback == "no-edges":
                return [], fallback
            return [edge for edge in scan_edges(index_path) if edge.get("to") == target], fallback

        yield read_target


def load_edges_for_target(root, target, index_path=None):
    """Read one target, with the same diagnostic modes as a batch lookup."""
    path = index_path or current_index_dir(root)
    with incoming_edge_reader(path) as read_target:
        return read_target(target)
