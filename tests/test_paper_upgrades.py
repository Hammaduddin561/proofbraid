"""Tests for paper-research upgrades: ranking, retrieve, eviction log, prompt map."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import propose as propose_mod  # noqa: E402
from proofbraid import store  # noqa: E402
from proofbraid.__main__ import build_parser, main  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "examples" / "sample_repo"


class TestImportanceRank(unittest.TestCase):
    def test_task_mentioned_symbol_ranks_above_unrelated(self):
        graph = graph_mod.index_repo(SAMPLE)
        add = next(s for s in graph.symbols if s.name == "add")
        double = next(s for s in graph.symbols if s.name == "double")
        ranked = graph_mod.importance_rank(graph, [double, add], "fix add")
        self.assertEqual(ranked[0].name, "add")

    def test_retrieve_spans_includes_caller_of_add(self):
        graph = graph_mod.index_repo(SAMPLE)
        spans = graph_mod.retrieve_spans(graph, "fix the off-by-one in add()")
        names = {s.name for s in spans}
        self.assertIn("add", names)
        self.assertIn("double", names)


class TestSignatureMap(unittest.TestCase):
    def test_prompt_starts_with_repo_map_and_signatures(self):
        graph = graph_mod.index_repo(SAMPLE)
        spans = graph_mod.retrieve_spans(graph, "fix add")
        prompt = propose_mod.build_prompt("fix add", spans, SAMPLE)
        self.assertIn("REPO MAP (signatures, importance-ranked):", prompt)
        self.assertIn("def add(a, b):", prompt)
        body = "EDIT WINDOWS" if "EDIT WINDOWS" in prompt else "CURRENT FILES"
        self.assertIn(body, prompt)
        self.assertLess(prompt.index("REPO MAP"), prompt.index(body))


class TestRetrieveCommand(unittest.TestCase):
    def test_retrieve_for_task_reports_mode_and_seeds(self):
        graph, spans, report = propose_mod.retrieve_for_task(
            SAMPLE, "fix the off-by-one in add()")
        self.assertTrue(any(s.name == "add" for s in spans))
        self.assertIn(report["mode"], ("lexical", "hybrid"))
        self.assertGreaterEqual(report["seed_count"], 1)
        self.assertEqual(report["total"], len(spans))
        seed_names = {row["name"] for row in report["seeds"]}
        self.assertIn("add", seed_names)

    def test_cli_retrieve_prints_json(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["retrieve", str(SAMPLE), "fix add"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertIn("mode", payload)
        self.assertIn("seeds", payload)


class TestEvictionLog(unittest.TestCase):
    def test_evicted_hypothesis_is_listed_by_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = store.record_hypothesis(
                root, "old task", ["a.py"], {"a.py": "x"}, verified=True)
            second = store.record_hypothesis(
                root, "new task", ["a.py"], {"a.py": "y"}, verified=True)
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["evictions", str(root)])
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn(first.id, text)
            self.assertIn(second.id, text)
            self.assertIn("evicted by", text)

    def test_failed_hypothesis_does_not_write_eviction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store.record_hypothesis(
                root, "fail", ["a.py"], {"a.py": "x"}, verified=False,
                failures=["boom"])
            self.assertEqual(store.load_evictions(root), [])


class TestCliSurface(unittest.TestCase):
    def test_parser_exposes_retrieve_evictions_and_full(self):
        parser = build_parser()
        retrieve = parser.parse_args(["retrieve", "repo", "fix add"])
        self.assertEqual(retrieve.command, "retrieve")
        evictions = parser.parse_args(["evictions", "repo"])
        self.assertEqual(evictions.command, "evictions")
        propose = parser.parse_args(["propose", "repo", "task", "--full"])
        self.assertTrue(propose.full)


if __name__ == "__main__":
    unittest.main()
