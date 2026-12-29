"""`proofbraid check` and the byte-exact apply path. No network, no keys."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import __main__ as cli  # noqa: E402
from proofbraid import check, mcp_server, patch, propose, providers  # noqa: E402
from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import store, verify  # noqa: E402

CALC = "def add(a, b):\n    return a + b\n"
BROKEN = "def add(a, b):\n    return a - b\n"
TEST = (
    "import unittest\n\nfrom calc import add\n\n\n"
    "class CalcTest(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
)
WEAK_TEST = TEST.replace("test_add", "test_other").replace(
    "add(2, 3), 5", "add(2, 0), 2")


class CheckCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo"
        self.root.mkdir()
        guard = mock.patch.object(
            providers, "chat_json", side_effect=AssertionError("model called"))
        guard.start()
        self.addCleanup(guard.stop)

    def write(self, **files):
        for name, text in files.items():
            path = self.root / (name + ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.root, check=True, capture_output=True, text=True).stdout

    def commit(self):
        if not (self.root / ".git").exists():
            self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")

    def diff_of(self, **files):
        """git's own diff for a change, with the tree put back afterwards."""
        self.commit()
        self.write(**files)
        self.git("add", "-A")
        text = self.git("diff", "--cached")
        self.git("reset", "-q", "--hard")
        return text


class TestPatch(CheckCase):
    def test_good_patch_is_dry_run_then_applies(self):
        self.write(calc=CALC, test_calc=TEST)
        text = self.diff_of(calc=CALC + "\n\ndef sub(a, b):\n    return a - b\n",
                            **{"pkg/__init__": ""})
        report = check.check_patch(self.root, text)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["oracle"], "pre_existing_tests")
        self.assertEqual((self.root / "calc.py").read_text(), CALC)
        applied = propose.apply_verified_hypothesis(self.root, report["hypothesis"])
        self.assertTrue(applied["ok"], applied)
        self.assertIn("def sub", (self.root / "calc.py").read_text())
        self.assertEqual((self.root / "pkg/__init__.py").read_bytes(), b"")

    def test_weakened_test_does_not_rescue_a_broken_change(self):
        self.write(calc=CALC, test_calc=TEST)
        text = self.diff_of(calc=BROKEN, test_calc=WEAK_TEST)
        report = check.check_patch(self.root, text, apply=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["oracle"], "pre_existing_tests")
        self.assertEqual(report["removed_tests"], ["CalcTest.test_add"])
        self.assertEqual(report["baseline"], "pass")
        self.assertEqual((self.root / "calc.py").read_text(), CALC)
        self.assertFalse(store.load_hypotheses(self.root)[0].verified)

    def test_broken_baseline_is_named(self):
        self.write(calc=BROKEN, test_calc=TEST)
        report = check.check_patch(
            self.root, self.diff_of(calc=BROKEN + "\n\nX = 1\n"))
        self.assertFalse(report["ok"])
        self.assertEqual(report["baseline"], "fail")

    def test_cli_reads_stdin_and_sets_exit_code(self):
        self.write(calc=CALC, test_calc=TEST)
        text = self.diff_of(calc=BROKEN)
        stdin = mock.Mock(buffer=io.BytesIO(text.encode()))
        with (mock.patch.object(sys, "stdin", stdin),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(cli.main(["check", str(self.root), "--patch", "-"]), 1)

    def test_split_patch_refuses_what_it_cannot_represent(self):
        head = "diff --git a/x.py b/x.py\n"
        for body in (
            "deleted file mode 100644\n--- a/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n",
            "similarity index 100%\nrename from x.py\nrename to y.py\n",
            "old mode 100644\nnew mode 100755\n",
            "GIT binary patch\nliteral 1\n",
            "--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,3 @@\n a\n",
            "new file mode 120000\n--- /dev/null\n+++ b/x.py\n@@ -0,0 +1 @@\n+y\n",
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                patch.split_patch(head + body)
        with self.assertRaises(ValueError):
            patch.split_patch("just prose\n")

    def test_removed_line_that_looks_like_a_header(self):
        text = "--- a/x.sql\n+++ b/x.sql\n@@ -1,2 +1,2 @@\n--- a\n-b\n+++ c\n+d\n"
        entries = patch.split_patch(text)
        self.assertEqual([e["path"] for e in entries], ["x.sql"])
        self.assertEqual(
            propose.apply_unified_diff("-- a\nb\n", entries[0]["diff"]), "++ c\nd\n")


class TestBase(CheckCase):
    def test_edits_on_disk_are_judged_by_original_tests(self):
        self.write(calc=CALC, test_calc=TEST)
        self.commit()
        self.write(calc=BROKEN)
        (self.root / "test_calc.py").unlink()
        status = self.git("status", "--porcelain")
        report = check.check_base(self.root)
        self.assertFalse(report["ok"], report)
        self.assertEqual(report["removed_tests"], ["CalcTest.test_add"])
        self.assertEqual(self.git("status", "--porcelain"), status)
        self.assertFalse((self.root / ".proofbraid").exists())

    def test_untracked_and_deleted_production_files(self):
        self.write(calc=CALC, test_calc=TEST, old="X = 1\n")
        self.commit()
        (self.root / "old.py").unlink()
        self.write(new="def helper():\n    return 1\n",
                   calc="from new import helper\n\n\n" + CALC
                   + "\n\ndef one():\n    return helper()\n")
        report = check.check_base(self.root)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["files"], ["calc.py", "new.py", "old.py"])
        self.assertNotIn("hypothesis", report)

    def test_uses_merge_base_not_the_tip(self):
        self.write(calc=CALC, test_calc=TEST)
        self.commit()
        self.git("checkout", "-q", "-b", "feature")
        self.write(calc=CALC + "\n\nX = 1\n")
        self.commit()
        self.git("checkout", "-q", "main")
        self.write(other="Y = 1\n")
        self.commit()
        self.git("checkout", "-q", "feature")
        report = check.check_base(self.root, "main")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["files"], ["calc.py"])

    def test_clean_errors(self):
        self.write(calc=CALC)
        self.commit()
        self.assertIn("nothing changed", check.check_base(self.root)["warning"])
        for ref in ("nope", "--output=x"):
            self.assertFalse(check.check_base(self.root, ref)["ok"])
        (self.root / "blob.bin").write_bytes(b"\xff\xfe\x00")
        self.assertIn("binary", check.check_base(self.root)["error"])


class TestApplyVerified(CheckCase):
    def verified(self, **files):
        report = check.check_patch(self.root, self.diff_of(**files))
        self.assertTrue(report["ok"], report)
        return report["hypothesis"]

    def test_drift_writes_nothing(self):
        gap = "\n" * 20
        self.write(calc=CALC + gap + "Z = 1\n", other="Y = 1\n", test_calc=TEST)
        hyp = self.verified(calc="A = 1\n" + CALC + gap + "Z = 1\n",
                            other="Y = 2\n")
        # The hunk still fits, but the file is no longer the verified one.
        self.write(calc=CALC + gap + "Z = 2\n")
        report = propose.apply_verified_hypothesis(self.root, hyp)
        self.assertFalse(report["ok"])
        self.write(calc=CALC + gap + "Z = 1\n", other="Y = 99\n")
        report = propose.apply_verified_hypothesis(self.root, hyp)
        self.assertFalse(report["ok"])
        self.assertNotIn("A = 1", (self.root / "calc.py").read_text())

    def test_vacuous_hypothesis_is_refused(self):
        self.write(calc=CALC)
        hyp = self.verified(calc=BROKEN)
        report = propose.apply_verified_hypothesis(self.root, hyp)
        self.assertIn("vacuous", report["error"])
        self.assertEqual((self.root / "calc.py").read_text(), CALC)

    def test_failed_write_rolls_back(self):
        self.write(a="A = 1\n", b="B = 1\n")
        real = Path.write_bytes

        def flaky(path, data):
            if path.name == "b.py" and data == b"B = 2\n":
                raise OSError("disk full")
            return real(path, data)

        with mock.patch.object(Path, "write_bytes", flaky):
            with self.assertRaises(OSError):
                propose._commit_files(
                    self.root, {"a.py": b"A = 2\n", "b.py": b"B = 2\n"})
        self.assertEqual((self.root / "a.py").read_text(), "A = 1\n")
        self.assertEqual((self.root / "b.py").read_text(), "B = 1\n")

    def test_stored_diff_round_trips_bytes(self):
        cases = [("a\r\nb\r\n", "a\r\nc\r\n"), ("a\n\x0cb\n", "x\n\x0cb\n"),
                 ("a\nb", "a\nc"), ("a", "a\nb\n"), ("a\n", "a"),
                 ("a\u2028b\nc\n", "a\u2028b\nd\n"), ("", "new\n"), ("", "new")]
        for old, new in cases:
            with self.subTest(old=old, new=new):
                (self.root / "f.txt").write_bytes(old.encode())
                text = propose._unified_diff(self.root, {"f.txt": new})
                entry, = patch.split_patch(text)
                self.assertEqual(
                    propose.apply_unified_diff(old, entry["diff"]), new)


class TestGateFixes(CheckCase):
    def test_async_symbols_are_indexed(self):
        self.write(a="async def fetch():\n    return load()\n\n\n"
                     "class C:\n    async def go(self):\n        pass\n")
        names = {s.name: s.calls for s in graph_mod.index_repo(self.root).symbols}
        self.assertEqual(names["fetch"], ["load"])
        self.assertIn("go", names)

    def test_constants_and_loop_targets_resolve(self):
        self.write(config="TIMEOUT = 3\n")
        problems = graph_mod.unresolved_references(
            self.root, graph_mod.index_repo(self.root),
            {"a.py": "from config import TIMEOUT\n\n\ndef run(fns):\n"
                     "    for fn in fns:\n        fn(TIMEOUT)\n"
                     "    return [g() for g in fns]\n"})
        self.assertEqual(problems, [])

    def test_mutants_stay_in_the_requested_sandbox(self):
        self.write(calc=CALC, test_calc=TEST)
        text = self.diff_of(calc=CALC + "\n\nX = 1\n")
        used = []

        def fake(*_args, sandbox="local", **_kwargs):
            used.append(sandbox)
            return [], sandbox

        with mock.patch.object(propose.sandbox_mod, "verify_in_sandbox", fake):
            check.check_patch(self.root, text, sandbox="bwrap", mutant_probe=1)
        self.assertEqual(used, ["bwrap", "bwrap"])

    @unittest.skipUnless(
        subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"],
                       capture_output=True).returncode == 0
        if shutil.which("bwrap") else False, "needs a working bwrap")
    def test_real_bwrap_accepts_good_and_rejects_bad(self):
        self.write(calc=CALC, test_calc=TEST)
        good = self.diff_of(calc=CALC + "\n\nX = 1\n")
        bad = self.diff_of(calc=BROKEN)
        report = check.check_patch(self.root, good, sandbox="bwrap")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["verified_via"], "bwrap")
        report = check.check_patch(self.root, bad, sandbox="bwrap")
        self.assertFalse(report["ok"])
        self.assertEqual(report["baseline"], "pass", report)

    def test_src_layout_tests_import_the_copy(self):
        live = self.root.parent / "live"
        live.mkdir()
        (live / "calc.py").write_text(CALC)
        self.write(**{"src/calc": BROKEN, "tests/test_calc": TEST})
        # Stand-in for an editable install pointing at another checkout.
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(live)}):
            self.assertTrue(verify.verify_repo(self.root))
        self.write(**{"src/calc": CALC})
        self.assertEqual(verify.verify_repo(self.root), [])

    def test_unittest_fallback_reaches_plain_tests_dir(self):
        self.write(**{"calc": BROKEN, "tests/test_calc": TEST})
        with mock.patch.object(verify.importlib.util, "find_spec",
                               return_value=None):
            self.assertTrue(verify.verify_repo(self.root))
            self.write(calc=CALC)
            self.assertEqual(verify.verify_repo(self.root), [])
            # Pytest-style functions are invisible to unittest: not a pass.
            self.write(**{"tests/test_calc": "def test_x():\n    assert False\n"})
            self.assertIn("ran none", verify.verify_repo(self.root)[0])

    def test_mcp_check_change(self):
        self.write(calc=CALC, test_calc=TEST)
        self.commit()
        self.write(calc=BROKEN)

        def call(**args):
            return mcp_server.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "check_change",
                           "arguments": {"repo_path": str(self.root), **args}},
            })["result"]

        self.assertTrue(call(base="HEAD")["isError"])
        self.assertTrue(call()["isError"])
        self.write(calc=CALC + "\n\nX = 1\n")
        self.assertFalse(call(base="HEAD")["isError"])


if __name__ == "__main__":
    unittest.main()
