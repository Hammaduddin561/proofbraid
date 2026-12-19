"""Pre-execution verification loop.

Runs, in order, against a repo copy (never the real repo directly):

1. ``py_compile`` on every .py file — catches syntax breakage.
2. An optional linter (ruff, then flake8) if one is installed. When
   ``lint_paths`` is set, only those files are linted, so a proposal is
   not blocked by pre-existing lint in files it did not touch. Without
   ``lint_paths`` the whole repo is linted. A missing linter is skipped,
   never a hard failure.
3. The repo's own test suite: pytest if installed and tests exist,
   otherwise unittest discovery. No tests found is not a failure — it
   just means step 3 contributes nothing.

Returns a list of failure strings; empty means verified.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path, PureWindowsPath

from . import graph as graph_mod


def _run(cmd: list[str], cwd: Path, timeout: int = 120) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError as exc:
        return 1, f"command not found: {exc.filename}"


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
        if importlib.util.find_spec("pytest"):
            code, out = _run(
                [sys.executable, "-m", "pytest", "-q"], cwd=root, timeout=300
            )
        else:
            code, out = _run(
                [sys.executable, "-m", "unittest", "discover", "-q"],
                cwd=root, timeout=300,
            )
        if code != 0:
            failures.append(f"tests failed:\n{out[-2000:]}")

    return failures
