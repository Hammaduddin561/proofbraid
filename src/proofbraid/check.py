"""Verify a change somebody else wrote: no model call, no API key.

Two inputs, one gate (the same ``propose._attempt`` that judges Proofbraid's
own proposals):

- ``check_patch``: a unified diff against the repo as it is on disk. The
  result is recorded as a hypothesis and may be applied.
- ``check_base``: everything on this branch since it left a git ref,
  committed or not, untracked files included. The tests that judge it are
  the ones from that ref, so an agent that edited or deleted a failing test
  still has to satisfy the original. Read-only: nothing is written to the
  repo, its git index, or ``.proofbraid``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import graph as graph_mod
from . import patch as patch_mod
from . import propose, sandbox as sandbox_mod, store


def _error(message: str) -> dict:
    return {"ok": False, "error": message, "provider": propose.EXTERNAL}


def _run_gate(root: Path, task: str, entries: list[dict], diff: bool,
              sandbox: str, apply: bool, mutant_probe: int,
              allow_empty_oracle: bool, **gates) -> dict:
    base = {"provider": propose.EXTERNAL, "provider_attempts": [], "usage": {},
            "mode": "diff" if diff else "full"}
    report = propose._attempt(
        root, task, entries, diff, sandbox, apply, base, 1,
        graph_mod.index_repo(root), mutant_probe=mutant_probe,
        allow_empty_oracle=allow_empty_oracle, **gates)
    report.pop("_fatal", None)
    if report["ok"]:
        if report["oracle"].startswith("compile_lint"):
            report["warning"] = (
                "no pre-existing tests: this only proves the change compiles")
        elif "test_aware_code" in report:
            report["warning"] = ("new code can tell or fool a test run, so passing "
                                 "tests are weak evidence; read test_aware_code")
        elif report.get("changed_line_coverage", {}).get("percent") == 0:
            report["warning"] = ("no test executed any changed line, so passing "
                                 "tests say nothing about this change")
        elif "conflicting_tests" in report:
            report["warning"] = ("accepted with edited tests: the original "
                                 "versions of conflicting_tests fail")
        elif "known_failures" in report:
            report["warning"] = ("accepted with tests that failed before the "
                                 "change and still fail")
    elif (report.get("failures") and "verified_via" in report
          and report["_oracle"] not in {"strict_tests", "changed_line_coverage"}):
        # Tell "the change broke it" apart from "it was already broken".
        with tempfile.TemporaryDirectory(prefix="proofbraid-base-") as tmp:
            copy = Path(tmp) / "repo"
            shutil.copytree(root, copy, ignore=propose._copy_ignore)
            failures, _via = sandbox_mod.verify_in_sandbox(
                copy, sandbox=sandbox, lint_paths=report["files"])
        report["baseline"] = "fail" if failures else "pass"
        if failures:
            report["warning"] = ("the code already fails verification without "
                                 "this change; fix the baseline first, or pass "
                                 "--allow-known-failures")
        elif "conflicting_tests" in report:
            report["warning"] = (
                "every failing test is in a file this change also edits: either "
                "an intended behaviour change or a hidden break. A person has "
                "to read conflicting_tests and decide. "
                "--allow-test-updates accepts them")
    return report


def check_patch(root: Path, patch: str, task: str = "external patch",
                apply: bool = False, sandbox: str = "local",
                mutant_probe: int = 0,
                allow_empty_oracle: bool = False, coverage: bool = True,
                min_coverage: float = 0, strict_tests: bool = False,
               allow_known_failures: bool = False,
               allow_test_updates: bool = False) -> dict:
    """Verify a unified diff in a disposable copy; optionally apply it."""
    root = root.resolve()
    if not root.is_dir():
        return _error(f"not a directory: {root}")
    try:
        entries = patch_mod.split_patch(patch)
    except ValueError as exc:
        return _error(f"cannot read patch: {exc}")
    report = _run_gate(root, task, entries, True, sandbox, apply, mutant_probe,
                       allow_empty_oracle, coverage=coverage,
                       min_coverage=min_coverage, strict_tests=strict_tests,
                       allow_known_failures=allow_known_failures,
                       allow_test_updates=allow_test_updates)
    hashes = report.pop("_hashes", {})
    diff_text = report.pop("_diff", "")
    oracle = report.pop("_oracle", "")
    if oracle:
        report["oracle"] = oracle
    if report.get("failures"):
        store.record_hypothesis(
            root, task, report["files"], hashes, verified=False,
            failures=report["failures"], diff=diff_text, oracle=oracle)
    return report


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, timeout=120,
            env={**os.environ, **(env or {})})
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"git {args[0]} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"git {args[0]} failed: {detail or proc.returncode}")
    return os.fsdecode(proc.stdout)


def _changed_entries(root: Path, commit: str) -> list[dict]:
    """Full contents of every path that differs from ``commit`` on disk."""
    tracked = _git(root, "diff", "--name-only", "--no-renames", "-z", commit, "--")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    entries = []
    for rel in sorted(set((tracked + untracked).split("\0")) - {""}):
        if rel.startswith(".proofbraid/"):
            continue
        if not os.path.lexists(root / rel):
            entries.append({"path": rel, "delete": True})
            continue
        path = propose.contained_path(root, rel)
        if path is None or not path.is_file():
            raise ValueError(f"cannot check {rel}: not a regular file inside "
                             "the repo, or a path the sandbox copy skips")
        try:
            content = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(
                f"cannot check {rel}: binary changes are not supported") from None
        entries.append({"path": rel, "content": content})
    return entries


def check_base(root: Path, ref: str = "HEAD", sandbox: str = "local",
               mutant_probe: int = 0, coverage: bool = True,
               min_coverage: float = 0, strict_tests: bool = False,
               allow_known_failures: bool = False,
               allow_test_updates: bool = False) -> dict:
    """Verify the working tree against the tests of a git ref."""
    root = root.resolve()
    try:
        top = Path(_git(root, "rev-parse", "--show-toplevel").strip()).resolve()
        if top != root:
            return _error(f"run this on the git root: {top}")
        commit = _git(root, "rev-parse", "--verify", "--quiet",
                      "--end-of-options", f"{ref}^{{commit}}").strip()
        # Judge only this branch's work, not commits the ref gained since.
        commit = _git(root, "merge-base", commit, "HEAD").strip()
        entries = _changed_entries(root, commit)
        if not entries:
            return {"ok": True, "verified": False, "files": [], "base": commit,
                    "provider": propose.EXTERNAL,
                    "warning": f"nothing changed since {ref}"}
        with tempfile.TemporaryDirectory(prefix="proofbraid-ref-") as tmp:
            # A private index, so the user's staged changes are never touched.
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            tree = Path(tmp) / "tree"
            tree.mkdir()
            _git(root, "read-tree", commit, env=env)
            _git(root, "checkout-index", "--all", f"--prefix={tree}/", env=env)
            report = _run_gate(tree, f"changes since {ref}", entries, False,
                               sandbox, False, mutant_probe, False,
                               coverage=coverage, min_coverage=min_coverage,
                               strict_tests=strict_tests,
                               allow_known_failures=allow_known_failures,
                       allow_test_updates=allow_test_updates)
    except (OSError, ValueError) as exc:
        return _error(str(exc))
    oracle = report.pop("_oracle", "")
    if oracle:
        report["oracle"] = oracle
    for key in ("_hashes", "_diff", "hypothesis"):  # recorded only in the temp tree
        report.pop(key, None)
    report["base"] = commit
    return report
