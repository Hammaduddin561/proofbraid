"""Guards on the propose loop: path confinement, prompt context, freshness."""

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import daemon as daemon_mod  # noqa: E402
from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import propose as propose_mod  # noqa: E402
from proofbraid import providers  # noqa: E402
from proofbraid import vectors as vectors_mod  # noqa: E402
from proofbraid import verify as verify_mod  # noqa: E402

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample_repo"
BUG = "return a + b + 1  # BUG: off by one"


class TestSafety(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / "repo"
        shutil.copytree(SAMPLE, self.repo,
                        ignore=shutil.ignore_patterns(".proofbraid"))
        self.source = (self.repo / "calc.py").read_text()

    def _fixed(self):
        return self.source.replace(BUG, "return a + b")

    def _run(self, files, **kwargs):
        kwargs.setdefault("diff", False)
        with mock.patch.object(propose_mod.providers, "chat_json",
                               return_value={"files": files}), \
                mock.patch.object(propose_mod.aux_mod, "summarize_hypothesis",
                                  return_value=None):
            return propose_mod.run_propose(self.repo, "fix add", **kwargs)

    def test_absolute_path_is_rejected_and_not_written(self):
        outside = self.tmp / "escaped.py"
        report = self._run([
            {"path": str(outside), "content": "pwned = True\n"},
        ])
        self.assertFalse(report["ok"])
        self.assertIn("unsafe", report["error"])
        self.assertFalse(outside.exists())
        self.assertEqual((self.repo / "calc.py").read_text(), self.source)
        windows = self._run([{"path": "C:/outside.py", "content": "pwned = True\n"}])
        self.assertFalse(windows["ok"])
        self.assertIn("unsafe", windows["error"])
        self.assertFalse((self.repo / "C:/outside.py").exists())

    def test_parent_path_is_rejected_and_not_written(self):
        outside = self.tmp / "escape.py"
        report = self._run([{"path": "../escape.py", "content": "pwned = True\n"}])
        self.assertFalse(report["ok"])
        self.assertIn("unsafe", report["error"])
        self.assertFalse(outside.exists())

    def test_symlink_apply_does_not_follow_the_link(self):
        outside = self.tmp / "outside.py"
        outside.write_text("SECRET = 1\n")
        link = self.repo / "linked.py"
        link.symlink_to(outside)
        report = self._run([
            {"path": "calc.py", "content": self._fixed()},
            {"path": "linked.py", "content": "SECRET = 2\n"},
        ], apply=True)
        self.assertFalse(report["ok"], report)
        self.assertEqual(outside.read_text(), "SECRET = 1\n")
        self.assertIn(BUG, (self.repo / "calc.py").read_text())
        self.assertTrue(link.is_symlink())

    def test_git_metadata_and_env_paths_are_rejected(self):
        report = self._run([{"path": ".git/hooks/pre-commit", "content": "#!/bin/sh\n"}])
        self.assertFalse(report["ok"])
        self.assertIn("unsafe", report["error"])
        report = self._run([{"path": ".env", "content": "SECRET=1\n"}])
        self.assertFalse(report["ok"])
        self.assertFalse((self.repo / ".env").exists())

    def test_non_dict_file_entry_is_an_error_not_a_crash(self):
        report = self._run(["calc.py"])
        self.assertFalse(report["ok"])
        self.assertIn("unsafe", report["error"])

    def test_copy_ignore_skips_env_caches_and_symlinks(self):
        (self.repo / "link.py").symlink_to(self.repo / "calc.py")
        skipped = propose_mod._copy_ignore(str(self.repo), [
            ".env", ".env.local", ".venv", "node_modules", "link.py", "calc.py",
        ])
        self.assertEqual(
            skipped, {".env", ".env.local", ".venv", "node_modules", "link.py"})

    def test_prompt_includes_the_whole_related_file(self):
        body = "def head():\n    return 1\n\n" + "\n".join(
            f"x_{i} = {i}" for i in range(40)) + "\n\ndef tail_marker():\n    return 'tail'\n"
        (self.repo / "mod.py").write_text(body)
        sym = graph_mod.Symbol("head", "function", "mod.py", 1, end_line=2)
        # Full-body mode must show the tail so the model cannot drop it.
        prompt = propose_mod.build_prompt(
            "edit head", [sym], self.repo, full_bodies=True)
        self.assertIn("REPO MAP (signatures, importance-ranked):", prompt)
        self.assertIn("def head", prompt)
        self.assertIn("def tail_marker", prompt)
        self.assertLess(prompt.index("REPO MAP"), prompt.index("CURRENT FILES"))

    def test_prompt_marks_files_past_the_cap(self):
        (self.repo / "big.py").write_text("A" * (propose_mod.PROMPT_FILE_CHAR_CAP + 50))
        sym = graph_mod.Symbol("big", "function", "big.py", 1)
        prompt = propose_mod.build_prompt("edit", [sym], self.repo)
        self.assertIn("truncated 50 characters", prompt)
        self.assertNotIn("A" * (propose_mod.PROMPT_FILE_CHAR_CAP + 50), prompt)
        # Signature map is capped separately so a huge first line cannot
        # smuggle the uncapped body into the prompt header.
        self.assertLessEqual(
            len(graph_mod.signature_line(self.repo, sym)),
            graph_mod.SIGNATURE_CHAR_CAP + 3,
        )

    def test_propose_lints_only_changed_python_files(self):
        seen = {}
        real = propose_mod.verify.verify_repo

        def spy(path, lint_paths=None, **kwargs):
            seen["lint_paths"] = lint_paths
            return real(path, lint_paths=lint_paths, **kwargs)

        with mock.patch.object(propose_mod.verify, "verify_repo", side_effect=spy), \
                mock.patch.object(propose_mod.providers, "chat_json",
                                  return_value={"files": [
                                      {"path": "calc.py", "content": self._fixed()}]}), \
                mock.patch.object(propose_mod.aux_mod, "summarize_hypothesis",
                                  return_value=None):
            report = propose_mod.run_propose(self.repo, "fix add", diff=False)
        self.assertTrue(report["ok"], report)
        self.assertEqual(seen["lint_paths"], ["calc.py"])

    def test_lint_targets_skip_the_rest_of_the_repo(self):
        calls = []

        def fake_run(cmd, cwd, timeout=120, env=None):
            calls.append(cmd)
            return 0, ""

        with mock.patch("proofbraid.verify.shutil.which", return_value="/usr/bin/ruff"), \
                mock.patch("proofbraid.verify._run", side_effect=fake_run):
            verify_mod.verify_repo(self.repo, lint_paths=["calc.py", "../escape.py"])
            scoped = [cmd for cmd in calls if "ruff" in cmd[0]]
            calls.clear()
            verify_mod.verify_repo(self.repo)
            whole = [cmd for cmd in calls if "ruff" in cmd[0]]
        self.assertEqual(scoped, [["/usr/bin/ruff", "check", "--no-fix", "--no-cache",
                                  "--output-format", "concise", "--isolated",
                                  "--select", "E9,F63,F7,F82", "calc.py"]])
        self.assertEqual(whole, [["/usr/bin/ruff", "check", "--no-fix", "--no-cache",
                                  "--output-format", "concise", "--isolated",
                                  "--select", "E9,F63,F7,F82", "."]])


class TestFreshness(unittest.TestCase):
    def test_new_python_file_is_stale_and_ignored_dirs_are_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "a.py").write_text("def a():\n    return 1\n")
            graph = graph_mod.index_repo(repo)
            (repo / "b.py").write_text("def b():\n    return 2\n")
            venv = repo / ".venv"
            venv.mkdir()
            (venv / "c.py").write_text("def c():\n    return 3\n")
            stale = graph_mod.stale_files(graph, repo)
            self.assertIn("b.py", stale)
            self.assertNotIn("a.py", stale)
            self.assertFalse(any(name.startswith(".venv") for name in stale))

    def test_index_does_not_follow_a_symlinked_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "keep.py").write_text("def keep():\n    return 1\n")
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.py").write_text("def secret():\n    return 1\n")
            (repo / "linked").symlink_to(outside, target_is_directory=True)
            graph = graph_mod.index_repo(repo)
            self.assertIn("keep.py", graph.files)
            self.assertNotIn("linked/secret.py", graph.files)
            self.assertNotIn("secret", {sym.name for sym in graph.symbols})

    def test_daemon_once_indexes_a_new_file_and_refreshes_vectors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SAMPLE, repo,
                            ignore=shutil.ignore_patterns(".proofbraid"))
            graph_mod.save_graph(graph_mod.index_repo(repo))
            (repo / "extra.py").write_text("def extra():\n    return 4\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                daemon_mod.watch(repo, once=True)
            loaded = graph_mod.load_graph(repo)
            self.assertIsNotNone(loaded)
            self.assertIn("extra.py", loaded.files)
            _, vecs = vectors_mod.load_vectors(loaded, repo)
            self.assertTrue(any(key.startswith("extra.py:") for key in vecs))
            self.assertIn("extra.py", buf.getvalue())


class TestModelJson(unittest.TestCase):
    def test_fenced_and_prose_wrapped_json_parses(self):
        payload = {"files": [{"path": "a.py", "content": "x = 1\n"}]}
        fenced = "```json\n" + json.dumps(payload) + "\n```"
        self.assertEqual(providers.parse_json_object(fenced), payload)
        prose = "here you go\n" + json.dumps(payload) + "\nthanks"
        self.assertEqual(providers.parse_json_object(prose), payload)
        with self.assertRaises(json.JSONDecodeError):
            providers.parse_json_object("[1, 2, 3]")

    def test_chat_json_accepts_a_fenced_reply(self):
        import urllib.request

        payload = {"files": []}
        body = json.dumps({
            "choices": [{"message": {"content": "```json\n" + json.dumps(payload) + "\n```"}}],
            "usage": {"total_tokens": 3},
        }).encode()

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return body

        with mock.patch.dict(os_environ(), {"MODEL_API_KEY": "x"}), \
                mock.patch.object(urllib.request, "urlopen", return_value=Resp()):
            self.assertEqual(providers.chat_json("meta", "s", "u"), payload)


def os_environ():
    import os
    return os.environ


if __name__ == "__main__":
    unittest.main()
