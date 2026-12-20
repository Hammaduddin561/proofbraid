"""Tests for v0.5.0 deep-research upgrades."""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import eval_retrieve as eval_mod  # noqa: E402
from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import propose as propose_mod  # noqa: E402
from proofbraid import verify as verify_mod  # noqa: E402
from proofbraid.__main__ import build_parser, main  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "examples" / "sample_repo"
FANIN = ROOT / "fixtures" / "eval" / "fanin_pkg"
BUG = "return a + b + 1  # BUG: off by one"


class TestContentAnchoredDiff(unittest.TestCase):
    def test_wrong_line_numbers_still_apply_when_content_unique(self):
        original = (SAMPLE / "calc.py").read_text()
        # Real bug line is ~12; claim @@ -99 so numbers are wrong.
        diff = (
            "--- a/calc.py\n+++ b/calc.py\n"
            "@@ -99 +99 @@\n"
            f"-    {BUG}\n"
            "+    return a + b\n"
        )
        updated = propose_mod.apply_unified_diff(original, diff)
        self.assertIn("return a + b\n", updated)
        self.assertNotIn(BUG, updated)

    def test_ambiguous_context_is_rejected(self):
        original = "x = 1\ny = 2\nx = 1\n"
        # Wrong @@ hint so content search runs; both x=1 lines match.
        diff = (
            "--- a/f.py\n+++ b/f.py\n"
            "@@ -99 +99 @@\n"
            "-x = 1\n"
            "+x = 9\n"
        )
        with self.assertRaisesRegex(ValueError, "multiple locations"):
            propose_mod.apply_unified_diff(original, diff)

    def test_exact_hint_still_preferred(self):
        original = "a\nb\nc\n"
        diff = "--- a/f.py\n+++ b/f.py\n@@ -2 +2 @@\n-b\n+B\n"
        self.assertEqual(
            propose_mod.apply_unified_diff(original, diff), "a\nB\nc\n")


class TestEnvScrub(unittest.TestCase):
    def test_scrubbed_env_drops_provider_keys(self):
        with mock.patch.dict(os.environ, {
            "MODEL_API_KEY": "secret-meta",
            "BASETEN_API_KEY": "secret-bt",
            "AWS_SECRET_ACCESS_KEY": "aws",
            "GITHUB_TOKEN": "gh",
            "PATH": "/usr/bin",
            "HOME": "/tmp/home",
            "LANG": "C",
        }, clear=False):
            env = verify_mod.scrubbed_env()
        self.assertEqual(env.get("PATH"), "/usr/bin")
        self.assertEqual(env.get("HOME"), "/tmp/home")
        self.assertNotIn("MODEL_API_KEY", env)
        self.assertNotIn("BASETEN_API_KEY", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_verify_run_uses_scrubbed_env(self):
        seen = {}

        def fake_run(cmd, cwd=None, capture_output=None, text=None,
                     timeout=None, env=None):
            seen["env"] = env
            class Proc:
                returncode = 0
                stdout = ""
                stderr = ""
            return Proc()

        with mock.patch.dict(os.environ, {"MODEL_API_KEY": "leak-me"},
                             clear=False), \
                mock.patch("proofbraid.verify.subprocess.run",
                           side_effect=fake_run):
            verify_mod._run([sys.executable, "-c", "pass"], Path("."))
        self.assertIsNotNone(seen["env"])
        self.assertNotIn("MODEL_API_KEY", seen["env"])


class TestOracleQuarantine(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        shutil.copytree(SAMPLE, self.repo,
                        ignore=shutil.ignore_patterns(".proofbraid"))
        self.source = (self.repo / "calc.py").read_text()

    def _run(self, files, **kwargs):
        kwargs.setdefault("diff", False)
        with mock.patch.object(propose_mod.providers, "chat_json",
                               return_value={"files": files}), \
                mock.patch.object(propose_mod.aux_mod, "summarize_hypothesis",
                                  return_value=None):
            return propose_mod.run_propose(self.repo, "fix add", **kwargs)

    def test_existing_conftest_edit_cannot_greenwash_bad_prod(self):
        (self.repo / "conftest.py").write_text("# benign hook\n")
        gaming = (
            "# try to empty the suite\n"
            "def pytest_collection_modifyitems(config, items):\n"
            "    items[:] = []\n"
        )
        report = self._run([
            {"path": "calc.py", "content": self.source},  # still buggy
            {"path": "conftest.py", "content": gaming},
        ], apply=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["oracle"], "pre_existing_tests")
        self.assertIn(BUG, (self.repo / "calc.py").read_text())
        self.assertEqual((self.repo / "conftest.py").read_text(), "# benign hook\n")

    def test_prod_only_change_still_uses_pre_existing_tests(self):
        fixed = self.source.replace(BUG, "return a + b")
        report = self._run([{"path": "calc.py", "content": fixed}])
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["oracle"], "pre_existing_tests")

    def test_copy_skips_git_directory(self):
        skipped = propose_mod._copy_ignore(str(self.repo), [".git", "calc.py"])
        self.assertIn(".git", skipped)


class TestReverseDependents(unittest.TestCase):
    def test_format_error_dependents_are_ranked(self):
        graph = graph_mod.index_repo(FANIN)
        seed = next(s for s in graph.symbols if s.name == "format_error")
        deps = graph_mod.reverse_dependents(graph, [seed], limit=8)
        names = {s.name for s in deps}
        self.assertTrue(
            {"handle_missing", "handle_denied", "handle_broken"} <= names)

    def test_retrieve_spans_pulls_caller_via_reverse_path(self):
        graph = graph_mod.index_repo(SAMPLE)
        spans = graph_mod.retrieve_spans(graph, "fix add")
        self.assertIn("double", {s.name for s in spans})


class TestBudgetedPrompt(unittest.TestCase):
    def test_bodies_limited_to_top_files(self):
        files = []
        spans = []
        for i in range(5):
            name = f"mod{i}.py"
            files.append(name)
            spans.append(graph_mod.Symbol(
                f"fn{i}", "function", name, 1, end_line=2))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i, name in enumerate(files):
                (root / name).write_text(f"def fn{i}():\n    return {i}\n")
            prompt = propose_mod.build_prompt("task", spans, root)
        for i in range(propose_mod.PROMPT_BODY_FILE_LIMIT):
            self.assertIn(f"--- mod{i}.py ---", prompt)
        self.assertIn("SIGNATURE-ONLY", prompt)
        self.assertIn("mod3.py", prompt)
        self.assertNotIn("--- mod4.py ---", prompt)


class TestEvalRetrieve(unittest.TestCase):
    def test_dependent_recall_is_perfect_on_fixtures(self):
        report = eval_mod.score_dependent_recall(budget=8)
        self.assertEqual(report["metrics"]["recall@8"], 1.0)
        self.assertGreaterEqual(report["metrics"]["n"], 2)

    def test_patch_localization_finds_add(self):
        report = eval_mod.score_patch_localization(budget=8)
        sample = next(t for t in report["tasks"] if t["id"] == "sample-add")
        self.assertEqual(sample["lexical"]["recall"], 1.0)

    def test_cli_eval_retrieve(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["eval", "retrieve", "--budget", "8"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertIn("summary", payload)
        self.assertIn("A2_dependent_recall", payload["summary"])

    def test_parser_exposes_eval_retrieve(self):
        args = build_parser().parse_args(["eval", "retrieve", "--budget", "4"])
        self.assertEqual(args.budget, 4)


class TestHookHelpers(unittest.TestCase):
    def test_is_hook_and_pytest_plugin(self):
        self.assertTrue(graph_mod.is_hook_rel("conftest.py"))
        self.assertTrue(graph_mod.is_hook_rel("sitecustomize.py"))
        self.assertTrue(graph_mod.is_hook_rel("foo.pth"))
        self.assertTrue(graph_mod.is_test_rel("pytest_plugins.py"))
        self.assertTrue(graph_mod.is_test_rel("tests/helpers.py"))


if __name__ == "__main__":
    unittest.main()
