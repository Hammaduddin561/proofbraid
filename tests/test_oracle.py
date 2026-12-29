"""Tests for the pre-existing-test oracle, unresolved names, and stored diffs."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import propose as propose_mod  # noqa: E402
from proofbraid import store  # noqa: E402

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample_repo"
BUG = "return a + b + 1  # BUG: off by one"
FIXED = '''"""Sample repo for the Proofbraid demo: a tiny calculator.

Deliberately contains one stale-interface bug for the demo: ``double``
calls ``add`` with a keyword the current ``add`` does not accept... in
fact, no: the bug here is simpler and real. ``add`` is off by one.
The demo task is: "fix the off-by-one in add()".
"""


def helper(a, b):
    """Return the sum of a and b."""
    return a + b


def add(a, b):
    """Return the sum of a and b."""
    return helper(a, b)


def double(x):
    """Double a number using add."""
    return add(x, x)
'''
WEAK_TEST = '''"""Tests rewritten to accept the off-by-one."""

import unittest

from calc import add, double


class TestCalc(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 6)

    def test_double(self):
        self.assertEqual(double(4), 9)


if __name__ == "__main__":
    unittest.main()
'''
EXTRA_TEST = '''"""An additional test. The original suite still has to pass."""

import unittest

from calc import add


class TestMore(unittest.TestCase):
    def test_more(self):
        self.assertEqual(add(1, 1), 2)
'''
FAILING_EXTRA = '''import unittest

from calc import add


class TestMore(unittest.TestCase):
    def test_more(self):
        self.assertTrue(False)
        self.assertEqual(add(1, 1), 2)
'''


class OracleCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        shutil.copytree(SAMPLE, self.repo,
                        ignore=shutil.ignore_patterns(".proofbraid"))
        self.calc = (self.repo / "calc.py").read_text()
        self.tests = (self.repo / "test_calc.py").read_text()

    def _green(self):
        (self.repo / "calc.py").write_text(self.calc.replace(BUG, "return a + b"))

    def _run(self, proposal, **kwargs):
        kwargs.setdefault("diff", False)
        with mock.patch.object(propose_mod.providers, "chat_json",
                               return_value=proposal), \
                mock.patch.object(propose_mod.aux_mod, "summarize_hypothesis",
                                  return_value=None):
            return propose_mod.run_propose(self.repo, "fix add", **kwargs)

    def test_rewritten_tests_cannot_accept_a_still_wrong_fix(self):
        proposal = {"files": [
            {"path": "calc.py", "content": self.calc},
            {"path": "test_calc.py", "content": WEAK_TEST},
        ]}
        report = self._run(proposal, apply=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["oracle"], "pre_existing_tests")
        self.assertTrue(any("tests failed" in item for item in report["failures"]))
        self.assertNotIn("not the acceptance oracle", "\n".join(report["failures"]))
        self.assertEqual((self.repo / "calc.py").read_text(), self.calc)
        self.assertEqual((self.repo / "test_calc.py").read_text(), self.tests)

    def test_code_fix_plus_new_test_uses_the_original_suite(self):
        proposal = {"files": [
            {"path": "calc.py", "content": self.calc.replace(BUG, "return a + b")},
            {"path": "test_more.py", "content": EXTRA_TEST},
        ]}
        report = self._run(proposal, apply=True)

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["oracle"], "pre_existing_tests+model_tests_checked")
        self.assertIn("return a + b\n", (self.repo / "calc.py").read_text())
        self.assertIn("test_more", (self.repo / "test_more.py").read_text())
        hyp = store.load_hypotheses(self.repo)[0]
        self.assertEqual(hyp.oracle, report["oracle"])
        self.assertIn("--- a/calc.py", hyp.diff)
        self.assertIn("+    return a + b", hyp.diff)
        self.assertIn("--- a/test_more.py", hyp.diff)

    def test_failing_new_test_does_not_land_after_the_baseline_passes(self):
        proposal = {"files": [
            {"path": "calc.py", "content": self.calc.replace(BUG, "return a + b")},
            {"path": "test_more.py", "content": FAILING_EXTRA},
        ]}
        report = self._run(proposal, apply=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["oracle"], "model_tests")
        self.assertIn("not the acceptance oracle", report["failures"][0])
        self.assertEqual((self.repo / "calc.py").read_text(), self.calc)
        self.assertFalse((self.repo / "test_more.py").exists())

    def test_test_only_edit_can_land_against_unchanged_code(self):
        self._green()
        updated = self.tests.replace(
            "self.assertEqual(add(2, 3), 5)",
            "self.assertEqual(add(2, 3), 5)\n        self.assertEqual(add(0, 0), 0)",
        )
        report = self._run(
            {"files": [{"path": "test_calc.py", "content": updated}]},
            apply=True,
        )

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["oracle"], "test_edit_on_unchanged_code")
        self.assertIn("add(0, 0)", (self.repo / "test_calc.py").read_text())

    def test_unresolved_import_fails_even_when_existing_tests_pass(self):
        self._green()
        proposal = {"files": [{
            "path": "extra.py",
            "content": "from calc import no_such_name\n",
        }]}
        report = self._run(proposal, apply=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["oracle"], "unresolved_references")
        self.assertIn("unresolved import no_such_name from calc", report["failures"][0])
        self.assertFalse(any("tests failed" in item for item in report["failures"]))
        self.assertFalse((self.repo / "extra.py").exists())
        hyp = store.load_hypotheses(self.repo)[0]
        self.assertFalse(hyp.verified)
        self.assertIn("extra.py", hyp.diff)
        self.assertEqual(hyp.oracle, "unresolved_references")

    def test_new_local_function_and_stdlib_import_resolve(self):
        report = self._run({"files": [
            {"path": "calc.py", "content": FIXED},
        ]})
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["oracle"], "pre_existing_tests")

        math_fix = self.calc.replace(
            "def add(a, b):\n    \"\"\"Return the sum of a and b.\"\"\"\n    " + BUG,
            "import math\n\n\ndef add(a, b):\n    \"\"\"Return the sum of a and b.\"\"\"\n"
            "    return math.floor(a + b)",
        )
        report = self._run({"files": [{"path": "calc.py", "content": math_fix}]})
        self.assertTrue(report["ok"], report)


class ReferenceUnits(unittest.TestCase):
    def test_relative_import_and_missing_method(self):
        graph = graph_mod.Graph(
            root=".",
            files={"pkg/util.py": "hash", "pkg/mod.py": "hash"},
            symbols=[graph_mod.Symbol(
                "helper", "function", "pkg/util.py", 1, end_line=2,
            )],
            imports={},
        )
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(root))
        problems = graph_mod.unresolved_references(root, graph, {
            "pkg/mod.py": "from .util import helper, missing\n",
        })
        self.assertEqual(len(problems), 1)
        self.assertIn("missing", problems[0])
        self.assertNotIn("helper", problems[0])

        problems = graph_mod.unresolved_references(root, graph, {
            "pkg/mod.py": "class Box:\n    def run(self):\n        return self.missing()\n",
        })
        self.assertTrue(any("unresolved method missing" in item for item in problems))

        problems = graph_mod.unresolved_references(root, graph, {
            "pkg/mod.py": "import math\nclass Box:\n    def run(self):\n        return self.run()\n",
        })
        self.assertEqual(problems, [])

    def test_failure_context_names_callers(self):
        graph = graph_mod.index_repo(SAMPLE)
        error = (
            'File "test_calc.py", line 10, in test_add\n'
            "    self.assertEqual(add(2, 3), 5)\n"
            "AssertionError: 6 != 5\n"
        )
        text = graph_mod.failure_context(graph, error)
        self.assertIn("add", text)
        self.assertIn("callers: double", text)

    def test_old_hypothesis_without_diff_still_loads(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(root))
        path = root / ".proofbraid" / "hypotheses.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps([{
            "id": "abc12345",
            "task": "old",
            "files": ["a.py"],
            "hashes": {"a.py": "x"},
            "verified": True,
            "failures": [],
            "created_at": 1,
            "attempts_used": 1,
        }]), encoding="utf-8")
        hyp = store.load_hypotheses(root)[0]
        self.assertEqual(hyp.id, "abc12345")
        self.assertEqual(hyp.diff, "")
        self.assertEqual(hyp.oracle, "")


if __name__ == "__main__":
    unittest.main()
