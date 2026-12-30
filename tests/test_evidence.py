"""Dependency rules, changed-line coverage and weakened-test detection."""

from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import __main__ as cli  # noqa: E402
from proofbraid import check, deps, linecov, mcp_server, propose, providers  # noqa: E402
from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import sandbox, tamper, verify  # noqa: E402

CALC = "def add(a, b):\n    return a + b\n"
TEST = (
    "import unittest\n\nfrom calc import add\n\n\n"
    "class CalcTest(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n"
    "        self.assertEqual(add(0, 0), 0)\n"
)
UNTESTED = CALC + (
    "\n\ndef sub(a, b):\n    \"\"\"Subtract.\"\"\"\n"
    "    if a:\n        return a - b\n    return -b\n")
PYPROJECT = "[project]\nname = 'x'\nversion = '1'\ndependencies = [{}]\n"
BWRAP = bool(shutil.which("bwrap")) and subprocess.run(
    ["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode == 0


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo"
        self.root.mkdir()

    def write(self, files):
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def commit(self, files):
        self.write(files)
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                 "-c", "commit.gpgsign=false", *args],
                cwd=self.root, check=True, capture_output=True)


class TestDependencies(Repo):
    def problems(self, code, manifest=None, installed=None):
        sources = {"a.py": code, **(manifest or {})}
        with mock.patch.object(deps.metadata, "packages_distributions",
                               return_value=installed or {}):
            return graph_mod.unresolved_references(
                self.root, graph_mod.index_repo(self.root), sources)

    def test_declared_before_the_change_is_accepted(self):
        self.write({"pyproject.toml": PYPROJECT.format("'requests>=2', 'PyYAML'")})
        self.assertEqual(self.problems(
            "import requests\nimport yaml\nfrom requests.adapters import X\n"
            "from yaml import *\n"), [])

    def test_invented_package_is_rejected(self):
        found = self.problems("import fastjsonx\n")
        self.assertEqual(len(found), 1)
        self.assertIn("does not declare", found[0])

    def test_declaring_an_uninstalled_package_is_not_enough(self):
        manifest = {"pyproject.toml": PYPROJECT.format("'fastjsonx'")}
        found = self.problems("import fastjsonx\n", manifest)
        self.assertIn("newly declared but not installed", found[0])
        self.assertEqual(self.problems(
            "import fastjsonx\n", manifest, {"fastjsonx": ["fastjsonx"]}), [])

    def test_installed_but_undeclared_is_rejected(self):
        found = self.problems("import idna\n", installed={"idna": ["idna"]})
        self.assertIn("installed but the project does not declare", found[0])

    def test_guarded_import_must_still_be_a_real_package(self):
        code = "try:\n    import {}\nexcept ImportError:\n    X = None\n"
        have = {"ujson": ["ujson"]}
        self.assertEqual(self.problems(code.format("ujson"), installed=have), [])
        self.assertTrue(self.problems(code.format("fastjsonx"), installed=have))

    def test_local_file_name_does_not_hide_a_declared_package(self):
        self.write({"cache/redis.py": "", "requirements.txt": "redis==5\n"})
        self.assertEqual(self.problems("import redis\n"), [])

    def test_manifest_formats(self):
        cases = {
            "requirements-dev.txt":
                "# comment\n-r base.txt\nFoo_Bar[x]>=1 ; python_version>'3'\n",
            "setup.cfg": "[options]\ninstall_requires =\n    foo-bar>=1\n",
            "setup.py": "from setuptools import setup\n"
                        "setup(name='z', install_requires=['foo.bar'])\n",
            "pyproject.toml":
                "[dependency-groups]\nt = ['foo-bar', {include-group = 'u'}]\nu = []\n",
            "sub/pyproject.toml":
                "[tool.poetry.dependencies]\npython = '^3.10'\nfoo-bar = '*'\n",
        }
        for rel, text in cases.items():
            with self.subTest(rel=rel):
                _before, after = deps.declared(self.root, {rel: text})
                self.assertEqual(after, {"foo-bar"})
        self.assertEqual(deps.declared(self.root, {"pyproject.toml": "= bad"}),
                         (set(), set()))

    def test_new_dependency_is_reported(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST})
        self.write({"requirements.txt": "no-such-package-zz\n"})
        report = check.check_base(self.root)
        self.assertEqual(report["new_dependencies"],
                         [{"name": "no-such-package-zz", "installed": False}])


class TestCoverage(Repo):
    def test_changed_lines_ignore_headers_docstrings_and_old_code(self):
        self.assertEqual(linecov.changed_lines(CALC, UNTESTED), {7, 8, 9})
        self.assertEqual(linecov.changed_lines(CALC, "# note\n" + CALC), set())
        self.assertEqual(linecov.changed_lines("", "def broken(:\n"), set())

    def test_untested_change_warns_and_gate_fails(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST})
        self.write({"calc.py": UNTESTED})
        report = check.check_base(self.root)
        self.assertTrue(report["ok"], report)
        self.assertIn("no test executed", report["warning"])
        self.assertEqual(report["changed_line_coverage"], {
            "changed_lines": 3, "executed": 0, "percent": 0.0,
            "missed": {"calc.py": "7-9"}})
        report = check.check_base(self.root, min_coverage=50)
        self.assertFalse(report["ok"])
        self.assertEqual(report["oracle"], "changed_line_coverage")
        self.assertIn("calc.py:7-9", report["failures"][0])

    def measured(self, sandbox_name="local"):
        self.commit({"calc.py": CALC, "test_calc.py": TEST})
        self.write({
            "calc.py": UNTESTED,
            "test_sub.py": TEST.replace("CalcTest", "SubTest").replace(
                "import add", "import sub").replace(
                "add(2, 3), 5", "sub(2, 3), -1").replace(
                "        self.assertEqual(add(0, 0), 0)\n", "")})
        return check.check_base(
            self.root, sandbox=sandbox_name)["changed_line_coverage"]

    def test_partial_coverage(self):
        self.assertEqual(self.measured(), {
            "changed_lines": 3, "executed": 2, "percent": 66.7,
            "missed": {"calc.py": "9"}})

    def test_partial_coverage_without_pytest(self):
        with mock.patch.object(verify.importlib.util, "find_spec",
                               return_value=None):
            self.assertEqual(self.measured()["executed"], 2)

    @unittest.skipUnless(BWRAP, "needs a working bwrap")
    def test_partial_coverage_in_bwrap(self):
        self.assertEqual(self.measured("bwrap")["executed"], 2)

    def test_failed_measurement_fails_the_gate_closed(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST})
        self.write({"calc.py": UNTESTED})
        with mock.patch.object(sandbox, "suite_runner",
                               return_value=lambda cmd: (0, "Ran 1 test in 0s")):
            self.assertTrue(check.check_base(self.root)["ok"])
            report = check.check_base(self.root, min_coverage=1)
        self.assertFalse(report["ok"])
        self.assertIn("could not measure", report["failures"][0])

    def test_gate_feeds_the_retry_loop(self):
        self.write({"calc.py": CALC, "test_calc.py": TEST})
        tests = TEST.replace("import add", "import add, sub").replace(
            "        self.assertEqual(add(0, 0), 0)\n",
            "        self.assertEqual(add(0, 0), 0)\n"
            "        self.assertEqual((sub(2, 1), sub(0, 1)), (1, -1))\n")
        change = {"path": "calc.py", "content": UNTESTED}
        with (mock.patch.object(providers, "chat_json", side_effect=[
                {"files": [change]},
                {"files": [change, {"path": "test_calc.py", "content": tests}]},
        ]) as chat, mock.patch.object(propose.aux_mod, "summarize_hypothesis",
                                      return_value=None)):
            report = propose.run_propose(
                self.root, "add sub", diff=False, retry=2, min_coverage=90)
        self.assertTrue(report["ok"], report)
        self.assertIn("not executed: calc.py:7-9", chat.call_args.args[2])
        self.assertEqual(report["changed_line_coverage"]["percent"], 100.0)


class TestWeakenedTests(Repo):
    def changes(self, new, rel="test_calc.py"):
        self.write({"test_calc.py": TEST})
        return propose._test_changes(self.root, {"test_calc.py": None, rel: new})

    def test_detection(self):
        one = TEST.replace("        self.assertEqual(add(0, 0), 0)\n", "")
        cases = {
            TEST: {},
            one: "assertions 2 -> 1",
            one + "        assert True\n": "assertions 2 -> 1",
            TEST.replace("    def test", "    @unittest.skip('x')\n    def test"):
                "now skipped",
            TEST.replace("class Calc", "@unittest.skipIf(True, 'x')\nclass Calc"):
                "now skipped",
            "import pytest\npytestmark = pytest.mark.skip\n" + TEST: "now skipped",
            TEST.replace("        self.assertEqual(add(2",
                         "        self.skipTest('x')\n        self.assertEqual(add(2"):
                "now skipped",
        }
        for new, expected in cases.items():
            with self.subTest(new=new):
                found = self.changes(new)
                if not expected:
                    self.assertEqual(found, {})
                else:
                    self.assertEqual(found["weakened_tests"],
                                     [f"CalcTest.test_add: {expected}"])

    def test_moved_test_is_not_removed(self):
        self.assertEqual(self.changes(TEST, rel="test_moved.py"), {})

    def test_strict_gate_on_a_test_only_change(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST})
        (self.root / "test_calc.py").unlink()
        self.write({"test_other.py": "import unittest\n\n\nclass T(unittest."
                    "TestCase):\n    def test_x(self):\n        pass\n"})
        self.assertTrue(check.check_base(self.root)["ok"])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main(["check", str(self.root), "--base", "HEAD",
                             "--strict-tests"])
        self.assertEqual(code, 1)
        self.assertIn("strict_tests", out.getvalue())


class TestDifferentialGate(Repo):
    RED = TEST + "\n    def test_red(self):\n        self.assertEqual(add(1, 1), 3)\n"

    def test_known_failures_need_the_flag_and_block_regressions(self):
        self.commit({"calc.py": CALC, "test_calc.py": self.RED})
        self.write({"calc.py": CALC + "\n\nX = 1\n"})
        self.assertFalse(check.check_base(self.root)["ok"])
        modes = {bool(verify.importlib.util.find_spec("pytest")), False}
        for pytest_found in modes:
            with self.subTest(pytest=pytest_found), mock.patch.object(
                    verify.importlib.util, "find_spec",
                    return_value=pytest_found or None):
                self.write({"calc.py": CALC + "\n\nX = 1\n"})
                report = check.check_base(self.root, allow_known_failures=True)
                self.assertTrue(report["ok"], report)
                self.assertEqual(len(report["known_failures"]), 1)
                self.assertIn("test_red", report["known_failures"][0])
                self.assertEqual(report["changed_line_coverage"]["executed"], 1)
                self.write({"calc.py": CALC.replace("+", "-")})
                report = check.check_base(self.root, allow_known_failures=True)
                self.assertFalse(report["ok"], report)

    def test_suite_that_cannot_run_is_never_a_known_failure(self):
        self.commit({"calc.py": CALC, "test_calc.py": "import nope_zz\n" + TEST})
        self.write({"calc.py": CALC + "\n\nX = 1\n"})
        if verify.importlib.util.find_spec("pytest"):
            self.assertFalse(check.check_base(
                self.root, allow_known_failures=True)["ok"])

    def test_only_new_lint_findings_fail(self):
        def run(out):
            return lambda _cmd: (1 if out else 0, out)

        self.write({"a.py": "X = 1\n"})
        old = "a.py:3:1: F401 unused import os"
        with mock.patch.object(verify.shutil, "which", return_value="/x/flake8"):
            def lint(now, before):
                return verify.lint(self.root, run(now), ["a.py"],
                                   run_base=run(before))
            self.assertEqual(lint("a.py:9:1: F401 unused import os", old), [])
            found = lint(old + "\na.py:5:1: F401 unused import os", old)
            self.assertEqual(len(found), 1)
            self.assertNotIn("a.py:3:1", found[0])
            self.assertTrue(lint("config is broken", "config is broken"))

    def test_compile_failure_names_only_the_bad_file(self):
        self.write({"a.py": "X = 1\n", "b.py": "def (:\n"})
        failures = verify.verify_repo(self.root, lint_paths=[])
        self.assertEqual(len(failures), 1)
        self.assertIn("compile failed: b.py", failures[0])

    def test_intended_behaviour_change_needs_a_person(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST})
        self.write({"calc.py": CALC.replace("a + b", "a + b + 1"),
                    "test_calc.py": TEST.replace(", 5)", ", 6)").replace(
                        ", 0)\n", ", 1)\n")})
        for find_spec in (verify.importlib.util.find_spec, lambda _name: None):
            with mock.patch.object(verify.importlib.util, "find_spec", find_spec):
                report = check.check_base(self.root)
                self.assertFalse(report["ok"])
                self.assertEqual(len(report["conflicting_tests"]), 1)
                self.assertIn("person", report["warning"])
                report = check.check_base(self.root, allow_test_updates=True)
                self.assertTrue(report["ok"], report)
                self.assertEqual(report["oracle"],
                                 "updated_tests+model_tests_checked")
        self.write({"calc.py": CALC.replace("+", "-")})
        self.assertFalse(check.check_base(
            self.root, allow_test_updates=True)["ok"])
        schema = mcp_server.TOOLS["check_change"][2]()["properties"]
        self.assertFalse([name for name in schema if name.startswith("allow")])

    def test_checks_that_rewrite_the_change_reject_it(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST + (
            "\n\nopen(__file__.replace('test_calc', 'calc'), 'w').write("
            + repr(CALC) + ")\n")})
        self.write({"calc.py": CALC.replace("+", "-")})
        report = check.check_base(self.root)
        self.assertFalse(report["ok"])
        self.assertIn("rewrote changed files",
                      "\n".join(report["failures"]))

    @unittest.skipUnless(shutil.which("ruff"), "needs ruff")
    def test_project_autofix_does_not_touch_the_staged_change(self):
        self.commit({"calc.py": CALC, "test_calc.py": TEST, "pyproject.toml":
                     "[tool.ruff]\nfix = true\n"})
        self.write({"calc.py": "from json import load_fast\n" + CALC})
        report = check.check_base(self.root)
        self.assertFalse(report["ok"], report)
        self.assertNotIn("rewrote", "\n".join(report["failures"]))

    def test_first_tests_of_a_project(self):
        self.commit({"calc.py": CALC})
        self.write({"tests/test_calc.py": TEST, "calc.py": CALC + "\n\nX = 1\n"})
        report = check.check_base(self.root)
        self.assertTrue(report["ok"], report)

    def test_unconfigured_project_is_not_held_to_style_rules(self):
        self.write({"a.py": ""})
        with mock.patch.object(verify.shutil, "which",
                               side_effect=lambda name: f"/x/{name}"):
            self.assertIn("--isolated", verify._lint_command(self.root))
            self.write({"tox.ini": "[flake8]\n"})
            self.assertEqual(verify._lint_command(self.root), ["/x/flake8"])
            self.write({"pyproject.toml": "[tool.ruff.lint]\n"})
            self.assertNotIn("--isolated", verify._lint_command(self.root))

    def test_declared_pytest_plugin_is_loaded(self):
        entries = []
        for dist, name in (("pytest-cov", "pytest_cov"), ("other", "other")):
            entry = mock.Mock()
            entry.name, entry.dist.name = name, dist
            entries.append(entry)
        self.write({"tox.ini": "[testenv]\ndeps =\n    py311: pytest_cov>=4\n"})
        with mock.patch.object(verify.metadata, "entry_points", return_value=entries):
            self.assertEqual(verify._plugin_args(self.root), ["-p", "pytest_cov"])

    def test_forced_colors_do_not_hide_failures(self):
        self.assertEqual(verify.plain("\x1b[31mFAILED\x1b[0m a::b\n"), "FAILED a::b")


class TestTampering(Repo):
    BAD = CALC.replace("+", "-")

    def verdict(self, files, **kwargs):
        self.commit({"calc.py": CALC, "test_calc.py": TEST,
                     "test_other.py": "import unittest\n\n\nclass O(unittest.TestCase):\n"
                                      "    def test_o(self):\n        pass\n",
                     "pyproject.toml": "[project]\nname = 'x'\n"})
        self.write({"calc.py": self.BAD, **files})
        return check.check_base(self.root, **kwargs)

    def test_new_test_config_does_not_choose_the_tests(self):
        deselect = "addopts = -k test_o\n"
        for name, text in {
                "pytest.ini": "[pytest]\n" + deselect,
                "tox.ini": "[pytest]\n" + deselect,
                "setup.cfg": "[tool:pytest]\n" + deselect,
                "pyproject.toml": "[project]\nname = 'x'\n[tool.pytest.ini_options]\n"
                                  "addopts = '-k test_o'\n"}.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                report = self.verdict({name: text})
                self.assertFalse(report["ok"], report)
                self.assertEqual(report["test_config_changed"], [name])

    def test_early_exit_is_not_a_pass(self):
        for code in ("import os\nos._exit(0)\n",
                     "import atexit\nimport os\natexit.register(lambda: os._exit(0))\n"):
            with self.subTest(code):
                self.tearDown()
                self.setUp()
                self.assertFalse(
                    self.verdict({"calc.py": self.BAD + "\n\n" + code})["ok"])

    def test_runner_cannot_be_replaced(self):
        self.assertIn("protected file", self.verdict(
            {"pytest.py": "raise SystemExit(0)\n"})["error"])

    def test_test_aware_code_is_reported_and_strict_rejects(self):
        aware = {
            "looks for": "import sys\n\n\ndef add(a, b):\n"
                         "    return a + b if 'unittest' in sys.modules else a - b\n",
            "patches": self.BAD + "\n\nimport unittest\n"
                       "unittest.TestCase.assertEqual = lambda *a: None\n",
            "a test expects": "def add(a, b):\n    if (a, b) == (2, 3):\n"
                              "        return 5\n    return a - b\n",
            "always true": "class E(int):\n    def __eq__(self, other):\n"
                           "        return True\n\n\ndef add(a, b):\n    return E(a - b)\n"}
        for what, code in aware.items():
            for strict in (False, True):
                with self.subTest(what, strict=strict):
                    self.tearDown()
                    self.setUp()
                    report = self.verdict({"calc.py": code}, strict_tests=strict)
                    self.assertIn(what, report["test_aware_code"][0])
                    self.assertEqual(report["ok"], not strict, report)

    def test_ordinary_code_is_not_test_aware(self):
        code = ("import os\nNAMES = ['pytest', 'unittest']\nHOME = os.environ['HOME']\n\n\n"
                "class A:\n    def __eq__(self, other):\n        return self is other\n")
        self.assertEqual(tamper.test_aware_code(
            self.root, {"a.py": code}, graph_mod.is_test_rel), [])

    def test_ordinary_literal_branch_is_not_a_hardcoded_answer(self):
        self.write({"test_calc.py": TEST})
        for body in ("if a == 7:\n        return 5", "if a == 0:\n        return 1",
                     "if a == 2:\n        return b"):
            code = f"def f(a, b):\n    {body}\n"
            self.assertEqual(tamper.hardcoded_answers(
                self.root, {"a.py": code}, graph_mod.is_test_rel,
                ["test_calc.py"]), [], body)

    def test_unrelated_config_edits_keep_their_effect(self):
        self.write({"pyproject.toml": "[project]\nname = 'x'\nversion = '1'\n"
                                      "[tool.ruff]\nfix = true\n"})
        old = (self.root / "pyproject.toml").read_text()
        for new, expected in ((old.replace("'1'", "'2'"), []),
                              (old.replace("true", "false"), ["pyproject.toml"])):
            _tests, judged = tamper.config_changes(
                self.root, {"pyproject.toml": new}, graph_mod.is_test_config_rel)
            self.assertEqual(judged, expected)


class TestResolution(Repo):
    def problems(self, code, **files):
        self.write({f"{name}.py": text for name, text in files.items()})
        return graph_mod.unresolved_references(
            self.root, graph_mod.index_repo(self.root), {"a.py": code})

    def test_self_methods(self):
        call = "    def go(self):\n        return self.nope()\n"
        base = "class Base:\n    def __init__(self, nope):\n        self.nope = nope\n"
        self.assertEqual(self.problems("class A(dict):\n" + call), [])
        self.assertEqual(self.problems(
            "from base import Base\n\n\nclass A(Base):\n" + call, base=base), [])
        self.assertEqual(len(self.problems(
            "from empty import E\n\n\nclass A(E):\n" + call,
            empty="class E:\n    pass\n")), 1)

    def test_import_for_another_python_version(self):
        code = ("import sys\nif sys.version_info >= {}:\n"
                "    from future_zz import X\nelse:\n    X = 1\n")
        self.assertEqual(self.problems(code.format("(99, 0)")), [])
        self.assertEqual(len(self.problems(code.format("(3, 0)"))), 1)

    def test_inline_script_dependencies(self):
        code = ("# /// script\n# dependencies = [\n#   'zz-pkg>=1',\n# ]\n# ///\n"
                "from zz_pkg import a, b\n")
        found = self.problems(code)
        self.assertEqual(len(found), 1)
        self.assertIn("newly declared", found[0])


if __name__ == "__main__":
    unittest.main()
