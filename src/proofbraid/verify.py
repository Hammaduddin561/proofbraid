"""Pre-execution verification loop.

Runs, in order, against a repo copy (never the real repo directly):

1. ``py_compile`` on every .py file — catches syntax breakage.
2. An optional linter if one is installed: the one the project configures,
   otherwise ruff or flake8 limited to syntax errors and undefined names. When
   ``lint_paths`` is set, only those files are linted, so a proposal is
   not blocked by pre-existing lint in files it did not touch, and with a
   ``base`` copy only findings that are new count. Without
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
from collections import Counter
from collections.abc import Callable
from importlib import metadata
from pathlib import Path, PureWindowsPath

from . import deps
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


def plain(output: str) -> str:
    """Drop terminal colors, which a project can force on, before parsing."""
    return re.sub(r"\x1b\[[0-9;]*m", "", output).strip()


def _run(cmd: list[str], cwd: Path, timeout: int = 120,
         env: dict[str, str] | None = None) -> tuple[int, str]:
    child_env = env if env is not None else scrubbed_env()
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env=child_env,
        )
        return proc.returncode, plain(proc.stdout + proc.stderr)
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


def test_env(root: Path) -> dict[str, str]:
    """Environment for the target repo's test process."""
    # Disable plugin autoload so a leftover host plugin cannot rewrite
    # outcomes. Repo conftest.py still loads when present; propose
    # quarantines oracle hooks during the acceptance pass.
    return scrubbed_env({"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                         **test_import_path(root, str(root))})


_JUNIT = ".proofbraid-junit.xml"


def _incomplete(report: Path) -> str:
    """Why a pytest report does not back an exit code of 0, or "".

    Code under test runs inside the pytest process and can end it with any
    exit code, so the code alone is not evidence that the suite ran.
    """
    if report.is_symlink() or not report.is_file():
        return "it ended before the suite finished"
    text = report.read_text(encoding="utf-8", errors="replace")
    suites = re.findall(r"<testsuite\s[^>]*>", text)
    counts = {key: sum(int(n) for suite in suites
                       for n in re.findall(rf'\b{key}="(\d+)"', suite))
              for key in ("tests", "failures", "errors")}
    if counts["failures"] or counts["errors"]:
        return "its report lists failing tests"
    return "" if counts["tests"] else "it ran no tests"


def run_tests(root: Path, run: Callable[[list[str]], tuple[int, str]]
              ) -> list[str]:
    """Run the suite through ``run`` (a backend); returns failures."""
    if importlib.util.find_spec("pytest"):
        report = root / _JUNIT
        report.unlink(missing_ok=True)
        code, out = run([sys.executable, "-m", "pytest", "-q",
                         "-p", "no:cacheprovider", *_plugin_args(root),
                         f"--junitxml={_JUNIT}"])
        problem = _incomplete(report)
        report.unlink(missing_ok=True)
        if code == 0 and problem:
            return [f"tests failed:\npytest exited 0, but {problem}\n{out[-2000:]}"]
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
        finished = code != 0 or not count or re.search(r"^OK\b", out, re.MULTILINE)
        if not finished or (code != 0 and not (code == 5 and count == 0)):
            failures.append(f"tests failed:\n{out[-2000:]}")
    if not ran and not failures:
        failures.append("tests failed:\ntest files exist but unittest ran none "
                        "of them; install pytest if the suite needs it")
    return failures


_FINDING = re.compile(r"^(?:/repo/)?(.+?):(\d+):(?:\d+): (.+)$")


# Syntax errors and undefined names: wrong under any style.
_ERRORS_ONLY = "E9,F63,F7,F82"


def _mentions(root: Path, name: str, section: str) -> bool:
    path = root / name
    return path.is_file() and section in path.read_text(
        encoding="utf-8", errors="replace")


def _lint_command(root: Path) -> list[str] | None:
    """The linter this project configured, or an errors-only check.

    A linter that happens to be on PATH must not hold a project to style
    rules it never chose.
    """
    ruff, flake8 = shutil.which("ruff"), shutil.which("flake8")
    # --no-fix: a project may set ``fix = true``, and rewriting the staged
    # files would test something other than the proposal.
    ruff_cmd = [ruff, "check", "--no-fix", "--no-cache",
                "--output-format", "concise"]
    if ruff and (any((root / name).is_file() for name in ("ruff.toml", ".ruff.toml"))
                 or _mentions(root, "pyproject.toml", "[tool.ruff")):
        return ruff_cmd
    if flake8 and ((root / ".flake8").is_file() or any(
            _mentions(root, name, "[flake8]") for name in ("setup.cfg", "tox.ini"))):
        return [flake8]
    if ruff:
        return [*ruff_cmd, "--isolated", "--select", _ERRORS_ONLY]
    return [flake8, "--isolated", f"--select={_ERRORS_ONLY}"] if flake8 else None


def _finding_key(match: re.Match) -> tuple[str, str]:
    """File and message; numbers inside a message ("19 > 5") may drift."""
    return match[1], re.sub(r"\b\d+\b", "N", match[3])


def lint(root: Path, run: Callable[[list[str]], tuple[int, str]],
         lint_paths: list[str] | None, prefix: str = "",
         run_base: Callable[[list[str]], tuple[int, str]] | None = None
         ) -> list[str]:
    """Lint through ``run``; returns failures.

    ``run_base`` runs a command in the code as it was before the change. With
    it, only findings the change adds are failures, so old lint in a touched
    file does not block an unrelated edit. Findings are compared by file and
    message, not by line, because edits move lines.
    """
    base_cmd = _lint_command(root)
    targets = _lint_targets(root, lint_paths)
    if not base_cmd or not targets:
        return []
    linter = base_cmd[0]
    targets = [prefix.rstrip("/") or "." if t == "." else prefix + t
               for t in targets]
    cmd = [*base_cmd, *targets]
    code, out = run(cmd)
    if code == 0:
        return []
    failure = f"lint failed ({Path(linter).name}):\n{out}"
    findings = [m for line in out.splitlines() if (m := _FINDING.match(line))]
    if run_base is None or not findings:
        return [failure]
    _code, before = run_base(cmd)
    old = Counter(_finding_key(m) for line in before.splitlines()
                  if (m := _FINDING.match(line)))
    new = []
    for m in findings:
        if old[_finding_key(m)] > 0:
            old[_finding_key(m)] -= 1
        else:
            new.append(m[0])
    if not new:
        return []
    return [f"lint failed ({Path(linter).name}), new findings:\n" + "\n".join(new)]


def compile_files(root: Path, run: Callable[[list[str]], tuple[int, str]],
                  prefix: str = "") -> list[str]:
    """Byte-compile every Python file, many per process."""
    rels = [p.relative_to(root).as_posix() for p in graph_mod.iter_python_files(root)]
    failures = []
    for start in range(0, len(rels), 200):
        batch = rels[start:start + 200]
        compile_cmd = [sys.executable, "-m", "py_compile"]
        if run(compile_cmd + [prefix + rel for rel in batch])[0] == 0:
            continue
        for rel in batch:  # name the files that failed
            code, out = run([*compile_cmd, prefix + rel])
            if code != 0:
                failures.append(f"compile failed: {rel}:\n{out}")
    return failures


def has_tests(root: Path) -> bool:
    """True when the repo has a file that can hold tests.

    An empty ``tests`` folder does not count: it is what remains when a change
    that adds a project's first tests has them set aside.
    """
    for path in graph_mod.iter_python_files(root):
        rel = path.relative_to(root)
        if path.name.startswith("test_") or path.name.endswith("_test.py") or (
                rel.parts[0] in {"tests", "test"}
                and path.name not in {"__init__.py", "conftest.py"}):
            return True
    return False


def _plugin_args(root: Path) -> list[str]:
    """``-p`` flags for installed pytest plugins that the project declares.

    Autoload stays off so an unrelated host plugin cannot change outcomes,
    but a suite that needs pytest-asyncio or pytest-cov must get it.
    """
    declared, _ = deps.declared(root, {})
    names = {entry.name for entry in metadata.entry_points(group="pytest11")
             if entry.dist and deps.normalize(entry.dist.name) in declared}
    return [arg for name in sorted(names) for arg in ("-p", name)]


def _failing_tests(root: Path, run: Callable[[list[str]], tuple[int, str]]
                   ) -> set[str] | None:
    """Names of failing tests, or None when the suite did not run to the end."""
    names: set[str] = set()
    complete = True

    def record(cmd: list[str]) -> tuple[int, str]:
        nonlocal complete
        code, out = run(cmd)
        found = (re.findall(r"^(?:FAILED|ERROR) (.+?)(?: - .*)?$", out, re.MULTILINE)
                 if "pytest" in cmd else
                 re.findall(r"^(?:FAIL|ERROR): (.+)$", out, re.MULTILINE))
        names.update(found)
        # 1 = ran to the end with failures. Anything else (interrupted
        # collection, crash, timeout) cannot be compared test by test.
        if code not in (0, 5) and (code != 1 or not found):
            complete = False
        return code, out

    run_tests(root, record)
    return names if complete else None


def known_failures(root: Path, run: Callable[[list[str]], tuple[int, str]],
                   base: Path, run_base: Callable[[list[str]], tuple[int, str]]
                   ) -> list[str] | None:
    """Failing tests if every one of them also fails in ``base``, else None."""
    now = _failing_tests(root, run)
    if not now:
        return None
    before = _failing_tests(base, run_base)
    return sorted(now) if before is not None and now <= before else None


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


def verify_repo(root: Path, lint_paths: list[str] | None = None,
                base: Path | None = None) -> list[str]:
    """Verify a repo copy. Returns failures (empty = verified).

    ``base`` is a copy of the code before the change; see ``lint``.
    """
    root = root.resolve()

    def run(cmd: list[str]) -> tuple[int, str]:
        return _run(cmd, cwd=root)

    failures = compile_files(root, run)
    failures.extend(lint(
        root, run, lint_paths,
        run_base=(lambda cmd: _run(cmd, cwd=base)) if base else None))
    if has_tests(root):
        env = test_env(root)
        failures.extend(run_tests(
            root, lambda cmd: _run(cmd, cwd=root, timeout=300, env=env)))
    return failures
