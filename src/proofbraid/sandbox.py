"""Sandboxed verification: local, optional bubblewrap, or Modal.

Role in the all-partner architecture: Modal is the *execution* partner.
Model-generated code is untrusted code; running its test suite in an
isolated sandbox is strictly safer than running it next to the
developer's real files.

Backends:

- ``local`` (default): disposable temp copy only. Report ``verified_via:
  "local"``.
- ``bwrap``: Linux bubblewrap namespaces when ``bwrap`` is on PATH. Fail
  closed when the binary is missing (no silent host fallthrough).
- ``modal``: Modal Sandbox when configured. Falls back to local with an
  explicit reason when Modal is unavailable — callers that need
  fail-closed apply should refuse separately.
"""

from __future__ import annotations

import base64
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import graph as graph_mod
from . import verify as verify_mod

SANDBOX_CHOICES = ("local", "bwrap", "modal")


def _local(repo_copy: Path, reason: str = "",
           lint_paths: list[str] | None = None) -> tuple[list[str], str]:
    via = "local" if not reason else f"local-fallback ({reason})"
    return verify_mod.verify_repo(repo_copy, lint_paths=lint_paths), via


def bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


def _ro_bind_pairs() -> list[str]:
    """Read-only host binds needed to run the current Python inside bwrap."""
    pairs: list[str] = []
    for path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(path).exists():
            pairs.extend(["--ro-bind", path, path])
    exe = Path(sys.executable).resolve()
    # Bind the interpreter prefix (venv / pyenv) when it is outside /usr.
    for parent in (exe.parent, *exe.parents):
        text = str(parent)
        if text in {"/", "/home", "/Users", "/usr", "/bin", "/lib", "/lib64"}:
            continue
        if parent.exists() and text.startswith(("/",)):
            pairs.extend(["--ro-bind", text, text])
            break
    return pairs


def build_bwrap_command(repo_copy: Path, inner: list[str]) -> list[str]:
    """Fail-closed bubblewrap argv: unshare-all, no net, clearenv, bind repo."""
    extra_env = [
        arg for key, value in
        verify_mod.test_import_path(repo_copy, "/repo").items()
        for arg in ("--setenv", key, value)
    ]
    return [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        *_ro_bind_pairs(),
        "--bind", str(repo_copy.resolve()), "/repo",
        "--chdir", "/repo",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin:" + str(Path(sys.executable).parent),
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1",
        *extra_env,
        "--",
        *inner,
    ]


def _run_bwrap(argv: list[str], timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s: {' '.join(argv[:6])}"
    except FileNotFoundError as exc:
        return 1, f"command not found: {exc.filename}"


def _bwrap_run(repo_copy: Path,
               lint_paths: list[str] | None = None) -> tuple[list[str], str]:
    if not bwrap_available():
        raise FileNotFoundError("bwrap not found on PATH")
    failures: list[str] = []
    py_files = list(graph_mod.iter_python_files(repo_copy))
    for path in py_files:
        rel = path.relative_to(repo_copy).as_posix()
        argv = build_bwrap_command(
            repo_copy, [sys.executable, "-m", "py_compile", f"/repo/{rel}"])
        code, out = _run_bwrap(argv, timeout=120)
        if code != 0:
            failures.append(f"compile failed: {rel}:\n{out}")

    linter = shutil.which("ruff") or shutil.which("flake8")
    targets = verify_mod._lint_targets(repo_copy, lint_paths)
    if linter and targets:
        mapped = ["/repo" if t == "." else f"/repo/{t}" for t in targets]
        if "ruff" in linter:
            inner = [linter, "check", *mapped]
        else:
            inner = [linter, *mapped]
        code, out = _run_bwrap(build_bwrap_command(repo_copy, inner), timeout=120)
        if code != 0:
            failures.append(f"lint failed ({Path(linter).name}):\n{out}")

    has_tests = any(
        p.name.startswith("test_") or p.name.endswith("_test.py")
        for p in py_files
    ) or (repo_copy / "tests").exists()
    if has_tests:
        if importlib.util.find_spec("pytest"):
            inner = [sys.executable, "-m", "pytest", "-q",
                     "-p", "no:cacheprovider"]
        else:
            inner = [sys.executable, "-m", "unittest", "discover", "-q"]
        code, out = _run_bwrap(build_bwrap_command(repo_copy, inner), timeout=300)
        if code != 0:
            failures.append(f"tests failed:\n{out[-2000:]}")
    return failures, "bwrap"


def _modal_run(repo_copy: Path) -> tuple[list[str], str]:
    """Run the checks inside a Modal sandbox. Raises on any failure so
    the caller can fall back explicitly."""
    import modal

    app = modal.App.lookup("proofbraid-sandbox", create_if_missing=True)
    image = modal.Image.debian_slim().pip_install("pytest")
    sandbox = modal.Sandbox.create(app=app, image=image)
    try:
        for path in sorted(repo_copy.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = str(path.relative_to(repo_copy))
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            proc = sandbox.exec(
                "sh", "-c",
                f"mkdir -p /repo/$(dirname '{rel}') && "
                f"echo {encoded} | base64 -d > /repo/{rel}",
            )
            proc.wait()
        failures: list[str] = []
        for cmd in (
            ["python", "-m", "py_compile"]
            + [f"/repo/{p}" for p in sorted(repo_copy.rglob("*.py"))
               if "__pycache__" not in p.parts],
            ["python", "-m", "pytest", "-q", "/repo"],
        ):
            proc = sandbox.exec(*cmd, workdir="/repo")
            proc.wait()
            out = proc.stdout.read() + proc.stderr.read()
            if proc.returncode != 0:
                failures.append(
                    f"sandbox check failed ({' '.join(cmd[:3])}):\n{out[-2000:]}"
                )
        return failures, "modal-sandbox"
    finally:
        sandbox.terminate()


def verify_in_sandbox(repo_copy: Path, sandbox: str = "local",
                      lint_paths: list[str] | None = None,
                      apply: bool = False) -> tuple[list[str], str]:
    """Verify a repo copy with the requested sandbox backend.

    ``bwrap`` fails closed when the binary is missing. ``modal`` may fall
    back to local when unconfigured unless ``apply`` is true.
    """
    if sandbox == "local":
        return _local(repo_copy, lint_paths=lint_paths)
    if sandbox == "bwrap":
        if not bwrap_available():
            raise FileNotFoundError(
                "sandbox bwrap requested but bwrap is not on PATH")
        return _bwrap_run(repo_copy, lint_paths=lint_paths)
    if sandbox == "modal":
        if os.environ.get("MODAL_SANDBOX", "") != "1":
            if apply:
                raise RuntimeError(
                    "sandbox modal requested with --apply but MODAL_SANDBOX "
                    "is not set")
            return _local(repo_copy, "MODAL_SANDBOX unset", lint_paths)
        try:
            import modal  # noqa: F401
        except ImportError:
            if apply:
                raise RuntimeError(
                    "sandbox modal requested with --apply but modal package "
                    "is not installed") from None
            return _local(repo_copy, "modal package not installed", lint_paths)
        if not (os.environ.get("MODAL_TOKEN_ID")
                and os.environ.get("MODAL_TOKEN_SECRET")):
            if apply:
                raise RuntimeError(
                    "sandbox modal requested with --apply but Modal tokens "
                    "are not set")
            return _local(repo_copy, "Modal tokens not set", lint_paths)
        try:
            return _modal_run(repo_copy)
        except Exception as exc:
            if apply:
                raise RuntimeError(
                    f"sandbox modal failed under --apply: {exc}") from exc
            return _local(repo_copy, f"Modal run failed ({exc}); fell back",
                          lint_paths)
    raise ValueError(f"unknown sandbox {sandbox!r}")
