"""Stable protocol, storage, and persisted-value contracts for WSIDX.

Keep command parsing, terminal output, file reading, and implementation tuning
outside this module. This module intentionally has no dependencies.
"""

SCHEMA = "wsidx.v1"
REFERENCE_REVISION = 11
PYTHON_IMPORT_REVISION = 11
SUBMODULE_CANDIDATE = "python-submodule-candidate"

# On-disk index layout and generation publication contract.
INDEX_DIRNAME = ".wsidx"
TUNE_SCRATCH_PREFIX = ".tune-"
GENERATION_DIRNAME = "generations"
CURRENT_GENERATION_FILE = "CURRENT.json"
CURRENT_POINTER_SCHEMA = "wsidx.current.v1"
SQLITE_POINTER_SCHEMA = "wsidx.current.sqlite.v1"
STALE_PROBE_N = 50
IGNORE_FILE = ".wsidxignore"
REGISTRY_FILE = "registry.json"
CROSS_SPACE_FILE = "cross_space.jsonl"
CANDIDATES_FILE = "candidates.jsonl"
EDGE_FILE = "edges.jsonl"
OFFSET_FILE = "edges.idx.json"
OFFSET_SCHEMA = "wsidx.edgeindex.v1"
GENERATED_ARTIFACTS = (
    "manifest.jsonl",
    EDGE_FILE,
    OFFSET_FILE,
    "external.jsonl",
    "meta.json",
)


class IndexBusyError(OSError):
    """An index transaction timed out behind another reader or writer."""

# SCHEMA versions the protocol; ARTIFACT_VERSION versions persisted artifact shape.
ARTIFACT_VERSION = 3
# This is the required edge shape; optional heuristic-only fields stay optional.
EDGE_REQUIRED_FIELDS = (
    "from", "to", "form", "token", "token_literal", "token_offset",
    "snippet", "line", "count", "ambiguous",
    "evidence_class", "edge_type",
)

# Persisted edge and node vocabulary. Their values are emitted to JSONL/schema.
# Keep semantic-only values declared so callers can distinguish unsupported from absent.
EVIDENCE_CLASSES = (
    "A-import", "B-backtick", "B-quote", "B-path", "B-guide", "B-assign", "C-bare",
)
EDGE_TYPES = ("reference", "dependency", "constraint", "validation", "history", "candidate")
EDGE_TYPE_NEEDS_SEMANTICS = ("constraint", "validation")
EDGE_TYPE_NOT_IN_MAIN_GRAPH = ("history", "candidate")

NODE_TYPES = ("file", "doc", "script", "test", "schema", "config", "fixture", "artifact")
NODE_TYPES_NEEDS_SEMANTICS = ("concept", "decision", "constraint")
NODE_SEMANTIC_TYPES = NODE_TYPES_NEEDS_SEMANTICS
NODE_TYPE_DOMAIN = NODE_TYPES + NODE_TYPES_NEEDS_SEMANTICS
NODE_CHANNEL_FILES = {
    "candidate": "node_candidates.jsonl",
    "confirmed": "node_confirmed.jsonl",
}

__all__ = (
    "SCHEMA",
    "INDEX_DIRNAME",
    "GENERATION_DIRNAME",
    "CURRENT_GENERATION_FILE",
    "CURRENT_POINTER_SCHEMA",
    "SQLITE_POINTER_SCHEMA",
    "STALE_PROBE_N",
    "IndexBusyError",
    "IGNORE_FILE",
    "REGISTRY_FILE",
    "CROSS_SPACE_FILE",
    "CANDIDATES_FILE",
    "EDGE_FILE",
    "OFFSET_FILE",
    "OFFSET_SCHEMA",
    "GENERATED_ARTIFACTS",
    "ARTIFACT_VERSION",
    "EDGE_REQUIRED_FIELDS",
    "EVIDENCE_CLASSES",
    "EDGE_TYPES",
    "EDGE_TYPE_NEEDS_SEMANTICS",
    "EDGE_TYPE_NOT_IN_MAIN_GRAPH",
    "NODE_TYPES",
    "NODE_TYPES_NEEDS_SEMANTICS",
    "NODE_SEMANTIC_TYPES",
    "NODE_TYPE_DOMAIN",
    "NODE_CHANNEL_FILES",
)
