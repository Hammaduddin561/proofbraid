"""Failing tests point at the code to look at, before a model is asked."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import locate, propose, providers, sandbox  # noqa: E402

CODE = '''import functools


def shared(x):
    return x


@functools.lru_cache
def broken(x):
    return shared(x) - 1


def fine(x):
    return shared(x)


def entry(kind, x):
    return broken(x) if kind else fine(x)
'''
TESTS = '''import unittest

from lib import entry


class T(unittest.TestCase):
    def test_bad(self):
        self.assertEqual(entry(1, 5), 6)

    def test_good(self):
        self.assertEqual(entry(0, 5), 5)

    def test_good_again(self):
        self.assertEqual(entry(0, 6), 6)

    @unittest.skip("not now")
    def test_skipped(self):
        entry(1, 5)
'''
FIXED = CODE.replace("- 1", "+ 1")


class LocateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "lib.py").write_text(CODE)
        (self.root / "test_lib.py").write_text(TESTS)

    def suspects(self):
        return locate.suspects(self.root, graph_mod.index_repo(self.root),
                               sandbox.suite_runner(self.root, "local"))

    def check(self, found):
        self.assertEqual((found["failing"], found["passing"]), (1, 2))
        names = [sym.name for sym in found["symbols"]]
        self.assertEqual(names[0], "broken")
        self.assertEqual(set(names), {"broken", "entry", "shared"})
        self.assertIn("test_bad", found["output"])
        self.assertNotIn("PROOFBRAID-SPECTRUM", found["output"])

    def test_unittest(self):
        with mock.patch("proofbraid.verify.importlib.util.find_spec",
                        return_value=None):
            self.check(self.suspects())

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "needs pytest")
    def test_pytest(self):
        (self.root / "test_lib.py").write_text(TESTS.replace(
            "import unittest\n", "import unittest\n\nimport pytest  # noqa: F401\n", 1))
        self.check(self.suspects())

    @unittest.skipUnless(hasattr(sys, "monitoring"), "lines need Python 3.12")
    def test_wrong_branch_in_a_function_that_every_test_runs(self):
        (self.root / "lib.py").write_text(
            "def helper(x):\n    return x\n\n\ndef entry(kind, x):\n"
            "    x = helper(x)\n    if kind:\n        x -= 1\n    return x\n")
        self.assertEqual([sym.name for sym in self.suspects()["symbols"]],
                         ["entry", "helper"])

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "needs pytest")
    def test_printing_a_failure_is_not_running_the_code(self):
        (self.root / "lib.py").write_text(
            "class Box:\n    def __init__(self, x):\n        self.x = x\n\n"
            "    def __repr__(self):\n        return 'box'\n\n\n"
            "def entry(kind, x):\n    box = Box(x)\n    return box if kind else x\n")
        names = [sym.name for sym in self.suspects()["symbols"]]
        self.assertEqual(names[0], "entry")

    def test_nothing_to_say_when_the_suite_passes(self):
        (self.root / "lib.py").write_text(FIXED)
        self.assertIsNone(self.suspects())

    def ask(self, **kwargs):
        seen = []

        def reply(_name, _system, prompt):
            seen.append(prompt)
            return {"files": [{"path": "lib.py", "content": FIXED}]}
        with mock.patch.object(providers, "chat_json", side_effect=reply):
            report = propose.run_propose(self.root, "make it work", diff=False, **kwargs)
        self.assertTrue(report["ok"], report)
        return report, seen[0]

    def test_propose_shows_the_model_the_failure(self):
        report, prompt = self.ask()
        self.assertEqual(report["retrieval"]["suspects"][0], "lib.py:broken")
        self.assertEqual(report["retrieval"]["failing_tests"], 1)
        self.assertIn("TESTS THAT FAIL NOW (1 failing, 2 passing)", prompt)
        self.assertEqual((self.root / "lib.py").read_text(), CODE)

    def test_can_be_turned_off(self):
        with mock.patch.object(locate, "suspects") as suspects:
            _report, prompt = self.ask(locate_fault=False)
        suspects.assert_not_called()
        self.assertNotIn("TESTS THAT FAIL NOW", prompt)

    def test_a_failed_recording_never_blocks_a_proposal(self):
        with mock.patch.object(locate, "suspects", side_effect=ValueError):
            report, _prompt = self.ask()
        self.assertNotIn("failing_tests", report["retrieval"])


if __name__ == "__main__":
    unittest.main()
