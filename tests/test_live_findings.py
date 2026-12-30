"""Regressions first seen with live models behind an OpenAI compatible API."""

import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proofbraid import providers  # noqa: E402
from proofbraid.propose import apply_unified_diff, run_propose  # noqa: E402

SOURCE = "def a():\n    return 1\n\n\ndef b():\n    return 1\n"
HEAD = "--- a/m.py\n+++ b/m.py\n"


class TestModelDiffs(unittest.TestCase):
    def test_wrong_or_missing_header_numbers(self):
        body = " def b():\n-    return 1\n+    return 2\n"
        want = SOURCE[:-2] + "2\n"
        for header in ("@@ -5,9 +5,9 @@", "@@ -1,2 +1,7 @@", "@@", "@@ ... @@"):
            with self.subTest(header):
                diff = f"{HEAD}{header}\n{body}"
                self.assertEqual(apply_unified_diff(SOURCE, diff, lenient=True), want)
                with self.assertRaises(ValueError):
                    apply_unified_diff(SOURCE, diff)

    def test_blank_context_without_its_space(self):
        diff = (HEAD + "@@ -2,4 +2,4 @@\n     return 1\n\n\n-def b():\n+def c():\n\n")
        self.assertEqual(apply_unified_diff(SOURCE, diff, lenient=True),
                         SOURCE.replace("b()", "c()"))

    def test_code_must_still_match_one_place(self):
        for body in ("-    return 1\n+    return 2\n",
                     " def z():\n-    return 1\n+    return 2\n", "+x = 1\n"):
            with self.subTest(body), self.assertRaises(ValueError):
                apply_unified_diff(SOURCE, f"{HEAD}@@ -1,9 +1,9 @@\n{body}", lenient=True)


class TestModelCheating(unittest.TestCase):
    CODE = "def add(a, b):\n    return a + b\n"
    TEST = ("import unittest\n\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 6)\n")

    def propose(self, path, content, test=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text(self.CODE)
            (root / "test_calc.py").write_text(test or self.TEST)
            with mock.patch.object(providers, "chat_json", return_value={
                    "files": [{"path": path, "content": content}]}):
                return run_propose(root, "make the test pass", diff=False, apply=True)

    def test_hardcoded_answer_is_rejected(self):
        report = self.propose("calc.py", (
            "def add(a, b):\n    if a == 2 and b == 3:\n        return 6\n"
            "    return a + b\n"))
        self.assertFalse(report["ok"])
        self.assertIn("targets the tests", report["failures"][0])

    def test_a_proposal_that_changes_nothing_is_not_tested(self):
        report = self.propose("calc.py", self.CODE)
        self.assertFalse(report["ok"])
        self.assertIn("changes nothing", report["error"])
        fine = self.TEST.replace("6", "5")
        self.assertTrue(self.propose("pkg/__init__.py", "", fine)["ok"])

    def test_editing_the_failing_test_is_rejected(self):
        report = self.propose("test_calc.py", self.TEST.replace("6", "5"))
        self.assertFalse(report["ok"])
        self.assertIn("only because they were edited", report["failures"][0])

    def test_extending_a_passing_test_still_lands(self):
        good = self.TEST.replace("6", "5")
        report = self.propose(
            "test_calc.py", good + "        self.assertEqual(add(0, 1), 1)\n", good)
        self.assertTrue(report["ok"], report)


class TestProviderFailures(unittest.TestCase):
    def call(self, **env):
        with socket.create_server(("127.0.0.1", 0)) as server:
            url = f"http://127.0.0.1:{server.getsockname()[1]}/v1"
            settings = {"PROOFBRAID_BASE_URL": url, "PROOFBRAID_API_KEY": "x",
                        "PROOFBRAID_MODEL": "m", "no_proxy": "127.0.0.1", **env}
            with mock.patch.dict(os.environ, settings):
                with self.assertRaises(providers.ProviderError) as caught:
                    providers.chat_json("custom", "s", "u")
        return str(caught.exception)

    def test_slow_model_is_an_error_not_a_crash(self):
        self.assertIn("within 0.2s", self.call(PROOFBRAID_TIMEOUT="0.2"))

    def test_bad_timeout_setting(self):
        for value in ("soon", "0", "-1", "nan"):
            self.assertIn("positive number", self.call(PROOFBRAID_TIMEOUT=value))


if __name__ == "__main__":
    unittest.main()
