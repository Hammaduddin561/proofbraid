"""Pre-execution verification loop.

Runs, in order, against a repo copy (never the real repo directly):

1. ``py_compile`` on every .py file — catches syntax breakage.
2. An optional linter (ruff, then flake8) if one is installed. When
   ``lint_paths`` is set, only those files are linted, so a proposal is
   not blocked by pre-existing lint in files it did not touch. Without
   ``lint_paths`` the whole repo is linted. A missing linter is skipped,
   never a hard failure.
3. The repo's own test suite: pytest if installed and tests exist,
   otherwise unittest discovery. A repo without tests is not a failure,
   but test files from which nothing runs are.

Verify subprocesses inherit a scrubbed environment: an allowlist of
non-secret process variables only. Provider keys and cloud credentials
from the host are never visible to compile/lint/test code.

Returns a list of failure strings; empty means verified.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PureWindowsPath

from . import graph as graph_mod

# Host env keys that are safe to pass into verify children. Secrets
# (MODEL_API_KEY, AWS_*, GITHUB_TOKEN, …) are omitted by design.
_ENV_ALLOW = {
    "PATH", "PATHEXT", "HOME", "USER", "LOGNAME", "SHELL", "TERM",
    "TMPDIR", "TEMP", "TMP", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
    "LC_MESSAGES", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "PYTHONUTF8",
    "PYTHONHASHSEED", "TZ",
}


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal env for verify subprocesses (allowlist, not denylist)."""
    env: dict[str, str] = {}
    for key in _ENV_ALLOW:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    for key, value in os.environ.items():
        if key.startswith("LC_") and key not in env:
            env[key] = value
    # Keep the interpreter that launched us discoverable without inheriting
    # PYTHONPATH from a host that may point at unrelated packages.
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if extra:
        env.update(extra)
    return env


def _run(cmd: list[str], cwd: Path, timeout: int = 120,
         env: dict[str, str] | None = None) -> tuple[int, str]:
    child_env = env if env is not None else scrubbed_env()
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env=child_env,
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError as exc:
        return 1, f"command not found: {exc.filename}"


def test_import_path(root: Path, prefix: str) -> dict[str, str]:
    """PYTHONPATH that makes ``src/`` layouts import the copy under test.

    Without it, an editable install of the target repo would resolve to the
    real checkout, and the tests would pass against code that is not the
    proposal.
    """
    return {"PYTHONPATH": f"{prefix}/src"} if (root / "src").is_dir() else {}


def run_tests(root: Path, run: Callable[[list[str]], tuple[int, str]]
              ) -> list[str]:
    """Run the suite through ``run`` (a backend); returns failures."""
    if importlib.util.find_spec("pytest"):
        code, out = run([sys.executable, "-m", "pytest", "-q",
                         "-p", "no:cacheprovider"])
        return [f"tests failed:\n{out[-2000:]}"] if code != 0 else []
    # unittest does not descend into directories without __init__.py, so a
    # plain ``tests/`` folder has to be named as its own start directory.
    discover = [sys.executable, "-m", "unittest", "discover"]
    commands = [discover] + [
        [*discover, "-s", name] for name in ("tests", "test")
        if (root / name).is_dir() and not (root / name / "__init__.py").exists()
    ]
    ran = 0
    failures = []
    for cmd in commands:
        code, out = run(cmd)
        found = re.findall(r"^Ran (\d+) tests? in ", out, re.MULTILINE)
        count = int(found[-1]) if found else 0
        ran += count
        # Python 3.12+ exits 5 when a start directory holds no tests.
        if code != 0 and not (code == 5 and count == 0):
            failures.append(f"tests failed:\n{out[-2000:]}")
    if not ran and not failures:
        failures.append("tests failed:\ntest files exist but unittest ran none "
                        "of them; install pytest if the suite needs it")
    return failures


def _lint_targets(root: Path, lint_paths: list[str] | None) -> list[str] | None:
    """Files to lint, or None when the caller asked to lint and none qualify.

    ``None`` as ``lint_paths`` means the whole repo (``["."]``). An explicit
    list lints only those Python files, and never a path that escapes root.
    """
    if lint_paths is None:
        return ["."]
    targets = []
    for rel in lint_paths:
        if not isinstance(rel, str) or not rel or "\\" in rel or "\0" in rel:
            continue
        path = Path(rel)
        windows = PureWindowsPath(rel)
        if (path.is_absolute() or windows.is_absolute() or windows.drive
                or ".." in path.parts or ".." in windows.parts):
            continue
        candidate = root / rel
        if (candidate.is_file() and not candidate.is_symlink()
                and candidate.suffix == ".py"):
            targets.append(rel)
    return targets


def verify_repo(root: Path, lint_paths: list[str] | None = None) -> list[str]:
    """Verify a repo copy. Returns failures (empty = verified)."""
    root = root.resolve()
    failures: list[str] = []

    py_files = list(graph_mod.iter_python_files(root))
    for path in py_files:
        code, out = _run(
            [sys.executable, "-m", "py_compile", str(path)], cwd=root
        )
        if code != 0:
            failures.append(f"compile failed: {path.relative_to(root)}:\n{out}")

    linter = shutil.which("ruff") or shutil.which("flake8")
    targets = _lint_targets(root, lint_paths)
    if linter and targets:
        if "ruff" in linter:
            cmd = [linter, "check", *targets]
        else:
            cmd = [linter, *targets]
        code, out = _run(cmd, cwd=root)
        if code != 0:
            failures.append(f"lint failed ({Path(linter).name}):\n{out}")

    has_tests = any(
        p.name.startswith("test_") or p.name.endswith("_test.py")
        for p in py_files
    ) or (root / "tests").exists()
    if has_tests:
        # Disable plugin autoload so a leftover host plugin cannot rewrite
        # outcomes. Repo conftest.py still loads when present; propose
        # quarantines oracle hooks during the acceptance pass.
        test_env = scrubbed_env({"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                                 **test_import_path(root, str(root))})
        failures.extend(run_tests(
            root, lambda cmd: _run(cmd, cwd=root, timeout=300, env=test_env)))

    return failures
