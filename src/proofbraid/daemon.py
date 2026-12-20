"""Background daemon: re-index the repo when Python files change.

Polling (portable, no platform watcher dependency). On every pass it
compares content hashes with the saved graph and looks for new Python
files. If anything changed, it surgically re-indexes only the dirty
files, rebuilds vector shards for those paths, and prints what moved.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from . import graph as graph_mod
from . import vectors as vectors_mod


def _publish(root: Path, dirty: list[str] | None = None):
    """Re-index (surgical when dirty is known) and rebuild vector shards."""
    existing = graph_mod.load_graph(root)
    if existing is None or dirty is None:
        graph = graph_mod.index_repo(root)
        graph_mod.save_graph(graph)
        try:
            vectors_mod.build_vectors(graph)
        except Exception as exc:
            print(f"vectors skipped: {exc}", file=sys.stderr)
        return graph
    graph, changed = graph_mod.reindex_dirty(existing, root, dirty)
    graph_mod.save_graph(graph)
    try:
        vectors_mod.build_vectors(graph, dirty=changed)
    except Exception as exc:
        print(f"vectors skipped: {exc}", file=sys.stderr)
    return graph


def watch(root: Path, interval: float = 2.0, once: bool = False) -> None:
    root = root.resolve()
    graph = graph_mod.load_graph(root)
    if graph is None:
        graph = _publish(root)
    print(f"proofbraid daemon watching {root} (interval {interval}s, Ctrl-C to stop)")
    try:
        while True:
            stale = graph_mod.stale_files(graph, root)
            if stale:
                print(f"change detected: {', '.join(stale)} — surgical re-index")
                graph = _publish(root, dirty=stale)
                print(f"graph now covers {len(graph.files)} files, "
                      f"{len(graph.symbols)} symbols "
                      f"(updated {len(stale)} path(s))")
            if once:
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nproofbraid daemon stopped")
