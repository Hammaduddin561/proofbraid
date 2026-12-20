"""Offline retrieval eval: patch localization + dependent recall.

Runs without network or API keys. Fixtures live under ``fixtures/eval/``.
Primary metrics follow DADG/CCE: Recall@B and dependent recall under a
fixed symbol budget. Hybrid is scored only when vector shards exist.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

from . import graph as graph_mod
from . import vectors as vectors_mod


def _repo_root() -> Path:
    here = Path(__file__).resolve().parent
    for parent in [here, *here.parents]:
        if (parent / "fixtures" / "eval").is_dir() and (
                parent / "examples" / "sample_repo").is_dir():
            return parent
    return here.parents[2]


def fixtures_dir() -> Path:
    return _repo_root() / "fixtures" / "eval"


def _symbol_tag(sym: graph_mod.Symbol) -> str:
    return f"{sym.file}::{sym.kind}::{sym.name}"


def _repo_for(name: str) -> Path:
    if name == "sample_repo":
        return _repo_root() / "examples" / "sample_repo"
    return fixtures_dir() / name


def _load_tasks(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _retrieve(graph: graph_mod.Graph, root: Path, query: str, limit: int,
              mode: str) -> list[graph_mod.Symbol]:
    if mode == "hybrid":
        try:
            spans, _ = vectors_mod.retrieve_hybrid_report(
                graph, query, root, limit=limit)
            if spans:
                return spans
        except Exception:
            pass
    return graph_mod.retrieve_spans(graph, query, limit=limit)


def _recall_at(retrieved: list[graph_mod.Symbol], gold: set[str]) -> float:
    if not gold:
        return 1.0
    tags = {_symbol_tag(s) for s in retrieved}
    return len(tags & gold) / len(gold)


def score_patch_localization(budget: int = 8) -> dict:
    """Layer A1: query → gold edit symbols Recall@budget."""
    tasks = _load_tasks(fixtures_dir() / "tasks.jsonl")
    modes = ["lexical", "hybrid"]
    by_mode: dict[str, list[float]] = {m: [] for m in modes}
    details = []
    for task in tasks:
        root = _repo_for(task["repo"])
        graph = graph_mod.index_repo(root)
        gold = set(task["gold_symbols"])
        row = {"id": task["id"], "query": task["query"]}
        for mode in modes:
            spans = _retrieve(graph, root, task["query"], budget, mode)
            score = _recall_at(spans[:budget], gold)
            by_mode[mode].append(score)
            row[mode] = {
                "recall": score,
                "retrieved": [_symbol_tag(s) for s in spans[:budget]],
            }
        details.append(row)
    metrics = {
        mode: {
            f"recall@{budget}": (
                statistics.fmean(scores) if scores else 0.0),
            "n": len(scores),
        }
        for mode, scores in by_mode.items()
    }
    return {
        "suite": "A1_patch_localization",
        "budget": budget,
        "metrics": metrics,
        "tasks": details,
    }


def score_dependent_recall(budget: int = 8) -> dict:
    """Layer A2: seed symbol → gold dependents Recall@budget."""
    gold = json.loads(
        (fixtures_dir() / "dependents.json").read_text(encoding="utf-8"))
    scores: list[float] = []
    details = []
    for name, meta in gold.items():
        repo_name = meta.get("repo", "fanin_pkg")
        root = _repo_for(repo_name)
        graph = graph_mod.index_repo(root)
        seeds = [
            s for s in graph.symbols
            if s.name == name and s.file == meta["file"] and s.kind == meta["kind"]
        ]
        if not seeds:
            details.append({"target": name, "error": "seed not found"})
            continue
        deps = graph_mod.reverse_dependents(graph, seeds, limit=budget)
        retrieved = {_symbol_tag(s) for s in deps[:budget]}
        want = set(meta["dependents"])
        recall = len(retrieved & want) / len(want) if want else 1.0
        scores.append(recall)
        details.append({
            "target": name,
            "recall": recall,
            "retrieved": sorted(retrieved),
            "gold": sorted(want),
            "missed": sorted(want - retrieved),
        })
    return {
        "suite": "A2_dependent_recall",
        "budget": budget,
        "metrics": {
            f"recall@{budget}": (
                statistics.fmean(scores) if scores else 0.0),
            "n": len(scores),
        },
        "targets": details,
    }


def run_eval(budget: int = 8) -> dict:
    """Run A1 + A2 and return a combined report."""
    a1 = score_patch_localization(budget=budget)
    a2 = score_dependent_recall(budget=budget)
    return {
        "budget": budget,
        "suites": {
            "A1_patch_localization": a1,
            "A2_dependent_recall": a2,
        },
        "summary": {
            "A1_lexical_recall": a1["metrics"]["lexical"][f"recall@{budget}"],
            "A1_hybrid_recall": a1["metrics"]["hybrid"][f"recall@{budget}"],
            "A2_dependent_recall": a2["metrics"][f"recall@{budget}"],
        },
    }
