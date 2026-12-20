"""Tests for v0.6.0 wave-2 upgrades."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import daemon as daemon_mod  # noqa: E402
from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import mcp_server  # noqa: E402
from proofbraid import propose as propose_mod  # noqa: E402
from proofbraid import sandbox as sandbox_mod  # noqa: E402
from proofbraid import vectors as vectors_mod  # noqa: E402
from proofbraid.__main__ import build_parser  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "examples" / "sample_repo"
BUG = "return a + b + 1  # BUG: off by one"


class TestSearchReplace(unittest.TestCase):
    def test_exact_unique_replace(self):
        original = (SAMPLE / "calc.py").read_text()
        updated = propose_mod.apply_search_replace(original, [{
            "old": f"    {BUG}\n",
            "new": "    return a + b\n",
        }])
        self.assertIn("return a + b\n", updated)
        self.assertNotIn(BUG, updated)

    def test_non_unique_rejected(self):
        with self.assertRaisesRegex(ValueError, "matches 2"):
            propose_mod.apply_search_replace("x=1\nx=1\n", [
                {"old": "x=1\n", "new": "x=2\n"}])

    def test_indent_tolerant_unique(self):
        original = "def f():\n    return 1\n"
        updated = propose_mod.apply_search_replace(original, [{
            "old": "return 1\n",
            "new": "return 2\n",
        }])
        self.assertIn("    return 2\n", updated)

    def test_propose_accepts_edits_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SAMPLE, repo,
                            ignore=shutil.ignore_patterns(".proofbraid"))
            original = (repo / "calc.py").read_text()
            proposal = {"files": [{"path": "calc.py", "edits": [{
                "old": f"    {BUG}\n",
                "new": "    return a + b\n",
            }]}]}
            with mock.patch.object(propose_mod.providers, "chat_json",
                                   return_value=proposal), \
                    mock.patch.object(propose_mod.aux_mod,
                                      "summarize_hypothesis", return_value=None):
                report = propose_mod.run_propose(
                    repo, "fix add", diff=True, provider="baseten")
            self.assertTrue(report["ok"], report)
            self.assertEqual((repo / "calc.py").read_text(), original)


class TestHierarchicalLocalization(unittest.TestCase):
    def test_build_prompt_has_files_skeleton_and_windows(self):
        graph = graph_mod.index_repo(SAMPLE)
        spans = graph_mod.retrieve_spans(graph, "fix the off by one in add()")
        prompt = propose_mod.build_prompt(
            "fix add", spans, SAMPLE, graph=graph, window_radius=10)
        self.assertIn("LOCALIZATION", prompt)
        self.assertIn("FILES:", prompt)
        self.assertIn("REPO MAP", prompt)
        # Sample files are tiny so windows collapse to full bodies; still
        # hierarchical framing is present.
        self.assertTrue(
            "EDIT WINDOWS" in prompt or "CURRENT FILES" in prompt)
        self.assertIn("add", prompt.lower())

    def test_span_window_includes_symbol(self):
        graph = graph_mod.index_repo(SAMPLE)
        add = next(s for s in graph.symbols if s.name == "add")
        start, end, text = graph_mod.span_window(SAMPLE, add, radius=2)
        self.assertLessEqual(start, add.line)
        self.assertGreaterEqual(end, add.line)
        self.assertIn("def add", text)

    def test_file_rank_prefers_calc(self):
        graph = graph_mod.index_repo(SAMPLE)
        ranked = graph_mod.file_rank(graph, "fix add in calc.py")
        self.assertTrue(ranked)
        self.assertEqual(ranked[0], "calc.py")


class TestSurgicalReindex(unittest.TestCase):
    def test_reindex_dirty_matches_full_for_one_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SAMPLE, repo,
                            ignore=shutil.ignore_patterns(".proofbraid"))
            full = graph_mod.index_repo(repo)
            graph_mod.save_graph(full)
            (repo / "calc.py").write_text(
                (repo / "calc.py").read_text().replace(BUG, "return a + b"),
                encoding="utf-8")
            surgical, changed = graph_mod.reindex_dirty(
                graph_mod.load_graph(repo), repo, ["calc.py"])
            again = graph_mod.index_repo(repo)
            self.assertEqual(changed, ["calc.py"])
            self.assertEqual(
                {(s.name, s.kind, s.file) for s in surgical.symbols},
                {(s.name, s.kind, s.file) for s in again.symbols})
            self.assertEqual(surgical.files["calc.py"], again.files["calc.py"])

    def test_daemon_publishes_surgically(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SAMPLE, repo,
                            ignore=shutil.ignore_patterns(".proofbraid"))
            graph = graph_mod.index_repo(repo)
            graph_mod.save_graph(graph)
            vectors_mod.build_vectors(graph)
            (repo / "calc.py").write_text(
                (repo / "calc.py").read_text() + "\n# touch\n", encoding="utf-8")
            with mock.patch.object(vectors_mod, "build_vectors") as build:
                daemon_mod._publish(repo, dirty=["calc.py"])
            self.assertTrue(build.called)
            self.assertEqual(build.call_args.kwargs.get("dirty"), ["calc.py"])


class TestBwrapSandbox(unittest.TestCase):
    def test_argv_contains_unshare_and_clearenv(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            argv = sandbox_mod.build_bwrap_command(
                repo, [sys.executable, "-c", "pass"])
        self.assertEqual(argv[0], "bwrap")
        self.assertIn("--unshare-all", argv)
        self.assertIn("--clearenv", argv)
        self.assertIn("--die-with-parent", argv)

    def test_missing_bwrap_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(sandbox_mod, "bwrap_available",
                                  return_value=False):
            with self.assertRaisesRegex(FileNotFoundError, "bwrap"):
                sandbox_mod.verify_in_sandbox(
                    Path(tmp), sandbox="bwrap", apply=True)

    def test_cli_accepts_bwrap(self):
        parser = build_parser()
        args = parser.parse_args(
            ["propose", str(SAMPLE), "fix", "--sandbox", "bwrap"])
        self.assertEqual(args.sandbox, "bwrap")


class TestVacuousAndMutant(unittest.TestCase):
    def test_count_tests_on_sample(self):
        self.assertGreater(propose_mod._count_collected_tests(SAMPLE), 0)

    def test_mutant_probe_reports_kills_on_fixed_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SAMPLE, repo,
                            ignore=shutil.ignore_patterns(".proofbraid"))
            # Fix the bug so the suite is green before probing.
            (repo / "calc.py").write_text(
                (repo / "calc.py").read_text().replace(BUG, "return a + b"),
                encoding="utf-8")
            graph = graph_mod.index_repo(repo)
            report = propose_mod._mutant_probe(
                repo, repo, ["calc.py"], graph, n=2,
                sandbox="local", apply=False)
            self.assertGreaterEqual(report["probed"], 1)
            self.assertGreaterEqual(report["killed"], 1)

    def test_vacuous_apply_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "mod.py").write_text("def f():\n    return 1\n",
                                         encoding="utf-8")
            graph = graph_mod.index_repo(repo)
            proposal = {"files": [{"path": "mod.py", "content":
                                   "def f():\n    return 2\n"}]}
            with mock.patch.object(propose_mod.providers, "chat_json",
                                   return_value=proposal), \
                    mock.patch.object(propose_mod.aux_mod,
                                      "summarize_hypothesis", return_value=None):
                report = propose_mod.run_propose(
                    repo, "change f", apply=True, diff=False,
                    provider="baseten", allow_empty_oracle=False)
            self.assertFalse(report["ok"])
            self.assertIn("vacuous", report.get("error", "").lower())


class TestSymbolScopedSA(unittest.TestCase):
    def test_diagnostics_attach_enclosing_symbol(self):
        graph = graph_mod.index_repo(SAMPLE)
        error = "calc.py:12: error: something wrong"
        text = graph_mod.symbol_scoped_diagnostics(graph, SAMPLE, error)
        self.assertIn("SYMBOL-SCOPED", text)
        self.assertIn("add", text)

    def test_retry_prompt_includes_scoped_block(self):
        graph = graph_mod.index_repo(SAMPLE)
        prompt = propose_mod.build_retry_prompt(
            "TASK", "calc.py:12: lint failed", True, graph, SAMPLE)
        self.assertIn("SYMBOL-SCOPED", prompt)


class TestMcpSplit(unittest.TestCase):
    def _rpc(self, *messages):
        import io
        lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
        out = io.StringIO()
        mcp_server.serve(io.StringIO("\n".join(lines) + "\n"), out)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_tools_include_apply_and_annotations(self):
        [resp] = self._rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in resp["result"]["tools"]}
        self.assertIn("propose_change", tools)
        self.assertIn("apply_verified_change", tools)
        self.assertTrue(tools["apply_verified_change"]["annotations"][
            "destructiveHint"])
        self.assertFalse(tools["propose_change"]["annotations"][
            "destructiveHint"])

    def test_missing_args_are_tool_errors(self):
        [resp] = self._rpc({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "verify_repo", "arguments": {}}})
        self.assertTrue(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertIn("repo_path", payload["error"])

    def test_propose_ignores_apply_flag(self):
        with mock.patch.object(propose_mod, "run_propose",
                               return_value={"ok": True, "hypothesis": "abc"}) as run:
            [resp] = self._rpc({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "propose_change", "arguments": {
                    "repo_path": str(SAMPLE), "task": "fix", "apply": True}}})
        self.assertEqual(run.call_args.kwargs["apply"], False)
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(payload.get("apply_ignored"))


if __name__ == "__main__":
    unittest.main()
