# -*- coding: utf-8 -*-
"""wsidx entry point. The implementation lives in wsidx_core."""
import os
import sys

sys.dont_write_bytecode = True
_streams = [sys.stdout, sys.stderr]
if sys.stdin is not None and not sys.stdin.isatty() and not os.environ.get("PYTHONIOENCODING"):
    _streams.append(sys.stdin)
for _s in _streams:
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_WSIDX_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
if _WSIDX_MODULE_DIR not in sys.path:
    sys.path.insert(0, _WSIDX_MODULE_DIR)

from wsidx_core.cli import main

if __name__ == "__main__":
    sys.exit(main())
else:
    import io

    from wsidx_core.contracts import CURRENT_GENERATION_FILE, GENERATED_ARTIFACTS, INDEX_DIRNAME
    from wsidx_core.freshness import staleness_probe
    from wsidx_core.store import index_dir, load_index
    from wsidx_core.workspace_scan import SKIP_DIRS, ignored, load_ignore
    from wsidx_core.content_profile import kind_of
